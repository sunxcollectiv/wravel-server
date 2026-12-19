"""Credits: a user's balance, and settling a trip against it.

A trip is settled, not charged in deltas: what it owes is a pure function of
its current length, roster and schedule (app.services.pricing); what has been
paid is the net of its ledger rows. Every write to a trip settles the
difference. More owed than paid: the person making the change pays it from
their balance, or the write fails. Less owed than paid: the difference is
refunded to the trip's owner, whoever paid (so a co-organizer who chipped in
a dollar doesn't walk off with the whole refund when the trip is cancelled;
squaring that up between them is theirs to do, for now). Each refund row
still records which charge it draws down, most recent first, so who paid
what and how much of it came back is always on record. Refunds stop when
the trip locks (24h into day 1, in its own zone; see app.services.trip_lock);
after that, cutting a trip down is free but gives nothing back.

Nothing here commits; the caller owns the transaction. Every row is appended
to its user's chain (see CreditEntry), which carries the running balance, so
a balance is one row read, not a sum. Writers lock first: `settle` the trip's
row, then the payer's and owner's users (in id order), so two edits of one
trip or two writes to one balance can't interleave. The chain's constraints
back that up: a write that slipped past the lock fails instead of spending
the same balance twice, and no balance can go negative.
"""

from __future__ import annotations

import logging
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import CreditEntry, CreditEntryKind, Trip, TripMember, User
from app.security import canonical_email, email_hash
from app.services.pricing import Quote, quote, trip_days
from app.services.trip_lock import is_locked, trip_lock

if TYPE_CHECKING:
    from app.services.purchases import Purchase

logger = logging.getLogger(__name__)

# What every new account starts with; 0 for nothing.
WELCOME_CREDITS_CENTS = 2000


class CreditsError(Exception):
    pass


class InsufficientCredits(CreditsError):
    def __init__(self, price_cents: int, balance_cents: int) -> None:
        super().__init__("Not enough credits")
        self.price_cents = price_cents
        self.balance_cents = balance_cents

    @property
    def shortfall_cents(self) -> int:
        return self.price_cents - self.balance_cents


class PriceChanged(CreditsError):
    def __init__(self, expected_price_cents: int, price_cents: int) -> None:
        super().__init__("Price changed since it was quoted")
        self.expected_price_cents = expected_price_cents
        self.price_cents = price_cents


@dataclass(frozen=True)
class Settlement:
    """What settling a trip would do (or did)."""

    quote: Quote
    owed_cents: int  # the trip's price as it stands
    paid_cents: int  # net of its charges and refunds so far
    refund_window_open: bool

    @property
    def price_cents(self) -> int:
        """What the payer is charged now."""
        return max(self.owed_cents - self.paid_cents, 0)

    @property
    def refund_cents(self) -> int:
        """What goes back to the trip's owner now."""
        if not self.refund_window_open:
            return 0
        return max(self.paid_cents - self.owed_cents, 0)


def refund_cutoff(trip: Trip, now: datetime) -> datetime:
    """When the trip locks (app.services.trip_lock). Once it has, that moment
    is fixed. Until then it's worked out from the trip as it stands in the
    session. An edit is judged by the trip before it (the caller reads the
    window first and hands it to `settle`), as its quote was: one that moves
    the trip into its lock still gets the refund it was quoted, as it would
    by cutting the trip first and moving it second. The edit leaves the trip
    locked, so nothing after it is refunded."""
    if is_locked(trip, now):
        return trip.locks_at
    return trip_lock(trip).locks_at


def refund_window_open(trip: Trip, now: datetime) -> bool:
    return now < refund_cutoff(trip, now)


# The end of a user's chain: their newest row's id and running balance.
Head = tuple[uuid.UUID, int]


def _head(session: Session, user_id: uuid.UUID) -> Head | None:
    """None before the user's first row."""
    return session.execute(
        select(CreditEntry.id, CreditEntry.balance_after_cents)
        .where(CreditEntry.user_id == user_id)
        .order_by(CreditEntry.seq.desc())
        .limit(1)
    ).first()


def balance(session: Session, user_id: uuid.UUID) -> int:
    """The running balance on the user's newest row; 0 before their first."""
    head = _head(session, user_id)
    return head[1] if head is not None else 0


