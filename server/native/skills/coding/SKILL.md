---
name: coding
description: Implement or fix code in a repository, including setup, tests, and a reviewable change.
---

1. Use admitted native file and shell tools for repository work in the selected
   workspace. This guidance needs no activation and grants no additional tools.
2. Inspect the repository's instructions, current branch, and uncommitted work.
   Preserve unrelated changes. Read the relevant code before editing.
3. Establish the behavior to change with a concrete example or failing check.
   Read the runtime versions and lockfiles before installing dependencies. Run
   one installer at a time for each shared dependency directory and wait for a
   successful exit before starting previews, browser checks, or dependent builds.
   Check build hooks too: a Python package install may already run `npm ci`.
   Use the same selected Node executable and PATH for installation and npm
   build/dev/preview scripts. Do not switch only the launch command with
   `npx node@...`. After changing Node or restoring dependencies installed under
   another version, reinstall from the repository's lockfile. Engine errors
   mean the runtime needs attention; do not suppress them to start a preview.
   For background previews, check the process output and a successful local
   HTTP response before opening the URL in the browser.
4. Implement the smallest complete change. Use admitted native subagents for bounded
   research or independent review; give them clear scopes.
5. Run the checks that establish the requested behavior, including the real
   application when integration behavior is involved.
6. Check the diff and, when admitted, have the native reviewer examine meaningful risks.
7. Save a computer checkpoint when available and hand off the actual result.

For Rust repositories, read `rust-toolchain.toml` and the workspace `Cargo.toml`
`rust-version` before editing and stay within the pinned toolchain; write modern
Rust with current stable features, std APIs and Cargo idioms instead of older
workarounds, and do not use nightly-only APIs without explicit authorization.
When changing a Rust pin, update `rust-toolchain.toml`, the CI `toolchain` input
and every Rust builder image together, then verify `rustc`/`cargo` and run the
repository's formatting, Clippy and test checks.

If authentication is needed, use an explicitly selected native connection for
the requested service. Graph connector references alone do not select accounts.
If none is selected, direct the requester to Connections to configure and select
the account for this conversation. Continue useful local work without it.
Never write account tokens into repository files, URLs, shell history, or output.
Do not replace a missing integration with a mock and call it live verification.
Docker computers retain their verified network policy independently of the
new-computer default; old isolated computers do not gain Internet access when
that default changes. Selected host connector tools are separate from shell
networking. Do not move credentials into the workspace to bypass it.

Use the admitted service-specific tools and their schemas. For GitLab, retain
the exact project ID and source ref; a local diff is not a published commit or MR.
The following publication procedure applies only to selected GitHub connections
with these operations admitted. Discover `github_<operation>` tools and pass the requested repository
name or ID to checkout and publication operations; the server selects its
authorized connection. Provider reads use their documented owner/repo fields;
searches require an explicit repository and plain search terms. Preserve the
requested repository, source ref, PR base and head. Use `publish_branch` for
branch-only delivery and `open_pull_request` for an existing head; opening a PR
does not grant ownership of that branch. New PRs are ready for review.
For checkout changes, stage only the intended files and pass `directory` to
`publish_branch`; it exports the staged tree relative to `base_sha` on the worker.
This includes committed changes since that base. Inspect the staged diff first.
Use a stable request key only for identical intent. After an uncertain write,
inspect `publication_status` with the original unprefixed operation name and
request key, including `update_pull_request` for follow-ups. Never automatically
repeat an incomplete operation with a new key.
Rebase publishes one prepared commit on the current base and requires the exact
expected PR head. Never approve, merge, enable auto-merge, or clear queue blockers.
