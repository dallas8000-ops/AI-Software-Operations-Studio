"""Stripe account lookup that tolerates restricted keys without the Accounts Read permission."""

from __future__ import annotations

from typing import Any

import stripe


def retrieve_account_if_permitted() -> Any | None:
    """The account object, or None when the key may not read it (a valid restricted key)."""
    try:
        return stripe.Account.retrieve()
    except stripe.PermissionError:
        return None
