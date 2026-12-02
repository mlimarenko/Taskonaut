# Documentation

[Project overview and installation](../README.md)

## Install and operate

| Guide | Purpose |
| --- | --- |
| [Using Taskonaut](usage.md) | Chat, computer, files, connected accounts and task channels |
| [Architecture](architecture.md) | Execution ownership, service roles and storage boundaries |
| [Docker installation](../deploy/docker/README.md) | Fresh v1 installation, roles and maintenance upgrades |
| [Deployment contract](pydantic-deployment.md) | Runtime configuration, schema receipts and maintenance interfaces |
| [Authentication](authentication.md) | Organization SSO/OIDC and Cloudflare edge identity |
| [Cloudflare Access](cloudflare-access.md) | Preserve the existing edge and origin identity boundary |
| [Automations](pydantic-automations.md) | Canonical definitions, admission fences and current authoring |
| [GitHub R&D workflow](github-rd-workflow.md) | Pinned GitHub comparison, retained report and context manifest |
| [Runtime performance](pydantic-performance.md) | Activity queues, capacity and computer startup |
| [PostgreSQL runtime](postgres-runtime.md) | Canonical source and native schema ownership |
| [Schema baseline](schema-migrations.md) | Fresh v1 provisioning, receipts and verification |
| [Object storage](object-storage.md) | Private file storage and backup requirements |
| [UI components](shadcn-ui.md) | Shared controls, frontend build and browser checks |
| [Debug traces](debug-traces.md) | Exporting and sharing an ATIF session trace |
| [Verification](verification.md) | Source, package, and runtime checks and their limits |

## Maintenance and recovery

| Guide | Purpose |
| --- | --- |
| [Workspace recovery](pydantic-workspace-recovery.md) | Checkpoint, cold restore and uncertain effects |
| [Worker checkpoint handoff](worker-checkpoint-handoff.md) | Move a pinned agent turn at a settled deployment checkpoint |
| [Worker adoption bridge](worker-adoption-bridge.md) | Controlled same-image transition for the authorized retained-runner rebind |
| [Localization](localization.md) | Product locale and message ownership |

Historical designs, rollout reports and removed migration guides remain in Git
history. They describe their recorded revision and are not instructions for
starting or operating the current v1 runtime.
