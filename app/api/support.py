"""The support inbox, for the admin console. Included under /admin
(app/api/admin.py), so admin-only.

The mail itself lives in a Resend inbox (SUPPORT_INBOX): Resend receives it,
threads it, keeps it, and knows what's read and which folder each thread is
in. These routes stand between it and the console, so the Resend key stays
on the server, and add what Resend doesn't: replies written in Markdown and
sent as HTML and plain text, inbound HTML cleaned before the console shows
it, and each customer linked to their account.
"""
import uuid
from datetime import datetime
from email.utils import parseaddr
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.deps import SessionDep
from app.models import User
from app.schemas import (
    SupportAttachment,
    SupportCounts,
    SupportCustomer,
    SupportFolder,
    SupportLabel,
    SupportMessageRead,
    SupportPreview,
    SupportPreviewRequest,
    SupportReplyCreate,
    SupportSent,
    SupportThreadCreate,
    SupportThreadPage,
    SupportThreadRead,
    SupportThreadSummary,
    SupportThreadUpdate,
)
from app.services.resend import ResendError, ResendNotConfigured
from app.services.resend_inboxes import (
    InboxConflict,
    InboxNotFound,
    ResendInboxes,
    get_resend_inboxes,
)
from app.services.support_format import clean_html, render_markdown

router = APIRouter(prefix="/support", tags=["admin/support"])

InboxDep = Annotated[ResendInboxes, Depends(get_resend_inboxes)]

# A thread longer than this shows its first messages only.
MAX_THREAD_PAGES = 10
PAGE = 100


def _resend(call):
    try:
        return call()
    except ResendNotConfigured as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, f"The support inbox is not configured: {exc}"
        ) from None
    except InboxNotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Thread not found") from None
    except InboxConflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    except ResendError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from None


def _get_inbox(inbox: ResendInboxes) -> dict[str, Any]:
    """The inbox itself. Resend not knowing it is a setup problem, not a
    missing thread: SUPPORT_INBOX names an inbox that was never created in
    Resend (Inboxes), or one in another Resend account than RESEND_API_KEY's."""
    try:
        return _resend(inbox.get_inbox)
    except HTTPException as exc:
        if exc.status_code != status.HTTP_404_NOT_FOUND:
            raise
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            f"Resend has no inbox {inbox.address} (SUPPORT_INBOX); create it under Inboxes",
        ) from None


def _time(value: Any) -> datetime:
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _inbox_address(inbox: ResendInboxes) -> str:
    """The inbox's own address, to tell the customer's side from ours."""
    configured = inbox.address or ""
    if "@" in configured:
        return configured.strip().lower()
    return str(_get_inbox(inbox)["email_address"]).lower()


def _customer_of(own: str, sender: str | None, recipients: list[str]) -> tuple[str | None, str | None]:
    """(address, name) of the other side: the sender, unless that's us."""
    name, address = parseaddr(sender or "")
    if address and address.lower() != own:
        return address.lower(), name or None
    for recipient in recipients:
        name, address = parseaddr(recipient)
        if address and address.lower() != own:
            return address.lower(), name or None
    return None, None


def _accounts(session: Session, addresses: set[str]) -> dict[str, uuid.UUID]:
    """The verified accounts with these (lowercased) addresses."""
    if not addresses:
        return {}
    rows = session.execute(
        select(func.lower(User.email), User.id).where(
            func.lower(User.email).in_(addresses), User.email_verified_at.is_not(None)
        )
    )
    return {address: user_id for address, user_id in rows}


def _customers(
    session: Session, sides: list[tuple[str | None, str | None]]
) -> list[SupportCustomer]:
    accounts = _accounts(session, {address for address, _ in sides if address})
    return [
        SupportCustomer(address=address, name=name, user_id=accounts.get(address or ""))
        for address, name in sides
    ]


def _labels(thread: dict[str, Any]) -> list[SupportLabel]:
    return [SupportLabel.model_validate(label) for label in thread.get("labels") or []]


def _message(email: dict[str, Any]) -> SupportMessageRead:
    return SupportMessageRead(
        id=email["id"],
        direction=email["direction"],
        from_=email.get("from") or "",
        to=email.get("to") or [],
        cc=email.get("cc") or [],
        reply_to=email.get("reply_to") or [],
        subject=email.get("subject"),
        text=email.get("text"),
        html=clean_html(email.get("html")),
        attachments=[SupportAttachment.model_validate(a) for a in email.get("attachments") or []],
        read=bool(email.get("read")),
        received_at=_time(email["received_at"]),
    )


def _emails(inbox: ResendInboxes, thread_id: str) -> list[dict[str, Any]]:
    emails: list[dict[str, Any]] = []
    after = None
    for _ in range(MAX_THREAD_PAGES):
        page = _resend(lambda: inbox.list_thread_emails(thread_id, limit=PAGE, after=after))
        emails.extend(page.get("data") or [])
        if not page.get("has_more") or not emails:
            break
        after = emails[-1]["id"]
    return emails


def _thread_read(
    session: Session, inbox: ResendInboxes, thread_id: str
) -> SupportThreadRead:
    thread = _resend(lambda: inbox.get_thread(thread_id))
    emails = _emails(inbox, thread_id)
    own = _inbox_address(inbox)
    first = emails[0] if emails else {}
    (customer,) = _customers(
        session, [_customer_of(own, first.get("from"), first.get("to") or [])]
    )
    return SupportThreadRead(
        id=thread["id"],
        subject=thread.get("subject"),
        folder=thread["folder"],
        read=bool(thread.get("read")),
        customer=customer,
        labels=_labels(thread),
        messages=[_message(e) for e in emails],
    )


