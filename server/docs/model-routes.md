# Model routes and subscription accounts

`TASKONAUT_MODEL_ROUTES` maps application model aliases to an explicit transport and
account. The same route policy is used at admission and broker dispatch. A failed
subscription route does not become a LiteLLM or API-key request.

## Configure aliases

Supply a JSON array through installation configuration. Replace the model IDs in
this example with IDs supported by the selected account and gateway:

```json
[
  {
    "alias": "primary",
    "label": "Primary reasoning model",
    "provider": "OpenAI",
    "model": "YOUR_SUBSCRIPTION_MODEL",
    "transport": "openai_subscription",
    "account": "team",
    "roles": ["admin", "member"]
  },
  {
    "alias": "context",
    "label": "Context model",
    "provider": "Gateway provider",
    "model": "YOUR_GATEWAY_MODEL",
    "transport": "litellm",
    "roles": ["admin", "member"]
  }
]
```

Select the default alias with `AGENT_MODEL`, for example `primary`. When an
explicit route table is supplied, its aliases define the model catalog; the
installation must not replace them with unrelated gateway defaults.

| Field | Meaning |
| --- | --- |
| `alias` | Model identity exposed by this installation |
| `model` | Upstream model ID, not an inferred provider prefix |
| `transport` | `litellm` or `openai_subscription` |
| `account` | Required subscription-account reference; forbidden on gateway routes |
| `roles` | Authenticated application roles allowed to use the route |
| `label` | Optional readable model name; presentation only |
| `provider` | Optional provider label; does not select a transport or account |

Application roles such as `admin` and `member` grant route access; graph nodes
assign task responsibilities. Naming a node or alias `reviewer` does not grant
trusted acceptance or another account's authority.

Gateway routes require the installation's `LITELLM_API_BASE` and
`LITELLM_API_KEY`. Inject credentials through the installation's secret handling;
do not commit them in route JSON or put them in command-line arguments.

## Agent graphs and reasoning effort

Administrators configure execution at **Settings → Agent graphs**
(`#settings/agent-graphs`). Create nodes, select each node's model and supported
effort, write its instructions and choose its callable tools. The editor also
offers connector, workspace-command, condition and wait steps. Each step has
literal, prior-output or run-context input bindings, declared output fields and
bounded visits, inference requests and execution time. Connect every declared
outcome to another node or an explicit end, then validate, save and publish.
Choose a published revision as the workspace default, or select a revision in
the home/chat composer. No graph is created implicitly when configuration is
missing; task admission fails closed until an administrator selects one.

**Validate without saving** checks the current Pydantic topology and publication
policy, including the installation model-step ceiling. It performs no database
write or dispatch. Validation is not a grant or a guarantee of future admission:
current credentials, target grants and runtime readiness are checked separately.
Field errors retain their server locations and node indices. On a stale save,
the editor retains local work and offers reload or a three-way comparison.
Non-overlapping fields can be rebased; replacing overlapping fields requires an
explicit choice, followed by a separate save with the latest expected version.

A published revision can be copied into an editable draft with a new identity.
Portable export uses the stored authored object and digest; import submits the
original document to the strict server parser and only creates or replaces a
draft using compare-and-swap. Unknown fields are rejected rather than silently
discarded. Export downloads the original response without parsing and reserializing
its numbers. Drafts with integers outside the browser's precise range are
read-only; their stored definitions can still be published and exported intact.
Publication and default selection are separate actions. Draft edits,
imports and templates never mutate admitted manifests or start work.

Graph inputs have bindings, not a separately editable input schema or default
values. Literal bindings provide constants. Skill and knowledge attachments have
no graph-level authoring contract. Subworkflow definitions remain visible but
execution is refused. Financial budgets and grants are not graph fields.
Engineering goal details own target/effect bounds, deadline, acceptance policy and
runtime evidence requirements; these narrow existing authority rather than grant
access. Automation forms own schedules and pin a published graph revision. Output
declarations name fields; they do not define an arbitrary JSON Schema contract.

The native `TurnWorkflow` executes the graph serially. Agent nodes use Pydantic AI;
registered connector and workspace operations and bounded conditions run as
Temporal Activities without entering the agent iterator. Handoffs and backedges
control real execution. Self-cycles and return-to-review
cycles are allowed, subject to finite visit, transition, model-step, physical
request, tool-call and deadline budgets. Parallel fork/join and arbitrary
condition expressions are not supported. A node returns a structured declared
outcome; prose cannot invent a destination.

