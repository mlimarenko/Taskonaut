"""Optional white-label identity for the public web document.

The installation names the product once and supplies its icon mark as PNG data.
The mark is decoded, checked and re-encoded while the settings load, so serving
the document performs no image work and keeps no per-request decoding path.
"""

from __future__ import annotations

import base64
import binascii
import io
import re
import unicodedata
import warnings
from dataclasses import dataclass, field
from html import escape
from pathlib import Path
from typing import Literal, get_args

from PIL import Image, UnidentifiedImageError
from pydantic import BaseModel, ConfigDict, Field, model_validator

NAME_LIMIT = 48
MARK_BYTES = 64 * 1024
MARK_MIN_SIDE = 16
MARK_MAX_SIDE = 512
ICON_SIDE = 96
BrandAccent = Literal["blue", "teal", "plum"]
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_PNG_END = b"\x00\x00\x00\x00IEND\xaeB`\x82"
_FORBIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})
_TOO_LARGE = f"The branding mark must be at most {MARK_BYTES // 1024} KiB of PNG data."
_NOT_PNG = "The branding mark must be a PNG image."


class BrandingTemplateError(ValueError):
    """The shipped web document no longer exposes the three owned slots."""


def checked_name(value: str) -> str:
    """Trim and bound the public product name; safe text only."""
    if any(unicodedata.category(char) in _FORBIDDEN_CATEGORIES for char in value):
        raise ValueError("The branding name must not contain control or bidirectional formatting characters.")
    name = value.strip()
    if not 1 <= len(name) <= NAME_LIMIT:
        raise ValueError(f"The branding name must contain 1 to {NAME_LIMIT} characters.")
    return name


def normalized_mark(value: str) -> bytes:
    """Return one square RGBA PNG without metadata, at most ICON_SIDE pixels."""
    if len(value) > (MARK_BYTES * 4 + 2) // 3 + 4:
        raise ValueError(_TOO_LARGE)
    try:
        raw = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("The branding mark must be raw base64 PNG data.") from None
    if not raw:
        raise ValueError("The branding mark must contain PNG data.")
    if len(raw) > MARK_BYTES:
        raise ValueError(_TOO_LARGE)
    if not raw.startswith(_PNG_SIGNATURE) or not raw.endswith(_PNG_END):
        raise ValueError(_NOT_PNG)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            image = Image.open(io.BytesIO(raw))
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError,
            Image.DecompressionBombError, Image.DecompressionBombWarning) as error:
        raise ValueError(_NOT_PNG) from error
    with image:
        if image.format != "PNG":
            raise ValueError(_NOT_PNG)
        if getattr(image, "n_frames", 1) != 1:
            raise ValueError("The branding mark must be a single-frame PNG image.")
        side = image.width
        if image.height != side or not MARK_MIN_SIDE <= side <= MARK_MAX_SIDE:
            raise ValueError(
                f"The branding mark must be a square PNG from {MARK_MIN_SIDE} to {MARK_MAX_SIDE} pixels per side."
            )
        try:
            image.load()
            pixels = image.convert("RGBA")
        except (OSError, SyntaxError, ValueError) as error:
            raise ValueError("The branding mark must contain decodable PNG pixels.") from error
    if (scaled := min(ICON_SIDE, side)) != side:
        pixels = pixels.resize((scaled, scaled), Image.Resampling.LANCZOS)
    # A fresh image drops every chunk the upload carried: no palette, gamma,
    # text or animation metadata reaches the public document.
    normalized = Image.new("RGBA", pixels.size)
    normalized.paste(pixels)
    buffer = io.BytesIO()
    normalized.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()


class Branding(BaseModel):
    """Public install identity; distinct from protected installation configuration."""

    model_config = ConfigDict(extra="forbid", strict=True)

    name: str
    mark_png: str = Field(repr=False)
    accent: BrandAccent = "blue"

    @model_validator(mode="after")
    def prepare(self) -> Branding:
        self.name = checked_name(self.name)
        # Keep the canonical bytes on the field itself: Settings.model_dump()
        # round-trips through product-mode revalidation and must stay lossless.
        self.mark_png = base64.b64encode(normalized_mark(self.mark_png)).decode("ascii")
        return self

    @property
    def icon_data_url(self) -> str:
        return "data:image/png;base64," + self.mark_png


_TITLE = re.compile(r"<title>.*?</title>", re.DOTALL)
_ICON = re.compile(r'<link\b[^>]*\sid="app-icon"(?=\s|/?>)[^>]*>')
_ICON_REL = re.compile(r'\srel="icon"(?=\s|/?>)')
_HTML = re.compile(r"<html\b[^>]*>", re.IGNORECASE)
_ACCENT = re.compile(r'data-brand-accent="(?:' + "|".join(get_args(BrandAccent)) + r')"')


def render(document: str, branding: Branding) -> str:
    """Replace the name, shared icon and accent slots of the shipped document once."""
    titles = _TITLE.findall(document)
    icons = _ICON.findall(document)
    tags = _HTML.findall(document)
    if len(titles) != 1:
        raise BrandingTemplateError("The web document must contain exactly one title element.")
    if len(icons) != 1 or not _ICON_REL.search(icons[0]):
        raise BrandingTemplateError(
            'The web document must contain exactly one icon link with id="app-icon" and rel="icon".'
        )
    if len(tags) != 1 or len(_ACCENT.findall(tags[0])) != 1:
        raise BrandingTemplateError(
            "The web document must declare exactly one data-brand-accent value on the html element."
        )
    tag = tags[0]
    icon = (
        '<link id="app-icon" rel="icon" type="image/png" '
        f'href="{branding.icon_data_url}">'
    )
    rendered = document.replace(tag, _ACCENT.sub(f'data-brand-accent="{branding.accent}"', tag, count=1), 1)
    rendered = rendered.replace(icons[0], icon, 1)
    return rendered.replace(titles[0], f"<title>{escape(branding.name)}</title>", 1)


@dataclass
class BrandingShell:
    """Render one configured document from the shipped bundle, then reuse it."""

    branding: Branding
    _document: str | None = field(default=None, repr=False)
    _stamp: tuple[int, int] | None = field(default=None, repr=False)

    def html(self, index: Path) -> str:
        stat = index.stat()
        stamp = (stat.st_mtime_ns, stat.st_size)
        if self._document is None or self._stamp != stamp:
            self._document = render(index.read_text(encoding="utf-8"), self.branding)
            self._stamp = stamp
        return self._document