@router.get("/threads", response_model=SupportThreadPage, summary="[admin] List support threads")
def list_threads(
    session: SessionDep,
    inbox: InboxDep,
    folder: Annotated[
        list[SupportFolder] | None,
        Query(description="the folders to list; repeat for several. The inbox when omitted"),
    ] = None,
    read: Annotated[
        bool | None,
        Query(description="true: only threads read through; false: only ones with something unread"),
    ] = None,
    q: Annotated[
        str | None,
        Query(
            max_length=256,
            description='search: words, "a phrase", -excluded. New mail can take a minute to be found',
        ),
    ] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    after: Annotated[str | None, Query(description="a page's `next_after`, for the next one")] = None,
) -> SupportThreadPage:
    """The support inbox, the most recently active thread first."""
    filters = {"folders": folder, "read": read, "limit": limit, "after": after}
    if q and q.strip():
        page = _resend(lambda: inbox.search_threads(q.strip(), **filters))
    else:
        page = _resend(lambda: inbox.list_threads(**filters))
    threads = page.get("data") or []
    own = _inbox_address(inbox) if threads else ""
    customers = _customers(
        session, [_customer_of(own, t.get("from"), t.get("to") or []) for t in threads]
    )
    items = [
        SupportThreadSummary(
            id=t["id"],
            subject=t.get("subject"),
            folder=t["folder"],
            read=bool(t.get("read")),
            email_count=t.get("email_count") or 0,
            has_attachment=bool(t.get("has_attachment")),
            last_activity_at=_time(t["received_at"]),
            customer=customer,
            labels=_labels(t),
        )
        for t, customer in zip(threads, customers, strict=True)
    ]
    has_more = bool(page.get("has_more"))
    return SupportThreadPage(
        items=items, has_more=has_more, next_after=items[-1].id if has_more and items else None
    )


@router.get("/counts", response_model=SupportCounts, summary="[admin] Support inbox counts")
def counts(inbox: InboxDep) -> SupportCounts:
    """How many threads in the inbox have unread mail, and how many drafts
    are waiting."""
    found = _get_inbox(inbox)
    return SupportCounts(unread=found.get("unread") or 0, drafts=found.get("drafts") or 0)


@router.post(
    "/threads",
    response_model=SupportSent,
    status_code=status.HTTP_201_CREATED,
    summary="[admin] Write to a customer",
)
def create_thread(body: SupportThreadCreate, inbox: InboxDep) -> SupportSent:
    """Start a conversation from the support inbox: a new thread, its first
    message sent to `to`. The body is Markdown. The thread shows in the
    `sent` folder until the customer answers."""
    email_id = _resend(
        lambda: inbox.send_new(
            to=str(body.to),
            subject=body.subject,
            text=body.body,
            html=render_markdown(body.body),
            cc=[str(a) for a in body.cc],
            idempotency_key=body.idempotency_key,
        )
    )
    return SupportSent(email_id=email_id)


@router.get(
    "/threads/{thread_id}", response_model=SupportThreadRead, summary="[admin] Read a support thread"
)
def get_thread(thread_id: str, session: SessionDep, inbox: InboxDep) -> SupportThreadRead:
    """A thread with its messages, oldest first. Reading it here doesn't
    mark it read: PATCH it with `read: true` for that."""
    return _thread_read(session, inbox, thread_id)


@router.patch(
    "/threads/{thread_id}", response_model=SupportThreadRead, summary="[admin] Update a support thread"
)
def update_thread(
    thread_id: str, body: SupportThreadUpdate, session: SessionDep, inbox: InboxDep
) -> SupportThreadRead:
    """Mark a thread read or unread, and move it between folders: `archive`
    when it's dealt with, `inbox` to bring it back."""
    if body.read is None and body.folder is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Nothing to change")
    _resend(lambda: inbox.update_thread(thread_id, read=body.read, folder=body.folder))
    return _thread_read(session, inbox, thread_id)


@router.post(
    "/threads/{thread_id}/reply",
    response_model=SupportThreadRead,
    status_code=status.HTTP_201_CREATED,
    summary="[admin] Reply to a support thread",
)
def reply(
    thread_id: str, body: SupportReplyCreate, session: SessionDep, inbox: InboxDep
) -> SupportThreadRead:
    """Answer the customer's latest message in Markdown, threaded under it
    (Resend sets the recipients and reply headers). Replying marks the
    thread read; `archive` also moves it to the archive."""
    emails = _emails(inbox, thread_id)
    if not emails:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Thread not found")
    answering = next(
        (e for e in reversed(emails) if e.get("direction") == "inbound"), emails[-1]
    )
    _resend(
        lambda: inbox.reply(
            thread_id,
            answering["id"],
            text=body.body,
            html=render_markdown(body.body),
            cc=[str(a) for a in body.cc],
            idempotency_key=body.idempotency_key,
        )
    )
    _resend(
        lambda: inbox.update_thread(
            thread_id, read=True, folder="archive" if body.archive else None
        )
    )
    return _thread_read(session, inbox, thread_id)


@router.post("/preview", response_model=SupportPreview, summary="[admin] Preview a reply")
def preview(body: SupportPreviewRequest) -> SupportPreview:
    """The HTML a Markdown body would be sent as, to show before sending.
    Nothing is sent."""
    return SupportPreview(html=render_markdown(body.body))
