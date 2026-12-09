# Connect and configure services

[Documentation](README.md) · [Quick start](QUICKSTART.md) · [Operations](OPERATIONS.md)

A connection is a named provider instance with a finite catalog. The host decides
which operations exist, which account they use, what they can see and whether
writes are allowed.

## The model

- **One provider, several accounts.** `GitLab: demo-app read` and `GitLab: delivery`
  are two connections with different grants.
- **A connection is selected for a chat.** A connection in Settings that is not
  selected cannot be used by that chat.
- **Scope narrows the account.** Project, repository, library, channel or namespace
  ids limit access. Account-wide access is explicit.
- **Reads and writes are separate.** A read-only grant exposes no write. A write
  grant still needs an operation in the catalog and, where required, approval.
- **The catalog is not the provider API.** An operation outside the registry is
  refused before dispatch.
- **Effects are recorded.** A confirmed write leaves a receipt. An uncertain write
  is held for reconciliation, not retried.

## Supported providers

| Provider | Typical use | Access notes |
| --- | --- | --- |
| **GitLab** | Projects, files, branches, commits, merge requests, pipelines, job logs | Account or project scope; write consent for commits and merge requests |
| **GitHub** | Repositories, issues, pull requests, workflows, releases | Repository selection; read and write are separate |
| **YouTrack** | Issues, articles, comments, project context | Ten operations; project-scoped writes; article update needs `before_image` |
| **Linear** | Issues, projects, teams, comments | OAuth; finite issue and project operations |
| **Notion** | Pages and databases | OAuth; page and database operations |
| **Slack** | Channels, threads, search, messages | Bot or personal connection; personal Slack stays private |
| **SonarQube** | Projects, analyses, findings, measures, quality gates | Account-wide read; gate changes need write consent |
| **[IronRAG](https://github.com/mlimarenko/IronRAG)** | Knowledge search and bounded document reads | Library selection; reads use stored text, not a model-calling MCP read |
| **GlitchTip** | Projects and error issues | OAuth; bounded issue summaries |
| **Planfix** | Projects and tasks | Project-number scope; explicit write consent |
| **[Piping MCP](https://github.com/mlimarenko/piping)** | Infrastructure, host inventory and guarded operations | Selected MCP endpoint; finite operation catalog |
| **SSH** | Read-only host commands and approved operations | Target and user are part of the connection |
| **Kubernetes** | Namespace, workload and event reads; approved actions | Kubeconfig is a host secret; namespace scope |
| **HTTP API** | One reviewed HTTP endpoint | Fixed path and method; not a general fetcher |

The operation list is in `server/app/connectors.py` and the provider adapters. Deep
reference: [connection-catalog.md](../../server/docs/connection-catalog.md).

## Configure a connection

1. Open **Settings → Connections**.
2. Choose the provider and create a named instance.
3. Complete the provider sign-in or token flow.
4. Choose the account scope: projects, repositories or libraries.
5. Leave it read-only unless the work needs writes.
6. Add tool exclusions if the account should expose fewer operations.
7. Save and check connection health.
8. In a chat, open the process settings and select the connection.

Revocation closes the grant for new activities; an approval cannot restore it.

## Examples

### GitLab: reviewed merge request

```text
Use the GitLab delivery connection for example/example-app.
Create one merge request from the current main, wait for merge_request_event,
and show the exact head SHA and MR link.
```

### SonarQube: findings at an exact revision

```text
Read the SonarQube findings for example:example-app on the current
main branch and list each rule, path, line and provider message.
```

### Slack: bounded notification

```text
Send the merge-request link to the team channel as the Taskonaut bot.
```

### YouTrack: project-scoped issue write

```text
In the TSK project, find or create the issue for this delivery and comment with
the merge-request link.
```

### Infrastructure: inspect first

```text
Read the taskonaut namespace deployments and report any pod that is not Ready.
Do not change anything.
```

## Failure behavior

- A missing or revoked connection fails before the provider call.
- A safe provider error is shown without credentials.
- A changed provider schema invalidates the cached catalog.
- An uncertain write is retained for reconciliation.
- A read-only grant cannot be widened by a prompt, skill or approval.

## Next

- [Operations](OPERATIONS.md)
- [Reviewed delivery](DELIVERY.md)
- [Architecture](ARCHITECTURE.md)
- [Connection catalog](../../server/docs/connection-catalog.md)
