"""Buying credits in the Android app: POST /credits/purchases with a Google
Play purchase token. The real verifier runs against a stand-in for Google
(httpx.MockTransport) that signs the service account in and answers for the
tokens a test gives it."""

import json
from urllib.parse import unquote

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from app.main import app
from app.services.play_billing import (
    PlayBillingVerifier,
    ServiceAccount,
    get_play_verifier,
)

URL = "/credits/purchases"
PRODUCT = "app.wravel.credits.1500"
TOKEN_URI = "https://oauth2.example.test/token"

_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
ACCOUNT = ServiceAccount(
    email="play-verifier@wravel.iam.gserviceaccount.com",
    private_key=_KEY.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode(),
    token_uri=TOKEN_URI,
)


class FakeGoogle:
    """Google's token endpoint and purchases.products.get. `purchases` maps a
    token to the purchase Google has for it (or an int: the status to answer
    with); unknown tokens are 404s."""

    def __init__(self) -> None:
        self.purchases: dict[str, dict | int] = {}
        self.sign_in_status = 200
        self.unreachable = False
        self.sign_ins = 0
        self.lookups: list[tuple[str, str, str]] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.unreachable:
            raise httpx.ConnectError("no route to host", request=request)
        if str(request.url) == TOKEN_URI:
            self.sign_ins += 1
            form = dict(x.split("=", 1) for x in request.content.decode().split("&"))
            claims = jwt.decode(
                unquote(form["assertion"]),
                _KEY.public_key(),
                algorithms=["RS256"],
                audience=TOKEN_URI,
            )
            assert claims["iss"] == ACCOUNT.email
            assert claims["scope"] == "https://www.googleapis.com/auth/androidpublisher"
            if self.sign_in_status != 200:
                return httpx.Response(self.sign_in_status, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"access_token": "ya29.test", "expires_in": 3599})
        assert request.headers["Authorization"] == "Bearer ya29.test"
        parts = request.url.raw_path.decode().split("/")
        # .../applications/{package}/purchases/products/{product}/tokens/{token}
        package, product, token = (unquote(parts[i]) for i in (-6, -3, -1))
        self.lookups.append((package, product, token))
        found = self.purchases.get(token, 404) if package == "app.wravel" else 404
        if isinstance(found, int):
            return httpx.Response(found, json={"error": {"code": found}})
        return httpx.Response(200, json=found)

    def sell(self, token: str, **fields) -> str:
        purchase = {
            "kind": "androidpublisher#productPurchase",
            "purchaseTimeMillis": "1762300000000",
            "purchaseState": 0,
            "consumptionState": 0,
            "orderId": f"GPA.3300-{len(self.purchases):04d}",
            "acknowledgementState": 0,
            "regionCode": "US",
            **fields,
        }
        self.purchases[token] = {k: v for k, v in purchase.items() if v is not None}
        return token


@pytest.fixture
def google() -> FakeGoogle:
    return FakeGoogle()


def _verifier(google, *, account=ACCOUNT, allow_test=True):
    return PlayBillingVerifier(
        package_name="app.wravel",
        account=account,
        allow_test=allow_test,
        http=httpx.Client(transport=httpx.MockTransport(google.handle)),
    )


@pytest.fixture
def play(client, google):
    """The verifier a local or staging server runs with: test purchases allowed."""
    verifier = _verifier(google)
    app.dependency_overrides[get_play_verifier] = lambda: verifier
    return verifier


def _buy(client, headers, token, product=PRODUCT):
    body = {"platform": "android", "product_id": product, "purchase_token": token}
    return client.post(URL, json=body, headers=headers)


def test_a_purchase_is_credited_once(client, make_user, play, google, credits_of):
    sun = make_user("sun", credits=0)
    token = google.sell("tok-1", obfuscatedExternalAccountId=sun.user_id)

    first = _buy(client, sun, token)
    assert first.status_code == 201, first.text
    body = first.json()
    assert body["balance_cents"] == 1500
    entry = body["entries"][0]
    assert (entry["kind"], entry["amount_cents"], entry["title"]) == (
        "purchase", 1500, "Credits purchased",
    )
    assert google.lookups == [("app.wravel", PRODUCT, "tok-1")]

    # The app resends until it hears back; a repeat changes nothing.
    again = _buy(client, sun, token)
    assert again.status_code == 200
    assert again.json() == body
    assert credits_of(sun)["balance_cents"] == 1500
    # Signed in once; the access token is reused.
    assert google.sign_ins == 1


