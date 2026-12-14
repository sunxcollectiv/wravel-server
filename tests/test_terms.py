import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from app.models import User

SUN = {"email": "sun@example.com", "password": "correct horse battery", "display_name": "Sun"}


@pytest.fixture(autouse=True)
def real_time(clock):
    """The database refuses versions in force before its own now(), so the
    app's clock starts at the real time here, not the pinned one."""
    clock.now = datetime.now(UTC)


def _publish(client, admin, title, *, effective_at=None, body=None):
    payload = {"title": title, "body": body or f"# {title}\n\nThe text."}
    if effective_at is not None:
        payload["effective_at"] = effective_at.isoformat()
    response = client.post("/admin/terms", json=payload, headers=admin)
    assert response.status_code == 201, response.text
    return response.json()


def _created_at(session, headers, when):
    user = session.get(User, uuid.UUID(headers.user_id))
    user.created_at = when
    session.flush()


def test_no_terms_yet(client):
    assert client.get("/terms").status_code == 404
    assert client.get("/terms/versions").json() == []


def test_current_terms_need_no_sign_in(client, admin, clock):
    published = _publish(client, admin, "Terms of Service")

    current = client.get("/terms")
    assert current.status_code == 200
    body = current.json()
    assert body["id"] == published["id"]
    assert body["title"] == "Terms of Service"
    assert body["body"].startswith("# Terms of Service")
    assert set(body) == {"id", "effective_at", "title", "body"}


def test_the_version_in_force_at_a_time(client, admin, clock):
    start = clock.now
    first = _publish(client, admin, "v1")
    clock.now = start + timedelta(days=30)
    second = _publish(client, admin, "v2")

    def at(when):
        return client.get("/terms", params={"at": when.isoformat()})

    assert at(start - timedelta(seconds=1)).status_code == 404
    assert at(start).json()["id"] == first["id"]
    assert at(start + timedelta(days=29)).json()["id"] == first["id"]
    assert at(start + timedelta(days=30)).json()["id"] == second["id"]
    assert client.get("/terms").json()["id"] == second["id"]
    # A time without a zone is ambiguous.
    assert client.get("/terms", params={"at": "2026-11-03T12:00:00"}).status_code == 422


def test_scheduled_versions_stay_hidden_until_they_take_effect(client, admin, clock):
    current = _publish(client, admin, "v1")
    later = _publish(client, admin, "v2", effective_at=clock.now + timedelta(days=7))

    assert client.get("/terms").json()["id"] == current["id"]
    assert [v["id"] for v in client.get("/terms/versions").json()] == [current["id"]]
    assert client.get(f"/terms/versions/{later['id']}").status_code == 404

    clock.now += timedelta(days=7)
    assert client.get("/terms").json()["id"] == later["id"]
    history = client.get("/terms/versions").json()
    assert [v["id"] for v in history] == [later["id"], current["id"]]
    assert "body" not in history[0]
    assert client.get(f"/terms/versions/{later['id']}").json()["body"] == later["body"]


def test_my_terms_are_the_ones_in_force_when_i_signed_up(client, admin, make_user, session, clock):
    start = clock.now
    _publish(client, admin, "v1")
    clock.now = start + timedelta(days=30)
    _publish(client, admin, "v2")

    early = make_user("early")
    late = make_user("late")
    before = make_user("before")
    _created_at(session, early, start + timedelta(days=1))
    _created_at(session, late, start + timedelta(days=31))
    _created_at(session, before, start - timedelta(days=1))

    assert client.get("/users/me/terms", headers=early).json()["title"] == "v1"
    assert client.get("/users/me/terms", headers=late).json()["title"] == "v2"
    assert client.get("/users/me/terms", headers=before).status_code == 404
    assert client.get("/users/me/terms").status_code == 401


def test_taking_over_an_unverified_account_agrees_anew(client, session, clock):
    client.post("/auth/register", json={**SUN, "display_name": "Squatter"})
    user = session.scalar(select(User).where(User.email == "sun@example.com"))
    long_ago = clock.now - timedelta(days=365)
    user.created_at = long_ago
    session.flush()

    clock.now += timedelta(minutes=1)
    assert client.post("/auth/register", json=SUN).status_code == 202
    session.refresh(user)
    assert user.created_at > long_ago


def test_terms_in_force_cant_change(client, admin, clock):
    current = _publish(client, admin, "v1")
    url = f"/admin/terms/{current['id']}"

    assert client.patch(url, json={"body": "Changed"}, headers=admin).status_code == 409
    assert client.delete(url, headers=admin).status_code == 409
    assert client.get("/terms").json()["body"] == current["body"]


