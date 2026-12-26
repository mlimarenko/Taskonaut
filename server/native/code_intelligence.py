"""Read-only, zero-daemon code intelligence helper. Invoked only in the guest.

Runs strictly isolated (`python3 -I`) with zero filesystem writes: Python syntax
diagnostics use in-memory ``compile()``, TypeScript/JS uses repo-local
``typescript`` with ``--noEmit --incremental false`` when available, and all
other languages cleanly fall back to ``ast-grep`` (if installed) or ``rg``.
"""


import argparse
import ast
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

DEFAULT_ROOT = "/workspace"
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_SCAN_FILES = 2000
MAX_SUBPROCESS_STDOUT_BYTES = 256 * 1024
MAX_OUTPUT_BYTES = 64 * 1024
SUBPROCESS_TIMEOUT_SECONDS = 15.0
MAX_PATH_LENGTH = 512
MAX_SYMBOL_LENGTH = 200
MAX_RESULTS_LIMIT = 200
DEFAULT_MAX_RESULTS = 50

SKIP_DIRS = frozenset({".git", "node_modules", ".venv", "__pycache__", ".taskonaut"})
PYTHON_EXTENSIONS = frozenset({".py", ".pyi"})
TS_JS_EXTENSIONS = frozenset({".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"})
VALID_TOOLS = frozenset({
    "code_outline",
    "code_find_references",
    "code_diagnostics",
    "code_impact",
})

RG_EXCLUDE_GLOBS = (
    "!.git/**",
    "!.env",
    "!.env.*",
    "!node_modules/**",
    "!.venv/**",
    "!__pycache__/**",
    "!.taskonaut/**",
)

GENERIC_DEF_PATTERN = re.compile(
    r"^\s*(?:export\s+(?:default\s+)?|pub(?:\([^)]*\))?\s+|public\s+|private\s+|protected\s+|static\s+|async\s+|abstract\s+)*"
    r"(?P<kind>class|interface|type|enum|struct|trait|impl|def|function|func|fn)\s+"
    r"(?P<name>[A-Za-z_][A-Za-z0-9_]*)"
)

TS_OUTLINE_NODE_SCRIPT = r"""
const fs = require("fs");
const path = require("path");
const root = process.argv[1];
const filePath = process.argv[2];
const maxResults = parseInt(process.argv[3], 10) || 50;
let ts;
try {
  ts = require(require.resolve("typescript", { paths: [root] }));
} catch (err) {
  process.stderr.write("typescript_unavailable\n");
  process.exit(3);
}
const sourceText = fs.readFileSync(filePath, "utf8");
const kindMap = {
  ".ts": ts.ScriptKind.TS,
  ".tsx": ts.ScriptKind.TSX,
  ".js": ts.ScriptKind.JS,
  ".jsx": ts.ScriptKind.JSX,
  ".mjs": ts.ScriptKind.JS,
  ".cjs": ts.ScriptKind.JS,
};
const ext = path.extname(filePath).toLowerCase();
const sf = ts.createSourceFile(filePath, sourceText, ts.ScriptTarget.Latest, true, kindMap[ext] || ts.ScriptKind.TS);
const items = [];
let truncated = false;
function lineOf(pos) {
  return sf.getLineAndCharacterOfPosition(pos).line + 1;
}
function push(item) {
  if (items.length >= maxResults) {
    truncated = true;
    return false;
  }
  items.push(item);
  return true;
}
function decoratorsOf(node) {
  if (typeof ts.canHaveDecorators === "function" && ts.canHaveDecorators(node)) {
    const decs = ts.getDecorators(node) || [];
    return decs.map((d) => d.getText(sf).slice(0, 120));
  }
  return [];
}
function sigOf(node, name) {
  const params = (node.parameters || []).map((p) => p.getText(sf).replace(/\s+/g, " ").trim()).join(", ");
  const ret = node.type ? ": " + node.type.getText(sf).replace(/\s+/g, " ").trim() : "";
  return (name + "(" + params + ")" + ret).slice(0, 240);
}
function visit(node, prefix) {
  if (truncated) return;
  if (ts.isClassDeclaration(node) && node.name) {
    const name = node.name.text;
    const qualname = prefix ? prefix + "." + name : name;
    push({
      kind: "class",
      name,
      qualname,
      line: lineOf(node.getStart(sf)),
      end_line: lineOf(node.end),
      signature: ("class " + name).slice(0, 240),
      decorators: decoratorsOf(node),
    });
    ts.forEachChild(node, (c) => visit(c, qualname));
    return;
  }
  if (ts.isFunctionDeclaration(node) && node.name) {
    const name = node.name.text;
    const qualname = prefix ? prefix + "." + name : name;
    push({
      kind: "function",
      name,
      qualname,
      line: lineOf(node.getStart(sf)),
      end_line: lineOf(node.end),
      signature: sigOf(node, name),
      decorators: decoratorsOf(node),
    });
    return;
  }
  if (ts.isMethodDeclaration(node) && node.name) {
    const name = node.name.getText(sf);
    const qualname = prefix ? prefix + "." + name : name;
    push({
      kind: "method",
      name,
      qualname,
      line: lineOf(node.getStart(sf)),
      end_line: lineOf(node.end),
      signature: sigOf(node, name),
      decorators: decoratorsOf(node),
    });
    return;
  }
  if (ts.isInterfaceDeclaration(node) && node.name) {
    const name = node.name.text;
    const qualname = prefix ? prefix + "." + name : name;
    push({
      kind: "interface",
      name,
      qualname,
      line: lineOf(node.getStart(sf)),
      end_line: lineOf(node.end),
      signature: ("interface " + name).slice(0, 240),
      decorators: [],
    });
    return;
  }
  if (ts.isTypeAliasDeclaration(node) && node.name) {
    const name = node.name.text;
    const qualname = prefix ? prefix + "." + name : name;
    push({
      kind: "type",
      name,
      qualname,
      line: lineOf(node.getStart(sf)),
      end_line: lineOf(node.end),
      signature: ("type " + name).slice(0, 240),
      decorators: [],
    });
    return;
  }
  if (ts.isEnumDeclaration(node) && node.name) {
    const name = node.name.text;
    const qualname = prefix ? prefix + "." + name : name;
    push({
      kind: "enum",
      name,
      qualname,
      line: lineOf(node.getStart(sf)),
      end_line: lineOf(node.end),
      signature: ("enum " + name).slice(0, 240),
      decorators: [],
    });
    return;
  }
  if (ts.isVariableStatement(node)) {
    for (const decl of node.declarationList.declarations) {
      if (decl.name && ts.isIdentifier(decl.name) && decl.initializer &&
          (ts.isArrowFunction(decl.initializer) || ts.isFunctionExpression(decl.initializer))) {
        const name = decl.name.text;
        const qualname = prefix ? prefix + "." + name : name;
        push({
          kind: "function",
          name,
          qualname,
          line: lineOf(decl.getStart(sf)),
          end_line: lineOf(decl.end),
          signature: sigOf(decl.initializer, name),
          decorators: [],
        });
      }
    }
    return;
  }
  ts.forEachChild(node, (c) => visit(c, prefix));
}
visit(sf, "");
process.stdout.write(JSON.stringify({ items, truncated }));
"""

