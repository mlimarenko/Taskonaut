# Native runtime performance

For a slow request, [export its recorded turn timeline](turn-timing.md) to compare
admission, setup, inference, persistence, and delivery. The exporter preserves
overlapping work and marks missing evidence rather than inventing durations.

The Pydantic execution core retains separate API, coordinator, broker, and
execution services. Within an execution process, Temporal uses the native
queue for workflow tasks, with separate model, computer/tool, and control
activity queues.
Long computer commands must not consume the capacity needed to admit another
model request, check authority, publish a result, or stop work.

The reserved source queue is not polled by this image. The worker group registers
one process owner before polling and shuts down as one group. Use the guarded
maintenance deployment for release changes; native rolling releases are not supported.

## Computer startup

Fresh text-only runs load packaged skills from an immutable catalog captured
before agent construction. They defer the SDK's eager computer acquisition and
Coder repository-context loading until a computer operation is needed.
The actual workspace acquisition and durable operations remain SDK-owned.
Repository instructions are supplied to the model before its first computer
action executes; a parallel batch cannot execute an uninformed write.
Existing workspace references, restoration, and delegated workspace sharing
retain their original authority boundaries.

The adapters check the pinned SDK capability shapes and require review if an SDK
upgrade changes those extension contracts.

## Capacity settings

Existing-product configuration passes these settings into the native runtime:

| Setting | Default | Scope |
| --- | --- | --- |
| `TEMPORAL_WORKER_ACTIVITIES` | 120 | Activity slots in each independently polled queue |
| `TEMPORAL_WORKFLOW_CACHE_SIZE` | 200 | Temporal worker workflow cache; zero disables caching |
| `TEMPORAL_DISPATCH_BATCH_SIZE` | 200 | Maximum newly reserved turns and bounded dispatch page |
| `TEMPORAL_DISPATCH_CONCURRENCY` | 10 | Concurrent workflow-start RPCs |
| `TASKONAUT_DATABASE_POOL_SIZE` | 8 | Connections in each native SQLAlchemy, canonical-reader SQLAlchemy, Harness, and canonical store pool |

SQLAlchemy overflow is disabled. The database setting is **per pool, per process**;
it is not a cluster-wide connection limit. Budget the sum across all deployed
roles and replicas, plus dedicated notification and ownership connections.
The existing broker's `MAX_CONCURRENT_MODEL_REQUESTS` remains a separate shared
model-admission limit.

PostgreSQL producers issue transaction-bound notifications. Rollback discards
them; commit wakes the coordinator. Notifications only shorten the wait:
persisted rows remain authoritative, and bounded polling recovers missed hints
or listener outages. Full successful batches drain without a polling sleep.
Network dispatch happens after the reservation transaction releases its locks.

## Read paths

Established-user GET requests use current product authority and a read-only
native profile projection. They do not update the cached profile or acquire its
writer lock. First projection and mutations retain their locked paths. Native
disable/epoch checks and response-time canonical revocation checks remain active.

Combined history reads release their native connection before rechecking
canonical access, which itself reads native account controls. This permits a
one-connection pool without borrowing recursively from it.

Live streams authorize at admission and after each event/idle wait. Every
delivered event still receives a fresh check; adjacent iterations no longer
repeat the same pre-wait check.

## Qualification

```sh
uv sync --frozen
uv run --frozen --directory native ruff check src
uv run --frozen --directory native pyright
```

The budget, contention, dispatch-capacity and replay modules referenced by
earlier revisions are no longer in the repository. Observe those properties
against a disposable PostgreSQL destination and a real local Temporal server
through the actual self-hosted application: hold a writer or pool connection and
confirm the other request waits on the database instead of blocking the event
loop. Source checks alone do not establish these behaviors.

Before release, run baseline and candidate through the supported existing-product
local entrypoint with isolated PostgreSQL, S3, and Temporal, and the scoped E2E
launcher. Exercise the same authenticated reads under writer contention, a burst
of new conversations, a fresh text-only request, and a computer write/read plus
follow-up using a real configured model. Retain exact revisions, raw HTTP/SQL
observations, and real UI recordings. Local samples are not production
percentiles or a claim of fourfold throughput from four worker pools.
