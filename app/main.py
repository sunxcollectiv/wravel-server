from fastapi import Depends, FastAPI, Request, status
from fastapi.responses import JSONResponse

from app.api import (
    app_links,
    admin,
    auth,
    credits,
    areas,
    notifications,
    places,
    pricing,
    received_images,
    trip_items,
    place_search,
    terms,
    trips,
    users,
    webhooks,
)
from app.api.deps import (
    APP_STATUS_PATH,
    CallingAppStatus,
    UpgradeRequired,
    bind_api_version,
    get_admin_principal,
    require_supported_app,
)
from app.schemas import AppStatus

DESCRIPTION = """
Backend for Wravel, a collaborative trip-itinerary app.

Authenticate at `/auth`, then send the returned token as
`Authorization: Bearer <token>` on every other call. The **[admin]** APIs under
`/admin/*` require a service (machine-to-machine) token — minted with
`scripts/issue_service_token.py`; an ordinary user token gets 403 there. There
are no human admins.
"""

# Section descriptions shown in the Swagger UI. Tag names must match the
# `tags=[...]` each router declares.
# User-facing sections first, then the admin-only sections, each its own
# `admin/<area>` group so the privileged surface is cleanly divided in the docs.
TAGS_METADATA = [
    {"name": "auth", "description": "Register, log in, and log out. Issues an opaque bearer token to send as `Authorization: Bearer <token>`."},
    {"name": "users", "description": "The signed-in account, plus looking up other users by id or email."},
    {"name": "trips", "description": "Trips, their per-date day scaffolding, and membership (people on a trip, keyed by email)."},
    {"name": "trip items", "description": "Everything planned on a trip — lodging, transit (with legs), activities — plus participants and RSVPs."},
    {"name": "places", "description": "Google-backed place records and their cached Place Details, and trip-aware place search (autocomplete biased toward where the trip will be)."},
    {"name": "areas", "description": "The country / territory / city taxonomy trips are tagged with, and their cover photos."},
    {"name": "received-images", "description": "Importing a booking screenshot into your own trips in one call (POST /received/images/process)."},
    {"name": "notifications", "description": "The in-app inbox, per-category/channel preferences, and push-device registration."},
    {"name": "pricing", "description": "The rate tables trips are priced from."},
    {"name": "credits", "description": "The caller's credit balance and ledger; trips are paid for in credits."},
    {"name": "terms", "description": "The terms and conditions, versioned by when each takes effect: the one in force now or at any time, and the history. No sign-in needed."},
    {"name": "webhooks", "description": "Calls from outside services, authenticated by their signature rather than a bearer token: Resend announcing a received email."},
    {"name": "meta", "description": "Service health and metadata."},
    # --- admin (service-token only); one section per area ---
    {"name": "admin/users", "description": "[admin] Browse every user account (paginated)."},
    {"name": "admin/trips", "description": "[admin] Browse every trip (paginated), with owner and member count."},
    {"name": "admin/notifications", "description": "[admin] Send a notification to specific people by id or email."},
    {"name": "admin/credits", "description": "[admin] Grant credits to a person and read their ledger."},
    {"name": "admin/terms", "description": "[admin] Publish terms and conditions versions, and edit or withdraw ones not yet in force."},
    {"name": "admin/announcements", "description": "[admin] Broadcast messages that fan out into every user's inbox."},
    {"name": "admin/app-releases", "description": "[admin] The app's store releases and their notes, and per platform the oldest version still served."},
    {"name": "admin/areas", "description": "[admin] Curate the area taxonomy — create, edit, delete."},
    {"name": "admin/places", "description": "[admin] Manage the shared place catalogue — browse, edit, force a Google refresh."},
    {"name": "admin/support", "description": "[admin] The support inbox, kept in Resend Inboxes: threads with customers, read, answered in Markdown, and archived from the console."},
    {"name": "admin/received-mail", "description": "[admin] Inbound travel-confirmation mail pipeline (dev tooling): retrieve → extract → import."},
    {"name": "admin/received-images", "description": "[admin] Image pipeline step endpoints (dev tooling): upload → extract → import."},
]

app = FastAPI(
    title="Wravel API",
    version="0.1.0",
    description=DESCRIPTION,
    openapi_tags=TAGS_METADATA,
    dependencies=[Depends(require_supported_app), Depends(bind_api_version)],
)


@app.exception_handler(UpgradeRequired)
async def upgrade_required(request: Request, exc: UpgradeRequired) -> JSONResponse:
    """What a retired app gets from every call. `detail` is there for an app
    that shows it as any other error; one that knows better reads `upgrade`,
    shows what it missed, and lets the person carry on offline."""
    return JSONResponse(
        {
            "detail": "This version of Wravel is no longer supported. Update the app to continue.",
            "upgrade": exc.app_status.model_dump(mode="json"),
        },
        status_code=status.HTTP_426_UPGRADE_REQUIRED,
    )


app.middleware("http")(terms.terms_cors)  # CORS on the public /terms only

app.include_router(auth.router)
app.include_router(app_links.router)  # links that open the apps
app.include_router(users.router)
app.include_router(trips.router)
app.include_router(trip_items.router)
app.include_router(places.router)
app.include_router(places.photo_router)  # our own place photos, no token
app.include_router(place_search.router)
app.include_router(areas.router)
app.include_router(received_images.router)  # user-facing POST /received/images/process
app.include_router(notifications.router)
app.include_router(pricing.router)
app.include_router(credits.router)
app.include_router(terms.router)  # public, no sign-in
app.include_router(webhooks.router)  # signature-checked, no bearer token
# Everything privileged lives under /admin/* (management endpoints + the
# announcements and received-mail/images routers, included inside admin.router).
# The admin gate is applied once, here, so no route under /admin can be
# non-admin by construction. It accepts an admin user's token or a service
# (M2M) token.
app.include_router(admin.router, dependencies=[Depends(get_admin_principal)])


@app.get(APP_STATUS_PATH, tags=["meta"], response_model=AppStatus | None)
def app_status(calling_app: CallingAppStatus) -> AppStatus | None:
    """Where the calling app stands against its store releases, from its
    `X-Wravel-Platform` and `X-Wravel-App-Version` headers: current, behind
    (with what it's missing), or no longer served. No sign-in needed, and
    never refused, so an app can ask at launch. An app that sends no version
    is taken to be 1.0. `null` for a caller that isn't an app."""
    return calling_app


@app.get("/health", tags=["meta"])
def health() -> dict[str, str]:
    """Liveness probe. Always returns `{"status": "ok"}` when the app is up."""
    return {"status": "ok"}
