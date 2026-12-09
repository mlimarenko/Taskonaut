# Documentation

[Project overview](../../README.md) · [First installation](../deploy/docker/README.md#first-installation)

User-facing guides in two languages: [English](../../docs/en/README.md) · [Русский](../../docs/ru/README.md).

## Install and operate

| Guide | Purpose |
| --- | --- |
| [Using Taskonaut](usage.md) | Chat, [goal commands](usage.md#goals), files, connected accounts and task channels |
| [Workspace tour](../../docs/en/UI-TOUR.md) | Screen-by-screen UI map and a 15-minute demo path |
| [Architecture](architecture.md) | Execution ownership, service roles and storage boundaries |
| [Docker installation](../deploy/docker/README.md) | Fresh installation, roles and upgrades; [prepare a runner](../../images/runner/README.md) for a computer |
| [Deployment contract](pydantic-deployment.md) | Runtime configuration, schema receipts and maintenance interfaces |
| [Authentication](authentication.md) | Organization SSO/OIDC and Cloudflare edge identity |
| [Cloudflare Access](cloudflare-access.md) | Preserve the existing edge and origin identity boundary |
| [Connections](connection-catalog.md) | Select accounts and tools; [GitHub publication](native-github-workflows.md) and [Slack message delivery](slack-message-integrity.md) |
| [Model routes](model-routes.md) | Choose gateway models and protocols; [cost capture and recovery](inference-cost-capture.md) |
| [Automations](pydantic-automations.md) | Definitions and admission; [default workflow](default-workflow.md) and [GitHub R&D workflow](github-rd-workflow.md) |
| [Delegated conversations](subagent-chats.md) | Follow an assignment or coordinate [a swarm](native-swarms.md) |
| [Working updates](work-progress.md) | Distinguish progress from [public commentary and the saved answer](native-commentary.md) |
| [Native desktop input](native-input.md) | Edit, click and scroll in a prepared Linux computer |
| [Runtime performance](pydantic-performance.md) | Activity queues, capacity and computer startup |
| [PostgreSQL runtime](postgres-runtime.md) | Canonical source and native schema ownership |
| [Schema baseline](schema-migrations.md) | Fresh v1 provisioning, receipts and verification |
| [Object storage](object-storage.md) | Private file storage and backup requirements |
| [UI components](shadcn-ui.md) | Shared controls, frontend build and browser checks |
| [Debug traces](debug-traces.md) | Export session activity; [trace a slow turn](turn-timing.md) to inspect Temporal timings |
| [Verification](verification.md) | Check source and packages; [verify a running installation](runtime-verification.md) against its operator's evidence |
| [Reviewed delivery](reviewed-delivery.md) | Reviewed merge gate and explicit stand acceptance |

## Maintenance and recovery

| Guide | Purpose |
| --- | --- |
| [Workspace recovery](pydantic-workspace-recovery.md) | Checkpoint a conversation, reconnect its prepared runner and handle unavailable files |
| [Retained Lambda computers](aws-lambda-microvms.md) | What happens to historical computer references |
| [Maintenance activation](maintenance-activation.md) | [Stop serving roles](role-quiescence.md) and account for [already accepted steering](accepted-steering-maintenance.md) |
| [Worker checkpoint handoff](worker-checkpoint-handoff.md) | Move a pinned agent turn at a settled deployment checkpoint |
| [Worker adoption bridge](worker-adoption-bridge.md) | Controlled same-image transition for the authorized retained-runner rebind |
| [History handoff](pydantic-history-handoff.md) | When a workflow continues with new history and how [history compression](pydantic-history-efficiency.md) affects replay |
| [Localization](localization.md) | Product locale and message ownership |

Historical designs, rollout reports and removed migration guides remain in Git
history. They describe their recorded revision and are not instructions for
starting or operating the current v1 runtime.
