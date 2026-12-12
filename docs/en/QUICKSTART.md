# Quick start

[Documentation](README.md) · [Connect services](CONNECTORS.md) · [Operations](OPERATIONS.md)

Install Taskonaut, start a chat and try a goal. To work with a repository,
[connect the service](CONNECTORS.md) first. For a screen-by-screen tour, see
[UI-TOUR.md](UI-TOUR.md).

## 1. Run Taskonaut

### Docker

You need Linux Docker and a LiteLLM-compatible inference endpoint. The installer
runs PostgreSQL, private S3-compatible object storage and Temporal in one Compose
project.

To choose the standalone administrator password, export `WORKSPACE_PASSWORD`
before the first start (at least 16 characters). Otherwise setup generates it.
The tag in the URL selects the release:

```sh
VERSION=0.0.8
curl -fsSL "https://raw.githubusercontent.com/mlimarenko/taskonaut/v${VERSION}/server/deploy/docker/install.sh" | sh
```

The installer asks for the model gateway URL, key and model alias, then verifies
the release bundle's SHA-256. Open `http://127.0.0.1:8787` on the Docker host and
sign in as `admin`. If setup generated the password, run `sh taskonaut.sh password`
in `taskonaut-docker` from a private terminal. This shows the initial password
only. Before restarting, export `LITELLM_API_KEY` again: the installer does not
save the gateway key. For existing services, a source build or split deployment, see the
[installation guide](../../server/deploy/docker/README.md).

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

1. Choose **New chat** and select **Public** or **Private**. Private chats
   require an individual sign-in.
2. Keep the default process or select another published revision.
3. Open **Process settings** to inspect the process, model, connections and
   launch details.
4. Fill required values without a default.
5. Send the first message.

A chat keeps its process revision, values and connections even if the workspace
default changes later. Start a new chat for another configuration. Chat settings
do not change schedules, API entries or external triggers.

## 3. Ask for a result

For this example, select a process with GitLab write access and SonarQube
read access to the project. Name the repository, the outcome and the boundary:

```text
In example/example-app, fix the open SonarQube findings in the
application code. Keep Dockerfile and CI ownership findings out of scope.
Open one merge request and show me its link.
```

Check the result in the chat. For a reviewed delivery, verify the merge request
link, head SHA and `merge_request_event` pipeline for that SHA. If delivery is
blocked, check which evidence is missing or which provider reported an error.

## 4. Goals

`/goal` keeps one objective across turns. Questions and approvals still require
answers; a goal never grants new permissions. Start, edit, pause, resume and clear
a goal from the composer; the command reference is in
[usage.md](../../server/docs/usage.md#goals).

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

The merge-request link appears as soon as the candidate is pinned, including for
`blocked` and `awaiting_decision`. Deploy is separate. States and failure rules:
[DELIVERY.md](DELIVERY.md#chat-states).

## 7. Troubleshooting

| Symptom | Check |
| --- | --- |
| `setup` reports a revision mismatch | Use the [maintenance upgrade](../../server/deploy/docker/README.md#maintenance-upgrades). Do not reset the schemas |
| A role is running but unhealthy | Run `sh taskonaut.sh status` in the installation directory and check [role health and logs](OPERATIONS.md#health) |
| The agent has no computer | The runner slot is not prepared or is assigned to another session |
| A service is missing | The connection is not selected for this chat, or its grant was revoked |
| A turn is slow | Inspect the run steps and debug trace; a slow provider is not a failed turn |
| A delivery is blocked | Read the acceptance reason in the delivery chat |
| Lost the standalone administrator password | [Reset the password from the Docker installation directory](../../server/deploy/docker/README.md#lost-standalone-administrator-password). Changing `WORKSPACE_PASSWORD` does not reset an existing account |

## Where to go next

- [Tour the workspace](UI-TOUR.md)
- [Connect and configure services](CONNECTORS.md)
- [Operate an installation](OPERATIONS.md)
- [Reviewed delivery and acceptance](DELIVERY.md)
- [Architecture](ARCHITECTURE.md)
- [Deep technical reference](../../server/docs/README.md)
