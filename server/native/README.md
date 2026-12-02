# Taskonaut runtime sources

Use the [server installation guide](../README.md) and the product root `uv.lock`.
From the product root, `uv sync --frozen --group server-dev`
installs the server and development tooling into the root `.venv`.

- `src/taskonaut`: Pydantic AI/Harness composition, Temporal workflows, API and product adapters.
- `web`: the React application and its own assets; shared controls live in `../frontend`.
- `skills`, `instructions.md`, `desktop.py`, `browser_guest.py`, `browser_driver.py`: packaged runtime resources.
- `tests`: runtime, replay, authorization, schema admission, recovery and packaging.
- `hatch_build.py`: packages the shared canonical `app` services with the runtime.

See [architecture](../docs/architecture.md), [usage](../docs/usage.md), and the
[deployment contract](../docs/pydantic-deployment.md). Build distributables with
`uv build --package taskonaut-pydantic`. Wheels and source distributions include
the shared product services, built UI, dependency notices and original
licenses for Harness, the upstream server and bundled components. Rebuilding a wheel from a source
distribution does not require Node. See [verification](../docs/verification.md)
for current checks.

Browser commands reuse an async Playwright worker inside the desktop guest.
`browser_driver.py` supervises that worker from a separate process and enforces
the request deadline and caller connection. A timeout, lost caller, worker error,
or idle expiry retires its private process group, including the Playwright driver.
Chromium and the desktop remain running; the next command starts a fresh worker.
The guest still serializes commands with `command.lock`, and application leases
and effect receipts still govern browser actions. A possibly dispatched action
is never replayed automatically. Recovery cannot undo an action already sent to
Chromium, so inspect an uncertain result before issuing another write.

Every agent browser command carries a prepared policy from
`taskonaut/browser_policy.py`: a task-state identity, the origins prepared from
the conversation's server-side links, the structured action set, a dispatch
lifetime, and task-owned capture/download roots. Click, fill, type, key and
scroll are refused outside a prepared origin; observation and plain navigation
remain available. Screenshots stay under the task root and prune only their own
old files, downloads are routed into the task root, and debug traces are
per-identity and bounded. Cleanup never touches the retained Chromium profile,
a retained computer or a neighbouring task. No cookie, home or credential
mount is added; authenticated access stays in the shared visible browser
through the human sign-in handoff.
