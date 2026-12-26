# Install Taskonaut with Docker

A fresh installation needs empty, dedicated database schemas. Both topologies
use `taskonaut-baseline-v3`; split also creates product schema revision `2`.
Serving roles verify the schema receipts. Setup does not convert or adopt an
existing native schema. For an installed v2 database, see
the [offline upgrade](../../docs/schema-migrations.md#offline-upgrade-from-native-v2).

Bring a model gateway. You can run PostgreSQL and S3-compatible storage
alongside the standalone app or supply your own. Choose Temporal separately.
Computer tasks also need a prepared runner slot.

Use Docker Compose 2.30 or newer for raw env-file support. The helper uses the
image's Python runtime; you do not need Python or Node installed on the host.
Run it on the machine hosting Docker.

Setup does not import financial commitments. Carrying existing commitments
requires a separate `install-financial-state` operation with an export manifest,
provenance hashes and independent acceptance. A budget period without a matching
protected grant blocks startup.

## First installation

The installer requires a published release tag; the tag in the URL selects the
version. Use the tag-selected installer URL shown in the
[Quick Start](https://github.com/mlimarenko/taskonaut/blob/master/docs/en/QUICKSTART.md#docker).

The installer starts **standalone** with PostgreSQL, S3-compatible storage and
Temporal. For **split**, use the [external services example](#example-external-services)
and [publish the first process](#first-split-startup) before starting the roles.

To use existing services, build from a checkout using the instructions below, or
extract a release bundle. Its `.env.example` selects the release image by tag.
Verify the manifest digest and source revision separately. For standalone,
export the settings below and run this command from the extracted
`taskonaut-docker` directory:

```sh
sh taskonaut.sh up
```

On first startup, `up` reads the exported environment, validates it, chooses the
Compose files, and starts setup and the application. No wizard or separate
configuration command is required. PostgreSQL, storage, model and provider
credentials stay in the invoking environment. Generated non-provider
configuration is saved in a private `.env`; when bundling Temporal, its generated
database password is also saved there. Keep provider credentials exported for
future starts and upgrades.

### Self-contained services

For standalone, `TASKONAUT_BUNDLED_SERVICES=true` adds PostgreSQL and object
storage. The helper generates their passwords, saves them in `.env` and adds
`compose.bundled.yaml`. Set `TASKONAUT_TEMPORAL_MODE=bundled` as well to include
Temporal. Export `LITELLM_API_KEY`, `TASKONAUT_ADMIN_LOGIN` and
`TASKONAUT_ADMIN_PASSWORD` from your secret manager before running:

```sh
TASKONAUT_BUNDLED_SERVICES=true \
TASKONAUT_TEMPORAL_MODE=bundled \
TASKONAUT_PUBLIC_URL=https://taskonaut.example.com \
LITELLM_API_BASE=https://gateway.example.com/v1 \
AGENT_MODEL=your-model \
sh taskonaut.sh up
```

The bundled object store is Versity S3 Gateway on a POSIX volume. Application
data lives in the Compose project's `app-db-data` and `object-storage-*`
volumes; include them in backup and retention. Split requires external
PostgreSQL and storage. Omit `TASKONAUT_BUNDLED_SERVICES`: split rejects the
bundled store's internal HTTP address. Use AWS S3 or an HTTPS endpoint for
another S3-compatible service. [Bundled Temporal](#choose-temporal) works with
either topology.

For a separate configuration step, export the same public URL, gateway URL,
key and model alias, then run:

```sh
sh taskonaut.sh configure --from-env --secrets-from-env --bundled-services --temporal bundled
```

The application generates and retains its own missing signing/encryption keys
during setup. Subsequent starts retain the saved configuration and data
destinations. To change them, edit the configuration deliberately and follow
the migration/upgrade instructions below.

If you prefer prompts, run `sh taskonaut.sh configure` first. The optional wizard
writes endpoints and supplied credentials to `.env` with mode 0600 and refuses
to overwrite existing configuration.

For manual configuration, copy `.env.example` to `.env`, protect it with
`chmod 600 .env`, and fill in the settings below. Use the helper to start either
generated or manually prepared configuration.

Container-to-service addresses
must be reachable from Docker; `localhost` inside a container names that
container. The installation ID is 1–9 lowercase letters/digits and starts with a
letter. It determines separate application schemas, object prefixes, and queues.
Each installation needs its own ID and Compose project.

| Setting | Value |
| --- | --- |
| `TASKONAUT_DATABASE_URL` | PostgreSQL URL. The database role must own the installation schemas and have permission to prepare their tables/functions. |
| `OBJECT_STORAGE_BUCKET` | Existing private bucket; allow read and write for the configured prefixes. |
| `OBJECT_STORAGE_REGION` | Bucket region. |
| `OBJECT_STORAGE_ENDPOINT` | Empty for AWS S3; set for another compatible service. |
| `OBJECT_STORAGE_ACCESS_KEY_ID`, `OBJECT_STORAGE_SECRET_ACCESS_KEY` | Credentials, or leave empty to use the AWS workload credential chain. |
| `TASKONAUT_PUBLIC_URL` | The HTTPS origin your browser and workers can reach. |
| `TASKONAUT_MODEL` / `AGENT_MODEL`, `TASKONAUT_MODEL_ROUTES` | Default model alias using the runtime's canonical aliases, and an optional allowlist that narrows the gateway's `GET /models` catalog using its `InferenceRoute` schema. Without it, discovered IDs are offered to administrators only. |
| `TASKONAUT_ACCEPTANCE_REVIEW` | Optional JSON selection for the independent host acceptance reviewer: primary model/effort and optional independent fallback model/effort. See [model routes](../../docs/model-routes.md#acceptance-reviewer-selection). |
| `LITELLM_API_BASE`, `LITELLM_API_KEY` | Required: the gateway is the installation's only model and provider transport. |
| `TASKONAUT_RUNNER_BINDINGS` | Explicit configured runner bindings, or empty to leave computers unassigned. |
| `TASKONAUT_RUNNER_CAPACITY` | Bounded, explicitly prepared shell slots for new sessions; empty means no fresh capacity. |
| `TASKONAUT_RUNNER_IDENTITY_TOKEN_FILE` | Worker-only renewable assertion file. The Compose shell installer sets this for the worker. |
| `TASKONAUT_ADMIN_LOGIN`, `TASKONAUT_ADMIN_PASSWORD` | Export for initial setup or set in a private `.env` (mode `0600`). Use a 16–4096 character password. Remove both values after setup. Split SSO-only installations may omit both. |

The LiteLLM URL must include a hostname and use HTTPS, except for explicit
loopback HTTP test endpoints. Credentials belong in `LITELLM_API_KEY`, not the
URL. Invalid ports, whitespace, query parameters and fragments are rejected
before worker execution. The key's `GET /models` response is the only source of
model suggestions; `TASKONAUT_MODEL_ROUTES` can only narrow it. Provider
credentials and any upstream subscription are gateway configuration, and a model
missing from the catalog is reported unavailable rather than replaced.

The app's `.env` uses Compose's raw env-file format. Enter values without adding
shell quotes. The helper reads only the image/project/port settings needed for
Compose interpolation; credentials remain literal raw values, including dollars
and quotes. Do not source `.env` as a shell script, commit it, or include it in
support logs. Use letters, digits, underscores or hyphens for
`TASKONAUT_TEMPORAL_DATABASE_PASSWORD`.

### Finite inference qualification

`TASKONAUT_INFERENCE_ACCEPTANCE` is an optional JSON `InferenceAcceptance` policy
for a drained installation's bounded live qualification. Leave it unset during
ordinary operation. It requires existing-product mode with PostgreSQL admission;
standalone and non-PostgreSQL configurations are rejected. All roles must receive
the same policy. Its required `selection` uses the same `ModelSelection` contract
as graph nodes. Author both members explicitly, for example
`"selection": {"model": "YOUR_GATEWAY_ALIAS", "effort": null}`.
Here `null` selects provider default, which may reason; it is not `"none"`.
See [model routes](../../docs/model-routes.md) for supported effort choices.
Missing effort, unsupported selections and the former `model_alias` policy
format are rejected, not converted. Qualification requires a gateway route with
an enforceable output ceiling; the product configures no subscription route.

The policy also fixes an aware UTC admission interval, request count, output-token
and serialized-request bounds. `output_limit` is between 1 and 1024 tokens; choose the smallest
ceiling that can contain the intended answer or structured function arguments.
This does not change an existing policy or the ordinary unset-policy behavior.
The full output allowance remains part of the verified tariff reservation below.
The SDK preserves the admitted graph selection
and sends the output cap, `num_retries: 0` and `disable_fallbacks: true`.
The broker rejects requests without those controls, with a conflicting effort,
or with a different policy identity. Images, files, audio and managed provider
tools are excluded from this text-token qualification.

The authenticated worker-to-broker envelope binds a digest of the complete frozen
policy, including its selection and quote. Disabled qualification is signed as an
explicit null digest. The broker compares this identity with its own configuration
before admission and again before dispatch; enabling, disabling or changing the
policy on only one role cannot bypass its ceiling. This digest stays in trusted
request/ledger plumbing, not in a new provider-body field.

Before activation, independently verify that the gateway key's alias maps to
the declared `deployment_id`, that its context limit does not exceed
`max_input_tokens`, and that the configured input/output USD-per-million
ceilings cover all applicable token tariffs. This external tariff/route
qualification is required; the policy does not discover a changed gateway
deployment or vendor price. Verify that this gateway enforces the Responses
`max_output_tokens` ceiling across visible output **and reasoning tokens**.
The standard Responses schema defines that cumulative ceiling; it does not prove
an arbitrary gateway translation honors it. Reasoning can consume the allowance
and leave an incomplete answer. Do not increase the cap or retry automatically.
The full allowance reserves
`request_limit × (max_input_tokens × input_usd_per_million + output_limit × output_usd_per_million) / 1000000`.
Configuration is rejected if that bound exceeds `max_cost_usd`.

Independently qualify the pinned gateway's complete provider transport before
using this policy. Router flags alone do not prove a physical-attempt bound:
a lower HTTP handler may repost after connection or protocol errors. If any
layer can repeat a provider request despite these controls, live qualification
must remain blocked until that behavior is corrected and verified.

The broker serializes reservations in PostgreSQL and counts every admitted
request since `started_at` for the gateway/key scope. Failed and unknown attempts
keep their reservation; only proven unsent attempts release it. This cap is
global across sessions, child agents, activities and SDK continuations, not an
SDK retry counter. Existing older attempts and their missing costs stay recorded
separately. The SDK also stops at the explicit request limit rather than
removing it. Remove the policy only after the qualification has finished and the
installation has drained; removing it restores ordinary request-limit behavior.

### Standing inference budget

Ordinary existing-product operation requires at least one finite policy on every
role. `TASKONAUT_INFERENCE_BUDGET` is the standing JSON `InferenceBudget`. When it and
`TASKONAUT_INFERENCE_ACCEPTANCE` are both unset, the broker refuses model dispatch
instead of running unbounded. All roles must receive the same JSON. In the
template below, supply the approved ceilings and current tariffs for your
installation. Do not copy example limits over an existing grant.

```json
{"max_cost_usd": "YOUR_TOTAL_USD_CEILING", "since": null,
 "tariffs": [{"alias": "YOUR_GATEWAY_ALIAS",
              "input_usd_per_million": "YOUR_INPUT_USD_PER_MILLION",
              "output_usd_per_million": "YOUR_OUTPUT_USD_PER_MILLION",
              "native": {"model": "YOUR_ROUTE_MODEL",
                         "input_tokens": 2097152,
                         "output_tokens": 4096}}]}
```

By default Taskonaut omits `max_output_tokens` from Responses requests.
Set `output_limit` (1 through 16384) only to request an explicit cap, including
reasoning. The SDK compacts history at 75% of the selected model's input
window. An optional `max_input_tokens` can lower that trigger but cannot shrink
the native financial reserve. `request_bytes` applies only to Decisions and
cannot raise its protocol limit of 131,072 bytes.

Use the provider's documented bounds for the exact route model. Set
`native.shared_context` to `true` only if `native.input_tokens` is the total
capacity shared by input and output. Otherwise the two maxima are independent.
Taskonaut refuses metered requests without sufficient reservation bounds.
`max_cost_usd` is the cumulative ceiling over metered API commitments in the
approved period; `since: null` includes all recorded API history. Subscription
requests are excluded only with matching immutable native usage evidence, and
their missing costs remain visible in historical reports. A non-null `since`
must be a past aware UTC instant covered by a protected operating grant. Earlier
unknown costs are not settled or forgiven by a new allowance.

Each Responses request reserves the highest possible cost within those
bounds and any explicit output cap. For a shared window the calculation
allocates capacity to the more expensive tokens first. For tiered prices,
set `native.peak_input_usd_per_million` and `native.peak_output_usd_per_million`
to the highest applicable rates. Otherwise the route's base prices apply.
The reservation stands until a recorded receipt replaces it. A Decisions
route reserves its own declared ceiling: the documented output bound for an
output-priced model, or the documented input ceiling for a free-output model.
The latter must fit the native input window and any explicit input limit.
A free-output Decisions route
requires `output_usd_per_million` to be 0; its reported output tokens are still
recorded. Failed and unknown attempts are never refunded; only a proven
pre-dispatch `not_dispatched` attempt releases the reservation.

Only routes with a tariff are admitted. A `litellm` route with a declared tariff
is the only admissible shape; the product configures no subscription route, and
runtime startup refuses one rather than admitting it without an output ceiling.
Set the two prices from the provider's current tariff for that alias; the budget
does not discover vendor prices, so a wrong quote either blocks work or admits
more spend than intended. A provider that bills input only, such as TypeSafe
Jev, declares its current input price and a zero output price, for example
`{"alias": "jev", "input_usd_per_million": "0.042", "output_usd_per_million": "0", "native": {"model": "typesafe/jev-1.14.0", "input_tokens": 65536, "output_tokens": 0}}`
for `jev-1.14.0` at the documented `$0.042` per million input tokens. Its
`decision_bound` then declares `max_input_tokens: 65536` and no
`max_output_tokens`; see [Decisions routes](../../docs/model-routes.md#decisions-routes).
A new alias is added only by the protected amendment below; never rewrite the
running variable or an existing alias price.

For TypeSafe Jev 1.14 through LiteLLM (`typesafe/jev-1.14.0`, `/v1/decisions`),
the exact operator input is:

```json
{"alias": "jev", "model": "typesafe/jev-1.14.0", "transport": "litellm",
 "protocol": "decisions", "roles": ["admin"],
 "decision_bound": {"gateway_sha256": "GATEWAY_SHA256", "key_sha256": "KEY_SHA256",
                    "model": "typesafe/jev-1.14.0", "response_model": "jev-1.14.0",
                    "max_input_tokens": 65536,
                    "evidence": "https://docs.typesafe.ai/models.md"}}
```

and the matching tariff
`{"alias": "jev", "input_usd_per_million": "0.042", "output_usd_per_million": "0", "native": {"model": "typesafe/jev-1.14.0", "input_tokens": 65536, "output_tokens": 0}}`.
`65536` is the provider's documented per-request context without the long-context
opt-in, which this product never sends. If the protected budget sets
`max_input_tokens`, it must be at least 65536 for this route. To admit the
full protocol payload, `request_bytes` must be absent or at least 131072.
An amendment cannot increase an existing byte limit. To add the alias, keep
every existing tariff at its exact price and follow
[Amend one operating API allowance](#amend-one-operating-api-allowance)
with the complete amended `OperatingInferenceGrant`; do not edit the running
environment or the protected state directly.
The worker and broker sign and compare the complete budget digest, so a partial
rollout fails closed rather than using two different ceilings. A different digest
identifies different configuration, not permission to replenish an allowance.
Its start and ceiling do not advance on restart or upgrade. Recorded spend,
reservations, consumed requests and any earlier qualification remain unchanged.

### Exported runtime policies

Both `configure --from-env` and automatic first `up` retain the selected model,
compute and identity policies. An explicit route's `alias` is the UI/default
selection; its `model` is the upstream model checked against the gateway catalog
read with the configured virtual key. The allowlist never adds a model that key
cannot see, and a vanished model is reported unavailable, not swapped for another
one. Subscription transport has no enrollment path: configuration rejects a route
whose transport is not `litellm`, and the product never contacts a provider
directly. An omitted route table offers the discovered gateway IDs to
administrators only; declaring a route with roles is the only way to widen access.
Compute preflight still runs for the selected provider.

Computers use configured prepared runners, not a Docker daemon or cloud guest.
Existing references use `TASKONAUT_RUNNER_BINDINGS`. Fresh sessions use prepared
slots in `TASKONAUT_RUNNER_CAPACITY`; a retained runner is not free capacity.
The [Compose procedure](#one-shell-slot-on-compose) creates one shell slot.
For externally managed slots, follow the [runner contract](../../../images/runner/README.md).

OIDC sign-in requires split topology. Remove the retired `AUTH_LOGIN_POLICY` and
`PASSWORD_LOGIN_ENABLED` settings before upgrading. During offline source migration,
set `AUTH_LOGIN_POLICY_BOOTSTRAP` to `local`, `sso`, or `both` when the saved policy
does not yet exist. It does not override an existing row or runtime policy; later
policy changes use Settings. Standalone supports only absent or `local` bootstrap.
Export `OIDC_ISSUER`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET`,
`OIDC_ALLOWED_ENDPOINT_ORIGINS`, `ORGANIZATION_ALLOWED_DOMAINS` and
`ORGANIZATION_ADMIN_EMAILS`; optional `OIDC_DISPLAY_NAME` and `ORGANIZATION_NAME`
are retained too. Optional `ORGANIZATION_ALLOWED_EMAILS` is forwarded and persisted
by the same installer. A nonempty exact CSV list restricts the allowed domains
further; it never permits a different domain. For a one-account deployment, set
the domain, exact email and administrator email explicitly. The default is empty;
no deployment account is built into the product. See
[authentication](../../docs/authentication.md) for validation and session revocation.
Endpoint origins use a JSON list. The runtime's OIDC policy
validates complete HTTPS configuration and organization membership. OIDC and
Access login remain mutually exclusive. Bootstrap validates usable administrator
readiness and the methods required by the selected mode.
Standalone trial mode does not support OIDC.

`OIDC_CLIENT_SECRET` and the gateway key are credentials. With
`--secrets-from-env`, the override contains only their names; keep them exported
for later starts. Without it, they remain in the private mode-0600 `.env` file.

A separate non-admin machine API client additionally exports
`OIDC_MACHINE_CLIENT_ID`, `OIDC_MACHINE_AUDIENCE`, `OIDC_MACHINE_SUBJECT` and
`OIDC_MACHINE_USER_ID` together with the OIDC settings above. Provision the
canonical `machine:` account first, register the exact service-account client,
audience mapper and subject with the provider, then enable those names. The
installer forwards all four; it creates no client, binding or credential. See
[the machine-client profile](../../docs/authentication.md#machine-api-clients).

### Example: external services

For a fresh split installation with password sign-in, export `TASKONAUT_DATABASE_URL`,
`LITELLM_API_KEY`, any required `TEMPORAL_API_KEY` and storage credentials
from your secret manager. AWS workload credentials can replace explicit S3 keys.
Set the connection details before configuration:

```sh
export TASKONAUT_PUBLIC_URL=https://taskonaut.example.com
export OBJECT_STORAGE_BUCKET=your-private-bucket
export OBJECT_STORAGE_REGION=us-east-1
export TEMPORAL_ADDRESS=your-namespace.tmprl.cloud:7233
export TEMPORAL_NAMESPACE=your-namespace
export TEMPORAL_TLS=true
export LITELLM_API_BASE=https://your-gateway.example.com/v1
export AGENT_MODEL=YOUR_RESPONSES_MODEL
export TASKONAUT_INSTALL_TOPOLOGY=split
export AUTH_LOGIN_POLICY_BOOTSTRAP=local
```

For bundled Temporal, omit the external Temporal connection settings and export
`TASKONAUT_TEMPORAL_MODE=bundled`. For non-AWS storage, export
`OBJECT_STORAGE_ENDPOINT` too. Choose a [standing budget](#standing-inference-budget)
or [finite qualification policy](#finite-inference-qualification) before
configuration; without either, Taskonaut refuses the first turn.

To include a [shell slot](#one-shell-slot-on-compose), follow that procedure
now. Otherwise run `sh taskonaut.sh configure --from-env --secrets-from-env`
and continue to [first split startup](#first-split-startup).

### Optional separate configuration

To inspect configuration before a standalone startup with external PostgreSQL
and storage and the included Temporal server:

```sh
sh taskonaut.sh configure --from-env --secrets-from-env --topology standalone --temporal bundled
sh taskonaut.sh up
```

This writes a `compose.environment.json` override containing credential names
without values. Keep the credentials exported whenever starting, recreating, or
upgrading containers. If you export `TASKONAUT_TEMPORAL_DATABASE_PASSWORD`, it also
stays in the invoking environment; otherwise the generated internal database
password is retained in private `.env`.
Database URLs and initial signing/encryption/password values are also kept in
the environment. Missing application keys are still generated once and retained
in the private installation volume.

Omit `--secrets-from-env` to store supplied credentials in private `.env` instead.
Automatic first startup uses the environment-credential mode.

You can append a custom Compose override to `COMPOSE_FILE` in `.env`, for example
to mount a private certificate bundle. The helper uses this directory's
configured project, image and Compose files.

Place your existing HTTPS ingress in front of the bound proxy port and preserve
the incoming Host header. The default binding is `127.0.0.1:8787`. Set
`TASKONAUT_BIND_ADDRESS` to the appropriate private interface when ingress runs on a
different host. Keep the database, Temporal, and individual application services
private. Configure the ingress for streaming and WebSockets.
Compose restarts the proxy when it replaces an upstream application container,
so Nginx resolves the new container addresses.

### White-label identity

`TASKONAUT_BRANDING` sets the name, favicon, in-app mark and accent from the first
page load, before sign-in. Leave it unset for the Taskonaut brand. Export the
value before the initial `sh taskonaut.sh up`, or add one line to the
installation's private `.env` and run `sh taskonaut.sh up` to apply the change:

```
TASKONAUT_BRANDING={"name":"Acme Operations","mark_png":"<raw base64 of the PNG>","accent":"teal"}
```

The value is one JSON object on one line. `name` is 1–48 characters after
trimming; control and bidirectional formatting characters are rejected.
`mark_png` contains raw base64 for a square, single-frame PNG, 16–512 pixels on
each side and at most 64 KiB decoded. The server strips metadata and uses the
same re-encoded icon for browser tabs and in-app marks. `accent` is one of the
curated presets (`teal`, `amber`, `blue` (default), `violet`, `emerald`, `rose`,
`cyan`) or a six-digit `#rrggbb` color. Legacy stored `plum` normalizes to `#794079`.
These values are public in the served page. An invalid configuration is refused
before serving the application; URLs and filesystem paths are not accepted.

### One shell slot on Compose

Use a rootful Linux Docker host without user-namespace remapping. The host needs
Bash, ext4 tools, loop devices, passwordless `sudo` for storage provisioning,
and a Docker Engine with isolated bridge gateway mode. Choose a **new** storage
directory under an existing, operator-controlled parent on a persistent ext4
filesystem. Preparation reserves backing space for all four images before
formatting any of them.

Build the [runner image](../../../images/runner/README.md) from your chosen source
and push it to a registry you control, or use a verified release image. Set
`TASKONAUT_RUNNER_IMAGE` to its full `repository@sha256:…` reference. After
exporting the [split settings and inference policy](#example-external-services),
configure the installation and prepare the slot:

```sh
export TASKONAUT_RUNNER_IMAGE="$RUNNER_REPOSITORY_DIGEST"
export TASKONAUT_RUNNER_STORAGE_ROOT="$PERSISTENT_DISK/taskonaut-shell"
sh taskonaut.sh configure --from-env --secrets-from-env
sh taskonaut.sh prepare-runner 268435456 16384
```

Continue to [first split startup](#first-split-startup) after preparation.
In this example each of the projects, home, downloads and journal filesystems
has a 256 MiB image and at most 16,384 inodes. The installer verifies the image's
source and helper metadata and writes the same slot identity into the controller
inventory and the runner configuration. `prepare-runner` refuses existing storage.
`up` reattaches and verifies the recorded filesystems; it does not prepare them
again. If another filesystem occupies a recorded loop device, startup stops.

The signer stores its key in a separate named volume and runs without a network.
Only the worker mounts the renewed assertion. The API reads a public readiness
file. The runner receives public verification material, bounded writable storage
and an internal network shared only with the worker. It has no published port,
Docker socket or connection credentials.

In a new session, ask Taskonaut to write a short file and return its contents.
Ask it to read the same file in a later turn. A second session cannot use this
slot while it belongs to the first. Keep the signing volume, project name, slot
configuration and filesystem images across restarts. To detach storage after
`docker compose down`, run `bash runner-storage.sh release "$TASKONAUT_RUNNER_STORAGE_ROOT" "$COMPOSE_PROJECT_NAME"`
with the saved project name. This leaves both data and volume definitions intact.

### Unified warm pool on Compose

`compose.runner.yaml` defines an `x-runner-unified` template running `--mode unified`
with no `init: true` so the supervisor owns PID 1 in its private PID namespace
(`mem_limit: 2g`, `pids_limit: 512`). One unified slot serves shell commands
immediately while starting desktop and local preview (`127.0.0.1:10000-19999`)
lazily in the same container and network namespace. To run multiple slots, add
`runner-2`, `runner-3`, … extending `*runner-unified` with dedicated per-slot
`projects`, `downloads`, `home` and `journal` external volumes, list every slot
in `TASKONAUT_RUNNER_CAPACITY` with `"unified": true`, and optionally share
the `runner-cache` volume at `/var/cache/taskonaut` for warm package caches.

### Choose the topology

Before the first `sh taskonaut.sh up`, leave `TASKONAUT_INSTALL_TOPOLOGY` unset or export
`TASKONAUT_INSTALL_TOPOLOGY=standalone` for one application container with an embedded
worker and dispatcher. The helper selects `compose.yaml`. This mode uses the
fresh native application's account and conversation model.

Export `TASKONAUT_INSTALL_TOPOLOGY=split` for the API, coordinator, broker, and worker
as separate containers. The helper selects `compose.split.yaml`. This mode
prepares both canonical product and native execution schemas and uses the
product's identity, storage, and accounting adapters. It starts the coordinator
before the other roles and resumes execution
only after all four report the same release identity.
The proxy exposes broker routing before activation, while browser and webhook
requests receive maintenance HTTP 503. Activation checks the public
`/broker/health` route against the internal broker's build and owner before
resuming work and opening ingress. `/health` stays available for your load
balancer during this check. If Cloudflare Access protects the public origin,
configure `CLOUDFLARE_ACCESS_CLIENT_ID` and `CLOUDFLARE_ACCESS_CLIENT_SECRET`
with permission to reach the broker routes.

These modes have different identity/schema contracts. Changing the topology
variable or `COMPOSE_FILE` does not migrate an existing standalone installation
into the split topology. Use a new installation or an explicitly verified
migration.

### Optional managed Google MCP Toolbox

For the built-in [data source catalog](../../../docs/en/CONNECTORS.md#data-sources) on Linux amd64, set
`TASKONAUT_TOOLBOX_ENABLED=true` in the installation's `.env` and run
`sh taskonaut.sh up`. For a new installation you can export the variable
before `configure`. Both standalone and split default to `false`.
An external HTTPS Toolbox needs no local binary.

`toolbox-init` downloads Google MCP Toolbox 1.21.0 from Google Cloud Storage
and verifies its SHA-256. Runtime services mount the binary read-only and
start it over stdio for each request. No extra port or Docker socket is needed.
To remove the binary, set the flag to `false` and run `sh taskonaut.sh up` again.

### Choose Temporal

For Temporal Cloud or an existing self-hosted server, keep the unattended
default `TASKONAUT_TEMPORAL_MODE=external`. Configure `TEMPORAL_ADDRESS`,
`TEMPORAL_NAMESPACE`, and the appropriate TLS/API-key settings. The namespace
must already exist. Taskonaut does not request cloud-administration credentials.

For the included server, export `TASKONAUT_TEMPORAL_MODE=bundled` before the first
`configure` or automatic `up`. The helper adds `compose.temporal.yaml` and
generates a database password, or uses `TASKONAUT_TEMPORAL_DATABASE_PASSWORD` if you
export one. Leave `TEMPORAL_NAMESPACE` empty to use an
installation-specific name, or choose one. The package starts a separate
PostgreSQL service for Temporal persistence/visibility, applies the pinned
Temporal schemas, and registers the namespace. Its database volume survives
container restarts. Temporal remains internal to the Compose network.

If you prepare `.env` manually instead of using automatic configuration, set
`TASKONAUT_INSTALL_TOPOLOGY` to `standalone` or `split`, select the matching
Compose file in `COMPOSE_FILE`, append `:compose.temporal.yaml` for bundled
Temporal, and supply its database password yourself.

### First split startup

On a fresh, configured split installation, publish a default process **before**
`up`. `install-first-graph` requires a policy that permits password sign-in and
an enabled administrator. It cannot bootstrap an SSO-only installation.
Do not change an existing sign-in policy to run this command.

```sh
sh taskonaut.sh initialize
```

`initialize` prepares the schemas and leaves the roles stopped. Enter the
administrator's password at the next prompt, or pipe it from a secret manager
with `--password-stdin`:

```sh
sh taskonaut.sh install-first-graph "$AGENT_MODEL" "$TASKONAUT_ADMIN_LOGIN"
```

This publishes the [default workflow](../../docs/default-workflow.md) with the
selected model alias. It cannot replace an existing default. Once publication
succeeds, [start the roles](#start).

### Start

```sh
sh taskonaut.sh up
docker compose ps -a
docker compose logs setup
```

The helper first validates configuration and any existing installation's image
and data destination. It then waits for service health and, in split mode, the
activation job's successful completion. It does not treat a running activation
job as completed. A final HTTP/readiness check reports the application URL and
explicitly states that model execution has not been checked.

Use `sh taskonaut.sh up --timeout 600` to set the timeout, in seconds, for each
readiness wait phase. A timeout leaves services and volumes in place for
inspection. `sh taskonaut.sh status` checks HTTP/activation readiness without waiting
behind a maintenance command's file lock.

The setup service checks PostgreSQL, reads and writes a small encrypted storage
probe, checks the Temporal namespace and selected gateway model, and then
prepares application schemas. These
checks do not execute a model or start a computer.

Run `sh taskonaut.sh status`, open `TASKONAUT_PUBLIC_URL`, and sign in. This
checks readiness and access without sending a model request or starting a
computer.

To check the computer workflow, first configure a model route and a prepared
slot in [`TASKONAUT_RUNNER_CAPACITY`](../../../images/runner/README.md#bounded-capacity-for-new-sessions).
An empty capacity list leaves new sessions without a computer. Ask Taskonaut to
create a small file in its computer and save it for download. Restart the app,
then reopen the session and download the file again.

Run connection and schema checks again with:

```sh
sh taskonaut.sh check
```

Use `sh taskonaut.sh validate` for offline configuration validation only. A retried
initial activation reconciles its original native resume receipt, so a lost
acknowledgement does not cause another resume or leave a confirmed activation
permanently pending.

## Offline GitLab delivery checks (split installation)

To check a proposed commit before GitLab receives it, run one check pool on
the Docker host. It needs Linux, systemd, Python 3.11+ and the local Docker CLI.
The host service controls Docker. Neither the worker nor the code under test
receives the Docker socket. This pool does not use or recycle session runners.

Build a trusted image with Python 3.11+ and the project's pinned build and test
dependencies. It must run as UID/GID 65532 without a writable home, declared
volumes, credentials or network access. Get the local image ID with
`docker image inspect --format '{{.Id}}' IMAGE`. As root, create
`/etc/taskonaut-checks.json` (mode 0600) with one profile per GitLab installation
and numeric project ID. Replace the example values, including the image ID:

```json
{
  "capacity": 2,
  "projects": [{
    "origin": "https://gitlab.example.org",
    "project_id": "42",
    "image": "sha256:<64 hex digits>",
    "timeout": 120,
    "checks": {
      "build": ["python3", "-m", "compileall", "-q", "."],
      "lint": ["python3", "-m", "flake8", "."],
      "tests": ["python3", "-m", "pytest"]
    }
  }]
}
```

Systemd must be able to resolve GID 10001, which the API and worker use.
If `getent group 10001` finds no group, run `groupadd --gid 10001 taskonaut-checks`.
If the group already exists, confirm that it has no unrelated members before
granting it socket access. From the bundle directory, install the service as root:

```sh
install -d -m 0755 /opt/taskonaut-checks
install -m 0644 checks/*.py /opt/taskonaut-checks/
install -m 0644 checks/taskonaut-checks.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now taskonaut-checks
```

Append `:compose.checks.yaml` to `COMPOSE_FILE` in `.env`, then recreate the
worker and API. The service uses group 10001 for their separate Unix sockets.
Keep the bind directories under `/var/lib/taskonaut-checks` across host restarts
so Docker can restore the containers before the service starts.
Restart `taskonaut-checks` after changing the profile or capacity.

The worker sends a GitLab archive at `start_sha` and the proposed text changes.
Each command gets a clean container. Before applying the changes, it verifies
the archive against GitLab's recursive tree by path, blob ID and executable
bit. Commands cannot depend on files generated by earlier commands.
The archive limit is 32 MiB compressed and 128 MiB extracted; links
and special files are rejected. LFS objects are not fetched. Each job gets one
CPU and 512 MiB of memory. Set `capacity` to 1–8 simultaneous jobs and
`timeout` to 1–240 seconds per job. Up to eight more requests can wait.
The pool also reserves nine times the request size plus 8 MiB per request
from a shared 640 MiB budget. Requests that do not fit receive HTTP 429.
The worker allows 480 seconds including queue time. Missing profiles, failed
checks and unavailable capacity block the commit. The admin view retains the
last 50 results in memory, without source or command output. GitLab CI still
checks the published commit.

## State and recovery

The `taskonaut-state` logical volume contains private `installation.json` with stable signing
and encryption keys, the data-destination fingerprint, and installation/upgrade
receipts. Back it up together with PostgreSQL and the referenced object population.
For bundled Temporal, retain a consistent backup of its persistence database too.
Do not remove volumes to resolve startup failures.

An ordinary restart retains the same keys and verifies the prepared schema.
Changing the database destination, topology, bucket/prefixes, namespace, or
public origin requires an explicit migration. Credentials may be rotated while
retaining those destinations and keys.

If initialization failed after writing its receipt, inspect the database and
service error first. Keep runtime containers stopped, correct the underlying
problem, then explicitly resume preparation with the original image:

```sh
sh taskonaut.sh recover-setup
sh taskonaut.sh up
```

This command retains the original keys and uses the same migration guards.
Missing installation state alongside populated schemas requires restoring the
original state backup; the package does not generate replacement keys for that
data.

### Lost local administrator password

An operator with access to the containers and state volume can reset the
existing, enabled local administrator account. Wait for important runs to
finish: the reset signs this administrator out, revokes their personal MCP
tokens and stops their active turns.
For standalone installations, restore any credentials normally supplied
through the environment, including `LITELLM_API_KEY`. Use the helper for all
three steps so Compose uses the correct project and reads literal values safely:

```sh
sh taskonaut.sh stop
sh taskonaut.sh reset-administrator-password --login YOUR_LOGIN
sh taskonaut.sh up
```

`stop` stops only the application. The reset requires the initialized installation
and its current image revision. Enter a different password of at least 16
characters at the hidden prompt. For automation, pipe one line from a secret
manager to `sh taskonaut.sh reset-administrator-password --login YOUR_LOGIN --password-stdin`.
Do not pass the new password as a command argument or edit `.env`.

Conversations, files, settings and encryption keys are retained. The command
does not create accounts.

For split installations, run `sh taskonaut.sh reset-administrator-password
--login YOUR_LOGIN` without stopping the roles. The account must already be an
enabled local administrator. The command does not change the sign-in policy or
enable password login on an SSO-only installation.

## Maintenance upgrades

When upgrading a split installation from shared password sign-in in `local`
or `both` mode, supply `TASKONAUT_ADMIN_LOGIN` and `TASKONAUT_ADMIN_PASSWORD`
once for the first named administrator. This account does not inherit the
shared identity's private data. Existing named accounts are never reset by
these settings. An SSO-only upgrade does not need them.

### Retained runtime source capture is unavailable

Retained computers are historical and terminal. The
`capture-workspace-runtime-source`, `finalize-workspace-runtime-source` and
`publish-workspace-runtime-repair` deployment commands are intentionally
disabled and refuse with `Retained computers are read-only; runtime capture and
repair are disabled.` Older Docker commit/finalize procedures are not a supported
path and must not be followed.

New work receives capacity from explicitly prepared runner slots; follow
[bounded capacity for new sessions](../../../images/runner/README.md#bounded-capacity-for-new-sessions)
and the [Compose shell slot procedure](#one-shell-slot-on-compose). Keep the
original conversations, images and effect receipts. They do not authorize
rebinding a historical computer to a new slot or repeating its actions. See
[retained computer references](#retained-computer-references).

### Preactivation carried-request recovery repair

The fresh native installation imports one strict financial manifest: the whole
request and usage ledger keeps its full count, hash, reference projection, grant
and grant history. A separate `carried` block records the source-validated
historical subset with its own count and hash inside the self-hashed database
receipt. Only that subset is excluded from native receipt recovery. Requests that
were already native in the exported ledger remain eligible for poll, settlement
and reconcile.

For a source that already carried requests, the manifest embeds the unchanged
original carry receipt. Installation verifies its self-hash, checks that its target
schema pair matches the installation now being exported, and compares the full
membership count and hash. It checks each member's exact request ID, key and
canonical bytes against the imported ledger. A source with no carry receipt or
membership transfers an explicitly proven empty subset; missing history is
never treated as absence.

Use the database identity and schema checks in
[Financial carry](../../docs/schema-migrations.md#financial-carry). Do not
adopt or write to the source database. Initial activation requires either an
empty financial ledger or a complete import matching the protected receipt,
grant and grant history. If the import committed before the file write failed,
retry with the original manifest and state digest. If the file already pins a
receipt and the database lost or replaced it, restore that exact database state
rather than importing again.

An operator can repair accidental scheduler changes before the first activation.
Keep admission closed and stop the runtime writers, including the broker. Use
the protected export manifest and its source image/revision, the current
installation-file digest, and the accepted repair image. The command starts no
runtime owner and plans without changing rows:

```sh
python -m taskonaut.deployment repair-financial-recovery-metadata \
  --manifest "$MANIFEST" --manifest-sha256 "$MANIFEST_SHA256" \
  --source-image "$SOURCE_IMAGE" --source-revision "$SOURCE_REVISION" \
  --installation-sha256 "$INSTALLATION_SHA256"
```

Inspect and independently accept the returned plan, then repeat the command with
`--apply-plan-sha256` set to that plan's digest. The transaction locks the closed
control row and financial tables. It permits only `recovery_attempts` and
`next_attempt_at` differences on requests in the imported ledger, restores their
original manifest values, and re-binds only the original carried subset. Any
other request, usage, receipt, grant, history or standing-budget difference
aborts the operation. Original financial hashes are verified, not replaced. A
failure rolls back both repairs and membership; an unknown outcome requires
readback and a new plan before another apply.

Restart only the fixed runtime after verification. Repair does not activate the
installation, refund reservations or change the operating grant.

The manifest digest and the operator's independent acceptance remain the trust
boundary for observing a source database that is not reachable from the target.
A signed source-export or separate operator-identity contract is still required
before an empty-subset proof can be attributed to the source operator rather than
to the manifest producer.

### Inference failure reconciliation

An older broker could record a finished JSON HTTP error as an unknown stream.
Before requesting a drain, an installation operator can reconcile a specific
request using independently checked gateway evidence:

```sh
python -m taskonaut.deployment reconcile-inference-failure --request-id REQUEST_UUID \
  --gateway-evidence /protected/gateway-evidence.json --evidence-sha256 REVIEWED_SHA256
```

This administrative command does not fetch receipts with the application key or
expand its permissions. A trusted operator collects a content-free projection
from the owning gateway database in a read-only transaction. Independent
verification must compare it with the original gateway record and native request
before approving the exact evidence SHA-256. The file is not self-authenticating.

The evidence object contains `format: 1`, `source: litellm_database_readonly`,
`gateway_scope`, `gateway_pod_uid`, `collected_at`, and `record`. The record contains
only `request_id`, hashed `api_key`, optional `litellm_call_id`, `metadata`, `status`,
and UTC `endTime`; metadata retains request correlation and structured error
classification, never prompts, raw errors or credentials. A successful terminal
receipt for an interrupted stream also contains `spend`.

Run the command in the installation's deployment context. It checks the file
hash, existing schemas, original gateway and key, and request identities and
timestamps without starting serving roles or running migrations. It accepts:

- A failed turn with a matching gateway `BadRequestError`/`400` and no saved
  response or coverage error. Missing cost stays missing.
- A completed turn with an interrupted stream and the same positive charge in
  both records and the terminal successful gateway receipt.
- A failed turn with a retained `IncompleteToolCall` diagnosis and no saved
  answer. The interrupted stream must have no coverage error and an existing
  `response_usage` charge, within its original reservation, that matches both
  native records and the terminal successful gateway receipt. The charge and
  reservation are not changed.
- A stopped turn with an `invalid_usage_frame`, no saved response or charge,
  and a terminal successful gateway receipt for a positive charge within the
  admission reservation. The receipt supplies the charge; the reservation and
  local coverage error stay recorded.

For these cases the command marks the undelivered response as failed.

For a failed turn with a completed, unpriced included-only request and matching
completed usage, the operator can instead restore missing route attribution.
Verify that the gateway dispatched exactly once through an approved included-only
deployment with no retries or fallback. A zero spend column alone is not proof.
Add `included_route` to the evidence object with `billing: "included-only"`,
the verified `model_id` and `single_dispatch: true`. Include the exact
`litellm_call_id`, `model_group`, `model_id`, UTC `startTime`, `prompt_tokens`,
`completion_tokens`, `total_tokens` and `spend: "0"` in `record`.
Both records must lack a charge, receipt and reservation. The command binds the
receipt and sets both cost sources to `included_only`; the price stays missing
and the completed statuses do not change.

The command records the evidence hash in an audit event. It does not replay
inference or change the turn's outcome.
An ineligible or already settled request is unchanged; inspect
`failure_reconciled` before proceeding.

### Approve one operating API allowance

A separately authorized operating allowance funds new ordinary user work; it
does not restart an earlier qualification or bound lifetime expenditure. Preserve
the original qualification evidence and all historical missing-cost records.

During a recorded, drained upgrade, stop all serving roles and retain a private,
hash-pinned snapshot of the actual predecessor configuration and installation
state. Project the reviewed target configuration with its fixed allowance start,
then use the target image's protected installer operation before `apply-upgrade`:

```sh
python -m taskonaut.deployment approve-operating-grant \
  --manifest /private/operating-grant.json --manifest-sha256 MANIFEST_SHA256 \
  --predecessor-configuration /private/predecessor-configuration.json \
  --predecessor-sha256 PREDECESSOR_SHA256 --state-sha256 SOURCE_STATE_SHA256 \
  --timeout 60
```

The strict `OperatingInferenceGrant` manifest contains `version: 1`, a stable
`grant_id`, `owner_reference`, `acceptance_reference`, the complete `budget` and
`budget_digest`, `predecessor_budget` and `predecessor_digest`,
`predecessor_configuration_sha256`, `source_state_sha256`, `source_revision` and
the recorded upgrade's `target_revision`. The initial grant has a ceiling
no greater than USD 50, conservative input bounds and explicit tariff
ceilings. File hashes bind reviewed inputs; they do not establish financial
authority or prove that a supplied snapshot matches the stopped installation.
Independent acceptance must check those facts before approval.

Approval uses the existing installation and stopped/drained fences and preserves
unrelated state and secrets. It starts no runtime, model request, migration or
qualification and does not reopen admission. An identical retry is idempotent;
a replacement grant or configuration drift is refused. Normal loading verifies
the protected pin. Continue the ordinary paused upgrade and health checks before
resuming; another allowance requires a separate owner decision and review.

### Amend one operating API allowance

An existing operating grant can be amended by tightening its input bounds,
adding explicitly accepted metered routes, or raising its total ceiling with a
new owner acceptance. The amendment does not create a new allowance, change the
fixed start, reset settled spend, refund a failed or unpriced reservation, or
reinstall the product. It keeps the same `grant_id`, `owner_reference` and
`since`. The cost ceiling cannot decrease. To remove the explicit token caps,
add verified `native` bounds to every tariff, then omit `output_limit` and
`max_input_tokens` from both the amended budget and candidate configuration.
Keep `max_cost_usd` unchanged unless separately approved. Recompute the digest and
record a distinct owner acceptance for those terms. The USD 50 cap applies
only to the initial grant. A larger response allowance increases the amount
reserved before each request; it does not raise the spending limit.
Every existing tariff alias must remain at its exact input/output price; only
new aliases may be added, and each added alias must resolve to a literal
`litellm` route, never a subscription route. Existing `native` bounds must stay
intact. If retained, `output_limit` cannot decrease and `max_input_tokens`
cannot increase. A grant that sets both input and byte limits must keep
`max_input_tokens >= request_bytes * 4`. Omitting `request_bytes` in a new grant
leaves Decisions at its 131,072-byte protocol bound; an amendment may not add or
remove that field or increase its value.

Use the same protected stopped, drained upgrade as approval: a real release
whose source and target revisions differ, all roles stopped, the installed
schema receipt, and the source/drain/writer fences. Keep a private hash-pinned
snapshot of the actual predecessor configuration and installation state. The
full amended `OperatingInferenceGrant` manifest must name the current active
grant's complete budget as `predecessor_budget` and its canonical
`predecessor_digest`, carry the predecessor configuration and source-state
SHA-256 pins, the recorded source/target revisions, and a new
`acceptance_reference` for this decision:

```sh
python -m taskonaut.deployment amend-operating-grant \
  --manifest /private/operating-amendment.json --manifest-sha256 MANIFEST_SHA256 \
  --predecessor-configuration /private/predecessor-configuration.json \
  --predecessor-sha256 PREDECESSOR_SHA256 --state-sha256 SOURCE_STATE_SHA256 \
  --timeout 60
```

The command appends the full previous grant and its canonical SHA-256 to
`operating_inference_grant_history`; it never rewrites prior entries and does
not claim raw file-byte preservation. Normal configuration loading validates
the same chain, so a corrupt history or a current grant that does not link to
the history tail refuses startup. An identical retry returns `already_amended`
without another history entry or state-byte change. A stale state or
configuration snapshot, changed identity or start, reduced spending ceiling,
removed or repriced alias, inconsistent input/byte pair, missing or
subscription route, malformed chain, wrong tail or failed fence refuses without
mutating protected state. The existing `approve-operating-grant` still refuses
to replace an installed grant. No schema migration or runtime start is
performed; continue the ordinary paused upgrade and health checks.

### Replace a failed, drained upgrade target

If preparation failed while all roles remain stopped and the recorded upgrade is
still `drained`, inspect the actual protected state before selecting another
candidate. Independently accept the replacement source, image and unchanged pause,
then run this command from that exact replacement image and configuration:

```sh
python -m taskonaut.deployment replace-upgrade-target \
  --expected-old-target PREVIOUS_TARGET_SHA --new-target REPLACEMENT_SHA \
  --state-sha256 CURRENT_STATE_SHA256 --acceptance-reference ACCEPTANCE_REFERENCE \
  --timeout 60
python -m taskonaut.deployment apply-upgrade
```

The command rechecks the state hash, embedded image revision, native schema and
stopped/drained ownership under the installation locks. It changes only the
pending target and appends an audit receipt preserving the previous target. An
existing operating grant, including its original approval target, fixed start
and budget, remains unchanged. This operation does not migrate data, start roles
or resume admission. A changed state hash or already-replaced target is refused;
after an interrupted command, inspect the actual state rather than replaying the
original invocation. Continue with the normal paused apply and role-health checks.

### Planned package upgrades

The package supports planned maintenance upgrades within the Pydantic
core. Download and inspect the candidate release before the maintenance window.
Back up application data, objects, `.env`, and installation state. Keep the old image
digest and current bundle for recovery.

```sh
sh taskonaut.sh upgrade registry.example/taskonaut:1.2.3-rc.1 sha256:RELEASE_MANIFEST_DIGEST FULL_SOURCE_SHA
```

Supply the image manifest digest and full source SHA from the trusted release receipt;
they are checked against the pulled tag before any stop or configuration write.
The managed start never re-pulls: it creates each server container without starting
it, checks its image ID and configured tag, and starts that verified container.
It checks identity and health again before resuming. Do not retag local images
during the upgrade. The existing runner image,
slot, receipts, volumes and secrets are unchanged; runner upgrades are separate.

For split mode, the helper requests a generation-bound drain from the live worker, waits for
safe saved boundaries, stops ingress and the four old owners, prepares schemas
with the new image, and starts matching new roles. It resumes only after their
health identities match and the public broker route reaches the new broker.
Browser/webhook ingress opens only after resume is confirmed. A separate
`taskonaut-ingress` volume shares a nonsecret readiness marker with Nginx; the proxy
never mounts the private installation state. Existing queued/parked native work remains preserved.
The helper updates `TASKONAUT_IMAGE` in `.env` after successful schema preparation.
It does not switch execution cores, automatically roll back, or bypass unknown
external effects.

For a parallel graph, pause closes admission to new turns and stops the
coordinator before it dispatches the next group of visits. Children already
dispatched finish on the current worker. Only their parent can park the turn,
after its child handles have settled. A pending effect or inference receipt
still prevents `drained`; keep the current roles running until that status is
confirmed. On resume the coordinator uses the saved visit results rather than
running completed branches again.

### Verify-only apply

If the installed controller still counts a reviewed, settled continuation as
active, run `begin-upgrade --revision TARGET_SHA --source-revision SOURCE_SHA`
from the verified target image in split mode. Use full commit IDs. The target
checks the installed schema, all running source roles and the live worker
before closing ingress. This does not confirm the action or change its review.
Pending actions and active guest operations still block the drain.

`apply-upgrade` accepts `--verify-only` for a package that must not migrate, reset
or reinitialize. After the real locked comparison it requires the source schema
version and native manifest to match the target exactly. On any mismatch it exits
before writing the `migrating` upgrade phase and before any provision or schema
change. On a match it keeps the protected schemas and budget unchanged, records
the upgrade phase as `awaiting_resume` for the target revision, and refreshes the
public gateway-model snapshot. The protected installation file then shows that
phase, revision and snapshot. The ordinary paused `resume`, health and ingress
checks follow; this switch adds no migrator and no second catalog request.

### Keeping conversation reads open

Only use `--keep-api` with a split deployment whose proxy supports the
`ingress/history` marker and serves the immutable assets of both releases.
The Compose helper and its proxy use closed maintenance. Changes to the
schema, authentication keys, runtime protocols, origin or operating grant
require closed maintenance too.

Run the following commands in the verified target image with the installed
state and ingress volumes. Keep the four original roles running for both:

```sh
python -m taskonaut.deployment begin-upgrade --revision TARGET_SHA --source-revision SOURCE_SHA --keep-api
python -m taskonaut.deployment apply-upgrade --verify-only
```

Use full commit IDs. For a fresh compatible upgrade, add `--wait-idle SECONDS`
(1–3600) to wait for active work before taking the installation lock. This
does not stop new admissions. Allow time for both this wait and the separate
drain timeout in the Job deadline. A changed generation or worker, or an
expired wait, stops the command before it requests a pause. Without this option
the command still requires immediate readiness.

The first command checks the source roles, candidate
policies, schemas, dependencies and default graph before closing task admission.
The second requires the same owners and an idle planned pause. It records
the target revision under shared ownership without migrating either schema.
Wait for the target API to pass its readiness probe before retiring the old
API. Replace the other roles without overlapping execution owners. Once only
the four target roles remain, run `finalize-upgrade-paused`, `check` and
`resume --upgrade-generation G` with the generation returned by finalization.

After an interruption inspect `status`, the protected upgrade phase and both
markers. In `requesting_drain` retry the identical begin command only with the
original roles and intent. In `drained` retry only the verify-only apply after
checking the source and pause. In `awaiting_resume` complete the target rollout;
in `resuming` use the recorded generation to reconcile a lost acknowledgement.
Never recreate a missing marker by hand or change admission mode mid-upgrade.

### Interrupted upgrades

If the controller fails, its last native operation may already have committed.
In particular, a lost resume acknowledgement can leave execution running while
browser/webhook ingress remains closed. Inspect the recorded upgrade phase and
database migration state before continuing; do not rerun a
possibly applied migration or resume command blindly. Use the installed image's
`status` command while the schemas remain readable. Restore a consistent backup
or complete a reviewed repair for a partial migration. A changed schema may
prevent rollback to the old image.

Harness 0.59 preparation adds `step_persistence_messages` to the SDK store and
records its columns and primary index in the native provisioning receipt.
Serving startup verifies that receipt before using the SDK; it does not repair
missing tables. The new SDK reads existing inline conversation snapshots, but
writes content-addressed message references that Harness 0.55 cannot read.
After new snapshot writes, recovery to 0.55 requires restoring the consistent
pre-upgrade backup, not just restarting the old image. This SDK store transition
is separate from the product's native schema version.

If `begin-upgrade` times out or its controller exits while the original roles
are still healthy, rerun the helper's `upgrade` command with the same candidate digest. The saved
drain command retains its original worker, generation, and request key. Recovery
checks the native receipt before sending anything: an accepted pause is observed
without requesting another generation, and an uncommitted request can be retried
only against the same worker and generation.

If the candidate controller exits during `resume`, run:

```sh
sh taskonaut.sh resume
```

This also checks the saved command against the native receipt. A confirmed
resume opens ingress without repeating the operation. An unconfirmed or still
paused result keeps the upgrade pending. Changed generations/workers and older
interrupted records without an exact command require inspection; recovery does
not invent their original intent. These retry rules do not retry an uncertain
schema migration.

`sh taskonaut.sh maintenance-status` reads the native maintenance generation and
counts. `sh taskonaut.sh pause` requests a coordinated drain. These commands, along
with `resume`, apply to split installations.

Use the candidate bundle's Compose, proxy configuration, and upgrade helper
together. Starting the proxy with `--no-deps` during replacement avoids rerunning
setup and activation jobs after execution has resumed. If public broker
verification fails after schema preparation, fix the route and use the candidate
image's `resume` command; it rechecks routing before opening ingress.

For standalone mode, finish all work first. The same helper stops ingress and
the application, verifies that the application released its runtime lock, and
refuses to migrate while unfinished turns or uncertain effects/requests remain.
If that check fails before migration, restart the old image and settle the work.
Standalone replicas are unsupported; the shared runtime lock prevents a second
container in the installation from starting.

The execution worker contains four Temporal pollers. Their sequential shutdown
shares a total 240-second grace allowance; HTTP shutdown has 270 seconds and
Docker allows 300 seconds. The API/coordinator/broker/worker remain four
application roles using the same image.

Bundled Temporal version/database upgrades are a separate maintenance
operation; an application image upgrade does not update the pinned Temporal
services. Existing PostgreSQL 18 Temporal data must be migrated separately to
PostgreSQL 19 before using this Compose configuration. Do not delete or reset
the data; retain the old copy and configuration. This procedure covers only
the Compose bundle's Temporal database, not Taskonaut data or Kubernetes.

### Retained computer references

Retained guests are historical and terminal. Do not execute, repair, restore or rebind them.

## Build from a checkout

From the Taskonaut repository root (use a clean checkout for release artifacts),
set `TASKONAUT_SOURCE_URL` to the URL of this product repository,
`TASKONAUT_PYTHON_BASE_IMAGE` to a version-tagged Python 3.15.3 image,
`TASKONAUT_UV_IMAGE` to a version-tagged uv image and `TASKONAUT_RUST_IMAGE`
to a version-tagged Rust image. The [image toolchain](../../../images/toolchain.yml)
lists the image pins used for release builds. The frontend dependencies come
from the public npm registry; the Docker build needs no private registry secret.

```sh
docker build -f images/server/Dockerfile \
  --build-arg TASKONAUT_PYTHON_BASE_IMAGE="$TASKONAUT_PYTHON_BASE_IMAGE" \
  --build-arg TASKONAUT_UV_IMAGE="$TASKONAUT_UV_IMAGE" \
  --build-arg TASKONAUT_RUST_IMAGE="$TASKONAUT_RUST_IMAGE" \
  --build-arg TASKONAUT_BUILD_SHA="$(git rev-parse HEAD)" \
  --build-arg TASKONAUT_SOURCE_URL="$TASKONAUT_SOURCE_URL" \
  -t taskonaut-local .
```

Export the service settings from this guide, then start the checked-out bundle:

```sh
cd server/deploy/docker
TASKONAUT_IMAGE=taskonaut-local sh taskonaut.sh up
```

Release
images contain the actual Git revision; do not override it to bypass admission.
The Docker Node 26.15.1 stage installs npm 12.2.3, then runs `npm ci` and
`npm run build`. The runtime image
contains generated assets and the shared, locked Python environment, without
Node or `node_modules`.

`TASKONAUT_PYTHON_BASE_IMAGE` selects the Python 3.15.3 build image.
`TASKONAUT_UV_IMAGE` and `TASKONAUT_RUST_IMAGE` supply the build tools.
`TASKONAUT_SOURCE_URL` sets the OCI source label to the product repository.
`TASKONAUT_BUILD_SHA` identifies the source used for the image. `UPSTREAM.toml`
records the original server repository and imported revision. The image carries unchanged project,
shadcn and sandbox-proto license files, Harness Apache license/NOTICE, and upstream
metadata in the installed `taskonaut/resources/legal` package directory. Emitted UI
dependency notices ship beside the installed static assets.

After publishing an image to an approved registry, set `TASKONAUT_IMAGE` to its
versioned tag-only reference and create an installation bundle from the same clean
source revision:

```sh
python3 server/scripts/build_docker_bundle.py --image "$TASKONAUT_IMAGE" \
  --revision "$(git rev-parse HEAD)" \
  --source-url "$TASKONAUT_SOURCE_URL" \
  --output ../taskonaut-docker.tar.gz
```

Run that command from the product root after building the UI. The bundle's
`release.json` records image, source URL, source revision and upstream
provenance. Its `LICENSE` and `notices/` retain the existing notices verbatim.
Identical inputs produce identical bundle bytes with the same Python/zlib
toolchain, independent of output name and build time. This does not promise
byte-identical Docker images: OS package downloads and image builds have their
own reproducibility constraints.

The helper accepts a local image for checkout testing. A release bundle requires
a digest-pinned image, matching source/image identity and the relevant CI and
artifact checks before distribution. Repository placement, registry access policy
and release publication are deployment-owner decisions; no public destination is
required by the installer.

## Release checks

The root GitLab pipeline owns Harness image publication. Qualify the exact source
revision with the required CI checks, inspect the built image's legal resources,
and run `server/scripts/docker_smoke.py` against that image. The in-image probe
`/app/verify_runtime.py` checks installed dependencies, notices and resources;
it does not replace authentication/persistence smoke or a real model/computer task.
Qualify each CPU architecture that a release claims to support. Registry access
must match the owner's chosen access policy; public visibility is not required.
Publishing an image or bundle does not deploy the application or migrate data.
