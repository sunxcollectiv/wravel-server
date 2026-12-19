import uuid
from datetime import date, datetime

from fastapi import APIRouter, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.api.deps import (
    ApiVersion,
    CurrentUser,
    Now,
    OrganizerTrip,
    OwnedTrip,
    SessionDep,
    ViewableTrip,
    get_viewable_trip,
    is_organizer,
)
from app.api.trip_items import check_places, viewer, with_item_details
from app.models import (
    Area,
    Place,
    Trip,
    TripDay,
    TripGroup,
    TripItemVisibility,
    TripMember,
    TripRole,
    User,
)
from app.schemas import (
    Itinerary,
    MemberRemovalPreview,
    MemberRemovalRequest,
    OwnershipTransfer,
    TripCreate,
    TripDayRead,
    TripDayUpdate,
    TripMemberCreate,
    TripMemberRead,
    TripMemberUpdate,
    TripListEntry,
    TripQuote,
    TripRead,
    TripUpdate,
)
from app.services import credits, item_ownership, pricing
from app.services.credits import InsufficientCredits, PriceChanged, Settlement
from app.services.item_visibility import is_theirs, present_item, visible_items_for
from app.services.itinerary import build_itinerary
from app.services.trip_days import sync_trip_days
from app.services.trip_groups import group_links, my_cluster, split_primary
from app.services.trip_lock import is_locked
from app.services.trip_matching import fits, fits_dates, item_stretch
from app.services.trip_notifications import (
    TripSnapshot,
    notify_ownership_transferred,
    notify_trip_extended,
    notify_trip_updated,
)

router = APIRouter(prefix="/trips", tags=["trips"])

NOT_NULLABLE = ("title", "start_date", "end_date")


def _clean_area_ids(session: SessionDep, area_ids: list[uuid.UUID]) -> list[uuid.UUID]:
    """Dedupe (keeping order) and check every id names a real area. 404s on any
    unknown id rather than silently storing a dangling reference."""
    unique = list(dict.fromkeys(area_ids))
    if not unique:
        return []
    found = set(session.scalars(select(Area.id).where(Area.id.in_(unique))))
    missing = [str(i) for i in unique if i not in found]
    if missing:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Area(s) not found: {', '.join(missing)}")
    return unique


def _remove_members(session: SessionDep, trip: Trip, members: list[TripMember]) -> None:
    """They come off every item they were on or owned, and off the trip. An
    item left with no owner passes on, and one left with nobody goes (see
    app.services.item_ownership)."""
    if not members:
        return
    leaving = {member.id for member in members}
    touched = session.scalars(with_item_details(item_ownership.items_of(trip, leaving)))
    item_ownership.settle(session, trip, touched, gone=leaving)
    for member in members:
        trip.members.remove(member)  # delete-orphan


def _member_or_404(trip: Trip, member_id: uuid.UUID) -> TripMember:
    member = next((m for m in trip.members if m.id == member_id), None)
    if member is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Member not found")
    return member


def _new_member(session: SessionDep, trip: Trip, entry: TripMemberCreate) -> TripMember:
    """A member row for `entry`, linked to the account with that email if any.
    An unverified account isn't linked: it is when it verifies."""
    member = TripMember(
        email=entry.email,
        name=entry.name,
        role=entry.role,
        user_id=session.scalar(
            select(User.id).where(User.email == entry.email, User.email_verified_at.is_not(None))
        ),
    )
    trip.members.append(member)
    return member


def _set_members(
    session: SessionDep, trip: Trip, entries: list[TripMemberCreate], *, replace: bool
) -> None:
    """Bring the roster in line with `entries`, matched by email: listed people
    keep their row with the role given (and the name, when one is sent), new
    ones are added. With `replace`, anyone not listed is removed. The owner is
    never removed or demoted."""
    current = {member.email: member for member in trip.members}
    for entry in entries:
        member = current.get(entry.email)
        if member is None:
            _new_member(session, trip, entry)
            continue
        if member.user_id == trip.owner_id and entry.role is not TripRole.ORGANIZER:
            raise HTTPException(status.HTTP_409_CONFLICT, "The owner is always an organizer")
        member.role = entry.role
        if "name" in entry.model_fields_set:
            member.name = entry.name
    if replace:
        listed = {entry.email for entry in entries}
        _remove_members(
            session,
            trip,
            [m for m in trip.members if m.email not in listed and m.user_id != trip.owner_id],
        )


