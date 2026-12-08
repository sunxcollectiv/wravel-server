"""Cutting a forwarded email down to the original message: the forwarders'
notes, signatures and quoted headers go, whichever client wrote them; the
chain's senders are read out on the way."""
from app.services.forwarded_mail import strip_forwarding, strip_stored_payload

# Long enough to be taken as the original, not a short quote inside it.
BOOKING = "\n".join(
    [
        "Your reservation is confirmed.",
        "Confirmation: ABC123",
        "Check-in: Fri, Apr 10, 2026 3:00 PM",
        "Check-out: Mon, Apr 13, 2026 11:00 AM",
        "Guest: Sun Chen",
        "We look forward to welcoming you to Hotel Tokyo, 1-1 Marunouchi, Tokyo.",
        "Questions? Reply to this email or call the front desk any time.",
    ]
)


def _text(body: str) -> dict:
    return strip_forwarding({"id": "re_1", "headers": {"x": "y"}, "text": body})


def test_an_email_that_was_not_forwarded_comes_back_whole():
    assert _text(BOOKING) == {"text": BOOKING, "html": None, "senders": [], "to": None}


def test_only_the_body_is_kept_of_resends_payload():
    out = strip_forwarding({"id": "re_1", "headers": {}, "attachments": [], "text": BOOKING})
    assert set(out) == {"text", "html", "senders", "to"}


def test_gmail_forward():
    out = _text(
        "Here's the hotel.\n\nCheers,\nSun\n\n"
        "---------- Forwarded message ---------\n"
        "From: Hotel Tokyo <stay@hotel.example>\n"
        "Date: Thu, Dec 3, 2026 at 5:42 PM\n"
        "Subject: Your reservation at Hotel Tokyo is confirmed and ready for\n"
        "your arrival\n"
        "To: <sun@example.com>\n\n\n"
        f"{BOOKING}"
    )
    assert out["text"] == BOOKING
    assert out["senders"] == ["stay@hotel.example"]
    assert out["to"] == "<sun@example.com>"


def test_a_double_forward_keeps_the_innermost_and_every_sender_original_first():
    out = _text(
        "fyi\n\n---------- Forwarded message ---------\n"
        "From: Sun Chen <sun@example.com>\nDate: Thu, Dec 3, 2026\nSubject: Fwd: Stay\n"
        "To: <bob@example.com>\n\n\nsee below\n\n"
        "---------- Forwarded message ---------\n"
        "From: <stay@hotel.example>\nDate: Wed, Dec 2, 2026\nSubject: Stay\n"
        "To: <sun@example.com>\n\n\n"
        f"{BOOKING}"
    )
    assert out["text"] == BOOKING
    assert out["senders"] == ["stay@hotel.example", "sun@example.com"]
    assert out["to"] == "<sun@example.com>"


def test_apple_mail_forward():
    out = _text(
        "Sent from my iPhone\n\nBegin forwarded message:\n\n"
        "From: Concert Hall <tickets@hall.example>\nDate: April 2, 2026 at 10:00:00 AM PDT\n"
        "To: Sun Chen <sun@example.com>\nSubject: Your tickets\n\n"
        f"{BOOKING}"
    )
    assert out["text"] == BOOKING
    assert out["senders"] == ["tickets@hall.example"]


def test_outlook_headers_are_read_but_not_cut():
    # Outlook writes forwards and replies alike, so it's left whole: only the
    # sender is read out.
    headers = (
        "From: Rail Co <noreply@rail.example>\nSent: Thursday, April 2, 2026 10:00 AM\n"
        "To: Sun Chen <sun@example.com>\nSubject: Your train\n\n"
    )
    for intro in (
        "FYI\n\n________________________________\n",
        "FYI\n\n-----Original Message-----\n",
        "FYI\n\n",
    ):
        body = f"{intro}{headers}{BOOKING}"
        assert _text(body) == {
            "text": body, "html": None, "senders": ["noreply@rail.example"], "to": None,
        }, intro


