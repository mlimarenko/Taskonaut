"""Ship canonical product services and recovery formats in source and wheel builds."""

import shutil
import subprocess
from pathlib import Path
from typing import Any

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


class CustomBuildHook(BuildHookInterface):
    def initialize(self, version: str, build_data: dict[str, Any]) -> None:
        root = Path(self.root)
        repository = root.parent
        if (repository / "package-lock.json").is_file():
            npm = shutil.which("npm")
            if npm is None:
                raise RuntimeError("Building Taskonaut from the repository requires Node.js 26 and npm 12.")
            subprocess.run([npm, "ci"], cwd=repository, check=True)
            subprocess.run([npm, "run", "build"], cwd=repository, check=True)
        assets = root / "src" / "taskonaut" / "static"
        if not (assets / "index.html").is_file():
            raise FileNotFoundError(
                "The native UI is missing. Build from the repository with Node.js and npm, "
                "or use a Taskonaut source distribution containing the compiled UI."
            )
        asset_destination = "taskonaut/static" if self.target_name == "wheel" else "src/taskonaut/static"
        build_data["force_include"][str(assets)] = asset_destination
        legal = root / "_build_resources" / "legal"
        legal_destination = "taskonaut/resources/legal" if self.target_name == "wheel" else "_build_resources/legal"
        if legal.is_dir():
            for name in ("Harness-LICENSE", "Harness-NOTICE", "Upstream-server-LICENSE", "UPSTREAM.toml", "shadcn-LICENSE", "sandbox-proto-LICENSE"):
                if not (legal / name).is_file() or not (legal / name).read_bytes().strip():
                    raise FileNotFoundError(f"Missing original legal input: {name}")
            build_data["force_include"][str(legal)] = legal_destination
        else:
            notices = {
                repository.parent / "LICENSE": "Harness-LICENSE",
                repository.parent / "NOTICE": "Harness-NOTICE",
                repository / "LICENSE": "Upstream-server-LICENSE",
                repository / "UPSTREAM.toml": "UPSTREAM.toml",
                repository / "frontend/components/ui/LICENSE": "shadcn-LICENSE",
                repository / "app/sandboxes/proto/LICENSE": "sandbox-proto-LICENSE",
            }
            for path, name in notices.items():
                if not path.is_file() or path.is_symlink():
                    raise FileNotFoundError(f"Missing original legal input: {name}")
                build_data["force_include"][str(path)] = legal_destination + "/" + name
        if not (assets / "THIRD-PARTY-LICENSES.json").is_file():
            raise FileNotFoundError("The emitted UI dependency notices are missing; run npm run build in server/.")
        # Both product integration and local development ship in one installation.
        shared = root / "_build_resources" / "app"
        if not shared.is_dir():
            shared = root.parent / "app"
        if not (shared / "config.py").is_file():
            raise FileNotFoundError("The canonical product package is missing from the build inputs.")
        prefix = "app" if self.target_name == "wheel" else "_build_resources/app"
        for path in sorted(shared.rglob("*")):
            if path.is_file() and path.suffix in {".py", ".json"} and "__pycache__" not in path.parts:
                build_data["force_include"][str(path)] = prefix + "/" + path.relative_to(shared).as_posix()
