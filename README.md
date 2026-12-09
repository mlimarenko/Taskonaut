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
    <img src="./server/docs/assets/native/home.gif" width="1180" alt="A tour of Taskonaut: a new chat with a selected process, the three connected accounts it may use, the process list, and the visual flow constructor with its agent, decision, condition and gate steps, their transitions, the route list and the block palette.">
  </picture>
  <br>
  <sub>An illustrative tour of the current UI. Labels are anonymized; it shows no client data, credentials or external links.</sub>
</p>

Taskonaut is one place to ask for work that touches code, repositories, issue
trackers, chat, search and infrastructure. The agent plans in a visible process,
runs inside an isolated workspace, and uses only the accounts and tools you
explicitly connect. A turn survives process restarts because Temporal owns its
execution, not the browser tab.

It is built for teams that want useful automation without handing an agent a
blank cheque: every connection is a named grant, every write can require an
explicit effect, and every reviewed delivery has an explicit acceptance policy:
a host merge only after independent review, or an external owner decision.

## ✨ Why teams use Taskonaut

- **One workspace, not a pile of tabs.** Code, GitLab/GitHub, YouTrack, Slack,
  SonarQube, search and infrastructure share one conversation and one run history.
- **A visual flow constructor.** Build a process from agent, condition, wait,
  connector and workspace blocks; publish an immutable revision and pin it per chat.
- **Durable by design.** Temporal keeps the turn, its steps and its external
  effects recoverable across restarts, redeploys and slow providers.
- **Access you can explain.** A provider is not an account. Each connection is a
  named instance with its own scope, read-only flag, write consent and exclusions.
- **Real computers when needed.** Prepared Docker, Kubernetes or Lambda workspaces
  give the agent a shell, files and a desktop without exposing your host.
- **Reviewed delivery.** An independent reviewer records technical and product
  judgments; CI and provider evidence are read at the exact merge-request head.
  The host merges only that reviewed head. An owner policy can require an external
  human decision instead, and the merge request waits for it.
- **Models and channels stay pluggable.** LiteLLM routes provide models; the same
  workspace is reachable from the web UI, Slack, Telegram, the API and schedules.

## 🚀 Quick start

Install a published release with one command:

```sh
curl -fsSL https://raw.githubusercontent.com/mlimarenko/taskonaut/v0.0.4/server/deploy/docker/install.sh | sh -s -- --version 0.0.4
```

The installer asks for the model gateway URL, key, model and public origin,
verifies the release bundle's SHA-256, and starts Taskonaut with PostgreSQL,
S3-compatible object storage and Temporal in one Compose project. Pass the same
values as options for an unattended install; `sh install.sh --help` lists them.

To use an existing database, object storage or Temporal service, run the helper
from a source checkout instead:

```sh
cd server/deploy/docker
sh taskonaut.sh up
```

For the split API/coordinator/broker/worker topology:

```sh
TASKONAUT_INSTALL_TOPOLOGY=split sh taskonaut.sh up
```

The helper validates the `.env`, waits for service health and, in split mode, the
activation job. Follow the [installation guide](./server/deploy/docker/README.md)
for the required database, object storage, Temporal, inference and runner values.

A fresh v1 installation starts from dedicated database schemas and a private
bucket; it does not migrate data or configuration from an older product. Future
maintenance upgrades preserve protected installation state and require the
documented stopped/drained runtime. A public release contains the source and
[release notes](./CHANGELOG.md); build its image from the selected release using
the Docker guide.

Development, with Python 3.13, uv, Node.js and npm:

```sh
uv sync --frozen --group server-dev
uv run --no-sync --directory server taskonaut dev --port 8787
```

Open `http://127.0.0.1:8787`. Local chat needs `LITELLM_API_BASE`,
`LITELLM_API_KEY` and `TASKONAUT_MODEL` for an alias available to that key. Set
`WORKSPACE_PASSWORD` privately to create the local administrator on first start.

## 🧭 A small example

```text
Fix the open SonarQube findings in example-app,
open a merge request, and keep the change within the application code.
```

Taskonaut reads the Sonar report, confirms the repository and base SHA, plans the
change, creates a branch through GitLab, opens one merge request, waits for its
`merge_request_event` pipeline, and submits the exact head for review. The chat
shows the merge-request link and the acceptance state. A blocked result names the
missing evidence or the provider error instead of claiming success.

More examples: [connect a service](./docs/en/CONNECTORS.md), [run a goal and a
reviewed delivery](./docs/en/QUICKSTART.md), [operate an installation](./docs/en/OPERATIONS.md).

## 🔌 Connect what you already use

Taskonaut ships with fourteen connectors. Each one is a named account with its
own scope and write policy:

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

Connections are configured in **Settings → Connections** and selected for a chat.
Each connection is a named account with a finite operation catalog; an operation
outside it is refused before dispatch, and writes stay off until the grant allows
them. Full model: [CONNECTORS.md](./docs/en/CONNECTORS.md).

## 📚 Documentation

| Topic | English | Русский |
| --- | --- | --- |
| Product overview and doc map | [docs/en/README.md](./docs/en/README.md) | [docs/ru/README.md](./docs/ru/README.md) |
| Install, first chat, first delivery | [QUICKSTART.md](./docs/en/QUICKSTART.md) | [QUICKSTART.md](./docs/ru/QUICKSTART.md) |
| Connect and configure services | [CONNECTORS.md](./docs/en/CONNECTORS.md) | [CONNECTORS.md](./docs/ru/CONNECTORS.md) |
| Build a flow: blocks and examples | [FLOWS.md](./docs/en/FLOWS.md) | [FLOWS.md](./docs/ru/FLOWS.md) |
| Deploy, upgrade, back up, recover | [OPERATIONS.md](./docs/en/OPERATIONS.md) | [OPERATIONS.md](./docs/ru/OPERATIONS.md) |
| Reviewed delivery and acceptance | [DELIVERY.md](./docs/en/DELIVERY.md) | [DELIVERY.md](./docs/ru/DELIVERY.md) |
| Execution and storage model | [ARCHITECTURE.md](./docs/en/ARCHITECTURE.md) | [ARCHITECTURE.md](./docs/ru/ARCHITECTURE.md) |
| Deep technical reference | [server/docs/README.md](./server/docs/README.md) | — |

## 🛠️ Develop

Use the repository root for `uv`, Node.js and npm. The dev command starts its own
local Temporal server. Separate API and worker processes are described in the
[usage guide](./server/docs/usage.md#separate-api-and-workers-standalone-installations).

See [contributing](./CONTRIBUTING.md), [security](./SECURITY.md),
[provenance](./PROVENANCE.md), [license](./LICENSE) and [notices](./NOTICE).

## 📄 License

Apache License 2.0. Taskonaut includes third-party components under their own
licenses; see [NOTICE](./NOTICE) and the generated notices beside the web build.