def test_yahoo_forward():
    out = _text(
        "----- Forwarded Message -----\n"
        "From: Car Hire <book@cars.example>\nTo: sun@example.com\n"
        "Sent: Thursday, April 2, 2026, 10:00:00 AM PDT\nSubject: Your car\n\n"
        f"{BOOKING}"
    )
    assert out["text"] == BOOKING
    assert out["senders"] == ["book@cars.example"]


def test_french_and_german_forwards():
    french = _text(
        "Début du message réexpédié :\n\n"
        "De: Hôtel Paris <resa@hotel.example>\nObjet: Votre séjour\nDate: 2 avril 2026\n"
        "À: Sun <sun@example.com>\n\n"
        f"{BOOKING}"
    )
    german = _text(
        "---------- Weitergeleitete Nachricht ---------\n"
        "Von: Bahn <info@bahn.example>\nDatum: 2. April 2026\nBetreff: Ihre Fahrkarte\n"
        "An: sun@example.com\n\n"
        f"{BOOKING}"
    )
    assert (french["text"], french["senders"]) == (BOOKING, ["resa@hotel.example"])
    assert (german["text"], german["senders"]) == (BOOKING, ["info@bahn.example"])


def test_a_reply_is_kept_whole_since_its_newest_message_may_change_the_booking():
    quoted = "\n".join(f"> {line}" for line in BOOKING.split("\n"))
    body = (
        "We've moved your stay to Apr 12-15, same room.\n\n"
        "On Thu, Apr 2, 2026 at 10:00 AM Hotel Tokyo <stay@hotel.example>\nwrote:\n\n"
        f"{quoted}"
    )
    out = _text(body)
    assert out["text"] == body
    assert out["senders"] == ["stay@hotel.example"]


def test_a_forwarded_reply_loses_the_forward_and_keeps_the_reply():
    reply = (
        "We've moved your stay to Apr 12-15, same room.\n\n"
        "On Thu, Apr 2, 2026 at 10:00 AM Sun <sun@example.com> wrote:\n\n"
        + "\n".join(f"> {line}" for line in BOOKING.split("\n"))
    )
    out = _text(
        "fyi\n\n---------- Forwarded message ---------\n"
        "From: Hotel Tokyo <stay@hotel.example>\nDate: Fri, Apr 3, 2026\nSubject: Re: Stay\n"
        f"To: <sun@example.com>\n\n\n{reply}"
    )
    assert out["text"] == reply
    # Original first: Sun wrote to the hotel, the hotel replied, Sun forwarded.
    assert out["senders"] == ["sun@example.com", "stay@hotel.example"]


def test_an_itinerarys_from_and_to_are_not_a_forward():
    itinerary = (
        "Your flight is confirmed.\n\nFrom: Bangkok (BKK)\nTo: Newark (EWR)\n"
        "Date: Wed, Jan 6, 2027\n\n" + BOOKING
    )
    assert _text(itinerary)["text"] == itinerary


def test_a_short_message_quoted_inside_the_booking_keeps_the_booking():
    # The host's note quoted at the bottom of the booking is too short to be
    # the original, so the cut stays at the forward above the booking.
    host_note = (
        "\n\n---------- Forwarded message ---------\n"
        "From: Host <host@rentals.example>\nDate: Mon, Mar 30, 2026\nSubject: Hi\n"
        "To: <sun@example.com>\n\nSee you soon!"
    )
    out = _text(
        "---------- Forwarded message ---------\n"
        "From: Rentals <book@rentals.example>\nDate: Tue, Mar 31, 2026\nSubject: Booked\n"
        f"To: <sun@example.com>\n\n{BOOKING}{host_note}"
    )
    assert out["text"] == f"{BOOKING}{host_note}"
    assert out["senders"] == ["book@rentals.example"]


