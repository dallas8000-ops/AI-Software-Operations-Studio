from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.projects.models import Project
from apps.stripe_core import portfolio_sweep as sweep
from apps.stripe_core.models import SweepFinding
from apps.stripe_core.portfolio_catalog import PORTFOLIO_CATALOG, catalog_by_slug

NO_SLEEP = lambda seconds: None  # noqa: E731

SITE_HTML = '<html><script type="module" src="/assets/index-abc.js"></script></html>'


def site_fetcher(extra: str = ""):
    listed = ";".join(
        f'{key}:"{url}"'
        for key, url in {
            "eastbridge": "https://eastbridge-ops-production.up.railway.app",
            "operationsStudio": "https://studio.gilliomfrontlinedigital.com",
            "unrelated": "https://example.com/page",
        }.items()
    )

    def fetch(url: str) -> str:
        return SITE_HTML if url.rstrip("/") == sweep.SITE_URL else f"var x={{{listed}{extra}}};"

    return fetch


def obs(check="health", ok=False, slug="kistie-store", **kwargs) -> sweep.Observation:
    return sweep.Observation(slug, "Kistie Store", check, ok, kwargs.pop("message", "down"), **kwargs)


class DiscoveryTests(SimpleTestCase):
    def test_listing_keeps_only_our_hosts(self):
        listing = sweep.discover_domain_listing(site_fetcher())
        self.assertEqual(
            listing,
            {
                "eastbridge": "https://eastbridge-ops-production.up.railway.app",
                "operationsStudio": "https://studio.gilliomfrontlinedigital.com",
            },
        )

    def test_unlisted_apps_are_the_ones_missing_from_the_catalog(self):
        extra = ';brandNew:"https://brand-new-production.up.railway.app"'
        listing = sweep.discover_domain_listing(site_fetcher(extra))
        self.assertEqual(sweep.unlisted_apps(listing), [("brandNew", "https://brand-new-production.up.railway.app")])

    def test_ai_memory_engine_is_known_to_the_catalog(self):
        self.assertIsNotNone(catalog_by_slug("ai-memory-engine"))
        listing = {"aiMemoryEngine": "https://ai-memory-engine-production.up.railway.app"}
        self.assertEqual(sweep.unlisted_apps(listing), [])

    def test_missing_bundle_is_an_error_not_a_pass(self):
        with self.assertRaises(sweep.DiscoveryError):
            sweep.discover_domain_listing(lambda url: "<html></html>")

    def test_bundle_without_urls_is_an_error(self):
        fetch = lambda url: SITE_HTML if url.rstrip("/") == sweep.SITE_URL else "var nothing=1;"  # noqa: E731
        with self.assertRaises(sweep.DiscoveryError):
            sweep.discover_domain_listing(fetch)


class ProbeTests(SimpleTestCase):
    def test_failing_health_proposes_a_redeploy(self):
        entry = catalog_by_slug("kistie-store")
        result = sweep.probe_entry(entry, lambda url: (False, f"{url} returned HTTP 502"), NO_SLEEP)
        self.assertEqual([o.check_id for o in result], ["health"])
        self.assertFalse(result[0].ok)
        self.assertEqual(result[0].proposed_action, "redeploy_service")
        self.assertEqual(result[0].action_params, {"projectSlug": "kistie-store"})

    def test_a_cold_start_is_retried_before_it_counts_as_a_failure(self):
        answers = iter([(False, "timed out"), (True, "ok")])
        sleeps: list[float] = []
        result = sweep.probe_entry(catalog_by_slug("kistie-store"), lambda url: next(answers), sleeps.append)
        self.assertTrue(result[0].ok)
        self.assertEqual(sleeps, [sweep.RETRY_DELAY_SECONDS])

    def test_healthy_app_has_no_action(self):
        result = sweep.probe_entry(catalog_by_slug("kistie-store"), lambda url: (True, "ok"), NO_SLEEP)
        self.assertTrue(result[0].ok)
        self.assertEqual(result[0].proposed_action, "")

    def test_hub_web_address_is_probed_separately(self):
        probed: list[str] = []
        sweep.probe_entry(catalog_by_slug("stripe-installer"), lambda url: probed.append(url) or (True, "ok"), NO_SLEEP)
        self.assertTrue(any(u.startswith("https://studio.gilliomfrontlinedigital.com") for u in probed))
        self.assertTrue(any(u.startswith("https://stripe-installer.gilliomfrontlinedigital.com") for u in probed))


