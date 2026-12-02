from __future__ import annotations

from contextlib import ExitStack
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase

from apps.projects.models import Project
from apps.stripe_core import key_rotation as rotation
from apps.stripe_core.portfolio_catalog import HUB_SLUG
from apps.vault.models import get_secret, set_secret


def key(tag: str, prefix: str = "sk_live_") -> str:
    return prefix + tag.ljust(30, "x")


OLD = key("old")
NEW = key("new")
OTHER_VALID = key("other")
SAAS_OLD = key("saasold", "rk_live_")
SAAS_NEW = key("saasnew", "rk_live_")
EXPIRED = {OLD, SAAS_OLD}
REF = "${{Stripe-Installer.STRIPE_SECRET_KEY}}"

# What each Railway service currently holds (unrendered, so references show as references).
RAW = {
    "svc-installer": {"STRIPE_SECRET_KEY": OLD, "SAAS_STRIPE_SECRET_KEY": OLD},
    "svc-studio": {"STRIPE_SECRET_KEY": REF, "SAAS_STRIPE_SECRET_KEY": SAAS_OLD},
    "svc-dbops": {"STRIPE_SECRET_KEY": OLD},
    "svc-righand": {"STRIPE_SECRET_KEY": REF},
    "svc-pc": {"STRIPE_SECRET_KEY": OTHER_VALID},
}
SERVICES = {
    HUB_SLUG: [("p1", "svc-installer", "stripe-installer.test"), ("p1", "svc-studio", "studio.test")],
    "dbops-control-center": [("p2", "svc-dbops", "dbops.test")],
    "righand": [("p1", "svc-righand", "righand.test")],
    "pc-checker-extreme": [("p1", "svc-pc", "pc.test")],
}


def fake_stripe_check(value: str):
    return ("fail", "Expired API Key provided") if value in EXPIRED else ("pass", "ok")


class Infra:
    """Replaces Railway and Stripe with fakes and records what would have been changed."""

    def __init__(self, unrendered_error_for: str = ""):
        self.push = MagicMock()
        self.redeploy = MagicMock()
        self.unrendered_error_for = unrendered_error_for

    def unrendered(self, token, project_id, service_id, environment_id):
        if service_id == self.unrendered_error_for:
            raise RuntimeError("Railway timed out")
        return dict(RAW[service_id])

    def __enter__(self):
        self.stack = ExitStack()
        slug_of = {entry_slug: svcs for entry_slug, svcs in SERVICES.items()}

        def services_for(token, entry):
            return slug_of[entry["projectSlug"]]

        for name, value in {
            "_stripe_key_check": fake_stripe_check,
            "railway_api_token": lambda project: "token",
            "_services_for": services_for,
            "_railway_environment_id": lambda token, project_id: "env",
            "_unrendered_vars": self.unrendered,
            "push_to_railway": self.push,
            "_redeploy_latest": self.redeploy,
        }.items():
            self.stack.enter_context(patch.object(rotation, name, value))
        return self

    def __exit__(self, *exc):
        self.stack.close()

    def pushed(self) -> dict[str, dict[str, str]]:
        return {call.args[2]: call.args[3] for call in self.push.call_args_list}

    def redeployed(self) -> list[str]:
        return [call.args[2] for call in self.redeploy.call_args_list]


