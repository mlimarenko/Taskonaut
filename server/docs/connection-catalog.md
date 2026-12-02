# Connected-tool catalogs

Taskonaut discovers connected tools through Pydantic AI's local `search_tools`
capability. Selected connections remain available, but their full schemas are
deferred until a search reveals matching tools. The model can discover additional
tools later in the same turn. Canonical GitHub connections expose one
`github_<operation>` definition across the selected repositories. Native workflows
and search tools take `repository` or `repository_id`; other provider reads retain
their `owner` and `repo` inputs. The server resolves each call to an admitted grant.
Native workflow dispatch reconstructs local schemas without GitHub MCP discovery.
Provider reads retain live provider schema validation.

Each target retains its allowlist, read-only policy, and approval requirements.
Shared write validation resolves the target before reserving an effect, so an
approval request does not leave a pending write. Recorded connection-prefixed
calls retain their original repository, schemas, approvals, and receipt identity.
Token-backed noncanonical accounts retain their connection-specific tool names.

A provider identifies an adapter, not an account. Each named connection has its
own instance ID, credentials and policy. A grant identifies the access admitted
from that instance, such as one repository or library. A graph node can pin an
operation to its grant; if two selected grants permit the same operation, an
unpinned explicit tool reference cannot choose one by list order. Renaming a
connection changes its display name, not the grant. Replacing its credentials
requires fresh consent; it does not transfer the old grant to the replacement.

The local search path is intentional. Provider-native search can still upload the
entire deferred corpus on every inference request. Taskonaut sends the local search
tool and the revealed definitions instead; ordinary workspace tools retain their
existing loading behavior.

## Schema reuse

Each worker keeps a bounded, in-memory catalog containing tool definitions and
retry limits, without credentials, live transports, executable tools, or validators.
The key includes the complete admitted turn scope: actor, turn, model, visibility,
surface and grant snapshots. Delegates with that same scope can reuse it.

Canonical product catalogs containing GitHub additionally reuse definitions across
turns in the **same session**. This is an explicit opt-in for Taskonaut's adapters:
their REST/publication schemas are fixed, and GitHub read schemas come from the
selected account. Their definitions do not depend on a turn ID. Every other
admitted identity/authority field remains in the key, including actor, product identity version, model,
visibility, surface, delegation provenance and complete grant/policy snapshots.
Arbitrary provider catalogs and catalogs without GitHub retain the turn key.

Every canonical catalog listing checks the current running turn and account
authority before returning definitions, including cache hits and after discovery
awaits. Failed authorization evicts the shared entry. Execution reconstructs the
current turn's validators and publication closures; approvals, effect receipts,
credentials and provider transports are never reused across turns. Credential
refresh and provider permission checks still occur when tools execute.

Entries expire after five minutes and the cache is limited to 32 catalogs and
16 MB of serialized definitions. Concurrent discovery of the same scope shares
one load. Failed or cancelled loads cannot publish a partial catalog. A new worker
can reconstruct an empty cache normally.

The SDK still records its normal discovery activities at each model step; a cache
hit avoids provider discovery inside that activity. This does not eliminate all
Temporal serialization or activity scheduling overhead.

## Execution and authorization

Provider construction and credential access stay inside Temporal activities.
Replay consumes the recorded results without contacting a provider.

Execution reconstructs only the selected connection's native tools and validates
arguments against the live definition. A changed schema, approval kind, metadata,
or removed tool fails closed and invalidates the cached catalog. Application
authority checks and native provider permission checks remain in place. A cached
schema never grants permission to execute a tool.

Catalogs with custom argument-validator callbacks bypass caching so their live
hooks remain visible to the SDK. Providers are not held open between activities.
The cache supports the stable connection catalogs wired by Taskonaut; it is not a
general cache for arbitrary context-dependent tool preparation.

## Exposed operation surface

A connection exposes only what the finite `app.connectors.TOOLS` registry defines
for its provider. Catalog construction iterates that registry, drops operations
of another provider and drops writes on a read-only grant. An operation name
outside the registry is refused before provider dispatch, so a connection never
becomes a proxy for the provider's whole API. Account grants, project and library
scope, `excluded_tools` and `read_only` narrow exposure and dispatch.

