"""Structured operations on the desktop's Chromium. Imported only in the guest.

CDP is private loopback plumbing. Callers supply operations, never JavaScript,
CDP methods, debugger URLs, shell fragments, or filesystem paths.
"""

import ipaddress
import json
import os
import re
import subprocess
import time
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import urlopen
from uuid import uuid4

CDP = "http://127.0.0.1:9222"
STATEFUL_ACTIONS = frozenset({"click", "fill", "type", "key", "scroll"})
CAPTURE_KEEP = 32
IDENTITY = re.compile(r"[0-9a-f]{64}")
FOCUS_ROLES = frozenset({
    "button", "link", "textbox", "checkbox", "radio", "combobox", "tab", "menuitem",
})
KEYBOARD_KEYS = frozenset({
    "Tab",
    "Shift+Tab",
    "Enter",
    "Space",
    "Escape",
    "ArrowUp",
    "ArrowDown",
    "ArrowLeft",
    "ArrowRight",
    "Home",
    "End",
})
ARIA_NODE_LINE = re.compile(r'^- ([a-z]+)(?:\s+"((?:\\.|[^"\\])*)")?')
OBSERVATION_SCRIPT = """() => {
    const element = document.scrollingElement || document.documentElement;
    return {
        viewport: {width: window.innerWidth, height: window.innerHeight},
        horizontal_overflow: Math.max(0, element.scrollWidth - element.clientWidth),
    };
}"""


def origin_key(url):
    """Standalone canonical origin; this helper runs without the server package."""
    if not isinstance(url, str) or not url:
        return None
    try:
        parsed = urlsplit(url)
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower().rstrip(".")
    if parsed.scheme not in {"http", "https"} or not host or parsed.username or parsed.password:
        return None
    if ":" in host:
        host = f"[{host}]"
    return f"{parsed.scheme.lower()}|{host}|{port}"


def require_action(action, policy):
    """Refuse a command outside the prepared structured action set."""
    if policy is None:
        return
    expires = policy.get("expires_at")
    if isinstance(expires, (int, float)) and time.time() >= expires:
        raise ValueError("The prepared browser policy expired.")
    permitted = policy.get("permitted_actions")
    if not isinstance(permitted, list) or action not in permitted:
        raise ValueError("This browser command is outside the task's prepared policy.")


