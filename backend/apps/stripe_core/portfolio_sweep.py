"""On-demand sweep of every app on the portfolio domain. Nothing here runs by itself.

Steps (each safe to call on its own, so the dashboard can run them one request at a time):
  * ``run_discovery_step`` — apps the site lists but the catalog doesn't, plus missing Studio projects.
  * ``run_app_step``       — live probe of one app; a failing app also gets the measured readiness check,
                             which performs the safe repairs ``run_cloud_setup`` already knows.
  * ``run_deep_for_slug``  — that measured check for one app.

Anything the sweep cannot fix itself becomes a ``SweepFinding``: findings with a known action wait for
approval; the rest wait for a human. Many apps sleep to save cost and a probe wakes them, so every probe
is retried once before it counts as a failure.
"""

from __future__ import annotations

import logging
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import urlparse

from django.contrib.auth import get_user_model
from django.utils import timezone

from apps.projects.models import Project
from apps.stripe_core.models import SweepFinding
from apps.stripe_core.portfolio_catalog import (
    PORTFOLIO_CATALOG,
    PORTFOLIO_LIVE_URLS,
    CatalogEntry,
)
from apps.stripe_core.portfolio_register import portfolio_owner_email, register_portfolio_projects

logger = logging.getLogger(__name__)

SITE_URL = "https://gilliomfrontlinedigital.com"
PORTFOLIO_SCOPE_SLUG = "portfolio-domain"
RETRY_DELAY_SECONDS = 8
MAX_REPAIR_LOG = 10
_OUR_HOSTS = re.compile(r"(\.up\.railway\.app|gilliomfrontlinedigital\.com)$")
_URL_ASSIGNMENT = re.compile(r'([A-Za-z_$][\w$]*):"(https://[^"]+)"')
_SCRIPT_ASSET = re.compile(r'(?:src|href)="(/assets/[^"]+\.js)"')

# deep-check repair name -> the check ids it addresses
_REPAIR_CHECKS = {
    "register_stripe_webhook": ("stripe_webhook", "webhook_signature"),
    "provision_stripe_catalog": ("stripe_catalog",),
    "sync_vault_to_railway": ("stripe_keys", "webhook_secret"),
    "repair_database_url": ("database",),
}

HealthProbe = Callable[[str], tuple[bool, str]]
Fetcher = Callable[[str], str]


class DiscoveryError(RuntimeError):
    pass


@dataclass
class Observation:
    app_slug: str
    app_name: str
    check_id: str
    ok: bool
    message: str = ""
    severity: str = SweepFinding.Severity.FAIL
    proposed_action: str = ""
    action_params: dict[str, Any] = field(default_factory=dict)
    repairs: list[dict[str, Any]] = field(default_factory=list)


def _host(url: str) -> str:
    return (urlparse(url or "").hostname or "").lower()


def fetch_text(url: str, timeout: float = 20.0) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": "OperationsStudio-Sweep/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read(3_000_000).decode("utf-8", errors="replace")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise DiscoveryError(f"could not fetch {url}: {exc}") from exc


def discover_domain_listing(fetch: Fetcher = fetch_text, site_url: str = SITE_URL) -> dict[str, str]:
    """Map of the portfolio site's own app URLs (key -> url), read from its live bundle."""
    html = fetch(site_url)
    assets = sorted(set(_SCRIPT_ASSET.findall(html)))
    if not assets:
        raise DiscoveryError(f"no script bundle found on {site_url}")
    listing: dict[str, str] = {}
    for asset in assets:
        for key, url in _URL_ASSIGNMENT.findall(fetch(site_url.rstrip("/") + asset)):
            if _OUR_HOSTS.search(_host(url)):
                listing.setdefault(key, url)
    if not listing:
        raise DiscoveryError("the site bundle lists no app URLs — its structure may have changed")
    return listing


def known_hosts() -> set[str]:
    hosts: set[str] = set()
    for entry in PORTFOLIO_CATALOG:
        for key in ("productionUrl", "webProductionUrl", "demoUrl", "portfolioDemoUrl"):
            hosts.add(_host(str(entry.get(key) or "")))
    hosts.update(_host(url) for url in PORTFOLIO_LIVE_URLS.values())
    hosts.discard("")
    return hosts


