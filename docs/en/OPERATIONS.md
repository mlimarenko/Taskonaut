# Operate an installation

[Documentation](README.md) · [Quick start](QUICKSTART.md) · [Architecture](ARCHITECTURE.md)

Taskonaut is stateful. PostgreSQL keeps conversations, grants, receipts and
installation state; object storage keeps immutable artifacts; Temporal keeps
execution durable; runners provide isolated computers.

## Roles

| Role | Responsibility |
| --- | --- |
| `api` | HTTP surface, sessions, files, settings and web UI |
| `coordinator` | Dispatch, reconciliation and workflow ownership |
| `broker` | Shared model ownership, admission and accounting |
| `worker` | Agent execution, tools and connector calls |
| `proxy` | Ingress, broker routing and readiness gate |
| `database` | PostgreSQL product and native schemas |
| `object storage` | Private artifacts and immutable evidence |
| `Temporal` | Durable workflows and activities |
| `runner` | Isolated shell/desktop workspace |

A standalone installation combines server roles. A split installation runs
`api`, `coordinator`, `broker` and `worker` separately. Do not mix a running split
installation with a standalone setup on the same state.

## Health

Run `sh taskonaut.sh status` in the Docker installation directory. In split,
check each role's `/health` response headers: `X-Taskonaut-Role`,
`X-Taskonaut-Build`, `X-Taskonaut-Core` and `X-Taskonaut-Owner`. The JSON
body alone does not identify the build.

```sh
docker compose ps -a
docker compose logs setup
docker compose logs --tail=100
```

For standalone, inspect `app`. In split, check `api`, `coordinator`, `worker`
and `broker` separately.

Kubernetes:

```sh
kubectl -n taskonaut get pods
kubectl -n taskonaut rollout status deploy/api-server
kubectl -n taskonaut rollout status deploy/worker-server
```

After an Argo CD sync, check the rollout and pod identities. `Synced` with a
crashing pod is not success. A public `/broker/health` must return the broker
identity, not the API.

## Install

Follow the [Docker installation guide](../../server/deploy/docker/README.md).
Standalone can bundle PostgreSQL and object storage. Split needs external
services and a [published default process](../../server/deploy/docker/README.md#first-split-startup)
before activation. Both can run the included Temporal server. A successful
readiness check does not prove that a model can answer.

## Upgrade

Use the upgrade helper, not a hand-edited schema or `docker compose up` on a
changed image. The image embeds its source revision. The command, its checks and
the drain sequence are in
[planned package upgrades](../../server/deploy/docker/README.md#planned-package-upgrades).

For a native v2 database, follow the [offline upgrade](../../server/docs/schema-migrations.md#offline-upgrade-from-native-v2).
The `--verify-only` procedure below cannot change the schema.

A pending effect or uncertain inference receipt can prevent `drained`; keep the
current roles running. Do not reset schemas, regenerate the encryption key or
bypass an unknown external effect.

Kubernetes and Argo CD:

The cluster deployment has a deployment-specific selective procedure ("Server
update without a schema migration") in the infrastructure repository's Taskonaut
deployment guide. It starts the native upgrade with `begin-upgrade`, proves all
four roles stopped, runs `apply-upgrade --verify-only` from the candidate image,
applies only the reviewed serving Deployments and their changed ConfigMaps, then
finalizes and resumes.
Do not sync or prune the whole Argo application or held Jobs.

Read-only checks after the selected resources are applied:

```sh
kubectl -n taskonaut rollout status deploy/api-server
kubectl -n taskonaut rollout status deploy/worker-server
```

Check the running image, installation revision, role health and a real request.
`Synced` alone is not proof.

## Runners

A runner slot has its own storage, identity and preparation receipt. One slot
belongs to one session at a time. Follow the [Compose shell slot procedure](../../server/deploy/docker/README.md#one-shell-slot-on-compose)
before first use. `prepare-runner` takes **bytes per volume** and **inodes per
volume**, in that order.

An image upgrade requires a matching preparation receipt. `Invalid physical
inventory` or `Preparation receipt mismatch` means the slot does not match the
image. Rotate to a fresh slot or keep the known-good image; clearing a slot can
destroy workspace data.

## Backup and restore

Back up PostgreSQL and object storage as one recovery point. History, grants,
acceptance records and installation state reference object ids.

- PostgreSQL: use the provider's consistent backup for product and native schemas.
- Object storage: versioned private bucket, installation prefix and encryption key.
- Installation state: preserve `installation.json`; never regenerate it while the
  database volume persists.
- Test a restore against a separate installation.

## Maintenance and recovery

Pause, drain, finalize and resume are separate operations. Use the documented
procedure when a deployment must stop serving:

- [Maintenance activation](../../server/docs/maintenance-activation.md)
- [Role quiescence](../../server/docs/role-quiescence.md)
- [Workspace recovery](../../server/docs/pydantic-workspace-recovery.md)
- [Worker checkpoint handoff](../../server/docs/worker-checkpoint-handoff.md)
- [History handoff](../../server/docs/pydantic-history-handoff.md)

Saved answers and deferred questions are stored before workspace settlement. A
runner filesystem is not a backup; downloads remain separate. A reconnecting
conversation may warn that its old computer is unavailable.

## Observability

- The chat shows recorded steps and visits. Expand an earlier turn or open **Step
  details**.
- **Debug trace** exports session activity for a slow or failed turn.
- [Turn timing](../../server/docs/turn-timing.md) explains where a turn spends
  time; [debug traces](../../server/docs/debug-traces.md) describes the export.
- Structured logs can be exported over OTLP/HTTP. Set `OTEL_LOGS_EXPORTER=otlp`
  and either `OTEL_EXPORTER_OTLP_LOGS_ENDPOINT` (exact `/v1/logs` URL) or a base
  `OTEL_EXPORTER_OTLP_ENDPOINT`; external origins must use HTTPS.
  `OTEL_RESOURCE_ATTRIBUTES` can add `deployment.environment.name` and `host.name`.
- GlitchTip/Sentry error reporting is opt-in: set the DSN file and an HTTPS
  origin. It does not replace role health.
- **Settings** overview shows Lens export status to administrators. `HTTP accepted`
  means the collector accepted the request, not that ingestion or workers are
  healthy.

## Security

- Keep provider credentials in the host secret store, never in chat or a repository.
- Use OIDC/OAuth for people and separate named connections for machine work.
- Keep write grants narrow. Revoke a connection instead of editing its history.
- Preserve `installation.json`, the encryption key and the object prefix as one unit.
- A public route change is a security change: check `/broker/health` and the
  ingress readiness marker.

## Related

- [Connect and configure services](CONNECTORS.md)
- [Reviewed delivery](DELIVERY.md)
- [Architecture](ARCHITECTURE.md)
- [Deep technical reference](../../server/docs/README.md)
