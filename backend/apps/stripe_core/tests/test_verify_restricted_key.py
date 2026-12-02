from unittest.mock import MagicMock, patch

import stripe

from django.test import SimpleTestCase

from apps.stripe_core.verify import verify_stripe_keys


class VerifyRestrictedKeyTests(SimpleTestCase):
    @patch("apps.stripe_core.verify.stripe.Account.retrieve")
    @patch("apps.stripe_core.verify.stripe.Balance.retrieve")
    def test_restricted_live_key_is_accepted_and_live(self, _balance, account):
        account.return_value = MagicMock(id="acct_1")
        result = verify_stripe_keys("rk_live_" + "a" * 24, None)
        self.assertTrue(result.secret_key.valid)
        self.assertEqual(result.secret_key.mode, "live")

    @patch("apps.stripe_core.verify.stripe.Account.retrieve", side_effect=stripe.PermissionError("no accounts read"))
    @patch("apps.stripe_core.verify.stripe.Balance.retrieve")
    def test_key_without_accounts_read_is_still_valid(self, _balance, _account):
        result = verify_stripe_keys("rk_live_" + "a" * 24, None)
        self.assertTrue(result.secret_key.valid)
        self.assertIsNone(result.account_id)

    @patch("apps.stripe_core.verify.stripe.Balance.retrieve", side_effect=stripe.AuthenticationError("Expired API Key"))
    def test_rejected_key_is_invalid(self, _balance):
        result = verify_stripe_keys("rk_live_" + "a" * 24, None)
        self.assertFalse(result.secret_key.valid)

    def test_unknown_prefix_is_still_rejected(self):
        result = verify_stripe_keys("xx_live_" + "a" * 24, None)
        self.assertFalse(result.secret_key.valid)
        self.assertIn("Invalid secret key format", result.secret_key.message)
