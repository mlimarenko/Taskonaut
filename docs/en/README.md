<p align="center">
  <img src="../../server/native/web/assets/taskonaut-mark.svg" alt="Taskonaut mark" width="72">
</p>

<h1 align="center">Taskonaut documentation</h1>
<p align="center">A self-hosted AI workspace for coding and connected-service work.</p>

<p align="center">
  <a href="https://github.com/mlimarenko/taskonaut/releases"><img src="https://img.shields.io/github/v/release/mlimarenko/taskonaut?style=flat-square&amp;logo=github&amp;color=16855b" alt="Version"></a>
  <a href="https://hub.docker.com/r/pipingspace/taskonaut-server"><img src="https://img.shields.io/docker/pulls/pipingspace/taskonaut-server?style=flat-square&amp;logo=docker&amp;logoColor=white&amp;color=2496ed" alt="Docker pulls for pipingspace/taskonaut-server"></a>
</p>

<p align="center">
  <b>English</b> · <a href="../ru/README.md">Русский</a>
</p>

Taskonaut connects a model to repositories, issue trackers, chat, search and
infrastructure through named connections. A visible process plans the work,
Temporal keeps it running, and an isolated runner provides a computer.

Secrets stay out of conversation history. External writes are recorded; an
uncertain write is held for reconciliation, not retried.

## Start here

| I want to… | Read |
| --- | --- |
| Install Taskonaut and send a first message | [QUICKSTART.md](QUICKSTART.md) |
| Reset a lost standalone administrator password | [Password recovery](../../server/deploy/docker/README.md#lost-standalone-administrator-password) |
| Connect an MCP client to my account | [Personal MCP access](CONNECTORS.md#personal-mcp-access) |
| Tour the workspace and prepare a demo | [UI-TOUR.md](UI-TOUR.md) |
| Check spend and understand charges | [Settings and reports](UI-TOUR.md#settings-and-reports) |
| Connect GitLab, SonarQube, Slack, YouTrack or another service | [CONNECTORS.md](CONNECTORS.md) |
| Build a flow: blocks, transitions and examples | [FLOWS.md](FLOWS.md) |
| Deploy, upgrade, back up and recover an installation | [OPERATIONS.md](OPERATIONS.md) |
| Understand reviewed delivery and acceptance | [DELIVERY.md](DELIVERY.md) |
| Understand execution, roles and storage | [ARCHITECTURE.md](ARCHITECTURE.md) |
| Read the deep implementation reference | [server/docs/README.md](../../server/docs/README.md) |

## What Taskonaut is

- **A visible process.** Every run is a graph of steps. The chat updates the
  current step in place; earlier steps keep their tool calls and result.
- **A durable turn.** Temporal owns execution. The run survives restart, a slow
  provider and browser closure.
- **An isolated workspace.** A runner gives the agent a shell, files and optionally
  a desktop. Files and conversation history survive after the computer is released.
- **An explicit access model.** One provider can have several named accounts. Each
  connection has scope, a read-only flag, write consent and tool exclusions.
- **A delivery gate.** An independent reviewer checks the exact merge-request head.
  The host merges only the reviewed head, or waits for an owner decision.

## Repository layout

| Path | Contents |
| --- | --- |
| `server/native/` | Native runtime, API, worker, workflows and web UI |
| `server/app/` | Connector services, provider adapters and product storage |
| `server/deploy/docker/` | Docker installation and upgrade helper |
| `server/docs/` | Deep runtime, delivery, storage and recovery reference |
| `images/` | Server and runner image definitions |
| `docs/en/`, `docs/ru/` | Product and operations guides in two languages |

## Language and boundaries

The English and Russian guides describe the same product. Code, configuration
keys, protocol names and commands stay literal in both. The deep reference in
`server/docs/` owns runtime contracts, schema receipts, maintenance and recovery.