def is_loopback_url(url):
    """True when URL targets localhost or any loopback IP literal."""
    if not isinstance(url, str) or not url:
        return False
    try:
        host = (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    if not host:
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def require_origin(action, url, policy):
    """Refuse page-content input off prepared sites and loopback open outside them."""
    if policy is None:
        return
    if action == "open":
        if is_loopback_url(url):
            allowed = policy.get("allowed_origins")
            origin = origin_key(url)
            if not isinstance(allowed, list) or origin is None or origin not in allowed:
                raise ValueError("Loopback navigation is outside the task's prepared sites.")
        return
    if action not in STATEFUL_ACTIONS:
        return
    allowed = policy.get("allowed_origins")
    origin = origin_key(url)
    if not isinstance(allowed, list) or origin is None or origin not in allowed:
        raise ValueError("This page is outside the task's prepared sites.")


# The viewport is pinned only for the task's own navigation and page input;
# passive observation (tabs/inspect/screenshot/select) never resizes the
# shared human page.
VIEWPORT_ACTIONS = frozenset({
    "open", "close", "back", "forward", "reload",
    "click", "fill", "type", "key", "scroll",
})


async def apply_viewport(page, policy, action):
    """Pin the owner-authored viewport on the task's page for its own actions."""
    if action not in VIEWPORT_ACTIONS:
        return
    viewport = (policy or {}).get("viewport")
    if not isinstance(viewport, (list, tuple)) or len(viewport) != 2:
        return
    try:
        width, height = int(viewport[0]), int(viewport[1])
    except (TypeError, ValueError):
        return
    if 320 <= width <= 3840 and 320 <= height <= 2160:
        await page.set_viewport_size({"width": width, "height": height})


def task_root(policy, name):
    """Return one validated task-owned root; never a shared or neighbour path."""
    value = policy.get(name) if policy else None
    if not isinstance(value, str) or not value.startswith("/") or ".." in Path(value).parts:
        raise ValueError("The task browser area is unavailable.")
    identity = policy.get("identity", "")
    if not isinstance(identity, str) or not IDENTITY.fullmatch(identity) or identity not in value.split("/"):
        raise ValueError("The task browser area is unavailable.")
    if policy.get("acl_mode", "0700") != "0700":
        raise ValueError("The task browser area has an unsupported ACL.")
    directory = Path(value)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    return directory


def prune_captures(directory, keep=CAPTURE_KEEP):
    """Remove only this task's old PNG captures, newest first; never follow links."""
    files = []
    for entry in directory.iterdir():
        try:
            info = entry.lstat()
        except OSError:
            continue
        if entry.suffix == ".png" and entry.is_file() and not entry.is_symlink():
            files.append((info.st_mtime, entry))
    for _, entry in sorted(files, reverse=True)[keep:]:
        try:
            entry.unlink()
        except OSError:
            pass


async def route_downloads(browser, policy):
    """Keep browser downloads inside this task's prepared area."""
    directory = task_root(policy, "download_root")
    session = await browser.new_browser_cdp_session()
    try:
        await session.send("Browser.setDownloadBehavior", {
            "behavior": "allow", "downloadPath": str(directory), "eventsEnabled": False,
        })
    finally:
        await session.detach()


def endpoint_alive():
    try:
        with urlopen(f"{CDP}/json/version", timeout=1) as response:
            return bool(json.load(response).get("webSocketDebuggerUrl"))
    except (OSError, ValueError):
        return False


async def connect(playwright, deadline):
    # Leave Chromium's download/focus/emulation defaults with its human owner.
    return await playwright.chromium.connect_over_cdp(
        CDP, no_defaults=True, timeout=max(1, min(10000, (deadline - time.time()) * 1000)),
    )


async def tab_id(context, page):
    session = await context.new_cdp_session(page)
    try:
        return (await session.send("Target.getTargetInfo"))["targetInfo"]["targetId"]
    finally:
        await session.detach()


async def page_map(context):
    return {await tab_id(context, page): page for page in context.pages if not page.is_closed()}


async def page_title(page):
    # page.title() waits for Playwright's isolated utility world. A BFCache
    # document restored from a previous short CDP attachment may not have that
    # attachment's world, although navigation and the main world are ready.
    value = await page.evaluate("document.title")
    return value[:300] if isinstance(value, str) else ""


def parse_focus_target(value):
    """Validate an exact role/accessibility-name target for inspect."""
    if not isinstance(value, dict) or set(value) != {"role", "name"}:
        raise ValueError("focus_target must contain exactly role and name.")
    role, name = value["role"], value["name"]
    if not isinstance(role, str) or role not in FOCUS_ROLES:
        raise ValueError("focus_target role is not supported.")
    if not isinstance(name, str) or not name.strip() or len(name) > 300:
        raise ValueError("focus_target name must be a non-empty accessible name.")
    return role, name


def parse_keyboard_sequence(value):
    """Validate a bounded list of allowlisted keyboard steps for inspect."""
    if not isinstance(value, list) or not (1 <= len(value) <= 16):
        raise ValueError("keyboard_sequence must contain 1 to 16 steps.")
    allowed_fields = {"key", "role", "expected", "expected_pattern", "require_in_view"}
    parsed = []
    for item in value:
        if not isinstance(item, dict) or not set(item).issubset(allowed_fields) or "key" not in item:
            raise ValueError("Each keyboard_sequence step must specify an allowlisted key.")
        key = item["key"]
        if not isinstance(key, str) or key not in KEYBOARD_KEYS:
            raise ValueError("keyboard_sequence key is not allowlisted.")
        require_in_view = item.get("require_in_view", False)
        if type(require_in_view) is not bool:
            raise ValueError("keyboard_sequence require_in_view must be a boolean.")
        parsed.append({"key": key, "require_in_view": require_in_view})
    return parsed


def parse_aria_node(snapshot):
    """Extract the root role and accessible name from a single-element aria snapshot."""
    if not isinstance(snapshot, str) or not snapshot.strip():
        return None, ""
    first_line = snapshot.splitlines()[0].strip()
    match = ARIA_NODE_LINE.match(first_line)
    if not match:
        return None, ""
    role = match.group(1)
    raw_name = match.group(2)
    if raw_name is None:
        return role, ""
    try:
        name = json.loads(f'"{raw_name}"')
    except ValueError:
        name = raw_name
    return role, name[:300] if isinstance(name, str) else ""


def require_same_url(page, url):
    if page.url != url:
        raise ValueError("The inspected page navigated during observation. Inspect it again.")


async def measure_observation(page):
    raw = await page.evaluate(OBSERVATION_SCRIPT)
    try:
        viewport = raw["viewport"]
        width, height = viewport["width"], viewport["height"]
        overflow = raw["horizontal_overflow"]
    except (KeyError, TypeError) as error:
        raise ValueError("The page observation could not be measured.") from error
    if any(type(item) is not int for item in (width, height, overflow)) or min(width, height) <= 0 or overflow < 0:
        raise ValueError("The page observation could not be measured.")
    return {
        "viewport": {"width": width, "height": height},
        "horizontal_overflow": overflow,
    }


async def observe_focus(page, target, geometry=False):
    role, name = target
    locator = page.get_by_role(role, name=name, exact=True)
    if await locator.count() != 1 or not await locator.is_visible():
        return False, False
    if not geometry:
        return await locator.evaluate("element => element.ownerDocument.hasFocus() && element.matches(':focus')") is True, None
    handle = await locator.element_handle()
    if handle is None:
        return False, False
    try:
        focused = await handle.evaluate("element => element.ownerDocument.hasFocus() && element.matches(':focus')") is True
        return focused, focused and await observe_focus_geometry(handle)
    finally:
        await handle.dispose()


async def observe_focus_geometry(handle):
    return await handle.evaluate("""element => {
        const doc = element.ownerDocument, win = doc.defaultView;
        if (!win || !doc.hasFocus() || !element.matches(':focus') ||
            element.getRootNode() !== doc || !win.visualViewport) return false;
        const style = win.getComputedStyle(element);
        const width = parseFloat(style.outlineWidth), offset = parseFloat(style.outlineOffset);
        // The bounding rectangle contains rounded outlines; other indicators are not proof.
        if (!Number.isFinite(width) || width <= 0 || !Number.isFinite(offset) || offset < 0 ||
            !['solid', 'dashed', 'dotted', 'double'].includes(style.outlineStyle) ||
            !/^rgb\\(\\s*\\d+\\s*,\\s*\\d+\\s*,\\s*\\d+\\s*\\)$/.test(style.outlineColor)) return false;
        const rect = element.getBoundingClientRect(), outset = width + offset;
        const box = {left: rect.left - outset, top: rect.top - outset,
                     right: rect.right + outset, bottom: rect.bottom + outset};
        if (![rect.left, rect.top, rect.right, rect.bottom, rect.width, rect.height,
              ...Object.values(box)].every(Number.isFinite) || rect.width <= 0 || rect.height <= 0) return false;
        const vv = win.visualViewport;
        if (![vv.offsetLeft, vv.offsetTop, vv.width, vv.height].every(Number.isFinite) ||
            vv.width <= 0 || vv.height <= 0 ||
            box.left < Math.max(0, vv.offsetLeft) || box.top < Math.max(0, vv.offsetTop) ||
            box.right > Math.min(doc.documentElement.clientWidth, vv.offsetLeft + vv.width) ||
            box.bottom > Math.min(doc.documentElement.clientHeight, vv.offsetTop + vv.height)) return false;
        for (let node = element; node; node = node.parentElement) {
            const s = win.getComputedStyle(node);
            if (s.transform !== 'none' || s.perspective !== 'none' || s.clipPath !== 'none' ||
                s.maskImage !== 'none' || s.filter !== 'none' || s.opacity !== '1' ||
                s.translate !== 'none' || s.rotate !== 'none' || s.scale !== 'none' ||
                s.zoom !== '1' || s.contentVisibility !== 'visible' ||
                /\\b(paint|strict|content)\\b/.test(s.contain) ||
                s.visibility !== 'visible' || s.clip !== 'auto') return false;
            if (node === element) continue;
            if ((s.overflowX !== 'visible' || s.overflowY !== 'visible') &&
                ['borderTopLeftRadius', 'borderTopRightRadius', 'borderBottomLeftRadius',
                 'borderBottomRightRadius'].some(key => parseFloat(s[key]) !== 0)) return false;
            const r = node.getBoundingClientRect();
            const left = r.left + node.clientLeft, top = r.top + node.clientTop;
            const right = left + node.clientWidth, bottom = top + node.clientHeight;
            if (![left, top, right, bottom].every(Number.isFinite)) return false;
            if (s.overflowX !== 'visible' && (box.left < left || box.right > right)) return false;
            if (s.overflowY !== 'visible' && (box.top < top || box.bottom > bottom)) return false;
        }
        return true;
    }""") is True


async def observe_active_focus(page):
    """Read the currently focused element's role, accessible name, and in-view geometry."""
    locator = page.locator(":focus")
    if await locator.count() != 1:
        return {"focused": False, "role": None, "name": "", "focus_geometry_in_view": False}
    handle = await locator.element_handle()
    if handle is None:
        return {"focused": False, "role": None, "name": "", "focus_geometry_in_view": False}
    try:
        focused = await handle.evaluate(
            "element => element.ownerDocument.hasFocus() && element.matches(':focus')"
        ) is True
        if not focused:
            return {"focused": False, "role": None, "name": "", "focus_geometry_in_view": False}
        in_view = await observe_focus_geometry(handle)
    finally:
        await handle.dispose()
    try:
        snapshot = await locator.aria_snapshot(timeout=2000)
    except Exception:  # noqa: BLE001 - detached or transient focus fails closed with empty role/name
        snapshot = ""
    role, name = parse_aria_node(snapshot)
    return {
        "focused": True,
        "role": role,
        "name": name,
        "focus_geometry_in_view": in_view,
    }


async def observe_keyboard_sequence(page, steps, policy=None):
    """Press each allowlisted key and record the resulting focused element mechanically."""
    results = []
    for step in steps:
        require_origin("key", page.url, policy)
        await page.keyboard.press(step["key"])
        # A press can navigate or open a blank page; refuse further input
        # once the page has left the prepared sites.
        require_origin("key", page.url, policy)
        observed = await observe_active_focus(page)
        results.append({"key": step["key"], **observed})
    return results


async def inspect_observation(page, focus_target=None, focus_geometry=False, keyboard_sequence=None, policy=None):
    inspected_url = page.url
    snapshot = await page.locator("body").aria_snapshot(timeout=5000)
    require_same_url(page, inspected_url)
    title = await page_title(page)
    require_same_url(page, inspected_url)
    observation = await measure_observation(page)
    require_same_url(page, inspected_url)
    focused = None
    geometry = None
    if focus_target is not None:
        focused, geometry = await observe_focus(page, focus_target, focus_geometry)
        require_same_url(page, inspected_url)
    values = {
        "title": title, "url": inspected_url[:2048], "url_truncated": len(inspected_url) > 2048,
        "snapshot": snapshot[:16000], "snapshot_truncated": len(snapshot) > 16000,
        "coordinate_space": "page viewport CSS pixels; no browser chrome",
        **observation,
    }
    if focus_target is not None:
        values["focused"] = focused
    if focus_geometry:
        values["focus_geometry_in_view"] = geometry
    if keyboard_sequence is not None:
        values["keyboard_results"] = await observe_keyboard_sequence(page, keyboard_sequence, policy=policy)
        # A key press may navigate; report the final address so host
        # validation checks where the sequence actually landed.
        final_url = page.url
        values["url"] = final_url[:2048]
        values["url_truncated"] = len(final_url) > 2048
    return values


async def tabs(pages, trace=None):
    values = []
    for identity, page in list(pages.items())[:32]:
        if page.is_closed():
            continue
        if trace:
            trace("tab_title")
        title = await page_title(page)
        if trace:
            trace("tab_visibility")
        active = await page.evaluate("document.visibilityState === 'visible'")
        values.append({
            "id": identity, "title": title, "url": page.url[:2048],
            # Visibility reflects a person's native-tab selection too.
            "active": active,
        })
    return {"tabs": values, "truncated": len(pages) > 32}


async def move_cursor(page, x, y, env, deadline):
    """Move the real X pointer to the actual action, including browser chrome."""
    import asyncio

    geometry = await page.evaluate("""() => ({
        x: screenX + Math.max(0, (outerWidth - innerWidth) / 2),
        y: screenY + Math.max(0, outerHeight - innerHeight)
    })""")
    await asyncio.to_thread(
        subprocess.run,
        ["xdotool", "mousemove", str(round(geometry["x"] + x)), str(round(geometry["y"] + y))],
        env=env, check=True, timeout=max(.1, min(5, deadline - time.time())),
    )


def operate(body, deadline, env, *, diagnostics=False):
    """One-shot compatibility entrypoint; the production worker reuses its attachment."""
    import asyncio

    return asyncio.run(operate_async(body, deadline, env, diagnostics=diagnostics))


async def operate_async(body, deadline, env, *, diagnostics=False, connection=None):
    from playwright.async_api import async_playwright

    action = body["action"]
    operation = uuid4().hex if diagnostics else ""
    policy = body.get("policy")
    def trace(phase):
        if not diagnostics:
            return
        # DEBUG-only, bounded, guest-local operational evidence. Never record
        # URLs, selectors, page contents, pasted text, cookies or credentials.
        try:
            identity = policy.get("identity") if isinstance(policy, dict) else ""
            name = identity if isinstance(identity, str) and IDENTITY.fullmatch(identity) else "shared"
            path = Path("/tmp/taskonaut-native-desktop/browser-phases") / f"{name}.jsonl"
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if path.exists() and path.stat().st_size > 64 * 1024:
                path.write_text("")
            with path.open("a") as handle:
                handle.write(json.dumps({
                    "operation": operation, "action": action, "phase": phase, "time": time.time(),
                }) + "\n")
            os.chmod(path, 0o600)
        except OSError:
            pass
    if connection is not None:
        trace("reuse")
        return await perform(connection, body, deadline, env, trace)
    trace("driver_start")
    async with async_playwright() as playwright:
        trace("connect")
        browser = await connect(playwright, deadline)
        trace("connected")
        try:
            return await perform(browser, body, deadline, env, trace)
        except BaseException as error:
            trace("failed:" + type(error).__name__)
            raise
        finally:
            # For connect_over_cdp this disconnects the client; Chromium and its
            # persistent profile/tabs outlive this short workspace execution.
            trace("disconnect")
            await browser.close()
            trace("disconnected")


async def perform(browser, body, deadline, env, trace):
    """One structured command on an attached browser; the caller owns the connection."""
    action = body["action"]
    policy = body.get("policy")
    require_action(action, policy)
    focus_target = None
    if action == "inspect" and "focus_target" in body:
        focus_target = parse_focus_target(body["focus_target"])
    focus_geometry = body.get("focus_geometry", False)
    if type(focus_geometry) is not bool or (focus_geometry and (action != "inspect" or focus_target is None)):
        raise ValueError("Focus geometry requires an inspect focus target.")
    keyboard_steps = None
    if "keyboard_sequence" in body:
        if action != "inspect":
            raise ValueError("keyboard_sequence is only supported for inspect.")
        keyboard_steps = parse_keyboard_sequence(body["keyboard_sequence"])
        # Keyboard input is stateful: even though the carrier action is
        # "inspect", the prepared policy must permit "key". Fail closed
        # before any browser access when it does not.
        require_action("key", policy)
    if policy is not None:
        await route_downloads(browser, policy)
    context = browser.contexts[0]
    context.set_default_timeout(max(1, min(10000, (deadline - time.time()) * 1000)))
    context.set_default_navigation_timeout(max(1, min(15000, (deadline - time.time()) * 1000)))
    trace("enumerate")
    pages = await page_map(context)
    if action == "tabs":
        trace("tab_metadata")
        return await tabs(pages, trace)
    identity = body.get("tab_id", "")
    if identity and identity not in pages and not (action == "open" and body.get("new_tab", True)):
        raise ValueError("This browser tab closed. Inspect the tab list before continuing.")
    page = pages.get(identity)
    if page is None and pages:
        page = next(iter(pages.values()))
        for candidate in pages.values():
            if await candidate.evaluate("document.visibilityState === 'visible'"):
                page = candidate
                break
    if action == "open" and (body.get("new_tab", True) or page is None):
        if len(pages) >= 32:
            raise ValueError("Close a browser tab before opening another (32 tab limit).")
        page = await context.new_page()
    if page is None:
        raise ValueError("Open a browser tab first.")
    await apply_viewport(page, policy, action)
    identity = await tab_id(context, page)
    require_origin(action, page.url, policy)
    if action == "open":
        require_origin("open", body.get("url") or "about:blank", policy)
    if keyboard_steps is not None:
        require_origin("key", page.url, policy)
    if action not in {"inspect", "screenshot"} or keyboard_steps is not None:
        trace("focus")
        await page.bring_to_front()
        trace("focused")
    trace("action")
    navigation_error = None
    if action == "open":
        from playwright.async_api import Error
        try:
            await page.goto(body.get("url") or "about:blank", wait_until="domcontentloaded")
        except Error as error:
            # A returned network error is a known failed navigation, not a
            # missing receipt. It does not imply that earlier redirects had no
            # effects. Preserve timeouts/resets as unknown and never replay here.
            known = {
                "ERR_CONNECTION_REFUSED": "The destination refused the connection. Check that its server is running.",
                "ERR_NAME_NOT_RESOLVED": "The destination hostname could not be resolved.",
                "ERR_ADDRESS_UNREACHABLE": "The destination address could not be reached.",
                "ERR_INTERNET_DISCONNECTED": "The browser has no network connection.",
            }
            code = next((code for code in known if str(error).startswith(f"Page.goto: net::{code} at ")), None)
            if code is None:
                raise
            navigation_error = {"code": code, "message": known[code]}
    elif action in {"back", "forward"}:
        # History can restore a cached document without a fresh DOM
        # readiness event. A committed traversal is sufficient for the
        # browser toolbar; never retry the traversal after a timeout.
        await getattr(page, {"back": "go_back", "forward": "go_forward"}[action])(wait_until="commit")
    elif action == "reload":
        await page.reload(wait_until="domcontentloaded")
    elif action == "close":
        # Keep the embedded browser available when its final page closes.
        # This is a real blank Chromium tab, not another rendering surface.
        if len(pages) == 1:
            await context.new_page()
        await page.close()
        return await tabs(await page_map(context), trace)
    elif action in {"click", "fill"}:
        if body.get("selector"):
            target = page.locator(body["selector"])
        elif body.get("role"):
            target = page.get_by_role(body["role"], name=body.get("name", ""), exact=True)
        elif body.get("label"):
            target = page.get_by_label(body["label"], exact=True)
        else:
            target = None
        if target is not None:
            # Strict locators refuse ambiguous matches. Never silently
            # pick the first account/button in a page.
            await target.scroll_into_view_if_needed()
            box = await target.bounding_box()
            if box is None:
                raise ValueError("The target is not visible.")
            await move_cursor(page, box["x"] + box["width"] / 2, box["y"] + box["height"] / 2, env, deadline)
            if action == "fill":
                await target.fill(body.get("text", ""))
            else:
                await target.click()
        elif action == "click":
            x, y = body["x"], body["y"]
            size = await page.evaluate("({width: innerWidth, height: innerHeight})")
            if not 0 <= x < size["width"] or not 0 <= y < size["height"]:
                raise ValueError("Click coordinates are outside the page viewport.")
            await move_cursor(page, x, y, env, deadline)
            await page.mouse.click(x, y)
        else:
            raise ValueError("Fill requires an observed selector, label, or role/name.")
    elif action == "type":
        await page.keyboard.insert_text(body["text"])
    elif action == "key":
        await page.keyboard.press(body["key"])
    elif action == "scroll":
        await page.mouse.wheel(body.get("dx", 0), body.get("dy", 0))
    elif action == "screenshot":
        directory = task_root(policy, "capture_root") if policy is not None else Path("/workspace/.taskonaut/browser-captures")
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        prune_captures(directory)
        path = directory / f"{uuid4().hex}.png"
        # Current viewport only, never an unbounded full-page capture.
        await page.screenshot(path=str(path), full_page=False, timeout=10000)
        return {"tab_id": identity, "title": await page_title(page), "path": str(path)}
    elif action not in {"inspect", "select"}:
        raise ValueError("Unsupported browser action.")
    trace("observe")
    result = {**(await tabs(await page_map(context), trace)), "tab_id": identity}
    if navigation_error:
        result["navigation_error"] = navigation_error
    if action == "inspect":
        result.update(await inspect_observation(
            page, focus_target, focus_geometry, keyboard_sequence=keyboard_steps, policy=policy,
        ))
    trace("result_ready")
    return result


async def worker() -> None:
    """Keep the attachment warm; the separate supervisor owns all teardown."""
    import asyncio
    import os
    import sys

    from playwright.async_api import Error, async_playwright

    playwright = await async_playwright().start()
    browser = None
    reader = asyncio.StreamReader(limit=2 * 1024 * 1024)
    await asyncio.get_running_loop().connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer)
    async for line in reader:
        try:
            message = json.loads(line)
            deadline = float(message["deadline"])
            if deadline <= time.time():
                raise TimeoutError("The browser request expired before dispatch.")
            if browser is not None and browser.is_connected():
                try:
                    session = await browser.new_browser_cdp_session()
                    await session.detach()
                except Error:  # A closed Chromium connection can be replaced before any action.
                    browser = None
            if browser is None or not browser.is_connected():
                browser = await connect(playwright, deadline)
            result = await operate_async(
                message["command"], deadline, os.environ,
                diagnostics=bool(message.get("diagnostics")), connection=browser,
            )
            print(json.dumps({"result": result}), flush=True)
        except (Error, OSError, ValueError, TypeError, RuntimeError):
            print(json.dumps({"error": True}), flush=True)
            return


if __name__ == "__main__":
    import asyncio
    import os
    import sys

    if sys.argv[1:] == ["worker"]:
        asyncio.run(worker())
        os._exit(0)
