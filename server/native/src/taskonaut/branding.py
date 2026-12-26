"""Optional white-label identity for the public web document.

The installation names the product once and supplies its icon mark as PNG data.
The mark is decoded, checked and re-encoded while the settings load, so serving
the document performs no image work and keeps no per-request decoding path.
"""

import base64
import binascii
import io
import re
import time
import unicodedata
import warnings
from dataclasses import dataclass, field
from html import escape
from pathlib import Path
from typing import TYPE_CHECKING

from PIL import Image, UnidentifiedImageError
from pydantic import BaseModel, ConfigDict, Field, model_validator

if TYPE_CHECKING:
    from .storage import ObjectStore

NAME_LIMIT = 48
MARK_BYTES = 64 * 1024
MARK_MIN_SIDE = 16
MARK_MAX_SIDE = 512
ICON_SIDE = 96
BRAND_PRESET_ACCENTS = ("teal", "amber", "blue", "violet", "emerald", "rose", "cyan")
_RETIRED_ACCENT_HEX = {"plum": "#794079"}
_HEX_ACCENT = re.compile(r"^#[0-9a-fA-F]{6}$")


def checked_accent(value: str) -> str:
    """Accept a curated preset id or a 6-digit #rrggbb hex accent."""
    if not isinstance(value, str):
        raise TypeError("The branding accent must be a preset name or #rrggbb hex color.")
    trimmed = value.strip()
    trimmed = _RETIRED_ACCENT_HEX.get(trimmed, trimmed)
    if trimmed in BRAND_PRESET_ACCENTS:
        return trimmed
    if _HEX_ACCENT.fullmatch(trimmed):
        return trimmed.lower()
    allowed = ", ".join(BRAND_PRESET_ACCENTS)
    raise ValueError(f"The branding accent must be one of ({allowed}) or a #rrggbb hex color.")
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
    accent: str = "blue"

    @model_validator(mode="after")
    def prepare(self) -> Branding:
        self.name = checked_name(self.name)
        self.accent = checked_accent(self.accent)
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
_ACCENT = re.compile(
    r'data-brand-accent="(?:' + "|".join(BRAND_PRESET_ACCENTS) + r'|#[0-9a-fA-F]{6})"'
)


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


WORKSPACE_BRANDING_KEY = "workspace-branding.json"
IMAGE_DATA_URL_LIMIT = 180_000
MONOGRAM_LIMIT = 2
_IMAGE_DATA_URL = re.compile(
    r"^data:(image/(?:png|jpeg|webp|x-icon|vnd\.microsoft\.icon|svg\+xml));base64,([A-Za-z0-9+/=]+)$"
)
_UNSAFE_SVG = re.compile(
    r"<\s*(?:script|foreignObject|iframe|object|embed)\b|\bon[a-z]+\s*=|javascript:",
    re.IGNORECASE,
)


def checked_monogram(value: str) -> str:
    """Trim and bound 1-2 safe characters for the brand mark fallback."""
    if any(unicodedata.category(char) in _FORBIDDEN_CATEGORIES for char in value):
        raise ValueError("The branding monogram must not contain control characters.")
    trimmed = value.strip()
    if not 1 <= len(trimmed) <= MONOGRAM_LIMIT:
        raise ValueError(f"The branding monogram must contain 1 to {MONOGRAM_LIMIT} characters.")
    return trimmed


def checked_image_data_url(value: str | None) -> str | None:
    """Validate an uploaded logo or favicon data URL (PNG, JPEG, WebP, ICO, safe SVG)."""
    if value is None:
        return None
    trimmed = value.strip()
    if not trimmed:
        return None
    if len(trimmed) > IMAGE_DATA_URL_LIMIT:
        raise ValueError("The branding image must be at most 128 KiB.")
    match = _IMAGE_DATA_URL.fullmatch(trimmed)
    if not match:
        raise ValueError("The branding image must be a base64 PNG, JPEG, WebP, ICO or SVG data URL.")
    _validate_branding_image_payload(match.group(1), match.group(2))
    return trimmed


def _validate_svg_image(raw: bytes) -> None:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("The SVG branding image must be valid UTF-8.") from None
    if "<svg" not in text.lower() or _UNSAFE_SVG.search(text):
        raise ValueError("The SVG branding image contains disallowed markup.")


def _validate_raster_image(raw: bytes) -> None:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw)) as img:
                img.load()
    except (
        UnidentifiedImageError, OSError, SyntaxError, ValueError,
        Image.DecompressionBombError, Image.DecompressionBombWarning,
    ) as error:
        raise ValueError("The branding image could not be decoded.") from error


