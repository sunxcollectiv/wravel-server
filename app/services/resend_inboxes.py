"""Resend Inboxes: the support inbox, kept by Resend.

Resend stores every thread and message, threads replies (setting In-Reply-To
and References itself), and keeps read state and folders (inbox, archive,
spam, trash, sent). This is a thin client over its REST API; the admin
routes in app/api/support.py put it in front of the console.
See https://resend.com/docs/api-reference/inboxes.

Answers come back as Resend's dicts, untouched: the routes decide what the
console sees (and clean the HTML first).
"""
from typing import Any
from urllib.parse import quote

import httpx

from app.config import get_settings
from app.services.resend import RESEND_BASE_URL, ResendError, ResendNotConfigured


class InboxNotConfigured(ResendNotConfigured):
    pass


class InboxNotFound(ResendError):
    """Resend answered 404: no such thread or message in the inbox."""


class InboxConflict(ResendError):
    """Resend answered 409: a draft already sent, or the same idempotency
    key still in flight or reused with a different body."""


class ResendInboxes:
    """One Resend inbox, by id or address, through an injectable http client
    (as ResendClient)."""

    def __init__(
        self, api_key: str | None, inbox: str | None, http: httpx.Client | None = None
    ) -> None:
        self._api_key = api_key
        self._inbox = inbox
        self._http = http or httpx.Client(base_url=RESEND_BASE_URL, timeout=15)

    @property
    def address(self) -> str | None:
        """The inbox as configured: its address, or its id."""
        return self._inbox

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        if not self._api_key:
            raise InboxNotConfigured("RESEND_API_KEY is not set")
        if not self._inbox:
            raise InboxNotConfigured("SUPPORT_INBOX is not set")
        headers = {"Authorization": f"Bearer {self._api_key}"}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        url = f"/inboxes/{quote(self._inbox, safe='@')}{path}"
        params = {k: v for k, v in (params or {}).items() if v is not None}
        try:
            response = self._http.request(
                method, url, params=params or None, json=json, headers=headers
            )
        except httpx.HTTPError as exc:
            raise ResendError(f"Resend request failed: {exc}") from exc
        if response.status_code == 404:
            raise InboxNotFound(f"Resend returned 404: {response.text}")
        if response.status_code == 409:
            raise InboxConflict(f"Resend returned 409: {response.text}")
        if not 200 <= response.status_code < 300:
            raise ResendError(f"Resend returned {response.status_code}: {response.text}")
        return response.json()

    # --- the inbox ---

    def get_inbox(self) -> dict[str, Any]:
        """The inbox, with `unread` (threads in its inbox folder with an
        unread message) and `drafts`."""
        return self._request("GET", "")

    # --- threads ---

    def list_threads(
        self,
        *,
        folders: list[str] | None = None,
        read: bool | None = None,
        limit: int | None = None,
        after: str | None = None,
        before: str | None = None,
    ) -> dict[str, Any]:
        """A page of threads, the most recently active first:
        {"object": "list", "has_more", "data": [thread]}. `after` and
        `before` are thread ids."""
        return self._request(
            "GET",
            "/threads",
            params={
                "folders": ",".join(folders) if folders else None,
                "read": _flag(read),
                "limit": limit,
                "after": after,
                "before": before,
            },
        )

    def search_threads(
        self,
        query: str,
        *,
        folders: list[str] | None = None,
        read: bool | None = None,
        limit: int | None = None,
        after: str | None = None,
        before: str | None = None,
    ) -> dict[str, Any]:
        """As list_threads, for the threads matching `query` (words, "a
        phrase", -excluded). Mail can take a minute to show up here."""
        return self._request(
            "GET",
            "/threads/search",
            params={
                "query": query,
                "folders": ",".join(folders) if folders else None,
                "read": _flag(read),
                "limit": limit,
                "after": after,
                "before": before,
            },
        )

    def get_thread(self, thread_id: str) -> dict[str, Any]:
        """{"id", "subject", "folder", "labels", "read"}."""
        return self._request("GET", f"/threads/{quote(thread_id)}")

    def update_thread(
        self, thread_id: str, *, read: bool | None = None, folder: str | None = None
    ) -> dict[str, Any]:
        """Mark every message read or unread, and/or move the thread to
        another folder (inbox, archive, spam or trash)."""
        body = {k: v for k, v in {"read": read, "folder": folder}.items() if v is not None}
        return self._request("PATCH", f"/threads/{quote(thread_id)}", json=body)

    def list_thread_emails(
        self, thread_id: str, *, limit: int | None = None, after: str | None = None
    ) -> dict[str, Any]:
        """A page of a thread's messages, oldest first, bodies included."""
        return self._request(
            "GET",
            f"/threads/{quote(thread_id)}/emails",
            params={"limit": limit, "after": after},
        )

    # --- sending ---

    def reply(
        self,
        thread_id: str,
        email_id: str,
        *,
        text: str,
        html: str,
        cc: list[str] | None = None,
        idempotency_key: str | None = None,
    ) -> str:
        """Answer `email_id` in its thread; Resend picks the recipients and
        sets the threading headers. Returns the sent email's id."""
        body: dict[str, Any] = {"text": text, "html": html}
        if cc:
            body["cc"] = cc
        answer = self._request(
            "POST",
            f"/threads/{quote(thread_id)}/emails/{quote(email_id)}/reply",
            json=body,
            idempotency_key=idempotency_key,
        )
        return answer["id"]

    def send_new(
        self,
        *,
        to: str,
        subject: str,
        text: str,
        html: str,
        cc: list[str] | None = None,
        idempotency_key: str | None = None,
    ) -> str:
        """Start a thread: a draft with no thread, sent at once (Resend's way
        of writing first from an inbox). Returns the sent email's id."""
        draft = self._request(
            "POST",
            "/drafts",
            json={
                "to": [to],
                "subject": subject,
                "text": text,
                "html": html,
                **({"cc": cc} if cc else {}),
            },
            idempotency_key=idempotency_key,
        )
        sent = self._request("POST", f"/drafts/{quote(draft['id'])}/send")
        return sent["id"]


def _flag(value: bool | None) -> str | None:
    return None if value is None else ("true" if value else "false")


def get_resend_inboxes() -> ResendInboxes:
    settings = get_settings()
    return ResendInboxes(settings.resend_api_key, settings.support_inbox)
