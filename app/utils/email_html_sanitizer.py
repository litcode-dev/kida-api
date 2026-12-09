"""Allowlist HTML sanitizer and plain-text converter for admin broadcast emails.

Admin broadcast bodies may come from a rich-text editor (bold, italic,
underline, strikethrough, font family, font size, colors, alignment, headings,
lists, blockquotes, links, inline images). We allowlist tags, attributes, URL
schemes, and CSS properties so arbitrary scripts, event handlers, forms, or
malicious styles can never reach user inboxes.
"""
from html import escape
from html.parser import HTMLParser
import re

_ALLOWED_TAGS = frozenset({
    "p", "div", "br", "hr",
    "h1", "h2", "h3", "h4",
    "blockquote", "ul", "ol", "li",
    "strong", "b", "em", "i", "u", "s", "strike", "del",
    "span", "small", "sub", "sup", "code",
    "a", "img",
})

_FULL_EMAIL_EXTRA_TAGS = frozenset({
    "table", "thead", "tbody", "tfoot", "tr", "td", "th", "center",
})

_TABLE_ATTRS = frozenset({
    "width", "height", "cellpadding", "cellspacing", "align", "valign",
    "bgcolor", "border", "colspan", "rowspan", "role",
})

_VOID_TAGS = frozenset({"br", "hr", "img"})

# Tags whose entire subtree (including inner text) is dropped.
_DROP_CONTENT_TAGS = frozenset({
    "script", "style", "iframe", "object", "embed",
    "form", "input", "button", "textarea", "select",
    "svg", "math", "noscript", "head", "title",
})

_SAFE_LINK_SCHEMES = ("https://", "http://", "mailto:")
_SAFE_IMG_SCHEMES = ("https://", "http://")

# Default inline styles prepended so rich-editor output looks clean across
# Gmail, Apple Mail, and Outlook while still allowing editor overrides.
_DEFAULT_TAG_STYLES = {
    "p": "margin:0 0 16px 0;font-size:15px;line-height:1.6;color:#333;",
    "h1": "margin:0 0 16px 0;font-size:26px;font-weight:800;line-height:1.25;color:#0a0a0a;",
    "h2": "margin:0 0 14px 0;font-size:21px;font-weight:700;line-height:1.3;color:#0a0a0a;",
    "h3": "margin:0 0 12px 0;font-size:18px;font-weight:700;line-height:1.35;color:#0a0a0a;",
    "h4": "margin:0 0 10px 0;font-size:16px;font-weight:700;line-height:1.4;color:#0a0a0a;",
    "ul": "margin:0 0 16px 0;padding-left:22px;font-size:15px;line-height:1.6;color:#333;",
    "ol": "margin:0 0 16px 0;padding-left:22px;font-size:15px;line-height:1.6;color:#333;",
    "li": "margin:0 0 6px 0;",
    "blockquote": (
        "margin:0 0 16px 0;padding:12px 16px;border-left:3px solid #1FBF62;"
        "background:#ebe5da;font-size:15px;line-height:1.6;color:#333;"
    ),
    "a": "color:#0a0a0a;text-decoration:underline;font-weight:600;",
    "hr": "border:0;border-top:1px solid #d5cfc4;margin:20px 0;",
    "code": "font-family:'Courier New',monospace;background:#e4ded3;padding:2px 5px;border-radius:3px;font-size:13px;",
    "img": "display:block;max-width:100%;height:auto;border:0;border-radius:6px;margin:16px 0;",
}

_COLOR_RE = re.compile(
    r"^(#[0-9a-fA-F]{3}|#[0-9a-fA-F]{6}|rgb\(\s*\d{1,3}\s*,\s*\d{1,3}\s*,\s*\d{1,3}\s*\)|[a-zA-Z]{3,20})$"
)
_SIZE_RE = re.compile(r"^(\d+(?:\.\d+)?)(px|pt|em|rem|%)$")
_SPACING_RE = re.compile(r"^(?:0|auto|-?\d+(?:\.\d+)?(?:px|em|rem|%))(?:\s+(?:0|auto|-?\d+(?:\.\d+)?(?:px|em|rem|%))){0,3}$")
_LINE_HEIGHT_RE = re.compile(r"^(\d+(?:\.\d+)?)(px|em|%)?$")
_FONT_FAMILY_RE = re.compile(r"^[A-Za-z0-9 ,'\-\"]+$")
_FONT_WEIGHT_VALUES = frozenset({"normal", "bold", "bolder", "lighter", "100", "200", "300", "400", "500", "600", "700", "800", "900"})
_FONT_STYLE_VALUES = frozenset({"normal", "italic", "oblique"})
_TEXT_ALIGN_VALUES = frozenset({"left", "center", "right", "justify"})
_TEXT_DECORATION_VALUES = frozenset({"none", "underline", "line-through", "underline line-through", "line-through underline"})
_DISPLAY_VALUES = frozenset({"block", "inline", "inline-block", "table", "table-cell", "none"})
_VALIGN_VALUES = frozenset({"top", "middle", "bottom", "baseline"})
_TEXT_TRANSFORM_VALUES = frozenset({"none", "uppercase", "lowercase", "capitalize"})
_BORDER_COLLAPSE_VALUES = frozenset({"collapse", "separate"})
_BORDER_RE = re.compile(r"^(?:0|none|\d+(?:\.\d+)?px\s+(?:solid|dashed|dotted)\s+(?:#[0-9a-fA-F]{3}|#[0-9a-fA-F]{6}|[a-zA-Z]{3,20}))$")
_DIMENSION_RE = re.compile(r"^(?:0|auto|\d+(?:\.\d+)?(?:px|%|em|rem))$")
_TABLE_ATTR_VAL_RE = re.compile(r"^[A-Za-z0-9#%_.\-\s]{1,40}$")


