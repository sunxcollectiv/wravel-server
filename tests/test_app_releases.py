import uuid
from datetime import timedelta

import pytest

from app import app_releases
from app.config import get_settings
from app.models import PushDevice, PushPlatform

IOS = {"X-Wravel-Platform": "ios"}
ANDROID = {"X-Wravel-Platform": "android"}


def app(platform: dict[str, str], version: str) -> dict[str, str]:
    return {**platform, "X-Wravel-App-Version": version}


def add_release(client, admin, platform, version, released, *changes, expect=201):
    response = client.post(
        "/admin/app-releases",
        headers=admin,
        json={"platform": platform, "version": version, "released": released, "changes": list(changes)},
    )
    assert response.status_code == expect, response.text
    return response.json()


def set_cutoff(client, admin, platform, minimum_version, reason="Why.", expect=200):
    response = client.put(
        f"/admin/app-cutoffs/{platform}",
        headers=admin,
        json={"minimum_version": minimum_version, "reason": reason},
    )
    assert response.status_code == expect, response.text
    return response.json()


@pytest.fixture
def releases(client, admin, monkeypatch: pytest.MonkeyPatch) -> None:
    """iOS has three releases and has retired 1.0; Android has two and has
    retired nothing. Added out of order, as they might be."""
    add_release(client, admin, "ios", "1.2", "2027-03-01", "Weather on each day.")
    add_release(client, admin, "ios", "1.0", "2027-01-05", "First release.")
    add_release(client, admin, "ios", "1.1", "2027-02-01", "Every leg's departure.", "Local names.")
    add_release(client, admin, "android", "1.0", "2027-01-12", "First release.")
    add_release(client, admin, "android", "1.1", "2027-02-08", "Every leg's departure.")
    set_cutoff(client, admin, "ios", "1.1", "Older versions can't show connecting flights.")
    monkeypatch.setattr(get_settings(), "storekit_app_apple_id", 6700000001)


def test_a_retired_app_is_refused_everywhere_with_what_it_missed(client, make_user, releases):
    sun = make_user("sun")
    for method, path, headers in (
        ("GET", "/trips", sun),
        ("GET", "/users/me", sun),
        ("POST", "/auth/login", {}),  # before signing in too
        ("GET", "/health", {}),
    ):
        response = client.request(method, path, headers={**headers, **app(IOS, "1.0")})
        assert response.status_code == 426, path
    body = response.json()
    assert isinstance(body["detail"], str)
    assert body["upgrade"] == {
        "status": "update_required",
        "platform": "ios",
        "version": "1.0",
        "latest_version": "1.2",
        "minimum_version": "1.1",
        "reason": "Older versions can't show connecting flights.",
        "store_url": "https://apps.apple.com/app/id6700000001",
        # Everything since its own version, newest first.
        "releases": [
            {"version": "1.2", "released": "2027-03-01", "changes": ["Weather on each day."]},
            {
                "version": "1.1",
                "released": "2027-02-01",
                "changes": ["Every leg's departure.", "Local names."],
            },
        ],
    }
    # A version from before anything listed is retired as well.
    assert client.get("/trips", headers={**sun, **app(IOS, "0.9")}).status_code == 426


def test_app_links_are_served_to_a_retired_app(client, releases):
    """The phone fetches the link files itself, with the app's networking
    stack, so they're never version-checked; neither is the reset page."""
    from app.api.app_links import APP_PATHS
    from app.api.deps import UNCHECKED_PATHS

    swcd = {"User-Agent": "swcd (unknown version) CFNetwork/1568.200.51 Darwin/24.1.0"}
    for path in UNCHECKED_PATHS:
        response = client.get(path, headers=swcd)
        assert response.status_code == 200, path
    assert set(APP_PATHS) <= UNCHECKED_PATHS  # every page the app links open
    # Anything else from it is turned away.
    assert client.get("/health", headers=swcd).status_code == 426


