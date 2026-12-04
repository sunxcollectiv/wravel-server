from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update

from app.models import AccessToken, EmailVerification, TripMember, User
from app.services.mailer import Mail, Mailer, MailNotSent
from tests.conftest import PASSWORD

SUN = {"email": "Sun@Example.com", "password": PASSWORD, "display_name": "Sun"}


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_register_normalises_email_and_rejects_duplicates(client, register):
    first = register(SUN["email"], display_name="Sun")
    assert first["user"]["email"] == "sun@example.com"

    me = client.get("/users/me", headers=_bearer(first["token"]))
    assert me.json()["id"] == first["user"]["id"]

    duplicate = client.post("/auth/register", json={**SUN, "email": "sun@example.com"})
    assert duplicate.status_code == 409


def test_register_requires_a_reasonable_password(client):
    assert client.post("/auth/register", json={**SUN, "password": "short"}).status_code == 422
    without_password = {key: value for key, value in SUN.items() if key != "password"}
    assert client.post("/auth/register", json=without_password).status_code == 422


def test_passwords_tokens_and_codes_are_not_stored_or_returned_in_the_clear(
    client, session, mailer
):
    sent = client.post("/auth/register", json=SUN)
    assert sent.json() == {"email": "sun@example.com", "expires_at": "2026-11-03T12:15:00Z"}
    code = mailer.code_for("sun@example.com")
    assert session.scalar(select(EmailVerification.code_hash)) != code
    assert code not in sent.text

    registered = _verify(client, code).json()
    assert "password" not in str(registered["user"])
    user = session.scalar(select(User))
    assert user.password_hash.startswith("$argon2")
    assert session.scalar(select(AccessToken.token_hash)) != registered["token"]


def test_login(client, register):
    register(SUN["email"])

    # Email is matched case-insensitively, like registration.
    login = client.post("/auth/login", json={"email": "SUN@example.com", "password": PASSWORD})
    assert login.status_code == 200
    me = client.get("/users/me", headers=_bearer(login.json()["token"]))
    assert me.json()["email"] == "sun@example.com"

    wrong_password = client.post(
        "/auth/login", json={"email": "sun@example.com", "password": "nope"}
    )
    unknown_email = client.post(
        "/auth/login", json={"email": "nobody@example.com", "password": PASSWORD}
    )
    assert wrong_password.status_code == unknown_email.status_code == 401
    assert wrong_password.json() == unknown_email.json()


# --- verifying the email ---


def _verify(client, code, email="sun@example.com", password=PASSWORD):
    body = {"email": email, "code": code, "password": password}
    return client.post("/auth/verify-email", json=body)


def test_registering_emails_a_code_and_verifying_logs_in(client, mailer, session):
    assert client.post("/auth/register", json=SUN).status_code == 202
    assert session.scalar(select(AccessToken)) is None
    [mail] = mailer.sent
    assert mail.to == "sun@example.com"
    code = mailer.code_for("sun@example.com")
    assert len(code) == 6 and code.isdigit()
    assert mail.subject == f"{code} is your Wravel verification code"
    assert code in mail.text and code in mail.html
    assert "15 minutes" in mail.text and "15 minutes" in mail.html

    verified = _verify(client, code)
    assert verified.status_code == 200, verified.text
    assert client.get("/users/me", headers=_bearer(verified.json()["token"])).status_code == 200
    assert session.scalar(select(User)).email_verified_at is not None
    assert session.scalar(select(EmailVerification)) is None
    # Used up.
    assert _verify(client, code).status_code == 400