The default read-only graph also requires an explicit mechanical classification.
An operation that may call a model cannot use this execution path until its
inference is accounted for. A connected badge does not establish tool access.

`app/youtrack_tools.py` defines nine YouTrack operations: `youtrack_issue_search`,
`youtrack_issue_read`, `youtrack_issue_create`, `youtrack_issue_update`,
`youtrack_issue_comment`, `youtrack_article_search`, `youtrack_article_read`,
`youtrack_article_create` and `youtrack_article_update`; `youtrack_context_read`
collects bounded context facets. IronRAG exposes `ironrag_search_documents` and `ironrag_read_document` for
one allowed library. A grounded answer operation is deliberately absent because it
needs its own execution and budget contract. An IronRAG MCP catalog must advertise
`list_libraries`, `search_documents` and `read_document` in a single page, and those
tools must carry no output schema; otherwise the connection fails closed rather
than exposing whatever else a server lists.

YouTrack writes are `youtrack_issue_create`, `youtrack_issue_update`,
`youtrack_issue_comment`, `youtrack_article_create` and `youtrack_article_update`.
Each requires the exact canonical project in this connection's scope, an
engineering contract that allows the effect, and the shared target claim; success
requires exact readback of the supplied fields or comment. Article update
additionally requires the exact `before_image` returned by
`youtrack_article_read`; article create returns the `before_image` for a later
guarded update. The read/check/write sequences are not atomic compare-and-swap,
so a concurrent writer can race them. Canonical
product grants record `require_approval: false`; the engineering contract's allowed
effects and connection policy remain the authoritative gates.

### Piping MCP

Connect the HTTPS endpoint ending in `/api/v1/mcp` and a token issued in
Piping. Taskonaut checks the connection with `tools/list`; it does not call
an inventory or playbook tool during enrollment. Reconnect an old
inventory-only instance explicitly. Its previous consent does not grant MCP
access.

Select the connection in the session or flow. Use the current connection
grant explicitly in the agent node's tools. A flow can name one Piping grant;
default-all does not add Piping. For example:

```json
{"kind": "connector", "operation": "piping_mcp", "grant_id": "<current grant ID>"}
```

The agent calls the scoped tool with `{"method":"tools/list"}`.
Piping returns the tool names and input schemas for that token. Continue
with the returned `nextCursor` as `cursor` if present. Invoke a tool with
`{"method":"tools/call","name":"<returned name>","arguments":{...}}`.
Taskonaut does not keep a second list of allowed tools, targets or actions.
Set and revoke those permissions in Piping. The token stays on the trusted
worker.

If the run has an engineering contract, the selected grant must be an allowed
target. Listing tools needs `read`; a call that Piping interprets needs all
effect allowances because Taskonaut does not classify Piping's tool names.

Piping also owns the preview, approval and run status of its playbooks.
Taskonaut does not repeat a dispatched MCP request after a lost response.
Check the outcome in Piping before starting another action.


SonarQube uses a dedicated user token with Browse permission. Explicit
account-wide consent creates one account grant; the grant is read-only unless
enrollment also carries explicit `write: true` consent. `sonarqube_projects`
lists visible projects; `sonarqube_project_status` reads the quality gate metric
and fixed measures for one exact key on the requested or default branch.
`sonarqube_quality_gate_select` assigns one quality gate, named exactly as the
provider reports it, to one exact project and `sonarqube_project_exclusions_set`
replaces one allowlisted exclusion setting (`sonar.exclusions`,
`sonar.coverage.exclusions`, `sonar.test.exclusions`) on one exact project. Each
write sends one POST to its fixed endpoint and confirms the result by readback.
Exclusion patterns are sent as the provider's repeated `values` parameter and
must read back exactly, in order, as the project's own value; an inherited value
is a conflict. Any mismatch is a conflict and is never retried. No other
endpoint, method or setting key is accepted, and a token without the provider's
administration right is rejected. The connector does not claim an analysis
timestamp or expose findings, scans or general administration.

