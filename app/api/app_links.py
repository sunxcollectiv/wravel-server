"""What lets a link to this server open the Wravel app instead of a browser
(so far, password reset links: app/services/password_reset.py).

- /.well-known/apple-app-site-association: iOS Universal Links. iOS fetches
  it (through Apple's CDN) when the app is installed, and from then on opens
  matching links in the app.
- /.well-known/assetlinks.json: Android App Links, the same for Android.
- /reset-password: what a browser shows when the link opens there anyway
  (no app, a computer, or a mail app that sent it through a redirect). It
  can't reset anything; it offers to open the app, passing on the token."""

from html import escape

from fastapi import APIRouter
from fastapi.responses import HTMLResponse, JSONResponse

from app.config import get_settings
from app.services.mail_templates import CREAM, FONT, INK, MUTED, PAGE, RUST, TERRACOTTA

router = APIRouter(include_in_schema=False)

# Paths the apps open. The custom scheme is the fallback page's way in.
APP_PATHS = ["/reset-password"]
APP_SCHEME = "wravel"
ANDROID_PACKAGE = "app.wravel"


@router.get("/.well-known/apple-app-site-association")
def apple_app_site_association() -> JSONResponse:
    settings = get_settings()
    app_id = f"{settings.apple_team_id}.{settings.apns_topic}"
    return JSONResponse(
        {
            "applinks": {
                "details": [
                    {"appIDs": [app_id], "components": [{"/": path} for path in APP_PATHS]}
                ]
            }
        }
    )


@router.get("/.well-known/assetlinks.json")
def asset_links() -> JSONResponse:
    raw = get_settings().android_cert_fingerprints or ""
    fingerprints = [f.strip().upper() for f in raw.split(",") if f.strip()]
    if not fingerprints:
        return JSONResponse([])
    return JSONResponse(
        [
            {
                "relation": ["delegate_permission/common.handle_all_urls"],
                "target": {
                    "namespace": "android_app",
                    "package_name": ANDROID_PACKAGE,
                    "sha256_cert_fingerprints": fingerprints,
                },
            }
        ]
    )


@router.get("/reset-password", response_class=HTMLResponse)
def reset_password_page() -> HTMLResponse:
    # The token is in the URL's fragment, which the browser never sends: the
    # script copies it onto the app link, and nothing here sees it.
    app_link = escape(f"{APP_SCHEME}://reset-password")
    return HTMLResponse(
        f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer">
<meta name="robots" content="noindex">
<title>Reset your Wravel password</title>
</head>
<body style="margin:0;background:{PAGE};font-family:{FONT};color:{INK};">
<main style="max-width:420px;margin:48px auto;padding:0 16px;">
<div style="background:{TERRACOTTA};color:{CREAM};border-radius:16px 16px 0 0;padding:20px 28px;font-size:22px;font-weight:700;">wravel</div>
<div style="background:#fff;border-radius:0 0 16px 16px;padding:28px;line-height:1.5;">
<h1 style="margin:0 0 12px;font-size:22px;">Reset your password</h1>
<p style="margin:0 0 24px;">Passwords are reset in the Wravel app. Open this on the phone where Wravel is installed.</p>
<a id="open" href="{app_link}" style="display:block;text-align:center;background:{RUST};color:{CREAM};text-decoration:none;font-weight:600;padding:14px;border-radius:10px;">Open in Wravel</a>
<p style="margin:20px 0 0;font-size:14px;color:{MUTED};">On a computer? Open the email on your phone instead. The link works once, for 30 minutes.</p>
</div>
</main>
<script>
document.getElementById("open").href = "{app_link}" + window.location.hash;
</script>
</body>
</html>""",
        headers={
            "Cache-Control": "no-store",
            # Never inside another site's frame.
            "X-Frame-Options": "DENY",
            "Content-Security-Policy": "frame-ancestors 'none'",
        },
    )
