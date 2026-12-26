import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI, HTTPException
from fastapi.routing import APIRoute
from mcp import types
from pydantic import BaseModel, TypeAdapter

from taskonaut.product_mcp_portal import PortalTools, _Action


class SchemaBody(BaseModel):
    value: str


class SchemaArguments(BaseModel):
    body: SchemaBody


class PortalSchemaTests(unittest.IsolatedAsyncioTestCase):
    async def test_schema_is_cached_but_each_response_is_independent_and_authorized(self):
        async def endpoint():
            return None

        route = APIRoute("/draft", endpoint, methods=["GET"], operation_id="getAgentGraphDraft")
        action = _Action(
            route, SchemaArguments, TypeAdapter(type(None)),
            types.Tool(name="get_process_draft", input_schema={"type": "object"}),
        )
        portal = PortalTools(FastAPI(), None, None)
        portal.__dict__["actions"] = {"get_process_draft": action}
        admin = SimpleNamespace(user=SimpleNamespace(role="admin"), principal=None)
        member = SimpleNamespace(user=SimpleNamespace(role="member"), principal=None)
        args = {"tool": "get_process_draft"}

        with patch.object(SchemaArguments, "model_json_schema", wraps=SchemaArguments.model_json_schema) as generate:
            with self.assertRaises(HTTPException) as denied:
                await portal.call(None, member, "get_input_schema", args)
            self.assertEqual(denied.exception.status_code, 404)
            self.assertEqual(generate.call_count, 0)
            first = (await portal.call(None, admin, "get_input_schema", args))["result"]
            first["properties"]["body"]["$ref"] = "modified"
            second = (await portal.call(None, admin, "get_input_schema", args))["result"]
            definition = (await portal.call(
                None, admin, "get_input_schema", {**args, "definition": "SchemaBody"},
            ))["result"]
            definition["properties"]["value"]["type"] = "modified"
            again = (await portal.call(
                None, admin, "get_input_schema", {**args, "definition": "SchemaBody"},
            ))["result"]
            self.assertEqual(generate.call_count, 1)
            self.assertEqual(second["properties"]["body"]["$ref"], "#/$defs/SchemaBody")
            self.assertEqual(again["properties"]["value"]["type"], "string")
            with self.assertRaises(HTTPException) as missing:
                await portal.call(None, admin, "get_input_schema", {**args, "definition": "Missing"})
            self.assertEqual(missing.exception.status_code, 404)
