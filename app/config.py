from functools import lru_cache

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # local, staging or prod; written by deploy/newenv.sh.
    environment: str = "local"
    database_url: str = "postgresql+psycopg://wravel:wravel@127.0.0.1:4930/wravel"
    google_maps_api_key: str | None = None
    # Google forbids caching Place content beyond 30 days, so a cached photo
    # reference older than this is treated as expired (cover_photo.is_stale).
    google_photo_max_age_days: int = 30
    # Refresh proactively once a cache is older than this — kept under the cap
    # above so references are renewed before they actually expire. Drives which
    # places the itinerary flags for refresh and what the re-enrich script picks.
    google_cache_refresh_days: int = 25
    # Unsplash gives us curated area photos. We hotlink the image URLs (their
    # terms expect it), so no key is needed to serve them — only to fetch new
    # ones (the backfill script). The app name tags attribution links per
    # Unsplash's guidelines (utm_source).
    unsplash_access_key: str | None = None
    unsplash_app_name: str = "Wravel"
    # Resend's inbound email API. Travel confirmations forwarded to a Resend
    # inbound address are pulled from here and parsed into trip items.
    resend_api_key: str | None = None
    # The signing secret of the Resend webhook that posts `email.received`
    # events to POST /webhooks/resend (Resend dashboard, Webhooks; starts with
    # "whsec_"). Without it the webhook route refuses every call.
    resend_webhook_secret: str | None = None
    # The inbox addresses this server takes forwarded mail for, comma-separated
    # ("trip@" alongside "trips@" catches the obvious typo). One Resend account
    # hands every environment the same mail, by webhook and in the received
    # list, so each takes only what was sent to its own inbox: production the
    # real one, a dev server its own. Required, with no default: a
    # server that guessed could quietly import another environment's mail, so
    # one that isn't told doesn't start. deploy/newenv.sh asks for it.
    trip_inboxes: str
    # Who emails from this server (verification codes) come from, through
    # Resend (RESEND_API_KEY), e.g. "Wravel <no-reply@wravel.app>". The domain
    # must be verified for sending in Resend. Without it a local server logs
    # the email instead of sending it, and any other refuses to register.
    mail_from: str | None = None
    # The Resend inbox support email lives in (Resend dashboard, Inboxes),
    # by its address, e.g. "support@wravel.app", or its id. Resend keeps the
    # threads, their read state and folders; the admin console reads and
    # answers them through /admin/support, with RESEND_API_KEY (which must
    # have full access). Without it those routes answer 503.
    support_inbox: str | None = None
    # This server's address as phones reach it, e.g. https://api.wravel.app.
    # Links in emails (password resets) point here, and the apps open them
    # through the files under /.well-known (app/api/app_links.py).
    public_url: str = "http://127.0.0.1:4830"
    # Android App Links: the SHA-256 fingerprints of the app's signing
    # certificates (Play Console, App integrity), comma-separated. Without
    # them Android opens reset links in the browser instead of the app.
    android_cert_fingerprints: str | None = None
    # Anthropic's Claude API. Used to parse forwarded travel confirmation
    # emails into structured trip items.
    anthropic_api_key: str | None = None
    # An org-level Anthropic key must name a workspace on every request; set this
    # when using one (or use a workspace-scoped key and leave it unset).
    anthropic_workspace_id: str | None = None
    access_token_ttl_days: int = 90
    # Keys the hash that stands in for an email where a record has to
    # recognise it without keeping it, e.g. after its account is deleted
    # (security.email_hash). Never change it: emails recorded under the old
    # key would no longer be recognised. deploy/newenv.sh generates it.
    email_hash_key: str | None = None
    # Apple Push Notification service, token auth: a .p8 key from the Apple
    # developer account (Keys), its id, and the team id. Give the key either
    # inline (PEM contents; "\n" escapes are fine) or as a path to the file.
    # With no key, pushes are skipped and the inbox works as before.
    apns_key_id: str | None = None
    apns_team_id: str | None = None
    # The Apple developer team the app belongs to; iOS opens reset links in
    # the app only for this team's app (apple-app-site-association).
    apple_team_id: str = "D5AQ745Q3D"
    apns_private_key: str | None = None
    apns_key_path: str | None = None
    # The app's bundle id.
    apns_topic: str = "app.wravel"
    # Debug builds (Xcode, the simulator) get sandbox tokens; TestFlight and
    # App Store builds get production ones. Each only works on its own host.
    apns_use_sandbox: bool = True
    # Firebase Cloud Messaging, for pushes to the Android app: the JSON key of
    # a service account in the app's Firebase project (Project settings,
    # Service accounts: the firebase-adminsdk account), either inline (on one
    # line; deploy/newenv.sh does it) or as a path to the file. With no key,
    # Android devices get no pushes and the inbox works as before.
    fcm_service_account_json: str | None = None
    fcm_service_account_path: str | None = None
    # The Firebase project the app's google-services.json is for.
    fcm_project_id: str = "outbound-511619"
    # StoreKit: credits bought in the app, verified against Apple's root
    # certificate (app/certs) for this bundle id. Sandbox purchases (TestFlight,
    # sandbox testers) are accepted by default, since App Review buys with
    # sandbox accounts against the production server. Production purchases
    # need the app's numeric App Store id (App Store Connect, App Information,
    # Apple ID) and are refused until it's set. Purchases in Xcode (the
    # simulator, against Wravel.storekit) aren't signed by Apple at all, so
    # anyone could forge one: only allow them on a local server.
    storekit_bundle_id: str = "app.wravel"
    storekit_app_apple_id: int | None = None
    storekit_allow_sandbox: bool = True
    storekit_allow_xcode: bool = False
    # Google Play: credits bought in the Android app, looked up with Google's
    # Play Developer API for this package. The service account key is the
    # JSON key file's contents, inlined (deploy/newenv.sh does it). Its
    # account must be invited in the Play Console with "View financial data";
    # without a key every Android purchase is refused (503), nothing else.
    # License testers' purchases (purchaseType 0) are free, and testers buy
    # against the production app too, so accepting them lets any tester mint
    # real credits: on for local and staging, off in prod once release
    # testing is done.
    play_package_name: str = "app.wravel"
    play_service_account_json: str | None = None
    play_allow_test: bool = False


    @field_validator("trip_inboxes")
    @classmethod
    def _names_an_inbox(cls, value: str) -> str:
        addresses = [address.strip() for address in value.split(",") if address.strip()]
        if not addresses or not all("@" in address for address in addresses):
            raise ValueError(
                "TRIP_INBOXES must list at least one inbox address, comma-separated"
            )
        return value


@lru_cache
def get_settings() -> Settings:
    return Settings()