class FindingLifecycleTests(TestCase):
    def setUp(self):
        self.now = timezone.now()

    def finding(self):
        return SweepFinding.objects.get(app_slug="kistie-store", check_id="health")

    def test_first_failure_creates_an_open_finding(self):
        sweep.record_observation(obs(), self.now)
        finding = self.finding()
        self.assertEqual((finding.status, finding.occurrences), (SweepFinding.Status.OPEN, 1))

    def test_proposed_action_queues_for_approval(self):
        sweep.record_observation(obs(proposed_action="redeploy_service", action_params={"projectSlug": "kistie-store"}), self.now)
        self.assertEqual(self.finding().status, SweepFinding.Status.NEEDS_APPROVAL)

    def test_repeat_failure_increments_occurrences(self):
        sweep.record_observation(obs(), self.now)
        sweep.record_observation(obs(message="still down"), self.now + timedelta(minutes=30))
        finding = self.finding()
        self.assertEqual(finding.occurrences, 2)
        self.assertEqual(finding.message, "still down")

    def test_recovery_resolves_and_a_new_failure_reopens_with_a_clean_slate(self):
        sweep.record_observation(obs(), self.now)
        sweep.record_observation(obs(), self.now)
        sweep.record_observation(obs(ok=True), self.now)
        self.assertEqual(self.finding().status, SweepFinding.Status.RESOLVED)

        later = self.now + timedelta(days=1)
        sweep.record_observation(obs(), later)
        finding = self.finding()
        self.assertEqual((finding.status, finding.occurrences, finding.first_seen), (SweepFinding.Status.OPEN, 1, later))

    def test_healthy_app_never_creates_a_finding(self):
        self.assertIsNone(sweep.record_observation(obs(ok=True), self.now))
        self.assertFalse(SweepFinding.objects.exists())

    def test_automatic_repair_is_kept_as_resolved_history(self):
        repair = [{"repair": "register_stripe_webhook", "ok": True, "detail": "registered"}]
        sweep.record_observation(obs("stripe_webhook", ok=True, repairs=repair), self.now)
        finding = SweepFinding.objects.get(check_id="stripe_webhook")
        self.assertEqual(finding.status, SweepFinding.Status.RESOLVED)
        self.assertEqual(finding.repair_log[0]["repairs"], repair)

    def test_dismissed_findings_stay_silent_until_the_app_recovers(self):
        sweep.record_observation(obs(), self.now)
        sweep.dismiss_finding(self.finding())
        sweep.record_observation(obs(), self.now)
        self.assertEqual(self.finding().status, SweepFinding.Status.DISMISSED)

        sweep.record_observation(obs(ok=True), self.now)
        sweep.record_observation(obs(), self.now + timedelta(hours=1))
        self.assertEqual(self.finding().status, SweepFinding.Status.OPEN)

    def test_repair_log_is_capped(self):
        sweep.record_observation(obs("database"), self.now)
        for i in range(sweep.MAX_REPAIR_LOG + 4):
            sweep.record_observation(obs("database", repairs=[{"repair": f"r{i}"}]), self.now)
        self.assertEqual(len(SweepFinding.objects.get(check_id="database").repair_log), sweep.MAX_REPAIR_LOG)


