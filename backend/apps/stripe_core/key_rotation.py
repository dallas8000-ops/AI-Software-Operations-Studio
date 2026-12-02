"""Replace an expired Stripe secret key everywhere the portfolio stores it.

The hub vault and every Stripe-billing app's vault get the new key, and each app's Railway service
is updated. Only literal variables holding the old key, or a key Stripe rejects, are replaced: a valid
key that something else uses is left alone, and ``${{...}}`` references are left as references (their
services are redeployed so they pick up the new value). The key itself is never returned or logged.
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlparse

from apps.deploy.cloud_setup import _stripe_key_check, catalog_entry_for
from apps.deploy.env_push import _railway_environment_id, _railway_gql, push_to_railway, railway_api_token
from apps.deploy.railway_resolve import resolve_railway_service_by_host
from apps.projects.models import Project
from apps.stripe_core.hub_keys import get_hub_project
from apps.stripe_core.portfolio_catalog import stripe_billing_apps
from apps.vault.models import get_secret, set_secret

logger = logging.getLogger(__name__)

KEY_PREFIXES = ("sk_live_", "sk_test_", "rk_live_", "rk_test_")
SECRET_VARS = ("STRIPE_SECRET_KEY", "SAAS_STRIPE_SECRET_KEY", "SPECWRIGHT_STRIPE_SECRET_KEY")
SAAS_VAR = "SAAS_STRIPE_SECRET_KEY"


def validated_key(label: str, value: str) -> str:
    key = (value or "").strip()
    if len(key) < 30 or not key.startswith(KEY_PREFIXES):
        raise ValueError(f"The {label} is not a Stripe secret key (it should start with sk_live_ or rk_live_)")
    status, message = _stripe_key_check(key)
    if status == "fail":
        raise ValueError(f"Stripe rejected the {label}: {message}")
    return key


def _unrendered_vars(token: str, project_id: str, service_id: str, environment_id: str) -> dict[str, str]:
    data = _railway_gql(
        token,
        "query($p: String!, $e: String!, $s: String!) { variables(projectId: $p, environmentId: $e, serviceId: $s, unrendered: true) }",
        {"p": project_id, "e": environment_id, "s": service_id},
    )
    return {str(k): str(v or "") for k, v in (data.get("variables") or {}).items()}


def _redeploy_latest(token: str, project_id: str, service_id: str, environment_id: str) -> None:
    data = _railway_gql(
        token,
        """
        query($input: DeploymentListInput!) {
          deployments(input: $input, first: 1) { edges { node { id } } }
        }
        """,
        {"input": {"projectId": project_id, "environmentId": environment_id, "serviceId": service_id}},
    )
    edges = (data.get("deployments") or {}).get("edges") or []
    deployment_id = ((edges[0] if edges else {}).get("node") or {}).get("id")
    if not deployment_id:
        raise ValueError("no deployment to redeploy")
    _railway_gql(token, "mutation($id: String!) { deploymentRedeploy(id: $id) { id } }", {"id": deployment_id})


def _services_for(token: str, entry: dict[str, Any]) -> list[tuple[str, str, str]]:
    """Distinct Railway services behind a catalog entry's API and web addresses."""
    found: dict[str, tuple[str, str, str]] = {}
    for key in ("productionUrl", "webProductionUrl"):
        host = (urlparse(str(entry.get(key) or "")).hostname or "").lower()
        if not host:
            continue
        project_id, service_id = resolve_railway_service_by_host(token, host)
        if project_id and service_id:
            found.setdefault(service_id, (project_id, service_id, host))
        elif key == "productionUrl":
            raise ValueError(f"no Railway service serves {host}")
    return list(found.values())


def target_projects(user, hub: Project) -> list[Project]:
    slugs = {str(e.get("projectSlug")) for e in stripe_billing_apps() if e.get("projectSlug")}
    others = [p for p in Project.objects.filter(owner=user, archived_at__isnull=True).order_by("slug") if p.slug in slugs and p.pk != hub.pk]
    return [hub, *others]  # the hub first: dependents redeploy after its variable changes


def _plan_changes(raw: dict[str, str], old_key: str, new_key: str, saas_key: str) -> tuple[dict[str, str], bool, list[str]]:
    """Variables to replace on one service, whether it holds a reference, and expired ones left as they were."""
    changes: dict[str, str] = {}
    unreplaced: list[str] = []
    has_reference = False
    for name in SECRET_VARS:
        value = raw.get(name, "").strip()
        if not value:
            continue
        if value.startswith("${{"):
            has_reference = True
            continue
        if value in (new_key, saas_key):
            continue
        rejected = _stripe_key_check(value)[0] == "fail"
        if name == SAAS_VAR and value != old_key and rejected:
            if saas_key:
                changes[name] = saas_key
            else:
                unreplaced.append(name)  # a different (restricted) key: needs its own replacement
        elif value == old_key or rejected:
            changes[name] = new_key
    return changes, has_reference, unreplaced


def _rotate_one(project: Project, old_key: str, new_key: str, saas_key: str, dry_run: bool) -> dict[str, Any]:
    result: dict[str, Any] = {
        "project": project.slug,
        "vault": False,
        "railwayVariables": [],
        "redeployed": False,
        "stillExpired": [],
        "error": "",
    }
    entry = catalog_entry_for(project)
    token = railway_api_token(project)
    try:
        if entry is None or not token:
            result["error"] = "no catalog entry or Railway access" + ("" if dry_run else ", so only the vault was updated")
        else:
            for project_id, service_id, host in _services_for(token, entry):
                environment_id = _railway_environment_id(token, project_id)
                changes, has_reference, unreplaced = _plan_changes(
                    _unrendered_vars(token, project_id, service_id, environment_id), old_key, new_key, saas_key
                )
                result["railwayVariables"] += [f"{host}: {name}" for name in sorted(changes)]
                result["stillExpired"] += [f"{host}: {name}" for name in unreplaced]
                if dry_run:
                    continue
                if changes:
                    push_to_railway(token, project_id, service_id, changes, environment_id)  # a variable change redeploys it
                    result["redeployed"] = True
                elif has_reference:
                    _redeploy_latest(token, project_id, service_id, environment_id)
                    result["redeployed"] = True
    except Exception as exc:  # one app must not stop the rest
        logger.warning("stripe key rotation: %s failed: %s", project.slug, exc)
        result["error"] = str(exc)[:300]
    if not dry_run:
        set_secret(project, "STRIPE_SECRET_KEY", new_key)
        result["vault"] = True
    return result


def rotate_stripe_key(user, new_key: str, *, saas_key: str = "", dry_run: bool = False) -> dict[str, Any]:
    new_key = validated_key("new Stripe key", new_key)
    saas_key = validated_key("SaaS billing key", saas_key) if saas_key else ""
    hub = get_hub_project(user)
    if hub is None:
        raise ValueError("The hub project was not found for this account")
    old_key = (get_secret(hub, "STRIPE_SECRET_KEY") or "").strip()
    results = [_rotate_one(project, old_key, new_key, saas_key, dry_run) for project in target_projects(user, hub)]
    return {
        "dryRun": dry_run,
        "results": results,
        "updated": sum(1 for r in results if r["vault"] and not r["error"]),
        "needAttention": [r["project"] for r in results if r["error"]],
        "stillExpired": [f"{r['project']} ({v})" for r in results for v in r["stillExpired"]],
    }
