from unittest.mock import patch
import json
import sqlite3
import tempfile
from pathlib import Path

from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework.test import APITestCase


class QualitySummaryTests(APITestCase):
    def setUp(self):
        user = get_user_model().objects.create_user(email="quality@example.com", password="test-pass-123")
        self.client.force_authenticate(user)

    # Also drop the SQLite source: debug settings auto-detect a sibling Specwright checkout.
    @override_settings(SPECWRIGHT_API_URL="", SPECWRIGHT_SQLITE_PATH="")
    def test_without_specwright_the_studio_reports_its_own_quality_evidence(self):
        response = self.client.get("/api/v1/quality/summary/", secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["source"], "studio")
        self.assertTrue(response.data["connected"])

    @patch("apps.quality.views.fetch_dashboard")
    def test_normalizes_specwright_dashboard(self, fetch_dashboard):
        fetch_dashboard.return_value = {
            "summary": {"total_projects": 3, "scored_projects": 2, "avg_score": 84, "needs_attention": 1},
            "projects": [{"id": 1, "name": "Example", "score": 84}],
        }
        response = self.client.get("/api/v1/quality/summary/", secure=True)
        self.assertTrue(response.data["connected"])
        self.assertEqual(response.data["summary"]["averageScore"], 84)
        self.assertEqual(response.data["summary"]["totalProjects"], 3)


class QualityProjectLinkTests(APITestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(email="link@example.com", password="test-pass-123")
        self.other = get_user_model().objects.create_user(email="other@example.com", password="test-pass-123")
        from apps.projects.models import Project
        self.project = Project.objects.create(owner=self.user, name="Linked App")
        self.client.force_authenticate(self.user)

    def test_link_round_trip_without_touching_specwright(self):
        url = f"/api/v1/projects/{self.project.slug}/quality/link/"
        response = self.client.put(url, {"specwrightProjectId": 42, "specwrightProjectName": "Linked App"}, format="json", secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.get(url, secure=True).data["specwrightProjectId"], 42)
        self.assertEqual(self.client.delete(url, secure=True).status_code, 204)
        self.assertFalse(self.client.get(url, secure=True).data["linked"])

    def test_other_user_cannot_read_link(self):
        url = f"/api/v1/projects/{self.project.slug}/quality/link/"
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get(url, secure=True).status_code, 404)

    @patch("apps.quality.views.fetch_project_health")
    def test_linked_project_health_is_normalized(self, fetch_health):
        from apps.quality.models import QualityProjectLink
        QualityProjectLink.objects.create(project=self.project, specwright_project_id=42)
        fetch_health.return_value = {
            "score": {"score": 88, "grade": "A", "summary": "Healthy", "breakdown": {"documentation_pct": 90, "test_coverage_pct": 80}, "gaps": {"no_test": 2}},
            "drift": {"drift_detected": False, "commits_behind": 0}, "route_count": 12,
        }
        response = self.client.get(f"/api/v1/projects/{self.project.slug}/quality/health/", secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["score"], 88)
        self.assertEqual(response.data["gaps"]["tests"], 2)

    def _complete_run(self, score):
        from django.utils import timezone

        from apps.runs.models import PipelineRun

        PipelineRun.objects.create(
            project=self.project, started_by=self.user, status="completed", readiness_score=score, completed_at=timezone.now()
        )

    @override_settings(SPECWRIGHT_API_URL="", SPECWRIGHT_SQLITE_PATH="")
    def test_unlinked_project_is_scored_from_measured_readiness(self):
        self._complete_run(100)
        response = self.client.get(f"/api/v1/projects/{self.project.slug}/quality/health/", secure=True)
        self.assertEqual(response.data["source"], "studio")
        self.assertTrue(response.data["connected"])
        self.assertEqual(response.data["score"], 100)
        self.assertFalse(response.data["drift"]["detected"])

    @override_settings(SPECWRIGHT_API_URL="", SPECWRIGHT_SQLITE_PATH="")
    def test_open_sweep_failure_blocks_the_quality_gate(self):
        from django.utils import timezone

        from apps.stripe_core.models import SweepFinding

        self._complete_run(100)
        now = timezone.now()
        SweepFinding.objects.create(
            app_slug=self.project.slug, app_name="Linked App", check_id="health", severity="fail",
            status="open", first_seen=now, last_seen=now,
        )
        response = self.client.get(f"/api/v1/projects/{self.project.slug}/quality/health/", secure=True)
        self.assertTrue(response.data["drift"]["detected"])
        self.assertEqual(response.data["findings"]["fail"], 1)

    @override_settings(SPECWRIGHT_API_URL="", SPECWRIGHT_SQLITE_PATH="")
    def test_project_without_a_measurement_is_not_reported_ready(self):
        response = self.client.get(f"/api/v1/projects/{self.project.slug}/quality/health/", secure=True)
        self.assertFalse(response.data["connected"])
        self.assertEqual(response.data["source"], "studio")

    def test_migration_status_counts_owned_project_data(self):
        from apps.runs.models import PipelineRun, PipelineRunLog
        from apps.vault.models import ProjectVault, VaultSecret

        self.project.scan_data = {
            "railway": {
                "lastEnvPushAt": "2026-07-01T12:00:00+00:00",
                "lastPushedKeys": ["STRIPE_SECRET_KEY", "DATABASE_URL"],
            }
        }
        self.project.save(update_fields=["scan_data"])
        run = PipelineRun.objects.create(project=self.project, started_by=self.user, status="completed")
        PipelineRunLog.objects.create(run=run, step="verify", status="ok", message="done")
        ProjectVault.objects.create(project=self.project, salt=b"x" * 32)
        for key in (
            "STRIPE_SECRET_KEY",
            "STRIPE_PUBLISHABLE_KEY",
            "RAILWAY_API_TOKEN",
            "RAILWAY_PROJECT_ID",
            "RAILWAY_SERVICE_ID",
        ):
            VaultSecret.objects.create(project=self.project, key_name=key, encrypted_value="x", iv="x", auth_tag="x")
        response = self.client.get("/api/v1/studio/migration-status/", secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["projects"], 1)
        self.assertEqual(response.data["runs"], 1)
        self.assertEqual(response.data["logs"], 1)
        self.assertEqual(response.data["stripeReadyProjects"], 1)
        self.assertEqual(response.data["railwayReadyProjects"], 1)
        self.assertEqual(response.data["railwayProjects"][0]["slug"], self.project.slug)
        self.assertIn("STRIPE_SECRET_KEY", response.data["railwayProjects"][0]["keyNames"])
        self.assertTrue(response.data["railwayProjects"][0]["syncApplied"])
        self.assertEqual(
            response.data["railwayProjects"][0]["lastEnvPushAt"],
            "2026-07-01T12:00:00+00:00",
        )
        self.assertEqual(
            response.data["railwayProjects"][0]["lastPushedKeyNames"],
            ["DATABASE_URL", "STRIPE_SECRET_KEY"],
        )
        self.assertNotIn("value", response.data["railwayProjects"][0])

    @patch.dict("os.environ", {"RAILWAY_API_TOKEN": "hosted-token"})
    def test_migration_status_skips_archived_and_exempt_projects(self):
        from django.utils import timezone

        from apps.projects.models import Project

        Project.objects.create(owner=self.user, name="Old App", archived_at=timezone.now())
        exempt = Project.objects.create(owner=self.user, name="Marketing", slug="frontlinedigital")
        from apps.vault.models import VaultSecret

        VaultSecret.objects.create(project=exempt, key_name="RAILWAY_PROJECT_ID", encrypted_value="x", iv="x", auth_tag="x")
        response = self.client.get("/api/v1/studio/migration-status/", secure=True)
        self.assertEqual(response.data["projects"], 2)
        self.assertEqual(response.data["archivedProjects"], 1)
        self.assertEqual(response.data["stripeProjects"], 1)
        rows = {row["slug"]: row for row in response.data["railwayProjects"]}
        self.assertNotIn("old-app", rows)
        self.assertTrue(rows[exempt.slug]["stripeExempt"])
        self.assertFalse(rows[exempt.slug]["syncNeeded"])
        self.assertTrue(rows[exempt.slug]["hasToken"])


