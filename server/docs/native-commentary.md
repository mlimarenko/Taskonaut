# Native progress and final answers

Taskonaut uses Pydantic AI's `TextPart` events and Responses `phase` metadata for
commentary and final answers. The agent still uses the SDK model/tool loop,
Workflow Streams, retry budget, and conversation serialization.

The `Commentary` capability uses the public `after_model_request` hook to
reject a commentary-only closeout through `ModelRetry`. It uses
`after_output_process` to exclude commentary from the final plain-text output
when both phases appear in one response. The original model messages remain
unchanged in native history. Unphased providers retain their existing text/tool
behavior. The Temporal patch marker preserves recorded completion decisions
when replaying workflows that started before this change.

Public root commentary is saved through a native `durable_operation` into the
existing encrypted application event table. Its turn/step/part identity makes
retries idempotent. This small presentation record survives model-context
compaction without reading every historical snapshot. Older turns fall back to
the commentary still present in their latest native snapshot.

## Web

While running, the current public text grows in the conversation as frames
arrive. An explicit answer phase is labelled as a draft, not a saved message.
Only the saved answer is rendered as an assistant message. A graph that emits
only structured output does not expose its output arguments as live text.
Expanding the work section loads saved progress and tool activity.

Live text uses the existing authorized session stream. It excludes child-agent
text, thinking parts and unsupported text phases. Losing access clears the
stream and the conversation from the browser. Saved progress and action detail
retain their own checks.

## Slack

The signed bot transport remains separate from personal Slack agent tools.
Standalone mode reserves one working post; the existing-product adapter reuses
its accepted-message reply. Once Slack confirms its timestamp, commentary
updates that reply with `chat.update`, at most once every 30 seconds per turn.
The final answer replaces that same reply. A fast answer skips any unsent
placeholder. Long answers retain existing overflow-chunk delivery after the
first part replaces the primary reply.

Commentary and final answers use the existing durable outbox and metadata
reconciliation. A turn-level database reservation serializes edits even across
competing pollers. An ambiguous earlier write blocks later edits until its
receipt is reconciled; it is never blindly reposted. Known-unsent progress is
suppressed when the turn finishes, so it cannot overwrite a final answer.
Approval requests reuse the primary reply while retaining their confirmed
message timestamp and action checks. Control notices remain independent.

Thread replies end with an ambient **[↗︎]** inline link to the Taskonaut session
during progress and at completion when no PR cards are shown. Final answers
that explicitly link GitHub PRs include up to five deduplicated cards with a
LiteLLM violet (`#5B3FD1`) border, **View PR**, **Review changes**, and
**Open session** buttons. PR cards keep their session button. Markdown link
labels supply the heading; bare links show the PR number and repository. These
are links from the answer, not claims of creation, approval, CI status, or
merge. No GitHub lookup or personal credential is needed. Code examples do not
make cards. Slack controls native button colors and fonts.
Standalone PR-reference lines are replaced by the corresponding cards, including
references at the end of a long answer. Links within explanatory sentences and
code examples remain in the answer. References without a displayed card remain
visible, and the text fallback retains PR destinations for accessibility.

Blocks and attachments are saved in the same durable outbox as the text.
Edits explicitly replace both fields so an earlier card or approval cannot
remain attached to a later answer. Plain-text standalone outbox rows queued
before this change still drain normally. URL-button callbacks are acknowledged
through the signed interaction endpoint without submitting another agent turn.
Owner notifications are separate and unchanged.

No personal Slack token or extra model call is used to render these updates.
The web and Slack adapters consume the same native commentary projection, with
current requester/destination authorization checked by each delivery surface.

## Step rationale in the run inspector

The visit inspector separates four groups and never mixes them:

- **Recorded facts** — outcome, summary, typed output, digest, artifacts, the
  authored operation/predicate, the admitted model and effort, requested and
  provider-returned model versions, and the reasoning-token count.
- **Recorded intention** — the verified subworkflow plan receipt: pinned graph
  and revision, item count, concurrency, error/workspace policy and deadline.
- **Hypothesis** — never synthesized. Hidden reasoning is not stored,
  reconstructed or inferred from output text.
- **Public notes** — model-authored public text stays in the conversation
  message; the inspector does not reclassify it as fact.

`GraphStep` exposes only these fields. Sealed invocation inputs, prompts and
reasoning streams are not projected. A retained plan is shown only after
`sha256(unseal(plan))` matches its fingerprint; otherwise the step carries the
explicit `plan` missing code instead of an invented history.

## Verification

```sh
uv run --frozen --directory native ruff check src
uv run --frozen --directory native pyright
npm run typecheck
npm run build
```

In an isolated browser test, deliver two public text fragments before making the
saved answer available. Check that both appear without opening Activity, the
draft is replaced by one saved message, and Stop or loss of session access
removes the draft.