@pytest.mark.parametrize(
    ("product", "cents"),
    [
        ("app.wravel.credits.500", 500),
        ("app.wravel.credits.1500", 1500),
        ("app.wravel.credits.2500", 2500),
        ("app.wravel.credits.5000", 5000),
    ],
)
def test_every_product(client, make_user, play, google, product, cents):
    sun = make_user("sun", credits=0)
    resp = _buy(client, sun, google.sell("tok"), product)
    assert resp.status_code == 201
    assert resp.json()["balance_cents"] == cents


def test_quantity_multiplies(client, make_user, play, google):
    sun = make_user("sun", credits=0)
    resp = _buy(client, sun, google.sell("tok", quantity=3), "app.wravel.credits.500")
    assert resp.status_code == 201
    assert resp.json()["balance_cents"] == 1500


def test_tokens_are_sent_escaped(client, make_user, play, google):
    sun = make_user("sun", credits=0)
    odd = "abc/def?x=1#y"
    assert _buy(client, sun, google.sell(odd)).status_code == 201
    assert google.lookups[-1][2] == odd


def test_a_purchase_belongs_to_one_account(client, make_user, play, google, credits_of):
    sun, amy = make_user("sun", credits=0), make_user("amy", credits=0)
    # Bought for Sun: nobody else can send it in.
    for_sun = google.sell("for-sun", obfuscatedExternalAccountId=sun.user_id)
    assert _buy(client, amy, for_sun).status_code == 403

    # Bought without an account tag: whoever sends it first gets it.
    untagged = google.sell("untagged")
    assert _buy(client, sun, untagged).status_code == 201
    taken = _buy(client, amy, untagged)
    assert taken.status_code == 409
    assert credits_of(amy)["balance_cents"] == 0
    assert credits_of(sun)["balance_cents"] == 1500


def test_ledger_keys(google):
    """By order id, marked when it's a test; by the token's hash without one."""
    verifier = _verifier(google)
    google.sell("paid", orderId="GPA.1")
    google.sell("tester", orderId="GPA.2", purchaseType=0)
    google.sell("no-order", orderId=None)
    assert verifier.verify(PRODUCT, "paid").external_id == "google:GPA.1"
    assert verifier.verify(PRODUCT, "tester").external_id == "google:test:GPA.2"
    key = verifier.verify(PRODUCT, "no-order").external_id
    assert key.startswith("google:token:") and len(key) == len("google:token:") + 64


def test_same_order_twice_is_one_purchase(client, make_user, play, google, credits_of):
    """Two tokens for one order (Play can reissue one) credit once."""
    sun = make_user("sun", credits=0)
    google.sell("a", orderId="GPA.9")
    google.sell("b", orderId="GPA.9")
    assert _buy(client, sun, "a").status_code == 201
    assert _buy(client, sun, "b").status_code == 200
    assert credits_of(sun)["balance_cents"] == 1500


@pytest.mark.parametrize(
    ("sale", "product", "detail"),
    [
        ({}, "app.wravel.premium", "Not a credits product"),
        (None, PRODUCT, "couldn't verify"),  # Google doesn't know the token
        (400, PRODUCT, "couldn't verify"),
        (410, PRODUCT, "couldn't verify"),
        ({"purchaseState": 1}, PRODUCT, "cancelled or refunded"),
        ({"purchaseState": 2}, PRODUCT, "hasn't been paid for"),
        ({"purchaseType": 2}, PRODUCT, "Not a purchase of credits"),
        ({"obfuscatedExternalAccountId": "not-a-uuid"}, PRODUCT, "unknown account"),
    ],
)
def test_refused_purchases_credit_nothing(
    client, make_user, play, google, credits_of, sale, product, detail
):
    sun = make_user("sun", credits=0)
    if isinstance(sale, dict):
        google.sell("tok", **sale)
    elif sale is not None:
        google.purchases["tok"] = sale
    resp = _buy(client, sun, "tok", product)
    assert resp.status_code == 422, resp.text
    assert detail in resp.json()["detail"]
    assert credits_of(sun) == {"balance_cents": 0, "entries": [], "next_cursor": None}


