"""Regression tests for safe runtime failure notices, refresh refusals, and multiline params."""

import unittest

from app.integrations.gitlab import REFRESH_REFUSALS
from pydantic import BaseModel, ValidationError
from temporalio.exceptions import ApplicationError

from taskonaut.agent_graph_contracts import GraphParameter
from taskonaut.agent_graph_service import GraphBudgetExceeded
from taskonaut.failure_diagnostics import (
    PUBLIC_RUNTIME_FAILURE_MESSAGES,
    public_runtime_failure_message,
)
from taskonaut.integrations.gitlab_issue_proof import RefreshAuthorityRefused
from taskonaut.product_auth_cli import main as auth_cli_main
from taskonaut.product_config import ProductConfigurationError
from taskonaut.product_drain_cli import main as drain_cli_main


class _Sample(BaseModel):
    count: int


class TurnFailureAndRefreshTests(unittest.TestCase):
    def test_public_runtime_failure_messages_never_leak_raw_details(self) -> None:
        secret = "sk-super-secret-value-123"
        try:
            _Sample(count="nope")  # type: ignore[arg-type]
        except ValidationError as exc:
            self.assertEqual(
                public_runtime_failure_message(exc),
                PUBLIC_RUNTIME_FAILURE_MESSAGES["ValidationError"],
            )

        cases = [
            (GraphBudgetExceeded(secret), "GraphBudgetExceeded"),
            (RefreshAuthorityRefused(secret), "RefreshAuthorityRefused"),
            (PermissionError(secret), "PermissionError"),
            (TimeoutError(secret), "TimeoutError"),
            (FileNotFoundError(secret), "FileNotFoundError"),
            (ConnectionError(secret), "ConnectionError"),
            (ApplicationError(secret, type="GraphBudgetExceeded", non_retryable=True), "GraphBudgetExceeded"),
            (ApplicationError(secret, type="RefreshAuthorityRefused", non_retryable=True), "RefreshAuthorityRefused"),
        ]
        for error, key in cases:
            msg = public_runtime_failure_message(error)
            self.assertEqual(msg, PUBLIC_RUNTIME_FAILURE_MESSAGES[key])
            assert msg is not None
            self.assertNotIn(secret, msg)

        self.assertIsNone(public_runtime_failure_message(RuntimeError(secret)))

    def test_refresh_authority_refused_is_permission_error_and_in_refusals(self) -> None:
        self.assertTrue(issubclass(RefreshAuthorityRefused, PermissionError))
        self.assertIn("unauthorized_refresh", REFRESH_REFUSALS)

    def test_graph_parameter_multiline_round_trip_and_validation(self) -> None:
        default_param = GraphParameter(key="target", label="Target", type="string")
        self.assertFalse(default_param.multiline)
        self.assertNotIn("multiline", default_param.model_dump())

        multi = GraphParameter(key="files", label="Files", type="string", multiline=True, default="")
        dumped = multi.model_dump()
        self.assertTrue(dumped["multiline"])
        restored = GraphParameter.model_validate(dumped)
        self.assertTrue(restored.multiline)

        with self.assertRaises(ValidationError):
            GraphParameter(key="n", label="N", type="integer", multiline=True)
        with self.assertRaises(ValidationError):
            GraphParameter(key="b", label="B", type="boolean", multiline=True)
        with self.assertRaises(ValidationError):
            GraphParameter(key="c", label="C", type="string", choices=("a", "b"), multiline=True)

    def test_cli_catches_product_configuration_error_before_value_error(self) -> None:
        self.assertTrue(issubclass(ProductConfigurationError, ValueError))
        self.assertIsNotNone(auth_cli_main)
        self.assertIsNotNone(drain_cli_main)
        # Verify handler order in AST so ProductConfigurationError is never shadowed.
        import ast
        from pathlib import Path

        native_src = Path(__file__).resolve().parents[1] / "src" / "taskonaut"
        for name in ("product_auth_cli.py", "product_drain_cli.py"):
            path = native_src / name
            tree = ast.parse(path.read_text(encoding="utf-8"))
            checked = False
            for node in ast.walk(tree):
                if isinstance(node, ast.Try) and len(node.handlers) >= 2:
                    names = [ast.unparse(h.type) if h.type else "" for h in node.handlers]
                    cfg_idx = next((i for i, n in enumerate(names) if "ProductConfigurationError" in n), None)
                    val_idx = next((i for i, n in enumerate(names) if "ValueError" in n), None)
                    if cfg_idx is not None and val_idx is not None:
                        self.assertLess(cfg_idx, val_idx, f"{name}: ProductConfigurationError shadowed by ValueError")
                        checked = True
            self.assertTrue(checked, f"{name}: expected except handlers not found")


if __name__ == "__main__":
    unittest.main()
