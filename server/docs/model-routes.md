# Model routes

`TASKONAUT_MODEL_ROUTES` narrows which models of the configured LiteLLM gateway
this installation offers. The same route policy is used at admission and broker
dispatch. The gateway is the only configured provider transport: Taskonaut neither
enrolls upstream providers nor selects how OpenAI, DeepSeek or another provider is
paid for.

## Configure aliases

The gateway's `GET /models` response, read with the installation's virtual key,
is the only source of model suggestions. The installation's route table is an
allowlist: it can remove a gateway model from the product's choices but never
adds one the key cannot see. Replace the model IDs in this example with IDs the
selected gateway returns:

```json
[
  {
    "alias": "primary",
    "label": "Primary reasoning model",
    "provider": "Gateway provider",
    "model": "YOUR_GATEWAY_MODEL",
    "transport": "litellm",
    "roles": ["admin", "member"]
  },
  {
    "alias": "context",
    "label": "Context model",
    "provider": "Gateway provider",
    "model": "OTHER_GATEWAY_MODEL",
    "transport": "litellm",
    "roles": ["admin", "member"]
  }
]
```

Select the default alias with `AGENT_MODEL`, for example `primary`. When an
explicit route table is supplied, its aliases define the model catalog; the
installation must not replace them with unrelated gateway defaults. A model that
disappears from the gateway catalog is reported as unavailable. It is never
silently replaced by another alias, model ID or provider.

Without a route table, every model ID the key lists is offered under that ID with
`admin` authority only: the installer administrator can reach it, and another
role can reach it only after an administrator declares a route with the intended
roles. A nonempty table is a strict allowlist: it offers declared routes whose
model the gateway still lists, and it grants exactly the roles declared on each
route. Reading the catalog never grants a role or widens authority.

| Field | Meaning |
| --- | --- |
| `alias` | Model identity exposed by this installation |
| `model` | Upstream model ID exactly as the gateway lists it |
| `transport` | `litellm`; any other transport is rejected while configuration is read |
| `roles` | Authenticated application roles allowed to use the route |
| `label` | Optional readable model name; presentation only |
| `provider` | Optional provider label; does not select a transport or account |
| `selectable` | Defaults to `true`. `false` removes a route from new model choices without changing its execution authority |
| `protocol` | `responses` (default) or `decisions`; an agent step accepts only `responses` |
| `decision_bound` | Required for admitted Decisions inference; absent keeps the route visible but refused |
| `supports_images` | Defaults to `false`. Admits validated inline user images on a gateway Responses route with an admitted native tariff window |
| `thinking_enabled_by_default` | Defaults to `false`. Enables reasoning by default in the Responses model profile |
| `supports_forced_tool_choice_with_thinking` | Defaults to `true`. Set `false` when the provider rejects forced tool choice with thinking enabled |
| `send_reasoning_ids` | Defaults to `false`. Sends typed reasoning IDs so LiteLLM can resume a tool call after reasoning |

Use `selectable: false` to stop offering a model without invalidating published
graphs, saved entry choices or admitted runs. The catalog retains its descriptor
so saved selections remain readable. Replace the model before publishing a new
graph revision. The installation default must remain selectable.

## Acceptance reviewer selection

`TASKONAUT_ACCEPTANCE_REVIEW` optionally sets the independent host acceptance
reviewer's primary selection and an independent fallback selection. Both use the
same `ModelSelection` contract as graph nodes. Omit the setting to keep the
existing source-model behavior without a fallback. Replace the placeholder aliases
with declared routes:

```json
{
  "primary": {"model": "YOUR_GATEWAY_ALIAS", "effort": "low"},
  "fallback": {"model": "YOUR_FALLBACK_ALIAS", "effort": "medium"}
}
```

`fallback` is optional; without it no fallback attempt is dispatched. Each
selection must name a declared `responses` route, its effort must be admitted by
that route (`supported_efforts`), included-only routes require an explicit effort,
and the fallback model must differ from the primary. The host pins the selection
when it assigns the reviewer and carries the exact primary and fallback efforts
through the reviewer turn, provider request and context compaction. Fallback uses
the existing broker route, actor role and budget/credential admission.

