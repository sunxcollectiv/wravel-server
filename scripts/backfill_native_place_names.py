"""Put existing Google places under their native name and address.

Places are stored under their own language's name ("ホテル奏 新宿"), with the
English one beside it in `names` (see app/models/place.py). A place created
before that only has the English Google gave us, and switches by itself the
next time it is refreshed, which happens when a trip it is on is opened with
its cache about 25 days old. This script switches them all now, and reaches
the places on trips nobody opens.

One Place Details request per place, asking only for its name and address in
the language of its country (app/services/place_languages.py). The country
comes from the Google data already cached, so nothing is fetched again in
English. A name or address that isn't Google's (typed by someone, printed on a
booking) is left alone; Google's native one is still
kept in `names` / `addresses`.

    GOOGLE_MAPS_API_KEY=... uv run python scripts/backfill_native_place_names.py --dry-run

Every request is billed, so start with --dry-run: it asks Google nothing and
prints how many places a real run would fetch, by language. Seeded airports
(about 2,000 of the 4,100 are outside English-named countries) are left out
unless you pass --airports. One whose seeded name is the same as Google's
English name switches to its native name like any other place; one whose
seeded name differs keeps it, and only gets the native name in `names` and a
native address.

Skipped without a request: places with no Google id or no cached Google data,
places in English-named countries, and places that already have their native
language. That makes it resumable: stop it and run it again, and only what is
left is fetched. It stops by itself after five failed requests in a row (no
network, a bad key).

Runs against DATABASE_URL (the dev database by default).
"""
from __future__ import annotations

import argparse
import time
from collections import Counter

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import SessionLocal
from app.models import Place
from app.services.google_places import (
    NATIVE_FIELD_MASK,
    GooglePlaceNotFound,
    GooglePlacesClient,
    GooglePlacesError,
    GooglePlacesNotConfigured,
    apply_native_names,
    get_google_places_client,
    missing_native_language,
)

# This many failed requests in a row means Google is unreachable, not that one
# place is odd: stop instead of failing through the rest of the list.
MAX_FAILURES_IN_A_ROW = 5


def places_to_fetch(
    session: Session, *, airports: bool = False, limit: int | None = None
) -> list[tuple[Place, str]]:
    """Each place still to be fetched, oldest first, with the language (Google's
    code) to ask for."""
    query = (
        select(Place)
        .where(Place.google_place_id.is_not(None), Place.google_data.is_not(None))
        .order_by(Place.created_at, Place.id)
    )
    if not airports:
        query = query.where(Place.category.is_distinct_from("airport"))
    found = [
        (place, language)
        for place in session.scalars(query)
        if (language := missing_native_language(place)) is not None
    ]
    return found[:limit] if limit else found


def backfill(
    session: Session,
    client: GooglePlacesClient,
    *,
    airports: bool = False,
    limit: int | None = None,
    dry_run: bool = False,
    sleep: float = 0,
) -> dict[str, int]:
    """Fetch and apply the native name and address of each place still without
    them, committing one place at a time, and print a line per place. A dry
    run asks Google nothing. Returns counts."""
    todo = places_to_fetch(session, airports=airports, limit=limit)
    counts = {"to_fetch": len(todo), "switched": 0, "kept": 0, "unknown": 0, "failed": 0}
    by_language = Counter(language for _, language in todo)
    spread = ", ".join(f"{language} {count}" for language, count in by_language.most_common())
    print(f"{len(todo)} place(s) to fetch" + (f": {spread}." if todo else "."))
    if dry_run:
        print("Dry run: nothing was asked of Google and nothing was changed.")
        return counts

    failures_in_a_row = 0
    for index, (place, language) in enumerate(todo, start=1):
        prefix = f"  [{index}/{len(todo)}] {place.name} ({language})"
        before = place.name
        try:
            details = client.fetch_place(
                place.google_place_id, language=language, field_mask=NATIVE_FIELD_MASK
            )
        except GooglePlacesNotConfigured:
            raise SystemExit("GOOGLE_MAPS_API_KEY is not set: nothing to fetch.") from None
        except GooglePlaceNotFound:
            # A person should re-link it; the next run will name it again.
            counts["unknown"] += 1
            print(f"{prefix}: Google no longer knows this place id")
            continue
        except GooglePlacesError as exc:
            counts["failed"] += 1
            failures_in_a_row += 1
            print(f"{prefix}: FAILED ({exc})")
            if failures_in_a_row >= MAX_FAILURES_IN_A_ROW:
                print(
                    f"Stopping: {failures_in_a_row} requests failed in a row. "
                    "Run it again once Google is reachable; it carries on from here."
                )
                break
            continue
        failures_in_a_row = 0

        apply_native_names(place, details, language)
        session.commit()
        if place.name != before:
            counts["switched"] += 1
            print(f"{prefix}: -> {place.name}")
        else:
            counts["kept"] += 1
            print(f"{prefix}: name kept (ours, or the same in {place.name_language or language})")

        if sleep:
            time.sleep(sleep)

    print(
        f"Done: {counts['switched']} switched to their native name, {counts['kept']} kept "
        f"their name, {counts['unknown']} unknown to Google, {counts['failed']} failed."
    )
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Fetch the native name and address of existing Google places."
    )
    parser.add_argument("--limit", type=int, help="Fetch at most this many places.")
    parser.add_argument("--airports", action="store_true", help="Include airports too.")
    parser.add_argument("--sleep", type=float, default=0.1, help="Seconds between places.")
    parser.add_argument(
        "--dry-run", action="store_true", help="Count what would be fetched; ask Google nothing."
    )
    args = parser.parse_args()

    with SessionLocal() as session:
        backfill(
            session,
            get_google_places_client(),
            airports=args.airports,
            limit=args.limit,
            dry_run=args.dry_run,
            sleep=args.sleep,
        )


if __name__ == "__main__":
    main()