def _sanitize_css_value(prop: str, raw: str, *, allow_layout: bool = False) -> str | None:
    val = " ".join(raw.strip().split())
    if not val:
        return None
    lower = val.lower()
    # Reject any CSS function/directive tricks outright.
    if any(bad in lower for bad in ("url(", "expression(", "javascript:", "@import", "behavior:")):
        return None

    if prop in ("color", "background-color"):
        return val if _COLOR_RE.match(val) else None
    if prop == "font-weight":
        return lower if lower in _FONT_WEIGHT_VALUES else None
    if prop == "font-style":
        return lower if lower in _FONT_STYLE_VALUES else None
    if prop == "text-align":
        return lower if lower in _TEXT_ALIGN_VALUES else None
    if prop == "text-decoration":
        return lower if lower in _TEXT_DECORATION_VALUES else None
    if prop == "font-size":
        m = _SIZE_RE.match(lower)
        if not m:
            return None
        num, unit = float(m.group(1)), m.group(2)
        if unit == "px" and not (8 <= num <= 72):
            return None
        return lower
    if prop == "line-height":
        return lower if _LINE_HEIGHT_RE.match(lower) else None
    if prop == "font-family":
        if len(val) <= 120 and _FONT_FAMILY_RE.match(val):
            return val
        return None
    if prop in (
        "letter-spacing", "margin", "margin-top", "margin-bottom", "margin-left", "margin-right",
        "padding", "padding-top", "padding-right", "padding-bottom", "padding-left",
    ):
        return lower if _SPACING_RE.match(lower) else None

    if allow_layout:
        if prop == "background":
            return val if _COLOR_RE.match(val) else None
        if prop in ("width", "max-width", "min-width", "height"):
            return lower if _DIMENSION_RE.match(lower) else None
        if prop == "border-radius":
            return lower if _SPACING_RE.match(lower) else None
        if prop in ("border", "border-top", "border-bottom", "border-left", "border-right"):
            return lower if _BORDER_RE.match(lower) else None
        if prop == "display":
            return lower if lower in _DISPLAY_VALUES else None
        if prop == "vertical-align":
            return lower if lower in _VALIGN_VALUES else None
        if prop == "text-transform":
            return lower if lower in _TEXT_TRANSFORM_VALUES else None
        if prop == "border-collapse":
            return lower if lower in _BORDER_COLLAPSE_VALUES else None

    return None


def _sanitize_style(style_attr: str, *, allow_layout: bool = False) -> str:
    cleaned: list[str] = []
    for part in style_attr.split(";"):
        if ":" not in part:
            continue
        prop, val = part.split(":", 1)
        prop = prop.strip().lower()
        safe = _sanitize_css_value(prop, val, allow_layout=allow_layout)
        if safe is not None:
            cleaned.append(f"{prop}:{safe}")
    return ";".join(cleaned)


def _is_safe_url(url: str, schemes: tuple[str, ...]) -> bool:
    stripped = url.strip()
    return bool(stripped) and stripped.lower().startswith(schemes)