def test_versions_from_the_cutoff_on_are_served(client, make_user, releases):
    sun = make_user("sun")
    for version in ("1.1", "1.1.0", "1.1.5", "1.2", "2.0", "1.10"):
        response = client.get("/trips", headers={**sun, **app(IOS, version)})
        assert response.status_code == 200, version
    # Android has no cutoff: its 1.0 is served while iOS's isn't.
    assert client.get("/trips", headers={**sun, **app(ANDROID, "1.0")}).status_code == 200


def test_callers_that_are_not_apps_are_never_refused(client, make_user, releases):
    sun = make_user("sun")
    assert client.get("/trips", headers=sun).status_code == 200
    assert client.get("/health").status_code == 200


def test_an_app_that_sends_no_version_is_1_0(client, make_user, releases):
    sun = make_user("sun")
    # Naming its platform only.
    assert client.get("/app/status", headers=IOS).json()["version"] == "1.0"
    assert client.get("/trips", headers={**sun, **IOS}).status_code == 426
    assert client.get("/trips", headers={**sun, **app(IOS, "")}).status_code == 426  # empty too
    assert client.get("/trips", headers={**sun, **ANDROID}).status_code == 200
    # Naming nothing, as builds from before these headers do: the platform is
    # read from what their networking library says it is.
    ios = {"User-Agent": "wravel/1 CFNetwork/3860.100.1 Darwin/25.0.0"}
    android = {"User-Agent": "okhttp/5.1.0"}
    assert client.get("/trips", headers={**sun, **ios}).status_code == 426
    assert client.get("/trips", headers={**sun, **android}).status_code == 200
    status = client.get("/app/status", headers=android).json()
    assert (status["platform"], status["version"]) == ("android", "1.0")
    assert status["status"] == "update_available"
    # What the app says outranks what its library says.
    current = client.get("/trips", headers={**sun, **ios, **app(IOS, "1.2")})
    assert current.status_code == 200
    # Android's own HTTP client is the app too.
    dalvik = {"User-Agent": "Dalvik/2.1.0 (Linux; U; Android 14; Pixel 8 Build/AP2A.240805.005)"}
    assert client.get("/app/status", headers=dalvik).json()["platform"] == "android"
    # A browser, a web view or a script is not an app, even on a phone.
    for agent in (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Safari/605.1.15",
        "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36",
        "Mozilla/5.0 (Linux; Android 14; Pixel 8 Build/AP2A; wv) AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/131.0.0.0 Mobile Safari/537.36",
        "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Mobile/15E148 Safari/604.1",
        "curl/8.7.1",
    ):
        assert client.get("/trips", headers={**sun, "User-Agent": agent}).status_code == 200
        assert client.get("/app/status", headers={"User-Agent": agent}).json() is None


def test_status_tells_an_app_where_it_stands_without_refusing(client, releases):
    def status(platform, version):
        response = client.get("/app/status", headers=app(platform, version))
        assert response.status_code == 200, response.text
        return response.json()

    retired = status(IOS, "1.0")
    assert retired["status"] == "update_required"
    assert [r["version"] for r in retired["releases"]] == ["1.2", "1.1"]

    behind = status(IOS, "1.1")
    assert behind["status"] == "update_available"
    assert behind["reason"] is None  # it isn't retired
    assert behind["minimum_version"] == "1.1"
    assert [r["version"] for r in behind["releases"]] == ["1.2"]

    assert status(IOS, "1.2")["status"] == "current"
    assert status(IOS, "1.2")["releases"] == []
    # A build newer than anything listed (in review, or a developer's).
    assert status(IOS, "1.3")["status"] == "current"

    android = status(ANDROID, "1.0")
    assert android["status"] == "update_available"
    assert android["minimum_version"] is None
    assert android["store_url"] == "https://play.google.com/store/apps/details?id=app.wravel"

    assert client.get("/app/status").json() is None


