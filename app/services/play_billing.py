"""Verifying Google Play purchases of credits.

The Android app buys a consumable through Play Billing and sends us the
purchase token. Unlike a StoreKit transaction, a token proves nothing by
itself, so we ask Google about it: the Play Developer API's purchases.products
for our package, as a service account invited to the app in the Play Console.
That tells us whether it's a real, paid purchase of that product, and the
account id the app tagged it with (obfuscatedAccountId).

We don't acknowledge the purchase: the app consumes it once we've credited
it, and consuming acknowledges too.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
import uuid
from dataclasses import dataclass
from functools import lru_cache
from urllib.parse import quote

import httpx
import jwt

from app.config import get_settings
from app.services.purchases import PRODUCTS, PurchaseNotVerified, StoreUnavailable

logger = logging.getLogger(__name__)

SCOPE = "https://www.googleapis.com/auth/androidpublisher"
API = "https://androidpublisher.googleapis.com/androidpublisher/v3"
DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"

# purchaseState
PURCHASED, CANCELLED, PENDING = 0, 1, 2
# purchaseType (absent for an ordinary purchase)
TEST, PROMO = 0, 1


@dataclass(frozen=True)
class VerifiedPlayPurchase:
    order_id: str | None
    purchase_token: str
    product_id: str
    amount_cents: int
    # Who the app says it bought for (the account id it passed Play).
    app_account_token: uuid.UUID | None
    test: bool

    @property
    def external_id(self) -> str:
        """The ledger's key for this purchase, so it's only credited once:
        Google's order id, or failing that a hash of the token (tokens can be
        long, and are as good as a receipt). Test purchases say so, to be easy
        to find on the ledger."""
        if self.order_id:
            key = self.order_id
        else:
            key = "token:" + hashlib.sha256(self.purchase_token.encode()).hexdigest()
        return f"google:{'test:' if self.test else ''}{key}"


@dataclass(frozen=True)
class ServiceAccount:
    email: str
    private_key: str
    token_uri: str

    @classmethod
    def from_json(cls, raw: str) -> ServiceAccount:
        """From a service account's JSON key file. Raises ValueError."""
        try:
            key = json.loads(raw)
            return cls(
                email=key["client_email"],
                private_key=key["private_key"],
                token_uri=key.get("token_uri") or DEFAULT_TOKEN_URI,
            )
        except (json.JSONDecodeError, KeyError, TypeError) as exc:
            raise ValueError("not a service account JSON key") from exc