## Decisions routes

The Decisions protocol has no output-token field on the wire, so a route that
declares `"protocol": "decisions"` is not admitted by name. It stays visible in
the catalog, and every inference attempt is refused before a provider request
until its `decision_bound` states exactly one documented paid ceiling for one
exact gateway, virtual key and model. Replace the model placeholder with a
gateway ID that serves Decisions for this key, and the digest placeholders with
the verified 64-digit lowercase hexadecimal hashes.

An output-priced provider declares the gateway's documented
`max_output_tokens`, which may not exceed the installation's admitted output
ceiling. A provider that charges only input and reports free output declares
its documented `max_input_tokens` instead; the budget reserves that input and
records the reported output tokens without treating them as zero. Do not omit
the ceiling or copy an example number over the provider's own documentation.

```json
{
  "alias": "classifier",
  "model": "YOUR_DECISIONS_MODEL",
  "transport": "litellm",
  "protocol": "decisions",
  "roles": ["admin"],
  "decision_bound": {
    "gateway_sha256": "SHA-256 of the normalized gateway URL",
    "key_sha256": "SHA-256 of this virtual key",
    "model": "YOUR_DECISIONS_MODEL",
    "max_output_tokens": 256,
    "evidence": "Documented capability reference supplied by the gateway owner"
  }
}
```

For a free-output model, state the input ceiling and the exact provider model
ID the response must echo when the gateway routes under a qualified ID:

```json
{
  "alias": "jev",
  "model": "typesafe/jev-1.14.0",
  "transport": "litellm",
  "protocol": "decisions",
  "roles": ["admin"],
  "decision_bound": {
    "gateway_sha256": "SHA-256 of the normalized gateway URL",
    "key_sha256": "SHA-256 of this virtual key",
    "model": "typesafe/jev-1.14.0",
    "response_model": "jev-1.14.0",
    "max_input_tokens": 65536,
    "evidence": "https://docs.typesafe.ai/models.md"
  }
}
```

`model` must equal the route's gateway model ID. `response_model` is optional
and defaults to `model`; it names the exact versioned provider model the
response must report, so an alias or another version cannot answer in its
place. `gateway_sha256` is SHA-256 of the gateway base after removing every
trailing slash and then a trailing `/v1`; credentials, query and fragment are
not part of the digest. Rotating the key or changing the gateway requires a new
bound; the old one does not transfer.

Decisions requires a standing budget of at most 10 USD. An input-only bound is
admitted only when the route's tariff sets `output_usd_per_million` to 0 and
`max_input_tokens` fits the budget's own input ceiling; a non-zero output
tariff refuses the route before dispatch. An output-priced bound requires a
positive output tariff and is capped by the installation's output ceiling. The
budget reserves the declared ceiling before dispatch and limits the full JSON
request to 131,072 bytes or a smaller configured Decisions byte bound.
Only typed choice questions with 2–64 unique values are admitted, and retries,
fallbacks, tools and free-form output are refused. The request accepts text
only: images, media and the `Typesafe-Danger-Zone-*` long-context opt-in are
refused, so the provider's default request context applies. A choice question
may omit `instructions` or send an empty string; when present, `instructions`
is limited to 8,192 UTF-8 bytes. A refused question is an explicit refusal,
never a substituted choice. A response must name the bound's model. An
input-only route must also report nonzero input and output usage, with input
within the bound. The default model and inference-acceptance qualification
remain on the `responses` protocol.

