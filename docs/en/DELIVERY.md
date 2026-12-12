# Reviewed delivery and acceptance

[Documentation](README.md) · [Quick start](QUICKSTART.md) · [Operations](OPERATIONS.md)

Reviewed delivery turns a change into a result an owner can accept without trusting
a chat message. It is stricter than "the agent opened a merge request".

## Acceptance policy

The host pins the exact merge-request head, reads CI and provider evidence, assigns
an independent reviewer and records technical and product judgments. By default it
merges only the reviewed head; an external-decision policy waits for the owner.

## What is pinned

- GitLab project and merge-request IID;
- exact head SHA;
- `merge_request_event` pipeline and required jobs;
- source and target branches, target protection;
- exact GitLab grant for the read and write.

The candidate is immutable. A new commit creates a new candidate and invalidates
the old evidence.

## Gates

| Gate | Owner | What it proves |
| --- | --- | --- |
| Provider identity | Host | Project, MR, head and pipeline are real and belong together |
| CI | Host | Required jobs at the exact head passed, or the failure is unchanged from base |
| Independent review | Reviewer | The reviewer read the pinned material and recorded technical and product judgments |
| Provider observation | Host | The requested result is visible at the exact revision |
| Acceptance policy | Host and owner | The host merges the reviewed head, or the owner decides the exact head |

Technical and product judgments are separate. A correct change can still fail the
product judgment if it misses the requested result or exceeds the boundary.

## Flow

1. **Submit.** The process creates the MR and calls
   `submit_acceptance_candidate` with IID and head.
2. **Pin.** The host reads the MR, pipeline and configured provider observation.
3. **Review.** An independent reviewer reads pinned files; the host asks the
   Decisions route for technical and product verdicts.
4. **CI.** Required jobs at the exact head must pass. An unchanged base failure may
   be accepted; a regression is not.
5. **Acceptance.** The default host merges only the reviewed head. An
   external-decision policy stays `awaiting_decision` until the owner decides.
6. **Settlement.** The host records the decision and evidence references.

Taskonaut never merges a head the reviewer did not accept.

## Chat states

| State | Meaning |
| --- | --- |
| `running` | Delivery is preparing the candidate |
| `checking` | Candidate is pinned; review or CI is in progress |
| `awaiting_decision` | Review and CI are ready; owner decision is missing |
| `blocked` | Candidate did not settle; the reason is in the delivery chat |
| `accepted` | Policy and required evidence settled |

The MR link appears as soon as the candidate is pinned, including `blocked` and
`awaiting_decision`.

## Failure

A blocked delivery names the failed gate:

- provider read failed;
- head moved and evidence no longer matches;
- CI is pending or regressed;
- reviewer did not record both judgments;
- owner decision is missing or requests changes;
- a transient infrastructure conflict prevented settlement.

A transient conflict is retried with a fresh admission identity. A permanent
failure stays blocked and needs a new candidate or an owner action.

## Scope

A review policy can name an out-of-scope finding, such as a Dockerfile ownership
warning owned by a CI image. The accepted statement and plan must agree; the
acceptance checks the requested result at the exact head and does not claim the
out-of-scope finding is fixed. A reviewer that sees a plan ignoring a mandatory
criterion should reject it.

## Example

```text
Fix the four SonarQube code findings in example/example-app.
Keep docker:S6471 out of the application change; it is CI-image ownership.
Open one merge request and submit it for reviewed delivery.
```

Expected:

- one MR at a pinned head;
- successful `merge_request_event` pipeline;
- branch findings with only the declared out-of-scope rule left;
- technical and product judgments accepted;
- host merge, or `awaiting_decision` with the MR link;
- owner decision, then `accepted` when the policy requires it.

## Deep reference

Exact contracts and API fields:
[reviewed-delivery.md](../../server/docs/reviewed-delivery.md). The delivery policy
is part of the goal contract: [usage.md](../../server/docs/usage.md).