def unlisted_apps(listing: dict[str, str]) -> list[tuple[str, str]]:
    known = known_hosts()
    return sorted((key, url) for key, url in listing.items() if _host(url) not in known)


def _join(base: str, path: str) -> str:
    return base.rstrip("/") + "/" + path.lstrip("/") if path else base.rstrip("/")


def _probe_with_retry(probe: HealthProbe, url: str, sleep: Callable[[float], None]) -> tuple[bool, str]:
    """A sleeping app answers its first request slowly; only a second failure counts."""
    ok, message = probe(url)
    if ok:
        return ok, message
    sleep(RETRY_DELAY_SECONDS)
    return probe(url)


def active_entries() -> list[CatalogEntry]:
    return [e for e in PORTFOLIO_CATALOG if not e.get("merged") and e.get("productionUrl")]


def entry_for_slug(slug: str) -> CatalogEntry | None:
    return next((e for e in active_entries() if e.get("projectSlug") == slug), None)


def probe_entry(entry: CatalogEntry, probe: HealthProbe, sleep: Callable[[float], None] = time.sleep) -> list[Observation]:
    slug = str(entry.get("projectSlug") or entry["id"])
    name = str(entry.get("name") or slug)
    api = str(entry["productionUrl"]).rstrip("/")
    ok, message = _probe_with_retry(probe, _join(api, str(entry.get("healthPath") or "/health/")), sleep)
    observations = [
        Observation(
            slug,
            name,
            "health",
            ok,
            message,
            proposed_action="" if ok else "redeploy_service",
            action_params={} if ok else {"projectSlug": slug},
        )
    ]
    web = str(entry.get("webProductionUrl") or "").rstrip("/")
    if web and _host(web) != _host(api):
        web_ok, web_message = _probe_with_retry(probe, web, sleep)
        observations.append(Observation(slug, name, "web", web_ok, web_message))
    return observations


def deep_observations(project: Project, entry: CatalogEntry) -> list[Observation]:
    """Run the Studio's measured check (which performs its safe repairs) and report each check."""
    from apps.deploy.cloud_setup import run_cloud_setup

    slug = str(entry.get("projectSlug") or project.slug)
    name = str(entry.get("name") or project.name)
    run = run_cloud_setup(project, user=project.owner)  # the run record requires a user
    result = run.result or {}
    if run.error_message:
        return [Observation(slug, name, "cloud_setup", False, f"Readiness run failed: {run.error_message}")]

    repairs = result.get("repairs") or []
    railway = result.get("railway") or {}
    by_check: dict[str, list[dict[str, Any]]] = {}
    for repair in repairs:
        for check_id in _REPAIR_CHECKS.get(repair.get("repair", ""), ()):
            by_check.setdefault(check_id, []).append(repair)

    observations: list[Observation] = []
    for check in (result.get("readiness") or {}).get("checks") or []:
        check_id = str(check.get("id"))
        if check_id == "health":
            continue  # probed live on every app step
        passed = check.get("status") == "pass"
        severity = SweepFinding.Severity.WARN if check.get("status") == "warn" else SweepFinding.Severity.FAIL
        action, params = "", {}
        if not passed and check_id == "database" and railway.get("serviceId"):
            action, params = "redeploy_service", {"projectSlug": slug}
        observations.append(
            Observation(
                slug,
                name,
                check_id,
                passed,
                str(check.get("message") or ""),
                severity=severity,
                proposed_action=action,
                action_params=params,
                repairs=by_check.get(check_id, []),
            )
        )
    return observations


