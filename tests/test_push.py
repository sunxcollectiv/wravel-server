"""Push: what notify() hands over on commit, what deliver() sends to Apple
and Google, and the APNs and FCM clients themselves."""

import itertools
import json
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from app.config import Settings
from app.models import Notification, NotificationCategory, PushDevice
from app.services import push
from app.services.apns import ApnsClient, ApnsResponse, build_apns_client, collapse_id
from app.services.fcm import FcmClient, FcmResponse, FcmUnavailable, build_fcm_client
from app.services.google_auth import ServiceAccount
from app.services.notifications import notify
from app.services.push import BODY_MAX_CHARS, android_payload, deliver

C = NotificationCategory


@pytest.fixture
def sun(make_user):
    return make_user("sun")


def _notify(session, *users, **fields) -> int:
    fields = {"category": C.TRAVEL_ALERT, "type": "test", "title": "Hello", **fields}
    return notify(session, user_ids=[uuid.UUID(u.user_id) for u in users], **fields)


def _device(client, headers, token, platform="ios") -> dict:
    response = client.post(
        "/notifications/devices", json={"platform": platform, "token": token}, headers=headers
    )
    assert response.status_code == 200, response.text
    return response.json()


def _ids(session) -> list[uuid.UUID]:
    return [n.id for n in session.query(Notification).order_by(Notification.created_at)]


# --- queued on commit ---


def test_pushes_go_out_only_once_the_session_commits(session, pushes, sun):
    _notify(session, sun)
    assert pushes.ids == []
    session.commit()
    assert pushes.ids == _ids(session)
    session.commit()
    assert len(pushes.batches) == 1


def test_a_rollback_sends_nothing(session, pushes, sun):
    _notify(session, sun)
    session.rollback()
    session.commit()
    assert pushes.ids == []
    assert _ids(session) == []


def test_scheduled_notifications_are_not_pushed(session, pushes, sun):
    _notify(session, sun, visible_at=datetime.now(UTC) + timedelta(hours=1))
    session.commit()
    assert pushes.ids == []


def test_a_rewrite_pushes_the_existing_row(session, pushes, sun):
    _notify(session, sun, dedupe_key="flight:1")
    session.commit()
    _notify(session, sun, title="Changed", dedupe_key="flight:1")
    session.commit()
    [row] = _ids(session)
    assert pushes.batches == [[row], [row]]


def test_sending_by_hand_pushes(client, make_user, admin, pushes, sun):
    cass = make_user("cass")
    payload = {"emails": [sun.email, cass.email], "category": "travel_alert", "title": "Hi"}
    assert client.post("/admin/notifications", json=payload, headers=admin).status_code == 201
    assert len(pushes.ids) == 2


# --- delivery ---


def test_delivery_sends_the_payload_the_app_expects(
    client, session, make_trip, pushes, apns, fcm, sun
):
    trip = make_trip(sun)
    _device(client, sun, "ios-token")
    _device(client, sun, "android-token", platform="android")
    _notify(session, sun, title="Older")
    _notify(
        session,
        sun,
        title="Gate change",
        body="Now boarding at 52",
        trip_id=uuid.UUID(trip["id"]),
        dedupe_key="gate:1",
    )
    session.commit()
    latest = session.query(Notification).filter_by(title="Gate change").one()

    assert deliver(session, [latest.id], apns, fcm) == 2
    [(token, payload, collapse_key)] = apns.sent
    assert token == "ios-token"
    assert collapse_key == "gate:1"
    assert payload == {
        "aps": {
            "alert": {"title": "Gate change", "body": "Now boarding at 52"},
            "sound": "default",
            "badge": 2,
            "category": "TRIP_ACTIVITY",
        },
        "notification_id": str(latest.id),
        "trip_id": trip["id"],
        "trip_title": "Japan",
    }
    # Android gets a data message it draws itself: strings only, no badge.
    [(token, data, collapse_key)] = fcm.sent
    assert token == "android-token"
    assert collapse_key == "gate:1"
    assert data == {
        "title": "Gate change",
        "body": "Now boarding at 52",
        "notification_id": str(latest.id),
        "category": "TRIP_ACTIVITY",
        "trip_id": trip["id"],
        "trip_title": "Japan",
    }


