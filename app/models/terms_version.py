from datetime import datetime

from sqlalchemy import DateTime, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.models.base import TimestampMixin, UUIDPrimaryKeyMixin


class TermsVersion(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One version of the terms and conditions. A version is known by when it
    takes effect: it is the one in force from `effective_at` until the next
    one's. So whoever created their account at time T agreed to the version
    with the latest `effective_at` at or before T.

    Once in force a version is what people agreed to, so it can no longer be
    changed or deleted (app/api/terms.py): a correction is a new version."""

    __tablename__ = "terms_versions"

    effective_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), unique=True)
    title: Mapped[str] = mapped_column(String(200))
    # Markdown, so the app and the website render the same text.
    body: Mapped[str] = mapped_column(Text)