def lock_users(session: Session, *user_ids: uuid.UUID) -> None:
    """Locks these users' balances until commit: nothing else can add to
    their ledgers meanwhile. In id order, so two transactions locking
    overlapping sets of people can't deadlock."""
    session.execute(
        select(User.id).where(User.id.in_(set(user_ids))).order_by(User.id).with_for_update()
    )


def _append(session: Session, entry: CreditEntry, head: Head | None) -> CreditEntry:
    """Adds `entry` to its user's chain (see CreditEntry), after `head`, their
    newest row. The caller must hold the user's lock (lock_users) from before
    reading the head."""
    if head is not None:
        entry.previous_id, entry.previous_balance_cents = head
    entry.balance_after_cents = (entry.previous_balance_cents or 0) + entry.amount_cents
    session.add(entry)
    session.flush()
    return entry


@dataclass
class StatementLine:
    """One ledger row as its owner sees it: the row itself (its columns read
    straight through) and what it connects to.
    `trip` is the trip as it is now, only while it exists and the owner is
    still on it. On a refund, `refund_of_payer` is whoever paid the charge it
    draws down; on a charge, `refunded_cents` and `refunded_to` say how much
    of it has come back, and to whom (the trip's owner, who may be someone
    else)."""

    entry: CreditEntry
    trip: Trip | None = None
    refund_of_payer: User | None = None
    refunded_cents: int = 0
    refunded_to: list[User] = field(default_factory=list)

    def __getattr__(self, name: str) -> Any:
        # Only reached for names the line doesn't have: the row's columns.
        if name == "entry" or name.startswith("__"):
            raise AttributeError(name)
        return getattr(self.entry, name)


def statement(
    session: Session, user_id: uuid.UUID, *, limit: int, before_seq: int | None = None
) -> tuple[list[StatementLine], bool]:
    """A page of the user's ledger, newest first, starting after the row at
    `before_seq`. Returns the page and whether there's more."""
    query = (
        select(CreditEntry)
        .where(CreditEntry.user_id == user_id)
        .order_by(CreditEntry.seq.desc())
    )
    if before_seq is not None:
        query = query.where(CreditEntry.seq < before_seq)
    entries = list(session.scalars(query.limit(limit + 1)))
    return _lines(session, user_id, entries[:limit]), len(entries) > limit


def statement_line(session: Session, entry: CreditEntry) -> StatementLine:
    """One row of its owner's statement, e.g. a grant just made."""
    return _lines(session, entry.user_id, [entry])[0]


def _lines(
    session: Session, user_id: uuid.UUID, entries: list[CreditEntry]
) -> list[StatementLine]:
    """Fills in what each row connects to, a few queries for the whole page."""
    trips: dict[uuid.UUID, Trip] = {}
    if trip_ids := {e.trip_id for e in entries if e.trip_id is not None}:
        trips = {
            trip.id: trip
            for trip in session.scalars(
                select(Trip)
                .join(TripMember, TripMember.trip_id == Trip.id)
                .where(Trip.id.in_(trip_ids), TripMember.user_id == user_id)
            )
        }

    payers: dict[uuid.UUID, User] = {}
    if charge_ids := {e.refund_of_id for e in entries if e.refund_of_id is not None}:
        payers = dict(
            session.execute(
                select(CreditEntry.id, User)
                .join(User, User.id == CreditEntry.user_id)
                .where(CreditEntry.id.in_(charge_ids))
            ).all()
        )

    refunded: dict[uuid.UUID, int] = defaultdict(int)
    refunded_to: dict[uuid.UUID, dict[uuid.UUID, User]] = defaultdict(dict)
    charges = [e for e in entries if e.kind == CreditEntryKind.TRIP_CHARGE]
    if charges:
        # A refund carries its charge's trip, so the trip_id index finds them.
        refunds = session.execute(
            select(CreditEntry.refund_of_id, CreditEntry.amount_cents, User)
            .outerjoin(User, User.id == CreditEntry.user_id)
            .where(
                CreditEntry.trip_id.in_({c.trip_id for c in charges}),
                CreditEntry.refund_of_id.in_([c.id for c in charges]),
            )
            .order_by(CreditEntry.seq)
        )
        for charge_id, cents, recipient in refunds:
            refunded[charge_id] += cents
            if recipient is not None:
                refunded_to[charge_id].setdefault(recipient.id, recipient)

    return [
        StatementLine(
            entry=entry,
            trip=trips.get(entry.trip_id),
            refund_of_payer=payers.get(entry.refund_of_id),
            refunded_cents=refunded.get(entry.id, 0),
            refunded_to=list(refunded_to.get(entry.id, {}).values()),
        )
        for entry in entries
    ]


