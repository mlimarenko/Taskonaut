"""Apply Taskonaut's input fencing to the pinned OCU Linux runtime."""
import os
import runpy
import sys
from pathlib import Path

script = Path(sys.argv[0])
if (len(sys.argv) == 2 and script.name == "runtime.py"
        and script.parent.name.startswith("open-computer-use-linux-")):
    complete = False
    try:
        helper = Path(__file__).resolve().parent.parent / "ocu_guest.py"
        runpy.run_path(str(helper))["linux_runtime"](str(script), sys.argv[1])
        sys.stdout.flush()
        sys.stderr.flush()
        complete = True
    finally:
        # A failed adapter must not fall through to unfenced OCU input.
        if not complete:
            os._exit(1)
    os._exit(0)
