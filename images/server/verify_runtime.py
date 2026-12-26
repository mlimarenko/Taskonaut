"""Inspect the installed Taskonaut runtime; container startup is checked by docker_smoke.py."""

import json
import os
import shutil
import subprocess
import sys
from importlib import metadata
from importlib.resources import files
from pathlib import Path


def verify_package_resources() -> dict[str, object]:
    from taskonaut.product_deployment import check_runtime_dependencies

    versions = check_runtime_dependencies()
    package = files("taskonaut")
    legal = package.joinpath("resources/legal")
    for name in (
        "Harness-LICENSE",
        "Harness-NOTICE",
        "Upstream-server-LICENSE",
        "UPSTREAM.toml",
        "shadcn-LICENSE",
        "sandbox-proto-LICENSE",
    ):
        if not legal.joinpath(name).read_bytes().strip():
            raise RuntimeError(f"Installed legal resource is empty: {name}")
    notices = json.loads(package.joinpath("static/THIRD-PARTY-LICENSES.json").read_text())
    if not notices:
        raise RuntimeError("The emitted UI notices are empty.")
    for name in ("static/index.html", "resources/instructions.md", "resources/desktop.py"):
        if not package.joinpath(name).read_bytes():
            raise RuntimeError(f"Installed runtime resource is empty: {name}")
    return {"versions": versions, "legal_resources": 6, "ui_notices": "present"}


def main() -> None:
    if sys.version_info[:3] != (3, 15, 3):
        raise RuntimeError("Server image requires CPython 3.15.3.")
    if os.getuid() != 10001:
        raise RuntimeError("Run the probe through docker_start.py as the workspace user.")
    if shutil.which("uv"):
        raise RuntimeError("Server image retains build-only uv.")
    for path in ("/app/agent", "/app/server/.env", "/opt/harness/agent"):
        if Path(path).exists() or Path(path).is_symlink():
            raise RuntimeError("Server image includes an installation overlay.")
    direct = metadata.distribution("taskonaut-pydantic").read_text("direct_url.json")
    if direct and json.loads(direct).get("dir_info", {}).get("editable"):
        raise RuntimeError("The server package must be installed noneditable.")
    observation = verify_package_resources()
    system_build_tools = subprocess.run(
        [
            "/usr/local/bin/python3",
            "-I",
            "-c",
            "import importlib.util, json; "
            "print(json.dumps({name: importlib.util.find_spec(name) is not None "
            "for name in ('pip', 'ensurepip')}))",
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    )
    build_tool_modules = json.loads(system_build_tools.stdout)
    if any(build_tool_modules.values()) or any(shutil.which(name) for name in ("pip", "pip3")):
        raise RuntimeError("Server image retains build-only pip or ensurepip.")
    observation["system_python_build_tools"] = build_tool_modules
    brotli = subprocess.run(
        ["/usr/bin/dpkg-query", "-W", "-f=${Version}", "libbrotli1"],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    )
    observation["system_packages"] = {"libbrotli1": brotli.stdout.strip()}
    subprocess.run(["taskonaut", "--help"], check=True, capture_output=True, timeout=30)
    print(json.dumps(observation, sort_keys=True))
    print("TERMINAL PASS: installed server dependencies, legal texts, UI resources and CLI")


if __name__ == "__main__":
    main()
