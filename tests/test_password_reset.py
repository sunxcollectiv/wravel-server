"""Resetting a forgotten password with an emailed link that opens the app."""

import re
from datetime import timedelta

from sqlalchemy import select

from app.config import get_settings
from app.models import PasswordReset, PushDevice
from tests.conftest import PASSWORD


def _forgot(client, email="sun@example.com"):
    return client.post("/auth/forgot-password", json={"email": email})


def _token(mailer):
    """The token in the last reset link emailed."""
    mail = next(m for m in reversed(mailer.sent) if m.subject == "Reset your Wravel password")
    return re.search(r"/reset-password#token=([\w-]+)", mail.text).group(1)


def _reset(client, token, password="a new password"):
    return client.post("/auth/reset-password", json={"token": token, "password": password})


def test_a_reset_link_sets_a_new_password_and_signs_out_everywhere(
    client, make_user, mailer, session
):
    sun = make_user("sun")
    phone = {"platform": "ios", "token": "a" * 64}
    assert client.post("/notifications/devices", json=phone, headers=sun).status_code in (200, 201)
    sent = len(mailer.sent)
    assert _forgot(client).status_code == 204
    [mail] = mailer.sent[sent:]
    assert mail.to == "sun@example.com"
    # One link, in both parts, on this server and with the token after the #.
    link = re.search(r"\S+/reset-password#token=[\w-]+", mail.text).group(0)
    assert link.startswith(get_settings().public_url)
    assert link in mail.html
    assert "30 minutes" in mail.text

    reset = _reset(client, _token(mailer))
    assert reset.status_code == 200, reset.text
    assert client.get("/users/me", headers={"Authorization": f"Bearer {reset.json()['token']}"}).status_code == 200
    # Every other device is signed out and stops getting pushes, and the
    # account is told.
    assert client.get("/users/me", headers=sun).status_code == 401
    assert session.scalars(select(PushDevice)).all() == []
    assert mailer.sent[-1].subject == "Your Wravel password was changed"

    login = {"email": "sun@example.com", "password": "a new password"}
    assert client.post("/auth/login", json=login).status_code == 200
    assert client.post("/auth/login", json={**login, "password": PASSWORD}).status_code == 401


def test_a_link_works_once_only_while_fresh_and_only_the_latest(client, make_user, mailer, clock):
    make_user("sun")
    _forgot(client)
    first = _token(mailer)
    clock.now += timedelta(minutes=1)
    _forgot(client)
    second = _token(mailer)
    assert _reset(client, first).status_code == 400

    clock.now += timedelta(minutes=30)
    expired = _reset(client, second)
    assert expired.status_code == 400
    assert "Ask for a new one" in expired.json()["detail"]

    _forgot(client)
    third = _token(mailer)
    assert _reset(client, third).status_code == 200
    assert _reset(client, third, "another password").status_code == 400
    assert _reset(client, "made-up").status_code == 400


def test_asking_reveals_nothing(client, make_user, mailer):
    make_user("sun")
    # An account that hasn't verified registers again instead.
    client.post("/auth/register", json={"email": "moon@example.com", "password": PASSWORD, "display_name": "Moon"})
    sent = len(mailer.sent)
    for email in ("nobody@example.com", "moon@example.com"):
        assert _forgot(client, email).status_code == 204
    assert len(mailer.sent) == sent


def test_one_link_a_minute_and_ten_a_day(client, make_user, mailer, clock):
    make_user("sun")
    sent = len(mailer.sent)
    _forgot(client)
    assert _forgot(client).status_code == 204
    assert len(mailer.sent) == sent + 1
    for _ in range(9):
        clock.now += timedelta(minutes=1)
        _forgot(client)
    assert len(mailer.sent) == sent + 10

    clock.now += timedelta(minutes=1)
    assert _forgot(client).status_code == 204
    assert len(mailer.sent) == sent + 10
    clock.now += timedelta(days=1)
    _forgot(client)
    assert len(mailer.sent) == sent + 11


def test_an_email_that_fails_can_be_retried_at_once(client, make_user, mailer, session):
    make_user("sun")
    mailer.fail = True
    assert _forgot(client).status_code == 503
    assert session.scalar(select(PasswordReset)).links_sent == 0
    mailer.fail = False
    assert _forgot(client).status_code == 204
    assert _reset(client, _token(mailer)).status_code == 200


def test_the_new_password_needs_the_usual_length(client, make_user, mailer):
    make_user("sun")
    _forgot(client)
    assert _reset(client, _token(mailer), "short").status_code == 422


def test_nothing_typed_at_registration_is_in_the_email(client, register, mailer):
    register("sun@example.com", display_name="<a href='https://scam.example'>Claim your prize</a>")
    _forgot(client)
    mail = mailer.sent[-1]
    for part in (mail.subject, mail.text, mail.html):
        assert "scam" not in part and "prize" not in part


# --- what opens the apps ---


def test_ios_opens_reset_links_in_the_app(client):
    aasa = client.get("/.well-known/apple-app-site-association")
    assert aasa.status_code == 200
    assert aasa.headers["content-type"] == "application/json"
    assert aasa.json() == {
        "applinks": {
            "details": [
                {"appIDs": ["D5AQ745Q3D.app.wravel"], "components": [{"/": "/reset-password"}]}
            ]
        }
    }


def test_android_opens_them_once_its_certificate_is_set(client, monkeypatch):
    assert client.get("/.well-known/assetlinks.json").json() == []
    monkeypatch.setattr(get_settings(), "android_cert_fingerprints", "ab:cd, EF:01")
    [statement] = client.get("/.well-known/assetlinks.json").json()
    assert statement["target"] == {
        "namespace": "android_app",
        "package_name": "app.wravel",
        "sha256_cert_fingerprints": ["AB:CD", "EF:01"],
    }


def test_a_browser_is_offered_the_app(client):
    page = client.get("/reset-password")
    assert page.status_code == 200
    assert page.headers["cache-control"] == "no-store"
    assert page.headers["x-frame-options"] == "DENY"
    assert 'href="wravel://reset-password"' in page.text
    assert "window.location.hash" in page.text
