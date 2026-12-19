"""The support inbox: admin routes in front of a Resend inbox."""
import json
from typing import Any

import httpx
import pytest

from app.main import app
from app.services.resend import ResendError
from app.services.resend_inboxes import (
    InboxConflict,
    InboxNotConfigured,
    InboxNotFound,
    ResendInboxes,
    get_resend_inboxes,
)
from app.services.support_format import clean_html, render_markdown

INBOX = "support@wravel.app"


def _thread(thread_id="t1", *, sender="Ana <ana@example.com>", to=(INBOX,), **extra):
    return {
        "id": thread_id, "subject": "Can't add a flight", "from": sender, "to": list(to),
        "cc": [], "bcc": [], "labels": [], "email_count": 2, "has_attachment": False,
        "has_draft": False, "read": False, "received_at": "2026-11-03T10:00:00Z",
        "folder": "inbox", **extra,
    }


def _email(email_id, direction="inbound", **extra):
    return {
        "id": email_id, "direction": direction,
        "from": "Ana <ana@example.com>" if direction == "inbound" else f"Wravel <{INBOX}>",
        "to": [INBOX] if direction == "inbound" else ["ana@example.com"],
        "cc": [], "bcc": [], "reply_to": [], "subject": "Can't add a flight",
        "message_id": f"<{email_id}@mail>", "text": "Hello", "html": None,
        "attachments": [], "read": False, "received_at": "2026-11-03T10:00:00Z", **extra,
    }


class FakeInboxes(ResendInboxes):
    """One inbox's threads, in memory, recording what was asked of it."""

    def __init__(self) -> None:
        self._inbox = INBOX
        self.threads: list[dict[str, Any]] = []
        self.emails: dict[str, list[dict[str, Any]]] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.error: Exception | None = None

    def _call(self, name, **kwargs):
        self.calls.append((name, kwargs))
        if self.error:
            raise self.error

    def get_inbox(self):
        self._call("get_inbox")
        return {"id": "i1", "email_address": INBOX, "unread": 3, "drafts": 1}

    def list_threads(self, **kwargs):
        self._call("list_threads", **kwargs)
        return {"object": "list", "has_more": True, "data": self.threads}

    def search_threads(self, query, **kwargs):
        self._call("search_threads", query=query, **kwargs)
        return {"object": "list", "has_more": False, "data": self.threads[:1]}

    def get_thread(self, thread_id):
        self._call("get_thread", thread_id=thread_id)
        for thread in self.threads:
            if thread["id"] == thread_id:
                return {k: thread[k] for k in ("id", "subject", "folder", "labels", "read")}
        raise InboxNotFound(thread_id)

    def update_thread(self, thread_id, *, read=None, folder=None):
        self._call("update_thread", thread_id=thread_id, read=read, folder=folder)
        thread = next(t for t in self.threads if t["id"] == thread_id)
        if read is not None:
            thread["read"] = read
        if folder is not None:
            thread["folder"] = folder
        return thread

    def list_thread_emails(self, thread_id, *, limit=None, after=None):
        self._call("list_thread_emails", thread_id=thread_id, after=after)
        return {"object": "list", "has_more": False, "data": self.emails.get(thread_id, [])}

    def reply(self, thread_id, email_id, **kwargs):
        self._call("reply", thread_id=thread_id, email_id=email_id, **kwargs)
        return "sent_1"

    def send_new(self, **kwargs):
        self._call("send_new", **kwargs)
        return "sent_2"

    def called(self, name):
        return [kwargs for call, kwargs in self.calls if call == name]


@pytest.fixture
def inbox(client):
    fake = FakeInboxes()
    app.dependency_overrides[get_resend_inboxes] = lambda: fake
    return fake


def test_admin_only(client, inbox, make_user):
    sun = make_user("sun")
    assert client.get("/admin/support/threads", headers=sun).status_code == 403
    assert client.get("/admin/support/threads").status_code == 401


