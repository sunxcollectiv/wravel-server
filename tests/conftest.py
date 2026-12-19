import os
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, make_url, text
from sqlalchemy.orm import Session

# Settings are read when `app` is imported, and TRIP_INBOXES has no default.
os.environ["TRIP_INBOXES"] = "trips@wravel.app,trip@wravel.app"
os.environ["EMAIL_HASH_KEY"] = "test-email-hash-key"

from app.config import get_settings  # noqa: E402
from app.api.deps import get_now
from app.db import get_session
from app.main import app
from app.models import User
from app.services import credits as credits_service
from app.services import push
from app.services.credits import grant
from app.services.apns import ApnsClient, ApnsResponse
from app.services.fcm import FcmClient, FcmResponse
from app.services.google_places import (
    GooglePlaceNotFound,
    GooglePlacesClient,
    get_google_places_client,
)
from app.services.image_extraction import ImageExtractor, get_image_extractor
from app.services.mail_extraction import (
    ExtractedItem,
    Extraction,
    MailExtractor,
    get_mail_extractor,
)
from app.services.mailer import Mail, Mailer, MailNotSent, get_mailer
from app.services.resend import ResendClient, ResendError, get_resend_client
from app.services.unsplash import UnsplashClient, UnsplashPhoto, get_unsplash_client

TEST_DATABASE = "wravel_test"


