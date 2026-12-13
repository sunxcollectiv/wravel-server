"""Push notifications: getting a new inbox row onto the user's phone.

`notify` queues the ids of the rows it wrote on the session (`queue`). Nothing
goes out until that session commits: an after_commit hook hands the ids to the
dispatcher, which delivers them on a background thread with its own session,
so the request never waits on Apple or Google. A rollback drops the queue, and delivery
re-reads each row by id anyway, so nothing is ever pushed for a row that
didn't land.

Delivery (`deliver`) sends each row that's due to the user's devices if they
have push on for its category: iOS devices through APNs, with their unread
count as the badge, and Android devices through FCM, as a data message the app
draws itself. It forgets device tokens Apple or Google say are dead. Failures
are logged, never raised: the inbox row is the record, a push is only a nudge.
Each platform is pushed to only if its sender is configured.

Web push isn't sent. Scheduled rows (a future visible_at) and announcements
aren't pushed: they need a scheduler and a fan-out job.
"""

import logging
import uuid
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from sqlalchemy import delete, event, func, select
from sqlalchemy.orm import Session, SessionTransaction

from app.db import SessionLocal
from app.models import (
    Notification,
    NotificationChannel,
    PushDevice,
    PushPlatform,
    Trip,
    User,
)
from app.services.apns import ApnsClient, get_apns_client
from app.services.fcm import FcmClient, FcmUnavailable, get_fcm_client

logger = logging.getLogger(__name__)

_QUEUE_KEY = "pending_push_notification_ids"

# Keeps the payload well under APNs' and FCM's 4 KB; the full text is in the inbox.
BODY_MAX_CHARS = 1000


def queue(session: Session, notification_ids: Iterable[uuid.UUID]) -> None:
    """Push these notifications once `session` commits."""
    session.info.setdefault(_QUEUE_KEY, []).extend(notification_ids)


@event.listens_for(Session, "after_commit")
def _send_queued(session: Session) -> None:
    ids = session.info.pop(_QUEUE_KEY, None)
    if ids:
        dispatcher(ids)


@event.listens_for(Session, "after_soft_rollback")
def _drop_queued(session: Session, previous_transaction: SessionTransaction) -> None:
    # Only a rollback of the whole transaction. A savepoint rolling back keeps
    # the queue; delivery skips the ids of rows that went with it.
    if previous_transaction.parent is None:
        session.info.pop(_QUEUE_KEY, None)


# --- dispatch ---


_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="push")


def _deliver_in_background(notification_ids: list[uuid.UUID]) -> None:
    apns = get_apns_client()
    fcm = get_fcm_client()
    if apns is None and fcm is None:
        return  # push isn't configured

    def run() -> None:
        try:
            with SessionLocal() as session:
                deliver(session, notification_ids, apns, fcm)
        except Exception:
            logger.exception("push delivery failed for %s", notification_ids)

    _executor.submit(run)


# Called with the ids a commit queued. Tests swap it for a recorder.
dispatcher: Callable[[list[uuid.UUID]], None] = _deliver_in_background


# --- delivery ---


# The notification category for pushes about a trip. iOS registers a content
# extension (the rich card) and its actions under this name; Android draws the
# expanded card with Mark as Read and Dismiss for it.
TRIP_CATEGORY = "TRIP_ACTIVITY"


def payload(
    notification: Notification, badge: int, trip_title: str | None = None
) -> dict[str, Any]:
    """What the app gets: the alert, the badge, and the ids it opens on tap.
    A push about a trip also names the iOS category for the rich card, with
    the trip's current name for it. Keys with nothing to say are left out."""
    alert = {"title": notification.title}
    if notification.body:
        alert["body"] = notification.body[:BODY_MAX_CHARS]
    aps: dict[str, Any] = {"alert": alert, "sound": "default", "badge": badge}
    content: dict[str, Any] = {"aps": aps, "notification_id": str(notification.id)}
    if notification.trip_id is not None:
        aps["category"] = TRIP_CATEGORY
        content["trip_id"] = str(notification.trip_id)
        if trip_title is not None:
            content["trip_title"] = trip_title
    if notification.trip_item_id is not None:
        content["trip_item_id"] = str(notification.trip_item_id)
    return content


def android_payload(notification: Notification, trip_title: str | None = None) -> dict[str, str]:
    """The data message the Android app gets: it draws the notification
    itself, also while it's open, so there's no `notification` block. FCM
    data values are strings only. A push about a trip names the category for
    the expanded card, with the trip's current name. No badge: Android has no
    count to set. Keys with nothing to say are left out."""
    data = {"title": notification.title, "notification_id": str(notification.id)}
    if notification.body:
        data["body"] = notification.body[:BODY_MAX_CHARS]
    if notification.trip_id is not None:
        data["category"] = TRIP_CATEGORY
        data["trip_id"] = str(notification.trip_id)
        if trip_title is not None:
            data["trip_title"] = trip_title
    if notification.trip_item_id is not None:
        data["trip_item_id"] = str(notification.trip_item_id)
    return data