def test_lists_threads_with_the_customer_and_their_account(client, inbox, admin, make_user):
    ana = make_user("ana")
    inbox.threads = [
        _thread("t1"),
        # Started by staff: the customer is who it was sent to.
        _thread("t2", sender=f"Wravel <{INBOX}>", to=["Bo <bo@example.com>"], folder="sent"),
    ]
    response = client.get("/admin/support/threads?read=false&limit=2", headers=admin)
    assert response.status_code == 200, response.text
    body = response.json()
    first, second = body["items"]
    assert first["customer"] == {"address": "ana@example.com", "name": "Ana", "user_id": ana.user_id}
    assert first["last_activity_at"] == "2026-11-03T10:00:00Z"
    assert second["customer"] == {"address": "bo@example.com", "name": "Bo", "user_id": None}
    assert body["has_more"] is True and body["next_after"] == "t2"
    (asked,) = inbox.called("list_threads")
    assert asked == {"folders": None, "read": False, "limit": 2, "after": None}


def test_a_query_searches(client, inbox, admin):
    inbox.threads = [_thread("t1"), _thread("t2")]
    response = client.get(
        "/admin/support/threads", params={"q": " refund ", "folder": ["inbox", "archive"]},
        headers=admin,
    )
    assert [t["id"] for t in response.json()["items"]] == ["t1"]
    (asked,) = inbox.called("search_threads")
    assert asked["query"] == "refund" and asked["folders"] == ["inbox", "archive"]


def test_reads_a_thread_with_its_html_cleaned(client, inbox, admin):
    inbox.threads = [_thread("t1")]
    inbox.emails["t1"] = [
        _email("e1", html='<p onclick="steal()">Hi<script>x()</script><img src="https://t.example/p.gif"></p>'),
        _email("e2", direction="outbound", read=True),
    ]
    response = client.get("/admin/support/threads/t1", headers=admin)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["customer"]["address"] == "ana@example.com"
    first, second = body["messages"]
    assert first["html"] == "<p>Hi</p>"
    assert first["from"] == "Ana <ana@example.com>"
    assert second["direction"] == "outbound"
    # Reading isn't marking read.
    assert inbox.called("update_thread") == []


def test_unknown_thread_is_404(client, inbox, admin):
    assert client.get("/admin/support/threads/nope", headers=admin).status_code == 404


def test_reply_answers_the_latest_inbound_message_in_markdown(client, inbox, admin):
    inbox.threads = [_thread("t1")]
    inbox.emails["t1"] = [_email("e1"), _email("e2", direction="outbound"), _email("e3"), _email("e4", direction="outbound")]
    response = client.post(
        "/admin/support/threads/t1/reply",
        json={"body": "Hi Ana,\n\n- open the trip\n- tap **Add**", "cc": ["Bo@Example.com"],
              "archive": True, "idempotency_key": "k1"},
        headers=admin,
    )
    assert response.status_code == 201, response.text
    (sent,) = inbox.called("reply")
    assert sent["email_id"] == "e3"
    assert sent["text"] == "Hi Ana,\n\n- open the trip\n- tap **Add**"
    assert "<li>tap <strong>Add</strong></li>" in sent["html"]
    assert sent["cc"] == ["Bo@example.com"]
    assert sent["idempotency_key"] == "k1"
    assert inbox.called("update_thread") == [{"thread_id": "t1", "read": True, "folder": "archive"}]
    assert response.json()["folder"] == "archive"


def test_reply_leaves_the_folder_alone_unless_archiving(client, inbox, admin):
    inbox.threads = [_thread("t1")]
    inbox.emails["t1"] = [_email("e1")]
    client.post("/admin/support/threads/t1/reply", json={"body": "Done"}, headers=admin)
    assert inbox.called("update_thread") == [{"thread_id": "t1", "read": True, "folder": None}]


def test_update_marks_read_and_moves_folders(client, inbox, admin):
    inbox.threads = [_thread("t1")]
    response = client.patch(
        "/admin/support/threads/t1", json={"read": False, "folder": "inbox"}, headers=admin
    )
    assert response.status_code == 200, response.text
    assert inbox.called("update_thread") == [{"thread_id": "t1", "read": False, "folder": "inbox"}]
    assert client.patch("/admin/support/threads/t1", json={}, headers=admin).status_code == 422
    assert (
        client.patch("/admin/support/threads/t1", json={"folder": "sent"}, headers=admin).status_code
        == 422
    )


def test_writing_first_starts_a_thread(client, inbox, admin):
    response = client.post(
        "/admin/support/threads",
        json={"to": "ana@example.com", "subject": "Your refund", "body": "It's *on its way*."},
        headers=admin,
    )
    assert response.status_code == 201, response.text
    assert response.json() == {"email_id": "sent_2"}
    (sent,) = inbox.called("send_new")
    assert sent["to"] == "ana@example.com" and sent["subject"] == "Your refund"
    assert "<em>on its way</em>" in sent["html"]


