import uuid
from datetime import datetime

from fastapi import APIRouter, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import CurrentUser, Now, SessionDep
from app.models import User
from app.schemas import (
    AccountDeletionEligibility,
    AccountDeletionRequest,
    TermsVersionRead,
    UserPrivateRead,
    UserRead,
    UserUpdate,
)
from app.security import verify_password
from app.services import account_deletion, terms
from app.services.account_deletion import AccountDeletionBlocked

router = APIRouter(prefix="/users", tags=["users"])


@router.get("/me", response_model=UserPrivateRead)
def read_me(user: CurrentUser) -> User:
    """The signed-in account, with its legal name (which only it sees)."""
    return user


@router.patch("/me", response_model=UserPrivateRead)
def update_me(payload: UserUpdate, user: CurrentUser, session: SessionDep) -> User:
    """Update the signed-in account's own profile: display name, legal name
    (first, middle, last; null or "" clears one), avatar."""
    changes = payload.model_dump(exclude_unset=True)
    if changes.get("display_name", "") is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "display_name cannot be null")
    for field, value in changes.items():
        setattr(user, field, value)
    session.commit()
    return user



@router.get("/me/terms", response_model=TermsVersionRead)
def read_my_terms(user: CurrentUser, session: SessionDep) -> TermsVersionRead:
    """The terms and conditions the signed-in account agreed to: the version
    in force when it was created. 404 if it was created before there were
    any. GET /terms gives the current ones, to tell whether they've changed
    since."""
    version = terms.agreed_by(session, user)
    if version is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, "No terms were in force when this account was created"
        )
    return TermsVersionRead.model_validate(version)

def delete_account(session: Session, user: User, now: datetime) -> None:
    """Delete the account and commit, or 409 with the trips still in the way,
    in the shape GET /users/me/deletion-eligibility returns. Shared with the
    admin delete."""
    try:
        account_deletion.delete_account(session, user, now=now)
    except AccountDeletionBlocked as exc:
        eligibility = AccountDeletionEligibility.model_validate(exc.plan)
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            {"message": str(exc), **eligibility.model_dump(mode="json")},
        ) from None
    session.commit()


@router.get("/me/deletion-eligibility", response_model=AccountDeletionEligibility)
def read_deletion_eligibility(user: CurrentUser, session: SessionDep) -> AccountDeletionEligibility:
    """What deleting the account would do, for the confirmation screen: the
    credits forfeited; the owned trips blocking it, each with why and who
    could take it (`can_delete` is false while there are any); the owned
    trips that go with it, with any guests without an account who lose them;
    and the trips they'd stay on as a guest."""
    return AccountDeletionEligibility.model_validate(account_deletion.preview(session, user))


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
    delete_account(session, user, now)


@router.get("", response_model=list[UserRead])
def find_users(email: str, _: CurrentUser, session: SessionDep) -> list[User]:
    """Exact-match lookup, for adding a companion to a trip by email. Accounts
    that haven't verified their email aren't found."""
    found = select(User).where(User.email == email.lower(), User.email_verified_at.is_not(None))
    return list(session.scalars(found))


@router.get("/{user_id}", response_model=UserRead)
def read_user(user_id: uuid.UUID, _: CurrentUser, session: SessionDep) -> User:
    """The public profile of one user by id (no legal name)."""
    user = session.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    return user