Adding a Decisions tariff alias to an existing installation changes the
protected operating grant. Follow [Amend one operating API
allowance](../deploy/docker/README.md#amend-one-operating-api-allowance); do not
edit a running environment variable.

In an existing **Decision** step, select the model under **Task**. Use
**Add choice** to define a criterion and its destination. See the
[decision guide](../../docs/en/FLOWS.md#add-a-decision-choice).
In a serial root process, `kind: "decision"` routes the original request
text. The node does not send results from earlier
nodes, steering messages, or attachments. For example, a node using the
`classifier` alias is:

```json
{
  "id": "classify",
  "kind": "decision",
  "label": "Choose a support queue",
  "selection": {"model": "classifier"},
  "instructions": "Choose the queue that owns this request.",
  "choices": {
    "billing": "Invoices and payments",
    "technical": "Product errors"
  },
  "outcomes": ["billing", "technical"]
}
```

Give each choice one edge. The node makes one Decisions request per visit and
selects only the returned choice from the declared list. It sends text, not
attachments, and has no tools or reasoning effort. An unavailable route,
mismatched key bound, refusal or invalid choice stops the visit without
following an edge. A choice selects work; it does not authorize a connector
operation, a write or a merge.

Application roles such as `admin` and `member` grant route access; graph nodes
assign task responsibilities. Naming a node or alias `reviewer` does not grant
trusted acceptance or another account's authority.

Gateway routes require the installation's `LITELLM_API_BASE` and
`LITELLM_API_KEY`. Inject credentials through the installation's secret handling;
do not commit them in route JSON or put them in command-line arguments. Whether
the gateway reaches an API key, a paid subscription or provider credit is
gateway configuration; a working gateway route does not prove which upstream
billing arrangement the gateway uses.

## Agent graphs and reasoning effort

Administrators open **Processes** in the sidebar to configure agent graphs
(`#settings/agent-graphs`). Create nodes, select each node's model and supported
effort, write its instructions and choose its callable tools. The editor also
offers connector, workspace-command, condition and wait steps. Each step has
literal, prior-output or run-context input bindings, declared output fields and
bounded visits, inference requests and execution time. The SDK compacts history
at 75% of the selected model's input window. An optional global
`max_input_tokens` or a step's `context_tokens` can lower that trigger.
Neither can shrink the native financial reserve.
No global request-byte cap interferes. Connect every declared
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
execution is refused. The subworkflow step exposes `max_attempts` and a `rework`
switch only on a terminal mapping whose outcome is `failure`. The switch marks an
authored substantive negative; technical failures and timeouts stay terminal.
A section that can perform an external write (workspace command, write-capable
deterministic step, connector write or non-read builtin) is refused rework and
stays terminal; the updated write belongs after the confirmed segment. At the
attempt limit the step follows its failure outcome, so editing rework adds no
graph edge or cycle. Financial budgets and grants are not graph fields.
Engineering goal details own target/effect bounds, deadline, acceptance policy and
runtime evidence requirements; these narrow existing authority rather than grant
access. Automation forms own schedules and pin a published graph revision. Output
declarations name fields; they do not define an arbitrary JSON Schema contract.

The native `TurnWorkflow` executes each admitted graph. A graph with several
edges for one source outcome, declared `artifact_outputs` or explicit `needs` is
a root DAG: the durable frontier activates the entry node, then every declared
target of a completed visit's selected outcome, including several different
targets from one source/outcome group. Ready root visits run concurrently within
the bounded root concurrency. `needs` only gates an already activated node and
never starts its producer; a need with no artifact IDs waits for the producer's
confirmed completion, and an unmet need leaves the visit pending. When no visit
is ready and a need stays unmet, the run is blocked instead of completed. A DAG
must be acyclic, cannot run as a nested subworkflow, declares no result contract
and uses no legacy output-reference bindings. Use a condition with a declared
launch parameter to select an outcome without a model call. For example, a
required `task_kind` parameter with `bug` and `feature` choices can route bugs
through diagnosis and its evidence gate while features skip diagnosis. Only
conditions, evidence gates and agent nodes run in the DAG. Agent nodes may call
only explicitly pinned read-only connector operations and `graph_write_file`
or `graph_read_file` for declared files. Connector defaults and agent context
remain disallowed.

A declared file output is written only through `graph_write_file` from bounded
UTF-8 text (`.txt`, `.md` or validated `.json`), without workspace access. The
consuming visit reads it only through `graph_read_file`, which accepts a file
resolved from that visit's `needs`. The value must equal the artifact ID stored
in the producing visit's confirmed `NodeResult` and listed in its `artifacts`,
matched to that visit's creation receipt for the same run, visit, session, turn
and digest. A name, a sibling visit or any other file cannot substitute. Agent
nodes use Pydantic AI. Outside DAG execution, registered connector and workspace
operations and bounded conditions run as Temporal Activities without entering the
agent iterator.

Published revisions authored before these fields remain strictly serial: they
keep their cursor, handoffs and backedges, including self-cycles and
return-to-review cycles, under the finite visit, transition, model-step,
physical request, tool-call and deadline budgets. Arbitrary condition
expressions remain unsupported. A node returns a structured declared outcome;
prose cannot invent a destination.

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

The model catalog lists authorized routes that the gateway still offers. For
LiteLLM Responses, each route's `supported_efforts` determines which SDK efforts
the user can select. Verify each effort through the gateway before enabling it.
Included-only routes require an explicit effort, even as a fallback. Metered
routes can use the provider default unless the node requires a specific effort.

Gateway Responses routes declare their provider-specific response capabilities
explicitly instead of relying on a model name. Verify each capability through
the gateway before enabling it. A route whose provider does not support forced
tool choice with thinking sets `supports_forced_tool_choice_with_thinking: false`;
an evidence decider on that route must explicitly select `none` because it must
record a decision first. With `send_reasoning_ids` enabled, Taskonaut keeps
reasoning separate from assistant text so LiteLLM can return it with the tool
result. The graph still validates the structured node result. Image input
requires both `supports_images: true` on the route and an admitted native tariff
window.

A route's `supports_forced_tool_choice_with_thinking: false` also lowers a
`tool_choice: required` wire request to `auto` when the selected effort is not
`none`, matching the Responses model profile; explicit forced tool dictionaries
remain untouched and fail closed.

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

## Provider credentials

Taskonaut runs no provider OAuth flow, imports no browser or CLI credentials and
has no subscription login, status or logout command. Provider access, including
an OpenAI subscription used by the gateway, is configured only at the gateway.
A route and its catalog listing do not prove which upstream billing arrangement
the gateway uses; qualify that separately if it matters.

Subscription credential files left by an earlier version stay on disk and are not
read, refreshed or deleted by the product. API keys, access tokens and refresh
tokens must not enter conversations, browser state, logs or agent computers.

## Evidence and accounting

The broker retains the configured route and request-admission fences. Usage
recorded earlier with provider `openai_subscription` remains attributed to that
provider; unavailable monetary cost remains unknown rather than becoming zero.
The public billing request-source projection exposes `provider` as `litellm`,
`openai_subscription` or `null` when unknown. An unrecognized stored provider
value is not exported as a new transport. Known API zero remains zero; missing
cost and token observations remain null. Recorded subscription usage is not an
API USD charge, and token consumption does not establish remaining subscription
quota. No quota collector or conversion from subscription tokens to USD is
implied. Those historical rows stay readable; no new subscription route is
configured.

A route whose `transport` is not `litellm` is rejected while the configuration
is read: `Direct subscription routes are retired; configure the provider as a
model at the LiteLLM gateway`. No enrollment path exists, and no previously
stored subscription credential is read.

Offline SDK and mocked transport checks establish request conversion and failure
handling, not account availability or a working paid route. Qualify a configured
route separately with an authorized request and explicit cost limits.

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

Every request has one `http.request` completion log. A client disconnect or
cancellation propagates without an incident and has the fixed `outcome`
`disconnected` or `cancelled` in the log and `taskonaut.http.outcome` on the
span. Its log contains a status only if the response started. A started 5xx
response retains error span status; otherwise the interruption does not mark
the span as an internal error.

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
