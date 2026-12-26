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

Chat resolves the process's declared connections against the sender and the
conversation's visibility. A process cannot grant access to an account. The
settings button beside its name shows the available connections before launch.
Subsequent messages recheck those connections; the arrival of another grant
does not add it to the conversation.

To restrict a process to one YouTrack issue, enter its readable ID in process
settings. The first message sends `youtrack_issue` with the eligible `grant_id`
and `issue_id`, not a list of accounts. Only a read of that issue is allowed,
without search, linked issues or other connectors. A grant limited to numeric
project IDs cannot establish the scope of a readable issue ID and is ineligible.
When `require_youtrack_issue` is set, the process can still run without YouTrack
if its YouTrack tools are optional. In that case it can use its other declared
read operations or ask the user for an issue.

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

A deterministic read with a declared error outcome can carry `failure_reason`
in its step receipt: `source_changed` for a mismatched SonarQube analysis
revision, or `article_lines_unavailable` for a YouTrack article range outside
the available body. These receipts contain no provider error text and do not
change the outcome, authorize a retry or confirm an external action.

### Read-only monitoring and knowledge services

These named workspace connections use `AccountTokenConnection` with `base_url`,
`token` and explicit `account_scope: "full"`. Omit `write`. The full scope is
the set of resources the credential can read, not a grant for arbitrary API
methods. The server enforces read-only policy and per-instance `excluded_tools`.
Changing the destination requires a different secret, including when replacing
credentials. See [credential formats](../../docs/en/CONNECTORS.md#monitoring-and-knowledge-bases).

| Operations | Provider request and result |
| --- | --- |
| `sentry_projects`, `sentry_error_groups` | Sentry `/api/0/projects/` and the selected organization's project issues. Supply the two slugs as `organization` and `project`. Follow `next_arguments` for another page. No event payloads or stack traces. |
| `grafana_dashboards`, `grafana_dashboard` | Search `/api/search` for `dash-db`, then supply the exact `uid` to `/api/dashboards/uid/{uid}`. At most 200 panel summaries; check `coverage.panels_truncated`. No panel queries or data source configuration. |
| `victoriametrics_query`, `prometheus_query` | `GET /api/v1/query` with `query` and optional Unix `time` in seconds. The credential check evaluates `vector(1)`. |
| `victoriametrics_query_range`, `prometheus_query_range` | `GET /api/v1/query_range` with `query`, `start`, `end` and `step` in seconds. At most seven days and 360 samples per series, including endpoints. Both query types return up to `limit` series (default 10, maximum 50). Inspect `partial` and `truncated` before interpreting a missing series. |
| `zabbix_problems`, `zabbix_alerts` | Only `problem.get` and `alert.get` via JSON-RPC `POST /api_jsonrpc.php`. Up to 100 unresolved problems. For alerts, compare `total` with `sample_size`: the status and media counts cover at most 500 alerts from the same time window (1 to 1440 minutes). No message text or recipients. |
| `wazuh_status`, `wazuh_summary`, `wazuh_agents`, `wazuh_agent` | Wazuh Server 5.0.0 cluster status, agent summary, bounded agent pages and one agent. No SCA, indexer, keys or write operations. |
| `bookstack_search`, `bookstack_page` | `GET /api/search` with the `{type:page}` filter and a one-based `page`, then `GET /api/pages/{id}`. |
| `confluence_search`, `confluence_page` | `GET /rest/api/content/search` with a page-only CQL filter. Cloud uses `cursor` and `/api/v2/pages/{id}` under `/wiki`. Data Center uses `start` and `/rest/api/content/{id}` under the installation path. |

Wazuh requires a dedicated read-only account, `TASKONAUT_WAZUH_ORIGIN` set to
the exact HTTPS origin, and `TASKONAUT_WAZUH_CA_FILE` set to a mounted CA bundle
on each process executing connections. A connection's address must equal that
origin; other connectors do not use this opt-in. The account needs `cluster:status`
and `agent:read` permissions. TLS verification remains enabled and redirects are
not followed. Authentication obtains a short-lived JWT for each operation.

PromQL results can include native histograms with up to 512 buckets per sample.
Float and histogram samples share the 360-point limit.

Both documentation services take `query` as text, return up to 50 page IDs and
titles per search, and read up to 4,000 characters per call with `page_id`.
Pass `next_arguments` unchanged for more results or text. A text continuation
checks the digest of the page ID, title and extracted text. If it changed,
start from the beginning. Attachments are not fetched.

Each HTTPS request has a 20-second deadline and a 2 MiB response limit.
Redirects, compressed responses and unexpected payloads fail the read. The
caller cannot supply a URL, authentication header, HTTP method or RPC method.

### Tracker and library operations

`app/integrations/catalog.py` registers GitLab, YouTrack, IronRAG and SonarQube.
The adapters own enrollment, scoped reads and write policy. The host checks
the current grant at dispatch and records effects and audit history.

`app/integrations/youtrack.py` defines operations including `youtrack_issue_search`,
`youtrack_issue_read`, `youtrack_issue_create`, `youtrack_issue_update`,
`youtrack_issue_comment`, `youtrack_issue_find_or_create`,
`youtrack_article_search`, `youtrack_article_read`,
`youtrack_article_create` and `youtrack_article_update`; `youtrack_context_read`
collects bounded context facets. `youtrack_article_read` accepts both
`start_line` and `end_line` for an inclusive range of up to 200 LF-separated
lines. It refuses an out-of-range request instead of truncating it. A range
includes the article identity and line coordinates but no edit receipt; the
adapter still fetches the provider's article body. `ironrag_read_text_revision`
reads a bounded Markdown excerpt from an explicitly pinned readable revision in the selected
library. It uses stored text, not MCP `read_document`, which can call a model.
An agent can explicitly select `ironrag_search_documents` and
`ironrag_read_document` on a pinned library grant. IronRAG accounts for its
own embedding and vision requests. Neither operation is a mechanical read
for default-all, deterministic steps or waits. The library adapter requires
`list_libraries`, `search_documents` and `read_document` on a single page
without output schemas.

The editor lists the server's own MCP tools under the same connection.
These use a separate `ironrag_mcp` grant and require explicit `mcp_tools`
names. The token can cover more than the configured libraries. Selecting
an MCP tool never changes the scope of a library action.

`youtrack_issue_read` returns `next_arguments` for comments only: issue ID,
offset and page size. Following it rechecks the issue but does not read links
or selected custom fields again. Keep the first receipt for their coverage;
`complete` on a continuation applies only to that request.

For comparisons, bind `issue_revision` instead of `issue`. It contains the
provider's `id`, `idReadable`, `project_id` and `updated`, without the description
or custom fields. If the readback's readable ID or revision differs, it is
`null`. The full `issue` stays available. A matching receipt does not establish
complete link or comment coverage, or an atomic snapshot.

YouTrack writes are `youtrack_issue_create`, `youtrack_issue_update`,
`youtrack_issue_comment`, `youtrack_issue_find_or_create`,
`youtrack_article_create` and `youtrack_article_update`.
Each requires the exact canonical project in this connection's scope, an
engineering contract that allows the effect, and the shared target claim; success
requires exact readback of the supplied fields or comment. Article update
additionally requires the exact `before_image` returned by a full, unredacted
`youtrack_article_read`; article create returns the `before_image` for a later
guarded update. The read/check/write sequences are not atomic compare-and-swap,
so a concurrent writer can race them. Canonical
product grants record `require_approval: false`; the engineering contract's allowed
effects and connection policy remain the authoritative gates.

The tracker find-or-create path requires a separate enrollment with exactly one
explicit internal project ID and `write: true`; account-wide, model-chosen or
multi-project write targets are refused for it before dispatch. Ordinary issue
create, update and comment keep the existing account-wide `write: true` consent.
The provider principal may be an account that can write only in that project.
`youtrack_issue_find_or_create` resolves one issue by an exact `issue_id` locator
or a bounded literal scan of the enrolled project: exactly one match is reused,
several are refused as `ambiguous_match` without a write, a scan that does not
terminate within its page bound is refused as `search_incomplete`, and only a
complete scan proving no match creates one issue. The scan advances by the rows
actually returned, so a smaller provider page cap cannot skip a row or turn an
unread page into proven absence.
Both the resolved and created result carry a top-level string `issue_id`, the
verified `instance_id` and `project`, and `source_ref` built by the adapter from
this enrollment's validated HTTPS base URL and the provider's own `idReadable`;
`youtrack_issue_read` returns the same `source_ref`. The link is never taken from
model text, and two enrollments with the same readable ID keep their own origins.
Progress is written with `youtrack_issue_comment`: the graph node's host-owned run
and call identity own the canonical Effect row, its single dispatch claim fences
concurrent re-delivery, and a retry never repeats a dispatched comment. On a
finite tracker enrollment the comment is admitted only for the issue confirmed by
that turn's find-or-create result and the same grant; any other ID is refused
before a provider request. A reused binding settles its Effect as confirmed
without a synthetic POST, so a late reconcile keeps the positive evidence. A
comment text seen in a read is not proof of this effect, so reconciliation still
requires the comment ID acknowledged by this dispatch.

### Planfix comments

Enroll a separate connection for one numeric project and opt in to posting
comments. Use a Planfix principal that can post only in that project, with
`project_readonly`, `task_readonly`, `comment_readonly` and `comment_add`.
Taskonaut verifies read access at enrollment. It cannot verify the principal's
restrictions outside that project. Editing the endpoint, project or credential
in Settings drops comment consent.

A deterministic `planfix_task_comment` node takes the `task_id` output of an
earlier `planfix_task_read` node on a read-only connection to the same account
and project. Set a literal `intent` (for example `review-ready`) and a
`description`. One intent can post once per task, even after a new visit or
credential replacement. The connector sends its own `Idempotency-Key` and
confirms the saved comment against the task, project and request marker.

If the reply is lost, reconcile the original action. Reconciliation reads
Planfix for that marker and does not send another creation request. If the
comment cannot be confirmed, the action stays unknown. Taskonaut does not
change the task status.

### Piping and IronRAG MCP

Connect the HTTPS endpoint ending in `/api/v1/mcp` and a token issued in
Piping. Taskonaut checks the connection with `tools/list`; it does not call
an inventory or playbook tool during enrollment. Reconnect an old
inventory-only instance explicitly. Its previous consent does not grant MCP
access.

Select tools for each connection separately. The editor reads all
pages of `tools/list` and saves the selected names on that grant. Selecting
all captures the current names; default-all does not add either MCP grant.

```json
{"kind": "connector", "operation": "piping_mcp", "grant_id": "<current grant ID>", "mcp_tools": ["<exact tool name>"]}
```

The agent calls the scoped tool with `{"method":"tools/list"}`.
Taskonaut returns only the selected names and input schemas. Continue
with the returned `nextCursor` as `cursor` if present. Invoke a tool with
`{"method":"tools/call","name":"<returned name>","arguments":{...}}`.
Taskonaut rejects an unselected name before dispatch. Earlier Piping revisions
without `mcp_tools` retain whole-token access. Saving or publishing a new
revision requires an explicit list of names. The server checks
the token's permissions on each call. The token never reaches the browser or model.

If the run has an engineering contract, the selected grant must be an allowed
target. Listing tools needs `read`; a call needs all effect allowances
because Taskonaut does not classify remote tool names.

Piping also owns the preview, approval and run status of its playbooks.
Taskonaut does not repeat a dispatched MCP request after a lost response.
Check the outcome in Piping before starting another action.

### GlitchTip MCP

GlitchTip is a native OAuth MCP resource ending in `/mcp`. Taskonaut connects it as
a public native client with PKCE S256 and the single `mcp:errors:read` scope; the
authorization request carries only the S256 challenge and the exact resource, and
the verifier is sent only to the token endpoint. Taskonaut does not use dynamic
client registration, a client secret, the Sentry REST API or any station
credential.

The server advertises exactly one read-only tool, `list_error_groups`, returning
aggregate `id`, `project`, `level`, `status`, `count`, `first_seen` and
`last_seen` for error and fatal groups. Taskonaut fails closed if the catalog,
annotations or input schema change, and never requests event payloads, logs,
traces or writes.

Enrollment stores exact `organization_slug/project_slug` refs. Each ref becomes
its own read-only grant, and dispatch narrows the credential to that one ref; the
tool always reads the grant's project and never accepts a caller-supplied
organization or project. An unconfigured provider, a missing grant or a denied
scope is reported as unavailable, never as an empty successful read. An OAuth
authorization may complete before any project ref is saved; such a connection
holds no grant. The server deliberately returns the same empty list for an
unknown organization as for an organization without matching groups, so an empty
result is not proof that the project exists.


SonarQube uses a dedicated user token with Browse permission. Explicit
account-wide consent creates one account grant; the grant is read-only unless
enrollment also carries explicit `write: true` consent. `sonarqube_projects`
lists visible projects. Without `revision`, `sonarqube_project_status` reads the
quality gate, `quality_gate_conditions` and fixed measures for the requested or
default branch without claiming a commit SHA. With `revision` and an explicit
`branch`, it checks that the latest analysis matches that full SHA and reads the
gate and `quality_gate_conditions` by analysis ID.
This returns the verified analysis identity, not branch measures. An unconfirmed
analysis or gate fails closed. The dashboard link still points to the branch.
`sonarqube_project_findings` reads one bounded page of unresolved issues
(OPEN, CONFIRMED or REOPENED) for one exact project, one explicit existing
branch and the analysis of one required commit SHA, with optional `types`,
`severities` and `in_new_code_period` filters (disjoint from `issue_key`). It
confirms the project and
branch, requires the latest analysis revision to equal the required SHA exactly,
and re-reads the same analysis after the finding page; a changed, missing or
foreign analysis fails closed. The branch inventory and the scoped analysis
request bind the branch; any returned branch label must match. A page after
the first requires the `analysis_key` from `next_arguments`, which pins the same
analysis. `coverage.complete` is true only when that first page already contains
the whole total; `has_more` is reported separately, so a later page read on its
own is never complete. `coverage.clean` is true only for an unfiltered complete
read with zero findings. The retained read scope contains the status filter and
any active `issue_key`, `types`, `severities` or `in_new_code_period` filter.
The source link includes the requested key but does not pin the analysis.
Completeness of a filtered or exact lookup does not describe all issues on the
branch. Findings are untrusted metadata: the read returns only key, rule, type,
severity, status, component, line, a link and a bounded message, never comments,
flows or code. `sonarqube_project_duplications` reads per-file duplication
metrics via `measures/component_tree` (or bounded block ranges for one
`component_path` via `duplications/show`). `sonarqube_project_coverage` reads
per-file coverage metrics (`coverage`, `uncovered_lines`, `lines_to_cover`,
`new_coverage`, `new_uncovered_lines`, reading `period.value` for new-code
metrics) sorted by `uncovered_lines` or `new_uncovered_lines`.
`sonarqube_quality_gate_select` assigns one quality
gate, named exactly as the provider reports it, to one exact project and
`sonarqube_project_exclusions_set` replaces one allowlisted exclusion setting
(`sonar.exclusions`, `sonar.coverage.exclusions`, `sonar.test.exclusions`,
`sonar.test.inclusions`, `sonar.cpd.exclusions`) on
one exact project. Each write sends one POST to its fixed endpoint and confirms
the result by readback. Exclusion patterns are sent as the provider's repeated
`values` parameter and must read back exactly, in order, as the project's own
value; an inherited value is a conflict. Any mismatch is a conflict and is never
retried. `sonarqube_issue_comment` posts one justification comment via
`issues/add_comment` and confirms it by readback; `sonarqube_issue_transition`
triages one exact issue inside its owning project as `accept` or
`falsepositive` via one `issues/do_transition` POST only after at least one
comment is present on the issue, confirming `issueStatus` (`ACCEPTED` or
`FALSE_POSITIVE`) by readback. Each write performs at most one POST. No other
endpoint, method, transition or setting key is accepted, and a token
without the provider's administration right is rejected. The connector does not
claim an analysis timestamp or expose scans or general administration.

## GitLab account authority

Connect GitLab with an explicit HTTPS installation URL, the owner's selected
existing credential and `account_scope: "full"`. This authorizes projects the
connected account can access now or later, project creation and account API
operations. GitLab's actual permissions, Taskonaut's connection policy and approval
requirements remain authoritative. Credentials stay on the trusted worker.
The connected account is verified through `/api/v4/user`; Taskonaut never substitutes
an operator credential, impersonates another user or enables an admin fallback.
`gitlab_job` reads metadata only. `gitlab_promotion_receipt` reads one
single-tag batch receipt under `.ci/promotions/` after confirming the successful
job, exact pipeline, ref and source SHA. It verifies the requested release
reference and returns the recorded OCI digest and artifact checksum. It does
not check registry availability, overall CI acceptance or deployment.

`gitlab_registry_tag` takes a numeric project ID, full repository path without
the registry host, and exact tag. It requires one matching repository in the
complete project inventory and checks the tag’s location against that repository.
It returns the project and repository IDs, path, tag, location and manifest
digest. This confirms tag availability at read time, not an image pull or deployment.

`gitlab_pipeline_ci` reads the latest job attempts and bridges of one exact
pipeline. The job-only state excludes bridges; the required state includes
required bridges but does not substitute downstream status for bridge status.
Compare a bridge's observed child identity with a separately verified child
receipt before attributing any child job. Missing pages or changed pipeline
metadata refuse the read. The two inventories are not an atomic snapshot and
neither authorizes a CI retry or delivery.

The timing summary reports pipeline wall time, supplied duration and queue,
observed individual job queues, and time to the last required result. Missing
measurements stay unknown. `gitlab_pipeline_ci_compare` is a host-only read of
two distinct pipelines in one project. It uses the same observer and renders
the comparison and next measurement without a model or downstream checks.

`gitlab_service_manifest` reads one named Service from static YAML at an exact
commit. It returns the file identity and declared namespace, not rendered
Kustomize output. `kubernetes_service_routing` reads the matching fields from
one live Service and identifies its resource version. Both return only the
type, selector and named ports; they do not prove endpoint or HTTP health.

`kubernetes_cronjob_run_status` reads a named CronJob and an existing named Job
in the same namespace grant. It confirms the Job's sole controller by kind,
name and UID, and returns both resource versions without templates or
annotations. CronJob schedule and suspension are separate from the Job's
`Complete=True` or `Failed=True` condition. Other conditions, Job counters and
the CronJob's last successful timestamp do not settle the selected Job. This
does not identify the latest Job, prove who initiated it or check backup
contents. The reads are not atomic and neither starts a Job. HTTP errors carry
status and retry metadata, not diagnostic text from Kubernetes.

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
and provider permissions. Issue creation, editing and commenting keep the
existing account-wide `write: true` enrollment. The tracker find-or-create path
requires a separate exact-project enrollment with exactly one project ID and
explicit `write: true`; account-wide or multi-project targets are refused for it,
because the project would otherwise be chosen at call time. That write principal
may be a provider account that can write only in the one selected project.
Changing the selected project does not carry an earlier `write: true` without an
explicit new consent. Without write consent the enrollment is read-only,
including for articles.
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
count; the default returns package findings as well. That read names an
explicitly selected pipeline job and SHA and claims nothing about the current
default head, so its descriptor and schema stay unchanged for existing authority
pins.
Use `trivy_current_default_intake` with `expected_job_name` when the report must
back a remediation candidate: the numeric project, default branch name and head
SHA are read before and after the artifact; the exact job must show the branch
ref, a non-tag job (`tag` false on the job; the pipeline object carries no such
field) and the head commit; the job must keep the canonical name; and only a
terminal success or failed job qualifies. After the download the full latest job
list is re-read and must still select exactly that job id under the same name,
so a retry that replaces the job fails closed. Only that packet carries
`project`, `default_branch`, the qualified `pipeline` and `qualification`, so an
unqualified head is never presented as suitable for scheduled preparation. A
failed job is recorded but never decides the result; the report does.
`summary.unique_cves` counts distinct CVE IDs, including recorded CVE aliases.
`summary.unique_advisories` counts primary scanner IDs. Neither is a count
of package findings.
Use the artifact URL, path, SHA-256 and size, source revision, scan date and image
digest to cite the count, plus both default-head observations for a qualified
packet. Commit identity and image digest are separate coordinates. Unknown or
stale vulnerability database metadata does not establish current coverage, and a
missing metadata timestamp stays unknown rather than clean. When a deployed
digest is supplied, `target.applicability` distinguishes a match from a mismatch,
even in the compact view. A missing report does not mean zero findings. The call
asserts provider coordinates; it grants no project authority, which a host
binding owns.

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
  The connector retains `sha`, `merge_commit_sha` and `squash_commit_sha`.
  `result_sha` is the merge commit when present. A squash-only result requires
  `merge_commit_sha: null`, `squash: true`, a full `squash_commit_sha` and
  `sha` equal to the reviewed head. The receipt alone does not establish
  post-merge default-branch CI.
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
acknowledgement. A confirmed merge requires this attempt's saved acknowledgement
and a merged MR with matching project, MR identity, refs and result commits.
Release recovery requires the exact tag,
commit, name and complete description/manifest. Missing evidence stays unknown;
a different release identity/content is a conflict, never repaired automatically.
Observations are `atomic=false`, `attribution=not_proven`: multi-read preflight
and current state do not prove causation or an atomic cross-resource transaction.
Recovery needs current authority and a stopped or finished originating task; it
does not resume the task. Source-only acceptance never calls these writes.

These operations qualify the synthetic HTTP/SQL protocol, not a packaged release,
image, deployment, live branch policy or durable provider artifact retention.

## Verification

Run the [native source checks](verification.md#source-validation) from the repository root.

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
