"""Cutting a forwarded email down to the message that was forwarded.

People forward a confirmation to a trip inbox, sometimes after it has already
been forwarded along the way. What we keep is the message that was forwarded:
everything the forwarders added above it (their notes, signatures, the
"Forwarded message" banners and the headers under them) is removed. This works
by finding the forwarding, not by recognising a booking, so it treats a
flight, a stay or a concert ticket the same.

It errs on the side of keeping too much. The only place it cuts is an
explicit forward line — Gmail's "---------- Forwarded message ---------",
Apple Mail's "Begin forwarded message:", Yahoo's "----- Forwarded Message
-----", in the common languages — with a header block under it. A reply
("On <date>, <name> wrote:" above quoted text, or Outlook's "-----Original
Message-----" or bare header block) is never cut: in a reply the newest
message is on top, and it is often the change to a booking, with the
outdated original quoted below. So is anything else that only looks like
headers. Whatever isn't cut stays in the body for Claude to read past.

The `From:` of every layer, forward or reply, is read out on the way, original
sender first: who sent the message to whom is how an import decides whose
booking it is when the booking itself names nobody on the trip. A header
block counts as a layer when its `From:` has an address or it sits under a
marker line; an itinerary's "From: Bangkok / To: Newark / Date: …" has
neither, so it is not mistaken for one.

The HTML body goes through the same search, over its visible text, and is cut
at the matching place in the markup, so the original keeps its images and
styling. What's left may close tags it never opened; browsers don't mind.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from email.utils import parseaddr
from html.parser import HTMLParser
from typing import Any

# If the innermost forward would leave less than this much text, it is more
# likely something the booking itself quotes (a host's message) than the
# booking, so the cut steps back out one forward.
MIN_BODY_CHARS = 200

# How far below a marker or `From:` the rest of a header block may reach.
_HEADER_WINDOW = 8

_FROM_KEYS = (
    "from", "de", "von", "da", "van", "från", "fra", "fta", "od", "от",
    "发件人", "寄件者", "寄件人", "差出人", "보낸 사람", "보낸사람",
)
_TO_KEYS = (
    "to", "à", "a", "an", "para", "aan", "till", "til", "кому",
    "收件人", "收件者", "宛先", "받는 사람", "받는사람",
)
_OTHER_KEYS = (
    *_TO_KEYS,
    # date / sent
    "date", "sent", "envoyé", "gesendet", "datum", "enviado", "enviada", "fecha",
    "inviato", "data", "verzonden", "skickat", "sendt", "дата", "отправлено",
    "发送时间", "日期", "時間", "日付", "送信日時", "날짜", "보낸 날짜",
    # cc
    "cc", "kopie", "copie", "copia",
    # subject
    "subject", "objet", "betreff", "asunto", "assunto", "oggetto", "onderwerp",
    "ämne", "emne", "тема", "主题", "主旨", "件名", "제목",
)


def _key_pattern(keys: tuple[str, ...]) -> re.Pattern[str]:
    alternatives = "|".join(re.escape(key) for key in sorted(keys, key=len, reverse=True))
    # Optional `*bold*` from a plain-text rendering, full-width colons in CJK.
    return re.compile(rf"^\s*\**\s*(?:{alternatives})\s*\**\s*[:：]\s*(.*)$", re.IGNORECASE)


_FROM = _key_pattern(_FROM_KEYS)
_TO = _key_pattern(_TO_KEYS)
_OTHER = _key_pattern(_OTHER_KEYS)

# A line that says the message below was forwarded: the only place a cut is made.
_FORWARD_MARKER = re.compile(
    r"^\s*(?:"
    r"-{3,}\s*(?:forwarded message|message transféré|weitergeleitete nachricht"
    r"|mensaje reenviado|mensagem encaminhada|messaggio inoltrato|doorgestuurd bericht"
    r"|vidarebefordrat meddelande|пересылаемое сообщение|转发的邮件|轉寄的郵件|전달된 메시지)"
    r"\s*-{3,}"
    r"|begin forwarded message\s*:|début du message réexpédié\s*:|anfang der weitergeleiteten"
    r" nachricht\s*:|inicio del mensaje reenviado\s*:|início da mensagem reencaminhada\s*:"
    r"|inizio messaggio inoltrato\s*:|begin doorgestuurd bericht\s*:|転送されたメッセージ\s*[:：]"
    r")\s*$",
    re.IGNORECASE,
)
# A line above headers that may as well be a reply's: read for its sender, never cut.
_OTHER_MARKER = re.compile(
    r"^\s*(?:"
    r"-{3,}\s*(?:original message|message d'origine|ursprüngliche nachricht|mensaje original"
    r"|mensagem original|messaggio originale|oorspronkelijk bericht|исходное сообщение"
    r"|原始邮件|원본 메시지)\s*-{3,}"
    r"|_{10,}"
    r")\s*$",
    re.IGNORECASE,
)

_WROTE = re.compile(
    r"^\s*(?:on|le|am|el|em|il|op|den|w dniu)\s.+"
    r"(?:wrote|a écrit|schrieb|escribió|escreveu|ha scritto|schreef|skrev|napisał)\s*:\s*$",
    re.IGNORECASE,
)


@dataclass
class _Layer:
    sender: str | None
    body_line: int  # first line of what this layer wraps
    to: str | None = None  # who the wrapped message was sent to, as written
    forward: bool = False  # under an explicit forward line: the one kind that is cut


def _address(value: str) -> str | None:
    _, addr = parseaddr(value.replace("mailto:", ""))
    addr = addr.strip().lower()
    if "@" not in addr:
        found = re.search(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", value)
        addr = found.group(0).lower() if found else ""
    return addr or None


def _header_block(lines: list[str], start: int, marked: bool) -> _Layer | None:
    """The header block whose `From:` line is `start`, as a layer, or None if
    those lines aren't one."""
    found = _FROM.match(lines[start])
    if found is None:
        return None
    sender = _address(found.group(1))
    if sender is None and not marked:
        return None
    others, last_key, end, to = 0, start, len(lines), None
    for i in range(start + 1, min(start + _HEADER_WINDOW, len(lines))):
        if not lines[i].strip():
            end = i
            break
        if _OTHER.match(lines[i]):
            others, last_key = others + 1, i
            if to is None and (to_line := _TO.match(lines[i])):
                to = to_line.group(1).strip() or None
    else:
        # No blank line closes it: end at its last header, rather than risk
        # taking the message's first line for a wrapped header value.
        end = last_key + 1
    if others < 2:
        return None
    return _Layer(sender, end, to)