class SpecwrightSqliteFallbackTests(APITestCase):
    def test_reads_dashboard_and_project_health_without_fastapi(self):
        from apps.quality.client import fetch_dashboard, fetch_project_health

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "specwright.db"
            db = sqlite3.connect(path)
            db.executescript(
                """
                CREATE TABLE projects (id INTEGER PRIMARY KEY, name TEXT, root_path TEXT, framework TEXT,
                  watch_enabled INTEGER, github_repo TEXT, last_score INTEGER);
                CREATE TABLE scans (id INTEGER PRIMARY KEY, project_id INTEGER, status TEXT, stats TEXT, created_at TEXT);
                """
            )
            stats = {"score": {"score": 91, "grade": "A", "breakdown": {"documentation_pct": 95, "test_coverage_pct": 87}, "gaps": {}}, "routes_found": 14, "drift": {"drift_detected": False}}
            db.execute("INSERT INTO projects VALUES (1, 'Example', 'C:/Example', 'auto', 0, 'org/example', 91)")
            db.execute("INSERT INTO scans VALUES (1, 1, 'completed', ?, '2026-06-30T12:00:00')", (json.dumps(stats),))
            db.commit(); db.close()
            with override_settings(SPECWRIGHT_API_URL="", SPECWRIGHT_SQLITE_PATH=str(path)):
                dashboard = fetch_dashboard()
                health = fetch_project_health(1)
            self.assertEqual(dashboard["summary"]["avg_score"], 91)
            self.assertEqual(health["score"]["score"], 91)