def test_an_unverified_account_cant_log_in_and_is_sent_a_code(client, mailer, clock):
    client.post("/auth/register", json=SUN)
    login = {"email": "sun@example.com", "password": PASSWORD}

    refused = client.post("/auth/login", json=login)
    assert refused.status_code == 403
    assert refused.json()["detail"]["reason"] == "email_unverified"
    assert len(mailer.sent) == 1  # the registration code still stands, inside a minute

    clock.now += timedelta(minutes=2)
    assert client.post("/auth/login", json=login).status_code == 403
    assert len(mailer.sent) == 2
    # The wrong password is still just a 401, and sends nothing.
    assert client.post("/auth/login", json={**login, "password": "nope"}).status_code == 401
    assert len(mailer.sent) == 2

    assert _verify(client, mailer.code_for("sun@example.com")).status_code == 200
    assert client.post("/auth/login", json=login).status_code == 200


def test_codes_expire_and_only_the_latest_works(client, mailer, clock):
    client.post("/auth/register", json=SUN)
    first = mailer.code_for("sun@example.com")
    clock.now += timedelta(minutes=15)
    assert _verify(client, first).status_code == 400

    assert client.post("/auth/resend-code", json={"email": "sun@example.com"}).status_code == 204
    second = mailer.code_for("sun@example.com")
    if second != first:
        assert _verify(client, first).status_code == 400
    assert _verify(client, second).status_code == 200


def test_codes_stop_working_after_five_wrong_guesses(client, mailer, clock):
    client.post("/auth/register", json=SUN)
    code = mailer.code_for("sun@example.com")
    wrong = f"{(int(code) + 1) % 10**6:06d}"
    for _ in range(5):
        assert _verify(client, wrong).status_code == 400
    assert _verify(client, code).status_code == 400

    clock.now += timedelta(minutes=1)
    client.post("/auth/resend-code", json={"email": "sun@example.com"})
    assert _verify(client, mailer.code_for("sun@example.com")).status_code == 200


def test_ten_codes_a_day_at_most(client, mailer, clock, session):
    client.post("/auth/register", json=SUN)
    resend = {"email": "sun@example.com"}
    for _ in range(9):
        clock.now += timedelta(minutes=1)
        assert client.post("/auth/resend-code", json=resend).status_code == 204
    assert len(mailer.sent) == 10

    # Asking again sends nothing and still says nothing.
    clock.now += timedelta(minutes=1)
    assert client.post("/auth/resend-code", json=resend).status_code == 204
    assert len(mailer.sent) == 10
    # Registering again is told, in words old apps show as they are, and
    # its new details are still saved.
    again = client.post("/auth/register", json={**SUN, "password": "a newer password"})
    assert again.status_code == 429
    assert again.json()["detail"] == (
        "Too many codes have been sent to this address today. Try again in 24 hours."
    )
    assert int(again.headers["Retry-After"]) == 24 * 3600 - 10 * 60
    session.rollback()  # as at the end of a request: only what was committed
    newer = {"email": "sun@example.com", "password": "a newer password"}
    assert client.post("/auth/login", json=newer).status_code == 429

    # A day after the first code, codes go out again.
    clock.now += timedelta(days=1)
    assert client.post("/auth/resend-code", json=resend).status_code == 204
    assert len(mailer.sent) == 11
    code = mailer.code_for("sun@example.com")
    assert _verify(client, code, password="a newer password").status_code == 200


def test_new_codes_dont_buy_more_than_twenty_tries_a_day(client, mailer, clock):
    client.post("/auth/register", json=SUN)

    def wrong(code):
        return f"{(int(code) + 1) % 10**6:06d}"

    for _ in range(4):
        code = mailer.code_for("sun@example.com")
        for _ in range(5):
            assert _verify(client, wrong(code)).status_code == 400
        clock.now += timedelta(minutes=1)
        client.post("/auth/resend-code", json={"email": "sun@example.com"})

    # Twenty failed tries: even the right code and password wait for the day.
    locked = _verify(client, mailer.code_for("sun@example.com"))
    assert locked.status_code == 429
    assert locked.json()["detail"].startswith("Too many tries with this address today.")
    assert "Retry-After" in locked.headers

    clock.now += timedelta(days=1)
    client.post("/auth/resend-code", json={"email": "sun@example.com"})
    assert _verify(client, mailer.code_for("sun@example.com")).status_code == 200