def test_gmail_html_is_cut_after_the_header_block():
    original = '<div><img src="logo.png"><table><tr><td>Hotel Tokyo, confirmation ABC123</td></tr></table>'
    original += "<p>" + BOOKING.replace("\n", "<br>") + "</p></div>"
    html = (
        '<div dir="ltr">Here you go<div class="gmail_signature">Cheers, Sun</div><br><br>'
        '<div class="gmail_quote"><div dir="ltr" class="gmail_attr">'
        "---------- Forwarded message ---------<br>"
        'From: <strong class="gmail_sendername">Hotel Tokyo</strong> '
        '<span>&lt;<a href="mailto:stay@hotel.example">stay@hotel.example</a>&gt;</span><br>'
        "Date: Thu, Dec 3, 2026 at 5:42 PM<br>Subject: Your stay<br>"
        'To: &lt;<a href="mailto:sun@example.com">sun@example.com</a>&gt;<br></div><br><br>'
        f"{original}</div></div>"
    )
    out = strip_forwarding({"html": html})
    assert out["html"] == f"<br><br>{original}</div></div>"
    assert out["senders"] == ["stay@hotel.example"]
    assert out["to"] == "<sun@example.com>"


def test_html_with_no_forward_comes_back_whole():
    html = "<html><head><style>p { color: red }</style></head><body><p>" + BOOKING + "</p></body></html>"
    assert strip_forwarding({"html": html})["html"] == html


# --- emails stored before the stripping ---

FORWARDED = (
    "fyi\n\n---------- Forwarded message ---------\n"
    "From: Hotel Tokyo <stay@hotel.example>\nDate: Thu, Dec 3, 2026\nSubject: Stay\n"
    f"To: <sun@example.com>\n\n\n{BOOKING}"
)


def test_a_stored_payload_is_cut_down_like_a_new_one():
    payload = {"id": "re_1", "headers": {"x": "y"}, "attachments": [], "text": FORWARDED}
    assert strip_stored_payload(payload) == {
        "text": BOOKING, "html": None, "senders": ["stay@hotel.example"], "to": "<sun@example.com>",
    }


def test_a_stored_payload_with_no_senders_keeps_falling_back_to_claudes_chain():
    # No `senders` key, so the import still reads the extraction's sender_emails.
    assert strip_stored_payload({"id": "re_1", "text": BOOKING}) == {
        "text": BOOKING, "html": None, "to": None,
    }


def test_nothing_to_do_for_a_missing_or_already_stripped_payload():
    assert strip_stored_payload(None) is None
    assert strip_stored_payload(strip_forwarding({"text": FORWARDED})) is None


def test_html_line_separators_dont_shift_the_cut():
    # U+2028, form feeds and lone carriage returns aren't line breaks to the
    # HTML parser; counting them as such would move the cut.
    booking = "<p>" + "Your reservation is confirmed, confirmation ABC123. " * 6 + "</p>"
    headers = (
        '<div class="gmail_quote"><div class="gmail_attr">---------- Forwarded message ---------<br>\n'
        "From: Hotel &lt;stay@hotel.example&gt;<br>\nDate: Thu<br>\nSubject: Stay<br>\n"
        "To: &lt;sun@example.com&gt;<br>\n</div><br><br>\n"
    )
    for separator in ("\u2028", "\x0c", "\r"):
        note = f"<div>see{separator}below\n</div>\n" * 5
        out = strip_forwarding({"html": f"{note}{headers}{booking}</div>"})
        assert out["html"] == f"<br><br>\n{booking}</div>", repr(separator)


def test_a_message_right_under_its_headers_keeps_its_first_line():
    body = "BOOKING CONFIRMED: ABC123\n" + BOOKING
    out = _text(
        "---------- Forwarded message ---------\nFrom: Hotel <stay@hotel.example>\n"
        f"Date: Thu, Dec 3, 2026\nSubject: Stay\nTo: <sun@example.com>\n{body}"
    )
    assert out["text"] == body
