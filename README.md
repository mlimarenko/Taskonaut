# Taskonaut

Taskonaut is a shared AI workspace for coding and connected-service tasks. Chat
with an agent, answer its questions, inspect its computer and retain files and
conversation history. Pydantic AI Harness provides agent execution, Temporal
provides durable workflows, and explicitly configured runners provide computers.

<picture>
  <source media="(prefers-color-scheme: light)" srcset="server/docs/assets/native/home-light.png">
  <img src="server/docs/assets/native/home.png" width="1280" alt="Taskonaut composer and recent sessions">
</picture>

The screenshots use synthetic account, model and session data.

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

Use Python 3.13 and the product uv workspace from the repository root:

```sh
uv sync --frozen --group server-dev
uv run --no-sync --directory server taskonaut dev --port 8787
```

Configure the required services before starting. See [contributing](CONTRIBUTING.md),
[security](SECURITY.md), [provenance](PROVENANCE.md), [license](LICENSE) and
[notices](NOTICE).