def test_nothing_listed_means_everyone_is_current(client):
    body = client.get("/app/status", headers=app(IOS, "1.0")).json()
    assert body["status"] == "current"
    assert body["latest_version"] is None


def test_app_headers_that_make_no_sense_are_refused(client, releases):
    for headers in (
        {"X-Wravel-App-Version": "1.2"},  # no platform, and nothing to tell it by
        app({"X-Wravel-Platform": "web"}, "1.2"),
        app(IOS, "1.2.0 (57)"),
        app(IOS, "v1.2"),
        app(IOS, "1..2"),
    ):
        assert client.get("/app/status", headers=headers).status_code == 422, headers


def test_admin_lists_releases_newest_first_with_the_cutoff(client, admin, make_user, releases):
    sun = make_user("sun")
    assert client.get("/admin/app-releases", headers=sun).status_code == 403
    listed = {p["platform"]: p for p in client.get("/admin/app-releases", headers=admin).json()}
    ios = listed["ios"]
    assert [r["version"] for r in ios["releases"]] == ["1.2", "1.1", "1.0"]
    assert ios["releases"][1]["changes"] == ["Every leg's departure.", "Local names."]
    assert ios["cutoff"]["minimum_version"] == "1.1"
    assert ios["impact"] == {
        "platform": "ios", "minimum_version": "1.1", "people_turned_away": 0, "people_total": 0,
    }
    assert listed["android"]["cutoff"] is None and listed["android"]["impact"] is None


def test_versions_are_listed_one_way_and_once(client, admin):
    added = add_release(client, admin, "ios", "1.4.0", "2027-04-01", "  Trimmed.  ")
    assert added["version"] == "1.4"
    assert added["changes"] == ["Trimmed."]
    assert add_release(client, admin, "ios", "2", "2027-05-01", "Two.")["version"] == "2.0"
    add_release(client, admin, "ios", "1.4", "2027-04-02", "Again.", expect=409)
    # Each platform has its own list.
    add_release(client, admin, "android", "1.4", "2027-04-02", "Android's.")
    for bad in (
        {"version": "v1.5"},
        {"version": "1.5 (57)"},
        {"changes": []},
        {"changes": ["  "]},
        {"platform": "web"},
    ):
        payload = {"platform": "ios", "version": "1.5", "released": "2027-06-01", "changes": ["A."]}
        response = client.post("/admin/app-releases", headers=admin, json={**payload, **bad})
        assert response.status_code == 422, bad


def test_a_new_release_and_its_notes_reach_apps_at_once(client, admin, releases):
    assert client.get("/app/status", headers=app(IOS, "1.2")).json()["status"] == "current"
    added = add_release(client, admin, "ios", "1.3", "2027-04-01", "Offline maps.")
    status = client.get("/app/status", headers=app(IOS, "1.2")).json()
    assert status["status"] == "update_available"
    assert status["releases"][0]["changes"] == ["Offline maps."]
    fixed = client.patch(
        f"/admin/app-releases/{added['id']}", headers=admin, json={"changes": ["Maps offline."]}
    )
    assert fixed.status_code == 200, fixed.text
    status = client.get("/app/status", headers=app(IOS, "1.2")).json()
    assert status["releases"][0]["changes"] == ["Maps offline."]
    nulled = client.patch(f"/admin/app-releases/{added['id']}", headers=admin, json={"changes": None})
    assert nulled.status_code == 422


def test_a_cutoff_must_be_a_listed_release(client, admin, make_user, releases):
    sun = make_user("sun")
    # 1.3 isn't in the store: nobody turned away could update to it.
    set_cutoff(client, admin, "ios", "1.3", expect=422)
    set_cutoff(client, admin, "android", "1.2", expect=422)
    # The cutoff can move, and its reason with it.
    moved = set_cutoff(client, admin, "ios", "1.2", "Weather needs 1.2.")
    assert moved["minimum_version"] == "1.2"
    response = client.get("/trips", headers={**sun, **app(IOS, "1.1")})
    assert response.status_code == 426
    assert response.json()["upgrade"]["reason"] == "Weather needs 1.2."
    # And come off, serving everyone again.
    assert client.delete("/admin/app-cutoffs/ios", headers=admin).status_code == 204
    assert client.get("/trips", headers={**sun, **app(IOS, "1.0")}).status_code == 200
    assert client.delete("/admin/app-cutoffs/ios", headers=admin).status_code == 404