def _layers(lines: list[str]) -> list[_Layer]:
    """Every forward/reply layer in the body, outermost first."""
    layers: list[_Layer] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        forward = bool(_FORWARD_MARKER.match(line))
        if forward or _OTHER_MARKER.match(line):
            # Its header block starts on the next non-blank line.
            j = next((j for j in range(i + 1, min(i + 4, len(lines))) if lines[j].strip()), None)
            layer = _header_block(lines, j, marked=True) if j is not None else None
            if layer is not None:
                layer.forward = forward
                layers.append(layer)
                i = layer.body_line
            else:
                i += 1
            continue
        joined = f"{line} {lines[i + 1]}" if i + 1 < len(lines) else line
        if _WROTE.match(line) or (not line.rstrip().endswith(":") and _WROTE.match(joined)):
            wrapped = not _WROTE.match(line)
            layers.append(_Layer(_address(joined if wrapped else line), i + (2 if wrapped else 1)))
            i += 2 if wrapped else 1
            continue
        layer = _header_block(lines, i, marked=False)
        if layer is not None:
            layers.append(layer)
            i = layer.body_line
            continue
        i += 1
    return layers


def _visible_chars(lines: list[str]) -> int:
    return sum(len(line.strip()) for line in lines)


@dataclass
class _Cut:
    start: int = 0  # first line of the forwarded message; 0 when nothing is cut
    senders: list[str] = field(default_factory=list)  # the chain's, original first
    to: str | None = None  # who the forwarded message was sent to


def _innermost(lines: list[str]) -> _Cut:
    layers = _layers(lines)
    forwards = [layer for layer in layers if layer.forward]
    while forwards and _visible_chars(lines[forwards[-1].body_line :]) < MIN_BODY_CHARS:
        # Quoted inside the booking, not a hop on the way to us.
        layers.remove(forwards.pop())
    senders = [layer.sender for layer in reversed(layers) if layer.sender]
    if not forwards:
        return _Cut(senders=senders)
    return _Cut(forwards[-1].body_line, senders, forwards[-1].to)


def _unquote(text: str) -> str:
    """Drop `>` quoting while every non-blank line carries it."""
    while True:
        lines = text.split("\n")
        filled = [line for line in lines if line.strip()]
        if not filled or not all(line.lstrip().startswith(">") for line in filled):
            return text
        text = "\n".join(re.sub(r"^\s*> ?", "", line) for line in lines)


