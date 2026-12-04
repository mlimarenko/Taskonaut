# Architecture and execution

Taskonaut composes Pydantic AI **2.59.0**, Harness **0.59.0**, Temporal, isolated workspaces and
LiteLLM. Versions are pinned in the root `uv.lock`. The application supplies
identity, authorization, admission, presentation, accounting and storage policy.

```mermaid
flowchart LR
  User[Web chat or verified channel message] --> API[API: authorize and save input]
  API --> DB[(PostgreSQL)]
  Coordinator[Coordinator: dispatch and reconcile] --> DB
  Coordinator --> Temporal[Temporal workflows]
  Temporal --> Worker[Worker: Pydantic AI and Harness]
  Worker --> Model[LiteLLM Responses API]
  Worker --> Computer[Isolated workspace and shared computer]
  Worker --> Services[Authorized connected services]
  Worker --> DB
  Worker --> Objects[(Private object storage)]
  Broker[Broker: shared ownership and accounting] --> DB
  DB --> API
```

## A turn

1. For external messages the channel adapter verifies the sender and source
   before submitting an `InboundEvent`. The API checks current identity, conversation visibility and account grants,
   then records input with a deduplication identity. Queued input remains durable.
2. The coordinator starts or signals the conversation's Temporal workflow. Temporal
   alone resumes active execution; a snapshot reader never starts a second agent.
3. The workflow uses the SDK's public iterator. Harness supplies coding, planning,
   skills, compaction, questions and delegation. New workflows route model,
   computer and control activities onto separate queues without changing old histories.
4. Activities recheck authority. An approved tool cannot restore a revoked grant.
   Unknown external effects retain durable receipts; automatic retry cannot silently
   repeat an uncertain write. Credentials remain on trusted host services.
5. Accepted answers and deferred questions are saved before workspace settlement.
   Runner settlement checks the existing scoped workspace and warns if availability
   cannot be verified. Saved downloads remain separate from runner storage; no
   filesystem snapshot or replacement is created by settlement.

`native/src/taskonaut/agent.py` composes the agent; `workflow.py` owns the workflow
adapter, and `worker.py` registers it. `product_*` modules adapt canonical product
services. `app/` contains those shared services and historical data formats.

## Retained source reads

Provider-owned finite `SOURCE_KINDS` catalogs classify GitLab/YouTrack/IronRAG
operations. After the real admitted connector returns successfully,
`product_connector_execution.py` captures the actual result on the native owning
event loop before returning it to the model. Setup calls without admitted
`RunContext` identities and model reasoning/private tools do not create captures.
Provider projections preserve observed revision, scope and original coordinates
where supplied. Requested query/arguments and host-selected scope are separate
from returned content; locators are claims, not publisher authentication.

`source_captures.py` redacts known credentials, including nested keys and query
text, before serialization or clipping. GitLab textual base64 file bodies are
decoded before redaction; unsupported binary content is unavailable. Captures use
the existing encrypted immutable ObjectStore and Artifact index. Host-keyed
deterministic UUIDs bind source turn/run/call and immutable observation; random-ID
model artifacts cannot assert host provenance. Redelivery deduplicates identical
observations. Changed observations add immutable versions while the action reader
keeps its first observation and discloses later observations, not live freshness.

`TASKONAUT_SOURCE_CAPTURE_BYTES` defaults to 524288 bytes per serialized capture.
`TASKONAUT_SOURCE_TURN_BYTES` defaults to 4194304 bytes and
`TASKONAUT_SOURCE_TURN_CAPTURES` to 64 observations across a root turn and its generated
assignments. Metadata and query bytes count toward the budget. Indexed SQL
aggregates and a write fence on the existing root Turn serialize final admission
across workers. No SQL lock spans object I/O; denied admission can leave an
encrypted unindexed orphan. Preflight capacity checks avoid repeatedly storing
over-budget results. Clipped captures report `budget_exhausted`; captures that
cannot fit metadata or count admission remain unavailable, without an invented
per-action reason. There is no migration, backfill or process-local budget cache.

The existing activity GET authorizes the session and generated assignment.
The capture reader checks saved original admission/current account policy before
object I/O, validates the host index and object integrity, resolves fresh local
read credentials, then rechecks requester and source authority after I/O. It does
not invent a running scope, call a connector, resume a workflow or contact a model.
Original-requester-only retrieval is stricter than generic shared action payloads.
Reserved capture Artifacts never enter generic file listings/downloads, workspace
outputs or Slack deliveries. Search snippets, unavailable body states, complete
returned windows, retention clipping and whole-source coverage remain distinct.

## Connector execution and answer settlement

`product_connector_execution.py` owns canonical connection execution: worker
threads, transport locks, request authorization and cancellation draining. Native
authorization checks run on the calling event loop. Connection tools, GitHub
publication/bootstrap and Slack file ingress use this module. Read results can
require a fresh grant check after the request; confirmed writes retain their
evidence even when authority changes during the request.

