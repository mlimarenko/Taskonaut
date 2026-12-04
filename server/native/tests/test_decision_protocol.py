"""Decisions SDK proof: typed results, invalid answers and refusals, offline.

The recorded wire bodies below are the only provider evidence this test uses.
No model request leaves the process: every call is answered by MockTransport.
"""

import json
import unittest

import httpx2
from openai import AsyncOpenAI
from pydantic_ai.exceptions import ContentFilterError, UnexpectedModelBehavior
from pydantic_ai.models.decision import ChoiceAnswer, ChoiceQuestion, DecisionRequest
from pydantic_ai.models.openai_decisions import OpenAIDecisionsModel
from pydantic_ai.providers.openai_decisions import OpenAIDecisionsProvider

BASE = "https://gateway.test/v1"
MODEL = "gpt-6-luna"


def recorded(*answers, output_tokens=5):
    return {
        "answers": list(answers),
        "model": MODEL,
        "usage": {
            "input_tokens": 11,
            "input_tokens_details": {"cache_write_tokens": 0, "cached_tokens": 0},
            "output_tokens": output_tokens,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": 11 + output_tokens,
        },
    }


CHOICE = {
    "type": "choice",
    "name": "route",
    "choice": "billing",
    "confidence": 0.91,
    "probabilities": [
        {"value": "billing", "probability": 0.91},
        {"value": "technical", "probability": 0.09},
    ],
}


class DecisionProtocolProof(unittest.IsolatedAsyncioTestCase):
    def model_for(self, body):
        calls = []

        def handler(request):
            calls.append(request)
            return httpx2.Response(200, json=body)

        client = AsyncOpenAI(
            api_key="unused-test-key",
            base_url=BASE,
            max_retries=0,
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
        )
        provider = OpenAIDecisionsProvider(openai_client=client)
        return OpenAIDecisionsModel(MODEL, provider=provider), calls

    @staticmethod
    def request():
        return DecisionRequest(
            state="The customer cannot open the invoice.",
            questions={
                "route": ChoiceQuestion(
                    instructions="Pick the handling branch.",
                    criteria={
                        "billing": "Invoice or payment work.",
                        "technical": "Product failure.",
                    },
                ),
            },
        )

    async def test_typed_choice_result_keeps_the_enum_value(self):
        model, calls = self.model_for(recorded(CHOICE))
        response = await model.decide(self.request(), {})
        answer = response.answers["route"]
        self.assertIsInstance(answer, ChoiceAnswer)
        self.assertEqual(answer.choice, "billing")
        self.assertAlmostEqual(answer.confidence, 0.91)
        self.assertEqual(response.model_name, MODEL)
        self.assertEqual(response.usage.output_tokens, 5)
        self.assertEqual(len(calls), 1)
        wire = json.loads(calls[0].content)
        self.assertEqual(calls[0].url.path, "/v1/decisions")
        self.assertEqual(wire["model"], MODEL)
        self.assertEqual(wire["input"], "The customer cannot open the invoice.")
        self.assertEqual([choice["value"] for choice in wire["questions"][0]["choices"]], [
            "billing", "technical",
        ])

    async def test_optional_instructions_serialize_as_an_empty_string(self):
        model, calls = self.model_for(recorded(CHOICE))
        request = DecisionRequest(
            state="The customer cannot open the invoice.",
            questions={"route": ChoiceQuestion(criteria={"billing": ".", "technical": "."})},
        )
        await model.decide(request, {})
        self.assertEqual(json.loads(calls[0].content)["questions"][0]["instructions"], "")

    async def test_answer_outside_the_declared_choices_is_invalid(self):
        model, _ = self.model_for(recorded({**CHOICE, "choice": "refund"}))
        with self.assertRaises(UnexpectedModelBehavior):
            await model.decide(self.request(), {})

    async def test_answer_with_a_different_type_is_invalid(self):
        model, _ = self.model_for(recorded({
            "type": "predicate", "name": "route", "probability": 0.5,
        }))
        with self.assertRaises(UnexpectedModelBehavior):
            await model.decide(self.request(), {})

    async def test_refusal_is_reported_and_never_mapped_to_a_choice(self):
        model, _ = self.model_for(recorded({"type": "refusal", "name": "route"}))
        with self.assertRaises(ContentFilterError):
            await model.decide(self.request(), {})


if __name__ == "__main__":
    unittest.main()