def _strip_text(text: str) -> tuple[str, _Cut]:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    cut = _innermost(lines)
    if cut.start == 0:
        return text, cut
    return _unquote("\n".join(lines[cut.start :])).strip("\n"), cut


# --- HTML: the same search over the visible text, cut in the markup ---

_BREAKS = {
    "br", "p", "div", "tr", "li", "ul", "ol", "table", "blockquote", "hr",
    "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "header", "footer",
}
_HIDDEN = {"style", "script", "head", "title"}


class _VisibleText(HTMLParser):
    """The text a reader sees, one line per rendered line, with where in the
    markup each line's end was produced."""

    def __init__(self, html: str) -> None:
        super().__init__(convert_charrefs=True)
        # Where each line starts, as getpos() counts lines: at "\n" only. (Not
        # splitlines(), which also breaks at "\r", form feeds and U+2028 and so
        # would shift every offset after one.)
        self._line_starts = [0, *(found.end() for found in re.finditer("\n", html))]
        self._html = html
        self._hidden = 0
        self.chunks: list[str] = []
        # For each "\n" emitted, the markup offset just past the tag that made it.
        self.newline_ends: list[int] = []

    def _offset(self) -> int:
        line, column = self.getpos()
        return self._line_starts[line - 1] + column

    def _newline(self) -> None:
        start = self._offset()
        end = self._html.find(">", start)
        self.chunks.append("\n")
        self.newline_ends.append(end + 1 if end != -1 else len(self._html))

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in _HIDDEN:
            self._hidden += 1
        elif tag in _BREAKS and tag not in ("p", "div"):
            self._newline()

    def handle_startendtag(self, tag: str, attrs: Any) -> None:
        if tag in _BREAKS:
            self._newline()

    def handle_endtag(self, tag: str) -> None:
        if tag in _HIDDEN:
            self._hidden = max(0, self._hidden - 1)
        elif tag in _BREAKS and tag != "br":
            self._newline()

    def handle_data(self, data: str) -> None:
        if not self._hidden:
            self.chunks.append(re.sub(r"\s+", " ", data))


def _strip_html(html: str) -> tuple[str, _Cut]:
    parser = _VisibleText(html)
    parser.feed(html)
    parser.close()
    lines = "".join(parser.chunks).split("\n")
    cut = _innermost(lines)
    start = cut.start
    if start == 0:
        return html, cut
    # Line `start` begins right after the newline that ended line `start - 1`:
    # cut the markup just past the tag that made it — or, when `start` is the
    # blank line that closes the header block, past the tag that closes it
    # (Gmail's `</div>` around its headers).
    if not lines[start].strip() and start < len(parser.newline_ends):
        start += 1
    return html[parser.newline_ends[start - 1] :], cut


def strip_forwarding(email: dict[str, Any]) -> dict[str, Any]:
    """The message forwarded inside a received email (Resend's retrieve
    response), as `{"text", "html", "senders", "to"}`: its plain-text and HTML
    bodies with the forwarding above it removed (replies are left in; see the
    module docstring); the From address of every forward and reply layer,
    original sender first; and the To the forwarded message was sent to, as
    its header wrote it (a booking's own recipient is often its traveler). An
    email that wasn't forwarded comes back whole, with no `to`. Nothing else of
    the payload is kept."""
    text, html = email.get("text"), email.get("html")
    text_cut = html_cut = _Cut()
    if text:
        text, text_cut = _strip_text(text)
    if html:
        html, html_cut = _strip_html(html)
    # The plain text reads cleaner, so its reading wins whenever it found anything.
    cut = text_cut if text_cut.start or text_cut.senders else html_cut
    return {"text": text, "html": html, "senders": cut.senders, "to": cut.to}


def strip_stored_payload(raw: Any) -> dict[str, Any] | None:
    """For an email stored before the stripping, which kept Resend's whole
    payload in `raw`: what it is stored as now. None when there's nothing to
    change — no payload, or one already stripped (Resend's payload has an
    `id`; a stripped one never does).

    When no forwarding senders are found, `senders` is left out rather than
    stored empty, so the import keeps falling back to the chain Claude read
    from the same headers when it extracted the email."""
    if not isinstance(raw, dict) or "id" not in raw:
        return None
    stripped = strip_forwarding(raw)
    if not stripped["senders"]:
        del stripped["senders"]
    return stripped