TSC_DIAG_RE = re.compile(
    r"^(?P<file>.+?)\((?P<line>\d+),(?P<col>\d+)\):\s+(?P<severity>error|warning)\s+(?P<code>TS\d+):\s+(?P<message>.+)$"
)
TEST_DIR_NAMES = frozenset({"tests", "test", "__tests__", "spec", "specs"})


class RequestError(ValueError):
    """Invalid or disallowed guest helper request."""


def is_skipped_part(name: str) -> bool:
    return name in SKIP_DIRS or name.startswith(".env")


def has_skipped_component(parts: tuple[str, ...]) -> bool:
    return any(is_skipped_part(part) for part in parts)


def is_within_root(root: str, candidate: str) -> bool:
    try:
        return os.path.commonpath([root, candidate]) == root
    except ValueError:
        return False


def validate_rel_path(raw: Any, *, allow_empty: bool = False) -> str:
    if raw is None:
        raw = ""
    if not isinstance(raw, str):
        raise RequestError("path must be a string.")
    if "\x00" in raw or "\\" in raw:
        raise RequestError("path contains disallowed characters.")
    if len(raw) > MAX_PATH_LENGTH:
        raise RequestError("path exceeds maximum length.")
    if raw == "":
        if allow_empty:
            return ""
        raise RequestError("path is required.")
    if raw.startswith("/"):
        raise RequestError("path must be relative to the workspace root.")
    parts = Path(raw).parts
    if any(part == ".." for part in parts):
        raise RequestError("path traversal is not allowed.")
    if has_skipped_component(parts):
        raise RequestError("path targets an excluded directory or secret file.")
    normalized = Path(raw).as_posix()
    return "" if normalized == "." else normalized


def resolve_target(root: str, rel_path: str) -> tuple[str, str]:
    """Resolve ``rel_path`` strictly inside canonical ``root`` without escaping."""
    if not rel_path:
        return root, ""
    # Reject symlinks anywhere along the workspace-relative path.
    current = root
    for part in Path(rel_path).parts:
        if part in ("", "."):
            continue
        if is_skipped_part(part) or part == "..":
            raise RequestError("path targets an excluded directory or secret file.")
        nxt = os.path.join(current, part)
        if os.path.islink(nxt):
            resolved_link = os.path.realpath(nxt)
            if not is_within_root(root, resolved_link):
                raise RequestError("symlink escapes the workspace root.")
            rel_link = os.path.relpath(resolved_link, root)
            if has_skipped_component(Path(rel_link).parts):
                raise RequestError("symlink targets an excluded directory or secret file.")
            raise RequestError("symlinks are not followed by code intelligence.")
        current = nxt
    resolved = os.path.realpath(current)
    if not is_within_root(root, resolved):
        raise RequestError("resolved path escapes the workspace root.")
    canonical_rel = "" if resolved == root else os.path.relpath(resolved, root)
    if canonical_rel and has_skipped_component(Path(canonical_rel).parts):
        raise RequestError("resolved path targets an excluded directory or secret file.")
    return resolved, Path(canonical_rel).as_posix() if canonical_rel else ""