def _validate_branding_image_payload(media_type: str, payload: str) -> None:
    try:
        raw = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("The branding image contains invalid base64 data.") from None
    if not raw or len(raw) > 128 * 1024:
        raise ValueError("The branding image must be between 1 byte and 128 KiB.")
    if media_type == "image/svg+xml":
        _validate_svg_image(raw)
    elif media_type in ("image/png", "image/jpeg", "image/webp"):
        _validate_raster_image(raw)


class WorkspaceBrandingPayload(BaseModel):
    """Server-persisted white-label branding document for the whole installation."""

    model_config = ConfigDict(extra="forbid", strict=True)

    name: str
    monogram: str
    accent: str = "blue"
    logo_data_url: str | None = None
    favicon_data_url: str | None = None

    @model_validator(mode="after")
    def validate_fields(self) -> WorkspaceBrandingPayload:
        self.name = checked_name(self.name)
        self.monogram = checked_monogram(self.monogram)
        self.accent = checked_accent(self.accent)
        self.logo_data_url = checked_image_data_url(self.logo_data_url)
        self.favicon_data_url = checked_image_data_url(self.favicon_data_url)
        return self


def default_workspace_branding(installation: Branding | None) -> WorkspaceBrandingPayload:
    if installation is not None:
        monogram = installation.name.strip()[:1].upper() or "T"
        return WorkspaceBrandingPayload(
            name=installation.name,
            monogram=monogram,
            accent=installation.accent,
            logo_data_url=installation.icon_data_url,
            favicon_data_url=installation.icon_data_url,
        )
    return WorkspaceBrandingPayload(name="Taskonaut", monogram="T", accent="blue")


def render_workspace_document(document: str, branding: WorkspaceBrandingPayload) -> str:
    """Inject workspace branding into the shipped HTML document's three owned slots."""
    titles = _TITLE.findall(document)
    icons = _ICON.findall(document)
    tags = _HTML.findall(document)
    if len(titles) != 1 or len(icons) != 1 or not _ICON_REL.search(icons[0]) or len(tags) != 1 or len(_ACCENT.findall(tags[0])) != 1:
        raise BrandingTemplateError("The web document is missing its owned branding slots.")
    tag = tags[0]
    rendered = document.replace(tag, _ACCENT.sub(f'data-brand-accent="{branding.accent}"', tag, count=1), 1)
    icon_url = branding.favicon_data_url or branding.logo_data_url
    if icon_url:
        media_type = "image/svg+xml" if icon_url.startswith("data:image/svg+xml") else "image/png"
        icon = f'<link id="app-icon" rel="icon" type="{media_type}" href="{escape(icon_url, quote=True)}">'
        rendered = rendered.replace(icons[0], icon, 1)
    return rendered.replace(titles[0], f"<title>{escape(branding.name)}</title>", 1)


@dataclass
class WorkspaceBrandingStore:
    """Shared encrypted store for instance-wide white-label branding (zero schema change)."""

    objects: ObjectStore
    installation: Branding | None = None
    cache_ttl_seconds: float = 5.0
    _cached: tuple[float, WorkspaceBrandingPayload | None] | None = field(default=None, repr=False)

    def defaults(self) -> WorkspaceBrandingPayload:
        return default_workspace_branding(self.installation)

    async def load_override(self) -> WorkspaceBrandingPayload | None:
        now = time.monotonic()
        if self._cached is not None and (now - self._cached[0]) < self.cache_ttl_seconds:
            return self._cached[1]
        raw = await self.objects.get_config(WORKSPACE_BRANDING_KEY)
        override: WorkspaceBrandingPayload | None = None
        if raw is not None:
            try:
                override = WorkspaceBrandingPayload.model_validate_json(raw)
            except ValueError:
                override = None
        self._cached = (now, override)
        return override

    async def current(self) -> tuple[WorkspaceBrandingPayload, bool]:
        override = await self.load_override()
        if override is not None:
            return override, True
        return self.defaults(), False

    async def save(self, payload: WorkspaceBrandingPayload) -> tuple[WorkspaceBrandingPayload, bool]:
        encoded = payload.model_dump_json().encode("utf-8")
        await self.objects.put_config(WORKSPACE_BRANDING_KEY, encoded)
        self._cached = (time.monotonic(), payload)
        return payload, True

    async def reset(self) -> tuple[WorkspaceBrandingPayload, bool]:
        await self.objects.delete_config(WORKSPACE_BRANDING_KEY)
        self._cached = (time.monotonic(), None)
        return self.defaults(), False
