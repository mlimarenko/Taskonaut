# Changelog

## 0.1.0

### Upgrading

- **Finish active turns before upgrading.** This release moves to Pydantic AI
  2.84.0 and Harness 1.0.0. Use the stopped standalone upgrade or drain a
  split installation before applying the upgrade. Startup does not migrate
  the database. Do not restart the old SDK after the migration commits.
  See the [upgrade instructions](https://github.com/mlimarenko/Taskonaut/blob/v0.1.0/server/docs/schema-migrations.md#offline-upgrade-to-harness-10).
- Source builds now use Python 3.15.3 and Node.js 26.15.1. Docker users do
  not need to install either runtime on the host.

### Processes and automation

- Zoom and pan through a run, fit the graph to the screen and see which
  steps have not run yet. Compare process revisions and restore an earlier
  revision without deleting run history.
- Fork a run from a completed step to try a different path without changing
  the original run.
- Choose triggers supported by each connection. GitLab merge request
  automations can filter by target branch. A read-only Wazuh connection
  lets you check cluster status and inspect individual agents.
- The operator inbox brings work that needs attention into one place.
  Personal MCP clients can inspect a run and wait for its result.

### Chats and reliability

- Search personal chat templates and save session list preferences in your
  profile. Streaming replies follow the latest text while you are at the
  bottom of the chat.
- History and search load message sources in batches. Chats fetch only the
  attachments on the current page, preserving the order of Slack originals.
- Run diagnostics distinguish a dropped model connection from a gateway
  refusal and a request timeout from a step deadline.
- The default coding workflow now includes guidance on Rust toolchains,
  stable features and dependency updates.

## 0.0.13

- **New chat** in a folder uses the last visibility you selected for this
  account in this browser. Without a saved choice, the chat stays private.
  Sharing a chat does not share your folder.

## 0.0.12

- The process editor retries a dropped tool catalog request once. Each
  connection loads independently. **Retry** refreshes only the failed
  connection and keeps your tool selections.

## 0.0.11

- Watch the README demo to see how to choose a connector, add a process
  block and inspect a subprocess.
- Taskonaut makes fewer database reads while waiting for CI and checks the
  GitLab merge request against the recorded response before linking it to
  a YouTrack issue.

## 0.0.10

### Sign-in and upgrades

- Sign in with individual local accounts, manage users and roles, and revoke
  access without relying on a shared identity. New installations bootstrap a
  named administrator; existing private resources remain tied to their owners.
- **Before upgrading a split installation with shared password sign-in**
  (`local` or `both`), supply `TASKONAUT_ADMIN_LOGIN` and
  `TASKONAUT_ADMIN_PASSWORD` once. The new administrator does not inherit
  the shared account's private data. SSO-only installations do not need
  these settings. See the [upgrade guide](server/deploy/docker/README.md#maintenance-upgrades).

### Chats and processes

- Chat owners can change a conversation's audience between turns. The
  interface shows access and authors, remembers the audience for new chats,
  and preserves drafts and their intended audience across navigation.
- Create private chats in a selected folder and use folder settings for the
  first run. Find a message within a conversation and distinguish an
  unpublished process from a loading failure.
- Each block shows its type, name and action. Curved arrows separate incoming
  routes. Open a pinned subprocess revision in read-only mode and follow an
  exit back to the parent without losing unsaved edits.
- Run summaries include work progress and timing. Failed or stopped turns
  show a compact reason and diagnostic details without repeating alerts.

### Data sources and integrations

- Choose a database or Google Cloud service in Settings → Data sources.
  Preview SQL queries and predefined reads or select read-only tools
  from an external Google MCP Toolbox. Each agent step needs an explicit
  selection of published tools. Queries run with the source's permissions.
- Connect to Trino and OceanBase, and select a database in MindsDB. Source
  configuration and Toolbox queries are accessible from Connections.
- Scope Kubernetes access to multiple namespaces and YouTrack searches and
  operations to selected projects. GitLab tools can find project files by
  code search and inspect or search long CI logs.

### Delivery and models

- Reviewed delivery can verify a default-branch push or the result of a merge
  against the exact source revision and configured checks. Advisory merge
  request checks can be included by explicit choice.
- Delivery carries verified values and relevant handoff evidence between
  steps, preserves issue claims through interruption, and stops when a
  required graph outcome is blocked.
- Choose reasoning effort independently for primary and fallback models and
  configure the model, effort and reserve used for acceptance. Model-specific
  context compaction and improved budget accounting preserve limits and
  attribution across requests.
- Included-only model routes use broker accounting and verified completion
  receipts; interrupted or incomplete streams no longer count as completed
  responses.

## 0.0.9

- The connection picker and README now show service logos for monitoring,
  issue tracking and documentation tools.
- Install the Docker Compose bundle with one curl command from the release's
  root `install.sh`. Existing installation directories are never overwritten.

### Runs and delivery

- Run pre-push delivery checks in a queue of isolated containers before writing
  to GitLab, with an administrator check monitor in Settings and separate GitLab
  locks per branch and merge request.
- Restrict process access, archive processes, execute an approved plan in the
  same process revision, and track confirmed issue claims alongside independent
  merge request decisions.

### Processes, integrations, and MCP

- Build branch conditions visually from structured checks in the process editor.
- Added read-only connectors for Prometheus (PromQL), Sentry, Grafana, Zabbix,
  BookStack, and Confluence with version checks, bounded reads, and bilingual
  EN/RU setup guides.
- Extended personal MCP access with explicit process, revision history,
  automation, skill, and task management scopes, plus administrator-selectable
  token lifetimes up to 365 days.

### Interface and settings

- Improved keyboard focus management, high-contrast styling, nested dialogs,
  branding validation, and compact touch footer layout across desktop and mobile
  screens.

## 0.0.8

### Runs and chat

- Inspect each graph step's execution path, parallel branches, file handoffs,
  and live tool progress directly in the chat, with collapsible code blocks and
  inline error details.
- Upload files to a conversation before sending a message, preserve unsent
  drafts when switching chats, and edit the deadline and acceptance criteria of
  a paused goal directly in chat.
- Reviewed delivery can apply an exact pre-built patch directly, and the model
  catalog recovers automatically if the inference gateway starts late.

### Processes, skills, and reports

- Create steps and edges directly on the process canvas with undo and redo,
  distinguish incoming and outgoing links on the selected step, and import a
  process as a copy.
- Add, replace, and remove skill files in Settings, resolve concurrent edits to
  skills and automations without losing changes, and search conversations by
  name when assigning automations or credentials.
- View personal spend reports, charge breakdowns, and invoices; navigate
  settings, catalogs, and tables cleanly on narrow and touch screens.

### Integrations, MCP, and docs

- Issue personal read-only MCP tokens that inherit the token owner's current
  workspace permissions.
- Added bounded read-only inspection receipts across GitLab CI (exact pipeline
  and bridge jobs, RC promotion), Kubernetes (compact pod status, CronJob
  outcomes, time-windowed logs, Service routing), YouTrack (compact issue
  revisions, line-bounded articles), SonarQube (SHA-pinned gates), VictoriaLogs,
  and dynamic IronRAG/Piping tool discovery.
- Migrated the web UI to local `shadcn/ui` components, made the GitHub
  connector setup page standalone and accessible, added administrator password
  recovery, and consolidated the bilingual EN/RU installation and
  standalone/split deployment guides.

## 0.0.7

### Install

- The installer at `v0.0.7` downloads that release's Docker bundle, even when
  GitHub points to a different latest release. Installers through `v0.0.6`
  still require `--version` to pin the release.
- The Docker bundle includes the public error-reporting configuration used by
  its Compose files.

### Runs and delivery

- Live updates stay connected between steps of the same run. If a browser
  disconnects during a permissions check, the server finishes closing the check
  and stream before it releases the request.
- `Send now` no longer discards an already saved timer. A stopped step appears
  as stopped, without a prompt to answer it.
- The run timeline shows when steps, attempts and operations actually happened.
  Graphs can declare a retained-output limit separately from the inference limit.
- Reviewed GitLab delivery checks the exact merge request head and its required
  CI results before merging. New task branches use readable names, and merge
  requests link back to the Taskonaut run.

### Processes and settings

- Set launch parameters for the selected process revision when configuring an
  automation. Incompatible values are explained before saving; values are not
  carried to a different process revision.
- Create or edit reusable skills in Settings, and choose connectors from a
  catalog that shows what each connection is for.
- A model step can specify a separate fallback. That route must be admitted and
  accounted for on its own; switching does not restart the step or replay tools.

## 0.0.6

- Install the latest release with
  `curl -fsSL https://raw.githubusercontent.com/mlimarenko/taskonaut/master/server/deploy/docker/install.sh | sh`.
  Pin a version with the matching tag and `--version`.
- Public Docker installs enable OTLP log and trace export and a project
  GlitchTip DSN by default; the service-mesh path remains available.
- Public source snapshots include the bilingual guides, and test fixtures no
  longer use secret-shaped strings.

## 0.0.5

- Public Docker installs enable OTLP log and trace export and a project
  GlitchTip DSN by default; the service-mesh path remains available.
- Public source snapshots include the bilingual guides, and test fixtures no
  longer use secret-shaped strings.

## 0.0.4

### Install

- Docker Hub publishes `pipingspace/taskonaut-server` and
  `pipingspace/taskonaut-runner`. `install.sh` downloads the release bundle,
  verifies its SHA-256, and starts Taskonaut with PostgreSQL, S3-compatible
  object storage and Temporal in one Compose project. Existing database,
  storage and Temporal services remain supported.
- Install the release with:

  ```sh
  curl -fsSL https://raw.githubusercontent.com/mlimarenko/taskonaut/v0.0.4/server/deploy/docker/install.sh | sh -s -- --version 0.0.4
  ```

### Runs and delivery

- Long runs no longer hit a global request-byte cap: compaction follows the
  standing input reservation, and an agent step may narrow that window with
  `context_tokens`. Without a standing budget, the model's own window applies.
  A complete delivery plan may now be up to 8,000 characters.
- Processes that deliver a result now start in a private chat by default. A
  shared chat explains the restriction before sending, and the server rejects
  a shared launch without creating a run.
- An owner-approved operating grant amendment may now raise the standing
  ceiling up to USD 50; the fixed start, prices and prior receipts stay intact.
- A goal whose inherited source model route has become unavailable is blocked
  once with that reason instead of retrying the same continuation forever.

### Observability

- The internal API error reporter accepts a public HTTPS GlitchTip DSN from a
  Docker installation that has no service mesh. The DSN must match the
  configured reporting origin, and TLS verifies the host name.

### Connections and docs

- The IronRAG connector accepts the source's full catalog latency: one
  120-second bound covers discovery and search instead of a 20-second
  per-message limit that cut off healthy requests.
- The README lists all fourteen connectors with their scope and links IronRAG
  and Piping to their repositories. The UI tour is an English synthetic
  recording of the flow constructor, connections and process settings.

## 0.0.3

### Chat and processes

- Shared conversations you can read now appear in the sidebar. Browser Back
  and Forward keep the conversation open when you jump between messages or
  run steps. An unsent new-chat draft survives navigation.
- Pick a process and fill in its inputs from the chat composer. Process authors
  can add example prompts that fill the draft without sending it.
- Pan the process diagram by dragging it. Select a step in a published
  process to see its saved settings, including an agent's model, tools, inputs,
  and full instructions. The same inspector is available on narrow screens.
- The run inspector shows step visits, their inputs and results, and where
  files came from. A workspace default can follow the latest publication while
  existing runs keep their admitted revision. Internal processes stay out of
  the launch picker.

### Workspace settings

- Administrators can set the app name, logo, favicon, and accent for the whole
  installation, including the sign-in page.
- Opt in to browser notifications for runs that need your input, finish, or
  fail while the tab is in the background. The footer shows the installed
  version, links to the source and OpenAPI, and indicates a newer public
  release when one exists.

### Reviewed delivery and upgrades

- Technical and product reviewers can use a configured JEV Decisions route to
  judge the evidence for the exact merge request head after CI. The run still
  stops for a human decision.
  See [reviewed delivery](https://github.com/mlimarenko/taskonaut/blob/v0.0.3/server/docs/reviewed-delivery.md)
  and [model route setup](https://github.com/mlimarenko/taskonaut/blob/v0.0.3/server/docs/model-routes.md).
- The Compose upgrade checks the server image's manifest digest and source
  revision before stopping the old services. It checks each replacement
  container before starting it and leaves the runner image unchanged.

## 0.0.2

- Route manually submitted bugs and feature requests without a model call.
  Independent evidence gates can ask for clarification or stop the task before
  implementation.
- An approved plan can start a private delivery session scoped to one GitLab
  project in a split installation. Acceptance requires CI, technical and product
  judgments, and a human decision for the same merge request head. Taskonaut
  does not merge this request. See the [reviewed delivery guide](server/docs/reviewed-delivery.md).
- Revisit only the steps affected by a rejected review. A developer can return
  a rejected merge request to a configured private review process without
  changing the existing request.
- Generic webhooks can start a published graph with named, typed inputs and
  suppress repeated delivery of the same object version.

## 0.0.1

- Initial public source release of Taskonaut, a self-hosted AI workspace with
  durable sessions, connected services, and optional prepared runner slots.
- The server and runner build from source without a private package registry.
  The Docker guide explains how to configure storage, Temporal, and inference.