def attach_areas(session: SessionDep, trips: list[Trip]) -> None:
    """Resolve each trip's area_ids into `Area` objects (in stored order) for
    the response, and drop any id that no longer matches an area — e.g. the
    area was deleted — so stale ids never surface as blanks. A prune is written
    back only when one actually happened, so an ordinary read stays read-only.
    Batched into one lookup across all the trips given.

    This never loads or fetches photos — that's the second step. Each trip
    reports the ids of its areas with no cover yet (`areas_missing_photos`, i.e.
    no default_photo_url) so the client can render now and call
    POST /areas/refresh-photos to fill the covers."""
    wanted = {area_id for trip in trips for area_id in trip.area_ids}
    areas = (
        {
            area.id: area
            for area in session.scalars(
                select(Area).options(selectinload(Area.parent)).where(Area.id.in_(wanted))
            )
        }
        if wanted
        else {}
    )

    pruned = False
    for trip in trips:
        resolved = [areas[area_id] for area_id in trip.area_ids if area_id in areas]
        kept = [area.id for area in resolved]
        if kept != trip.area_ids:
            trip.area_ids = kept
            pruned = True
        trip.areas = resolved  # transient attribute read by TripRead
        trip.areas_missing_photos = [
            area.id for area in resolved if area.default_photo_url is None
        ]

    if pruned:
        session.commit()


@router.post("", response_model=TripRead, status_code=status.HTTP_201_CREATED)
def create_trip(payload: TripCreate, user: CurrentUser, session: SessionDep, now: Now) -> Trip:
    """The creator becomes the owner and gets an organizer membership row, so
    trip_members is the full headcount and roles live in one place; anyone in
    `members` is added alongside. A day row is made for every date, seeded
    with the timezone if one was given.

    The trip's price is charged to the creator's credits as it's made: with
    too few, nothing is created and the 402 says how much is missing (see
    POST /trips/quote to find out first)."""
    values = payload.model_dump()
    seed_timezone = values.pop("timezone")
    del values["members"]
    del values["extends_trip_id"]
    del values["expected_price_cents"]
    values["area_ids"] = _clean_area_ids(session, values["area_ids"])
    trip = Trip(**values, owner_id=user.id, price_schedule=pricing.CURRENT_SCHEDULE)
    parent = None
    with session.begin_nested():
        trip.members.append(
            TripMember(user_id=user.id, email=user.email, role=TripRole.ORGANIZER)
        )
        _set_members(session, trip, payload.members, replace=False)
        sync_trip_days(trip, seed_timezone)
        if payload.extends_trip_id is not None:
            parent = _extend(session, trip, payload.extends_trip_id, user)
        session.add(trip)
        _settle(session, trip, user, now, payload.expected_price_cents)
    if parent is not None:
        notify_trip_extended(session, parent, trip, user)
    session.commit()
    attach_areas(session, [trip])
    return trip


def _settle(
    session: SessionDep,
    trip: Trip,
    payer: User,
    now: datetime,
    expected: int | None,
    window_open: bool | None = None,
) -> Settlement:
    """Charge the caller, or refund the owner, the difference between what
    the trip now costs and what's been paid, inside the caller's savepoint
    so a refusal undoes the edit too. 402 carries the numbers the client needs to sell credits and
    retry the same request."""
    try:
        return credits.settle(
            session, trip, payer, now=now, expected_price_cents=expected, window_open=window_open
        )
    except InsufficientCredits as exc:
        raise HTTPException(
            status.HTTP_402_PAYMENT_REQUIRED,
            {
                "message": "Not enough credits",
                "price_cents": exc.price_cents,
                "balance_cents": exc.balance_cents,
                "shortfall_cents": exc.shortfall_cents,
            },
        ) from None
    except PriceChanged as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            {
                "message": "Price changed since it was quoted",
                "expected_price_cents": exc.expected_price_cents,
                "price_cents": exc.price_cents,
            },
        ) from None


