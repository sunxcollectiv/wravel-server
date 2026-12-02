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