def test_the_cutoff_release_cannot_be_deleted(client, admin, releases):
    listed = {p["platform"]: p for p in client.get("/admin/app-releases", headers=admin).json()}
    by_version = {r["version"]: r["id"] for r in listed["ios"]["releases"]}
    response = client.delete(f"/admin/app-releases/{by_version['1.1']}", headers=admin)
    assert response.status_code == 409
    assert client.delete(f"/admin/app-releases/{by_version['1.2']}", headers=admin).status_code == 204
    status = client.get("/app/status", headers=app(IOS, "1.1")).json()
    assert (status["status"], status["latest_version"]) == ("current", "1.1")


def _devices(session, client, clock, person, *devices, platform=PushPlatform.IOS):
    """Push devices for `person`: (app_version, days since last seen) each."""
    user_id = client.get("/users/me", headers=person).json()["id"]
    for version, days_ago in devices:
        session.add(PushDevice(
            user_id=user_id, platform=platform, token=uuid.uuid4().hex, app_version=version,
            last_seen_at=clock.now - timedelta(days=days_ago),
        ))
    session.commit()


def test_impact_counts_people_a_cutoff_would_turn_away(client, session, clock, admin, make_user, releases):
    # Each person counts once, by the newest version they've used lately.
    _devices(session, client, clock, make_user("sun"), ("1.0", 1), ("1.0", 3), ("1.0", 9))  # reinstalls
    _devices(session, client, clock, make_user("sean"), ("1.0.5", 2))
    _devices(session, client, clock, make_user("ana"), (None, 2))  # never said: 1.0
    _devices(session, client, clock, make_user("li"), ("1.0", 40), ("1.2", 1))  # updated since
    _devices(session, client, clock, make_user("max"), ("1.0", 31))  # not seen lately
    _devices(session, client, clock, make_user("kim"), ("garbage", 1))
    _devices(session, client, clock, make_user("jo"), ("1.0", 1), platform=PushPlatform.ANDROID)

    def impact(minimum_version):
        response = client.get(
            "/admin/app-cutoffs/ios/impact", headers=admin, params={"minimum_version": minimum_version}
        )
        assert response.status_code == 200, response.text
        return response.json()["people_turned_away"], response.json()["people_total"]

    # sun, sean and ana; li is on 1.2 now, max hasn't opened it in a month.
    assert impact("1.1") == (3, 4)
    assert impact("1.2.0") == (3, 4)
    assert impact("1.3") == (4, 4)
    assert impact("1.0") == (0, 4)
    bad = client.get("/admin/app-cutoffs/ios/impact", headers=admin, params={"minimum_version": "x"})
    assert bad.status_code == 422
    listed = {p["platform"]: p for p in client.get("/admin/app-releases", headers=admin).json()}
    assert listed["ios"]["impact"]["people_turned_away"] == 3


def test_other_servers_pick_up_changes_within_a_minute(client, session, admin, monkeypatch, releases):
    """A change made through another server process reaches this one when its
    copy runs out, not before."""
    from app.models import AppCutoff

    assert client.get("/app/status", headers=app(IOS, "1.1")).json()["status"] == "update_available"
    session.get(AppCutoff, "ios").minimum_version = "1.2"  # as another process would
    session.commit()
    assert client.get("/app/status", headers=app(IOS, "1.1")).json()["status"] == "update_available"
    clock = [app_releases.time.monotonic() + app_releases.CACHE_SECONDS + 1]
    monkeypatch.setattr(app_releases.time, "monotonic", lambda: clock[0])
    assert client.get("/app/status", headers=app(IOS, "1.1")).json()["status"] == "update_required"


