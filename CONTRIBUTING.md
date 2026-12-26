# Contributing

Read [repository guidance](AGENTS.md) and the [documentation index](server/docs/README.md).
Use the root uv workspace for Python and `server/package-lock.json` for frontend
dependencies. Run focused checks for changed behavior; see
[verification](server/docs/verification.md). Preserve generated API contracts and
the schema migration rules in [server guidance](server/AGENTS.md).

For a shared delivery, keep one commit per issue. Give the publisher the base
and commit SHAs, the checks you ran and the expected result for each issue.
Review the combined diff before publishing. The internal GitLab checkout
documents the release candidate workflow in `server/scripts/CI.md`.
For local checks, use the [verification guide](server/docs/verification.md).

Do not include credentials, private installation data, session histories or local
environment files in contributions. See [security](SECURITY.md) for sensitive reports.