def test_android_payload_without_a_trip(client, session, pushes, apns, fcm, sun):
    _device(client, sun, "android-token", platform="android")
    _notify(session, sun, title="Just a title")
    session.commit()
    assert deliver(session, pushes.ids, apns, fcm) == 1
    assert apns.sent == []
    [(_, data, collapse_key)] = fcm.sent
    assert data == {"title": "Just a title", "notification_id": str(pushes.ids[0])}
    assert collapse_key is None


def test_android_payload_names_the_item_and_truncates_like_ios():
    trip_id, item_id = uuid.uuid4(), uuid.uuid4()
    notification = Notification(
        id=uuid.uuid4(),
        title="Dinner moved",
        body="x" * (BODY_MAX_CHARS + 50),
        trip_id=trip_id,
        trip_item_id=item_id,
    )
    data = android_payload(notification, "Japan")
    assert data == {
        "title": "Dinner moved",
        "body": "x" * BODY_MAX_CHARS,
        "notification_id": str(notification.id),
        "category": "TRIP_ACTIVITY",
        "trip_id": str(trip_id),
        "trip_title": "Japan",
        "trip_item_id": str(item_id),
    }
    assert all(isinstance(value, str) for value in data.values())
    # A trip whose name we couldn't look up still gets the card.
    assert "trip_title" not in android_payload(notification)


def test_each_device_gets_its_own_platforms_push(client, session, make_user, pushes, apns, fcm, sun):
    cass = make_user("cass")
    _device(client, sun, "suns-iphone")
    _device(client, sun, "suns-pixel", platform="android")
    _device(client, cass, "cass-pixel", platform="android")
    _device(client, sun, "suns-browser", platform="web")
    _notify(session, sun, cass, title="Hi")
    session.commit()

    assert deliver(session, pushes.ids, apns, fcm) == 3
    assert [token for token, _, _ in apns.sent] == ["suns-iphone"]
    assert sorted(token for token, _, _ in fcm.sent) == ["cass-pixel", "suns-pixel"]
    assert all("aps" in payload for _, payload, _ in apns.sent)
    assert all("aps" not in data and data["title"] == "Hi" for _, data, _ in fcm.sent)


def test_trip_pushes_carry_the_trips_current_name(
    client, session, make_user, make_trip, pushes, apns, sun
):
    """A real trip edit, through to the rich card's category and name tag."""
    sean = make_user("sean")
    trip = make_trip(sun, members=[{"email": sean.email}])
    _device(client, sean, "seans-phone")
    renamed = client.patch(
        f"/trips/{trip['id']}", json={"title": "Japan 2027", "notify_members": True}, headers=sun
    )
    assert renamed.status_code == 200, renamed.text
    # Renamed again, quietly, before the push goes out: the tag says what it's called now.
    client.patch(f"/trips/{trip['id']}", json={"title": "Tokyo"}, headers=sun)

    deliver(session, pushes.ids, apns)
    [(token, payload, _)] = apns.sent
    assert token == "seans-phone"
    assert payload["aps"]["category"] == "TRIP_ACTIVITY"
    assert payload["aps"]["alert"]["title"] == "Japan 2027"
    assert payload["trip_title"] == "Tokyo"


def test_delivery_leaves_out_what_a_notification_lacks(client, session, pushes, apns, sun):
    _device(client, sun, "ios-token")
    _notify(session, sun, title="Just a title")
    session.commit()
    deliver(session, pushes.ids, apns)
    [(_, payload, collapse_key)] = apns.sent
    assert payload == {
        "aps": {"alert": {"title": "Just a title"}, "sound": "default", "badge": 1},
        "notification_id": str(pushes.ids[0]),
    }
    assert collapse_key is None