def _quote(session: SessionDep, outcome: Settlement, user: User) -> TripQuote:
    q = outcome.quote
    available = credits.balance(session, user.id)
    return TripQuote(
        schedule=q.schedule,
        days=q.days,
        members=q.members,
        extra_members=q.extra_members,
        owed_cents=outcome.owed_cents,
        paid_cents=outcome.paid_cents,
        price_cents=outcome.price_cents,
        refund_cents=outcome.refund_cents,
        refund_window_open=outcome.refund_window_open,
        trip_lines=[vars(line) | {"days": line.days, "cents": line.cents} for line in q.trip_lines],
        member_lines=[
            vars(line) | {"days": line.days, "cents": line.cents} for line in q.member_lines
        ],
        balance_cents=available,
        shortfall_cents=max(outcome.price_cents - available, 0),
    )


def _headcount(owner_email: str, entries: list[TripMemberCreate]) -> int:
    """How many people a roster of `entries` plus the owner comes to, the
    way _set_members would build it (emails are lowercased and unique)."""
    return len({owner_email, *(entry.email for entry in entries)})


@router.post("/quote", response_model=TripQuote)
def quote_trip(payload: TripCreate, user: CurrentUser, session: SessionDep, now: Now) -> TripQuote:
    """What POST /trips with this body would charge, with the caller's
    balance and any shortfall, so the client can sell credits first. Nothing
    is checked besides the price: unknown areas or parent still fail on the
    real request."""
    stub = Trip(
        start_date=payload.start_date,
        end_date=payload.end_date,
        price_schedule=pricing.CURRENT_SCHEDULE,
    )
    outcome = credits.settlement_for(
        session,
        stub,
        days=pricing.trip_days(payload.start_date, payload.end_date),
        members=_headcount(user.email, payload.members),
        now=now,
    )
    return _quote(session, outcome, user)


@router.post("/{trip_id}/quote", response_model=TripQuote)
def quote_trip_update(
    payload: TripUpdate, trip: OrganizerTrip, user: CurrentUser, session: SessionDep, now: Now
) -> TripQuote:
    """What PATCH /trips/{id} with this body would charge the caller, or
    refund the trip's owner. Same rules as the edit: `members` left out
    keeps the roster as it is, and dates the edit would refuse (a locked
    start, items left behind) are refused here too, so an app asks for a
    price first and learns before confirming a charge."""
    changes = payload.model_dump(exclude_unset=True)
    start, end = _resolve_dates(trip, changes, now)
    _check_no_items_left_out(session, trip, user, start, end)
    if payload.members is None:
        members = len(trip.members)
    else:
        owner_email = next(m.email for m in trip.members if m.user_id == trip.owner_id)
        members = _headcount(owner_email, payload.members)
    outcome = credits.settlement_for(
        session, trip, days=pricing.trip_days(start, end), members=members, now=now
    )
    return _quote(session, outcome, user)


def _extend(session: SessionDep, trip: Trip, parent_id: uuid.UUID, user: User) -> Trip:
    """Link a new trip as an extension of `parent_id`. Any member of the
    parent may extend it (404 otherwise, like reading it). The two join one
    group: the parent's if it has one, else a new one that the parent joins
    too, so a standalone trip becomes a group's first member the moment it's
    extended. Its dates are free: it may overlap the parent or leave a gap,
    as a group can end up with one anyway once a trip's dates are cut."""
    parent = get_viewable_trip(parent_id, session, user)
    if parent.group is None:
        parent.group = TripGroup()
    trip.group = parent.group
    trip.extends = parent
    return parent


@router.get("", response_model=list[TripListEntry])
def list_trips(user: CurrentUser, session: SessionDep) -> list[TripListEntry]:
    """Trips the caller is on, as owner or member, one entry per journey: the
    caller's trips in one group come as a single entry, the lead trip with the
    others nested under it as `extensions`, and the entry's dates spanning
    them all. Ordered by when each journey starts."""
    member_of = select(TripMember.trip_id).where(TripMember.user_id == user.id)
    query = (
        select(Trip)
        .where(Trip.id.in_(member_of))
        .options(selectinload(Trip.members).selectinload(TripMember.user))
        .order_by(Trip.start_date, Trip.id)
    )
    trips = list(session.scalars(query))
    attach_areas(session, trips)

    clusters: dict[uuid.UUID, list[Trip]] = {}
    for trip in trips:
        clusters.setdefault(trip.group_id or trip.id, []).append(trip)
    links = group_links(session, (trip.group_id for trip in trips))
    entries = []
    for cluster in clusters.values():
        primary, extensions = split_primary(cluster, links)
        entries.append(
            TripListEntry.model_validate(
                {
                    **TripRead.model_validate(primary).model_dump(),
                    "extensions": [TripRead.model_validate(t) for t in extensions],
                    "start_date": min(t.start_date for t in cluster),
                    "end_date": max(t.end_date for t in cluster),
                }
            )
        )
    entries.sort(key=lambda entry: (entry.start_date, entry.id))
    return entries


