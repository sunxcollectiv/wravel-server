"""Firebase Cloud Messaging, for pushes to the Android app, over the HTTP v1 API.

Each request carries an OAuth access token for a service account in the app's
Firebase project. Google's tokens last an hour; one is reused until a minute
before it expires, and renewed once if FCM says it's no longer good.
See https://firebase.google.com/docs/cloud-messaging/send/v1-api
"""

import json
import logging
import threading
import time
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import httpx
import jwt

from app.config import Settings, get_settings
from app.services.google_auth import JWT_BEARER_GRANT, ServiceAccount

logger = logging.getLogger(__name__)

API = "https://fcm.googleapis.com/v1"
SCOPE = "https://www.googleapis.com/auth/firebase.messaging"

# Renew the access token this long before Google says it expires.
_RENEW_MARGIN_SECONDS = 60

_FCM_ERROR_TYPE = "type.googleapis.com/google.firebase.fcm.v1.FcmError"
_BAD_REQUEST_TYPE = "type.googleapis.com/google.rpc.BadRequest"


class FcmUnavailable(Exception):
    """We couldn't get an access token from Google."""


@dataclass(frozen=True)
class FcmResponse:
    status: int
    # FCM's error code on failure, e.g. "UNREGISTERED" or "SENDER_ID_MISMATCH"
    # (falling back to the error's status, e.g. "INVALID_ARGUMENT").
    reason: str | None = None
    # FCM's error message and the request fields it blames, for telling a
    # bad token from a bad payload when both are INVALID_ARGUMENT.
    message: str | None = None
    fields: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.status == 200

    @property
    def token_is_dead(self) -> bool:
        """The registration token will never work again: forget it. An
        INVALID_ARGUMENT counts only when it's about the token; any other is a
        bug in what we sent."""
        if self.status == 404 and self.reason == "UNREGISTERED":
            return True
        if self.status == 400 and self.reason == "INVALID_ARGUMENT":
            return "message.token" in self.fields or "registration token" in (
                self.message or ""
            ).lower()
        return False


class FcmClient:
    """Sends data messages to the app in one Firebase project. Thread-safe:
    background senders share it, and the access token is renewed under a
    lock."""

    def __init__(
        self,
        *,
        project_id: str,
        account: ServiceAccount,
        http: httpx.Client | None = None,
    ) -> None:
        self.project_id = project_id
        self._account = account
        self._http = http or httpx.Client(timeout=10)
        self._lock = threading.Lock()
        self._access_token: str | None = None
        self._expires_at = 0.0

    def send(
        self, device_token: str, data: dict[str, str], *, collapse_key: str | None = None
    ) -> FcmResponse:
        """Send one data message at high priority, so it isn't held back while
        the phone idles. Raises httpx.HTTPError if FCM can't be reached, or
        FcmUnavailable if Google won't give us an access token; any answer from
        FCM, good or bad, comes back as a response."""
        android: dict[str, Any] = {"priority": "high"}
        if collapse_key is not None:
            android["collapse_key"] = collapse_key
        body = json.dumps(
            {"message": {"token": device_token, "data": data, "android": android}},
            separators=(",", ":"),
        )
        response = self._post(body, self._token())
        if response.status == 401:
            response = self._post(body, self._token(renew=True))
        return response

    def _post(self, body: str, access_token: str) -> FcmResponse:
        response = self._http.post(
            f"{API}/projects/{self.project_id}/messages:send",
            content=body,
            headers={
                "authorization": f"Bearer {access_token}",
                "content-type": "application/json",
            },
        )
        if response.status_code == 200:
            return FcmResponse(200)
        return _error(response)

    def _token(self, *, renew: bool = False) -> str:
        with self._lock:
            now = time.time()
            if (
                not renew
                and self._access_token is not None
                and now < self._expires_at - _RENEW_MARGIN_SECONDS
            ):
                return self._access_token
            assertion = jwt.encode(
                {
                    "iss": self._account.email,
                    "scope": SCOPE,
                    "aud": self._account.token_uri,
                    "iat": int(now),
                    "exp": int(now) + 3600,
                },
                self._account.private_key,
                algorithm="RS256",
            )
            try:
                response = self._http.post(
                    self._account.token_uri,
                    data={"grant_type": JWT_BEARER_GRANT, "assertion": assertion},
                )
            except httpx.HTTPError as exc:
                raise FcmUnavailable(f"Couldn't reach Google to sign in: {exc}") from None
            if response.status_code != 200:
                logger.error(
                    "Google refused the FCM service account: %s %s",
                    response.status_code,
                    response.text,
                )
                raise FcmUnavailable("Google refused the FCM service account")
            token = response.json()
            self._access_token = token["access_token"]
            self._expires_at = now + int(token.get("expires_in", 3600))
            return self._access_token


def _error(response: httpx.Response) -> FcmResponse:
    """FCM's google.rpc.Status error body, read into a response."""
    try:
        error = response.json().get("error") or {}
    except (ValueError, AttributeError):
        return FcmResponse(response.status_code)
    reason = error.get("status")
    fields: list[str] = []
    for detail in error.get("details") or []:
        if detail.get("@type") == _FCM_ERROR_TYPE and detail.get("errorCode"):
            reason = detail["errorCode"]
        elif detail.get("@type") == _BAD_REQUEST_TYPE:
            fields += [v.get("field", "") for v in detail.get("fieldViolations") or []]
    return FcmResponse(response.status_code, reason, error.get("message"), tuple(fields))


def build_fcm_client(settings: Settings) -> FcmClient | None:
    """The client `settings` describe, or None when Android push isn't set up
    (no service account key, or one that can't be read or isn't a service
    account key). Never raises: it's built after a commit, where an error
    would fail a request whose change was already saved."""
    raw = settings.fcm_service_account_json
    if not raw and settings.fcm_service_account_path:
        try:
            raw = Path(settings.fcm_service_account_path).expanduser().read_text()
        except (OSError, UnicodeDecodeError) as exc:
            logger.error("Can't read FCM_SERVICE_ACCOUNT_PATH: %s", exc)
            return None
    if not raw:
        return None
    try:
        account = ServiceAccount.from_json(raw)
    except ValueError:
        logger.error("The FCM service account key isn't a service account JSON key")
        return None
    return FcmClient(project_id=settings.fcm_project_id, account=account)


@lru_cache
def get_fcm_client() -> FcmClient | None:
    """One client for the process, so its connection and access token are
    reused across pushes."""
    return build_fcm_client(get_settings())
