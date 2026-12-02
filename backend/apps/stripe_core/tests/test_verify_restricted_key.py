from unittest.mock import MagicMock, patch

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

    def test_unknown_prefix_is_still_rejected(self):
        result = verify_stripe_keys("xx_live_" + "a" * 24, None)
        self.assertFalse(result.secret_key.valid)
        self.assertIn("Invalid secret key format", result.secret_key.message)