def test_delivery_respects_push_preferences(client, session, pushes, apns, sun):
    _device(client, sun, "ios-token")
    client.put(
        "/notifications/preferences",
        json=[{"category": "travel_alert", "channel": "push", "enabled": False}],
        headers=sun,
    )
    _notify(session, sun, category=C.TRAVEL_ALERT)
    # Promotions are push-off by default.
    _notify(session, sun, category=C.PROMOTION, title="Sale")
    _notify(session, sun, category=C.TRIP_ACTIVITY, title="Sean added dinner")
    session.commit()
    assert len(pushes.ids) == 3
    deliver(session, pushes.ids, apns)
    assert [payload["aps"]["alert"]["title"] for _, payload, _ in apns.sent] == [
        "Sean added dinner"
    ]


def test_delivery_skips_rows_that_are_gone_dismissed_or_not_due(
    client, session, pushes, apns, sun
):
    _device(client, sun, "ios-token")
    _notify(session, sun, title="Dismissed")
    session.commit()
    session.query(Notification).one().archived_at = datetime.now(UTC)
    session.flush()
    later = datetime.now(UTC) + timedelta(hours=1)
    _notify(session, sun, title="Later", visible_at=later)
    session.flush()
    everything = _ids(session) + [uuid.uuid4()]
    assert deliver(session, everything, apns) == 0
    assert apns.sent == []


def test_dead_tokens_are_forgotten_and_failures_dont_raise(client, session, pushes, apns, sun):
    for token in ("gone", "bad", "flaky", "offline", "fine"):
        _device(client, sun, token)
    apns.responses = {
        "gone": ApnsResponse(410, "Unregistered"),
        "bad": ApnsResponse(400, "BadDeviceToken"),
        "flaky": ApnsResponse(503, "ServiceUnavailable"),
        "offline": httpx.ConnectError("no route to Apple"),
    }
    _notify(session, sun, title="One")
    _notify(session, sun, title="Two")
    session.commit()

    assert deliver(session, pushes.ids, apns) == 2  # "fine", twice
    left = {d.token for d in session.query(PushDevice)}
    assert left == {"flaky", "offline", "fine"}
    # A dead token isn't tried again for the second notification.
    assert [token for token, _, _ in apns.sent].count("gone") == 1


def test_a_token_for_another_app_is_kept_and_logged_as_an_error(
    client, session, pushes, apns, sun, caplog
):
    # The symptom of APNS_TOPIC not matching the app's bundle id: the token is
    # fine, so it's kept, but it's worth more than a warning.
    _device(client, sun, "other-app")
    apns.responses = {"other-app": ApnsResponse(400, "DeviceTokenNotForTopic")}
    _notify(session, sun)
    session.commit()

    with caplog.at_level("ERROR", logger=push.logger.name):
        assert deliver(session, pushes.ids, apns) == 0
    assert {d.token for d in session.query(PushDevice)} == {"other-app"}
    [record] = [r for r in caplog.records if "DeviceTokenNotForTopic" in r.getMessage()]
    assert record.levelname == "ERROR"
    assert "'app.wravel'" in record.getMessage()


def test_dead_fcm_tokens_are_forgotten_and_failures_dont_raise(
    client, session, pushes, fcm, sun
):
    for token in ("gone", "malformed", "bad-payload", "flaky", "offline", "fine"):
        _device(client, sun, token, platform="android")
    fcm.responses = {
        "gone": FcmResponse(404, "UNREGISTERED"),
        "malformed": FcmResponse(
            400,
            "INVALID_ARGUMENT",
            "The registration token is not a valid FCM registration token",
            ("message.token",),
        ),
        # Our bug, not the token's: kept.
        "bad-payload": FcmResponse(
            400, "INVALID_ARGUMENT", "Invalid data payload", ("message.data[0].value",)
        ),
        "flaky": FcmResponse(503, "UNAVAILABLE"),
        "offline": httpx.ConnectError("no route to Google"),
    }
    _notify(session, sun, title="One")
    _notify(session, sun, title="Two")
    session.commit()

    assert deliver(session, pushes.ids, None, fcm) == 2  # "fine", twice
    left = {d.token for d in session.query(PushDevice)}
    assert left == {"bad-payload", "flaky", "offline", "fine"}
    assert [token for token, _, _ in fcm.sent].count("gone") == 1