Workspace operations pin the native runner's actor/workspace scope, storage,
image, source and helper identities, plus an exact argument vector, relative
working directory, timeout and output limit of at most 64 KiB. Their only dynamic
command input is bounded standard input from declared bindings. They accept no environment or
credential injection and do not use `credentials_run`. The prepared runner must
advertise pinned-command support; an older runner is refused. Exit status,
timeout and output-limit settlement select explicitly configured outcomes.
An engineering goal must authorize the exact workspace target and all five
effect classes for this opaque operation; pinned argv does not prove a narrower
business effect. This does not enable the generic `shell` operation in goals.

The original invocation binds both its effect receipt and runner journal entry.
A lost acknowledgement is recovered by observing that entry or its retained
result, never by submitting the command again. Missing or uncertain settlement
stops the graph. Workspace authority, guidance, graph pins and deadlines are
checked before dispatch. Workspace definitions must explicitly declare
`remote_inference: false`; operations declared to perform remote inference are
refused. This declaration does not inspect the executable's internals or replace
the prepared environment's network policy. Subworkflow execution remains refused.

Authored waits use a discriminated `wait` specification: `timer`,
`read_predicate`, `question` or `approval`. Each has a finite authored timeout,
an inspectable reason and distinct declared `satisfied`, `timeout` and
`unavailable` outcome mappings. Read predicates name an admitted read-only,
non-inference connector operation and an explicit grant, interval and attempt
cap. Their result is evaluated by the same bounded predicate language as
condition nodes. A false check stays pending; exhausted attempts or the authored
deadline select timeout. Missing or invalid evidence selects unavailable.

Temporal owns timer and read-check wake times. A native signal is only a wake
hint; it cannot supply a successful result or bypass the persisted next-check
time, authority or attempt bound. The original start, deadline, progress and
attempt count survive worker replacement. Stop, revoked authority, stale graph
pins or exhausted hard graph/node/goal deadlines prohibit successor dispatch.

Question and approval waits use the existing native pending-request and answer
mechanisms. An approval acknowledges that wait only: it does not authorize an
effect, restore a revoked grant or bypass a later operation's approval policy.
Replies bind the exact pending call, graph visit and original goal generation.
Decline selects unavailable; expiry selects timeout. The authored deadline does
not reset when an answer starts a resumed turn. A response accepted before that
deadline can settle after worker delay only while hard execution budgets remain
valid. Graph-step responses expose safe wait bounds, state and progress without
returning credentials or raw provider evidence.

Publication creates an immutable revision. Admission pins that revision, its
effective selections and route authority before queueing. Edits and later
publications affect subsequent admissions, not running tasks. The composer can
override the entry model/effort only when the publication explicitly permits it.
Questions, steering and history rollover retain the admitted pins and budgets.

The model catalog lists configured, authorized routes, not every model an account
might support. For known subscription models, explicit efforts are the
intersection of the immutable OpenAI Codex catalog and the pinned SDK's wire
type. Provider-default omission is not explicit `none`; unsupported efforts are
rejected before dispatch. Capability metadata does not prove account entitlement.
OpenAI models absent from the known catalog receive no invented effort choices.

An empty node tool list means no callable task tools. Tool lists narrow existing
actor/connection grants; they do not create grants or place credentials in agent
computers. Shell access is not a read-only filesystem sandbox. Nodes cannot use
unrestricted delegation to bypass declared handoffs. Compaction retains its
native system responsibilities; independent acceptance keeps its isolated
reviewer and evidence policy. A task node named reviewer remains a task node.

The conversation's graph activity disclosure shows the admitted revision, active
node/visit, effective selection, tool list and usage counters. Graph completion
is not a verified-delivery claim. The existing inference ledger remains the sole
physical request/accounting owner; graph visits do not reset allowances.

Finite inference acceptance may additionally set `turn_request_limit` from 1
to 100. The broker counts physical requests for the exact native turn, including
uncertain or failed dispatches but excluding proven `not_dispatched` requests.
Activity retries and graph identity changes do not reset it. An omitted or null
limit preserves the prior policy; the global acceptance allowance remains in
force independently. This limit does not apply without inference acceptance.
The turn cap applies only to new physical admission; it does not lower SDK usage
limits or rewrite recorded workflow or replay results.
The reserved quote still covers the entire global request allowance; adding an
eight-request turn limit is not approval of a global 80-request envelope.

