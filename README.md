<p align="center">
  <img src="./server/native/web/assets/taskonaut-mark.svg" alt="Taskonaut mark" width="96">
</p>

<h1 align="center">Taskonaut</h1>
<p align="center">A self-hosted AI workspace for coding and connected-service work.</p>

<p align="center">
  <a href="https://github.com/mlimarenko/taskonaut/stargazers"><img src="https://img.shields.io/github/stars/mlimarenko/taskonaut?style=flat-square&amp;logo=github&amp;color=e3a008" alt="GitHub stars"></a>
  <a href="https://github.com/mlimarenko/taskonaut/releases"><img src="https://img.shields.io/github/v/release/mlimarenko/taskonaut?style=flat-square&amp;logo=github&amp;color=16855b" alt="Latest release"></a>
  <a href="https://hub.docker.com/r/pipingspace/taskonaut-server"><img src="https://img.shields.io/docker/pulls/pipingspace/taskonaut-server?style=flat-square&amp;logo=docker&amp;logoColor=white&amp;color=2496ed" alt="Docker pulls for pipingspace/taskonaut-server"></a>
  <a href="./LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-7654c4?style=flat-square" alt="License: Apache-2.0"></a>
</p>

<p align="center">
  <a href="./server/docs/pydantic-deployment.md"><img src="https://img.shields.io/badge/self--hosted-yes-2f6fed?style=flat-square" alt="Self-hosted"></a>
  <a href="./server/native/pyproject.toml"><img src="https://img.shields.io/badge/Python-FastAPI-3776ab?style=flat-square&amp;logo=fastapi" alt="Python and FastAPI"></a>
  <a href="./server/docs/architecture.md"><img src="https://img.shields.io/badge/Pydantic_AI-agents-8b5cf6?style=flat-square&amp;logo=pydantic" alt="Pydantic AI"></a>
  <a href="./server/docs/architecture.md"><img src="https://img.shields.io/badge/Temporal-durable-0f9d58?style=flat-square&amp;logo=temporal" alt="Temporal"></a>
  <a href="./server/package.json"><img src="https://img.shields.io/badge/React-TypeScript-3178c6?style=flat-square&amp;logo=react" alt="React and TypeScript"></a>
  <a href="./server/docs/architecture.md"><img src="https://img.shields.io/badge/PostgreSQL-state-4169e1?style=flat-square&amp;logo=postgresql" alt="PostgreSQL"></a>
</p>

<p align="center">
  <b>English</b> · <a href="./docs/ru/README.md">Русский</a>
</p>

<p align="center">
  <picture>
    <source media="(prefers-reduced-motion: reduce)" srcset="./server/docs/assets/native/home.png">
    <img src="./server/docs/assets/native/home.gif" width="1180" alt="Switching chats, adjusting the session list, adding a wait block to a release review graph and choosing a GitLab connection in Taskonaut.">
  </picture>
</p>

Taskonaut is one place for work that touches code, repositories, issue trackers,
chat, search and infrastructure. The agent plans in a visible process, runs in an
isolated workspace and uses only the connections you select. Temporal owns
execution, so a turn survives restarts and browser closure.

Every connection is a named grant with scope and write policy. Reviewed delivery
checks the exact merge-request head; an independent reviewer accepts it or the
owner decides. Deployment is a separate operation.

## Describe a process in steps

The process constructor is the core of Taskonaut. Describe the work in steps,
connect each outcome to the next step or an end, publish an immutable revision and
run it from a chat, an API call, a webhook or a schedule. Temporal owns the run, so
it reaches a result, a blocked reason or a failure even when a provider is slow or
the browser closes.

Examples: a chat turn with visible steps; a nightly log review that opens one issue;
a pipeline watcher that retries after a fix; a webhook checklist; a queue latency
check; a post-release report.

## Why teams use Taskonaut

- **One workspace.** Code, GitLab/GitHub, YouTrack, Slack, SonarQube, search and
  infrastructure share one conversation and run history.
- **Visual processes.** Build a graph from agent, condition, wait, connector and
  workspace blocks; publish an immutable revision and pin it per chat.
- **Durable execution.** Temporal keeps the turn, its steps and external effects
  recoverable across restarts and slow providers.
- **Explicit access.** One provider can have several named accounts. Each connection
  has its own scope, read-only flag, write consent and tool exclusions.
- **Isolated computers.** Docker, Kubernetes or Lambda runners provide a shell,
  files and optionally a desktop without exposing the host.
- **Reviewed delivery.** An independent reviewer checks technical and product
  judgments at the exact head. The host merges only that head or waits for an
  owner decision.