def test_counts(client, inbox, admin):
    assert client.get("/admin/support/counts", headers=admin).json() == {"unread": 3, "drafts": 1}


def test_preview_renders_markdown(client, admin):
    response = client.post("/admin/support/preview", json={"body": "1. one\n2. two"}, headers=admin)
    assert "<ol>\n<li>one</li>\n<li>two</li>\n</ol>" in response.json()["html"]


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (InboxNotConfigured("SUPPORT_INBOX is not set"), 503),
        (InboxConflict("409"), 409),
        (ResendError("Resend returned 500"), 502),
    ],
)
def test_resend_failures(client, inbox, admin, error, code):
    inbox.error = error
    assert client.get("/admin/support/counts", headers=admin).status_code == code


# --- the formatting ---


def test_markdown_is_rendered_and_raw_html_is_not_passed_through():
    html = render_markdown("**bold** <script>alert(1)</script> [x](javascript:alert(1)) [ok](https://wravel.app)")
    assert "<strong>bold</strong>" in html
    assert "<script>" not in html and 'href="javascript' not in html
    assert '<a href="https://wravel.app" rel="noopener noreferrer nofollow">ok</a>' in html


def test_cleaning_keeps_formatting_and_drops_the_rest():
    assert clean_html("<ul><li><b>a</b></li></ul><style>p{}</style><form><input></form>") == (
        "<ul><li><b>a</b></li></ul>"
    )
    assert clean_html("<script>x()</script>") is None
    assert clean_html(None) is None


# --- the client, against Resend's HTTP API ---


def _client(handler, inbox=INBOX, key="re_key"):
    http = httpx.Client(base_url="https://api.resend.com", transport=httpx.MockTransport(handler))
    return ResendInboxes(key, inbox, http=http)


def test_client_requests():
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        if request.url.path.endswith("/drafts"):
            return httpx.Response(200, json={"object": "inbox_draft", "id": "d1"})
        if request.url.path.endswith("/send") or request.url.path.endswith("/reply"):
            return httpx.Response(200, json={"id": "sent"})
        return httpx.Response(200, json={"object": "list", "has_more": False, "data": []})

    inboxes = _client(handler)
    inboxes.list_threads(folders=["inbox", "archive"], read=False, limit=5)
    inboxes.reply("t1", "e1", text="t", html="<p>t</p>", idempotency_key="k1")
    assert inboxes.send_new(to="ana@example.com", subject="Hi", text="t", html="<p>t</p>") == "sent"
    inboxes.update_thread("t1", folder="archive")

    listing, reply, draft, send, patch = seen
    assert listing.url.path == "/inboxes/support@wravel.app/threads"
    assert dict(listing.url.params) == {"folders": "inbox,archive", "read": "false", "limit": "5"}
    assert listing.headers["authorization"] == "Bearer re_key"
    assert reply.url.path == "/inboxes/support@wravel.app/threads/t1/emails/e1/reply"
    assert reply.headers["idempotency-key"] == "k1"
    assert json.loads(reply.content) == {"text": "t", "html": "<p>t</p>"}
    assert json.loads(draft.content)["to"] == ["ana@example.com"]
    assert send.url.path == "/inboxes/support@wravel.app/drafts/d1/send"
    assert patch.method == "PATCH" and json.loads(patch.content) == {"folder": "archive"}


def test_client_errors():
    for code, error in ((404, InboxNotFound), (409, InboxConflict), (500, ResendError)):
        inboxes = _client(lambda request, code=code: httpx.Response(code, json={}))
        with pytest.raises(error):
            inboxes.get_thread("t1")
    with pytest.raises(InboxNotConfigured):
        _client(lambda r: httpx.Response(200), inbox=None).get_inbox()
    with pytest.raises(InboxNotConfigured):
        _client(lambda r: httpx.Response(200), key=None).get_inbox()


def test_an_inbox_resend_doesnt_have_is_a_setup_problem(client, inbox, admin):
    inbox.error = InboxNotFound("Inbox not found")
    response = client.get("/admin/support/counts", headers=admin)
    assert response.status_code == 503
    assert "no inbox support@wravel.app" in response.json()["detail"]
