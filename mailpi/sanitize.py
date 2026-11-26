"""HTML sanitization for message body rendering (plan §2.5.3).

Strict bleach allowlist. Strips scripts, on* handlers, javascript: urls,
inline iframes/objects/embeds/forms. Rewrites remote <img> src to a
data-original-src placeholder when allow_remote_images=False so trackers
don't fire on every preview. Inline cid: images pass through.

Public surface:
    sanitize_html(raw_html, allow_remote_images) -> (cleaned_html, n_blocked)
    view_raw(raw_html) -> "<pre>...escaped...</pre>"
"""
from __future__ import annotations

import html as _html
import re

import bleach
from bleach.css_sanitizer import CSSSanitizer

# Tag allowlist — everything else is dropped.
ALLOWED_TAGS = {
    "p", "span", "div", "a", "img", "br", "hr",
    "h1", "h2", "h3", "h4", "h5", "h6",
    "ul", "ol", "li",
    "table", "thead", "tbody", "tr", "td", "th", "tfoot", "caption", "colgroup", "col",
    "blockquote", "pre", "code",
    "b", "i", "u", "strong", "em", "sup", "sub",
    "font", "center", "tt", "small", "big", "s", "strike",
}

# Per-tag attribute allowlist. Anything else (including all on* handlers) is
# stripped by bleach. We add data-original-src so images we rewrite can carry
# the original URL when the sender is on the per-address image-block list.
ALLOWED_ATTRS = {
    "*": ["class", "style", "align", "dir"],
    "a": ["href", "title", "name", "target"],
    "img": ["src", "alt", "title", "width", "height", "data-original-src", "border", "align"],
    "table": ["bgcolor", "border", "cellpadding", "cellspacing", "width", "height", "align"],
    "tr": ["bgcolor", "valign", "align"],
    "td": ["bgcolor", "valign", "align", "colspan", "rowspan", "width", "height"],
    "th": ["bgcolor", "valign", "align", "colspan", "rowspan", "width", "height"],
    "font": ["color", "face", "size"],
    "col": ["span", "width"],
    "colgroup": ["span", "width"],
}

# href protocols only.
ALLOWED_PROTOCOLS = {"http", "https", "mailto", "cid"}

# Tight CSS property allowlist for inline style="..." attributes.
ALLOWED_CSS = [
    "color", "background-color", "text-align", "font-weight", "font-style",
    "text-decoration", "padding", "margin", "border", "font-size",
    "line-height", "width", "height",
]
_CSS_SAN = CSSSanitizer(allowed_css_properties=ALLOWED_CSS)


def _is_remote_http(src: str) -> bool:
    if not src:
        return False
    s = src.strip().lower()
    return s.startswith("http://") or s.startswith("https://")


# Regex used post-bleach to rewrite remote <img> src. We match an <img ...>
# tag, lift the src=, and replace it. Using a regex (not a real parser) is
# fine here because bleach has already neutralised everything dangerous;
# we're just toggling display of allowed <img> tags.
_IMG_TAG = re.compile(r"<img\b([^>]*)>", re.IGNORECASE)
_SRC_DQ = re.compile(r"""\bsrc\s*=\s*"([^"]*)\"""", re.IGNORECASE)
_SRC_SQ = re.compile(r"""\bsrc\s*=\s*'([^']*)'""", re.IGNORECASE)


def _rewrite_remote_images(cleaned: str) -> tuple[str, int]:
    """Walk every <img> in already-sanitized HTML; rewrite remote src.

    Returns (rewritten_html, blocked_count). cid: images are left alone.
    """
    blocked = {"n": 0}

    def _swap(match: re.Match[str]) -> str:
        attrs = match.group(1)
        # Find the existing src (double or single quoted).
        m = _SRC_DQ.search(attrs)
        quote = '"'
        if not m:
            m = _SRC_SQ.search(attrs)
            quote = "'"
        if not m:
            return match.group(0)
        src = m.group(1)
        if not _is_remote_http(src):
            return match.group(0)
        # Strip any existing data-original-src to keep one source of truth.
        attrs_clean = re.sub(
            r'\sdata-original-src\s*=\s*"[^"]*"', "", attrs, flags=re.IGNORECASE
        )
        attrs_clean = re.sub(
            r"\sdata-original-src\s*=\s*'[^']*'", "", attrs_clean, flags=re.IGNORECASE
        )
        # Replace src="..." with src="" + data-original-src="<orig>".
        original_escaped = _html.escape(src, quote=True)
        new_src = f'src=""'
        new_data = f' data-original-src="{original_escaped}"'
        if quote == '"':
            attrs_new = _SRC_DQ.sub(new_src, attrs_clean, count=1) + new_data
        else:
            attrs_new = _SRC_SQ.sub(new_src, attrs_clean, count=1) + new_data
        # If the alt= is empty/missing, signal blocked state to screen readers.
        if not re.search(r"\balt\s*=", attrs_new, flags=re.IGNORECASE):
            attrs_new += ' alt="[image blocked]"'
        blocked["n"] += 1
        return f"<img{attrs_new}>"

    out = _IMG_TAG.sub(_swap, cleaned)
    return out, blocked["n"]


# Tags whose entire body should be discarded along with the tag — bleach
# strip=True drops the tag but keeps the text content, which would expose
# raw script source / CSS to the viewer. We pre-strip these blocks first.
_SCRIPT_BODY = re.compile(r"<script\b[^>]*>.*?</script\s*>", re.IGNORECASE | re.DOTALL)
_STYLE_BODY = re.compile(r"<style\b[^>]*>.*?</style\s*>", re.IGNORECASE | re.DOTALL)
_SELF_CLOSING_DROPPED = re.compile(
    r"<(?:script|style)\b[^>]*/?>", re.IGNORECASE
)


def sanitize_html(raw_html: str, allow_remote_images: bool) -> tuple[str, int]:
    """Run bleach + remote-image policy over an email html body.

    Returns the cleaned HTML and the number of remote images blocked.
    When allow_remote_images=True, src is preserved as-is and the count
    is 0. cid: images are always preserved (served by the attachments
    endpoint a later sub-agent will add).
    """
    if not raw_html:
        return "", 0
    pre = _SCRIPT_BODY.sub("", raw_html)
    pre = _STYLE_BODY.sub("", pre)
    pre = _SELF_CLOSING_DROPPED.sub("", pre)
    cleaned = bleach.clean(
        pre,
        tags=ALLOWED_TAGS,
        attributes=ALLOWED_ATTRS,
        protocols=ALLOWED_PROTOCOLS,
        css_sanitizer=_CSS_SAN,
        strip=True,
        strip_comments=True,
    )
    if allow_remote_images:
        return cleaned, 0
    return _rewrite_remote_images(cleaned)


def view_raw(raw_html: str) -> str:
    """Return raw HTML wrapped in <pre> with full HTML-escaping.

    Used by the "view raw" toggle so the user can inspect the original
    bytes without the browser executing them.
    """
    if raw_html is None:
        raw_html = ""
    return "<pre>" + _html.escape(raw_html, quote=False) + "</pre>"
