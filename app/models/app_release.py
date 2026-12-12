from datetime import date
from enum import StrEnum

from sqlalchemy import Date, ForeignKeyConstraint, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.models.base import TimestampMixin, UUIDPrimaryKeyMixin, str_enum


class AppPlatform(StrEnum):
    IOS = "ios"
    ANDROID = "android"


class AppRelease(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A version of the app that people can get from its store, and what
    changed in it, in the words people should read. Apps behind it are shown
    these (app.app_releases). Added from the admin console once the store
    serves it, not before: an app told about an update the store doesn't have
    yet sends people to a page with nothing to install."""

    __tablename__ = "app_releases"
    __table_args__ = (UniqueConstraint("platform", "version"),)

    platform: Mapped[AppPlatform] = mapped_column(str_enum(AppPlatform, "app_platform"))
    # As people see it in the store, written the one way ("1.4", never
    # "1.4.0"; app.app_releases.canonical_version), so each is listed once.
    version: Mapped[str] = mapped_column(String(20))
    # The day the store started serving it.
    released: Mapped[date] = mapped_column(Date)
    # What changed, one line each.
    changes: Mapped[list[str]] = mapped_column(JSONB)
    # Set: this exact version is turned away, whatever the cutoff, and this is
    # why, as people should read it. For a release found to be broken, when
    # the versions before it are fine. Never the platform's newest release,
    # so there's always a version to update to.
    blocked_reason: Mapped[str | None] = mapped_column(Text)


class AppCutoff(TimestampMixin, Base):
    """The oldest version of a platform's app still served, and why older
    ones aren't. Apps older than it are turned away (426) on every call. No
    row: every version is served. It points at a release, so there is always
    a version to update to, and that release can't be deleted while it does."""

    __tablename__ = "app_cutoffs"
    __table_args__ = (
        ForeignKeyConstraint(
            ["platform", "minimum_version"],
            ["app_releases.platform", "app_releases.version"],
            ondelete="RESTRICT",
            name="fk_app_cutoffs_minimum_version_app_releases",
        ),
    )

    platform: Mapped[AppPlatform] = mapped_column(
        str_enum(AppPlatform, "app_platform"), primary_key=True
    )
    minimum_version: Mapped[str] = mapped_column(String(20))
    # Why the older ones aren't served, as people should read it.
    reason: Mapped[str] = mapped_column(Text)
