"""Desktop runner helper; the authenticated supervisor owns VNC transport."""
from __future__ import annotations

import base64
import ctypes
import fcntl
import importlib.util
import io
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

WIDTH, HEIGHT = 1280, 800
DISPLAY = ":99"
STATE = Path("/tmp/taskonaut-native-desktop")
ENV = {**os.environ, "DISPLAY": DISPLAY, "DBUS_SESSION_BUS_ADDRESS": "unix:path=/tmp/taskonaut-dbus",
       "XDG_RUNTIME_DIR": "/tmp/taskonaut-xdg", "NO_AT_BRIDGE": "0", "GTK_A11Y": "always"}
KEYS = {
    "Enter": "Return", "Tab": "Tab", "Escape": "Escape", "Backspace": "BackSpace",
    "Delete": "Delete", "ArrowUp": "Up", "ArrowDown": "Down", "ArrowLeft": "Left",
    "ArrowRight": "Right", "Home": "Home", "End": "End", "PageUp": "Prior",
    "PageDown": "Next", " ": "space",
    "+": "plus", "-": "minus", "=": "equal", "/": "slash", "?": "question",
    ",": "comma", ".": "period", "[": "bracketleft", "]": "bracketright",
    **{f"F{index}": f"F{index}" for index in range(1, 13)},
}


def display_alive():
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.settimeout(.2)
            probe.connect("/tmp/.X11-unix/X99")
        return True
    except OSError:
        return False


def launch(*command):
    return subprocess.Popen(command, env=ENV, start_new_session=True, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def remaining(deadline, limit):
    duration = min(limit, deadline - time.time())
    if duration <= 0:
        raise TimeoutError("This desktop action expired before dispatch.")
    return duration


def terminal():
    return launch("xterm", "-geometry", "110x30+60+60", "-bg", "#0b1627", "-fg", "#e7effa",
                  "-fa", "DejaVu Sans Mono", "-fs", "12", "-title", "Taskonaut workspace",
                  "-e", "bash", "-lc", "cd /workspace && exec bash")


def release_vnc_input():
    """Synchronous x11vnc gone hook, only for the exclusive initialized client.

    -accept rejects overlap before x11vnc installs the rejected client's gone
    hook. -nothreads makes this finish before another client can send input.
    Handshake probes never injected input and must not clear another tool's keys.
    Do not call this from the broker: its delayed finalizer can outlive a newer
    controller. Do not acquire command.lock: startup can be waiting on x11vnc.
    """
    if (os.environ.get("RFB_MODE") != "gone" or os.environ.get("RFB_CLIENT_COUNT") != "0"
            or os.environ.get("RFB_STATE") != "NORMAL"):
        return
    # XTest is already required by x11vnc/xdotool. Use actual X key state so
    # modifiers and ordinary keys are released without an RFB parser or ledger.
    x11, xtest = ctypes.CDLL("libX11.so.6"), ctypes.CDLL("libXtst.so.6")
    x11.XOpenDisplay.argtypes, x11.XOpenDisplay.restype = [ctypes.c_char_p], ctypes.c_void_p
    x11.XQueryKeymap.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    x11.XGetPointerMapping.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int]
    x11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
    x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    for function in (xtest.XTestFakeKeyEvent, xtest.XTestFakeButtonEvent):
        function.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]
    display = x11.XOpenDisplay(DISPLAY.encode())
    if not display:
        raise RuntimeError("The desktop display is unavailable for input release.")
    try:
        keys = (ctypes.c_ubyte * 32)()
        x11.XQueryKeymap(display, keys)
        for code in range(8, 256):
            if keys[code // 8] & (1 << (code % 8)):
                xtest.XTestFakeKeyEvent(display, code, 0, 0)
        # XQueryPointer reports only buttons 1-5. Release every physical button,
        # including side buttons, without moving the pointer or toggling locks.
        mapping = (ctypes.c_ubyte * 256)()
        for button in range(1, x11.XGetPointerMapping(display, mapping, len(mapping)) + 1):
            xtest.XTestFakeButtonEvent(display, button, 0, 0)
        # Flush and wait for X to apply releases before the hook returns.
        x11.XSync(display, 0)
    finally:
        x11.XCloseDisplay(display)


def streaming(deadline):
    # The image supervisor starts separate control and server-side view-only VNC.
    for port in (5900, 5901):
        for _ in range(100):
            remaining(deadline, 1)
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=.2):
                    break
            except OSError:
                time.sleep(.1)
        else:
            raise RuntimeError("The desktop stream did not start.")


def start(deadline):
    packages = {
        "Xvfb": "xvfb", "openbox": "openbox", "xterm": "xterm", "xdotool": "xdotool",
        "chromium": "chromium", "xsetroot": "x11-xserver-utils", "tint2": "tint2", "x11vnc": "x11vnc",
    }
    missing = [package for command, package in packages.items() if not shutil.which(command)]
    if missing:
        raise RuntimeError("The prepared desktop image is missing required packages.")
    if any(importlib.util.find_spec(name) is None for name in ("PIL", "playwright")):
        raise RuntimeError("The prepared desktop image is missing required Python packages.")
    if not display_alive():
        raise RuntimeError("The prepared desktop display is unavailable.")
    for _ in range(100):
        remaining(deadline, 1)
        if browser_runtime.endpoint_alive():
            break
        time.sleep(.1)
    else:
        raise RuntimeError("The shared browser did not start.")
    streaming(deadline)


def screenshot():
    from PIL import ImageGrab
    image = ImageGrab.grab(xdisplay=DISPLAY)
    output = io.BytesIO()
    image.save(output, format="JPEG", quality=72)
    return base64.b64encode(output.getvalue()).decode()


