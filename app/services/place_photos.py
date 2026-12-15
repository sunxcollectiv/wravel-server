"""Photos of places that we hold ourselves (app.models.place_photo).

Google's place photos may not be stored and are billed on every load, so a
place can be given photos of our own instead, one of them picked as its cover.

An upload is never stored as it arrives. It is opened, turned upright, shrunk
to fit MAX_SIDE_PX and written out again as a JPEG. That is what makes the
stored bytes safe to hand to anyone: they are certainly an image (not whatever
the upload claimed to be), and they carry none of the original's metadata, so
a phone photo's GPS position and camera details are gone.
"""

from __future__ import annotations

import hashlib
import io
import uuid
import warnings
from dataclasses import dataclass

from PIL import Image, ImageOps, UnidentifiedImageError

from app.models import PlacePhoto, PlacePhotoSource
from app.services.google_places import PhotoAttribution, ResolvedPhoto

# The same cap as an uploaded screenshot (received_images.MAX_IMAGE_BYTES).
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
# Pillow's names for the formats taken. A phone's HEIC is not one of them.
ACCEPTED_FORMATS = frozenset({"JPEG", "PNG", "WEBP"})
# A cover is shown about 800 px wide; this leaves room for larger screens.
MAX_SIDE_PX = 1600
# Refused before decoding: a small file can declare an enormous image.
MAX_PIXELS = 60_000_000
JPEG_QUALITY = 85
STORED_CONTENT_TYPE = "image/jpeg"


class PhotoRejected(Exception):
    """An upload that can't be stored as a place photo, with why."""


class PhotoTooLarge(PhotoRejected):
    pass


class PhotoNotAnImage(PhotoRejected):
    pass


@dataclass(frozen=True)
class ProcessedPhoto:
    """An upload made ready to store."""

    data: bytes  # the JPEG to store
    width: int
    height: int
    sha256: str  # of the upload as it arrived, to recognise the same file again

    @property
    def byte_size(self) -> int:
        return len(self.data)


def process_upload(data: bytes) -> ProcessedPhoto:
    """Turn an uploaded image into the JPEG we store (see the module docstring).
    Raises PhotoRejected, with a reason fit to show, for anything that isn't a
    JPEG, PNG or WebP image of a sensible size."""
    if not data:
        raise PhotoRejected("The upload is empty")
    if len(data) > MAX_UPLOAD_BYTES:
        raise PhotoTooLarge("Image is too large")
    try:
        with warnings.catch_warnings():
            # Pillow only warns about a suspiciously large image at first.
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            image = Image.open(io.BytesIO(data))
            if image.format not in ACCEPTED_FORMATS:
                raise PhotoNotAnImage("Only JPEG, PNG and WebP images are accepted")
            if image.width * image.height > MAX_PIXELS:
                raise PhotoTooLarge("Image has too many pixels")
            image.load()
    except PhotoRejected:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise PhotoTooLarge("Image has too many pixels") from None
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError):
        # Not an image at all, or a damaged one.
        raise PhotoNotAnImage("Only JPEG, PNG and WebP images are accepted") from None

    # Upright as the camera meant it, since the orientation tag is about to go.
    image = ImageOps.exif_transpose(image)
    if image.mode in ("RGBA", "LA", "PA") or "transparency" in image.info:
        # JPEG has no transparency: put the picture on white.
        image = image.convert("RGBA")
        flat = Image.new("RGB", image.size, "white")
        flat.paste(image, mask=image.getchannel("A"))
        image = flat
    else:
        image = image.convert("RGB")
    image.thumbnail((MAX_SIDE_PX, MAX_SIDE_PX), Image.Resampling.LANCZOS)

    out = io.BytesIO()
    # No exif or icc_profile argument: the saved file has no metadata.
    image.save(out, format="JPEG", quality=JPEG_QUALITY, optimize=True, progressive=True)
    return ProcessedPhoto(
        data=out.getvalue(),
        width=image.width,
        height=image.height,
        sha256=hashlib.sha256(data).hexdigest(),
    )


def check_source(
    source_type: PlacePhotoSource, source_url: str | None, uploaded_by_id: uuid.UUID | None
) -> None:
    """Raises ValueError unless the three agree: an external photo has a web
    link saying where it is from, the others have none, and only a user's
    upload names a user."""
    if source_type is PlacePhotoSource.EXTERNAL:
        if not source_url:
            raise ValueError("source_url is required for an external photo")
        if not source_url.startswith(("https://", "http://")):
            raise ValueError("source_url must be a web address (https://...)")
    elif source_url:
        raise ValueError("source_url is only for an external photo")
    if uploaded_by_id is not None and source_type is not PlacePhotoSource.USER_UPLOAD:
        raise ValueError("uploaded_by_id is only for a user's upload")


def resolve_own_cover(photo: PlacePhoto) -> ResolvedPhoto:
    """One of our photos in the shape the apps are sent a cover in. The credit,
    when there is one, links to where the photo came from."""
    attributions = (
        [PhotoAttribution(photo.attribution, photo.source_url)] if photo.attribution else []
    )
    return ResolvedPhoto(
        url=photo.url,
        name=f"place-photos/{photo.id}",
        attributions=attributions,
        is_stale=False,
        source="wravel",
    )
