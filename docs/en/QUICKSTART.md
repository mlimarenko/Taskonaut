# Quick start

[Documentation](README.md) · [Connect services](CONNECTORS.md) · [Operations](OPERATIONS.md)

This page takes a fresh checkout to a chat, a goal and a reviewed merge request.
Provider credentials are covered in the linked pages. For a screen-by-screen tour,
see [UI-TOUR.md](UI-TOUR.md).

## 1. Run Taskonaut

### Docker

You need Linux Docker, PostgreSQL, private object storage, Temporal and a
LiteLLM-compatible inference endpoint.

Install the latest release:

```sh
curl -fsSL https://raw.githubusercontent.com/mlimarenko/taskonaut/master/server/deploy/docker/install.sh | sh
```

The script defaults to the latest release. To pin a version, use the matching
tag and `--version`:

```sh
VERSION=0.0.6
curl -fsSL "https://raw.githubusercontent.com/mlimarenko/taskonaut/v${VERSION}/server/deploy/docker/install.sh" | sh -s -- --version "${VERSION}"
```

Or build from a checkout:

```sh
cd server/deploy/docker
cp .env.example .env
# Fill the required values. Never commit or paste secrets into chat.
sh taskonaut.sh up
```

Split roles:

```sh
TASKONAUT_INSTALL_TOPOLOGY=split sh taskonaut.sh up
```

Check the installation:

```sh
docker compose ps -a
docker compose logs setup
```

The helper checks health, not only running containers. A release is accepted only
when the image digest and source revision match the release receipt.

### Development

Use Python 3.13, uv, Node.js and npm from the repository root.

```sh
uv sync --frozen --group server-dev
uv run --no-sync --directory server taskonaut dev --port 8787
```

Open `http://127.0.0.1:8787`. Local chat needs `LITELLM_API_BASE`,
`LITELLM_API_KEY` and `TASKONAUT_MODEL`. Set `WORKSPACE_PASSWORD` to create the
local administrator.

## 2. Start a chat

1. Choose **New chat** and select **Public** or **Private**.
2. Keep the default process or select another published revision.
3. Open **Process settings** to inspect the process, model, connections and
   launch details.
4. Fill required values without a default.
5. Send the first message.

A chat keeps its process revision, values and connections even if the workspace
default changes later. Start a new chat for another configuration. Chat settings
do not change schedules, API entries or external triggers.

## 3. Ask for a result

Name the repository, the outcome and the boundary:

```text
In example/example-app, fix the open SonarQube findings in the
application code. Keep Dockerfile and CI ownership findings out of scope.
Open one merge request and show me its link.
```

The agent confirms the project, branch and base SHA, reads the files, plans the
change, applies it through GitLab, opens one merge request and waits for its
`merge_request_event` pipeline. The chat shows the link and acceptance state. A
blocked result names the missing evidence or provider error.

## 4. Goals

`/goal` keeps one objective across turns. Questions and approvals still require
answers; a goal never grants new permissions.

| Command | Action |
| --- | --- |
| `/goal <objective>` | Start a goal, replacing an existing one |
| `/goal` | Select goal mode in the composer |
| `/goal edit <objective>` | Revise the objective |
| `/goal pause` | Pause work and automatic continuation |
| `/goal resume` | Resume with the saved model and accounts |
| `/goal clear` | Stop the goal and keep the conversation |

## 5. Connect a service

Open **Settings → Connections**, create a named instance and choose its scope.
One GitLab installation can have a read-only connection and a separate writable
delivery connection.

Select the connection in the chat settings before sending work. A chat without a
selected connection cannot use that service.

Examples:

- **GitLab:** read projects, files, branches and pipelines; create a commit and
  merge request when the grant allows writes.
- **SonarQube:** read analysis and findings for an exact project, branch and
  revision.
- **Slack:** read channels and threads, or send as the bot or a personal account.
- **YouTrack:** read issues and articles; write inside an enrolled project with
  write consent.

More: [CONNECTORS.md](CONNECTORS.md).

## 6. Reviewed delivery

A reviewed delivery does not end when the merge request is created. The host pins
the exact head, reads required CI and provider evidence, assigns an independent
reviewer and records technical and product judgments. By default it merges only
the reviewed head; an external-decision policy waits for the owner.

| State | Meaning |
| --- | --- |
| `running` | Delivery is still working |
| `checking` | Candidate is pinned; evidence and review are in progress |
| `awaiting_decision` | Review and CI are ready; the owner decision is missing |
| `blocked` | Acceptance did not complete; the reason is in the delivery chat |
| `accepted` | The policy and all required evidence settled |

The merge-request link appears as soon as the candidate is pinned, including for
`blocked` and `awaiting_decision`. Deploy is separate. More: [DELIVERY.md](DELIVERY.md).

## 7. Troubleshooting

| Symptom | Check |
| --- | --- |
| `setup` fails on a new image | The revision changed; use the maintenance upgrade, do not reset schemas |
| A role is running but unhealthy | `docker compose ps -a`, `/health` identity and role logs |
| The agent has no computer | The runner slot is not prepared or is assigned to another session |
| A service is missing | The connection is not selected for this chat, or its grant was revoked |
| A turn is slow | Inspect the run steps and debug trace; a slow provider is not a failed turn |
| A delivery is blocked | Read the acceptance reason in the delivery chat |

## Where to go next

- [Tour the workspace](UI-TOUR.md)
- [Connect and configure services](CONNECTORS.md)
- [Operate an installation](OPERATIONS.md)
- [Reviewed delivery and acceptance](DELIVERY.md)
- [Architecture](ARCHITECTURE.md)
- [Deep technical reference](../../server/docs/README.md)
