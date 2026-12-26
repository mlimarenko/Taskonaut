"""Product Responses requests carry user screenshots as real input_image parts."""

import base64
import json
import unittest
from decimal import Decimal
from io import BytesIO

from openai import AsyncOpenAI, DefaultAsyncHttpxClient
from PIL import Image
from pydantic_ai import Agent
from pydantic_ai.models.openai import OpenAIResponsesModel
from pydantic_ai.providers.litellm import LiteLLMProvider
from test_wire_user_attribution import CapturingTransport

from taskonaut.contracts import InputImage
from taskonaut.images import prompt_content
from taskonaut.inference_budget import InferenceBudget


def image_budget(alias: str = "deepseek-flash", native_model: str | None = "deepseek-flash") -> InferenceBudget:
    tariff = {
        "alias": alias,
        "input_usd_per_million": Decimal("0.28"),
        "output_usd_per_million": Decimal("0.42"),
    }
    if native_model is not None:
        tariff["native"] = {
            "model": native_model,
            "input_tokens": 128_000,
            "output_tokens": 8_192,
        }
    return InferenceBudget(max_cost_usd=Decimal(10), tariffs=[tariff])


class ProductImageWireTests(unittest.IsolatedAsyncioTestCase):
    async def test_user_screenshot_is_a_real_input_image_on_the_product_wire(self):
        with BytesIO() as stream:
            screenshot = Image.new("RGB", (4, 3), color=(12, 34, 56))
            screenshot.putpixel((1, 1), (200, 100, 50))
            screenshot.save(stream, format="PNG")
            png = stream.getvalue()

        upload_id = "upload-screenshot"
        content = prompt_content(
            "Поставь кнопку Botron как на скриншоте.",
            [InputImage(
                digest="screenshot-digest",
                media_type="image/png",
                name="screenshot.png",
                data=base64.b64encode(png).decode(),
                upload_id=upload_id,
                size=len(png),
            )],
        )
        transport = CapturingTransport()
        async with AsyncOpenAI(
            base_url="https://llm.example.invalid/v1", api_key="local-test",
            http_client=DefaultAsyncHttpxClient(transport=transport), max_retries=0,
        ) as client:
            model = OpenAIResponsesModel(
                "deepseek-flash", provider=LiteLLMProvider(openai_client=client),
            )
            await Agent(model).run(content, model_settings={
                "max_tokens": 64,
                "extra_body": {"num_retries": 0, "disable_fallbacks": True},
            })

        self.assertEqual(len(transport.requests), 1)
        request = json.loads(transport.requests[0].content)
        self.assertEqual(request["model"], "deepseek-flash")
        self.assertFalse(request["stream"])
        self.assertEqual(request["max_output_tokens"], 64)
        self.assertEqual(request["num_retries"], 0)
        self.assertIs(request["disable_fallbacks"], True)
        self.assertEqual(len(request["input"]), 1)
        message = request["input"][0]
        self.assertEqual(message["role"], "user")
        parts = message["content"]
        self.assertEqual([part["type"] for part in parts], ["input_text", "input_text", "input_image"])
        self.assertEqual(parts[0]["text"], "Поставь кнопку Botron как на скриншоте.")
        self.assertIn(f'"upload_id": "{upload_id}"', parts[1]["text"])
        self.assertIn('"name": "screenshot.png"', parts[1]["text"])
        self.assertIn('"media_type": "image/png"', parts[1]["text"])
        image = parts[2]
        self.assertEqual(set(image), {"type", "image_url", "detail"})
        self.assertEqual(image["detail"], "auto")
        self.assertTrue(image["image_url"].startswith("data:image/png;base64,"))
        encoded = image["image_url"].split(",", 1)[1]
        self.assertEqual(base64.b64decode(encoded, validate=True), png)
        self.assertNotIn("not shown", transport.requests[0].content.decode())

        image_budget().validate_wire("deepseek-flash", request, allow_images=True)

        other = InferenceBudget(max_cost_usd=Decimal(10), tariffs=[{
            "alias": "other",
            "input_usd_per_million": Decimal("0.28"),
            "output_usd_per_million": Decimal("0.42"),
            "native": {"model": "gpt-other", "input_tokens": 128_000, "output_tokens": 8_192},
        }])
        model_request = {**request, "model": "gpt-other"}
        other.validate_wire("other", model_request, allow_images=True)
        with self.assertRaises(ValueError):
            other.validate_wire("other", model_request)
        without_native = image_budget(native_model=None)
        with self.assertRaises(ValueError):
            without_native.validate_wire("deepseek-flash", request, allow_images=True)

        bad_images = {
            "wrong media header": "data:image/jpeg;base64," + encoded,
            "not an image data url": "data:text/plain;base64," + encoded,
            "invalid base64": "data:image/png;base64,not-base64!!",
            "bad detail": image["image_url"],
        }
        for name, url in bad_images.items():
            bad_part = {**image, "image_url": url}
            if name == "bad detail":
                bad_part["detail"] = "ultra"
            bad_request = {
                **request,
                "input": [{"role": "user", "content": [*parts[:2], bad_part]}],
            }
            with self.subTest(name=name), self.assertRaises(ValueError):
                image_budget().validate_wire("deepseek-flash", bad_request, allow_images=True)
        extra_key = {
            **request,
            "input": [{"role": "user", "content": [*parts[:2], {**image, "extra": True}]}],
        }
        with self.assertRaises(ValueError):
            image_budget().validate_wire("deepseek-flash", extra_key, allow_images=True)


if __name__ == "__main__":
    unittest.main()
