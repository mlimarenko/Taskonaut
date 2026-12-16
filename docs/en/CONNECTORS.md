# Connect and configure services

[Documentation](README.md) · [Quick start](QUICKSTART.md) · [Operations](OPERATIONS.md)

A connection is a named provider instance with a finite catalog. The host decides
which operations exist, which account they use, what they can see and whether
writes are allowed.

## The model

- **One provider, several accounts.** `GitLab: demo-app read` and `GitLab: delivery`
  are two connections with different grants.
- **A connection is selected for a chat.** A connection in Settings that is not
  selected cannot be used by that chat.
- **Scope narrows the account.** Project, repository, library, channel or namespace
  ids limit access. Account-wide access is explicit.
- **Reads and writes are separate.** A read-only grant exposes no write. A write
  grant still needs an operation in the catalog and, where required, approval.
- **The catalog is not the provider API.** An operation outside the registry is
  refused before dispatch.
- **Effects are recorded.** A confirmed write leaves a receipt. An uncertain write
  is held for reconciliation, not retried.

## Supported providers

| Provider | Typical use | Access notes |
| --- | --- | --- |
| **GitLab** | Projects, files, branches, commits, merge requests, pipelines, job logs | Account or project scope; write consent for commits and merge requests |
| **GitHub** | Repositories, issues, pull requests, workflows, releases | Repository selection; read and write are separate |
| **YouTrack** | Issues, articles, comments, project context | Project-scoped writes; article update needs `before_image` |
| **Linear** | Issues, projects, teams, comments | OAuth; finite issue and project operations |
| **Notion** | Pages and databases | OAuth; page and database operations |
| **Slack** | Channels, threads, search, messages | Bot or personal connection; personal Slack stays private |
| **SonarQube** | Projects, analyses, findings, measures, quality gates | Account-wide read; gate changes need write consent |
| **[IronRAG](https://github.com/mlimarenko/IronRAG)** | Knowledge search and bounded document reads | Library selection; reads use stored text, not a model-calling MCP read |
| **GlitchTip** | Projects and error issues | OAuth; bounded issue summaries |
| **Sentry** | List projects and read error groups for a project | Read token for projects and issues, not a DSN |
| **Grafana** | Find dashboards and read panel summaries by dashboard UID | Service account token with dashboard viewing rights |
| **VictoriaMetrics** | Run instant and range queries against the selected tenant | Bearer token or `username:password` |
| **Prometheus** | Evaluate PromQL now, at a timestamp or over a range | Bearer token or `username:password` |
| **Zabbix** | List unresolved problems and count recent alerts | API token with access to `problem.get` and `alert.get` |
| **BookStack** | Search and read pages | `token_id:token_secret` with API and page access |
| **Confluence** | Search and read pages | Cloud: `email:api_token`. Data Center: personal access token |
| **Planfix** | Projects and tasks | Project-number scope; explicit write consent |
| **[Piping](https://github.com/mlimarenko/piping)** | Operations available to the Piping token | HTTPS address ending in `/api/v1/mcp`; set permissions in Piping |
| **SSH** | Read-only host commands and approved operations | Target and user are part of the connection |
| **Kubernetes** | Namespace, workload and event reads; approved actions | Kubeconfig is a host secret; namespace scope |
| **HTTP API** | One reviewed HTTP endpoint | Fixed path and method; not a general fetcher |
| **[MCP Toolbox](#data-sources)** | SQL queries, predefined reads and external tools | Only published tools selected for an agent step |

The operation list is in `server/app/connectors.py` and the provider adapters. Deep
reference: [connection-catalog.md](../../server/docs/connection-catalog.md).

## Configure a connection

1. Open **Settings → Connections**.
2. Choose the provider and create a named instance.
3. Complete the provider sign-in or token flow.
4. If the service offers a scope, select the projects, repositories or libraries you need.
5. Keep read-only access unless the service supports writes and the task requires them.
6. Add tool exclusions if the account should expose fewer operations.
7. Save and check connection health.
8. In a new chat, open **Process settings** and check the connections listed for the selected revision.

Saving a connection does not add it to a process. If the process does not
declare it, ask an administrator to select the named connection and its tools
in the process editor and publish a revision. Select that revision in a new chat.

Revocation closes the grant for new activities; an approval cannot restore it.

## Data sources

Open **Settings → Data sources** as an administrator. Enable the
[Toolbox runtime](../../server/deploy/docker/README.md) for built-in sources.
Find the database or service by name or category, name the connection and
test it with a dedicated read-only account. Use TLS on untrusted networks.

- **External Toolbox.** Enter the HTTPS base URL before `/mcp`, a toolset name
  and a bearer token. For `https://data.example.com/mcp/support`, use
  `https://data.example.com` and `support`. Load the catalog and select the
  reads to publish. Use a trusted server with a read-only database role.
  `readOnlyHint` describes a tool; it does not enforce database permissions.
- **SQL.** For PostgreSQL, MySQL, ClickHouse and other SQL sources, enter the
  connection details. For PostgreSQL prefer `verify-full` with a trusted
  certificate. Choose a schema, table and
  result columns. For example, return `status` from `orders` and bind an
  integer `order_id` to `id`. Preview with a known ID. All filters use equality
  and must match. A query returns at most 100 rows.
- **Predefined reads.** Set the resource on the connection, for example a
  Redis key or a MongoDB collection and string `_id`. Preview the result
  before publishing. The agent cannot change the resource or supply commands.
- **Google Cloud.** Upload a service account JSON key. Cloud SQL for PostgreSQL
  and MySQL and AlloyDB for PostgreSQL require IAM database authentication.
  Other services offer predefined reads. BigQuery samples up to 50 rows
  with a 1 GiB billing cap per query. Previewing a read can incur charges.

Publish the selection. In the process editor, select the connection and the
specific tools on an agent step. Publish the process, then select it in a new
chat. The chat shows the connections the process uses. The default tool
catalog does not grant these reads. After
republishing, select the new grant and republish the affected process.
Disconnect the source to revoke access.

The model sees tool descriptions, parameters and results. Do not select
confidential columns. Enforce row visibility in the database, not with a
filter value the model can choose. The source uses one account for all callers.

## Monitoring and knowledge bases

As a workspace administrator, choose **Add connection** and name the account.
Use a dedicated credential with access only to the resources you want to share.
Sentry, Grafana, VictoriaMetrics, Prometheus, Zabbix, BookStack and Confluence
are read-only even when the credential permits writes. Each connection has its
own list of allowed actions.

Enter the HTTPS address of the service, including its installation path. For
example, use `https://metrics.example.org/select/42/prometheus` for a
VictoriaMetrics cluster tenant or `https://team.atlassian.net/wiki` for
Confluence Cloud. Omit API suffixes such as `/api/v1`, `/api/0`,
`/api_jsonrpc.php` and `/rest/api`. Enter the credential in **Access token**,
without an authorization prefix. Never paste it into chat.

Confirm read access. Taskonaut checks the service before saving the credential.
If the check fails, correct the address or permissions and retry. A successful
check does not guarantee access to every project or page. Use **Manage** to
exclude individual actions, check the connection again or change its settings.

Changing the address requires a new credential. Save and check the connection.
The check confirms access to the new service, but published process revisions
still reference the old grant. A required connection will block the start of
a chat, and an optional one will be skipped. Ask an administrator to reselect
the connection and the tools you need in the process editor and publish a new
revision. Select that revision in a new chat.

For example, ask: “Use Prometheus to check `up` over the past hour at one-minute
intervals. Report any gaps.” A range covers at most seven days and 360 points per
series, including the first point. A query returns at most 50 series. A partial
or truncated response does not establish that other series were absent.

For documentation, ask: “Find the rollback instructions in BookStack. Read the
matching page and cite its ID.” Follow the continuation when search or page
text spans several results. The connector does not edit pages.

## Examples

### GitLab: reviewed merge request

```text
Use the GitLab delivery connection for example/example-app.
Create one merge request from the current main, wait for merge_request_event,
and show the exact head SHA and MR link.
```

### SonarQube: findings at an exact revision

```text
Read the SonarQube findings for example:example-app on the current
main branch and list each rule, path, line and provider message.
```

### Slack: bounded notification

```text
Send the merge-request link to the team channel as the Taskonaut bot.
```

### YouTrack: project-scoped issue write

`youtrack_issue_find_or_create` reuses a single match. When there are no matches,
it checks required project fields before creating an issue. For a required
single-select field, pass `required_enums`, for example `{"Product / Area": "Piping"}`.
The step checks the exact field name and active choice in the project. If it
cannot confirm the selection or a required default, it stops before writing.

The public image does not include the private `agent-workspace` package.
For an internal installation, install the verified wheel into a dedicated directory:

```sh
uv pip install --offline --no-deps --target ./workclient ./agent_workspace-0.2.0-py3-none-any.whl
```

Mount that directory read-only at `/opt/workclient` on the server and workers
and set `PYTHONPATH=/opt/workclient`. Do not point it at the archive:
`WorkClient` reads `lifecycle-contract.toml` as a regular file.

On installations with `agent-workspace` 0.2.0, an administrator can set
`TASKONAUT_YOUTRACK_CLAIM_GRANT` to the ID of a writable YouTrack grant and
set `TASKONAUT_INSTALLATION_ID`. With an account-wide grant, bind `project`
on each find-or-create, claim, stop and settlement step to the same internal
project ID. Use a literal or a launch parameter on the root workflow, never
a model output. Each operation is limited to that project; the stored account
remains unchanged. A single-project grant already specifies the project.

Only deterministic steps can claim the selected
issue (`youtrack_issue_claim`) or return it to `Open` without accepting it
(`youtrack_issue_stop`). Release requires a confirmed claim in the same turn.
Stop and settlement are mutually exclusive. If a response is lost, both
operations are blocked for that claim. The owner must check the issue and its
history in YouTrack and resolve the uncertain outcome without repeating the write.

To bind a delivery to its claim, pass the claim result's `claim_turn_id`,
`issue_id` and `comment_id` as string launch parameters `youtrack_claim_turn_id`,
`youtrack_issue_id` and `youtrack_claim_comment_id`, respectively. Bind all
three parameters to inputs on a reachable preparation step. Unused parameters
are not retained. Delivery preparation does not write to YouTrack.

First claim the issue through `POST /api/product/runs` in the owner's private
conversation. The owner must start delivery preparation in that conversation
using the web interface. After independent review, use the same API to run
`youtrack_issue_settle` with `issue_id` and the delivery's `submission_id`.
It checks the claim, decision and successful CI for the exact SHA. It moves the
issue to `Review`, then to `Done` on acceptance or `Open` for permitted rework.
An unknown outcome cannot authorize completion. The step neither merges the MR
nor uses `Closed`.

```text
In the TSK project, find or create the issue for this delivery and comment with
the merge-request link.
```

### Infrastructure: inspect first

```text
Read the taskonaut namespace deployments and report any pod that is not Ready.
Do not change anything.
```

## Failure behavior

- A missing or revoked connection fails before the provider call.
- A safe provider error is shown without credentials.
- A changed provider schema invalidates the cached catalog.
- An uncertain write is retained for reconciliation.
- A read-only grant cannot be widened by a prompt, skill or approval.

## Personal MCP access

Use an individual account in **Settings → General → MCP access**. Shared
sign-ins and machine accounts cannot issue personal tokens.

1. Select **Issue token** and name the client. By default, it can read only
   the summaries listed below. Copy the token before closing
   the dialog. Taskonaut saves only its digest and cannot show it again.
2. In your MCP client, choose **Streamable HTTP**, paste the server address
   shown in Settings (it ends in `/mcp`) and save the token in the client's
   bearer token field. Keep it out of the URL and chat. Any access checks
   in front of this installation still apply.
3. Refresh the tool list. Try `list_processes` or `list_sessions`. Use the
   returned graph ID and revision, or the session ID and source, for details.

| Tools | Who can use them | Result |
| --- | --- | --- |
| `list_processes`, `get_process` | Members and administrators | Published processes you can select, with revision and entry details. No instructions or executable graph. |
| `list_sessions`, `get_session_summary` | Members and administrators | Search and metadata for chats you can open. No messages or attachments. |
| `get_analytics_summary` | Administrators | Aggregate usage and cost for a period. No individual records or exports. |

### Working with processes and tasks

When issuing a new token, you can explicitly allow the client to work with
processes and tasks on your behalf. It can then read messages you can access,
including your private chats. Runs use the installation's budget. Taskonaut
checks your role on every request. A token with task access works only for
the role you held when you issued it. If your role changes, revoke the token
and issue a new one. Administrator access lets the client stop other people's
tasks in shared chats and edit and publish processes. Approve actions and
enter secrets in the portal.

- **Start a task.** Choose a revision with `list_processes`. Check `list_models`
  and `get_process_connections`. Call `create_session` with `body.visibility`
  set to `"private"` or `"shared"`. Pass the returned chat `id` as `session_id`
  to `run_process` and include `prompt`, `graph` with `id` and `revision`, and a
  unique `request_key` in `body`. If you lose the response, repeat the same
  request in the same chat with the same key. Do not create a second chat.
- **Edit a queued task.** Call `edit_queued_task` with `turn_id`. Pass the
  original text from `list_messages` as `body.expected_prompt` and the new
  text as `body.prompt`. If the message has changed, read it again and
  review the changes before retrying.
- **Check the result.** Pass the returned `id` to `get_run` as `run_id` or
  `list_run_steps` as `turn_id`. Use `list_messages` for chat replies and
  `list_run_artifacts` for the list of files.
- **Edit a process** (administrators). Read `get_process_draft`. Check the
  edited `definition` with `validate_process`. Send the full definition to
  `save_process` with the draft version as `expected_version`. For a new process
  use `create_process` and version `0`. Call `publish_process` with the version
  returned by the save. On a conflict, reload the draft and review the changes.

- **Explain a change** (administrators). `list_process_revisions` returns
  revision numbers, authors, timestamps and digests, newest first. Pass the
  last number as `before` for the next page. Fetch both definitions with
  `get_process_revision` and compare entry points, branches, tools and
  outputs. History cannot recover revisions overwritten before retention
  began unless a copy was kept.
- **Configure a process.** Choose a process for a new conversation with
  `select_session_process`. Administrators can use `set_process_catalog_presence`,
  `set_default_process`, `export_process` and `import_process`. Hiding a process
  from the catalog is distinct from withdrawing it (`unpublish_process`) or
  archiving it (`archive_process`).
- **Organize work.** Rename or move a chat with `update_session`, move it to
  trash with `delete_session`, or recover it with `restore_session`. Specify
  visibility, worker count and time budget explicitly for `start_swarm`.
  The team uses the installation's budget.
- **Configure automation.** On installations with the product catalog, use
  `list_automations`, inspect the schedule with `get_automation_preview` and
  check prior runs with `list_automation_history`. Use `run_automation` for
  a single run and `set_automation_state` to pause.
- **Edit a skill.** If the skill library is enabled, find the skill with
  `list_skill_library`. Pass the path and current revision from `get_skill`
  to `get_skill_file`. Use that same revision as `expected_revision` when
  saving with `update_skill`.

Use `get_input_schema` to inspect arguments. For a `#/$defs/GraphSave` reference,
request the same tool with `definition: "GraphSave"`.

Tokens expire after 30 days by default. Administrators can choose 365 days
when issuing a token. In standalone installations, editing a local
account or resetting its password revokes all of that account's MCP tokens.
If you lose a token or stop using a client, select **Revoke token** next to
its name and confirm. The next request will fail. To reconnect, issue a new token.

## Next

- [Operations](OPERATIONS.md)
- [Reviewed delivery](DELIVERY.md)
- [Architecture](ARCHITECTURE.md)
- [Connection catalog](../../server/docs/connection-catalog.md)