## Authorize a subscription account

Run the CLI with the same installation environment, data directory and
encryption key as the server worker. The account argument must match the route's
`account` reference:

```sh
uv run --no-sync taskonaut subscription login team
uv run --no-sync taskonaut subscription status team
```

The login uses an interactive PKCE flow and a server-side loopback callback.
A headless deployment needs a browser and a reachable callback, normally through
operator-managed port forwarding. Unattended device-code login is not
implemented. Do not perform a real login in CI or a synthetic test fixture.

Taskonaut owns its encrypted subscription credentials. It does not implicitly import
or modify OpenCode, Codex or an operator's other authentication files. Refreshes
are serialized and persisted atomically; failed authentication is reported
without replaying the request through another account or provider.

To remove the selected account's stored credentials:

```sh
uv run --no-sync taskonaut subscription logout team
```

Use the CLI status command rather than printing credential files. API keys,
access tokens and refresh tokens must not enter conversations, browser state,
logs or agent computers.

## Evidence and accounting

The broker retains route/account authorization and request-admission fences for
both transports. Subscription usage is attributed to its actual provider;
unavailable monetary cost remains unknown rather than becoming zero.
The public billing request-source projection exposes `provider` as `litellm`,
`openai_subscription` or `null` when unknown. An unrecognized stored provider
value is not exported as a new transport. Known API zero remains zero; missing
cost and token observations remain null. Subscription usage is not an API USD
charge, and token consumption does not establish remaining subscription quota.
No quota collector or conversion from subscription tokens to USD is implied.

Offline SDK and mocked transport checks establish request conversion and failure
handling, not account availability or a working paid route. Qualify a configured
route separately with an authorized request and explicit cost limits.

### Finite output ceiling on subscription routes

An `openai_subscription` route is not admitted while a finite inference budget
is configured. The pinned provider profile for this transport removes
`max_tokens`, so the installation cannot bound cumulative visible and reasoning
output on the request itself. The route fails closed before dispatch with
`A subscription route cannot enforce the admitted output ceiling`; this is an
explicit unsupported state, not a retryable outage.

Enabling the transport requires a separately qualified mechanism that enforces
the wire output ceiling and records provider/model/usage/coverage receipts
against the same root budget. Until that qualification exists, configure and
document the route as unavailable rather than treating it as metered API usage.

IronRAG uses its own API key and library-scoped connection. It is not a model
subscription route. Its source-read tools do not authorize grounded/billable
execution or ingestion.

## Content-free correlation

Without a configured export, native execution uses the installation's global
OpenTelemetry tracer, or a no-op when no provider is configured. The optional
Runtime-owned OTLP export never changes that global provider. Both native agents
explicitly disable Pydantic AI instrumentation, including when process-wide SDK
instrumentation is enabled.

`Runtime.connect` registers one scoped Temporal tracing interceptor and the
worker registers the same interceptor, so client-injected W3C context is
extracted before a `RunWorkflow` or `RunActivity` span starts. Temporal owns
client/workflow/activity propagation and replay suppression. Span names are
static; exception events, exception text, dynamic names and non-allowlisted
attributes are discarded. Failed spans may carry an error status without a
description. Only validated W3C `traceparent` propagates, without baggage or
vendor tracestate.

The API registers one ASGI middleware. It accepts a single validated inbound
`traceparent`, starts `taskonaut.http.request` as a server span and records only
the method, the matched route template and the response status. The response
carries the resulting `traceparent` header, and the browser transport sends a
fresh one with each request, so a failed action and its server span share a
trace id. Paths, queries, headers, bodies and client addresses are never
recorded.

Host correlation distinguishes:

- `taskonaut.model.attempt`: an authorized physical Temporal model activity, with
  namespace, workflow/run/activity IDs and attempt number. Its logical identity
  uses the admitted root run rather than the retry/reset's physical run ID.
- `taskonaut.tool.call`: a replay-safe, zero-duration workflow observation.
  `taskonaut.tool.attempt` describes the authorized tool activity, or a direct host
  tool execution. Call IDs come from the SDK run context, not fabricated trace IDs.
- `taskonaut.inference.attempt`: one admitted upstream HTTP dispatch, retained until
  stream completion, interruption or close. It links the existing usage ledger's
  `request_key`, session/turn/root run, activity identities and configured route.
  Worker-to-broker forwarding creates no additional upstream-attempt span.