GitLab and YouTrack connector effects keep their host-bound run/call/input,
selected grant and original product authority in the existing encrypted
`Effect.resolution`. The fingerprint and effect ID are unchanged. A conditional
SQL update commits `reserved -> dispatch_claimed` immediately before POST/PUT/PATCH/DELETE.
Only the winning worker may send; a crash between claim and send leaves
uncertainty, not a replayable reservation. Historical unbound receipts cannot
acquire dispatch authority retrospectively.

GitLab has one account-wide grant derived from explicit full-account consent,
the selected credential authority and policy revision. Provider project lists
are not part of that grant or the runner workspace domain. Finite-scoped saved
GitLab credentials fail closed until explicit reconnection. Fixed-origin API
operations reuse this connector owner and ledger; credentials and CI-variable
values are redacted in retained argument, dispatch and acknowledgement evidence.

Provider helpers validate acknowledgements and exact-ID readbacks separately.
Native confirmation uses stored observations, not a returned tool dict. Readback
records outcome, basis, time, host issuer, non-atomicity and attribution limits.
Current authority is checked before requests and after GETs; a received write
acknowledgement can still be retained after revocation.

`POST /api/effects/{effect_id}/reconcile` revalidates requester, original turn and
current account grants, resolves fresh read credentials and uses only GET. It can
observe an ended turn's blocked or paused goal without resuming it. Current
contract, generation, input, role and grant bindings still apply; this explicit
read is not another execution attempt. Conditional evidence updates preserve
dispatch, acknowledgement and manual annotations. Reconciliation never retries
a mutation or guesses a missing creation identity from matching content.

`answer_settlement.py` owns result acceptance and completion after failure or Stop.
Runner settlement checks current authority and the workspace binding around an
availability observation. `Database` and Temporal activities forward settlement
calls; `workspace_recovery.py` validates retained workspace identity on recovery
preparation. Historical computer capture and automatic restoration are disabled.
See [prepared runner workspace continuity](pydantic-workspace-recovery.md).

## Engineering acceptance

`AcceptanceService` owns candidate admission and immutable acceptance evidence.
The authenticated goal root run submits retained material through
`submit_acceptance_candidate`; it cannot supply an issuer, reviewer, trusted
provider snapshot or verified flag. The candidate binds the originating session,
goal generation, phase, input and root-run/tool identity. Its accepted-answer
fingerprint and admitted implementing-agent identities are retained at settlement.
Git subjects identify an installation, project and exact commit; research subjects
identify immutable report/evidence objects without a synthetic Git SHA.

The owner admits acceptance policy with the engineering contract. Source/runtime
policy selects one GitLab grant, project, ref and pipeline source, plus optional
extra required check names. GitLab 19.2 or newer is required for the canonical
`trigger_jobs` API. The existing GitLab adapter verifies the current ref head,
selects the newest applicable exact-SHA pipeline and reads its complete current
job/trigger-job inventory. `CanonicalConnectorExecution` checks current authority
before each request and after read results. Provider non-`allow_failure` checks
are required; explicitly named extra checks must exist. Source acceptance exempts
unstarted manual RELEASE-stage actions. Downstream trigger summaries must be
present and successful when a downstream pipeline exists. This is not a recursive
inventory of downstream jobs. Missing, partial,
malformed or unknown evidence blocks acceptance. Observation start/end times are
retained; this does not lock the provider against a later retry or ref movement.

`AcceptanceWorkflow` advances durable dispatch outside the goal dispatcher's
two-second reconciliation tick. `DelegationService` admits exactly one assigned
reviewer using the original delegated authority and grants. Its ordinary
`TurnWorkflow` runs a dedicated native review agent without a computer, general
connector tools, delegation, account controls or goal-settlement tools. Database,
agent and activity boundaries enforce this role. It can read only pinned material
objects and files/trees in the selected project at the candidate SHA, then submit
its own structured opinion. An ordinary child is an implementer, not a reviewer.
Only the assigned review turn's settled accepted answer can mint a review receipt.

Objects are written before SQL pointers and integrity-checked on reads. Native
v25 stores immutable submissions/receipts separately from mutable dispatch state;
deterministic workflow, reviewer and receipt identities recover retries and lost
acknowledgments. `Goals` alone writes completion after rechecking authority,
generation, deadline, Stop, newer input, original grants, unresolved implementing
effects and reviewer answer identity. Provider/model and object-store work runs
before the final goal lock. Review usage is accounted once with settlement.

### CI notifications and deferred permissions

`POST /api/sessions/{session_id}/goal/acceptance-ci-notifications` accepts an
authenticated wake hint from the original requester or their currently verified
linked sign-in, using the same `answer_actor` owner as deferred answers. Session
visibility or native administrator status alone does not authorize notification.
The body names `submission_id`, `input_id`, `project_id`, `ref`, the full `sha`
and a stable `request_key`. It cannot supply a provider status, review, grant or
runtime observation. The selected immutable candidate and current acceptance
authority must match before the server retains or sends a wake.

