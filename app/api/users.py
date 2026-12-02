import uuid

from fastapi import APIRouter, HTTPException, status
from sqlalchemy import select

from app.api.deps import CurrentUser, Now, SessionDep
from app.models import User
from app.schemas import (
    AccountDeletionEligibility,
    AccountDeletionRequest,
    BlockingTrip,
    DeletedTrip,
    DeletionTripRef,
    UserRead,
    UserUpdate,
)
from app.security import verify_password
from app.services import account_deletion
from app.services.account_deletion import AccountDeletionBlocked, DeletionPlan

router = APIRouter(prefix="/users", tags=["users"])


@router.get("/me", response_model=UserRead)
def read_me(user: CurrentUser) -> User:
    """The signed-in account."""
    return user


@router.patch("/me", response_model=UserRead)
def update_me(payload: UserUpdate, user: CurrentUser, session: SessionDep) -> User:
    """Update the signed-in account's own profile (display name, avatar)."""
    changes = payload.model_dump(exclude_unset=True)
    if changes.get("display_name", "") is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "display_name cannot be null")
    for field, value in changes.items():
        setattr(user, field, value)
    session.commit()
    return user


def _trip_ref(trip) -> dict:
    return DeletionTripRef.model_validate(trip).model_dump()


def deletion_preview(plan: DeletionPlan) -> AccountDeletionEligibility:
    return AccountDeletionEligibility(
        can_delete=plan.can_delete,
        credits_balance_cents=plan.balance_cents,
        blocking_trips=[
            BlockingTrip(
                **_trip_ref(b.trip),
                reason=b.reason,
                message=b.message,
                registered_members=b.registered_members,
            )
            for b in plan.blocking
        ],
        trips_to_delete=[DeletedTrip(**_trip_ref(d.trip), guests=d.guests) for d in plan.to_delete],
        trips_as_guest=[DeletionTripRef.model_validate(t) for t in plan.as_guest],
    )


def blocked(exc: AccountDeletionBlocked) -> HTTPException:
    """409 with the trips still in the way, in the preview's shape."""
    return HTTPException(
        status.HTTP_409_CONFLICT,
        {"message": str(exc), **deletion_preview(exc.plan).model_dump(mode="json")},
    )


@router.get("/me/deletion-eligibility", response_model=AccountDeletionEligibility)
def read_deletion_eligibility(user: CurrentUser, session: SessionDep) -> AccountDeletionEligibility:
    """What deleting the account would do, for the confirmation screen: the
    credits forfeited; the owned trips blocking it, each with why and who
    could take it (`can_delete` is false while there are any); the owned
    trips that go with it, with any guests without an account who lose them;
    and the trips they'd stay on as a guest."""
    return deletion_preview(account_deletion.preview(session, user))


@router.delete("/me", status_code=status.HTTP_204_NO_CONTENT)
def delete_me(
    payload: AccountDeletionRequest, user: CurrentUser, session: SessionDep, now: Now
) -> None:
    """Delete the signed-in account, now and for good, after checking its
    password. 409 while it owns a trip someone else with an account is on;
    the body lists them as GET /users/me/deletion-eligibility does. Every
    device is signed out."""
    if not verify_password(payload.password, user.password_hash):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Incorrect password")
    try:
        account_deletion.delete_account(session, user, now=now)
    except AccountDeletionBlocked as exc:
        raise blocked(exc) from None
    session.commit()


@router.get("", response_model=list[UserRead])
def find_users(email: str, _: CurrentUser, session: SessionDep) -> list[User]:
    """Exact-match lookup, for adding a companion to a trip by email."""
    return list(session.scalars(select(User).where(User.email == email.lower())))


@router.get("/{user_id}", response_model=UserRead)
def read_user(user_id: uuid.UUID, _: CurrentUser, session: SessionDep) -> User:
    """The public profile of one user by id."""
    user = session.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    return user
