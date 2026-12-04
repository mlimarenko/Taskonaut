# Taskonaut

Taskonaut is a shared AI workspace for coding and connected-service tasks. Chat
with an agent, answer its questions, inspect its computer and retain files and
conversation history. Pydantic AI Harness provides agent execution, Temporal
provides durable workflows, and explicitly configured runners provide computers.

<picture>
  <source media="(prefers-reduced-motion: reduce)" srcset="server/docs/assets/native/home.png">
  <img src="server/docs/assets/native/home.gif" width="1280" alt="New chat and Settings share one sidebar. A release check shows its parameters and assigned connection, followed by the saved reply and its recorded steps.">
</picture>

Both themes show the same sample release check. The conversation and run data are synthetic; the demo makes no model or external service calls.

Public releases contain the source and [release notes](CHANGELOG.md). Build
images from the selected release using the Docker installation guide.

## Install and operate

Follow the [Docker installation guide](server/deploy/docker/README.md). It
describes required database, object storage, Temporal, inference and runner
configuration for a fresh v1 installation. On a Linux Docker host, you can
[prepare an isolated shell slot](server/deploy/docker/README.md#one-shell-slot-on-compose)
for a session without Kubernetes. An empty inventory leaves computers unassigned.

A fresh installation starts from empty, dedicated database schemas and a private
bucket. There is no data or configuration migration from an older product. If
the owner carries existing financial commitments, that is a separate protected
`install-financial-state` operation with its own provenance and independent
acceptance, not part of the ordinary installer. Future maintenance upgrades
preserve protected installation state and require the documented stopped/drained
runtime; follow the guide rather than resetting schemas.
See [authentication](server/docs/authentication.md), [usage](server/docs/usage.md)
and the [documentation index](server/docs/README.md).

## Develop

Use Python 3.13, uv, Node.js and npm from the repository root. For local chat,
configure `LITELLM_API_BASE`, `LITELLM_API_KEY` and `TASKONAUT_MODEL` with an
alias available to that key. Set `WORKSPACE_PASSWORD` privately to create the
local administrator on first startup.

```sh
uv sync --frozen --group server-dev
uv run --no-sync --directory server taskonaut dev --port 8787
```

Open `http://127.0.0.1:8787`. The dev command starts its own local Temporal
server. Use the [standalone API and worker instructions](server/docs/usage.md#separate-api-and-workers-standalone-installations)
to run those processes separately. See [contributing](CONTRIBUTING.md),
[security](SECURITY.md), [provenance](PROVENANCE.md), [license](LICENSE) and
[notices](NOTICE).