def test_an_email_that_fails_doesnt_count_against_the_day(client, mailer, session):
    mailer.fail = True
    for _ in range(12):
        assert client.post("/auth/register", json=SUN).status_code == 503
    pending = session.scalar(select(EmailVerification))
    assert pending.codes_sent == 0
    mailer.fail = False
    assert client.post("/auth/register", json=SUN).status_code == 202
    assert _verify(client, mailer.code_for("sun@example.com")).status_code == 200


def test_resending_is_limited_and_reveals_nothing(client, mailer, clock, register):
    client.post("/auth/register", json=SUN)
    resend = {"email": "sun@example.com"}
    assert client.post("/auth/resend-code", json=resend).status_code == 204
    assert len(mailer.sent) == 1  # once a minute at most
    clock.now += timedelta(seconds=60)
    assert client.post("/auth/resend-code", json=resend).status_code == 204
    assert len(mailer.sent) == 2

    # Unknown and already-verified emails get the same answer, and no email.
    register("verified@example.com")
    sent = len(mailer.sent)
    for email in ("nobody@example.com", "verified@example.com"):
        assert client.post("/auth/resend-code", json={"email": email}).status_code == 204
    assert len(mailer.sent) == sent


def test_registering_again_takes_over_an_unverified_account(client, mailer, session, clock):
    # Someone registers an address that isn't theirs and never verifies it.
    client.post("/auth/register", json={**SUN, "display_name": "Squatter"})
    squatter_code = mailer.code_for("sun@example.com")

    clock.now += timedelta(minutes=1)
    owner = {**SUN, "password": "the owner's own password"}
    assert client.post("/auth/register", json=owner).status_code == 202
    code = mailer.code_for("sun@example.com")
    if code != squatter_code:
        assert _verify(client, squatter_code).status_code == 400
    verified = _verify(client, code, password="the owner's own password").json()
    assert verified["user"]["display_name"] == "Sun"
    assert len(session.scalars(select(User)).all()) == 1

    login = {"email": "sun@example.com", "password": "the owner's own password"}
    assert client.post("/auth/login", json=login).status_code == 200
    assert client.post("/auth/login", json={**login, "password": PASSWORD}).status_code == 401


def test_registering_after_the_owner_doesnt_take_their_account(client, mailer, clock):
    # The owner registers; before they enter the code, someone else registers
    # the same address with a password of their own.
    client.post("/auth/register", json={**SUN, "password": "the owner's own password"})
    clock.now += timedelta(minutes=1)
    client.post("/auth/register", json={**SUN, "password": "the attacker's password"})

    # The newest code is in the owner's inbox. With the owner's password it
    # doesn't verify the attacker's account, and the attacker hasn't the code.
    code = mailer.code_for("sun@example.com")
    assert _verify(client, code, password="the owner's own password").status_code == 400
    attacker = {"email": "sun@example.com", "password": "the attacker's password"}
    assert client.post("/auth/login", json=attacker).status_code == 403

    # Registering again takes it back, and then the owner's code works.
    clock.now += timedelta(minutes=1)
    client.post("/auth/register", json={**SUN, "password": "the owner's own password"})
    code = mailer.code_for("sun@example.com")
    assert _verify(client, code, password="the owner's own password").status_code == 200
    assert client.post("/auth/login", json=attacker).status_code == 401


def test_registering_again_within_a_minute_saves_the_new_details(client, mailer, session):
    # Say a typo'd password, so they go back and register again straight away.
    client.post("/auth/register", json={**SUN, "display_name": "Typo"})
    again = {**SUN, "password": "what they meant to type", "display_name": "Sun"}
    assert client.post("/auth/register", json=again).status_code == 202
    # A request's uncommitted changes don't outlive it in production; the
    # test session would otherwise keep them for the next request.
    session.rollback()

    # No new email inside the minute: the first code stands, for the new password.
    [mail] = mailer.sent
    code = mailer.code_for("sun@example.com")
    verified = _verify(client, code, password="what they meant to type")
    assert verified.status_code == 200, verified.text
    assert verified.json()["user"]["display_name"] == "Sun"


