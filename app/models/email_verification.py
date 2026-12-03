import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class EmailVerification(Base):
    """The code last emailed to an unverified account, at most one per user,
    and how many codes and failed tries it has had today. Sending a new code
    replaces the code; verifying deletes the row."""

    # "auth_" groups the account-security tables together in the database listing.
    __tablename__ = "auth_email_verifications"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    # SHA-256 of the user id and the code; the code itself is only in the email.
    code_hash: Mapped[str] = mapped_column(String(64))
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # Failed tries at this code; at the limit the code stops working.
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    # Daily limits across every code the account is sent, so asking for new
    # codes can't buy more guesses: counted from window_started_at, and
    # restarted a day after it. Kept when the account is registered again.
    window_started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    codes_sent: Mapped[int] = mapped_column(Integer, default=0)
    failed_tries: Mapped[int] = mapped_column(Integer, default=0)
