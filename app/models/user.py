from datetime import datetime

from sqlalchemy import DateTime, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.models.base import TimestampMixin, UUIDPrimaryKeyMixin


class User(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "users"

    # Stored lowercased; the schema layer normalises on the way in.
    email: Mapped[str] = mapped_column(String(320), unique=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    # What they go by in the app: rosters, notifications ("Sun added you…").
    display_name: Mapped[str] = mapped_column(String(120))
    # Their legal name, as on their passport and so on their bookings: the
    # given names split into first and middle, then the surname. All optional
    # (some passports have no surname; put every given name in first/middle).
    # Only the account itself and admins see these.
    first_name: Mapped[str | None] = mapped_column(String(120))
    middle_name: Mapped[str | None] = mapped_column(String(120))
    last_name: Mapped[str | None] = mapped_column(String(120))
    avatar_url: Mapped[str | None] = mapped_column(String(2048))
    # When they proved the address is theirs (POST /auth/verify-email). Until
    # then they can't log in, nobody finds them by email, and they hold no
    # trip invitations or welcome credits: registering again with the same
    # email replaces the account's details, since anyone could have typed it.
    email_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    @property
    def legal_name(self) -> str | None:
        """First, middle and last joined, skipping the empty ones; None if all are."""
        parts = [p for p in (self.first_name, self.middle_name, self.last_name) if p]
        return " ".join(parts) or None

    @property
    def is_verified(self) -> bool:
        return self.email_verified_at is not None