def test_a_failed_email_can_be_retried(client, mailer):
    mailer.fail = True
    assert client.post("/auth/register", json=SUN).status_code == 503
    mailer.fail = False
    # No code was left behind to wait out: registering again sends one now.
    assert client.post("/auth/register", json=SUN).status_code == 202
    assert _verify(client, mailer.code_for("sun@example.com")).status_code == 200


def test_unverified_accounts_get_no_invitations_until_they_verify(
    client, make_user, make_trip, mailer, session
):
    sun = make_user("sun")
    trip = make_trip(sun, members=[{"email": "moon@example.com"}])

    client.post("/auth/register", json={**SUN, "email": "moon@example.com"})
    # Not found by email, and not on the trip, until it's verified.
    assert client.get("/users", params={"email": "moon@example.com"}, headers=sun).json() == []
    member = session.scalar(select(TripMember).where(TripMember.email == "moon@example.com"))
    assert member.user_id is None
    # Nor when added to a trip while unverified.
    later = make_trip(sun, members=[{"email": "moon@example.com"}])
    assert {m["email"]: m["user"] for m in later["members"]}["moon@example.com"] is None

    moon = _verify(client, mailer.code_for("moon@example.com"), "moon@example.com").json()
    session.expire_all()
    assert member.user_id is not None
    trips = client.get("/trips", headers=_bearer(moon["token"])).json()
    assert sorted(t["id"] for t in trips) == sorted([trip["id"], later["id"]])


def test_requests_without_a_valid_token_are_rejected(client, make_user):
    sun = make_user("sun")

    assert client.get("/users/me").status_code == 401
    assert client.get("/users/me", headers=_bearer("made-up")).status_code == 401
    # The old dev-only header no longer identifies anyone.
    assert client.get("/users/me", headers={"X-User-Id": sun.user_id}).status_code == 401


def test_expired_tokens_are_rejected(client, make_user, session):
    sun = make_user("sun")
    assert client.get("/users/me", headers=sun).status_code == 200

    session.execute(update(AccessToken).values(expires_at=datetime.now(UTC) - timedelta(seconds=1)))
    assert client.get("/users/me", headers=sun).status_code == 401


def test_logout_only_ends_that_login(client, make_user):
    phone = make_user("sun")
    laptop = _bearer(
        client.post(
            "/auth/login", json={"email": "sun@example.com", "password": PASSWORD}
        ).json()["token"]
    )

    assert client.post("/auth/logout", headers=phone).status_code == 204
    assert client.get("/users/me", headers=phone).status_code == 401
    assert client.get("/users/me", headers=laptop).status_code == 200


def test_nothing_a_registrant_types_is_emailed(client, mailer):
    # Anyone can register any address, so their own words would be sent from
    # our domain to a stranger.
    # (A link is refused outright; this is what's left that a name can say.)
    pitch = "Claim your prize at scam dot example"
    client.post("/auth/register", json={**SUN, "display_name": pitch})
    [mail] = mailer.sent
    for part in (mail.subject, mail.text, mail.html):
        assert "scam" not in part and "prize" not in part


def test_without_mail_from_only_a_local_server_registers(monkeypatch, caplog):
    class NoResend:
        def send_email(self, **_):
            raise AssertionError("not configured, so nothing should be sent")

    mail = Mail(to="sun@example.com", subject="123456 is your Wravel code", text="Enter 123456")
    with caplog.at_level("WARNING"):
        Mailer(NoResend(), None, "local").send(mail)
    assert "123456" in caplog.text
    with pytest.raises(MailNotSent):
        Mailer(NoResend(), None, "prod").send(mail)
