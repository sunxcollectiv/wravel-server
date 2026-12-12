"""App releases, and the versions this server no longer serves.

An app says what it is on every call: `X-Wravel-Platform` (`ios` or
`android`) and `X-Wravel-App-Version` (the version people see in the store,
e.g. `1.4`). An app that sends no version is taken to be UNVERSIONED (1.0): a
build from before these headers, or one that lost them, can still be retired.
Such a build names no platform either, so that is read from the `User-Agent`
its networking library sends on its own (`platform_of`). A caller that is
neither (a browser, a script, a webhook, the admin tools) isn't an app and is
never turned away.

The store versions and what changed in each are `app_releases` rows; the
oldest version each platform still serves, and why, is its `app_cutoffs` row.
Both are kept from the admin console (/admin/app-releases, /admin/app-cutoffs).
A single release can also be blocked, with its own reason (a version found to
be broken, when the ones before it are fine); the platform's newest release
never is. An app older than its cutoff, or on a blocked version, gets 426 on
every call (`require_supported_app`
in app/api/deps.py), with what it missed: the changes of every release after
its own, newest first. The app shows that, offers the store, and lets the
person dismiss it and carry on with what's already on the phone, offline.
`GET /app/status` gives the same answer without refusing anything, so an app
can ask at launch and can also mention an update that isn't required.

Every call reads them, so each server process keeps them for up to
CACHE_SECONDS. An admin change reaches the process that made it at once and
the others within that time.

Retiring versions is also when the `version >= <date>` gates
(app/api_versions.py) that only the retired apps needed can go, in a deploy
after the cutoff is set.
"""

import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import AppCutoff, AppPlatform, AppRelease, PushDevice, PushPlatform
from app.schemas import AppReleaseNotes, AppStatus

# What an app that sends no version is taken to be.
UNVERSIONED = "1.0"

CACHE_SECONDS = 60.0


def platform_of(user_agent: str | None) -> AppPlatform | None:
    """The platform of an app that doesn't name it, from the User-Agent its
    networking library sends unasked: URLSession's "wravel/1 CFNetwork/...
    Darwin/...", OkHttp's "okhttp/5.1.0", or Android's own HTTP client's
    "Dalvik/2.1.0 (Linux; U; Android 14; ...)". None for anything else, and
    for every browser and web view: their User-Agents start with "Mozilla/"
    and name the system too ("Linux; Android 14"), and they aren't the app."""
    agent = (user_agent or "").strip().lower()
    if agent.startswith("mozilla/"):
        return None
    if "cfnetwork" in agent:
        return AppPlatform.IOS
    if agent.startswith("okhttp/") or agent.startswith("dalvik/"):
        return AppPlatform.ANDROID
    return None


def parse_version(text: str) -> tuple[int, ...]:
    """"1.4" as (1, 4). The apps use two numbers; a third is understood should
    one ever ship ("1.4.1" is after "1.4"), and trailing zeros don't count.
    Raises ValueError for anything but dot-separated numbers."""
    parts = text.split(".")
    if not 1 <= len(parts) <= 4 or not all(p.isascii() and p.isdigit() for p in parts):
        raise ValueError(f"not an app version: {text!r}")
    numbers = [int(p) for p in parts]
    while len(numbers) > 1 and numbers[-1] == 0:
        numbers.pop()
    return tuple(numbers)


def canonical_version(text: str) -> str:
    """The one way a version is stored: at least two numbers, no trailing
    zeros past them. "1.4.0" and "01.4" are "1.4"; "2" is "2.0"."""
    numbers = list(parse_version(text))
    while len(numbers) < 2:
        numbers.append(0)
    return ".".join(str(n) for n in numbers)


@dataclass(frozen=True)
class Release:
    version: str
    released: date
    changes: tuple[str, ...]
    blocked_reason: str | None


@dataclass(frozen=True)
class Cutoff:
    minimum_version: str
    reason: str


@dataclass(frozen=True)
class Snapshot:
    # Per platform, oldest first.
    releases: dict[AppPlatform, tuple[Release, ...]]
    cutoffs: dict[AppPlatform, Cutoff]


_cache: tuple[float, Snapshot] | None = None


def invalidate() -> None:
    """Forget the kept copy, so the next call reads the tables again. Called
    after every admin change."""
    global _cache
    _cache = None


