import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class PasswordReset(Base):
    """The reset link last emailed to an account, at most one per user, and
    how many it has been sent today. Sending a new link replaces the token;
    using it deletes the row."""

    # "auth_" groups the account-security tables together in the database listing.
    __tablename__ = "auth_password_resets"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    # SHA-256 of the token; the token itself is only in the email's link.
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # Links sent since window_started_at (app/services/email_limits.py).
    window_started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    links_sent: Mapped[int] = mapped_column(Integer, default=0)