def test_dead_tokens_of_both_platforms_go_together(client, session, pushes, apns, fcm, sun):
    _device(client, sun, "dead-iphone")
    _device(client, sun, "dead-pixel", platform="android")
    _device(client, sun, "live-pixel", platform="android")
    apns.responses = {"dead-iphone": ApnsResponse(410, "Unregistered")}
    fcm.responses = {"dead-pixel": FcmResponse(404, "UNREGISTERED")}
    _notify(session, sun)
    session.commit()

    assert deliver(session, pushes.ids, apns, fcm) == 1
    assert {d.token for d in session.query(PushDevice)} == {"live-pixel"}


def test_a_token_for_another_firebase_project_is_kept_and_logged_as_an_error(
    client, session, pushes, fcm, sun, caplog
):
    _device(client, sun, "other-project", platform="android")
    fcm.responses = {"other-project": FcmResponse(403, "SENDER_ID_MISMATCH")}
    _notify(session, sun)
    session.commit()

    with caplog.at_level("ERROR", logger=push.logger.name):
        assert deliver(session, pushes.ids, None, fcm) == 0
    assert {d.token for d in session.query(PushDevice)} == {"other-project"}
    [record] = [r for r in caplog.records if "SENDER_ID_MISMATCH" in r.getMessage()]
    assert record.levelname == "ERROR"
    assert "'outbound-511619'" in record.getMessage()


def test_each_platform_is_pushed_only_when_configured(client, session, pushes, apns, fcm, sun):
    _device(client, sun, "iphone")
    _device(client, sun, "pixel", platform="android")
    _notify(session, sun)
    session.commit()

    assert deliver(session, pushes.ids, apns, None) == 1
    assert deliver(session, pushes.ids, None, fcm) == 1
    assert deliver(session, pushes.ids, None, None) == 0
    assert [t for t, _, _ in apns.sent] == ["iphone"]
    assert [t for t, _, _ in fcm.sent] == ["pixel"]
    # Devices of the platform that isn't set up are left alone.
    assert {d.token for d in session.query(PushDevice)} == {"iphone", "pixel"}


def test_a_failed_google_sign_in_stops_android_pushes_for_the_batch(
    client, session, make_user, pushes, apns, fcm, sun, caplog
):
    cass = make_user("cass")
    for user, token in ((sun, "suns-pixel"), (cass, "cass-pixel")):
        _device(client, user, token, platform="android")
    _device(client, sun, "suns-iphone")
    fcm.responses = {
        "suns-pixel": FcmUnavailable("Google refused the FCM service account"),
        "cass-pixel": FcmUnavailable("Google refused the FCM service account"),
    }
    _notify(session, sun, cass, title="One")
    _notify(session, sun, cass, title="Two")
    session.commit()

    with caplog.at_level("ERROR", logger=push.logger.name):
        assert deliver(session, pushes.ids, apns, fcm) == 2  # the iPhone, twice
    assert len(fcm.sent) == 1
    assert len([r for r in caplog.records if "No Android pushes" in r.getMessage()]) == 1
    assert len({d.token for d in session.query(PushDevice)}) == 3


@pytest.mark.parametrize(
    ("status", "reason"), [(403, "PERMISSION_DENIED"), (401, "UNAUTHENTICATED")]
)
def test_fcm_refusing_our_credentials_is_logged_as_an_error(
    client, session, pushes, fcm, sun, caplog, status, reason
):
    _device(client, sun, "pixel", platform="android")
    fcm.responses = {"pixel": FcmResponse(status, reason, "Permission denied")}
    _notify(session, sun)
    session.commit()

    with caplog.at_level("WARNING", logger=push.logger.name):
        assert deliver(session, pushes.ids, None, fcm) == 0
    [record] = [r for r in caplog.records if reason in r.getMessage()]
    assert record.levelname == "ERROR"
    assert "'outbound-511619'" in record.getMessage()
    assert {d.token for d in session.query(PushDevice)} == {"pixel"}