def deliver(
    session: Session,
    notification_ids: Iterable[uuid.UUID],
    apns: ApnsClient | None,
    fcm: FcmClient | None = None,
) -> int:
    """Push each of these notifications to its owner's devices, iOS through
    `apns` and Android through `fcm` (a platform whose client is None is
    skipped); returns how many pushes Apple and Google accepted. Commits any
    pruned device tokens."""
    # Imported here: notifications imports this module to queue.
    from app.services.notifications import enabled, unread_count

    platforms = []
    if apns is not None:
        platforms.append(PushPlatform.IOS)
    if fcm is not None:
        platforms.append(PushPlatform.ANDROID)
    if not platforms:
        return 0

    notifications = list(
        session.scalars(
            select(Notification).where(
                Notification.id.in_(list(notification_ids)),
                Notification.visible_at <= func.now(),
                Notification.archived_at.is_(None),
                Notification.announcement_id.is_(None),
            )
        )
    )
    push_on = {
        category: enabled(
            session,
            {n.user_id for n in notifications if n.category == category},
            category,
            NotificationChannel.PUSH,
        )
        for category in {n.category for n in notifications}
    }
    wanted = [n for n in notifications if n.user_id in push_on[n.category]]
    if not wanted:
        return 0

    owners = {n.user_id for n in wanted}
    devices: dict[uuid.UUID, list[PushDevice]] = {}
    for device in session.scalars(
        select(PushDevice).where(
            PushDevice.user_id.in_(owners), PushDevice.platform.in_(platforms)
        )
    ):
        devices.setdefault(device.user_id, []).append(device)
    # The badge is iOS only: Android has no count to set.
    badge_owners = {
        user_id
        for user_id, theirs in devices.items()
        if any(d.platform == PushPlatform.IOS for d in theirs)
    }
    badges = {
        user.id: unread_count(session, user)
        for user in session.scalars(select(User).where(User.id.in_(badge_owners)))
    }
    # The trip's name as it is now, for the rich card's tag.
    trip_titles: dict[uuid.UUID, str] = {}
    trip_ids = {n.trip_id for n in wanted if n.trip_id is not None}
    if trip_ids:
        rows = session.execute(select(Trip.id, Trip.title).where(Trip.id.in_(trip_ids)))
        trip_titles = {trip_id: title for trip_id, title in rows}

    accepted = 0
    dead: set[uuid.UUID] = set()
    # Set when Google won't sign us in: the rest of the batch can't go out
    # either, so it isn't tried device by device.
    fcm_down = False
    for notification in wanted:
        trip_title = trip_titles.get(notification.trip_id)
        for device in devices.get(notification.user_id, []):
            if device.id in dead:
                continue
            if device.platform == PushPlatform.IOS:
                assert apns is not None
                content = payload(notification, badges[notification.user_id], trip_title)
                ok, token_is_dead = _send_apns(apns, notification, device, content)
            else:
                assert fcm is not None
                if fcm_down:
                    continue
                data = android_payload(notification, trip_title)
                try:
                    ok, token_is_dead = _send_fcm(fcm, notification, device, data)
                except FcmUnavailable as exc:
                    logger.error("No Android pushes for this batch: %s", exc)
                    fcm_down = True
                    continue
            if ok:
                accepted += 1
            elif token_is_dead:
                dead.add(device.id)
    if dead:
        session.execute(delete(PushDevice).where(PushDevice.id.in_(dead)))
        session.commit()
    return accepted


def _send_apns(
    client: ApnsClient, notification: Notification, device: PushDevice, content: dict[str, Any]
) -> tuple[bool, bool]:
    """Send one push to an iOS device; returns (accepted, token is dead)."""
    try:
        response = client.send(device.token, content, collapse_key=notification.dedupe_key)
    except Exception:
        logger.exception("APNs unreachable for device %s", device.id)
        return False, False
    if not response.ok and not response.token_is_dead:
        if response.reason == "DeviceTokenNotForTopic":
            # The token is fine, but it belongs to another bundle id than
            # apns_topic: the server is configured for the wrong app (or the
            # device registered from an old build). Every push to it fails.
            logger.error(
                "APNs refused notification %s for device %s: DeviceTokenNotForTopic. "
                "APNS_TOPIC is %r; the token is for another bundle id",
                notification.id,
                device.id,
                client.topic,
            )
        else:
            logger.warning(
                "APNs refused notification %s for device %s: %s %s",
                notification.id,
                device.id,
                response.status,
                response.reason,
            )
    return response.ok, response.token_is_dead


def _send_fcm(
    client: FcmClient, notification: Notification, device: PushDevice, data: dict[str, str]
) -> tuple[bool, bool]:
    """Send one push to an Android device; returns (accepted, token is dead).
    Raises FcmUnavailable if Google won't sign us in."""
    try:
        response = client.send(device.token, data, collapse_key=notification.dedupe_key)
    except FcmUnavailable:
        raise
    except Exception:
        logger.exception("FCM unreachable for device %s", device.id)
        return False, False
    if not response.ok and not response.token_is_dead:
        if response.reason == "SENDER_ID_MISMATCH":
            # The token is fine, but it was issued for another Firebase project
            # than fcm_project_id: the server is configured for the wrong
            # project. Every push to it fails.
            logger.error(
                "FCM refused notification %s for device %s: SENDER_ID_MISMATCH. "
                "FCM_PROJECT_ID is %r; the token is for another Firebase project",
                notification.id,
                device.id,
                client.project_id,
            )
        elif response.status in (401, 403):
            # Our credentials, not the device: the service account can't send
            # for this project (no messaging role, the FCM API turned off, or
            # the key from another project). Every Android push fails.
            logger.error(
                "FCM refused notification %s for device %s: %s %s %s. "
                "Check the FCM service account's access to project %r",
                notification.id,
                device.id,
                response.status,
                response.reason,
                response.message,
                client.project_id,
            )
        else:
            # An INVALID_ARGUMENT that isn't about the token is a bug in the
            # message we built.
            logger.warning(
                "FCM refused notification %s for device %s: %s %s %s",
                notification.id,
                device.id,
                response.status,
                response.reason,
                response.message,
            )
    return response.ok, response.token_is_dead