@patch.dict("os.environ", {"PORTFOLIO_OWNER_EMAIL": "owner@example.com"})
class QuickSweepTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user(email="owner@example.com", password="test-pass-123")

    def run_sweep(self, fetch=None, probe=None, **kwargs):
        return sweep.run_quick_sweep(
            fetch=fetch or site_fetcher(), probe=probe or (lambda url: (True, "ok")), sleep=NO_SLEEP, **kwargs
        )

    def test_registers_projects_for_every_catalog_app_including_ai_memory_engine(self):
        summary = self.run_sweep()
        self.assertIn("ai-memory-engine", summary["registered"])
        self.assertTrue(Project.objects.filter(owner=self.owner, slug="ai-memory-engine").exists())

    def test_probes_every_active_catalog_app(self):
        probed: list[str] = []
        summary = self.run_sweep(probe=lambda url: probed.append(url) or (True, "ok"))
        active = [e for e in PORTFOLIO_CATALOG if not e.get("merged") and e.get("productionUrl")]
        self.assertEqual(summary["apps"], len(active))
        self.assertTrue(any("ai-memory-engine-production" in u for u in probed))

    def test_site_listing_an_unknown_app_opens_a_finding_and_clears_it_when_fixed(self):
        extra = ';brandNew:"https://brand-new-production.up.railway.app"'
        self.run_sweep(fetch=site_fetcher(extra))
        finding = SweepFinding.objects.get(check_id="domain_lists_unknown:brand-new-production.up.railway.app")
        self.assertEqual(finding.status, SweepFinding.Status.OPEN)
        self.assertIn("not in the Studio catalog", finding.message)

        self.run_sweep()
        finding.refresh_from_db()
        self.assertEqual(finding.status, SweepFinding.Status.RESOLVED)

    def test_unreadable_site_is_reported_as_a_warning_not_ignored(self):
        self.run_sweep(fetch=lambda url: (_ for _ in ()).throw(sweep.DiscoveryError("offline")))
        finding = SweepFinding.objects.get(check_id="domain_listing")
        self.assertEqual(finding.severity, SweepFinding.Severity.WARN)

    def test_failing_app_is_deep_checked_and_recorded(self):
        def probe(url):
            return (False, "HTTP 502") if "kistie-store-production" in url else (True, "ok")

        deep = [sweep.Observation("kistie-store", "Kistie Store", "database", False, "unreachable")]
        with patch("apps.stripe_core.portfolio_sweep.deep_observations", return_value=deep) as deep_mock:
            summary = self.run_sweep(probe=probe)
        deep_mock.assert_called_once()
        self.assertEqual(deep_mock.call_args.args[0].slug, "kistie-store")
        self.assertTrue(SweepFinding.objects.filter(app_slug="kistie-store", check_id="health").exists())
        self.assertTrue(SweepFinding.objects.filter(app_slug="kistie-store", check_id="database").exists())
        self.assertEqual(summary["errors"], [])

    def test_one_broken_app_does_not_stop_the_sweep(self):
        calls = {"n": 0}

        def probe(url):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("boom")
            return True, "ok"

        summary = self.run_sweep(probe=probe)
        self.assertEqual(len(summary["errors"]), 1)
        self.assertGreater(calls["n"], 5)

    def test_healthy_run_creates_no_findings(self):
        self.run_sweep()
        self.assertFalse(SweepFinding.objects.exists())


class DeepObservationTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user(email="owner@example.com", password="test-pass-123")
        self.project = Project.objects.create(owner=self.owner, name="Kistie Store", slug="kistie-store")

    def run_with(self, result: dict, error: str = ""):
        run = SimpleNamespace(result=result, error_message=error)
        with patch("apps.deploy.cloud_setup.run_cloud_setup", return_value=run):
            return sweep.deep_observations(self.project, catalog_by_slug("kistie-store"))

    def test_checks_become_observations_and_health_is_left_to_the_probe(self):
        result = {
            "readiness": {
                "checks": [
                    {"id": "health", "status": "fail", "message": "x"},
                    {"id": "database", "status": "fail", "message": "db down"},
                    {"id": "stripe_catalog", "status": "warn", "message": "could not list"},
                    {"id": "stripe_keys", "status": "pass", "message": "ok"},
                ]
            },
            "railway": {"serviceId": "svc"},
            "repairs": [{"repair": "sync_vault_to_railway", "ok": True, "detail": "pushed"}],
        }
        by_id = {o.check_id: o for o in self.run_with(result)}
        self.assertNotIn("health", by_id)
        self.assertFalse(by_id["database"].ok)
        self.assertEqual(by_id["database"].proposed_action, "redeploy_service")
        self.assertEqual(by_id["stripe_catalog"].severity, SweepFinding.Severity.WARN)
        self.assertTrue(by_id["stripe_keys"].ok)
        self.assertEqual(by_id["stripe_keys"].repairs[0]["repair"], "sync_vault_to_railway")

    def test_database_failure_without_a_railway_service_has_no_action(self):
        result = {"readiness": {"checks": [{"id": "database", "status": "fail", "message": "x"}]}, "railway": {}}
        self.assertEqual(self.run_with(result)[0].proposed_action, "")

    def test_the_run_record_is_created_for_the_project_owner(self):
        """Regression: the unmocked run_cloud_setup stores a PipelineRun, which needs a started_by user."""
        from apps.runs.models import PipelineRun

        outcome = {"checks": [{"id": "database", "name": "Database", "status": "pass", "message": "ok"}], "imported": [], "railway": {}}
        with patch("apps.deploy.cloud_setup.verify_project", return_value=outcome), patch(
            "apps.deploy.cloud_setup._auto_repair", return_value=[]
        ):
            observations = sweep.deep_observations(self.project, catalog_by_slug("kistie-store"))
        self.assertEqual([o.check_id for o in observations], ["database"])
        run = PipelineRun.objects.get(project=self.project)
        self.assertEqual(run.started_by, self.owner)

    def test_failed_run_is_reported(self):
        observations = self.run_with({}, error="railway timeout")
        self.assertEqual(observations[0].check_id, "cloud_setup")
        self.assertIn("railway timeout", observations[0].message)