@pytest.mark.parametrize(
    ("apns_on", "fcm_on", "submitted"),
    [(False, False, 0), (True, False, 1), (False, True, 1), (True, True, 1)],
)
def test_background_delivery_runs_when_either_sender_is_configured(
    monkeypatch, apns, fcm, apns_on, fcm_on, submitted
):
    jobs = []
    monkeypatch.setattr(push, "get_apns_client", lambda: apns if apns_on else None)
    monkeypatch.setattr(push, "get_fcm_client", lambda: fcm if fcm_on else None)
    monkeypatch.setattr(push._executor, "submit", lambda fn: jobs.append(fn))
    push._deliver_in_background([uuid.uuid4()])
    assert len(jobs) == submitted


# --- the APNs client ---


@pytest.fixture
def p8() -> tuple[str, ec.EllipticCurvePublicKey]:
    """A throwaway key in the .p8 format Apple hands out."""
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    return pem, key.public_key()


def _client(pem, handler) -> ApnsClient:
    http = httpx.Client(
        base_url="https://api.sandbox.push.apple.com", transport=httpx.MockTransport(handler)
    )
    return ApnsClient(
        key_id="KEY123", team_id="TEAM456", private_key=pem, topic="app.wravel", http=http
    )


def test_client_signs_and_addresses_the_request(p8):
    pem, public_key = p8
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    client = _client(pem, handler)
    response = client.send("abc123", {"aps": {"alert": {"title": "Hi"}}}, collapse_key="k")
    assert response.ok

    [request] = seen
    assert request.url.path == "/3/device/abc123"
    assert request.headers["apns-topic"] == "app.wravel"
    assert request.headers["apns-push-type"] == "alert"
    assert request.headers["apns-priority"] == "10"
    assert request.headers["apns-collapse-id"] == "k"
    assert json.loads(request.content) == {"aps": {"alert": {"title": "Hi"}}}

    scheme, token = request.headers["authorization"].split(" ")
    assert scheme == "bearer"
    assert jwt.get_unverified_header(token)["kid"] == "KEY123"
    claims = jwt.decode(token, public_key, algorithms=["ES256"])
    assert claims["iss"] == "TEAM456"

    # The provider token is reused, not re-signed per push.
    client.send("abc123", {})
    assert seen[1].headers["authorization"] == request.headers["authorization"]


def test_client_reports_apples_reason(p8):
    pem, _ = p8
    client = _client(pem, lambda r: httpx.Response(400, json={"reason": "BadDeviceToken"}))
    response = client.send("abc", {})
    assert (response.status, response.reason, response.token_is_dead) == (
        400,
        "BadDeviceToken",
        True,
    )
    assert not ApnsResponse(400, "PayloadTooLarge").token_is_dead
    assert ApnsResponse(410, "Unregistered").token_is_dead


def test_client_renews_an_expired_provider_token_once(p8, monkeypatch):
    pem, _ = p8
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["authorization"])
        if len(seen) == 1:
            return httpx.Response(403, json={"reason": "ExpiredProviderToken"})
        return httpx.Response(200)

    client = _client(pem, handler)
    # Apple disagrees about the clock; the retry is signed later, so it differs.
    clock = itertools.count(1_000_000, 100)
    monkeypatch.setattr("app.services.apns.time.time", lambda: float(next(clock)))
    assert client.send("abc", {}).ok
    assert len(seen) == 2 and seen[0] != seen[1]


def test_long_collapse_keys_are_hashed_to_fit():
    assert collapse_id("short") == "short"
    long = collapse_id("x" * 100)
    assert len(long) == 64 and long == collapse_id("x" * 100)


def test_client_is_built_only_when_configured(p8, tmp_path):
    pem, _ = p8
    base = {"_env_file": None, "apns_key_id": "KEY123", "apns_team_id": "TEAM456"}
    assert build_apns_client(Settings(_env_file=None)) is None
    assert build_apns_client(Settings(**base)) is None

    one_line = pem.replace("\n", "\\n")
    inline = build_apns_client(Settings(**base, apns_private_key=one_line))
    assert inline is not None and inline._private_key == pem

    key_file = tmp_path / "AuthKey_KEY123.p8"
    key_file.write_text(pem)
    from_file = build_apns_client(
        Settings(**base, apns_key_path=str(key_file), apns_use_sandbox=False)
    )
    assert from_file is not None
    assert str(from_file._http.base_url) == "https://api.push.apple.com"