class _EmailHTMLSanitizer(HTMLParser):
    def __init__(self, *, full_template: bool = False) -> None:
        super().__init__(convert_charrefs=True)
        self.full_template = full_template
        self.allowed_tags = (
            _ALLOWED_TAGS | _FULL_EMAIL_EXTRA_TAGS if full_template else _ALLOWED_TAGS
        )
        self.parts: list[str] = []
        self._drop_depth = 0
        self._open_tags: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in _DROP_CONTENT_TAGS:
            self._drop_depth += 1
            return
        if self._drop_depth > 0 or tag not in self.allowed_tags:
            return

        attr_map = {k.lower(): (v or "") for k, v in attrs}
        out_attrs: list[str] = []

        if tag == "a":
            href = attr_map.get("href", "").strip()
            if _is_safe_url(href, _SAFE_LINK_SCHEMES) or (
                self.full_template and href == "{{unsubscribe_url}}"
            ):
                out_attrs.append(f'href="{escape(href, quote=True)}"')
                out_attrs.append('target="_blank"')
                out_attrs.append('rel="noopener noreferrer"')
        elif tag == "img":
            src = attr_map.get("src", "").strip()
            if not _is_safe_url(src, _SAFE_IMG_SCHEMES):
                return
            out_attrs.append(f'src="{escape(src, quote=True)}"')
            alt = attr_map.get("alt", "").strip()
            out_attrs.append(f'alt="{escape(alt, quote=True)}"')
            raw_width = attr_map.get("width", "").strip()
            max_w = 720 if self.full_template else 456
            if raw_width.isdigit() and 1 <= int(raw_width) <= max_w:
                out_attrs.append(f'width="{raw_width}"')
            elif not self.full_template:
                out_attrs.append('width="456"')
            if self.full_template:
                raw_height = attr_map.get("height", "").strip()
                if raw_height.isdigit() and 1 <= int(raw_height) <= 1200:
                    out_attrs.append(f'height="{raw_height}"')

        if self.full_template and tag in _FULL_EMAIL_EXTRA_TAGS:
            for attr_name in _TABLE_ATTRS:
                val = attr_map.get(attr_name, "").strip()
                if val and _TABLE_ATTR_VAL_RE.match(val):
                    out_attrs.append(f'{attr_name}="{escape(val, quote=True)}"')

        default_style = "" if self.full_template else _DEFAULT_TAG_STYLES.get(tag, "")
        user_style = _sanitize_style(
            attr_map.get("style", ""), allow_layout=self.full_template
        )
        combined_style = ";".join(s.rstrip(";") for s in (default_style, user_style) if s)
        if combined_style:
            out_attrs.append(f'style="{escape(combined_style, quote=True)}"')

        attr_str = (" " + " ".join(out_attrs)) if out_attrs else ""
        if tag in _VOID_TAGS:
            self.parts.append(f"<{tag}{attr_str} />")
        else:
            self.parts.append(f"<{tag}{attr_str}>")
            self._open_tags.append(tag)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in _DROP_CONTENT_TAGS:
            if self._drop_depth > 0:
                self._drop_depth -= 1
            return
        if self._drop_depth > 0 or tag not in self.allowed_tags or tag in _VOID_TAGS:
            return
        if tag in self._open_tags:
            while self._open_tags:
                top = self._open_tags.pop()
                self.parts.append(f"</{top}>")
                if top == tag:
                    break

    def handle_data(self, data: str) -> None:
        if self._drop_depth == 0:
            self.parts.append(escape(data))

    def finish(self) -> str:
        while self._open_tags:
            self.parts.append(f"</{self._open_tags.pop()}>")
        return "".join(self.parts)


def sanitize_email_html(raw_html: str) -> str:
    """Return email-safe sanitized HTML from rich-editor markup."""
    parser = _EmailHTMLSanitizer(full_template=False)
    parser.feed(raw_html)
    parser.close()
    return parser.finish().strip()


def sanitize_full_email_html(raw_html: str) -> str:
    """Return email-safe sanitized HTML for a full custom HTML email template."""
    parser = _EmailHTMLSanitizer(full_template=True)
    parser.feed(raw_html)
    parser.close()
    return parser.finish().strip()


class _PlainTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.chunks: list[str] = []
        self._drop_depth = 0
        self._link_href: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in _DROP_CONTENT_TAGS:
            self._drop_depth += 1
            return
        if self._drop_depth > 0:
            return
        if tag == "br":
            self.chunks.append("\n")
        elif tag == "li":
            self.chunks.append("\n- ")
        elif tag == "a":
            href = dict((k.lower(), (v or "").strip()) for k, v in attrs).get("href", "")
            if _is_safe_url(href, _SAFE_LINK_SCHEMES):
                self._link_href = href

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in _DROP_CONTENT_TAGS:
            if self._drop_depth > 0:
                self._drop_depth -= 1
            return
        if self._drop_depth > 0:
            return
        if tag == "a" and self._link_href:
            self.chunks.append(f" ({self._link_href})")
            self._link_href = None
        elif tag in ("p", "div", "h1", "h2", "h3", "h4", "blockquote", "ul", "ol"):
            self.chunks.append("\n\n")

    def handle_data(self, data: str) -> None:
        if self._drop_depth == 0:
            self.chunks.append(data)


def html_to_plain_text(raw_html: str) -> str:
    """Convert rich HTML into a readable plain-text fallback for multipart email."""
    parser = _PlainTextExtractor()
    parser.feed(raw_html)
    parser.close()
    text = "".join(parser.chunks)
    lines = [line.strip() for line in text.splitlines()]
    collapsed = re.sub(r"\n{3,}", "\n\n", "\n".join(lines))
    return collapsed.strip()