def test_test_purchases_are_refused_unless_allowed(client, make_user, google, credits_of):
    sun = make_user("sun", credits=0)
    verifier = _verifier(google, allow_test=False)
    app.dependency_overrides[get_play_verifier] = lambda: verifier
    resp = _buy(client, sun, google.sell("tok", purchaseType=0))
    assert resp.status_code == 422
    assert "Test purchases aren't accepted" in resp.json()["detail"]
    # A promo code is a real (free) purchase, and is credited.
    assert _buy(client, sun, google.sell("promo", purchaseType=1)).status_code == 201
    assert credits_of(sun)["balance_cents"] == 1500


@pytest.mark.parametrize("trouble", ["unreachable", "sign_in", 401, 403, 500, 503])
def test_when_google_cant_be_asked_its_a_503(client, make_user, play, google, credits_of, trouble):
    """Our problem, not the purchase's: the app keeps it and retries."""
    sun = make_user("sun", credits=0)
    google.sell("tok")
    if trouble == "unreachable":
        google.unreachable = True
    elif trouble == "sign_in":
        google.sign_in_status = 400
    else:
        google.purchases["tok"] = trouble
    resp = _buy(client, sun, "tok")
    assert resp.status_code == 503, resp.text
    assert credits_of(sun)["balance_cents"] == 0


def test_without_a_service_account_android_is_refused(client, make_user, google):
    sun = make_user("sun", credits=0)
    verifier = _verifier(google, account=None)
    app.dependency_overrides[get_play_verifier] = lambda: verifier
    resp = _buy(client, sun, google.sell("tok"))
    assert resp.status_code == 503
    assert "aren't set up" in resp.json()["detail"]
    assert google.lookups == []


def test_a_rejected_access_token_is_renewed(client, make_user, play, google):
    sun = make_user("sun", credits=0)
    google.purchases["tok"] = 401
    assert _buy(client, sun, "tok").status_code == 503
    google.sell("tok")
    assert _buy(client, sun, "tok").status_code == 201
    assert google.sign_ins == 2


@pytest.mark.parametrize(
    "body",
    [
        {"platform": "android", "product_id": PRODUCT},
        {"platform": "android", "purchase_token": "tok"},
        {"platform": "android", "product_id": PRODUCT, "purchase_token": ""},
        {"platform": "android", "product_id": PRODUCT, "purchase_token": "x" * 2049},
        {"platform": "windows", "product_id": PRODUCT, "purchase_token": "tok"},
        {},
    ],
)
def test_malformed_bodies(client, make_user, play, google, body):
    sun = make_user("sun", credits=0)
    assert client.post(URL, json=body, headers=sun).status_code == 422
    assert google.lookups == []


def test_service_account_from_json():
    raw = json.dumps(
        {
            "type": "service_account",
            "client_email": ACCOUNT.email,
            "private_key": ACCOUNT.private_key,
            "token_uri": TOKEN_URI,
        }
    )
    assert ServiceAccount.from_json(raw) == ACCOUNT
    with pytest.raises(ValueError):
        ServiceAccount.from_json('{"client_email": "x"}')
    with pytest.raises(ValueError):
        ServiceAccount.from_json("not json")


def test_needs_a_signed_in_user(client):
    body = {"platform": "android", "product_id": PRODUCT, "purchase_token": "tok"}
    assert client.post(URL, json=body).status_code == 401


def test_app_store_bodies_still_go_to_storekit(client, make_user, play, google):
    sun = make_user("sun", credits=0)
    resp = client.post(URL, json={"signed_transaction": "not a jws"}, headers=sun)
    assert resp.status_code == 422
    assert "isn't a signed App Store transaction" in resp.json()["detail"]
    assert google.lookups == []