def record_observation(obs: Observation, now) -> SweepFinding | None:
    """Fold one observation into the finding table; returns the finding when it changed state."""
    finding = SweepFinding.objects.filter(app_slug=obs.app_slug, check_id=obs.check_id).first()
    log_entry = {"at": now.isoformat(), "repairs": obs.repairs} if obs.repairs else None

    if obs.ok:
        if finding is None:
            if not log_entry:
                return None
            return SweepFinding.objects.create(
                app_slug=obs.app_slug,
                app_name=obs.app_name,
                check_id=obs.check_id,
                severity=obs.severity,
                status=SweepFinding.Status.RESOLVED,
                message="Repaired automatically",
                repair_log=[log_entry],
                first_seen=now,
                last_seen=now,
                resolved_at=now,
            )
        if finding.status != SweepFinding.Status.RESOLVED:
            finding.status = SweepFinding.Status.RESOLVED
            finding.resolved_at = now
            finding.proposed_action = ""
        finding.last_seen = now
        if log_entry:
            finding.repair_log = [*finding.repair_log, log_entry][-MAX_REPAIR_LOG:]
        finding.save()
        return finding

    status = SweepFinding.Status.NEEDS_APPROVAL if obs.proposed_action else SweepFinding.Status.OPEN
    if finding is None:
        return SweepFinding.objects.create(
            app_slug=obs.app_slug,
            app_name=obs.app_name,
            check_id=obs.check_id,
            severity=obs.severity,
            status=status,
            message=obs.message,
            proposed_action=obs.proposed_action,
            action_params=obs.action_params,
            repair_log=[log_entry] if log_entry else [],
            first_seen=now,
            last_seen=now,
        )

    finding.message = obs.message
    finding.severity = obs.severity
    finding.last_seen = now
    if log_entry:
        finding.repair_log = [*finding.repair_log, log_entry][-MAX_REPAIR_LOG:]
    if finding.status == SweepFinding.Status.DISMISSED:
        finding.save()
        return None
    if finding.status == SweepFinding.Status.RESOLVED:
        finding.occurrences = 1
        finding.first_seen = now
        finding.resolved_at = None
    else:
        finding.occurrences += 1
    finding.status = status
    finding.proposed_action = obs.proposed_action
    finding.action_params = obs.action_params
    finding.save()
    return finding


def _record_all(observations: list[Observation], now) -> list[str]:
    return [f"{o.app_slug}:{o.check_id}" for o in observations if record_observation(o, now) is not None]


def portfolio_owner():
    return get_user_model().objects.filter(email__iexact=portfolio_owner_email()).first()


def _project_for(owner, entry: CatalogEntry) -> Project | None:
    if owner is None:
        return None
    slug = str(entry.get("projectSlug") or "")
    return Project.objects.filter(owner=owner, slug=slug, archived_at__isnull=True).first() if slug else None


def _discovery_observations(fetch: Fetcher) -> tuple[list[Observation], set[str] | None]:
    """Observations for apps the site lists that the catalog doesn't; second value is the open set."""
    try:
        listing = discover_domain_listing(fetch)
    except DiscoveryError as exc:
        return [
            Observation(
                PORTFOLIO_SCOPE_SLUG,
                "Portfolio site",
                "domain_listing",
                False,
                f"Could not read the app list from {SITE_URL}: {exc}",
                severity=SweepFinding.Severity.WARN,
            )
        ], None
    observations = [
        Observation(
            PORTFOLIO_SCOPE_SLUG,
            "Portfolio site",
            f"domain_lists_unknown:{_host(url)}",
            False,
            f"The site lists '{key}' at {url}, but it is not in the Studio catalog, so it is not monitored. "
            "Add it to PORTFOLIO_CATALOG.",
        )
        for key, url in unlisted_apps(listing)
    ]
    open_checks = {o.check_id for o in observations}
    observations.append(Observation(PORTFOLIO_SCOPE_SLUG, "Portfolio site", "domain_listing", True))
    return observations, open_checks


def run_discovery_step(*, now=None, fetch: Fetcher = fetch_text) -> dict[str, Any]:
    """Register missing Studio projects (metadata only) and compare the site's app list to the catalog."""
    now = now or timezone.now()
    owner = portfolio_owner()
    summary: dict[str, Any] = {"registered": [], "changed": [], "errors": []}
    if owner is not None:
        try:
            summary["registered"] = register_portfolio_projects(owner).get("created", [])
        except Exception as exc:  # registration must not stop discovery
            logger.exception("portfolio sweep: registration failed")
            summary["errors"].append(f"register: {exc}")

    observations, open_checks = _discovery_observations(fetch)
    summary["changed"] = _record_all(observations, now)
    if open_checks is not None:
        stale = SweepFinding.objects.filter(
            app_slug=PORTFOLIO_SCOPE_SLUG,
            check_id__startswith="domain_lists_unknown:",
            status__in=[SweepFinding.Status.OPEN, SweepFinding.Status.NEEDS_APPROVAL],
        ).exclude(check_id__in=open_checks)
        for finding in stale:
            finding.status = SweepFinding.Status.RESOLVED
            finding.resolved_at = now
            finding.save()
    return summary