@pytest.fixture(scope="session")
def engine() -> Iterator[Engine]:
    """A scratch database on the dev server, built by running the real migrations."""
    url = make_url(get_settings().database_url)
    admin = create_engine(url, isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.execute(text(f'DROP DATABASE IF EXISTS "{TEST_DATABASE}" WITH (FORCE)'))
        connection.execute(text(f'CREATE DATABASE "{TEST_DATABASE}"'))
    admin.dispose()

    test_url = url.set(database=TEST_DATABASE)
    alembic_config = Config("alembic.ini")
    alembic_config.set_main_option(
        "sqlalchemy.url", test_url.render_as_string(hide_password=False).replace("%", "%%")
    )
    command.upgrade(alembic_config, "head")

    engine = create_engine(test_url)
    yield engine
    engine.dispose()


@pytest.fixture
def session(engine: Engine) -> Iterator[Session]:
    """Each test runs inside a transaction that is rolled back afterwards;
    commits made by the app become savepoints."""
    with engine.connect() as connection:
        transaction = connection.begin()
        with Session(
            connection, join_transaction_mode="create_savepoint", expire_on_commit=False
        ) as session:
            yield session
        transaction.rollback()


class FakeGooglePlaces(GooglePlacesClient):
    def __init__(self) -> None:
        self.places: dict[str, dict[str, Any]] = {}
        self.calls: list[str] = []
        # Place Details in another language, by (place id, language), and the
        # calls asking for one.
        self.native: dict[tuple[str, str], dict[str, Any]] = {}
        self.native_calls: list[tuple[str, str]] = []
        # What search_text returns for any query; tests set it per case.
        self.search_results: list[dict[str, Any]] = []
        self.searches: list[dict[str, Any]] = []
        # What autocomplete returns for any input, and the calls it was given.
        self.predictions: list[dict[str, Any]] = []
        self.autocompletes: list[dict[str, Any]] = []
        # Geocode answers by query; a query not listed is "not found".
        self.geocodes: dict[str, dict[str, Any]] = {}
        self.geocoded: list[str] = []
        # The session token each fetch_place was given, in call order.
        self.session_tokens: list[str | None] = []

    def search_text(self, query: str, **kwargs: Any) -> list[dict[str, Any]]:
        self.searches.append({"query": query, **kwargs})
        return self.search_results

    def autocomplete(self, text: str, **kwargs: Any) -> list[dict[str, Any]]:
        self.autocompletes.append({"input": text, **kwargs})
        return self.predictions

    def geocode(self, query: str) -> dict[str, Any] | None:
        self.geocoded.append(query)
        return self.geocodes.get(query)

    def fetch_place(
        self,
        place_id: str,
        *,
        session_token: str | None = None,
        language: str = "en",
        field_mask: str | None = None,
    ) -> dict[str, Any]:
        if language != "en":
            # The second, native-language call. `calls` stays the English ones.
            self.native_calls.append((place_id, language))
            if (place_id, language) not in self.native:
                raise GooglePlaceNotFound(place_id)
            return self.native[(place_id, language)]
        self.calls.append(place_id)
        self.session_tokens.append(session_token)
        if place_id not in self.places:
            raise GooglePlaceNotFound(place_id)
        return self.places[place_id]


@pytest.fixture
def google_places() -> FakeGooglePlaces:
    return FakeGooglePlaces()


class FakeUnsplash(UnsplashClient):
    """Returns whatever photos the test puts in `results` for any query, and
    records the queries/downloads it was asked for. Defaults to no results, so
    on-demand area-photo fetching is a no-op unless a test opts in."""

    def __init__(self) -> None:
        self.results: list[UnsplashPhoto] = []
        self.queries: list[str] = []
        self.downloads: list[str | None] = []

    def search(self, query: str, *, count: int = 3) -> list[UnsplashPhoto]:
        self.queries.append(query)
        return self.results[:count]

    def trigger_download(self, download_location: str | None) -> None:
        self.downloads.append(download_location)


@pytest.fixture
def unsplash() -> FakeUnsplash:
    return FakeUnsplash()


class FakeResend(ResendClient):
    """Serves whatever the test loads into `received` (a list of email dicts,
    newest first) for both list and single-email fetch. Defaults to an empty
    inbox. Set `error` to make the list call raise, standing in for an upstream
    failure. `fetched` records which ids had their body retrieved."""

    def __init__(self) -> None:
        self.received: list[dict[str, Any]] = []
        self.error: ResendError | None = None
        self.fetched: list[str] = []

    def list_received_emails(self, *, limit=None, before=None, after=None) -> dict[str, Any]:
        if self.error:
            raise self.error
        data = self.received if limit is None else self.received[:limit]
        return {"object": "list", "has_more": False, "data": data}

    def get_received_email(self, email_id: str, *, html_format=None) -> dict[str, Any]:
        self.fetched.append(email_id)
        for email in self.received:
            if email.get("id") == email_id:
                return email
        raise ResendError(f"Resend returned 404: {email_id} not found")


@pytest.fixture
def resend() -> FakeResend:
    return FakeResend()


class FakeMailExtractor(MailExtractor):
    """Returns a canned Extraction (a confident flight by default) and records
    its calls. Set `result` to change what it returns or `error` to make it
    raise, so tests drive the processed/rejected/failure branches without the
    real Claude call."""

    def __init__(self) -> None:
        self.result = Extraction(
            category="flight",
            confidence=0.95,
            summary="Flight to Tokyo",
            items=[ExtractedItem(kind="transit", transit_mode="flight", title="Flight to Tokyo")],
        )
        self.error: Exception | None = None
        self.calls: list[tuple[str | None, str | None]] = []
        self.to: list[str | None] = []

    def extract(self, *, subject=None, text_body=None, to=None) -> Extraction:
        self.calls.append((subject, text_body))
        self.to.append(to)
        if self.error:
            raise self.error
        return self.result


@pytest.fixture
def mail_extractor() -> FakeMailExtractor:
    return FakeMailExtractor()


class FakeImageExtractor(ImageExtractor):
    """Returns a canned Extraction (a confident flight by default) and records its
    calls. Set `result` to change what it returns or `error` to make it raise, so
    tests drive the extracted/rejected/failure branches without the real Claude
    vision call."""

    def __init__(self) -> None:
        self.result = Extraction(
            category="flight",
            confidence=0.95,
            summary="Flight to Tokyo",
            items=[ExtractedItem(kind="transit", transit_mode="flight", title="Flight to Tokyo")],
        )
        self.error: Exception | None = None
        self.calls: list[tuple[bytes, str]] = []

    def extract(self, *, data: bytes, content_type: str) -> Extraction:
        self.calls.append((data, content_type))
        if self.error:
            raise self.error
        return self.result


@pytest.fixture
def image_extractor() -> FakeImageExtractor:
    return FakeImageExtractor()


class PushRecorder:
    """Stands in for the push dispatcher: records the notification ids each
    commit hands over instead of sending them from a background thread."""

    def __init__(self) -> None:
        self.batches: list[list[uuid.UUID]] = []

    def __call__(self, notification_ids: list[uuid.UUID]) -> None:
        self.batches.append(list(notification_ids))

    @property
    def ids(self) -> list[uuid.UUID]:
        return [i for batch in self.batches for i in batch]


@pytest.fixture(autouse=True)
def trip_inbox(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test starts out taking mail for production's inbox, whatever an
    earlier test set."""
    monkeypatch.setattr(get_settings(), "trip_inboxes", "trips@wravel.app,trip@wravel.app")


@pytest.fixture(autouse=True)
def app_release_cache() -> Iterator[None]:
    """Every test reads app releases and cutoffs fresh: a copy kept from an
    earlier test would outlive its rolled-back rows."""
    from app import app_releases

    app_releases.invalidate()
    yield
    app_releases.invalidate()


@pytest.fixture(autouse=True)
def pushes(monkeypatch: pytest.MonkeyPatch) -> PushRecorder:
    """Every test: no real pushes, even with APNs keys in .env."""
    recorder = PushRecorder()
    monkeypatch.setattr(push, "dispatcher", recorder)
    return recorder


class FakeApns(ApnsClient):
    """Records what it was asked to send. Set `responses[token]` to make a
    token get that answer from "Apple" (default: accepted), or put an exception
    there to make the send fail outright."""

    def __init__(self) -> None:
        self.topic = "app.wravel"
        self.sent: list[tuple[str, dict[str, Any], str | None]] = []
        self.responses: dict[str, ApnsResponse | Exception] = {}

    def send(self, device_token, payload, *, collapse_key=None) -> ApnsResponse:
        self.sent.append((device_token, payload, collapse_key))
        response = self.responses.get(device_token, ApnsResponse(200))
        if isinstance(response, Exception):
            raise response
        return response


@pytest.fixture
def apns() -> FakeApns:
    return FakeApns()


class FakeFcm(FcmClient):
    """Records what it was asked to send. Set `responses[token]` to make a
    token get that answer from "Google" (default: accepted), or put an
    exception there to make the send fail outright."""

    def __init__(self) -> None:
        self.project_id = "outbound-511619"
        self.sent: list[tuple[str, dict[str, str], str | None]] = []
        self.responses: dict[str, FcmResponse | Exception] = {}

    def send(self, device_token, data, *, collapse_key=None) -> FcmResponse:
        self.sent.append((device_token, data, collapse_key))
        response = self.responses.get(device_token, FcmResponse(200))
        if isinstance(response, Exception):
            raise response
        return response


@pytest.fixture
def fcm() -> FakeFcm:
    return FakeFcm()


class FakeMailer(Mailer):
    """Keeps what would have been emailed. Set `fail` to make sending fail."""

    def __init__(self) -> None:
        self.sent: list[Mail] = []
        self.fail = False

    def send(self, mail: Mail) -> None:
        if self.fail:
            raise MailNotSent("fake failure")
        self.sent.append(mail)

    def code_for(self, email: str) -> str:
        """The code in the last email to `email`."""
        mail = next(m for m in reversed(self.sent) if m.to == email.lower())
        return mail.subject.split()[0]


@pytest.fixture
def mailer() -> FakeMailer:
    return FakeMailer()


# Before JAPAN_TRIP starts, for tests that move its start date or day 1:
# the default clock is past it, so it has locked (app.services.trip_lock).
BEFORE_JAPAN = datetime(2026, 3, 1, 12, tzinfo=UTC)


class Clock:
    """The server's idea of "now", pinned so tests don't rot: set `now` to
    move it (e.g. past a trip's refund cutoff)."""

    def __init__(self) -> None:
        self.now = datetime(2026, 11, 3, 12, tzinfo=UTC)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def client(
    session: Session,
    clock: Clock,
    google_places: FakeGooglePlaces,
    unsplash: FakeUnsplash,
    resend: FakeResend,
    mail_extractor: FakeMailExtractor,
    image_extractor: FakeImageExtractor,
    mailer: FakeMailer,
) -> Iterator[TestClient]:
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[get_now] = lambda: clock.now
    app.dependency_overrides[get_google_places_client] = lambda: google_places
    app.dependency_overrides[get_unsplash_client] = lambda: unsplash
    app.dependency_overrides[get_resend_client] = lambda: resend
    app.dependency_overrides[get_mail_extractor] = lambda: mail_extractor
    app.dependency_overrides[get_image_extractor] = lambda: image_extractor
    app.dependency_overrides[get_mailer] = lambda: mailer
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


PASSWORD = "correct horse battery"


class AuthHeaders(dict[str, str]):
    """Headers for acting as a user, plus who they are for use in request bodies."""

    user_id: str
    email: str
    display_name: str


# Enough for any trip a test makes (a 7-day trip is $8), granted straight
# into the ledger in place of the welcome credits; pass credits=0 to get someone who can't afford one.
STARTING_CREDITS = 100_000


@pytest.fixture
def register(client: TestClient, mailer: FakeMailer) -> Callable[..., dict[str, Any]]:
    """Registers through the API, verifying with the emailed code: the
    TokenRead body. Keyword arguments override the registration fields."""

    def _register(email: str, **fields: Any) -> dict[str, Any]:
        body = {"email": email, "password": PASSWORD, "display_name": "New", **fields}
        registered = client.post("/auth/register", json=body)
        assert registered.status_code == 202, registered.text
        verified = client.post(
            "/auth/verify-email",
            json={"email": email, "code": mailer.code_for(email), "password": body["password"]},
        )
        assert verified.status_code == 200, verified.text
        return verified.json()

    return _register


@pytest.fixture
def make_user(
    register: Callable[..., dict[str, Any]], session: Session, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., AuthHeaders]:
    """Registers and verifies a user, with exactly `credits` to spend (no
    welcome credits), and returns the auth headers for acting as them."""

    def _make(name: str, *, credits: int = STARTING_CREDITS) -> AuthHeaders:
        with monkeypatch.context() as patch:
            patch.setattr(credits_service, "WELCOME_CREDITS_CENTS", 0)
            body = register(f"{name}@example.com", display_name=name.title())
        headers = AuthHeaders(Authorization=f"Bearer {body['token']}")
        headers.user_id = body["user"]["id"]
        headers.email = body["user"]["email"]
        headers.display_name = body["user"]["display_name"]
        if credits:
            grant(session, uuid.UUID(headers.user_id), credits, description="Test credits")
        return headers

    return _make


@pytest.fixture
def grant_credits(client: TestClient, admin: AuthHeaders) -> Callable[..., dict[str, Any]]:
    """Grants credits the way staff would, through the admin API."""

    def _grant(headers: AuthHeaders, cents: int, **extra: Any) -> dict[str, Any]:
        response = client.post(
            "/admin/credits/grants",
            json={"user_id": headers.user_id, "amount_cents": cents, **extra},
            headers=admin,
        )
        assert response.status_code == 201, response.text
        return response.json()

    return _grant


@pytest.fixture
def credits_of(client: TestClient) -> Callable[..., dict[str, Any]]:
    """GET /credits as a user; keyword arguments go in the query (limit, before)."""

    def _read(headers: AuthHeaders, **params: Any) -> dict[str, Any]:
        response = client.get("/credits", params=params, headers=headers)
        assert response.status_code == 200, response.text
        return response.json()

    return _read


JAPAN_TRIP = {
    "title": "Japan",
    "start_date": "2026-04-09",
    "end_date": "2026-04-15",
}
# JAPAN_TRIP is long over; this one is a month out, so refunds are still on.
FUTURE_TRIP = {
    "title": "Lisbon",
    "start_date": "2026-12-01",
    "end_date": "2026-12-07",
    "timezone": "Europe/Lisbon",
}
CUTOFF = datetime(2026, 12, 2, tzinfo=UTC)  # when Lisbon locks: 24h in (UTC+0 in winter)


@pytest.fixture
def make_trip(client: TestClient) -> Callable[..., dict[str, Any]]:
    def _make(headers: dict[str, str], **overrides: Any) -> dict[str, Any]:
        response = client.post("/trips", json={**JAPAN_TRIP, **overrides}, headers=headers)
        assert response.status_code == 201, response.text
        return response.json()

    return _make


@pytest.fixture
def admin(make_service_token) -> AuthHeaders:
    """Bearer headers for an admin service token — how admin APIs are reached
    now that admin is machine-to-machine only (no human admins)."""
    return make_service_token("test-admin")


@pytest.fixture
def make_service_token(session: Session) -> Callable[..., AuthHeaders]:
    """Mints a ServiceToken (machine-to-machine credential, no user) and returns
    bearer headers for it, the way scripts/issue_service_token.py does."""
    from datetime import datetime

    from app.models import ServiceToken
    from app.security import hash_token, new_token

    def _make(
        name: str = "svc", *, is_admin: bool = True, expires_at: datetime | None = None
    ) -> AuthHeaders:
        raw = new_token()
        session.add(
            ServiceToken(
                name=name, token_hash=hash_token(raw), is_admin=is_admin, expires_at=expires_at
            )
        )
        session.flush()
        return AuthHeaders(Authorization=f"Bearer {raw}")

    return _make


@pytest.fixture
def add_member(client: TestClient) -> Callable[..., dict[str, Any]]:
    """Adds `guest` to a trip by email as `organizer`. Returns the membership."""

    def _add(
        trip_id: str, organizer: dict[str, str], guest: AuthHeaders, role: str = "member"
    ) -> dict[str, Any]:
        payload = {"email": guest.email, "role": role}
        added = client.post(f"/trips/{trip_id}/members", json=payload, headers=organizer)
        assert added.status_code == 201, added.text
        return added.json()

    return _add


@pytest.fixture
def set_role(client: TestClient) -> Callable[..., dict[str, Any]]:
    """Changes one person's role by PATCHing the trip's whole roster, the way a
    client edits members. Returns the updated trip."""

    def _set(trip_id: str, organizer: dict[str, str], email: str, role: str) -> dict[str, Any]:
        trip = client.get(f"/trips/{trip_id}", headers=organizer).json()
        roster = [
            {"email": m["email"], "role": role if m["email"] == email else m["role"]}
            for m in trip["members"]
        ]
        response = client.patch(f"/trips/{trip_id}", json={"members": roster}, headers=organizer)
        assert response.status_code == 200, response.text
        return response.json()

    return _set