def paid_for(session: Session, trip_id: uuid.UUID) -> int:
    """Net spent on a trip so far: charges less refunds, as a positive number."""
    return -session.scalar(
        select(func.coalesce(func.sum(CreditEntry.amount_cents), 0)).where(
            CreditEntry.trip_id == trip_id
        )
    )


class DuplicateExternalId(CreditsError):
    def __init__(self, user_id: uuid.UUID | None) -> None:
        super().__init__("Credits with that external_id were already granted")
        self.user_id = user_id  # who has them (None: their account is gone)


def grant(
    session: Session,
    user_id: uuid.UUID,
    amount_cents: int,
    *,
    kind: CreditEntryKind = CreditEntryKind.GRANT,
    description: str | None = None,
    external_id: str | None = None,
) -> CreditEntry:
    """Credits in, for the user. With `external_id` (a receipt or reference)
    only once: if it's already on the ledger, raises DuplicateExternalId."""
    lock_users(session, user_id)
    if external_id is not None:
        holder = session.execute(
            select(CreditEntry.user_id).where(CreditEntry.external_id == external_id)
        ).first()
        if holder is not None:
            raise DuplicateExternalId(holder.user_id)
    entry = CreditEntry(
        user_id=user_id,
        kind=kind,
        amount_cents=amount_cents,
        description=description,
        external_id=external_id,
    )
    return _append(session, entry, _head(session, user_id))


def grant_welcome(session: Session, user: User) -> None:
    """The credits a new account starts with, once per inbox ever. The row is
    marked with a keyed hash of the canonical email (so jane+1@ and jane+2@
    count as jane@), and rows outlive their account, so deleting an account
    and registering again gives no more. (The hash, not the email: a deleted
    account's address isn't kept.)"""
    if not WELCOME_CREDITS_CENTS:
        return
    key = get_settings().email_hash_key
    if not key:
        logger.error("EMAIL_HASH_KEY is not set: no welcome credits for user %s", user.id)
        return
    try:
        grant(
            session,
            user.id,
            WELCOME_CREDITS_CENTS,
            description="Welcome credits",
            external_id=f"welcome:{email_hash(canonical_email(user.email), key)}",
        )
    except DuplicateExternalId:
        logger.info("User %s's email has had its welcome credits before", user.id)


class PurchaseForOtherAccount(CreditsError):
    def __init__(self) -> None:
        super().__init__("That purchase was made for another account")


class PurchaseClaimed(CreditsError):
    def __init__(self) -> None:
        super().__init__("That purchase was credited to another account")


def credit_purchase(session: Session, user_id: uuid.UUID, purchase: Purchase) -> bool:
    """Credits a verified store purchase to the user, once. Returns whether
    it was credited now (False: it already was, to them). Raises
    PurchaseForOtherAccount if the app bought it for someone else, and
    PurchaseClaimed if it was credited to someone else."""
    if purchase.app_account_token not in (None, user_id):
        raise PurchaseForOtherAccount()
    try:
        grant(
            session,
            user_id,
            purchase.amount_cents,
            kind=CreditEntryKind.PURCHASE,
            external_id=purchase.external_id,
        )
    except DuplicateExternalId as exc:
        if exc.user_id != user_id:
            raise PurchaseClaimed() from None
        return False
    return True


def settlement_for(
    session: Session,
    trip: Trip,
    *,
    days: int,
    members: int,
    now: datetime,
    window_open: bool | None = None,
) -> Settlement:
    """What settling would do for a trip of `days` and `members`, which may
    differ from the trip's current state (a quote for an edit). Reads only.
    `window_open` is whether refunds are still open, if the caller judged it
    already (before an edit); else it's judged on the trip as it stands."""
    q = quote(days, members, trip.price_schedule)
    return Settlement(
        quote=q,
        owed_cents=q.total_cents,
        paid_cents=paid_for(session, trip.id) if trip.id is not None else 0,
        refund_window_open=(
            refund_window_open(trip, now) if window_open is None else window_open
        ),
    )