def read_text_bounded(abs_path: str) -> tuple[str | None, bool]:
    """Read a regular non-symlink UTF-8 text file up to ``MAX_FILE_BYTES``."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(abs_path, flags)
    except OSError:
        return None, False
    try:
        st = os.fstat(fd)
        if not os.path.isfile(abs_path) or st.st_size > MAX_FILE_BYTES:
            return None, st.st_size > MAX_FILE_BYTES
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_FILE_BYTES:
                return None, True
            chunks.append(chunk)
    finally:
        os.close(fd)
    data = b"".join(chunks)
    if b"\x00" in data[:8192]:
        return None, False
    return data.decode("utf-8", errors="replace"), False


def iter_workspace_files(
    root: str, start_abs: str, *, max_files: int = MAX_SCAN_FILES,
) -> tuple[list[tuple[str, str]], bool]:
    """Walk regular non-symlink files inside ``root``, skipping excluded trees."""
    if os.path.isfile(start_abs):
        rel = Path(os.path.relpath(start_abs, root)).as_posix()
        if has_skipped_component(Path(rel).parts):
            return [], False
        return [(start_abs, rel)], False
    if not os.path.isdir(start_abs):
        return [], False
    collected: list[tuple[str, str]] = []
    truncated = False
    for dirpath, dirnames, filenames in os.walk(start_abs, topdown=True, followlinks=False):
        dirnames[:] = sorted(
            name for name in dirnames
            if not is_skipped_part(name) and not os.path.islink(os.path.join(dirpath, name))
        )
        for name in sorted(filenames):
            if is_skipped_part(name):
                continue
            full = os.path.join(dirpath, name)
            if os.path.islink(full):
                continue
            resolved = os.path.realpath(full)
            if not is_within_root(root, resolved):
                continue
            rel = Path(os.path.relpath(resolved, root)).as_posix()
            if has_skipped_component(Path(rel).parts):
                continue
            collected.append((resolved, rel))
            if len(collected) >= max_files:
                truncated = True
                return collected, truncated
    return collected, truncated


def _child_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONNOUSERSITE"] = "1"
    env["RUFF_NO_CACHE"] = "true"
    env["NO_COLOR"] = "1"
    return env


def run_bounded_subprocess(
    argv: list[str],
    *,
    cwd: str,
    timeout: float = SUBPROCESS_TIMEOUT_SECONDS,
    stdout_cap: int = MAX_SUBPROCESS_STDOUT_BYTES,
) -> tuple[int | None, str, str, bool]:
    """Execute ``argv`` with ``shell=False``, strict timeout, and stdout cap."""
    try:
        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            env=_child_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            shell=False,
        )
    except OSError as error:
        return None, "", str(error), False

    stdout_buf = bytearray()
    stderr_buf = bytearray()
    stdout_truncated = False

    def drain(stream: Any, target: bytearray, cap: int, track: bool) -> None:
        nonlocal stdout_truncated
        try:
            while True:
                chunk = stream.read(16384)
                if not chunk:
                    break
                remaining = cap - len(target)
                if remaining > 0:
                    target.extend(chunk[:remaining])
                if len(chunk) > remaining:
                    if track:
                        stdout_truncated = True
                        try:
                            proc.kill()
                        except OSError:
                            pass
                    break
        finally:
            stream.close()

    t_out = threading.Thread(target=drain, args=(proc.stdout, stdout_buf, stdout_cap, True), daemon=True)
    t_err = threading.Thread(target=drain, args=(proc.stderr, stderr_buf, 16384, False), daemon=True)
    t_out.start()
    t_err.start()
    try:
        returncode = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=2)
        t_out.join(timeout=1)
        t_err.join(timeout=1)
        return None, stdout_buf.decode("utf-8", errors="replace"), "timeout", True
    t_out.join(timeout=2)
    t_err.join(timeout=2)
    if stdout_truncated and proc.poll() is None:
        proc.kill()
        proc.wait(timeout=2)
    return (
        returncode,
        stdout_buf.decode("utf-8", errors="replace"),
        stderr_buf.decode("utf-8", errors="replace"),
        stdout_truncated,
    )


def find_tool(name: str, root: str) -> str | None:
    venv_candidate = os.path.join(root, ".venv", "bin", name)
    if os.path.isfile(venv_candidate) and os.access(venv_candidate, os.X_OK):
        resolved = os.path.realpath(venv_candidate)
        if is_within_root(root, resolved):
            return venv_candidate
    return shutil.which(name)


def probe_ast_grep(root: str) -> str | None:
    """Detect genuine ``ast-grep`` binary (never confuse with shadow ``/usr/bin/sg``)."""
    for candidate_name in ("ast-grep", "sg"):
        candidate = find_tool(candidate_name, root)
        if not candidate:
            continue
        rc, out, _err, _trunc = run_bounded_subprocess([candidate, "--version"], cwd=root, timeout=3.0, stdout_cap=4096)
        if rc == 0 and "ast-grep" in out.lower():
            return candidate
    return None


def is_test_path(rel_path: str) -> bool:
    posix = Path(rel_path)
    parts = [part.lower() for part in posix.parts[:-1]]
    if any(part in TEST_DIR_NAMES for part in parts):
        return True
    name = posix.name.lower()
    return (
        name.startswith("test_")
        or name.endswith("_test.py")
        or name.endswith("_test.go")
        or name.endswith("_test.rs")
        or ".test." in name
        or ".spec." in name
    )


def _format_py_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    prefix = "async def " if isinstance(node, ast.AsyncFunctionDef) else "def "
    try:
        args = ast.unparse(node.args)
    except (ValueError, RecursionError):
        args = "..."
    ret = ""
    if node.returns is not None:
        try:
            ret = f" -> {ast.unparse(node.returns)}"
        except (ValueError, RecursionError):
            ret = ""
    return f"{prefix}{node.name}({args}){ret}"[:240]


def _format_py_decorators(node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    result: list[str] = []
    for dec in node.decorator_list[:8]:
        try:
            result.append(ast.unparse(dec)[:120])
        except (ValueError, RecursionError):
            continue
    return result


class GenericRgProvider:
    """Universal read-only fallback using ``rg --json --no-follow`` (or pure Python scan)."""

    name = "generic_rg"

    def supports_extension(self, ext: str) -> bool:
        return True

    def outline(
        self, root: str, rel_path: str, abs_path: str, max_results: int,
    ) -> tuple[list[dict[str, Any]], bool]:
        text, truncated = read_text_bounded(abs_path)
        if text is None:
            return [], truncated
        items: list[dict[str, Any]] = []
        for lineno, line in enumerate(text.splitlines(), start=1):
            match = GENERIC_DEF_PATTERN.match(line)
            if not match:
                continue
            name = match.group("name")
            items.append({
                "kind": match.group("kind"),
                "name": name,
                "qualname": name,
                "path": rel_path,
                "line": lineno,
                "end_line": lineno,
                "signature": line.strip()[:240],
                "decorators": [],
            })
            if len(items) >= max_results:
                truncated = True
                break
        return items, truncated

    def find_references(
        self, root: str, scope_abs: str, symbol: str, max_results: int,
    ) -> tuple[list[dict[str, Any]], bool]:
        rg = shutil.which("rg")
        if rg:
            return self._rg_references(root, scope_abs, symbol, max_results, rg)
        return self._python_references(root, scope_abs, symbol, max_results)

    def _rg_references(
        self, root: str, scope_abs: str, symbol: str, max_results: int, rg_bin: str,
    ) -> tuple[list[dict[str, Any]], bool]:
        argv = [rg_bin, "--json", "--no-follow", "-F", "-w", "--max-filesize", "2M"]
        for glob in RG_EXCLUDE_GLOBS:
            argv.extend(["--glob", glob])
        argv.extend(["--", symbol, scope_abs])
        rc, stdout, _stderr, truncated = run_bounded_subprocess(argv, cwd=root)
        if rc not in (0, 1, None):
            return self._python_references(root, scope_abs, symbol, max_results)
        items: list[dict[str, Any]] = []
        for raw_line in stdout.splitlines():
            try:
                event = json.loads(raw_line)
            except ValueError:
                continue
            if event.get("type") != "match":
                continue
            data = event.get("data") or {}
            path_text = (data.get("path") or {}).get("text")
            if not isinstance(path_text, str):
                continue
            resolved = os.path.realpath(path_text)
            if not is_within_root(root, resolved):
                continue
            rel = Path(os.path.relpath(resolved, root)).as_posix()
            if has_skipped_component(Path(rel).parts):
                continue
            line_no = data.get("line_number")
            line_text = ((data.get("lines") or {}).get("text") or "").strip()[:240]
            submatches = data.get("submatches") or [{}]
            col = int(submatches[0].get("start") or 0) + 1
            items.append({
                "kind": "reference",
                "symbol": symbol,
                "path": rel,
                "line": line_no,
                "column": col,
                "snippet": line_text,
            })
            if len(items) >= max_results:
                truncated = True
                break
        return items, truncated

    def _python_references(
        self, root: str, scope_abs: str, symbol: str, max_results: int,
    ) -> tuple[list[dict[str, Any]], bool]:
        pattern = re.compile(r"\b" + re.escape(symbol) + r"\b")
        files, truncated = iter_workspace_files(root, scope_abs)
        items: list[dict[str, Any]] = []
        for abs_path, rel_path in files:
            text, file_trunc = read_text_bounded(abs_path)
            if file_trunc:
                truncated = True
            if text is None:
                continue
            for lineno, line in enumerate(text.splitlines(), start=1):
                match = pattern.search(line)
                if not match:
                    continue
                items.append({
                    "kind": "reference",
                    "symbol": symbol,
                    "path": rel_path,
                    "line": lineno,
                    "column": match.start() + 1,
                    "snippet": line.strip()[:240],
                })
                if len(items) >= max_results:
                    return items, True
        return items, truncated

    def diagnostics(
        self, root: str, rel_path: str, abs_path: str, max_results: int,
    ) -> tuple[list[dict[str, Any]], bool, str]:
        return [], False, self.name


class AstGrepProvider:
    """Optional provider activated only when real ``ast-grep`` is installed."""

    name = "ast_grep"

    def __init__(self, binary: str, fallback: GenericRgProvider) -> None:
        self.binary = binary
        self.fallback = fallback

    def supports_extension(self, ext: str) -> bool:
        return ext in {
            ".go", ".rs", ".c", ".h", ".cc", ".cpp", ".hpp", ".java",
            ".kt", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".py", ".pyi",
        }

    def outline(
        self, root: str, rel_path: str, abs_path: str, max_results: int,
    ) -> tuple[list[dict[str, Any]], bool]:
        return self.fallback.outline(root, rel_path, abs_path, max_results)

    def find_references(
        self, root: str, scope_abs: str, symbol: str, max_results: int,
    ) -> tuple[list[dict[str, Any]], bool]:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", symbol):
            return self.fallback.find_references(root, scope_abs, symbol, max_results)
        argv = [self.binary, "run", "--pattern", symbol, "--json=stream", scope_abs]
        rc, stdout, _stderr, truncated = run_bounded_subprocess(argv, cwd=root)
        if rc not in (0, 1):
            return self.fallback.find_references(root, scope_abs, symbol, max_results)
        items: list[dict[str, Any]] = []
        for raw_line in stdout.splitlines():
            try:
                match = json.loads(raw_line)
            except ValueError:
                continue
            file_str = match.get("file")
            if not isinstance(file_str, str):
                continue
            resolved = os.path.realpath(os.path.join(root, file_str) if not os.path.isabs(file_str) else file_str)
            if not is_within_root(root, resolved):
                continue
            rel = Path(os.path.relpath(resolved, root)).as_posix()
            if has_skipped_component(Path(rel).parts):
                continue
            start = (match.get("range") or {}).get("start") or {}
            items.append({
                "kind": "reference",
                "symbol": symbol,
                "path": rel,
                "line": int(start.get("line", 0)) + 1,
                "column": int(start.get("column", 0)) + 1,
                "snippet": str(match.get("lines") or "").strip()[:240],
            })
            if len(items) >= max_results:
                truncated = True
                break
        if not items and not truncated:
            return self.fallback.find_references(root, scope_abs, symbol, max_results)
        return items, truncated

    def diagnostics(
        self, root: str, rel_path: str, abs_path: str, max_results: int,
    ) -> tuple[list[dict[str, Any]], bool, str]:
        return [], False, self.name


class PythonProvider:
    """Exact Python provider using stdlib ``ast`` and in-memory ``compile()``."""

    name = "python_ast"

    def __init__(self, fallback: GenericRgProvider) -> None:
        self.fallback = fallback

    def supports_extension(self, ext: str) -> bool:
        return ext in PYTHON_EXTENSIONS

    def outline(
        self, root: str, rel_path: str, abs_path: str, max_results: int,
    ) -> tuple[list[dict[str, Any]], bool]:
        text, truncated = read_text_bounded(abs_path)
        if text is None:
            return [], truncated
        try:
            tree = ast.parse(text, filename=rel_path)
        except SyntaxError:
            return self.fallback.outline(root, rel_path, abs_path, max_results)
        items: list[dict[str, Any]] = []

        def visit_body(stmts: list[ast.stmt], prefix: str) -> None:
            nonlocal truncated
            for node in stmts:
                if len(items) >= max_results:
                    truncated = True
                    return
                if isinstance(node, ast.ClassDef):
                    qual = f"{prefix}.{node.name}" if prefix else node.name
                    bases = ", ".join(self._safe_unparse(b) for b in node.bases)
                    sig = f"class {node.name}({bases})" if bases else f"class {node.name}"
                    items.append({
                        "kind": "class",
                        "name": node.name,
                        "qualname": qual,
                        "path": rel_path,
                        "line": node.lineno,
                        "end_line": getattr(node, "end_lineno", node.lineno),
                        "signature": sig[:240],
                        "decorators": _format_py_decorators(node),
                    })
                    visit_body(node.body, qual)
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    qual = f"{prefix}.{node.name}" if prefix else node.name
                    kind = "method" if prefix else "function"
                    if isinstance(node, ast.AsyncFunctionDef):
                        kind = "async_method" if prefix else "async_function"
                    items.append({
                        "kind": kind,
                        "name": node.name,
                        "qualname": qual,
                        "path": rel_path,
                        "line": node.lineno,
                        "end_line": getattr(node, "end_lineno", node.lineno),
                        "signature": _format_py_signature(node),
                        "decorators": _format_py_decorators(node),
                    })

        visit_body(tree.body, "")
        return items, truncated

    @staticmethod
    def _safe_unparse(node: ast.AST) -> str:
        try:
            return ast.unparse(node)[:80]
        except (ValueError, RecursionError):
            return "..."

    def find_references(
        self, root: str, scope_abs: str, symbol: str, max_results: int,
    ) -> tuple[list[dict[str, Any]], bool]:
        target = symbol.split(".")[-1]
        files, truncated = iter_workspace_files(root, scope_abs)
        items: list[dict[str, Any]] = []
        for abs_path, rel_path in files:
            ext = Path(abs_path).suffix.lower()
            if ext not in PYTHON_EXTENSIONS:
                continue
            text, file_trunc = read_text_bounded(abs_path)
            if file_trunc:
                truncated = True
            if text is None:
                continue
            if target not in text:
                continue
            lines = text.splitlines()
            try:
                tree = ast.parse(text, filename=rel_path)
            except SyntaxError:
                fb_items, fb_trunc = self.fallback._python_references(root, abs_path, symbol, max_results - len(items))
                items.extend(fb_items)
                if fb_trunc or len(items) >= max_results:
                    return items[:max_results], True
                continue
            call_funcs: set[int] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    call_funcs.add(id(node.func))
            for node in ast.walk(tree):
                if id(node) in call_funcs:
                    continue
                hit_kind: str | None = None
                lineno = getattr(node, "lineno", None)
                col = getattr(node, "col_offset", 0)
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name == symbol or alias.name.split(".")[-1] == target or alias.asname == target:
                            hit_kind = "import"
                            break
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    if mod == symbol or mod.split(".")[-1] == target:
                        hit_kind = "import"
                    else:
                        for alias in node.names:
                            if alias.name == target or alias.asname == target:
                                hit_kind = "import"
                                break
                elif isinstance(node, ast.Call):
                    func = node.func
                    if isinstance(func, ast.Name) and func.id == target:
                        hit_kind = "call"
                    elif isinstance(func, ast.Attribute) and func.attr == target:
                        hit_kind = "call"
                elif isinstance(node, ast.Name) and node.id == target:
                    hit_kind = "name"
                elif isinstance(node, ast.Attribute) and node.attr == target:
                    hit_kind = "attribute"
                elif isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == target:
                    hit_kind = "definition"
                if hit_kind and isinstance(lineno, int):
                    snippet = lines[lineno - 1].strip()[:240] if 1 <= lineno <= len(lines) else ""
                    items.append({
                        "kind": hit_kind,
                        "symbol": symbol,
                        "path": rel_path,
                        "line": lineno,
                        "column": int(col) + 1,
                        "snippet": snippet,
                    })
                    if len(items) >= max_results:
                        return items, True
        return items, truncated

    def diagnostics(
        self, root: str, rel_path: str, abs_path: str, max_results: int,
    ) -> tuple[list[dict[str, Any]], bool, str]:
        text, truncated = read_text_bounded(abs_path)
        if text is None:
            return [], truncated, self.name
        diagnostics: list[dict[str, Any]] = []
        provider_name = "python_ast"
        # Strictly in-memory compile(): never creates .pyc or __pycache__.
        try:
            compile(text, rel_path, "exec")
        except SyntaxError as error:
            diagnostics.append({
                "source": "python_compile",
                "severity": "error",
                "code": type(error).__name__,
                "message": error.msg or str(error),
                "path": rel_path,
                "line": error.lineno or 1,
                "column": error.offset or 1,
            })
        except ValueError as error:
            diagnostics.append({
                "source": "python_compile",
                "severity": "error",
                "code": "ValueError",
                "message": str(error),
                "path": rel_path,
                "line": 1,
                "column": 1,
            })

        # Opportunistic zero-write ruff check.
        ruff = find_tool("ruff", root)
        if ruff and len(diagnostics) < max_results:
            rc, out, _err, ruff_trunc = run_bounded_subprocess(
                [ruff, "check", "--no-cache", "--output-format=json", abs_path],
                cwd=root,
            )
            if ruff_trunc:
                truncated = True
            if rc in (0, 1) and out.strip():
                try:
                    entries = json.loads(out)
                except ValueError:
                    entries = []
                if isinstance(entries, list):
                    provider_name = "python_ast+ruff"
                    for entry in entries:
                        if not isinstance(entry, dict):
                            continue
                        loc = entry.get("location") or {}
                        diagnostics.append({
                            "source": "ruff",
                            "severity": "warning",
                            "code": str(entry.get("code") or ""),
                            "message": str(entry.get("message") or "")[:300],
                            "path": rel_path,
                            "line": int(loc.get("row") or 1),
                            "column": int(loc.get("column") or 1),
                        })
                        if len(diagnostics) >= max_results:
                            truncated = True
                            break

        # Opportunistic pyright check.
        pyright = find_tool("pyright", root)
        if pyright and len(diagnostics) < max_results:
            rc, out, _err, pr_trunc = run_bounded_subprocess(
                [pyright, "--outputjson", abs_path],
                cwd=root,
            )
            if pr_trunc:
                truncated = True
            if rc in (0, 1) and out.strip():
                try:
                    parsed = json.loads(out)
                except ValueError:
                    parsed = {}
                entries = parsed.get("generalDiagnostics") if isinstance(parsed, dict) else None
                if isinstance(entries, list):
                    provider_name = f"{provider_name}+pyright"
                    for entry in entries:
                        if not isinstance(entry, dict):
                            continue
                        start = ((entry.get("range") or {}).get("start")) or {}
                        diagnostics.append({
                            "source": "pyright",
                            "severity": str(entry.get("severity") or "error"),
                            "code": str(entry.get("rule") or ""),
                            "message": str(entry.get("message") or "")[:300],
                            "path": rel_path,
                            "line": int(start.get("line", 0)) + 1,
                            "column": int(start.get("character", 0)) + 1,
                        })
                        if len(diagnostics) >= max_results:
                            truncated = True
                            break
        return diagnostics[:max_results], truncated, provider_name


class TypeScriptJsProvider:
    """TS/JS provider using repo-local ``node_modules/typescript`` with clean fallback."""

    name = "typescript"

    def __init__(self, fallback: Any) -> None:
        self.fallback = fallback

    def supports_extension(self, ext: str) -> bool:
        return ext in TS_JS_EXTENSIONS

    @staticmethod
    def _has_local_typescript(root: str) -> tuple[str | None, bool]:
        node = shutil.which("node")
        if not node:
            return None, False
        ts_dir = os.path.join(root, "node_modules", "typescript")
        if not os.path.isdir(ts_dir):
            return node, False
        return node, is_within_root(root, os.path.realpath(ts_dir))

    @staticmethod
    def _find_tsconfig(root: str, abs_path: str) -> str | None:
        current = os.path.dirname(abs_path)
        while is_within_root(root, current):
            candidate = os.path.join(current, "tsconfig.json")
            if os.path.isfile(candidate) and not os.path.islink(candidate):
                return candidate
            if current == root:
                break
            parent = os.path.dirname(current)
            if parent == current:
                break
            current = parent
        return None

    def outline(
        self, root: str, rel_path: str, abs_path: str, max_results: int,
    ) -> tuple[list[dict[str, Any]], bool, str]:
        node, has_ts = self._has_local_typescript(root)
        if not node or not has_ts:
            items, truncated = self.fallback.outline(root, rel_path, abs_path, max_results)
            return items, truncated, self.fallback.name
        rc, stdout, _stderr, truncated = run_bounded_subprocess(
            [node, "-e", TS_OUTLINE_NODE_SCRIPT, root, abs_path, str(max_results)],
            cwd=root,
        )
        if rc != 0 or not stdout.strip():
            items, fb_trunc = self.fallback.outline(root, rel_path, abs_path, max_results)
            return items, fb_trunc or truncated, self.fallback.name
        try:
            payload = json.loads(stdout)
        except ValueError:
            items, fb_trunc = self.fallback.outline(root, rel_path, abs_path, max_results)
            return items, fb_trunc or truncated, self.fallback.name
        raw_items = payload.get("items") if isinstance(payload, dict) else None
        if not isinstance(raw_items, list):
            items, fb_trunc = self.fallback.outline(root, rel_path, abs_path, max_results)
            return items, fb_trunc or truncated, self.fallback.name
        items = []
        for entry in raw_items[:max_results]:
            if isinstance(entry, dict):
                items.append({**entry, "path": rel_path})
        return items, bool(payload.get("truncated")) or truncated, self.name

    def find_references(
        self, root: str, scope_abs: str, symbol: str, max_results: int,
    ) -> tuple[list[dict[str, Any]], bool, str]:
        items, truncated = self.fallback.find_references(root, scope_abs, symbol, max_results)
        return items, truncated, self.fallback.name

    def diagnostics(
        self, root: str, rel_path: str, abs_path: str, max_results: int,
    ) -> tuple[list[dict[str, Any]], bool, str]:
        node, has_ts = self._has_local_typescript(root)
        tsconfig = self._find_tsconfig(root, abs_path)
        if not node or not has_ts or not tsconfig:
            return [], False, self.fallback.name
        tsc_js = os.path.join(root, "node_modules", "typescript", "bin", "tsc")
        if not os.path.isfile(tsc_js) or not is_within_root(root, os.path.realpath(tsc_js)):
            return [], False, self.fallback.name
        argv = [node, tsc_js, "--noEmit", "--pretty", "false", "--incremental", "false", "-p", tsconfig]
        rc, stdout, stderr, truncated = run_bounded_subprocess(argv, cwd=root)
        if rc is None:
            return [], truncated, self.name
        diagnostics: list[dict[str, Any]] = []
        target_real = os.path.realpath(abs_path)
        for line in (stdout + "\n" + stderr).splitlines():
            match = TSC_DIAG_RE.match(line.strip())
            if not match:
                continue
            raw_file = match.group("file")
            file_abs = os.path.realpath(
                os.path.join(os.path.dirname(tsconfig), raw_file) if not os.path.isabs(raw_file) else raw_file
            )
            if not is_within_root(root, file_abs):
                continue
            if rel_path and file_abs != target_real:
                continue
            diag_rel = Path(os.path.relpath(file_abs, root)).as_posix()
            if has_skipped_component(Path(diag_rel).parts):
                continue
            diagnostics.append({
                "source": "tsc",
                "severity": match.group("severity"),
                "code": match.group("code"),
                "message": match.group("message")[:300],
                "path": diag_rel,
                "line": int(match.group("line")),
                "column": int(match.group("col")),
            })
            if len(diagnostics) >= max_results:
                truncated = True
                break
        return diagnostics, truncated, self.name


class ProviderRegistry:
    """Selects the best zero-write code intelligence provider per extension and host tools."""

    def __init__(self, root: str) -> None:
        self.root = root
        self.generic = GenericRgProvider()
        ast_grep_bin = probe_ast_grep(root)
        self.ast_grep = AstGrepProvider(ast_grep_bin, self.generic) if ast_grep_bin else None
        self.python = PythonProvider(self.generic)
        self.ts_js = TypeScriptJsProvider(self.ast_grep or self.generic)

    def _provider_for_ext(self, ext: str) -> Any:
        if self.python.supports_extension(ext):
            return self.python
        if self.ts_js.supports_extension(ext):
            return self.ts_js
        if self.ast_grep and self.ast_grep.supports_extension(ext):
            return self.ast_grep
        return self.generic

    def outline(self, rel_path: str, abs_path: str, max_results: int) -> dict[str, Any]:
        ext = Path(abs_path).suffix.lower()
        provider = self._provider_for_ext(ext)
        if provider is self.ts_js:
            items, truncated, used = self.ts_js.outline(self.root, rel_path, abs_path, max_results)
        else:
            items, truncated = provider.outline(self.root, rel_path, abs_path, max_results)
            used = provider.name
        return canonical_response("code_outline", used, items=items, truncated=truncated)

    def find_references(self, scope_abs: str, symbol: str, max_results: int) -> dict[str, Any]:
        if os.path.isfile(scope_abs):
            ext = Path(scope_abs).suffix.lower()
            provider = self._provider_for_ext(ext)
            if provider is self.ts_js:
                items, truncated, used = self.ts_js.find_references(self.root, scope_abs, symbol, max_results)
            else:
                items, truncated = provider.find_references(self.root, scope_abs, symbol, max_results)
                used = provider.name
            return canonical_response("code_find_references", used, items=items, truncated=truncated)
        # Directory scope: use AST-grep when available, else universal rg/python word-bounded search.
        provider = self.ast_grep or self.generic
        items, truncated = provider.find_references(self.root, scope_abs, symbol, max_results)
        return canonical_response("code_find_references", provider.name, items=items, truncated=truncated)

    def diagnostics(self, rel_path: str, abs_path: str, max_results: int) -> dict[str, Any]:
        ext = Path(abs_path).suffix.lower()
        provider = self._provider_for_ext(ext)
        diagnostics, truncated, used = provider.diagnostics(self.root, rel_path, abs_path, max_results)
        return canonical_response("code_diagnostics", used, diagnostics=diagnostics, truncated=truncated)

    def impact(self, rel_path: str, abs_path: str | None, symbol: str, max_results: int) -> dict[str, Any]:
        queries: list[str] = []
        if symbol:
            queries.append(symbol.split(".")[-1])
        direct_files: list[str] = []
        if rel_path and abs_path and os.path.isfile(abs_path):
            direct_files.append(rel_path)
            stem = Path(rel_path).stem
            if stem and stem not in ("__init__", "index", "mod", "main") and stem not in queries:
                queries.append(stem)
        if not queries:
            return canonical_response(
                "code_impact",
                self.generic.name,
                impact={"direct_files": sorted(set(direct_files)), "importers": [], "test_files": []},
                truncated=False,
            )

        importers_set: set[str] = set()
        test_files_set: set[str] = set()
        direct_set: set[str] = set(direct_files)
        truncated = False
        used_provider = self.generic.name

        for query in queries:
            refs, ref_trunc = self.generic.find_references(self.root, self.root, query, max_results * 2)
            if ref_trunc:
                truncated = True
            for ref in refs:
                path = ref.get("path")
                if not isinstance(path, str):
                    continue
                if is_test_path(path):
                    test_files_set.add(path)
                elif path in direct_set:
                    continue
                else:
                    importers_set.add(path)
            # If searching by symbol and no direct file was provided, treat definition files as direct.
            if not direct_files and query == symbol.split(".")[-1]:
                for ref in refs:
                    path = ref.get("path")
                    snippet = str(ref.get("snippet") or "")
                    if isinstance(path, str) and not is_test_path(path):
                        m = GENERIC_DEF_PATTERN.match(snippet)
                        if m and m.group("name") == query:
                            direct_set.add(path)
                            importers_set.discard(path)

        return canonical_response(
            "code_impact",
            used_provider,
            truncated=truncated,
            impact={
                "direct_files": sorted(direct_set)[:max_results],
                "importers": sorted(importers_set)[:max_results],
                "test_files": sorted(test_files_set)[:max_results],
            },
        )


def canonical_response(
    tool: str,
    provider: str,
    *,
    items: list[dict[str, Any]] | None = None,
    diagnostics: list[dict[str, Any]] | None = None,
    impact: dict[str, list[str]] | None = None,
    truncated: bool = False,
) -> dict[str, Any]:
    return {
        "tool": tool,
        "provider": provider,
        "truncated": bool(truncated),
        "items": list(items or []),
        "diagnostics": list(diagnostics or []),
        "impact": impact or {"direct_files": [], "importers": [], "test_files": []},
    }


def serialize_bounded(payload: dict[str, Any], max_bytes: int = MAX_OUTPUT_BYTES) -> str:
    """Serialize canonical response strictly within ``max_bytes``."""
    encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    if len(encoded.encode("utf-8")) <= max_bytes:
        return encoded
    payload["truncated"] = True
    while len(encoded.encode("utf-8")) > max_bytes:
        trimmed = False
        for key in ("items", "diagnostics"):
            seq = payload.get(key)
            if isinstance(seq, list) and seq:
                seq.pop()
                trimmed = True
                break
        if not trimmed:
            impact = payload.get("impact") or {}
            for key in ("importers", "test_files", "direct_files"):
                seq = impact.get(key)
                if isinstance(seq, list) and seq:
                    seq.pop()
                    trimmed = True
                    break
        if not trimmed:
            break
        encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    return encoded


def parse_request(raw_json: str) -> dict[str, Any]:
    try:
        data = json.loads(raw_json)
    except ValueError as error:
        raise RequestError("Invalid JSON request.") from error
    if not isinstance(data, dict):
        raise RequestError("Request must be a JSON object.")
    tool = data.get("tool")
    if not isinstance(tool, str) or tool not in VALID_TOOLS:
        raise RequestError("Unsupported code intelligence tool.")
    max_results = data.get("max_results", DEFAULT_MAX_RESULTS)
    if isinstance(max_results, bool) or not isinstance(max_results, int) or not (1 <= max_results <= MAX_RESULTS_LIMIT):
        raise RequestError("max_results must be an integer between 1 and 200.")
    symbol = data.get("symbol", "")
    if symbol is None:
        symbol = ""
    if not isinstance(symbol, str) or "\x00" in symbol or len(symbol) > MAX_SYMBOL_LENGTH:
        raise RequestError("symbol must be a bounded string without NUL bytes.")
    symbol = symbol.strip()
    allow_empty_path = tool in {"code_find_references", "code_impact"}
    rel_path = validate_rel_path(data.get("path", ""), allow_empty=allow_empty_path)
    if tool == "code_find_references" and not symbol:
        raise RequestError("code_find_references requires a non-empty symbol.")
    if tool == "code_impact" and not symbol and not rel_path:
        raise RequestError("code_impact requires a symbol or path.")
    return {
        "tool": tool,
        "path": rel_path,
        "symbol": symbol,
        "max_results": max_results,
    }


def dispatch(root: str, req: dict[str, Any]) -> dict[str, Any]:
    registry = ProviderRegistry(root)
    tool = req["tool"]
    rel_path = req["path"]
    symbol = req["symbol"]
    max_results = req["max_results"]
    abs_path, canonical_rel = resolve_target(root, rel_path)
    if tool == "code_outline":
        if not os.path.isfile(abs_path):
            raise RequestError("path does not refer to a regular file.")
        return registry.outline(canonical_rel, abs_path, max_results)
    if tool == "code_find_references":
        return registry.find_references(abs_path, symbol, max_results)
    if tool == "code_diagnostics":
        if not os.path.isfile(abs_path):
            raise RequestError("path does not refer to a regular file.")
        return registry.diagnostics(canonical_rel, abs_path, max_results)
    return registry.impact(canonical_rel, abs_path if rel_path else None, symbol, max_results)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Zero-daemon read-only code intelligence helper.")
    parser.add_argument("--request", required=True, help="JSON request payload.")
    parser.add_argument("--root", default=DEFAULT_ROOT, help="Workspace root override for isolated tests.")
    args = parser.parse_args(argv)
    try:
        root = os.path.realpath(args.root)
        if not os.path.isdir(root):
            raise RequestError("Workspace root does not exist.")
        req = parse_request(args.request)
        result = dispatch(root, req)
    except RequestError as error:
        sys.stderr.write(json.dumps({"error": str(error)}, separators=(",", ":")) + "\n")
        return 2
    sys.stdout.write(serialize_bounded(result) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
