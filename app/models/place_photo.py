from __future__ import annotations

import uuid
from enum import StrEnum

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    false,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.config import get_settings
from app.db import Base
from app.models.base import TimestampMixin, UUIDPrimaryKeyMixin, str_enum


class PlacePhotoSource(StrEnum):
    """Where one of our place photos came from."""

    # Taken from somewhere else (a venue's website, Wikimedia): `source_url`
    # says where.
    EXTERNAL = "external"
    # Our own, taken by staff.
    INTERNAL = "internal"
    # Uploaded by a user (`uploaded_by_id`, while their account exists).
    USER_UPLOAD = "user_upload"


class PlacePhoto(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A photo of a place that we hold ourselves, as opposed to Google's (which
    may not be stored, and is billed on every load).

    A place can have several; the one marked ``is_cover`` is what the apps show
    for it, ahead of Google's (see ``Place.cover_photo``). The bytes live inline
    in ``data``, as an uploaded screenshot's do (``ImageReceipt``): always a
    JPEG, re-encoded on upload with its metadata stripped (see
    ``app.services.place_photos``). They never change for a given id, so the
    public URL can be cached forever.

    ``created_at`` is when it was uploaded.
    """

    __tablename__ = "place_photos"
    __table_args__ = (
        # The same file isn't added to a place twice.
        UniqueConstraint("place_id", "sha256", name="uq_place_photos_place_id_sha256"),
        # At most one cover per place.
        Index(
            "uq_place_photos_cover",
            "place_id",
            unique=True,
            postgresql_where=text("is_cover"),
        ),
        # An external photo says where it is from; the others have no link.
        CheckConstraint(
            "(source_type = 'external') = (source_url IS NOT NULL)",
            name="source_url_for_external",
        ),
    )

    place_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("places.id", ondelete="CASCADE"), index=True
    )
    # Deferred: listing a place's photos must not pull every image.
    data: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)
    content_type: Mapped[str] = mapped_column(String(100))
    byte_size: Mapped[int] = mapped_column(Integer)
    width: Mapped[int] = mapped_column(Integer)
    height: Mapped[int] = mapped_column(Integer)
    # sha256 of the file as it was uploaded, before re-encoding.
    sha256: Mapped[str] = mapped_column(String(64))

    source_type: Mapped[PlacePhotoSource] = mapped_column(
        str_enum(PlacePhotoSource, "place_photo_source")
    )
    source_url: Mapped[str | None] = mapped_column(String(2048))
    uploaded_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    # Credit shown with the photo, if any.
    attribution: Mapped[str | None] = mapped_column(String(500))
    # For us only: a licence, "owner said yes by email", and so on.
    note: Mapped[str | None] = mapped_column(Text)

    is_cover: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())

    @property
    def url(self) -> str:
        """Where anyone can load the photo: no token, since the apps load a
        cover without one."""
        return f"{get_settings().public_url.rstrip('/')}/place-photos/{self.id}/content"