def _ids(client, admin, platform="ios"):
    listed = {p["platform"]: p for p in client.get("/admin/app-releases", headers=admin).json()}
    return {r["version"]: r["id"] for r in listed[platform]["releases"]}


def block(client, admin, release_id, reason="1.3 can lose edits.", expect=200):
    response = client.put(
        f"/admin/app-releases/{release_id}/block", headers=admin, json={"reason": reason}
    )
    assert response.status_code == expect, response.text
    return response.json()


def test_a_blocked_version_alone_is_turned_away(client, admin, make_user, releases):
    sun = make_user("sun")
    add_release(client, admin, "ios", "1.3", "2027-04-01", "Offline maps.")
    add_release(client, admin, "ios", "1.4", "2027-04-08", "Edits are kept again.")
    ids = _ids(client, admin)
    blocked = block(client, admin, ids["1.3"])
    assert blocked["blocked_reason"] == "1.3 can lose edits."

    def calls(version):
        return client.get("/trips", headers={**sun, **app(IOS, version)}).status_code

    assert calls("1.3") == 426
    assert calls("1.3.0") == 426
    # The versions around it are served: before it, a fix of it, after it.
    assert calls("1.2") == 200
    assert calls("1.3.1") == 200
    assert calls("1.4") == 200
    upgrade = client.get("/trips", headers={**sun, **app(IOS, "1.3")}).json()["upgrade"]
    assert upgrade["reason"] == "1.3 can lose edits."
    assert upgrade["minimum_version"] == "1.1"  # the cutoff is unchanged
    assert [r["version"] for r in upgrade["releases"]] == ["1.4"]
    # Below the cutoff, the cutoff's reason still applies.
    below = client.get("/app/status", headers=app(IOS, "1.0")).json()
    assert below["reason"] == "Older versions can't show connecting flights."

    unblocked = client.delete(f"/admin/app-releases/{ids['1.3']}/block", headers=admin)
    assert unblocked.status_code == 200 and unblocked.json()["blocked_reason"] is None
    assert calls("1.3") == 200


def test_the_newest_release_cannot_be_blocked(client, admin, releases):
    ids = _ids(client, admin)
    response = client.put(
        f"/admin/app-releases/{ids['1.2']}/block", headers=admin, json={"reason": "Broken."}
    )
    assert response.status_code == 422
    assert "newest" in response.json()["detail"]
    # Once the fix is out, it can.
    add_release(client, admin, "ios", "1.3", "2027-04-01", "Fixed.")
    block(client, admin, ids["1.2"], "Broken.")
    # And the fix can't then be deleted, leaving 1.2 newest and blocked.
    fix = _ids(client, admin)["1.3"]
    assert client.delete(f"/admin/app-releases/{fix}", headers=admin).status_code == 409
    client.delete(f"/admin/app-releases/{ids['1.2']}/block", headers=admin)
    assert client.delete(f"/admin/app-releases/{fix}", headers=admin).status_code == 204
    empty = client.put(f"/admin/app-releases/{ids['1.1']}/block", headers=admin, json={"reason": ""})
    assert empty.status_code == 422


def test_block_impact_counts_people_on_that_version(client, session, clock, admin, make_user, releases):
    _devices(session, client, clock, make_user("sun"), ("1.1", 1), ("1.1.0", 2))
    _devices(session, client, clock, make_user("sean"), ("1.1.2", 1))  # a fix of it
    _devices(session, client, clock, make_user("ana"), ("1.1", 5), ("1.2", 1))  # updated since
    _devices(session, client, clock, make_user("li"), (None, 1))
    response = client.get(f"/admin/app-releases/{_ids(client, admin)['1.1']}/impact", headers=admin)
    assert response.status_code == 200, response.text
    assert response.json() == {
        "platform": "ios", "version": "1.1", "people_turned_away": 1, "people_total": 4,
    }