@router.get("/{trip_id}", response_model=TripRead)
def read_trip(trip: ViewableTrip, session: SessionDep) -> Trip:
    """One trip by id, with its members and resolved areas. Any member may view."""
    attach_areas(session, [trip])
    return trip


@router.patch("/{trip_id}", response_model=TripRead)
def update_trip(
    payload: TripUpdate, trip: OrganizerTrip, user: CurrentUser, session: SessionDep, now: Now
) -> Trip:
    """Edit the trip. With `notify_members`, everyone else on it is told what
    changed (and anyone the edit adds, that they were added).

    If the edit raises the trip's price (more days, more people beyond the
    included five), the difference is charged to the caller's credits, or
    nothing changes (402). If it lowers it, the difference is refunded to
    the trip's owner, until the trip locks (24 hours into its first day);
    after that the start date can't change (409), and a cut keeps what was
    paid on the trip for later additions instead of refunding it."""
    changes = payload.model_dump(exclude_unset=True)
    area_ids = changes.pop("area_ids", None)
    changes.pop("members", None)
    changes.pop("notify_members", None)
    changes.pop("expected_price_cents", None)
    before = TripSnapshot.of(trip) if payload.notify_members else None
    start, end = _resolve_dates(trip, changes, now)
    _check_no_items_left_out(session, trip, user, start, end)
    # Refunds are judged by the trip before the edit, as its quote was.
    window_open = credits.refund_window_open(trip, now)
    with session.begin_nested():
        for field, value in changes.items():
            setattr(trip, field, value)
        if area_ids is not None:
            trip.area_ids = _clean_area_ids(session, area_ids)
        if payload.members is not None:
            _set_members(session, trip, payload.members, replace=True)
        if "start_date" in changes or "end_date" in changes:
            sync_trip_days(trip)
        _settle(session, trip, user, now, payload.expected_price_cents, window_open)
    if before is not None:
        notify_trip_updated(session, trip, user, before)
    session.commit()
    attach_areas(session, [trip])
    return trip


def _check_no_items_left_out(
    session: SessionDep, trip: Trip, user: User, start: date, end: date
) -> None:
    """409 if new dates would leave items behind: every item must fit its
    trip's dates (app.services.trip_matching), or a trip could be moved off
    the days it was used for. Only items the move itself pushes out count;
    one already outside from before the rule doesn't block it. The caller is
    told which, by id, of those they can see, and how many more they can't
    (others' private plans), so they can move or delete them first."""
    if (start, end) == (trip.start_date, trip.end_date):
        return
    stretches = ((item, item_stretch(item)) for item in trip.items)
    left_out = [
        item
        for item, stretch in stretches
        if fits(trip, stretch) and not fits_dates(start, end, stretch)
    ]
    if not left_out:
        return
    member = viewer(session, trip, user)
    shown = [
        item
        for item in left_out
        if item.visibility is not TripItemVisibility.PRIVATE or is_theirs(item, member.id)
    ]
    shown.sort(key=lambda item: (item.starts_at, str(item.id)))
    raise HTTPException(
        status.HTTP_409_CONFLICT,
        {
            "message": "Items would fall outside the trip's new dates",
            "item_ids": [str(item.id) for item in shown],
            "hidden_count": len(left_out) - len(shown),
        },
    )


def _resolve_dates(trip: Trip, changes: dict[str, object], now: datetime) -> tuple[date, date]:
    """The dates an edit would leave the trip with, or 422. Once the trip has
    locked (app.services.trip_lock) its start date is fixed, 409: otherwise a
    used trip could be moved onto new dates and planned again. Its end date
    still moves either way; cutting it gives nothing back by then (see
    app.services.credits), and adding to it is charged as usual."""
    for field in NOT_NULLABLE:
        if field in changes and changes[field] is None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"{field} cannot be null")
    start = changes.get("start_date", trip.start_date)
    end = changes.get("end_date", trip.end_date)
    if start != trip.start_date and is_locked(trip, now):
        raise HTTPException(
            status.HTTP_409_CONFLICT, "The trip has locked, so its start date can't change"
        )
    if end < start:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "end_date must be on or after start_date"
        )
    return start, end