@patch.dict("os.environ", {"PORTFOLIO_OWNER_EMAIL": "owner@example.com"})
class ApprovalApiTests(APITestCase):
    def setUp(self):
        users = get_user_model().objects
        self.owner = users.create_user(email="owner@example.com", password="test-pass-123")
        self.other = users.create_user(email="someone@example.com", password="test-pass-123")
        Project.objects.create(owner=self.owner, name="Kistie Store", slug="kistie-store")
        now = timezone.now()
        self.finding = SweepFinding.objects.create(
            app_slug="kistie-store",
            app_name="Kistie Store",
            check_id="health",
            status=SweepFinding.Status.NEEDS_APPROVAL,
            message="HTTP 502",
            proposed_action="redeploy_service",
            action_params={"projectSlug": "kistie-store"},
            first_seen=now,
            last_seen=now,
            occurrences=2,
        )

    def url(self, suffix=""):
        return f"/api/v1/portfolio-sweep/findings/{suffix}"

    def test_only_the_portfolio_owner_can_see_or_change_findings(self):
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get(self.url(), secure=True).status_code, 403)
        self.assertEqual(self.client.post(self.url(f"{self.finding.id}/approve/"), secure=True).status_code, 403)
        self.assertEqual(self.client.post(self.url(f"{self.finding.id}/dismiss/"), secure=True).status_code, 403)
        self.assertEqual(self.client.post("/api/v1/portfolio-sweep/run/", {"step": "plan"}, format="json", secure=True).status_code, 403)
        self.finding.refresh_from_db()
        self.assertEqual(self.finding.status, SweepFinding.Status.NEEDS_APPROVAL)

    def test_anonymous_is_rejected(self):
        self.assertIn(self.client.get(self.url(), secure=True).status_code, (401, 403))

    def test_list_shows_active_findings(self):
        self.client.force_authenticate(self.owner)
        body = self.client.get(self.url(), secure=True).json()
        self.assertEqual([f["checkId"] for f in body["active"]], ["health"])
        self.assertEqual(body["active"][0]["status"], "needs_approval")

    def test_approve_runs_the_action_and_leaves_the_finding_open_for_the_next_sweep(self):
        self.client.force_authenticate(self.owner)
        with patch.dict(sweep.APPROVABLE_ACTIONS, {"redeploy_service": lambda project: f"redeployed {project.slug}"}):
            response = self.client.post(self.url(f"{self.finding.id}/approve/"), secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["detail"], "redeployed kistie-store")
        self.finding.refresh_from_db()
        self.assertEqual((self.finding.status, self.finding.proposed_action), (SweepFinding.Status.OPEN, ""))
        self.assertTrue(self.finding.repair_log[-1]["ok"])

    def test_a_failed_action_is_reported_and_stays_queued(self):
        self.client.force_authenticate(self.owner)

        def boom(project):
            raise ValueError("No Railway access")

        with patch.dict(sweep.APPROVABLE_ACTIONS, {"redeploy_service": boom}):
            response = self.client.post(self.url(f"{self.finding.id}/approve/"), secure=True)
        self.assertEqual(response.status_code, 502)
        self.finding.refresh_from_db()
        self.assertEqual(self.finding.status, SweepFinding.Status.NEEDS_APPROVAL)
        self.assertFalse(self.finding.repair_log[-1]["ok"])

    def test_findings_without_an_action_cannot_be_approved(self):
        self.finding.status = SweepFinding.Status.OPEN
        self.finding.proposed_action = ""
        self.finding.save()
        self.client.force_authenticate(self.owner)
        self.assertEqual(self.client.post(self.url(f"{self.finding.id}/approve/"), secure=True).status_code, 400)

    def test_dismiss(self):
        self.client.force_authenticate(self.owner)
        self.assertEqual(self.client.post(self.url(f"{self.finding.id}/dismiss/"), secure=True).status_code, 200)
        self.finding.refresh_from_db()
        self.assertEqual(self.finding.status, SweepFinding.Status.DISMISSED)

    def test_unknown_finding_is_404(self):
        self.client.force_authenticate(self.owner)
        missing = "00000000-0000-0000-0000-000000000000"
        self.assertEqual(self.client.post(self.url(f"{missing}/approve/"), secure=True).status_code, 404)

    def post_run(self, **payload):
        self.client.force_authenticate(self.owner)
        return self.client.post("/api/v1/portfolio-sweep/run/", payload, format="json", secure=True)

    def test_run_plan_lists_every_catalog_app(self):
        slugs = self.post_run(step="plan").json()["slugs"]
        self.assertIn("ai-memory-engine", slugs)
        self.assertIn("kistie-store", slugs)

    def test_run_discover_and_app_steps_call_the_sweep(self):
        with patch("apps.stripe_core.views_sweep.run_discovery_step", return_value={"registered": []}) as discover:
            self.assertEqual(self.post_run(step="discover").json(), {"registered": []})
        discover.assert_called_once()
        with patch("apps.stripe_core.views_sweep.run_app_step", return_value={"slug": "kistie-store"}) as app_step:
            self.assertEqual(self.post_run(step="app", slug="kistie-store").status_code, 200)
        app_step.assert_called_once_with("kistie-store")
        with patch("apps.stripe_core.views_sweep.run_deep_for_slug", return_value={"slug": "kistie-store"}) as deep:
            self.assertEqual(self.post_run(step="deep", slug="kistie-store").status_code, 200)
        deep.assert_called_once_with("kistie-store")

    def test_run_rejects_unknown_steps_and_missing_slugs(self):
        self.assertEqual(self.post_run(step="everything").status_code, 400)
        self.assertEqual(self.post_run(step="app").status_code, 400)
