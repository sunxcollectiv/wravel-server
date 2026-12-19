"""The bodies of support email: what staff write, and what customers send.

Staff write Markdown (bullet and numbered lists, bold, italics, links,
headings, quotes, code). It is sent as two parts: the Markdown itself as the
plain-text part, which reads fine as it is, and HTML rendered from it. Raw
HTML in the Markdown is shown as text, not passed through.

Customers' HTML is untrusted, and the console that shows it holds an admin
token, so every HTML body is cleaned before it is stored: no scripts, styles,
event handlers, forms or frames, links only to http(s) and mailto, and no
images, since a remote image tells the sender when, and from where, staff
opened their mail (inline ones point at attachments and wouldn't show anyway).
"""
import nh3
from markdown_it import MarkdownIt

_markdown = MarkdownIt("commonmark", {"html": False, "breaks": True}).enable(["strikethrough", "table"])

# What survives in a stored body: text formatting, lists, links, quotes and
# tables. Everything else is dropped, its text kept.
ALLOWED_TAGS = {
    "a", "abbr", "b", "blockquote", "br", "code", "dd", "del", "div", "dl", "dt",
    "em", "h1", "h2", "h3", "h4", "h5", "h6", "hr", "i", "li", "ol", "p", "pre",
    "s", "small", "span", "strike", "strong", "sub", "sup", "table", "tbody",
    "td", "tfoot", "th", "thead", "tr", "u", "ul",
}
ALLOWED_ATTRIBUTES = {
    "a": {"href", "title"},
    "td": {"colspan", "rowspan"},
    "th": {"colspan", "rowspan"},
    "ol": {"start"},
}
URL_SCHEMES = {"http", "https", "mailto"}

# Kept plain so it survives the mail clients that strip <style>.
_WRAPPER = (
    '<div style="font-family: -apple-system, BlinkMacSystemFont, \'Segoe UI\','
    ' Helvetica, Arial, sans-serif; font-size: 15px; line-height: 1.5;'
    ' color: #1a1a1a;">{body}</div>'
)


def clean_html(html: str | None) -> str | None:
    """`html` with everything unsafe to show taken out. None for none, or
    for a body with nothing left in it."""
    if not html:
        return None
    cleaned = nh3.clean(
        html,
        tags=ALLOWED_TAGS,
        attributes=ALLOWED_ATTRIBUTES,
        url_schemes=URL_SCHEMES,
        link_rel="noopener noreferrer nofollow",
        # Dropped elements whose text isn't content.
        clean_content_tags={"script", "style", "title", "head"},
    ).strip()
    return cleaned or None


def render_markdown(markdown: str) -> str:
    """The HTML part for a message staff wrote in Markdown: rendered, cleaned
    like any stored body, and wrapped in a plain font."""
    body = clean_html(_markdown.render(markdown)) or ""
    return _WRAPPER.format(body=body)