Bodies are limited to 4096 bytes. The existing encrypted `Event` ledger retains
at most 32 notification identities per originating turn. A receipt expires one
hour after candidate admission or at the earlier engineering deadline; retries
cannot renew it. A conflicting body returns 409. The server commits the receipt
before attempting the `AcceptanceWorkflow.ci_changed` signal, with a three-second
transport bound. A 202 receipt acknowledges durable admission, not signal delivery
or CI success. The same delivery may retry the wake after an uncertain response.

The workflow deduplicates receipt IDs and snapshots its wake generation before
each activity. A signal during provider I/O forces another observation. An early
notification is covered by the initial observation; deterministic pending dispatch
and the existing 15-second durable timer recover missing signals. There is no
second polling scheduler. Each advance rereads the actual provider under current
credentials and existing authority fences. A source/manual-release result does
not authorize launching a release.

Permission replies remain `/api/sessions/{session_id}/answers`: the pending
conversation defines the exact questions and approval IDs. `Database.resume`
retains approved or denied deferred results before dispatch, fingerprints the
answer, reserves one continuation and rejects conflicting retries. Current
requester, original grants, Stop and engineering deadlines still fence admission
and execution. A CI wake cannot answer a permission request.

Research policy names owner coverage items. `ResearchReport` in acceptance's
contracts separates sourced facts from hypotheses, limitations and gaps. Stable
source IDs resolve through `evidence_index` to the submission's immutable evidence
objects. The host pins each source's `evidence_object` in the stored report, binding
the version to its actual source bytes. Unavailable sources retain reasons, never
invented bytes. Source locators
and provenance are implementer claims, not authenticated provider observations.
Only facts with available supporting sources can claim owner coverage. Missing
owner items, unknown items or gaps affecting required coverage block settlement.

The report object's identity is its version. Admission registers those same JSON
bytes as a deterministic Artifact in the originating session, transactionally with
the submission. Existing session-file listing/download authorization serves it;
there is no new report store, ingestion endpoint or public evidence route. The
typed goal acceptance summary retains the report and its private artifact URL.

For research only, `read_acceptance_material` records immutable `AcceptanceRecord`
read receipts after ObjectStore integrity succeeds and current assigned-reviewer
authority is checked again. Their keys bind the submission, reviewer turn, report
version and material object. Settlement re-reads the pinned report and every
source object cited by any fact, including facts outside owner-required coverage,
and checks those receipts before minting research coverage.
An accepted coverage opinion alone cannot substitute for reads. Object I/O stays
before the final Goals authority lock. Superseded inputs and versions cannot reuse
the old receipts. Research needs no Git SHA, provider request, MR or deployment.

For `taskonaut:self`, runtime policy pins the target, artifact and source SHA.
The [operator verification command](runtime-verification.md) admits a private
observation; the host checks the retained artifact's size and digest.
Ordinary goals retain their existing completion behavior. The typed goal API exposes the bound candidate,
pending state, blockers, advisories and immutable receipt references.

## Roles and data

Production retains API, coordinator, broker and worker roles. They use the same
image and environment installation, but own different leases and responsibilities.
Startup verifies role contracts and current database ownership. The release
controller retires all source owners before publishing incompatible contracts.

The worker also owns authenticated computer and browser commands and the shared
display stream. The split proxy routes `/api/sessions/{id}/computer`,
`/api/sessions/{id}/browser` and `/api/sessions/{id}/computer/stream` to that
existing role; the API role rejects those same route families. Other session
routes, including browser-login answers, remain on API. The worker uses the
assigned runner; API and broker do not need a Docker socket.
HTTP identity/CSRF checks and WebSocket origin, authority and human-control fences
remain on their original endpoints. Streams close on the worker's existing
quiescence signal before retirement. Standalone uses the same handlers in process.

The existing product keeps its canonical PostgreSQL schema, identities, sessions,
permissions, accounting and original encryption key. Native execution uses a
separate explicitly provisioned schema, key, object prefix and Temporal queue.
Historical records and original objects remain readable. The reserved source queue
(`taskonaut-original-v1`) is an unserved identity in this image: no worker polls it,
and old workflow histories are neither replayed nor rewritten into native executions.

A local trial has its own SQLite accounts and data, plus a local Temporal server.
That configuration exists for first use and development. It cannot accidentally
bootstrap replacement users inside an existing product installation.

The frontend is `native/web`, using `frontend/components/ui` and `frontend/theme.css`.
Its generated build is served from `native/src/taskonaut/static`. The wheel includes
both the runtime and shared `app` package, so it works outside this checkout.

See the [deployment contract](pydantic-deployment.md), the
[prepared runner contract](../../images/runner/README.md), and the
[user guide](usage.md).
