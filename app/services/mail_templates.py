"""The emails the server writes: an HTML part for mail apps and a plain-text
part for everything else, saying the same thing.

The HTML is built for email clients, not browsers: tables for layout, inline
styles, no images or web fonts, and nothing that needs CSS beyond that. The
colours are the apps' (wravel-web src/brand/tokens.css).

Nothing a registrant typed goes into an email (not even their display name):
anyone can register any address, so whatever they type would be sent from
our domain to a stranger."""

from html import escape

from app.services.mailer import Mail

TERRACOTTA = "#b06b45"
CREAM = "#f2e8d6"
RUST = "#8c4d2e"
INK = "#1a1a1c"
MUTED = "#6b6461"
PAGE = "#f6f1ea"
FONT = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif"


def _layout(*, title: str, preheader: str, body: str) -> str:
    """The frame every email shares: a terracotta header with the wordmark
    (lowercase, as on the website), a
    white card for `body` (HTML), and a short footer. `preheader` is the
    line inbox lists show after the subject; it isn't shown in the email."""
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light">
<meta name="supported-color-schemes" content="light">
<title>{escape(title)}</title>
</head>
<body style="margin:0;padding:0;background:{PAGE};">
<div style="display:none;max-height:0;overflow:hidden;opacity:0;">{escape(preheader)}</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background:{PAGE};">
<tr><td align="center" style="padding:32px 16px;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="max-width:480px;">
<tr><td style="background:{TERRACOTTA};border-radius:16px 16px 0 0;padding:20px 32px;font-family:{FONT};font-size:22px;font-weight:700;letter-spacing:0.3px;color:{CREAM};">wravel</td></tr>
<tr><td style="background:#ffffff;border-radius:0 0 16px 16px;padding:32px;font-family:{FONT};font-size:16px;line-height:1.5;color:{INK};">
{body}
</td></tr>
<tr><td style="padding:20px 32px 0;font-family:{FONT};font-size:12px;line-height:1.5;color:{MUTED};text-align:center;">
wravel &middot; Plan trips together.<br>This is an automated message; replies aren&rsquo;t read.
</td></tr>
</table>
</td></tr>
</table>
</body>
</html>"""


def verification_code(to: str, code: str, minutes: int) -> Mail:
    """The 6-digit code that proves `to` is theirs. The code leads the subject
    so it shows in notifications and inbox lists, and iOS offers it to fill in."""
    subject = f"{code} is your Wravel verification code"
    ignore = (
        "If you didn’t try to sign up for Wravel, you can ignore this email. "
        "Nobody can use this address on Wravel without the code."
    )
    text = (
        f"Your Wravel verification code is:\n\n"
        f"    {code}\n\n"
        f"Enter it in the app to confirm your email address. "
        f"It expires in {minutes} minutes.\n\n"
        f"{ignore}\n\n"
        f"— Wravel\n"
    )
    body = f"""<h1 style="margin:0 0 12px;font-size:22px;line-height:1.3;font-weight:700;color:{INK};">Confirm your email</h1>
<p style="margin:0 0 24px;">Enter this code in Wravel to finish signing up.</p>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
<tr><td align="center" style="background:{CREAM};border-radius:10px;padding:20px 12px;font-family:'SF Mono',Menlo,Consolas,'Courier New',monospace;font-size:34px;font-weight:700;letter-spacing:10px;color:{RUST};">{escape(code)}</td></tr>
</table>
<p style="margin:24px 0 0;">The code expires in {minutes} minutes.</p>
<p style="margin:16px 0 0;font-size:14px;color:{MUTED};">{escape(ignore)}</p>"""
    html = _layout(
        title="Confirm your email",
        preheader=f"Enter {code} in Wravel to confirm your email. It expires in {minutes} minutes.",
        body=body,
    )
    return Mail(to=to, subject=subject, text=text, html=html)


def _button(label: str, href: str) -> str:
    """A link styled as a button, built from a table so Outlook draws it."""
    return f"""<table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin:0 auto;">
<tr><td align="center" style="background:{RUST};border-radius:10px;">
<a href="{escape(href)}" style="display:inline-block;padding:14px 28px;font-family:{FONT};font-size:16px;font-weight:600;color:{CREAM};text-decoration:none;">{escape(label)}</a>
</td></tr>
</table>"""


def password_reset(to: str, link: str, minutes: int) -> Mail:
    """The link that opens the app's new-password screen. Spelled out under
    the button too, for mail apps that won't follow a styled link."""
    ignore = (
        "If you didn’t ask to reset your password, you can ignore this email. "
        "Your password stays the same."
    )
    text = (
        f"Someone asked to reset the password for your Wravel account.\n\n"
        f"Open this link on the phone where Wravel is installed to choose a new one:\n\n"
        f"{link}\n\n"
        f"It works once, for {minutes} minutes.\n\n"
        f"{ignore}\n\n"
        f"— Wravel\n"
    )
    body = f"""<h1 style="margin:0 0 12px;font-size:22px;line-height:1.3;font-weight:700;color:{INK};">Reset your password</h1>
<p style="margin:0 0 24px;">Tap the button on the phone where Wravel is installed to choose a new password.</p>
{_button("Reset password", link)}
<p style="margin:24px 0 0;">The link works once, for {minutes} minutes.</p>
<p style="margin:16px 0 0;font-size:14px;color:{MUTED};">{escape(ignore)}</p>
<p style="margin:16px 0 0;font-size:12px;color:{MUTED};word-break:break-all;">If the button doesn’t work, open this link: <a href="{escape(link)}" style="color:{RUST};">{escape(link)}</a></p>"""
    html = _layout(
        title="Reset your password",
        preheader=f"Choose a new password for Wravel. The link works for {minutes} minutes.",
        body=body,
    )
    return Mail(to=to, subject="Reset your Wravel password", text=text, html=html)


def password_changed(to: str) -> Mail:
    """Sent after a reset, so someone whose inbox was used without them
    finds out."""
    warning = (
        "If you didn’t do this, reset your password again from the Wravel app "
        "straight away, and change your email password too."
    )
    text = (
        f"The password for your Wravel account was just changed, and every device "
        f"was signed out.\n\n{warning}\n\n— Wravel\n"
    )
    body = f"""<h1 style="margin:0 0 12px;font-size:22px;line-height:1.3;font-weight:700;color:{INK};">Your password was changed</h1>
<p style="margin:0 0 16px;">The password for your Wravel account was just changed, and every device was signed out.</p>
<p style="margin:0;font-size:14px;color:{MUTED};">{escape(warning)}</p>"""
    html = _layout(
        title="Your password was changed",
        preheader="The password for your Wravel account was just changed.",
        body=body,
    )
    return Mail(to=to, subject="Your Wravel password was changed", text=text, html=html)