def snapshot(session: Session) -> Snapshot:
    """Every release and cutoff, read at most once per CACHE_SECONDS."""
    global _cache
    now = time.monotonic()
    if _cache is not None and now - _cache[0] < CACHE_SECONDS:
        return _cache[1]
    releases: dict[AppPlatform, list[Release]] = {p: [] for p in AppPlatform}
    for row in session.scalars(select(AppRelease)):
        releases[row.platform].append(Release(row.version, row.released, tuple(row.changes), row.blocked_reason))
    cutoffs = {
        row.platform: Cutoff(row.minimum_version, row.reason)
        for row in session.scalars(select(AppCutoff))
    }
    taken = Snapshot(
        releases={
            p: tuple(sorted(rs, key=lambda r: parse_version(r.version)))
            for p, rs in releases.items()
        },
        cutoffs=cutoffs,
    )
    _cache = (now, taken)
    return taken


def store_url(platform: AppPlatform) -> str | None:
    settings = get_settings()
    if platform is AppPlatform.ANDROID:
        return f"https://play.google.com/store/apps/details?id={settings.play_package_name}"
    if settings.storekit_app_apple_id is None:
        return None
    return f"https://apps.apple.com/app/id{settings.storekit_app_apple_id}"


def status_for(session: Session, platform: AppPlatform, version: str) -> AppStatus:
    """Where an app of this version stands: current, behind, or no longer
    served, with the releases it is missing, newest first. Raises ValueError
    for a version that isn't one."""
    mine = parse_version(version)
    taken = snapshot(session)
    releases = taken.releases.get(platform, ())
    cutoff = taken.cutoffs.get(platform)
    missed = [r for r in reversed(releases) if parse_version(r.version) > mine]
    retired = cutoff is not None and mine < parse_version(cutoff.minimum_version)
    blocked = next(
        (r.blocked_reason for r in releases if parse_version(r.version) == mine), None
    )
    if blocked is not None:
        reason = blocked
    elif retired:
        reason = cutoff.reason if cutoff else None
    else:
        reason = None
    return AppStatus(
        status=(
            "update_required" if reason is not None
            else "update_available" if missed else "current"
        ),
        platform=platform,
        version=version,
        latest_version=releases[-1].version if releases else None,
        minimum_version=cutoff.minimum_version if cutoff else None,
        reason=reason,
        store_url=store_url(platform),
        releases=[
            AppReleaseNotes(version=r.version, released=r.released, changes=list(r.changes))
            for r in missed
        ],
    )


# How recently someone must have opened the app to count in an impact.
RECENT_DAYS = 30


def count_people(
    session: Session,
    platform: AppPlatform,
    now: datetime,
    turned_away: Callable[[tuple[int, ...]], bool],
) -> tuple[int, int]:
    """How many people `turned_away` picks, out of how many, judged from the
    platform's push devices seen in the last RECENT_DAYS. Each person counts
    once, by the newest version among their devices: a reinstall or a new
    simulator registers a new device and the old row stays, so rows
    overcount phones. Devices that never said their version count as 1.0, as
    their calls do. Only people who allow notifications register a device,
    so it's a lower bound."""
    newest: dict[uuid.UUID, tuple[int, ...]] = {}
    for user_id, app_version in session.execute(
        select(PushDevice.user_id, PushDevice.app_version).where(
            PushDevice.platform == PushPlatform(platform.value),
            PushDevice.last_seen_at >= now - timedelta(days=RECENT_DAYS),
        )
    ):
        try:
            version = parse_version(app_version or UNVERSIONED)
        except ValueError:
            continue  # not a version we'd understand from its calls either
        if user_id not in newest or version > newest[user_id]:
            newest[user_id] = version
    return sum(1 for v in newest.values() if turned_away(v)), len(newest)


def people_below(
    session: Session, platform: AppPlatform, minimum_version: str, now: datetime
) -> tuple[int, int]:
    """People a cutoff at `minimum_version` turns away (count_people)."""
    minimum = parse_version(minimum_version)
    return count_people(session, platform, now, lambda mine: mine < minimum)


def people_on(
    session: Session, platform: AppPlatform, version: str, now: datetime
) -> tuple[int, int]:
    """People blocking `version` turns away (count_people)."""
    exact = parse_version(version)
    return count_people(session, platform, now, lambda mine: mine == exact)
