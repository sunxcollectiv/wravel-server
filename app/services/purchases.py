"""What the stores sell, and what a verified purchase from either one is.

The App Store (storekit.py) and Google Play (play_billing.py) each check a
purchase their own way; both hand credits.credit_purchase a Purchase.
"""

from __future__ import annotations

import uuid
from typing import Protocol

# The credits each product buys, in cents: one consumable per amount on
# offer. The ids are the same in both stores. Must match App Store Connect,
# the app's Wravel.storekit, and the in-app products in the Play Console.
PRODUCTS: dict[str, int] = {
    "app.wravel.credits.500": 500,
    "app.wravel.credits.1500": 1_500,
    "app.wravel.credits.2500": 2_500,
    "app.wravel.credits.5000": 5_000,
}


class PurchaseNotVerified(Exception):
    """The purchase isn't one we credit: not genuine, not ours, not a credits
    product, or not paid for. The app's to sort out (a 422)."""


class StoreUnavailable(Exception):
    """We couldn't ask the store about the purchase: it couldn't be reached,
    or refused our own credentials. Ours to sort out; the purchase may well
    be good, so the app should retry (a 503)."""


class Purchase(Protocol):
    @property
    def amount_cents(self) -> int: ...

    # Who the app says it bought for: the account id it gave the store.
    @property
    def app_account_token(self) -> uuid.UUID | None: ...

    # The ledger's key for this purchase, so it's only credited once.
    @property
    def external_id(self) -> str: ...
