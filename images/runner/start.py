"""Verify the runner image and start its authenticated supervisor."""

import argparse
import json
import os
import runpy
import sys
from pathlib import Path


def admit(mode):
    sys.path.insert(0, "/opt/taskonaut/python")
    from taskonaut.runner_preparation import require_slot_capability, validate
    from taskonaut.runner_service import (
        RunnerAuthority,
        configured_input,
        require_journal,
    )

    if os.geteuid() != 0:
        raise PermissionError("Runner supervisor requires container UID 0")
    identity, slot = configured_input()
    selected = slot if slot is not None else identity
    if slot is not None:
        require_slot_capability()
        validate(slot, Path("/workspace"), Path("/home/taskonaut"), Path("/var/lib/taskonaut-runtime"),
                 Path("/downloads"), mode=mode)
    elif mode in {"desktop", "unified"}:
        raise ValueError("Desktop requires prepared storage and explicit assignment")
    if selected is None:
        raise ValueError("Runner input missing")
    RunnerAuthority.load(Path("/etc/taskonaut/runner-authority.json"))
    require_journal(Path("/var/lib/taskonaut-runtime"), selected.storage_id)
    metadata = json.loads(Path("/opt/taskonaut/build-metadata.json").read_text())
    if any(getattr(selected, key) != metadata[key] for key in ("source_sha", "helpers_sha256")):
        raise SystemExit("Runner source/helper identity mismatch")


def verify_metadata():
    metadata = runpy.run_path("/opt/taskonaut/metadata.py")["metadata"]()
    if json.loads(Path("/opt/taskonaut/build-metadata.json").read_text()) != metadata:
        raise SystemExit("Runner source/helper metadata mismatch")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", required=True, choices=("shell", "desktop", "unified"))
    mode = parser.parse_args().mode
    verify_metadata()
    admit(mode)
    os.execv(sys.executable, [sys.executable, "-I", "-c",
             ('import sys; sys.path.insert(0, "/opt/taskonaut/python"); '
              "from taskonaut.runner_service import main; main()"), "--mode", mode])


if __name__ == "__main__":
    main()
