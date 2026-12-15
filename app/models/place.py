from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import DateTime, Float, ForeignKey, Index, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base
from app.models.base import TimestampMixin, UUIDPrimaryKeyMixin
from app.models.area import Area

if TYPE_CHECKING:
    from app.models.place_photo import PlacePhoto
    from app.services.google_places import ResolvedPhoto


class Place(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A specific spot in our catalogue (a hotel, a station, the Champs-Élysées),
    optionally linked to a Google Maps place.

    The columns above the Google block are ours to edit. google_place_id is the
    durable link; google_data caches the Place Details response and is replaced
    wholesale on refresh. area_id points at the area the place sits
    in — e.g. Paris — which is friendlier than a precise POI or township for display.
    """

    __tablename__ = "places"
    __table_args__ = (
        # A code identifies one place within its category (one LAX airport).
        Index(
            "uq_places_category_code",
            "category",
            "code",
            unique=True,
            postgresql_where=text("code IS NOT NULL"),
        ),
    )

    # name and address are in the place's own language when we know it (a
    # Tokyo hotel's are Japanese), and name_language / address_language say
    # which, as a BCP-47 code. Those are null when we can't tell: someone typed
    # the value, or it was read off a booking. names / addresses hold every
    # language Google has given us, {"en": ..., "ja": ...}, the native one
    # included. Assign a new dict to change them: changes inside one aren't
    # tracked. Apps older than api_versions.NATIVE_PLACE_NAMES are sent the
    # English ones (see schemas.PlaceRead).
    name: Mapped[str | None] = mapped_column(String(200), index=True)
    name_language: Mapped[str | None] = mapped_column(String(35))
    names: Mapped[dict[str, str] | None] = mapped_column(JSONB)
    category: Mapped[str | None] = mapped_column(String(60))
    # The short public code this kind of place is known by; what it means depends
    # on `category`. For category "airport" it is the IATA code ("LAX"). Other
    # categories can adopt their own scheme (a rail station code, say) later.
    code: Mapped[str | None] = mapped_column(String(20))
    notes: Mapped[str | None] = mapped_column(Text)
    photo_url: Mapped[str | None] = mapped_column(String(2048))
    address: Mapped[str | None] = mapped_column(String(500))
    address_language: Mapped[str | None] = mapped_column(String(35))
    addresses: Mapped[dict[str, str] | None] = mapped_column(JSONB)
    latitude: Mapped[float | None] = mapped_column(Float)
    longitude: Mapped[float | None] = mapped_column(Float)
    timezone: Mapped[str | None] = mapped_column(String(64))

    area_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("areas.id", ondelete="SET NULL"), index=True
    )

    google_place_id: Mapped[str | None] = mapped_column(String(255), unique=True)
    google_data: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # Set with no google_place_id: Google was asked and had no certain match (or
    # an admin unlinked it), so it isn't looked up again (see stay_linking).
    google_fetched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    created_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )

    area: Mapped[Area | None] = relationship()
    # The photo of our own picked as this place's cover, if any (see
    # PlacePhoto). Read-only here, and loaded with the place, in one query for
    # however many places, since every card showing a place wants it. Expire it
    # after changing which photo is the cover.
    own_cover: Mapped[PlacePhoto | None] = relationship(
        primaryjoin="and_(PlacePhoto.place_id == Place.id, PlacePhoto.is_cover)",
        viewonly=True,
        uselist=False,
        lazy="selectin",
    )

    def name_in(self, language: str) -> str | None:
        """The name in `language`. That is our own name unless it is known to
        be in another language and Google gave us one in this."""
        if self.name_language in (None, language):
            return self.name
        return (self.names or {}).get(language) or self.name

    def address_in(self, language: str) -> str | None:
        """The address in `language`, on the same terms as name_in."""
        if self.address_language in (None, language):
            return self.address
        return (self.addresses or {}).get(language) or self.address

    @property
    def cover_photo(self) -> ResolvedPhoto | None:
        """The photo to show for this place, ready to load: our own cover when
        one has been picked, else Google's, built from the cached google_data.
        None when the place has neither (or it only has Google's and Google
        isn't configured).

        Derived, never stored: Google's URL embeds the API key and points at a
        short-lived CDN redirect, so it must be built fresh on each read.
        """
        # Imported lazily: the service layer imports this model.
        from app.services.google_places import GooglePlacesNotConfigured, resolve_cover_photo
        from app.services.place_photos import resolve_own_cover

        if self.own_cover is not None:
            return resolve_own_cover(self.own_cover)
        try:
            return resolve_cover_photo(self)
        except GooglePlacesNotConfigured:
            return None