def test_scheduled_terms_can_be_edited_and_withdrawn(client, admin, clock):
    later = _publish(client, admin, "v2", effective_at=clock.now + timedelta(days=7))
    url = f"/admin/terms/{later['id']}"

    edited = client.patch(
        url,
        json={"body": "Fixed a typo", "effective_at": (clock.now + timedelta(days=14)).isoformat()},
        headers=admin,
    )
    assert edited.status_code == 200
    assert edited.json()["body"] == "Fixed a typo"
    assert client.patch(url, json={"title": None}, headers=admin).status_code == 422

    assert client.delete(url, headers=admin).status_code == 204
    assert client.get("/admin/terms", headers=admin).json() == []


def test_terms_cant_be_backdated(client, admin, clock):
    past = (clock.now - timedelta(minutes=1)).isoformat()
    response = client.post(
        "/admin/terms", json={"title": "v1", "body": "Text", "effective_at": past}, headers=admin
    )
    assert response.status_code == 422

    later = _publish(client, admin, "v2", effective_at=clock.now + timedelta(days=7))
    moved = client.patch(f"/admin/terms/{later['id']}", json={"effective_at": past}, headers=admin)
    assert moved.status_code == 422


def test_two_versions_cant_take_effect_at_once(client, admin, clock):
    when = clock.now + timedelta(days=7)
    _publish(client, admin, "v2", effective_at=when)
    response = client.post(
        "/admin/terms",
        json={"title": "v2 again", "body": "Text", "effective_at": when.isoformat()},
        headers=admin,
    )
    assert response.status_code == 409


def test_admin_lists_every_version_and_needs_admin(client, admin, make_user, clock):
    current = _publish(client, admin, "v1")
    later = _publish(client, admin, "v2", effective_at=clock.now + timedelta(days=7))

    listed = client.get("/admin/terms", headers=admin).json()
    assert [v["id"] for v in listed] == [later["id"], current["id"]]

    sun = make_user("sun")
    assert client.get("/admin/terms", headers=sun).status_code == 403
    assert client.post("/admin/terms", json={"title": "x", "body": "y"}, headers=sun).status_code == 403


def test_browsers_on_other_sites_can_read_the_terms(client, admin, make_user):
    origin = {"Origin": "https://wravel.app"}
    # Errors too, so a page can tell there are none yet.
    assert client.get("/terms", headers=origin).headers["access-control-allow-origin"] == "*"
    _publish(client, admin, "v1")
    for path in ("/terms", "/terms/versions"):
        response = client.get(path, headers=origin)
        assert response.status_code == 200
        assert response.headers["access-control-allow-origin"] == "*"

    preflight = client.options(
        "/terms",
        headers={
            **origin,
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "X-Wravel-API-Version",
        },
    )
    assert preflight.status_code == 204
    assert preflight.headers["access-control-allow-origin"] == "*"
    assert "X-Wravel-API-Version" in preflight.headers["access-control-allow-headers"]


def test_only_the_public_terms_are_open_to_other_sites(client, admin, make_user):
    origin = {"Origin": "https://wravel.app"}
    sun = make_user("sun")
    for path, headers in (
        ("/users/me/terms", sun),
        ("/admin/terms", admin),
        ("/users/me", sun),
        ("/termsandmore", {}),
    ):
        response = client.get(path, headers={**origin, **headers})
        assert "access-control-allow-origin" not in response.headers, path


def _refused(session, sql, **params):
    """Runs `sql` in a savepoint: the database's reason for refusing it, or
    None."""
    savepoint = session.begin_nested()
    try:
        session.execute(text(sql), params)
    except DBAPIError as exc:
        savepoint.rollback()
        return str(exc.orig)
    savepoint.rollback()
    return None


def test_the_database_holds_versions_in_force_too(client, admin, session, clock):
    current = _publish(client, admin, "v1")
    later = _publish(client, admin, "v2", effective_at=clock.now + timedelta(days=7))
    in_force = {"id": current["id"]}
    scheduled = {"id": later["id"]}

    in_force_refusal = "is in force and can't change"
    update = "UPDATE terms_versions SET body = 'x' WHERE id = :id"
    assert in_force_refusal in _refused(session, update, **in_force)
    delete = "DELETE FROM terms_versions WHERE id = :id"
    assert in_force_refusal in _refused(session, delete, **in_force)
    assert "can't be emptied" in _refused(session, "TRUNCATE terms_versions")
    assert "in the past" in _refused(
        session,
        "INSERT INTO terms_versions (id, effective_at, title, body)"
        " VALUES (gen_random_uuid(), now() - interval '1 day', 'old', 'x')",
    )
    assert "in the past" in _refused(
        session,
        "UPDATE terms_versions SET effective_at = now() - interval '1 day' WHERE id = :id",
        **scheduled,
    )

    # A scheduled version is still free to change, by hand as by the API.
    fix = "UPDATE terms_versions SET body = 'fixed' WHERE id = :id"
    assert _refused(session, fix, **scheduled) is None
    assert _refused(session, delete, **scheduled) is None