@router.delete("/{trip_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_trip(trip: OwnedTrip, session: SessionDep, now: Now) -> None:
    """Delete a trip and everything on it (items, days, membership). Owner
    only. What was paid for it goes back to the owner if the trip is more
    than a day from starting; the ledger keeps the rows either way."""
    credits.refund_all(session, trip, now=now)
    session.delete(trip)
    session.commit()


@router.get("/{trip_id}/itinerary", response_model=Itinerary)
def read_itinerary(
    trip: ViewableTrip, user: CurrentUser, session: SessionDep, api_version: ApiVersion
) -> Itinerary:
    """Everyone's plans in one view, each item as the caller gets to see it:
    private items only if they're on them or own them, closed ones cut down
    to an outline unless they are.
    The shape of transit entries depends on the API version (see build_itinerary).

    Merged across the trip's group: every trip in it the caller is on, so any
    of them gives the same days. Each day and item says which trip it's on."""
    trips = my_cluster(session, trip, user)
    members = [viewer(session, t, user) for t in trips]
    items = session.scalars(with_item_details(visible_items_for(members)))
    return build_itinerary(
        trip,
        trips,
        list(items),
        {member.trip_id: member for member in members},
        group_links(session, [trip.group_id]),
        api_version=api_version,
    )


# --- days ---


def _days_query(trip: Trip):
    return (
        select(TripDay)
        .where(TripDay.trip_id == trip.id)
        .options(selectinload(TripDay.place).selectinload(Place.area))
        .order_by(TripDay.date)
    )


@router.get("/{trip_id}/days", response_model=list[TripDayRead])
def list_days(trip: ViewableTrip, session: SessionDep) -> list[TripDay]:
    """One entry per date of the trip, in order."""
    return list(session.scalars(_days_query(trip)))


@router.patch("/{trip_id}/days/{day}", response_model=TripDayRead)
def update_day(
    day: date, payload: TripDayUpdate, trip: OrganizerTrip, session: SessionDep
) -> TripDay:
    """Name a day, say which zones it runs in, or point it at a place. Days
    themselves come and go with the trip's dates."""
    trip_day = session.get(TripDay, (trip.id, day))
    if trip_day is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "That date isn't on the trip")
    changes = payload.model_dump(exclude_unset=True)
    if "timezones" in changes and changes["timezones"] is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "timezones cannot be null")
    check_places(session, changes)
    for field, value in changes.items():
        setattr(trip_day, field, value)
    session.commit()
    session.refresh(trip_day)
    return trip_day


# --- members ---


@router.get("/{trip_id}/members", response_model=list[TripMemberRead])
def list_members(trip: ViewableTrip, session: SessionDep) -> list[TripMember]:
    """Everyone on the trip, owner included, with or without an account."""
    query = (
        select(TripMember)
        .where(TripMember.trip_id == trip.id)
        .options(selectinload(TripMember.user))
        .order_by(TripMember.seq)
    )
    return list(session.scalars(query))


@router.post(
    "/{trip_id}/members", response_model=TripMemberRead, status_code=status.HTTP_201_CREATED
)
def add_member(
    payload: TripMemberCreate, trip: OrganizerTrip, user: CurrentUser, session: SessionDep, now: Now
) -> TripMember:
    """Adds one person by email. Linked to their account now if one exists,
    otherwise when they register; the row stays on the roster either way.
    A person beyond the included five is charged to the caller (402 if they
    can't cover it, and nobody is added)."""
    if any(member.email == payload.email for member in trip.members):
        raise HTTPException(status.HTTP_409_CONFLICT, "That email is already on the trip")
    with session.begin_nested():
        member = _new_member(session, trip, payload)
        _settle(session, trip, user, now, None)
    session.commit()
    session.refresh(member)
    return member


