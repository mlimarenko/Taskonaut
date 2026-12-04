# GitHub research-and-development workflow

`github-rd` is an authored agent graph for a comparison that must show where its
evidence came from. It is built by
`taskonaut.github_rd_workflow.build_github_rd_workflow(model, *, effort=None,
deadline_seconds=7200)`. The model alias is an installation choice passed by the
caller; the graph never picks or discovers one.

## What it does

| Node | Outcome | Work |
| --- | --- | --- |
| `frame` | `planned`, `blocked` | One research question, 3–6 criteria, a bounded coverage list, candidate repositories |
| `gather` | `collected`, `blocked` | Bounded search and reads pinned to exact commit SHAs, per-source availability and gaps |
| `compare` | `compared`, `blocked` | Facts against the declared criteria, inference separated, unknowns named |
| `report` | `reported`, `gaps` | Full report plus context manifest as artifacts, short decision note, acceptance candidate |

Only `report` declares `save_artifact` and `submit_acceptance_candidate`, and all
of its outcomes are terminal. Every other `blocked` outcome is also terminal, so
the graph either reaches the report or stops with an explicit reason. Connector
tools are the canonical GitHub reads (`github_repositories`, `github_repository`,
`github_search`, `github_file`, `github_commits`, `github_commit`,
`github_compare_commits`, `github_releases`, `github_issues`, `github_issue`,
`github_issue_comments`, `github_pull_requests`, `github_pull_request`,
`github_pull_request_comments`, `github_ci_checks`). No write operation and no
generic REST path is available to the graph.

## Repository scope

The selected GitHub connection fixes the repository scope. `frame` discovers
candidates with `github_repositories` and `github_repository`; any repository
outside that connection is recorded as a gap. The workflow cannot widen scope by
naming an unselected repository, and it does not invent one.

## Publishing

There is no new API, CLI or endpoint. Author the graph in the existing agent
graph surface:

- `POST /api/settings/agent-graphs` creates the draft, or
  `POST /api/settings/agent-graphs/import` imports a portable document.
- `POST /api/settings/agent-graphs/validate` runs the publication gate before
  saving; a graph whose `limits.model_steps` exceeds the installation
  `model_request_limit` is refused.
- `PUT /api/settings/agent-graphs/{graph_id}` saves a later draft and
  `POST /api/settings/agent-graphs/{graph_id}/publish` publishes it.
- `GET /api/settings/agent-graphs/{graph_id}/revisions/{revision}/export` returns
  the portable document again.

`github_rd_workflow.portable_document(model, ...)` is a thin helper that returns
`{"definition": <authored definition>, "digest": <canonical digest>}`, which the
import endpoint accepts as a `GraphPortable`. The digest is computed with
`persisted_content_digest`, so a tampered definition or digest is rejected.

The repository discovery, search, file and commit reads are declared required. Capability
admission therefore refuses the run before inference when the selected installation
has no GitHub connection grant that permits them, instead of letting the nodes fail
halfway. Release, issue, pull request and check reads stay optional so a narrower
connection can still produce a report with explicit gaps.

## Saved report and context manifest

The report artifact is the full comparison: the question, the criteria, the
per-alternative findings with source ids and pinned revisions, the inference kept
apart from observation, and the unknowns.

The context manifest artifact lists the question, criteria and coverage, and for
every source its locator, pinned revision, retrieval time, evidence reference,
availability, and gaps, plus the applied limits. The manifest is what makes the
run checkable and repeatable.

The acceptance candidate is submitted only through `submit_acceptance_candidate`
with coverage items and source citations, so the owner's research acceptance can
verify coverage, citations and retained evidence. If required coverage cannot be
satisfied, `report` returns `gaps` with the precise reason rather than widening
the claims.

## Follow-up behavior

A follow-up that finds the retained report and context manifest in the
conversation does not re-collect. `gather` re-checks only the recorded revisions,
re-reads only sources whose revision changed, and marks each source unchanged,
changed, stale or contradicted before `compare` and `report` run again.