## GitLab account authority

Connect GitLab with an explicit HTTPS installation URL, the owner's selected
existing credential and `account_scope: "full"`. This authorizes projects the
connected account can access now or later, project creation and account API
operations. GitLab's actual permissions, Taskonaut's connection policy and approval
requirements remain authoritative. Credentials stay on the trusted worker.
The connected account is verified through `/api/v4/user`; Taskonaut never substitutes
an operator credential, impersonates another user or enables an admin fallback.

There is one grant for the selected account revision, not one grant per project.
Listing or creating projects does not change `RunScope.workspace_key` or require
a different prepared runner. Reconnecting, changing policy or changing the actor
still fences the old authority. Saved GitLab project lists are not converted:
they cannot execute until an administrator reconnects with account-wide consent.
Explicit YouTrack project IDs and IronRAG library refs retain their separate scopes.

## YouTrack project access

YouTrack enrollment accepts exact internal project IDs or all projects visible
to the connected account. An exact project grant allows reads and guarded
creation and updates of articles in that project, subject to the read-only policy
and provider permissions. Creating, editing or commenting on issues is available
only with account-wide enrollment and explicit `write: true`. Without that
consent, account-wide enrollment is read-only, including for articles.
Search resolves one visible project at a time and checks the project ID of
each returned issue or article. Its pages are not a project-list snapshot.

The existing `gitlab_<grant-prefix>_` tool namespace includes:

- `api_read`: `path` relative to the configured `/api/v4` root and optional
  `params`. GET only. Returns `data`, `next_arguments` and pagination coverage.
- `api_write`: `method` (`POST`, `PUT`, `PATCH` or `DELETE`), `path`, optional
  `params` and optional JSON-object `body`. For example, `POST /projects` with
  `{"name": "My project", "path": "my-project"}` creates a project within the
  connected account's GitLab permissions, without a preexisting project grant.

Neither tool accepts URLs, custom headers or authentication overrides. Path
traversal, impersonation parameters and redirects are refused. Responses and
retained action evidence redact credentials, CI-variable values and opaque
general API file content; use the existing repository-file tool for textual
source reads. That tool projects the provider's base64 body once in its owning
connector: the result and the retained source capture carry the same bounded
UTF-8 text with the observed project file path, pinned ref, commit, blob, size
and content digest, and a body that is not UTF-8 text is reported unavailable
instead of as a readable transcript. The original request is sent once, not
replaced by its redacted evidence projection.

For a vulnerability count, resolve the project through the selected GitLab
account and identify the image and exact pipeline job before reading its raw
Trivy image report. Use `trivy_intake` with `include_findings: false` for the
count; the default returns package findings as well.
`summary.unique_cves` counts distinct CVE IDs, including recorded CVE aliases.
`summary.unique_advisories` counts primary scanner IDs. Neither is a count
of package findings.
Use the artifact URL, source revision, scan date and image digest to cite the
count. Unknown or stale vulnerability database metadata does not establish
current coverage. When a deployed digest is supplied, `target.applicability`
distinguishes a match from a mismatch, even in the compact view. A missing
report does not mean zero findings.

API mutations use the same permanent Effect dispatch claim as specialized
writes. A 2xx response confirms acceptance of that exact HTTP request, including
its status code; it does not prove resulting state or asynchronous completion.
A lost acknowledgement stays unknown. Redelivery returns the original effect
instead of sending another mutation. Reconciliation can retain a received ACK
but does not guess a missing resource identity or replay a request. Because an
opaque API mutation can deploy or delete through POST as well as DELETE, an
engineering contract must allow `write`, `publish`, `deploy` and `delete` for
that account grant. Specialized tools retain their narrower effect contracts.

## GitLab merge and release

Selected GitLab grants expose these finite operations through the admitted
`gitlab_<grant-prefix>_` SDK tool namespace. Both writes require write-capable
credentials and an explicit `publish` effect in an engineering contract.
Existing requester, role, input, session and grant fences apply to every HTTP call.