def settle(
    session: Session,
    trip: Trip,
    payer: User,
    *,
    now: datetime,
    expected_price_cents: int | None = None,
    window_open: bool | None = None,
) -> Settlement:
    """Bring the trip's payments in line with its price, as it stands in the
    session (call after applying the edit, before committing). Charges the
    payer, or refunds the owner, as needed. With `expected_price_cents`,
    refuses if the charge isn't what the caller was quoted. With
    `window_open`, refunds are open or not as the caller judged before the
    edit (see refund_cutoff), not by where the edit leaves the trip."""
    # Locks, in a fixed order: the trip, then everyone whose ledger this may
    # write to. The first also flushes a brand-new trip so its row exists.
    session.execute(select(Trip.id).where(Trip.id == trip.id).with_for_update())
    lock_users(session, payer.id, trip.owner_id)
    outcome = settlement_for(
        session,
        trip,
        days=trip_days(trip.start_date, trip.end_date),
        members=len(trip.members),
        now=now,
        window_open=window_open,
    )
    if expected_price_cents is not None and expected_price_cents != outcome.price_cents:
        raise PriceChanged(expected_price_cents, outcome.price_cents)
    if outcome.price_cents > 0:
        head = _head(session, payer.id)
        available = head[1] if head is not None else 0
        if available < outcome.price_cents:
            raise InsufficientCredits(outcome.price_cents, available)
        _append(
            session,
            CreditEntry(
                user_id=payer.id,
                trip_id=trip.id,
                kind=CreditEntryKind.TRIP_CHARGE,
                amount_cents=-outcome.price_cents,
                description=trip.title,
            ),
            head,
        )
    elif outcome.refund_cents > 0:
        _refund(session, trip, outcome.refund_cents)
    return outcome


def refund_all(session: Session, trip: Trip, *, now: datetime) -> int:
    """Everything paid for the trip goes back to its owner, if the window is
    still open. For deleting a trip. Returns what was refunded."""
    session.execute(select(Trip.id).where(Trip.id == trip.id).with_for_update())
    if not refund_window_open(trip, now):
        return 0
    paid = paid_for(session, trip.id)
    if paid > 0:
        lock_users(session, trip.owner_id)
        _refund(session, trip, paid)
    return paid


def _refund(session: Session, trip: Trip, cents: int) -> None:
    """Give `cents` back to the trip's owner, as one row per charge drawn
    down, most recent charge first. The money all goes to the owner; the
    rows say whose charge each piece came out of. The caller must hold the
    owner's lock."""
    refunded = (
        select(CreditEntry.refund_of_id, func.sum(CreditEntry.amount_cents).label("cents"))
        .where(CreditEntry.trip_id == trip.id, CreditEntry.refund_of_id.is_not(None))
        .group_by(CreditEntry.refund_of_id)
        .subquery()
    )
    charges = session.execute(
        select(CreditEntry, func.coalesce(refunded.c.cents, 0))
        .outerjoin(refunded, refunded.c.refund_of_id == CreditEntry.id)
        .where(CreditEntry.trip_id == trip.id, CreditEntry.kind == CreditEntryKind.TRIP_CHARGE)
        .order_by(CreditEntry.seq.desc())
    ).all()
    head = _head(session, trip.owner_id)
    left = cents
    for charge, already in charges:
        take = min(-charge.amount_cents - already, left)
        if take <= 0:
            continue
        refund = _append(
            session,
            CreditEntry(
                user_id=trip.owner_id,
                trip_id=trip.id,
                kind=CreditEntryKind.TRIP_REFUND,
                amount_cents=take,
                refund_of_id=charge.id,
                description=trip.title,
            ),
            head,
        )
        head = (refund.id, refund.balance_after_cents)
        left -= take
        if left == 0:
            break
    if left:
        raise CreditsError("Refund exceeds what was paid")
