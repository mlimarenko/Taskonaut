"""The optional public installation identity in the served web document."""

import base64
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from PIL import Image, PngImagePlugin

from taskonaut.api import create_app
from taskonaut.branding import BrandingTemplateError
from taskonaut.deployment_checks import settings as installation_settings
from taskonaut.deployment_config import InstallationError
from taskonaut.runtime import Runtime
from taskonaut.settings import Settings

DOCUMENT = (
    '<!doctype html>\n<html lang="en" class="dark" data-brand-accent="blue">\n  <head>\n'
    '    <meta charset="UTF-8" />\n    <title>Taskonaut</title>\n'
    '    <link id="app-icon" rel="icon" type="image/svg+xml" href="/icon.svg" />\n'
    '  </head>\n  <body><div id="root"></div></body>\n</html>\n'
)
NAME = "  Тасонавт & <Co> 🚀  "
ICON = (37, 99, 235, 255)


def encoded_png(payload: bytes) -> str:
    return base64.b64encode(payload).decode("ascii")


def mark_png(side: int = 48, *, metadata: bool = False) -> str:
    image = Image.new("RGBA", (side, side), ICON)
    note = PngImagePlugin.PngInfo()
    if metadata:
        note.add_text("Comment", "internal review note")
    buffer = io.BytesIO()
    image.save(buffer, format="PNG", pnginfo=note)
    return encoded_png(buffer.getvalue())


def animated_png() -> str:
    frames = [Image.new("RGBA", (48, 48), color) for color in (ICON, (11, 22, 33, 255))]
    buffer = io.BytesIO()
    frames[0].save(buffer, format="PNG", save_all=True, append_images=frames[1:], duration=100)
    return encoded_png(buffer.getvalue())


def branding(**overrides) -> dict:
    payload = {"name": NAME, "mark_png": mark_png(metadata=True), "accent": "teal"}
    payload.update(overrides)
    return payload


def settings_from(value: str) -> Settings:
    with patch.dict(os.environ, {"TASKONAUT_BRANDING": value}):
        return Settings(
            _env_file=None, product_mode="standalone", database_url="sqlite+aiosqlite:///:memory:",
        )


class InstallationBrandingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)

    def document_dir(self, document: str = DOCUMENT) -> Path:
        static = Path(tempfile.mkdtemp(dir=self.root)) / "static"
        (static / "assets").mkdir(parents=True)
        (static / "index.html").write_text(document, encoding="utf-8")
        return static

    def settings(self, configured: dict | None = None) -> Settings:
        return Settings(
            _env_file=None,
            data_dir=self.root / "data",
            database_url="sqlite+aiosqlite:///:memory:",
            product_mode="standalone",
            branding=configured,
        )

    async def serve(self, document: str = DOCUMENT, configured: dict | None = None) -> httpx.AsyncClient:
        patcher = patch("taskonaut.api.STATIC", self.document_dir(document))
        patcher.start()
        self.addCleanup(patcher.stop)
        runtime = Runtime(self.settings(configured))
        self.addAsyncCleanup(runtime.close)
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(runtime, run_dispatcher=False)),
            base_url="http://test",
        )
        self.addAsyncCleanup(client.aclose)
        return client

    def icon(self, document: str) -> Image.Image:
        link = document.split('id="app-icon"', 1)[1].split(">", 1)[0]
        self.assertIn('type="image/png"', link)
        href = link.split('href="data:image/png;base64,', 1)[1].rstrip('"')
        return Image.open(io.BytesIO(base64.b64decode(href)))

    async def test_unconfigured_installation_serves_the_shipped_document(self):
        client = await self.serve()
        response = await client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.text, DOCUMENT)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertIn("data:", response.headers["content-security-policy"].split("img-src", 1)[1])
        api = await client.get("/api/nonexistent")
        self.assertEqual(api.status_code, 404)
        self.assertEqual(api.json(), {"detail": "Not Found"})

    async def test_signed_out_request_receives_the_branded_document(self):
        client = await self.serve(configured=branding())
        response = await client.get("/sign-in")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.headers["content-type"].startswith("text/html"))
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertIn("default-src 'self'", response.headers["content-security-policy"])
        document = response.text
        self.assertEqual(document.count("<title>"), 1)
        self.assertIn("<title>Тасонавт &amp; &lt;Co&gt; 🚀</title>", document)
        self.assertIn('data-brand-accent="teal"', document)
        self.assertEqual(document.count('id="app-icon"'), 1)
        self.assertIn('<div id="root"></div>', document)
        icon = self.icon(document)
        self.assertEqual((icon.format, icon.mode, icon.size), ("PNG", "RGBA", (48, 48)))
        self.assertEqual(icon.getpixel((0, 0)), ICON)
        self.assertEqual(icon.info, {})

    async def test_large_mark_is_downscaled_to_the_icon_bound(self):
        client = await self.serve(configured=branding(mark_png=mark_png(300)))
        self.assertEqual(self.icon((await client.get("/")).text).size, (96, 96))

    async def test_startup_refuses_a_document_without_the_owned_slots(self):
        documents = {
            "duplicate icon": DOCUMENT.replace(
                '<link id="app-icon"',
                '<link id="app-icon" rel="icon" href="/other.svg" /><link id="app-icon"',
            ),
            "icon without rel": DOCUMENT.replace(
                '<link id="app-icon" rel="icon" type="image/svg+xml" href="/icon.svg" />',
                '<link id="app-icon" type="image/svg+xml" href="/icon.svg" />',
            ),
            "data attribute instead of icon ID": DOCUMENT.replace(' id="app-icon"', ' data-id="app-icon"'),
            "missing accent": DOCUMENT.replace(' data-brand-accent="blue"', ""),
            "two titles": DOCUMENT.replace("</title>", "</title><title>Other</title>"),
        }
        for label, document in documents.items():
            with self.subTest(label), patch("taskonaut.api.STATIC", self.document_dir(document)):
                runtime = Runtime(self.settings(branding()))
                try:
                    with self.assertRaises(BrandingTemplateError):
                        create_app(runtime, run_dispatcher=False)
                finally:
                    await runtime.close()

    def test_settings_accept_strict_json_branding(self):
        settings = settings_from(json.dumps(branding(accent="plum")))
        self.assertEqual((settings.branding.name, settings.branding.accent), (NAME.strip(), "#794079"))
        from taskonaut.branding import WorkspaceBrandingPayload

        self.assertEqual(WorkspaceBrandingPayload(name="Acme", monogram="A", accent="plum").accent, "#794079")
        for preset in ("teal", "amber", "blue", "violet", "emerald", "rose", "cyan"):
            parsed = settings_from(json.dumps(branding(accent=preset)))
            self.assertEqual(parsed.branding.accent, preset)
        custom = settings_from(json.dumps(branding(accent="#894EEF")))
        self.assertEqual(custom.branding.accent, "#894eef")
        default = settings_from(json.dumps({"name": "Taskonaut", "mark_png": mark_png()}))
        self.assertEqual(default.branding.accent, "blue")

    def test_settings_dump_keeps_the_normalized_icon(self):
        settings = self.settings(branding())
        again = Settings.model_validate(settings.model_dump())
        self.assertEqual(again.branding.icon_data_url, settings.branding.icon_data_url)

    def test_installation_refusal_identifies_the_branding_key(self):
        with self.assertRaisesRegex(InstallationError, r"^Invalid TASKONAUT_BRANDING\b"):
            installation_settings({"TASKONAUT_BRANDING": "null"})

    def test_settings_refuse_malformed_branding(self):
        rectangular = io.BytesIO()
        Image.new("RGBA", (64, 32), ICON).save(rectangular, format="PNG")
        oversized = encoded_png(
            b"\x89PNG\r\n\x1a\n" + b"\x00" * (64 * 1024) + b"\x00\x00\x00\x00IEND\xaeB`\x82"
        )
        cases = {
            "not json": "not json",
            "null config": "null",
            "missing mark": json.dumps({"name": "Acme"}),
            "unknown key": json.dumps(branding(theme="dark")),
            "numeric name": json.dumps(branding(name=7)),
            "unknown accent": json.dumps(branding(accent="green")),
            "short hex accent": json.dumps(branding(accent="#fff")),
            "bad hex accent": json.dumps(branding(accent="#zzzzzz")),
            "long name": json.dumps(branding(name="a" * 49)),
            "blank name": json.dumps(branding(name="\u200b")),
            "bidi override": json.dumps(branding(name="Acme \u202esp")),
            "control character": json.dumps(branding(name="Ac\nte")),
            "leading control character": json.dumps(branding(name="\tAcme")),
            "not base64": json.dumps(branding(mark_png="not base64!!")),
            "empty mark": json.dumps(branding(mark_png="")),
            "oversized mark": json.dumps(branding(mark_png=oversized)),
            "not a png": json.dumps(branding(mark_png=encoded_png(b"GIF89a" + b"\x00" * 64))),
            "truncated png": json.dumps(branding(mark_png=mark_png()[:-8])),
            "tiny square": json.dumps(branding(mark_png=mark_png(8))),
            "rectangular": json.dumps(branding(mark_png=encoded_png(rectangular.getvalue()))),
            "oversized square": json.dumps(branding(mark_png=mark_png(513))),
            "animated": json.dumps(branding(mark_png=animated_png())),
        }
        for label, raw in cases.items():
            with self.subTest(label), self.assertRaises(ValueError):
                settings_from(raw)

    async def test_workspace_branding_api_persists_ssr_and_enforces_admin(self):
        client = await self.serve()
        # Public GET works without authentication.
        initial = await client.get("/api/branding")
        self.assertEqual(initial.status_code, 200, initial.text)
        self.assertEqual(initial.json()["name"], "Taskonaut")
        self.assertEqual(initial.json()["customized"], False)

        # Unauthenticated PUT is rejected.
        unauth = await client.put(
            "/api/settings/branding",
            json={"name": "Example AI", "monogram": "P", "accent": "#894eef"},
        )
        self.assertEqual(unauth.status_code, 401)

        # Persist branding and verify restart survival + unsafe SVG rejection + reset.
        runtime = Runtime(self.settings())
        self.addAsyncCleanup(runtime.close)
        from taskonaut.branding import WorkspaceBrandingPayload, WorkspaceBrandingStore
        store = WorkspaceBrandingStore(runtime.objects, runtime.settings.branding)
        png_url = "data:image/png;base64," + mark_png(32)
        saved, customized = await store.save(WorkspaceBrandingPayload(
            name="Example Workspace",
            monogram="PW",
            accent="#894EEF",
            logo_data_url=png_url,
            favicon_data_url=png_url,
        ))
        self.assertTrue(customized)
        self.assertEqual(saved.accent, "#894eef")

        fresh_store = WorkspaceBrandingStore(runtime.objects, runtime.settings.branding)
        reloaded, is_custom = await fresh_store.current()
        self.assertTrue(is_custom)
        self.assertEqual((reloaded.name, reloaded.monogram, reloaded.accent), ("Example Workspace", "PW", "#894eef"))

        bad_svg = "data:image/svg+xml;base64," + base64.b64encode(b"<svg><script>alert(1)</script></svg>").decode("ascii")
        with self.assertRaises(ValueError):
            WorkspaceBrandingPayload(name="Bad", monogram="B", accent="blue", logo_data_url=bad_svg)

        reset_payload, reset_custom = await fresh_store.reset()
        self.assertFalse(reset_custom)
        self.assertEqual(reset_payload.name, "Taskonaut")