@patch.dict("os.environ", {"PORTFOLIO_OWNER_EMAIL": "owner@example.com"})
class RotateStripeKeyTests(APITestCase):
    def setUp(self):
        users = get_user_model().objects
        self.owner = users.create_user(email="owner@example.com", password="test-pass-123")
        self.other = users.create_user(email="someone@example.com", password="test-pass-123")
        self.projects = {
            slug: Project.objects.create(owner=self.owner, name=slug, slug=slug)
            for slug in (HUB_SLUG, "dbops-control-center", "righand", "pc-checker-extreme", "kistie-store")
        }
        set_secret(self.projects[HUB_SLUG], "STRIPE_SECRET_KEY", OLD)

    def vault(self, slug):
        return get_secret(self.projects[slug], "STRIPE_SECRET_KEY")

    def test_a_malformed_or_expired_key_is_refused_before_anything_is_written(self):
        with Infra() as infra:
            for bad in ("", "not-a-key", "sk_live_short"):
                with self.assertRaises(ValueError):
                    rotation.rotate_stripe_key(self.owner, bad)
            with self.assertRaisesMessage(ValueError, "Stripe rejected"):
                rotation.rotate_stripe_key(self.owner, OLD)
        self.assertEqual(self.vault(HUB_SLUG), OLD)
        infra.push.assert_not_called()
        infra.redeploy.assert_not_called()

    def test_the_old_key_is_replaced_in_every_vault_and_on_every_service_that_holds_it(self):
        with Infra() as infra:
            result = rotation.rotate_stripe_key(self.owner, NEW)
        for slug in (HUB_SLUG, "dbops-control-center", "righand", "pc-checker-extreme"):
            self.assertEqual(self.vault(slug), NEW, slug)
        self.assertIsNone(self.vault("kistie-store"))  # Stripe-exempt apps are not touched
        self.assertEqual(
            infra.pushed(),
            {
                "svc-installer": {"STRIPE_SECRET_KEY": NEW, "SAAS_STRIPE_SECRET_KEY": NEW},
                "svc-dbops": {"STRIPE_SECRET_KEY": NEW},
            },
        )
        self.assertEqual(result["needAttention"], [])

    def test_a_valid_key_used_by_another_app_is_left_alone(self):
        with Infra() as infra:
            rotation.rotate_stripe_key(self.owner, NEW)
        self.assertNotIn("svc-pc", infra.pushed())
        self.assertNotIn("svc-pc", infra.redeployed())

    def test_references_are_kept_and_their_services_are_redeployed(self):
        with Infra() as infra:
            rotation.rotate_stripe_key(self.owner, NEW)
        self.assertEqual(sorted(infra.redeployed()), ["svc-righand", "svc-studio"])
        self.assertNotIn("svc-righand", infra.pushed())

    def test_the_separate_saas_key_is_only_replaced_when_a_replacement_is_given(self):
        with Infra() as infra:
            result = rotation.rotate_stripe_key(self.owner, NEW)
        self.assertNotIn("SAAS_STRIPE_SECRET_KEY", infra.pushed().get("svc-studio", {}))
        self.assertEqual(result["stillExpired"], ["stripe-installer (studio.test: SAAS_STRIPE_SECRET_KEY)"])

        with Infra() as infra:
            result = rotation.rotate_stripe_key(self.owner, NEW, saas_key=SAAS_NEW)
        self.assertEqual(infra.pushed()["svc-studio"], {"SAAS_STRIPE_SECRET_KEY": SAAS_NEW})
        self.assertEqual(result["stillExpired"], [])

    def test_dry_run_reports_the_plan_and_changes_nothing(self):
        with Infra() as infra:
            result = rotation.rotate_stripe_key(self.owner, NEW, dry_run=True)
        self.assertEqual(self.vault(HUB_SLUG), OLD)
        infra.push.assert_not_called()
        infra.redeploy.assert_not_called()
        hub = next(r for r in result["results"] if r["project"] == HUB_SLUG)
        self.assertIn("stripe-installer.test: STRIPE_SECRET_KEY", hub["railwayVariables"])
        self.assertFalse(any(r["vault"] for r in result["results"]))

    def test_one_failing_app_does_not_stop_the_others(self):
        with Infra(unrendered_error_for="svc-dbops") as infra:
            result = rotation.rotate_stripe_key(self.owner, NEW)
        self.assertEqual(result["needAttention"], ["dbops-control-center"])
        self.assertIn("svc-installer", infra.pushed())
        self.assertEqual(self.vault("dbops-control-center"), NEW)  # the vault is still updated

    def test_api_is_owner_only_and_never_echoes_the_key(self):
        url = "/api/v1/stripe-key/rotate/"
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.post(url, {"newKey": NEW}, format="json", secure=True).status_code, 403)

        self.client.force_authenticate(self.owner)
        with Infra():
            ok = self.client.post(url, {"newKey": NEW, "saasKey": SAAS_NEW}, format="json", secure=True)
            bad = self.client.post(url, {"newKey": "nope"}, format="json", secure=True)
        self.assertEqual(ok.status_code, 200)
        self.assertNotIn(NEW, ok.content.decode())
        self.assertNotIn(SAAS_NEW, ok.content.decode())
        self.assertEqual(bad.status_code, 400)
        self.assertNotIn("nope", bad.content.decode().replace("not a Stripe", ""))