- `merge_merge_request`: `project_id` (canonical numeric string), `iid` (positive
  integer), `sha` (full lowercase 40/64-character SHA), `ref` (source branch),
  `target_branch`, `source` (pipeline source), `pipeline_id` (positive integer).
  The selected project's current MR must be open, have that exact head and refs,
  and have the same source and target project. Fork MRs are refused. The latest
  observed exact-SHA/ref/source pipeline must match `pipeline_id`, be successful,
  have complete job/trigger pagination and at least one required successful check.
  Required downstream summaries must also be successful. The MR is re-read after
  CI observation; the only PUT body is `{"sha": "<exact head>"}`. GitLab enforces
  branch protections and approvals. There is no scheduled merge or bypass.
  The receipt reports `sha` and the provider's `merge_commit_sha` separately;
  it does not establish post-merge default-branch CI.
- `create_release`: `project_id`, `sha`, `ref`, `source`, `pipeline_id` as above,
  plus `tag_name`, `name`, optional `description`, `artifact_job_id`,
  `artifact_path` (repository-relative, no traversal), `artifact_sha256` (lowercase
  SHA256). `ref` must be the provider-observed default branch at `sha`; the named
  tag must already exist at that commit. The same current successful pipeline and
  check requirements apply. The artifact job must be successful in that pipeline.
  The adapter GETs `/projects/<id>/jobs/<job>/artifacts/<encoded path>` with no
  redirects, hashes the downloaded bytes and compares the digest. The existing
  2 MiB response bound applies. No external artifact URL is fetched. A bounded
  JSON manifest in the release description records the verified project, SHA,
  branch, pipeline source, pipeline, job, path and digest. Tag/default-head identity is checked again before
  POST. The body contains only `tag_name`, `name`, `description`: no `ref`, implicit
  tag creation, repository creation, push or history export.
- `release`: `project_id`, `tag_name`. GETs only that tag's release and validates
  its tag and full commit identity.

Writes use the existing permanent Effect dispatch claim. No uncertain response
permits another physical mutation, including SDK redelivery or owner recreation.
The immutable dispatch evidence retains the successful preflight pipeline/check
observation and, for releases, the verified artifact manifest. These are
point-in-time observations, not a promise that CI or provider state cannot change.
Recovery reads only the permanent MR or explicit tag release, even without an
acknowledgement. Merge recovery requires the same MR ID, head, refs and merged
state with a full merge commit SHA. Release recovery requires the exact tag,
commit, name and complete description/manifest. Missing evidence stays unknown;
a different release identity/content is a conflict, never repaired automatically.
Observations are `atomic=false`, `attribution=not_proven`: multi-read preflight
and current state do not prove causation or an atomic cross-resource transaction.
Recovery needs current authority and a stopped or finished originating task; it
does not resume the task. Source-only acceptance never calls these writes.

These operations qualify the synthetic HTTP/SQL protocol, not a packaged release,
image, deployment, live branch policy or durable provider artifact retention.

## Verification

From the repository root:

```sh
uv run --frozen --directory server/native ruff check src
uv run --frozen --directory server/native pyright
```

Connection behavior has product regression owners in the native suite:
`server/native/tests/test_capability_contract.py` covers read-only mutation
refusal, unknown-operation rejection before dispatch and a mocked YouTrack article
read over the synthetic HTTP path;
`server/native/tests/test_connector_admission_contract.py` covers how
`excluded_tools` and read-only catalogs narrow the admitted selection. These
cases use synthetic HTTP and in-memory state, so they do not establish live
provider permissions, SSO or genuine product use: qualify selective discovery,
catalog caching, credential rotation, revocation during discovery and schema-drift
invalidation against the actual self-hosted application with a configured provider.

Selective discovery adds a model/tool round trip the first time a connected tool
is needed. Small tasks with few tools may therefore take longer despite sending
smaller requests. The main benefit is avoiding repeated provider catalog loads
and oversized tool lists in tasks with many selected connections or model steps.