@router.patch("/{trip_id}/members/{member_id}", response_model=TripMemberRead)
def update_member(
    member_id: uuid.UUID, payload: TripMemberUpdate, trip: OrganizerTrip, session: SessionDep
) -> TripMember:
    """Organizers rename or re-role one person without sending the whole
    roster. Once they have an account, its own name is the one shown; a
    name set here is kept underneath. The owner is always an organizer."""
    member = _member_or_404(trip, member_id)
    changes = payload.model_dump(exclude_unset=True)
    if "role" in changes:
        if changes["role"] is None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "role cannot be null")
        if member.user_id == trip.owner_id and changes["role"] is not TripRole.ORGANIZER:
            raise HTTPException(status.HTTP_409_CONFLICT, "The owner is always an organizer")
        member.role = changes["role"]
    if "name" in changes:
        member.name = changes["name"]
    session.commit()
    session.refresh(member)
    return member


@router.post("/{trip_id}/owner", response_model=TripRead)
def transfer_ownership(
    payload: OwnershipTransfer, trip: OwnedTrip, user: CurrentUser, session: SessionDep
) -> Trip:
    """Hand the trip to another member with an account. Owner only. They're
    made an organizer if they weren't one; the old owner stays on as an
    organizer. No credits move: what was paid stays on the payers' ledgers,
    and refunds from here on go to the new owner."""
    member = _member_or_404(trip, payload.member_id)
    if member.user is None:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Only someone with an account can own the trip"
        )
    if member.user_id == trip.owner_id:
        raise HTTPException(status.HTTP_409_CONFLICT, "They already own the trip")
    member.role = TripRole.ORGANIZER
    trip.owner_id = member.user_id
    notify_ownership_transferred(session, trip, user, member.user)
    session.commit()
    session.refresh(trip)
    attach_areas(session, [trip])
    return trip


@router.delete("/{trip_id}/members/{member_id}", status_code=status.HTTP_204_NO_CONTENT)
def remove_member(
    member_id: uuid.UUID, trip: ViewableTrip, user: CurrentUser, session: SessionDep, now: Now
) -> None:
    """Organizers can remove anyone but the owner; a member can remove themself (leave).

    They come off every item they were on or owned. An item that leaves
    with no owner passes to another of its participants (or the organizers,
    if none has an account), and one that leaves with nobody on it is deleted:
    POST …/members/removal-preview says which, to warn before this. If they
    were a paid-for extra, that goes back to the trip's owner
    while the trip is more than a day from starting."""
    member = _member_or_404(trip, member_id)
    if member.user_id != user.id and not is_organizer(session, trip, user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only organizers can remove others")
    if member.user_id == trip.owner_id:
        raise HTTPException(status.HTTP_409_CONFLICT, "The owner can't be removed from their trip")
    with session.begin_nested():
        _remove_members(session, trip, [member])
        _settle(session, trip, user, now, None)
    session.commit()


@router.post("/{trip_id}/members/removal-preview", response_model=MemberRemovalPreview)
def preview_member_removal(
    payload: MemberRemovalRequest, trip: ViewableTrip, user: CurrentUser, session: SessionDep
) -> MemberRemovalPreview:
    """What removing these members (or leaving, for the caller's own row) would
    do to the trip's items, for a warning before it's done. Changes nothing.
    Organizers may ask about anyone but the owner; a member about themself.

    Items that would be deleted come back as the caller sees them today (an
    outline for a closed one that isn't theirs). Private ones they can't see
    are only counted."""
    members = [_member_or_404(trip, member_id) for member_id in dict.fromkeys(payload.member_ids)]
    if any(m.user_id != user.id for m in members) and not is_organizer(session, trip, user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only organizers can remove others")
    if any(m.user_id == trip.owner_id for m in members):
        raise HTTPException(status.HTTP_409_CONFLICT, "The owner can't be removed from their trip")
    leaving = {member.id for member in members}
    touched = session.scalars(with_item_details(item_ownership.items_of(trip, leaving)))
    outcome = item_ownership.plan(trip, touched, gone=leaving)
    caller = viewer(session, trip, user)
    shown = [
        item
        for item in outcome.deleted
        if item.visibility is not TripItemVisibility.PRIVATE or is_theirs(item, caller.id)
    ]
    return MemberRemovalPreview(
        deleted_items=[present_item(item, caller) for item in shown],
        private_deleted_count=len(outcome.deleted) - len(shown),
        reassigned_count=len(outcome.reassigned),
    )