class PlayBillingVerifier:
    def __init__(
        self,
        *,
        package_name: str,
        account: ServiceAccount | None,
        allow_test: bool = False,
        http: httpx.Client | None = None,
    ) -> None:
        self._package = package_name
        self._account = account
        self._allow_test = allow_test
        self._http = http or httpx.Client(timeout=10)
        self._lock = threading.Lock()
        self._access_token: str | None = None
        self._expires_at = 0.0

    def verify(self, product_id: str, purchase_token: str) -> VerifiedPlayPurchase:
        """The purchase a token stands for, if Google says it's a paid
        purchase of a credits product in our app. Raises PurchaseNotVerified,
        or StoreUnavailable when we couldn't ask."""
        amount = PRODUCTS.get(product_id)
        if amount is None:
            raise PurchaseNotVerified("Not a credits product")
        if self._account is None:
            raise StoreUnavailable("Google Play purchases aren't set up on this server")
        url = (
            f"{API}/applications/{quote(self._package, safe='')}/purchases/products/"
            f"{quote(product_id, safe='')}/tokens/{quote(purchase_token, safe='')}"
        )
        try:
            resp = self._http.get(
                url, headers={"Authorization": f"Bearer {self._token()}"}
            )
        except httpx.HTTPError as exc:
            raise StoreUnavailable(f"Couldn't reach Google Play: {exc}") from None
        if resp.status_code in (400, 404, 410):
            raise PurchaseNotVerified("Google Play couldn't verify this purchase")
        if resp.status_code in (401, 403):
            # Our credentials, not the buyer's purchase: a key that's been
            # revoked, or an account not (yet) invited in the Play Console.
            self._forget_token()
            logger.error("Google Play refused our credentials: %s %s", resp.status_code, resp.text)
            raise StoreUnavailable("Google Play refused this server's credentials")
        if resp.status_code != 200:
            raise StoreUnavailable(f"Google Play answered {resp.status_code}")
        try:
            purchase = resp.json()
        except ValueError:
            raise StoreUnavailable("Google Play answered with something other than JSON") from None
        return self._read(purchase, product_id, purchase_token, amount)

    def _read(
        self, purchase: dict, product_id: str, purchase_token: str, amount: int
    ) -> VerifiedPlayPurchase:
        state = purchase.get("purchaseState")
        if state == CANCELLED:
            raise PurchaseNotVerified("That purchase was cancelled or refunded")
        if state == PENDING:
            raise PurchaseNotVerified("That purchase hasn't been paid for yet")
        if state != PURCHASED:
            raise PurchaseNotVerified("Google Play couldn't verify this purchase")
        kind = purchase.get("purchaseType")
        if kind == TEST and not self._allow_test:
            raise PurchaseNotVerified("Test purchases aren't accepted on this server")
        if kind not in (None, TEST, PROMO):
            raise PurchaseNotVerified("Not a purchase of credits")
        token = None
        if account_id := purchase.get("obfuscatedExternalAccountId"):
            try:
                token = uuid.UUID(account_id)
            except ValueError:
                raise PurchaseNotVerified("The purchase names an unknown account") from None
        quantity = purchase.get("quantity") or 1
        if not isinstance(quantity, int) or quantity < 1:
            raise PurchaseNotVerified("Google Play couldn't verify this purchase")
        return VerifiedPlayPurchase(
            order_id=purchase.get("orderId") or None,
            purchase_token=purchase_token,
            product_id=product_id,
            amount_cents=amount * quantity,
            app_account_token=token,
            test=kind == TEST,
        )

    def _token(self) -> str:
        """An OAuth access token for the service account, reused until a
        minute before it expires."""
        with self._lock:
            if self._access_token and time.time() < self._expires_at - 60:
                return self._access_token
            assert self._account is not None
            now = int(time.time())
            assertion = jwt.encode(
                {
                    "iss": self._account.email,
                    "scope": SCOPE,
                    "aud": self._account.token_uri,
                    "iat": now,
                    "exp": now + 3600,
                },
                self._account.private_key,
                algorithm="RS256",
            )
            try:
                resp = self._http.post(
                    self._account.token_uri,
                    data={
                        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                        "assertion": assertion,
                    },
                )
            except httpx.HTTPError as exc:
                raise StoreUnavailable(f"Couldn't reach Google to sign in: {exc}") from None
            if resp.status_code != 200:
                logger.error("Google refused our service account: %s %s", resp.status_code, resp.text)
                raise StoreUnavailable("Google refused this server's credentials")
            body = resp.json()
            self._access_token = body["access_token"]
            self._expires_at = now + int(body.get("expires_in", 3600))
            return self._access_token

    def _forget_token(self) -> None:
        with self._lock:
            self._access_token = None


@lru_cache
def get_play_verifier() -> PlayBillingVerifier:
    settings = get_settings()
    account = None
    if settings.play_service_account_json:
        try:
            account = ServiceAccount.from_json(settings.play_service_account_json)
        except ValueError:
            # Refuse Android purchases (503) rather than every purchase.
            logger.error("PLAY_SERVICE_ACCOUNT_JSON isn't a service account JSON key")
    return PlayBillingVerifier(
        package_name=settings.play_package_name,
        account=account,
        allow_test=settings.play_allow_test,
    )
