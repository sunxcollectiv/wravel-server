from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import DateTime, Float, ForeignKey, Integer, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base
from app.models.base import TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from app.models.area_photo import AreaPhoto


class Area(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A place-on-the-map a specific spot sits in, e.g. "Paris".

    A custom, flexible label several places can share. Areas span every grain of
    geography we care about — countries, cities, colloquial regions,
    neighborhoods, boroughs — so the taxonomy stays open:

    - ``kind``: a free-form string naming what sort of area this is
      ("country", "city", "region", "neighborhood", "borough", ...). Deliberately
      not an enum so new kinds don't need a migration.
    - ``level``: a rough number for how broad/narrow the area is, meant to drive
      prioritization and nesting later (e.g. country < region < city <
      neighborhood). Exactly how levels get compared is still TBD.
    - ``parent_id``: an optional self-reference to the area this one sits inside
      (a city's country, say). Self-referential so the hierarchy is arbitrary
      depth — a province layer can later slot between city and country with no
      schema change. Cleared (SET NULL) if the parent is deleted.

    Fields are optional for now: areas may be derived by the system (e.g. from a
    place's address) as well as authored, so there's no created_by — just the
    created_at/updated_at timestamps from TimestampMixin. A richer shape (e.g. a
    boundary) may come later.
    """

    __tablename__ = "areas"

    name: Mapped[str] = mapped_column(String(200), index=True)
    kind: Mapped[str | None] = mapped_column(String(60), index=True)
    parent_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("areas.id", ondelete="SET NULL"), index=True
    )
    level: Mapped[int | None] = mapped_column(Integer)
    # The area's cover image, denormalized onto the row so a normal read (a trip
    # with its areas, a search) never has to touch area_photos. Promoted from the
    # first of `photos` when they're backfilled; later an admin UI will choose
    # which candidate photo fills these. The attribution must be shown with the
    # image (Unsplash's terms), so it rides along with the url.
    default_photo_url: Mapped[str | None] = mapped_column(String(2048))
    default_photo_attribution: Mapped[str | None] = mapped_column(String(500))
    default_photo_attribution_url: Mapped[str | None] = mapped_column(String(2048))
    # Where the area is, from Google (POST /admin/areas/geocode): its center, its
    # viewport as {"low": {"latitude", "longitude"}, "high": {...}} (Google's
    # shape), and its Google place id. Place search prefers results inside a
    # trip's areas when the itinerary doesn't say more precisely where the user
    # is (app/services/search_bias.py). geo_fetched_at is set on every attempt,
    # found or not, so a name Google doesn't know isn't retried every pass. The
    # coordinates fall under Google's 30-day caching limit, like a Place's.
    latitude: Mapped[float | None] = mapped_column(Float)
    longitude: Mapped[float | None] = mapped_column(Float)
    viewport: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    google_place_id: Mapped[str | None] = mapped_column(String(255))
    geo_fetched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    parent: Mapped["Area | None"] = relationship(remote_side="Area.id")
    # Candidate photos for this area (an admin picks one for the default above).
    # Deliberately NOT loaded on ordinary reads — only the admin/detail path.
    photos: Mapped[list["AreaPhoto"]] = relationship(
        back_populates="area",
        order_by="AreaPhoto.position",
        cascade="all, delete-orphan",
    )
