# Architecture

[Documentation](README.md) · [Operations](OPERATIONS.md) · [Deep architecture reference](../../server/docs/architecture.md)

Taskonaut supplies identity, authorization, admission, presentation, accounting and
storage policy around Pydantic AI and Harness. Temporal owns durable execution.
LiteLLM provides model routes. Runners provide isolated computers.

```mermaid
flowchart LR
  Client[Web chat or verified channel] --> API[API: authorize and save input]
  API --> DB[(PostgreSQL)]
  Coordinator[Coordinator: dispatch and reconcile] --> DB
  Coordinator --> Temporal[Temporal workflows]
  Temporal --> Worker[Worker: Pydantic AI and Harness]
  Worker --> Model[LiteLLM Responses and Decisions]
  Worker --> Runner[Isolated runner and computer]
  Worker --> Services[Authorized connected services]
  Worker --> DB
  Worker --> Objects[(Private object storage)]
  Broker[Broker: shared ownership and accounting] --> DB
  DB --> API
```

## A turn

1. The API verifies caller, conversation visibility and selected grants, then
   records the input with a deduplication identity.
2. The coordinator starts or signals the conversation's Temporal workflow. Only
   Temporal resumes active execution.
3. The workflow runs the agent through the SDK iterator. Harness supplies planning,
   skills, compaction, questions and delegation.
4. Every activity rechecks authority. A cached tool schema does not grant
   permission. An unknown external write keeps a durable receipt and is not retried.
5. Accepted answers and deferred questions are saved before workspace settlement.
   Saved downloads stay separate from the runner filesystem.

## Roles

| Boundary | Owner |
| --- | --- |
| Conversation, answer, question | API and database |
| Dispatch and recovery | Coordinator |
| Workflow and activity history | Temporal |
| Agent steps, tools and model calls | Worker |
| Shared model ownership and cost | Broker |
| Isolated shell/desktop | Runner |
| Immutable evidence and artifacts | Object storage |
| Credentials | Host services, never the model |

A standalone installation combines server roles. A split installation keeps them
separate but shares PostgreSQL, object storage and Temporal. The same image can run
any role; the role flag and configuration decide what it may do.

## Authorization

- A connection is a named grant, not a provider-wide account.
- Account, project, repository, library or namespace scope narrows visibility.
- A read-only grant exposes no write. A write grant still needs an operation in the
  finite catalog and, where required, an explicit effect.
- A prompt, skill or approval cannot restore a revoked grant.
- Provider arguments are validated against the live definition. A changed schema or
  removed tool fails closed.

## Models and cost

LiteLLM routes carry two protocols:

- **Responses** for agent turns.
- **Decisions** for structured verdicts, such as reviewed delivery.

A route declares its roles, transport and, for Decisions, a verified bound. The
broker owns shared admission and accounting in a split installation. The host
reserves inference cost, records the receipt and recovers an interrupted request. A
failed model call is not replayed as success.

## Storage

- PostgreSQL stores application state in dedicated schemas. Each serving role
  verifies the [schema receipts](../../server/docs/schema-migrations.md) at startup.
- Object storage keeps immutable artifacts and evidence under the installation
  prefix. It is private and encrypted; the key belongs with the installation.
- `installation.json` records source revision, schema receipts and installation
  identity. Do not regenerate it while the data volume persists.
- Workspace files are separate from conversation history. A released runner is not a
  backup.

## Runners

A runner slot has its own storage, identity and preparation receipt. The receipt
binds the slot to the exact runner image and physical inventory. Reusing a runner
with a different image requires a matching slot; otherwise it reports `Invalid
physical inventory` or `Preparation receipt mismatch`. That is a safety check.

Runners can be Docker containers, Kubernetes workloads or retained Lambda computers.
The product keeps the session's scoped workspace identity and warns when an old
computer is unavailable.

## Further reading

- [Architecture and execution](../../server/docs/architecture.md)
- [Pydantic deployment contract](../../server/docs/pydantic-deployment.md)
- [PostgreSQL runtime](../../server/docs/postgres-runtime.md)
- [Object storage](../../server/docs/object-storage.md)
- [Reviewed delivery](../../server/docs/reviewed-delivery.md)
- [Connections](../../server/docs/connection-catalog.md)