- **Pluggable models and channels.** LiteLLM routes provide models; the same
  workspace is reachable from the web UI, Slack, Telegram, the API and schedules.

## Quick start

Run this in a Linux terminal with Docker Compose, curl and a LiteLLM-compatible
model gateway. The installer creates `taskonaut-docker/` in the current directory:

```sh
curl -fsSL https://raw.githubusercontent.com/mlimarenko/Taskonaut/v0.1.0/install.sh | bash
```

The installer asks for the model gateway URL, key and model alias,
verifies the release bundle's SHA-256, and starts Taskonaut with PostgreSQL,
S3-compatible object storage and Temporal in one Compose project. Open
<http://127.0.0.1:8787> and sign in as `admin`. See the [quick start](./docs/en/QUICKSTART.md)
for the initial password and restart instructions.

To use existing services, run the helper from a source checkout:

```sh
cd server/deploy/docker
sh taskonaut.sh up
```

Split API/coordinator/broker/worker topology:

```sh
TASKONAUT_INSTALL_TOPOLOGY=split sh taskonaut.sh up
```

The helper validates `.env`, waits for service health and, in split mode, the
activation job. See the [installation guide](./server/deploy/docker/README.md) for
database, object storage, Temporal, inference and runner values.

A fresh v1 installation starts from dedicated schemas and a private bucket. It
does not migrate data or configuration from an older product. Maintenance upgrades
preserve protected installation state and require the documented stopped/drained
runtime. Release notes are in [CHANGELOG.md](./CHANGELOG.md).

Development with Python 3.15, uv, Node.js 26 and npm 12:

```sh
uv sync --frozen --group server-dev
uv run --no-sync --directory server taskonaut dev --port 8787
```

Open `http://127.0.0.1:8787`. Local chat needs `LITELLM_API_BASE`,
`LITELLM_API_KEY` and `TASKONAUT_MODEL` for an alias available to that key. Set
`TASKONAUT_ADMIN_LOGIN` and `TASKONAUT_ADMIN_PASSWORD` in the environment before
the first start to create the local administrator.

## Example

```text
Fix the open SonarQube findings in example-app,
open a merge request, and keep the change within the application code.
```

Taskonaut reads the Sonar report, confirms the repository and base SHA, plans the
change, creates a branch through GitLab, opens one merge request, waits for its
`merge_request_event` pipeline, and submits the exact head for review. The chat
shows the merge-request link and acceptance state. A blocked result names the
missing evidence or provider error.

More: [workspace tour](./docs/en/UI-TOUR.md), [connect a service](./docs/en/CONNECTORS.md),
[run a goal and a reviewed delivery](./docs/en/QUICKSTART.md), [operate an installation](./docs/en/OPERATIONS.md).

## Connect what you already use

In **Settings → Connections → Add connection**, choose a service and give the
connection a name. Alongside GitLab, GitHub, YouTrack, Slack, Piping and other
services, workspace accounts support read-only access to Sentry, Grafana,
VictoriaMetrics, Prometheus, Zabbix, BookStack and Confluence.

In **Settings → Data sources**, administrators can publish selected reads from
[Google MCP Toolbox](https://github.com/googleapis/mcp-toolbox). Choose a database
or cloud service, test the connection and preview a parameterized SQL query or a
predefined read. [Select the tools for an agent step](./docs/en/CONNECTORS.md#data-sources)
before running the process in a chat.

<img src="./server/docs/assets/native/connectors.png" width="680" alt="Choosing Piping in the Add a named connection dialog.">

Select named connections per chat. Each has its own scope and write policy.
Operations outside the connector catalog are refused before dispatch; writes
require a grant. The full catalog, access notes and examples are in
[CONNECTORS.md](./docs/en/CONNECTORS.md) ([Русский](./docs/ru/CONNECTORS.md)).

## Documentation

Start with the [English](./docs/en/README.md) or [Russian](./docs/ru/README.md)
documentation map for install, first chat, connections, flows, operations and
reviewed delivery. The [deep technical reference](./server/docs/README.md) covers
runtime and storage contracts.

## Develop

Use the repository root for `uv`, Node.js and npm. The dev command starts its own
local Temporal server. Separate API and worker processes are in the
[usage guide](./server/docs/usage.md#separate-api-and-workers-standalone-installations).

See [contributing](./CONTRIBUTING.md), [security](./SECURITY.md),
[provenance](./PROVENANCE.md), [license](./LICENSE) and [notices](./NOTICE).

## License

Apache License 2.0. Taskonaut includes third-party components under their own
licenses; see [NOTICE](./NOTICE) and the generated notices beside the web build.
