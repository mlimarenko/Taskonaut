<p align="center">
  <img src="./server/native/web/assets/taskonaut-mark.svg" alt="Taskonaut mark" width="96">
</p>

<h1 align="center">Taskonaut</h1>
<p align="center">A self-hosted AI workspace for coding and connected-service work.</p>

<p align="center">
  <a href="./LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-2f6fed?style=flat-square" alt="License"></a>
  <a href="./server/docs/pydantic-deployment.md"><img src="https://img.shields.io/badge/self--hosted-yes-2f6fed?style=flat-square" alt="Self-hosted"></a>
  <a href="./server/docs/architecture.md"><img src="https://img.shields.io/badge/Pydantic%20AI-2.59-8b5cf6?style=flat-square" alt="Pydantic AI"></a>
  <a href="./server/docs/architecture.md"><img src="https://img.shields.io/badge/Temporal-durable-0f9d58?style=flat-square" alt="Temporal"></a>
</p>

<p align="center">
  <b>English</b> · <a href="./docs/ru/README.md">Русский</a>
</p>

<p align="center">
  <picture>
    <source media="(prefers-reduced-motion: reduce)" srcset="./server/docs/assets/native/home.png">
    <img src="./server/docs/assets/native/home.gif" width="1180" alt="Taskonaut new chat with the process selector and the workspace sidebar.">
  </picture>
  <br>
  <sub>Current UI with anonymized data.</sub>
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

Install the latest release:

```sh
curl -fsSL https://raw.githubusercontent.com/mlimarenko/taskonaut/master/server/deploy/docker/install.sh | sh
```

For this and later releases, the tag in the URL selects the version to install:

```sh
VERSION=0.0.7
curl -fsSL "https://raw.githubusercontent.com/mlimarenko/taskonaut/v${VERSION}/server/deploy/docker/install.sh" | sh
```

The installer asks for the model gateway URL, key and model,
verifies the release bundle's SHA-256, and starts Taskonaut with PostgreSQL,
S3-compatible object storage and Temporal in one Compose project.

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

Development with Python 3.13, uv, Node.js and npm:

```sh
uv sync --frozen --group server-dev
uv run --no-sync --directory server taskonaut dev --port 8787
```

Open `http://127.0.0.1:8787`. Local chat needs `LITELLM_API_BASE`,
`LITELLM_API_KEY` and `TASKONAUT_MODEL` for an alias available to that key. Set
`WORKSPACE_PASSWORD` privately to create the local administrator.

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

Taskonaut ships with fourteen connectors. In **Settings → Connections → Add
connection**, choose a service and give the connection a name.

<img src="./server/docs/assets/native/connectors.png" width="680" alt="Taskonaut's Add a named connection dialog showing all fourteen connector cards.">

| Connector | What it is for | Access |
| --- | --- | --- |
| **GitLab** | Repositories, merge requests, pipelines | Project scope; writes need a grant |
| **GitHub** | Repositories, issues, pull requests, workflows | Repository scope; reads and writes are separate |
| **YouTrack** | Issues, articles, comments | Project scope; writes need consent |
| **Linear** | Issues, projects, teams | OAuth; finite issue and project operations |
| **Notion** | Pages and databases | OAuth |
| **Slack** | Channels, threads, messages | Bot or personal; personal stays private |
| **SonarQube** | Analyses, findings, quality gates | Account-wide reads; gate changes need consent |
| **[IronRAG](https://github.com/mlimarenko/IronRAG)** | Knowledge base search and document reads | Library scope |
| **GlitchTip** | Error issues | OAuth; project scope |
| **Planfix** | Projects and tasks | Project-number scope |
| **[Piping](https://github.com/mlimarenko/piping)** | Infrastructure, host inventory and connections | Selected MCP endpoint and operation catalog |
| **SSH** | Read-only host commands and approved operations | Target and user are part of the connection |
| **Kubernetes** | Namespace, workload and event reads; approved actions | Namespace scope |
| **HTTP API** | One reviewed HTTP endpoint | Fixed path prefix; not a general fetcher |

Select named connections per chat. Each has its own scope and write policy.
Operations outside the connector catalog are refused before dispatch; writes
require a grant. See [CONNECTORS.md](./docs/en/CONNECTORS.md).

## Documentation

| Topic | English | Русский |
| --- | --- | --- |
| Product overview and doc map | [docs/en/README.md](./docs/en/README.md) | [docs/ru/README.md](./docs/ru/README.md) |
| Install, first chat, first delivery | [QUICKSTART.md](./docs/en/QUICKSTART.md) | [QUICKSTART.md](./docs/ru/QUICKSTART.md) |
| Workspace tour and 15-minute demo | [UI-TOUR.md](./docs/en/UI-TOUR.md) | [UI-TOUR.md](./docs/ru/UI-TOUR.md) |
| Connect and configure services | [CONNECTORS.md](./docs/en/CONNECTORS.md) | [CONNECTORS.md](./docs/ru/CONNECTORS.md) |
| Build a flow: blocks and examples | [FLOWS.md](./docs/en/FLOWS.md) | [FLOWS.md](./docs/ru/FLOWS.md) |
| Deploy, upgrade, back up, recover | [OPERATIONS.md](./docs/en/OPERATIONS.md) | [OPERATIONS.md](./docs/ru/OPERATIONS.md) |
| Reviewed delivery and acceptance | [DELIVERY.md](./docs/en/DELIVERY.md) | [DELIVERY.md](./docs/ru/DELIVERY.md) |
| Execution and storage model | [ARCHITECTURE.md](./docs/en/ARCHITECTURE.md) | [ARCHITECTURE.md](./docs/ru/ARCHITECTURE.md) |
| Deep technical reference | [server/docs/README.md](./server/docs/README.md) | — |

## Develop

Use the repository root for `uv`, Node.js and npm. The dev command starts its own
local Temporal server. Separate API and worker processes are in the
[usage guide](./server/docs/usage.md#separate-api-and-workers-standalone-installations).

See [contributing](./CONTRIBUTING.md), [security](./SECURITY.md),
[provenance](./PROVENANCE.md), [license](./LICENSE) and [notices](./NOTICE).

## License

Apache License 2.0. Taskonaut includes third-party components under their own
licenses; see [NOTICE](./NOTICE) and the generated notices beside the web build.
