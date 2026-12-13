"""A Google Cloud service account, read from its JSON key file. Google Play
purchases (play_billing.py) and Firebase Cloud Messaging (fcm.py) each sign
in as one with the OAuth 2.0 JWT-bearer grant."""

from __future__ import annotations

import json
from dataclasses import dataclass

DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"
JWT_BEARER_GRANT = "urn:ietf:params:oauth:grant-type:jwt-bearer"


@dataclass(frozen=True)
class ServiceAccount:
    email: str
    private_key: str
    token_uri: str

    @classmethod
    def from_json(cls, raw: str) -> ServiceAccount:
        """From a service account's JSON key file. Raises ValueError."""
        try:
            key = json.loads(raw)
            return cls(
                email=key["client_email"],
                private_key=key["private_key"],
                token_uri=key.get("token_uri") or DEFAULT_TOKEN_URI,
            )
        except (json.JSONDecodeError, KeyError, TypeError) as exc:
            raise ValueError("not a service account JSON key") from exc
