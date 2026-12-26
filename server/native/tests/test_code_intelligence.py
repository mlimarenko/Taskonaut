"""Tests for Wave B3 read-only code intelligence guest helper and host capability."""

import asyncio
import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pydantic_ai.exceptions import ToolFailed
from pydantic_ai.toolsets import FunctionToolset

from taskonaut.agent import builtin_definition_snapshot, builtin_registered_tool
from taskonaut.code_intelligence_tools import (
    CODE_INTELLIGENCE_TOOLS,
    HELPER_PATH,
    MAX_RESULT_BYTES,
    code_intelligence_capability,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
GUEST_HELPER = REPO_ROOT / "server" / "native" / "code_intelligence.py"
METADATA_SCRIPT = REPO_ROOT / "images" / "runner" / "metadata.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_helper(root: Path, request: dict) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-I",
            str(GUEST_HELPER),
            "--root",
            str(root),
            "--request",
            json.dumps(request),
        ],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )


class GuestCodeIntelligenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "workspace"
        self.outside = Path(self.tmp.name) / "outside"
        self.root.mkdir()
        self.outside.mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_python_outline_references_and_zero_pyc_diagnostics(self) -> None:
        pkg = self.root / "pkg"
        pkg.mkdir()
        (pkg / "service.py").write_text(
            "def helper(x: int) -> int:\n"
            "    return x + 1\n\n"
            "@decorator_one\n"
            "class Worker(Base):\n"
            "    async def run(self, value: int) -> int:\n"
            "        return helper(value)\n",
            encoding="utf-8",
        )
        (pkg / "caller.py").write_text(
            "from pkg.service import Worker, helper\n\n"
            "def invoke():\n"
            "    w = Worker()\n"
            "    return helper(1) + len([w])\n",
            encoding="utf-8",
        )
        (pkg / "broken.py").write_text(
            "def bad(:\n"
            "    return 1\n",
            encoding="utf-8",
        )

        # Outline
        proc = _run_helper(self.root, {"tool": "code_outline", "path": "pkg/service.py"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["tool"], "code_outline")
        self.assertEqual(data["provider"], "python_ast")
        self.assertFalse(data["truncated"])
        names = [item["qualname"] for item in data["items"]]
        self.assertEqual(names, ["helper", "Worker", "Worker.run"])
        worker = data["items"][1]
        self.assertEqual(worker["kind"], "class")
        self.assertEqual(worker["decorators"], ["decorator_one"])
        self.assertEqual(worker["line"], 5)
        self.assertEqual(worker["end_line"], 7)
        method = data["items"][2]
        self.assertEqual(method["kind"], "async_method")
        self.assertIn("async def run(self, value: int) -> int", method["signature"])

        # References (AST, deduplicated Call vs Name)
        proc = _run_helper(self.root, {"tool": "code_find_references", "symbol": "helper", "path": "pkg/service.py"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        refs = json.loads(proc.stdout)
        self.assertEqual(refs["provider"], "python_ast")
        kinds_and_lines = [(item["kind"], item["line"]) for item in refs["items"]]
        self.assertIn(("definition", 1), kinds_and_lines)
        self.assertIn(("call", 7), kinds_and_lines)
        self.assertEqual(sum(1 for k, ln in kinds_and_lines if ln == 7), 1)

        # In-memory syntax diagnostics with zero .pyc / __pycache__ side effects
        proc = _run_helper(self.root, {"tool": "code_diagnostics", "path": "pkg/broken.py"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        diag = json.loads(proc.stdout)
        self.assertTrue(diag["provider"].startswith("python_ast"))
        self.assertTrue(any(d["source"] == "python_compile" and d["severity"] == "error" for d in diag["diagnostics"]))
        self.assertEqual(list(self.root.rglob("*.pyc")), [])
        self.assertEqual(list(self.root.rglob("__pycache__")), [])

    def test_python_opportunistic_ruff_no_cache(self) -> None:
        (self.root / "app.py").write_text("import os\n", encoding="utf-8")
        helper = _load_module("code_intelligence_ruff_test", GUEST_HELPER)
        recorded: list[list[str]] = []
        fake_out = json.dumps([
            {"code": "F401", "message": "unused import os", "location": {"row": 1, "column": 8}},
        ])

        def fake_run(cmd: list[str], *, cwd: str, timeout: float = 15.0, stdout_cap: int = 262144):
            recorded.append(list(cmd))
            return 1, fake_out, "", False

        with (
            patch.object(helper, "find_tool", side_effect=lambda name, root: "/fake/ruff" if name == "ruff" else None),
            patch.object(helper, "run_bounded_subprocess", side_effect=fake_run),
        ):
            req = helper.parse_request(json.dumps({"tool": "code_diagnostics", "path": "app.py"}))
            data = helper.dispatch(str(self.root), req)
        self.assertIn("ruff", data["provider"])
        self.assertTrue(recorded, "expected ruff subprocess invocation")
        self.assertIn("--no-cache", recorded[0])
        self.assertIn("--output-format=json", recorded[0])
        self.assertTrue(any(d["source"] == "ruff" and d["code"] == "F401" for d in data["diagnostics"]))

    def test_ts_js_fallback_without_local_typescript(self) -> None:
        (self.root / "widget.ts").write_text(
            "export interface WidgetProps {\n"
            "  label: string;\n"
            "}\n"
            "export function renderWidget(props: WidgetProps) {\n"
            "  return props.label;\n"
            "}\n",
            encoding="utf-8",
        )
        proc = _run_helper(self.root, {"tool": "code_outline", "path": "widget.ts"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertIn(data["provider"], {"generic_rg", "ast_grep"})
        names = [item["name"] for item in data["items"]]
        self.assertIn("WidgetProps", names)
        self.assertIn("renderWidget", names)

    def test_ts_js_compiler_api_and_tsc_no_emit(self) -> None:
        if not shutil.which("node"):
            self.skipTest("node not installed")
        ts_dir = self.root / "node_modules" / "typescript"
        bin_dir = ts_dir / "bin"
        bin_dir.mkdir(parents=True)
        (ts_dir / "package.json").write_text('{"name":"typescript","main":"index.js"}', encoding="utf-8")
        (ts_dir / "index.js").write_text(
            "module.exports = {\n"
            "  ScriptKind: { TS: 1, TSX: 2, JS: 3, JSX: 4 },\n"
            "  ScriptTarget: { Latest: 99 },\n"
            "  createSourceFile(fileName, text) {\n"
            "    return { _text: text, getLineAndCharacterOfPosition() { return { line: 0, character: 0 }; } };\n"
            "  },\n"
            "  isClassDeclaration() { return false; },\n"
            "  isFunctionDeclaration(n) { return Boolean(n && n._fn); },\n"
            "  isMethodDeclaration() { return false; },\n"
            "  isInterfaceDeclaration() { return false; },\n"
            "  isTypeAliasDeclaration() { return false; },\n"
            "  isEnumDeclaration() { return false; },\n"
            "  isVariableStatement() { return false; },\n"
            "  canHaveDecorators() { return false; },\n"
            "  forEachChild(node, cb) {\n"
            "    if (node._text) cb({ _fn: true, name: { text: 'mockedFn' }, parameters: [], end: 1, getStart() { return 0; } });\n"
            "  },\n"
            "};\n",
            encoding="utf-8",
        )
        tsc_args = self.root / "tsc_args.txt"
        tsc_stub = bin_dir / "tsc"
        tsc_stub.write_text(
            "require('node:fs').writeFileSync('tsc_args.txt', process.argv.slice(2).join(' '))\n"
            "console.log('src/app.ts(2,5): error TS2322: Type string is not assignable to number.')\n"
            "process.exitCode = 2\n",
            encoding="utf-8",
        )
        (self.root / "tsconfig.json").write_text("{}", encoding="utf-8")
        (self.root / "src").mkdir()
        (self.root / "src" / "app.ts").write_text("export function mockedFn() {}\nconst x: number = 'a';\n", encoding="utf-8")

        proc = _run_helper(self.root, {"tool": "code_outline", "path": "src/app.ts"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        outline = json.loads(proc.stdout)
        self.assertEqual(outline["provider"], "typescript")
        self.assertEqual(outline["items"][0]["name"], "mockedFn")

        proc = _run_helper(self.root, {"tool": "code_diagnostics", "path": "src/app.ts"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        diag = json.loads(proc.stdout)
        self.assertEqual(diag["provider"], "typescript")
        logged = tsc_args.read_text(encoding="utf-8")
        self.assertIn("--noEmit", logged)
        self.assertIn("--incremental false", logged)
        self.assertEqual(diag["diagnostics"][0]["code"], "TS2322")

    def test_go_rust_rg_fallback_and_impact_fanout(self) -> None:
        (self.root / "engine.go").write_text(
            "package core\n\n"
            "func Compute(x int) int {\n"
            "    return x * 2\n"
            "}\n",
            encoding="utf-8",
        )
        (self.root / "handler.go").write_text(
            "package core\n\n"
            "func Run() int {\n"
            "    return Compute(5) + ComputeExtra(1)\n"
            "}\n",
            encoding="utf-8",
        )
        (self.root / "engine_test.go").write_text(
            "package core\n\n"
            "func TestCompute() {\n"
            "    _ = Compute(3)\n"
            "}\n",
            encoding="utf-8",
        )
        (self.root / "lib.rs").write_text(
            "pub fn ComputeRust() -> i32 { 1 }\n",
            encoding="utf-8",
        )

        # Generic outline for Go & Rust
        proc_go = _run_helper(self.root, {"tool": "code_outline", "path": "engine.go"})
        self.assertEqual(proc_go.returncode, 0, proc_go.stderr)
        self.assertEqual(json.loads(proc_go.stdout)["items"][0]["name"], "Compute")
        proc_rs = _run_helper(self.root, {"tool": "code_outline", "path": "lib.rs"})
        self.assertEqual(proc_rs.returncode, 0, proc_rs.stderr)
        self.assertEqual(json.loads(proc_rs.stdout)["items"][0]["name"], "ComputeRust")

        # Word-bounded references exclude ComputeExtra and ComputeRust
        proc_refs = _run_helper(self.root, {"tool": "code_find_references", "symbol": "Compute"})
        self.assertEqual(proc_refs.returncode, 0, proc_refs.stderr)
        refs = json.loads(proc_refs.stdout)
        self.assertEqual(refs["provider"], "generic_rg")
        ref_paths = {item["path"] for item in refs["items"]}
        self.assertEqual(ref_paths, {"engine.go", "handler.go", "engine_test.go"})
        self.assertTrue(all("ComputeExtra" not in item["snippet"] or "Compute(" in item["snippet"] for item in refs["items"]))

        # Impact fan-out
        proc_impact = _run_helper(self.root, {"tool": "code_impact", "symbol": "Compute", "path": "engine.go"})
        self.assertEqual(proc_impact.returncode, 0, proc_impact.stderr)
        impact = json.loads(proc_impact.stdout)["impact"]
        self.assertEqual(impact["direct_files"], ["engine.go"])
        self.assertEqual(impact["importers"], ["handler.go"])
        self.assertEqual(impact["test_files"], ["engine_test.go"])

    def test_security_bounds_and_malformed_requests(self) -> None:
        secret_outside = self.outside / "secret.py"
        secret_outside.write_text("TOKEN = 'nope'\n", encoding="utf-8")
        (self.root / ".env").write_text("SECRET_KEY=topsecret\n", encoding="utf-8")
        (self.root / ".env.local").write_text("SECRET_KEY=local\n", encoding="utf-8")
        (self.root / "safe.py").write_text("VALUE = 'SECRET_KEY'\n", encoding="utf-8")
        (self.root / "escape.py").symlink_to(secret_outside)
        (self.root / "env_link").symlink_to(self.root / ".env")
        git_dir = self.root / ".git"
        git_dir.mkdir()
        (git_dir / "config").write_text("SECRET_KEY=git\n", encoding="utf-8")

        # Symlink escape refused
        self.assertEqual(_run_helper(self.root, {"tool": "code_outline", "path": "escape.py"}).returncode, 2)
        # Symlink to .env refused
        self.assertEqual(_run_helper(self.root, {"tool": "code_outline", "path": "env_link"}).returncode, 2)
        # Traversal refused
        self.assertEqual(_run_helper(self.root, {"tool": "code_outline", "path": "../outside/secret.py"}).returncode, 2)
        # Absolute path refused
        self.assertEqual(_run_helper(self.root, {"tool": "code_outline", "path": "/etc/passwd"}).returncode, 2)
        # Direct .env refused
        self.assertEqual(_run_helper(self.root, {"tool": "code_outline", "path": ".env"}).returncode, 2)

        # Directory scan excludes .env*, .git
        proc = _run_helper(self.root, {"tool": "code_find_references", "symbol": "SECRET_KEY"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        paths = {item["path"] for item in json.loads(proc.stdout)["items"]}
        self.assertEqual(paths, {"safe.py"})

        # Malformed JSON and invalid tool refused
        bad = subprocess.run(
            [sys.executable, "-I", str(GUEST_HELPER), "--root", str(self.root), "--request", "{not-json"],
            capture_output=True, text=True, timeout=10, check=False,
        )
        self.assertEqual(bad.returncode, 2)
        self.assertEqual(_run_helper(self.root, {"tool": "rm_rf", "path": "safe.py"}).returncode, 2)
        self.assertEqual(_run_helper(self.root, {"tool": "code_outline", "path": "safe.py", "max_results": 201}).returncode, 2)

    def test_truncation_and_shadow_sg_ignored(self) -> None:
        helper_mod = _load_module("taskonaut_code_intel_test", GUEST_HELPER)
        # Shadow /usr/bin/sg must never be accepted as ast-grep
        with patch.object(helper_mod, "find_tool", return_value="/usr/bin/sg"):
            with patch.object(helper_mod, "run_bounded_subprocess", return_value=(1, "usage: sg -c command", "", False)):
                self.assertIsNone(helper_mod.probe_ast_grep(str(self.root)))

        # 64 KiB serialized output cap sets truncated=True
        huge_items = [{"kind": "ref", "path": f"f{i}.py", "snippet": "x" * 200} for i in range(500)]
        payload = helper_mod.canonical_response("code_find_references", "generic_rg", items=huge_items)
        serialized = helper_mod.serialize_bounded(payload)
        self.assertLessEqual(len(serialized.encode("utf-8")), 64 * 1024)
        self.assertTrue(json.loads(serialized)["truncated"])

        # max_results caps returned outline items
        lines = [f"def fn_{i}():\n    pass\n" for i in range(30)]
        (self.root / "many.py").write_text("".join(lines), encoding="utf-8")
        proc = _run_helper(self.root, {"tool": "code_outline", "path": "many.py", "max_results": 5})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(len(data["items"]), 5)
        self.assertTrue(data["truncated"])

    def test_runner_metadata_hashes_code_intelligence_helper(self) -> None:
        meta_mod = _load_module("taskonaut_runner_metadata_test", METADATA_SCRIPT)
        fake_root = Path(self.tmp.name) / "opt_taskonaut"
        (fake_root / "helpers").mkdir(parents=True)
        (fake_root / "python" / "taskonaut").mkdir(parents=True)
        (fake_root / "build-revision").write_text("76fadc6d\n", encoding="utf-8")
        shutil.copy2(GUEST_HELPER, fake_root / "helpers" / "code_intelligence.py")
        with patch.object(meta_mod, "ROOT", fake_root):
            first = meta_mod.metadata()
            (fake_root / "helpers" / "code_intelligence.py").write_text("# changed\n", encoding="utf-8")
            second = meta_mod.metadata()
        self.assertEqual(first["source_sha"], "76fadc6d")
        self.assertNotEqual(first["helpers_sha256"], second["helpers_sha256"])


class HostCodeIntelligenceCapabilityTests(unittest.TestCase):
    def _make_ctx(self, *, grants=(), workspace_result=None):
        result = workspace_result or SimpleNamespace(
            exit_code=0,
            stdout=json.dumps({
                "tool": "code_outline",
                "provider": "python_ast",
                "truncated": False,
                "items": [],
                "diagnostics": [],
                "impact": {"direct_files": [], "importers": [], "test_files": []},
            }),
            stderr="",
        )
        workspace = SimpleNamespace(run=AsyncMock(return_value=result))
        deps = SimpleNamespace(grants=grants)
        return SimpleNamespace(deps=deps, workspace=workspace)

    def test_static_toolset_snapshot_compatibility(self) -> None:
        db = SimpleNamespace(authorize_scope=AsyncMock(return_value=[]))
        cap = code_intelligence_capability(db)
        toolset = cap.get_toolset()
        self.assertIs(type(toolset), FunctionToolset)
        self.assertEqual(toolset.id, "taskonaut_code_intelligence")
        self.assertEqual(tuple(toolset.tools.keys()), CODE_INTELLIGENCE_TOOLS)
        for name in CODE_INTELLIGENCE_TOOLS:
            owner, found_ts, tool = builtin_registered_tool(name, [toolset])
            self.assertEqual(owner, "pydantic_ai.toolsets.function.FunctionToolset/taskonaut_code_intelligence")
            self.assertIs(found_ts, toolset)
            self.assertIsNone(tool.prepare)
            definition, digest = builtin_definition_snapshot(name, [toolset], {})
            self.assertEqual(definition.name, name)
            self.assertEqual(len(digest), 64)

    def test_authorization_and_browser_only_refusal(self) -> None:
        async def run() -> None:
            # Denied scope
            denied_db = SimpleNamespace(authorize_scope=AsyncMock(side_effect=PermissionError("revoked")))
            ts = code_intelligence_capability(denied_db).get_toolset()
            ctx = self._make_ctx()
            with self.assertRaises(PermissionError):
                await ts.tools["code_outline"].function(ctx, path="app.py")
            ctx.workspace.run.assert_not_awaited()

            # browser_only on returned grant
            bo_grant = SimpleNamespace(policy={"browser_only": True})
            bo_db = SimpleNamespace(authorize_scope=AsyncMock(return_value=[bo_grant]))
            ts_bo = code_intelligence_capability(bo_db).get_toolset()
            ctx_bo = self._make_ctx()
            with self.assertRaises(ToolFailed) as err:
                await ts_bo.tools["code_outline"].function(ctx_bo, path="app.py")
            self.assertIn("Browser-only", str(err.exception))
            ctx_bo.workspace.run.assert_not_awaited()

            # browser_only on scope.grants
            ok_db = SimpleNamespace(authorize_scope=AsyncMock(return_value=[]))
            ts_scope = code_intelligence_capability(ok_db).get_toolset()
            ctx_scope = self._make_ctx(grants=(SimpleNamespace(policy={"browser_only": True}),))
            with self.assertRaises(ToolFailed):
                await ts_scope.tools["code_impact"].function(ctx_scope, symbol="Foo")
            ctx_scope.workspace.run.assert_not_awaited()

        asyncio.run(run())

    def test_dispatch_command_validation_and_64k_cap(self) -> None:
        async def run() -> None:
            db = SimpleNamespace(authorize_scope=AsyncMock(return_value=[]))
            ts = code_intelligence_capability(db).get_toolset()
            ctx = self._make_ctx()

            res = await ts.tools["code_outline"].function(ctx, path="src/main.py", max_results=20)
            self.assertEqual(res["provider"], "python_ast")
            db.authorize_scope.assert_awaited_once_with(ctx.deps)
            args, kwargs = ctx.workspace.run.call_args
            self.assertEqual(args[0][:3], ["python3", "-I", HELPER_PATH])
            self.assertEqual(args[0][3], "--request")
            self.assertEqual(json.loads(args[0][4]), {"tool": "code_outline", "path": "src/main.py", "max_results": 20})
            self.assertEqual(kwargs["timeout"], 25)

            # Invalid paths / inputs refused before workspace.run
            for bad_path in ("/etc/passwd", "../secret.py", "a\\b.py", "a\x00b.py", "x" * 513, ""):
                ctx_bad = self._make_ctx()
                with self.assertRaises(ToolFailed):
                    await ts.tools["code_outline"].function(ctx_bad, path=bad_path)
                ctx_bad.workspace.run.assert_not_awaited()

            # code_impact requires symbol or path
            ctx_empty = self._make_ctx()
            with self.assertRaises(ToolFailed):
                await ts.tools["code_impact"].function(ctx_empty)
            ctx_empty.workspace.run.assert_not_awaited()

            # Oversized output (> 64 KiB) rejected
            oversized = SimpleNamespace(exit_code=0, stdout="x" * (MAX_RESULT_BYTES + 1), stderr="")
            ctx_big = self._make_ctx(workspace_result=oversized)
            with self.assertRaises(ToolFailed) as err:
                await ts.tools["code_outline"].function(ctx_big, path="src/main.py")
            self.assertIn("64 KiB", str(err.exception))

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