def run_app_step(
    slug: str,
    *,
    now=None,
    probe: HealthProbe | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Probe one app; if it is failing, also run the measured check (with safe repairs) for it."""
    from apps.deploy.cloud_setup import _health_check

    now = now or timezone.now()
    entry = entry_for_slug(slug)
    if entry is None:
        return {"slug": slug, "skipped": True, "reason": "not in the catalog"}
    observations = probe_entry(entry, probe or _health_check, sleep)
    failing = any(o.check_id == "health" and not o.ok for o in observations)
    deep = False
    if failing:
        project = _project_for(portfolio_owner(), entry)
        if project is not None:
            observations += deep_observations(project, entry)
            deep = True
    return {
        "slug": slug,
        "healthy": not failing,
        "deepChecked": deep,
        "changed": _record_all(observations, now),
    }


def run_deep_for_slug(slug: str, *, now=None) -> dict[str, Any]:
    """Full measured readiness check (with safe repairs) for one catalog app."""
    now = now or timezone.now()
    entry = entry_for_slug(slug)
    if entry is None:
        return {"slug": slug, "skipped": True, "reason": "not in the catalog"}
    project = _project_for(portfolio_owner(), entry)
    if project is None:
        return {"slug": slug, "skipped": True, "reason": "no Studio project"}
    observations = deep_observations(project, entry)
    return {"slug": slug, "checks": len(observations), "changed": _record_all(observations, now)}


def run_quick_sweep(
    *, now=None, fetch: Fetcher = fetch_text, probe: HealthProbe | None = None, sleep=time.sleep
) -> dict[str, Any]:
    """Discovery plus every app step in one call."""
    now = now or timezone.now()
    summary = run_discovery_step(now=now, fetch=fetch)
    summary["apps"] = 0
    for entry in active_entries():
        summary["apps"] += 1
        try:
            result = run_app_step(str(entry.get("projectSlug") or entry["id"]), now=now, probe=probe, sleep=sleep)
            summary["changed"] += result.get("changed", [])
        except Exception as exc:  # one app must never stop the sweep
            logger.exception("portfolio sweep failed for %s", entry.get("id"))
            summary["errors"].append(f"{entry.get('id')}: {exc}")
    return summary


def _redeploy_service(project: Project) -> str:
    from apps.deploy.cloud_setup import _find_railway_service, _railway_token, catalog_entry_for
    from apps.deploy.railway_deploy import trigger_railway_deploy

    token = _railway_token(project)
    entry = catalog_entry_for(project)
    if not token or entry is None:
        raise ValueError("No Railway access or catalog entry for this project")
    project_id, service_id, host = _find_railway_service(token, entry)
    if not service_id:
        raise ValueError(f"No Railway service serves {host}")
    deployment = trigger_railway_deploy(token, project_id, service_id)
    return f"Redeploy triggered ({deployment})"


APPROVABLE_ACTIONS: dict[str, Callable[[Project], str]] = {"redeploy_service": _redeploy_service}


def approve_finding(finding: SweepFinding, user, *, now=None) -> dict[str, Any]:
    action = APPROVABLE_ACTIONS.get(finding.proposed_action)
    if finding.status != SweepFinding.Status.NEEDS_APPROVAL or action is None:
        raise ValueError("This finding has no approvable action")
    project = Project.objects.filter(owner=user, slug=finding.action_params.get("projectSlug", "")).first()
    if project is None:
        raise ValueError("Project not found for this finding")
    now = now or timezone.now()
    try:
        detail, ok = action(project), True
    except Exception as exc:
        detail, ok = str(exc)[:300], False
    finding.repair_log = [
        *finding.repair_log,
        {"at": now.isoformat(), "approvedBy": str(user.pk), "action": finding.proposed_action, "ok": ok, "detail": detail},
    ][-MAX_REPAIR_LOG:]
    if ok:
        # Stays open so the next sweep either resolves it or re-queues it.
        finding.status = SweepFinding.Status.OPEN
        finding.proposed_action = ""
        finding.decided_at = now
    finding.save()
    return {"ok": ok, "detail": detail}


def dismiss_finding(finding: SweepFinding, *, now=None) -> None:
    finding.status = SweepFinding.Status.DISMISSED
    finding.decided_at = now or timezone.now()
    finding.save()