# --- the FCM client ---


@pytest.fixture
def service_account() -> tuple[ServiceAccount, rsa.RSAPublicKey]:
    """A throwaway key in the shape of a Firebase service account's."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    account = ServiceAccount(
        email="firebase-adminsdk@outbound-511619.iam.gserviceaccount.com",
        private_key=pem,
        token_uri="https://oauth2.googleapis.com/token",
    )
    return account, key.public_key()


def _fcm_client(account, handler) -> FcmClient:
    http = httpx.Client(transport=httpx.MockTransport(handler))
    return FcmClient(project_id="outbound-511619", account=account, http=http)


def _google(sends):
    """A handler playing Google: hands out numbered access tokens, and answers
    each send with the next of `sends` (default: accepted)."""
    seen: list[httpx.Request] = []
    issued = itertools.count(1)
    answers = iter(sends)

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(
                200, json={"access_token": f"token-{next(issued)}", "expires_in": 3599}
            )
        return next(answers, httpx.Response(200, json={"name": "projects/x/messages/1"}))

    return seen, handler


def test_fcm_client_signs_in_and_sends_a_high_priority_data_message(service_account):
    account, public_key = service_account
    seen, handler = _google([])
    client = _fcm_client(account, handler)

    assert client.send("reg-token", {"title": "Hi"}, collapse_key="gate:1").ok
    sign_in, request = seen

    form = dict(httpx.QueryParams(sign_in.content.decode()))
    assert form["grant_type"] == "urn:ietf:params:oauth:grant-type:jwt-bearer"
    claims = jwt.decode(
        form["assertion"],
        public_key,
        algorithms=["RS256"],
        audience="https://oauth2.googleapis.com/token",
    )
    assert claims["iss"] == account.email
    assert claims["scope"] == "https://www.googleapis.com/auth/firebase.messaging"

    assert str(request.url) == (
        "https://fcm.googleapis.com/v1/projects/outbound-511619/messages:send"
    )
    assert request.headers["authorization"] == "Bearer token-1"
    assert json.loads(request.content) == {
        "message": {
            "token": "reg-token",
            "data": {"title": "Hi"},
            "android": {"priority": "high", "collapse_key": "gate:1"},
        }
    }

    # The access token is reused, not fetched per push.
    client.send("reg-token", {"title": "Again"})
    assert len(seen) == 3
    assert seen[2].headers["authorization"] == "Bearer token-1"
    assert "collapse_key" not in json.loads(seen[2].content)["message"]["android"]


def test_fcm_client_renews_its_access_token_before_it_expires(service_account, monkeypatch):
    account, _ = service_account
    seen, handler = _google([])
    client = _fcm_client(account, handler)
    now = [1_000_000.0]
    monkeypatch.setattr("app.services.fcm.time.time", lambda: now[0])

    client.send("t", {})
    now[0] += 3550  # within a minute of the token expiring (3599 s)
    client.send("t", {})
    assert [r.headers.get("authorization") for r in seen if r.url.host == "fcm.googleapis.com"] == [
        "Bearer token-1",
        "Bearer token-2",
    ]


def test_fcm_client_renews_a_refused_access_token_once(service_account):
    account, _ = service_account
    seen, handler = _google([httpx.Response(401, json={"error": {"status": "UNAUTHENTICATED"}})])
    client = _fcm_client(account, handler)
    assert client.send("t", {}).ok
    sends = [r for r in seen if r.url.host == "fcm.googleapis.com"]
    assert [r.headers["authorization"] for r in sends] == ["Bearer token-1", "Bearer token-2"]


def test_fcm_client_reports_googles_error_code(service_account):
    account, _ = service_account

    def error(status, code, message, fields=()):
        details = [{"@type": "type.googleapis.com/google.firebase.fcm.v1.FcmError", "errorCode": code}]
        if fields:
            details.append(
                {
                    "@type": "type.googleapis.com/google.rpc.BadRequest",
                    "fieldViolations": [{"field": f, "description": "bad"} for f in fields],
                }
            )
        return httpx.Response(
            status,
            json={"error": {"code": status, "message": message, "status": "X", "details": details}},
        )

    _, handler = _google(
        [
            error(404, "UNREGISTERED", "Requested entity was not found."),
            error(400, "INVALID_ARGUMENT", "Invalid registration", ("message.token",)),
            error(400, "INVALID_ARGUMENT", "Invalid value at 'message.data'", ("message.data",)),
            error(403, "SENDER_ID_MISMATCH", "SenderId mismatch"),
            httpx.Response(502, text="Bad gateway"),
        ]
    )
    client = _fcm_client(account, handler)
    answers = [client.send("t", {}) for _ in range(5)]
    assert [(a.status, a.reason, a.token_is_dead) for a in answers] == [
        (404, "UNREGISTERED", True),
        (400, "INVALID_ARGUMENT", True),
        (400, "INVALID_ARGUMENT", False),
        (403, "SENDER_ID_MISMATCH", False),
        (502, None, False),
    ]
    # Without field details, the message tells a bad token from a bad payload.
    assert FcmResponse(
        400, "INVALID_ARGUMENT", "The registration token is not a valid FCM registration token"
    ).token_is_dead


def test_fcm_client_raises_when_google_wont_sign_it_in(service_account):
    account, _ = service_account
    client = _fcm_client(account, lambda r: httpx.Response(400, json={"error": "invalid_grant"}))
    with pytest.raises(FcmUnavailable):
        client.send("t", {})


def test_fcm_client_is_built_only_when_configured(service_account, tmp_path):
    account, _ = service_account
    key = json.dumps(
        {
            "type": "service_account",
            "project_id": "outbound-511619",
            "client_email": account.email,
            "private_key": account.private_key,
        }
    )
    assert build_fcm_client(Settings(_env_file=None)) is None
    assert build_fcm_client(Settings(_env_file=None, fcm_service_account_json="{}")) is None

    inline = build_fcm_client(Settings(_env_file=None, fcm_service_account_json=key))
    assert inline is not None
    assert inline.project_id == "outbound-511619"
    assert inline._account == account

    key_file = tmp_path / "firebase-adminsdk.json"
    key_file.write_text(key)
    from_file = build_fcm_client(
        Settings(
            _env_file=None, fcm_service_account_path=str(key_file), fcm_project_id="other-project"
        )
    )
    assert from_file is not None and from_file.project_id == "other-project"


def test_unreadable_key_files_leave_push_off_instead_of_raising(tmp_path, caplog):
    missing = str(tmp_path / "nowhere.json")
    with caplog.at_level("ERROR"):
        assert build_fcm_client(Settings(_env_file=None, fcm_service_account_path=missing)) is None
        assert (
            build_apns_client(
                Settings(
                    _env_file=None,
                    apns_key_id="KEY123",
                    apns_team_id="TEAM456",
                    apns_key_path=missing,
                )
            )
            is None
        )
    messages = [r.getMessage() for r in caplog.records]
    assert any("FCM_SERVICE_ACCOUNT_PATH" in m for m in messages)
    assert any("APNS_KEY_PATH" in m for m in messages)


def test_a_commit_still_succeeds_when_a_push_key_file_is_missing(
    session, sun, monkeypatch, tmp_path
):
    """The senders are built in the after_commit hook: a bad key path must not
    fail the request whose change was saved."""
    from app.services.apns import get_apns_client
    from app.services.fcm import get_fcm_client

    settings = Settings(
        _env_file=None,
        fcm_service_account_path=str(tmp_path / "gone.json"),
        apns_key_id="KEY123",
        apns_team_id="TEAM456",
        apns_key_path=str(tmp_path / "gone.p8"),
    )
    monkeypatch.setattr("app.services.fcm.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.apns.get_settings", lambda: settings)
    get_fcm_client.cache_clear()
    get_apns_client.cache_clear()
    monkeypatch.setattr(push, "dispatcher", push._deliver_in_background)
    try:
        _notify(session, sun)
        session.commit()
    finally:
        get_fcm_client.cache_clear()
        get_apns_client.cache_clear()