- `taskonaut.artifact.committed`: a newly committed immutable artifact ID, digest and
  size, with session/turn/root run and tool call ID. Artifact redelivery emits no
  second commit observation. Source captures use the same artifact observation.
- `taskonaut.browser.command`: one browser or desktop dispatch, with session/turn/root
  run, surface and the fixed action word. URLs, selectors, typed text and captured
  page content are excluded.
- `taskonaut.graph.visit`: one admitted graph visit, with session/turn/root run, node
  and visit number. Node output and authored labels are excluded.

Internal broker HTTP carries trace context only after independent signed-envelope
and scope verification. Lazy response iteration and cleanup reattach that
context. Actual inference-provider requests carry no trace or baggage headers.
Trace context is neither execution authority nor a deduplication key.

Spans contain no prompts, responses, tool arguments/results, filenames, URLs,
headers, credentials, account references or raw provider request IDs. Configured
model aliases/IDs and transport are allowed. `taskonaut.billing.basis` distinguishes
`subscription_usage` from `provider_reported`; it is not a monetary amount.
The existing SQL usage/admission ledger remains the accounting source of truth.
Do not sum money or infer an unobserved charge from spans. No trace SQL store or
application span-table integration is installed.

The API and worker install log correlation after the process logging
configuration is final. Every record handled by a then-existing handler gains
`trace_id` and `span_id` fields appended to its existing format, so a log line and
its span can be matched without changing the record's message or the application
logging level. When the process has no root handler, one is installed for
application records. A line logged outside any span carries empty fields. The
request middleware also writes one completion line on `taskonaut.http` with the
method, route template, status and both identifiers; uvicorn's own access line is
written outside the request context and keeps its empty fields.

### Optional OTLP trace export

Set `LITELLM_TRACE_ENDPOINT` on each trusted process that should export, and
`LITELLM_TRACE_API_KEY` only for an authenticated destination. An authenticated
endpoint must be HTTPS ending in `/v1/traces`, without user information, query
or fragment; retain an installation base path such as `/lens-ingest/v1/traces`.
Use HTTP without a key only for a collector on a trusted private network, such
as `http://otel-collector.monitoring.svc.cluster.local:4318/v1/traces`. The
destination controls its own sampling and retention. In Taskonaut, sampling is
`ALWAYS_ON` and export is limited to the content-free span set.

The key must be a dedicated tracing key, not a model gateway or feedback key. No
fallback credential is used. An invalid pair, invalid port and non-visible-ASCII
key fail configuration validation without printing their values.
`taskonaut.install_config --secrets-from-env` keeps the tracing key in the
invoking environment like the other credentials.

The standard pinned OTLP/HTTP exporter sends protobuf to the configured
destination, with Bearer authentication only when a key is set. The [Lens upload reference](https://docs.litellm.ai/docs/proxy/lens/api#upload)
documents that destination's protocol; model gateway upload routes are not an
ingest endpoint. Ambient OTel endpoints, resource attributes, headers, compression
and HTTP proxy credentials do not select this export destination or payload.
Redirects are failures and remote response bodies, reasons and exception text are
discarded before SDK diagnostics. TLS certificate verification remains enabled.

Each configured Runtime owns a queue of at most 256 spans, batches of at most 32,
and a 256 KiB serialized request limit. The SDK uses a one-second export timeout
for HTTP requests and retry backoff, with no durable retry or outbox. Queues,
oversized batches and extended outages can drop spans. Close stops new sends,
shuts down only private resources and waits at most two seconds for that shutdown;
a system resolver/socket operation that ignores its timeout may finish on a
private daemon thread later. Shutdown does not wait for successful export.

A concrete global provider prevents private export startup and reports
`provider_conflict`; the Runtime does not attach a processor to another owner's
provider. Configured Runtimes have separate providers and destinations; a disabled
Runtime is not captured by another Runtime's exporter.

Administrators can refresh **Lens export** in Settings Overview in either account
mode. This is process-local configuration and the last local HTTP export outcome,
not proof of Lens ingestion, a split worker's status or independent acceptance.
The status API exposes no endpoint, credential, account reference or raw error.
There is no viewer link or feedback/receipt polling in this phase. Export denial,
outage and dropped spans do not retry model/tool execution or alter SQL usage,
artifact storage or acceptance receipts.