def command(body):
    global browser_runtime
    action = body["action"]
    deadline = float(body.get("deadline", time.time() + 600))
    # Kill delayed/abandoned work before its database operation fence expires.
    def expired(_signal, _frame):
        raise TimeoutError("The desktop action expired.")
    signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, remaining(deadline, 600))
    helper = body.get("browser_helper", str(Path(__file__).with_name("browser_guest.py")))
    spec = importlib.util.spec_from_file_location("taskonaut_browser_guest", helper)
    browser_runtime = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(browser_runtime)
    STATE.mkdir(mode=0o700, exist_ok=True)
    with (STATE / "command.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        # A delayed private exec cannot inject input after its ownership fence
        # expires, even when its HTTP caller has already timed out.
        remaining(deadline, 1)
        if action == "start":
            start(deadline)
        if action == "desktop":
            if not display_alive():
                return {"available": False, "action_executed": False,
                        "message": "The display stopped. Use desktop_action with action=start."}
            driver = body.get("browser_driver", str(Path(__file__).with_name("browser_driver.py")))
            driver_spec = importlib.util.spec_from_file_location("taskonaut_desktop_driver", driver)
            driver_runtime = importlib.util.module_from_spec(driver_spec)
            sys.modules[driver_spec.name] = driver_runtime
            driver_spec.loader.exec_module(driver_runtime)
            helper = Path(body.get("ocu_helper", str(Path(__file__).with_name("ocu_guest.py"))))
            return driver_runtime.call(STATE / "ocu", helper, body["command"], deadline, ENV)
        if action == "browser":
            if not display_alive() or not browser_runtime.endpoint_alive():
                if body["command"]["action"] == "tabs":
                    return {"tabs": [], "truncated": False, "available": False}
                if body["command"]["action"] != "open":
                    raise ValueError("Open the shared browser first.")
                start(deadline)
            driver = body.get("browser_driver", str(Path(__file__).with_name("browser_driver.py")))
            driver_spec = importlib.util.spec_from_file_location("taskonaut_browser_driver", driver)
            driver_runtime = importlib.util.module_from_spec(driver_spec)
            sys.modules[driver_spec.name] = driver_runtime
            driver_spec.loader.exec_module(driver_runtime)
            return driver_runtime.call(
                STATE, Path(helper), body["command"], deadline, ENV,
                diagnostics=bool(body.get("browser_diagnostics")),
            )
        if not display_alive():
            return {"available": False, "width": WIDTH, "height": HEIGHT}
        if action == "open":
            driver = body.get("browser_driver", str(Path(__file__).with_name("browser_driver.py")))
            driver_spec = importlib.util.spec_from_file_location("taskonaut_browser_driver", driver)
            driver_runtime = importlib.util.module_from_spec(driver_spec)
            sys.modules[driver_spec.name] = driver_runtime
            driver_spec.loader.exec_module(driver_runtime)
            driver_runtime.call(STATE, Path(helper), {"action": "open", "url": body.get("url") or "about:blank", "new_tab": True}, deadline, ENV)
        elif action == "terminal":
            terminal()
        elif action == "click":
            # Older distro xdotool builds can wait forever on --sync when the
            # pointer is already at the requested position. X queues move/click
            # in order on this connection; no movement wait is needed.
            subprocess.run(["xdotool", "mousemove", str(body["x"]), str(body["y"]),
                            "click", str(body.get("button", 1))], env=ENV, check=True, timeout=remaining(deadline, 10))
        elif action == "type":
            subprocess.run(["xdotool", "type", "--clearmodifiers", "--delay", "1", "--", body["text"]],
                           env=ENV, check=True, timeout=remaining(deadline, 20))
        elif action == "key":
            value = body["key"]
            key = KEYS.get(value, value if len(value) == 1 and value.isascii() and value.isalnum() else "")
            if not key:
                raise ValueError("Unsupported desktop key.")
            modifiers = [part for part in ("ctrl", "alt", "shift") if body.get(part)]
            subprocess.run(["xdotool", "key", "--clearmodifiers", "+".join([*modifiers, key])],
                           env=ENV, check=True, timeout=remaining(deadline, 10))
        elif action == "scroll":
            subprocess.run(["xdotool", "click", "--repeat", str(body.get("steps", 3)),
                            "4" if body["direction"] == "up" else "5"], env=ENV, check=True, timeout=remaining(deadline, 10))
        elif action not in {"start", "state", "frame"}:
            raise ValueError("Unsupported desktop action.")
        return {"available": True, "width": WIDTH, "height": HEIGHT,
                **({"frame": screenshot()} if action in {"frame", "start"} else {})}


def failure_code(error):
    """Fixed diagnostic categories; never emit guest arguments or exception text."""
    for category, classes in (
        ("timeout", (TimeoutError, subprocess.TimeoutExpired)),
        ("process_exit", (subprocess.CalledProcessError,)),
        ("missing_dependency", (ImportError, FileNotFoundError)),
        ("permission", (PermissionError,)),
        ("invalid", (ValueError, TypeError, KeyError)),
        ("runtime", (RuntimeError,)),
    ):
        if isinstance(error, classes):
            return category
    return "other"


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["--vnc-disconnect"]:
            release_vnc_input()
        else:
            print(json.dumps(command(json.loads(sys.argv[1]))))
    except Exception as error:  # noqa: BLE001 - sanitize page/provider errors at the guest boundary
        print("taskonaut-desktop-failure=" + failure_code(error), file=sys.stderr)
        print(json.dumps({"error": "The desktop action could not be confirmed. Check the screen before trying again."}))
        sys.exit(1)
