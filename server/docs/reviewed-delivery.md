# Reviewed delivery and stand acceptance

The default engineering delivery separates publication, independent judgement and
the merge. A reviewed delivery is merged by the host after the assigned reviewer
accepts the exact merge request head, unless the policy requires an external
human decision instead. A stand is only accepted when target evidence is bound
to the same order, generation and accepted source.

## Process versions and visibility

Only the current published version appears in process lists and editor history.
Earlier revisions remain immutable audit records. A workspace default can follow
the latest publication, and terminal delivery can follow the latest delivery
process while pinning its resolved revision and digest for the run. A changed
delivery revision refuses dispatch. Internal processes are hidden from user
selection but may be started by the host for pinned delivery or return. Retiring
a process hides it and prevents new starts; it does not delete its audit history.

## Configure a manually started task

1. Use a [split installation](../deploy/docker/README.md#first-installation)
   with individual sign-in, a writable GitLab connection and LiteLLM model
   routes. The writing account must not be a human approver. Keep the
   delivery connection out of the preparation process.
2. In the preparation process, declare a required string parameter such as
   `task_kind` with choices `bug` and `feature`. Check the task description
   first. Use a `condition` step to route bugs through diagnosis and features
   directly to planning. A condition does not call a model. End the branch on a
   rejected description or diagnosis rather than carrying it into planning.
3. Use independent reviewers for the task description, diagnosis and plan.
   Give each reviewer the artifacts it must decide on. The approved end of the
   plan gate can hand off to a [separate delivery process](#delivery-after-approval).
4. Publish the preparation revision. In a new private or shared web chat you
   own, select that
   revision, choose the task type and send the task. This does not change the
   workspace default. If the task is unclear, the run ends with the reviewer's
   question. If it delivers a merge request, review the exact head, check the
   required jobs and [record the human decision](#external-human-decision-without-a-host-merge)
   before merging it yourself.

## Intermediate evidence gates

Use an `evidence_gate` in a root process with explicit dependencies. In the
editor, choose the declared artifacts to review, select the reviewing agent
steps and set the number of required decisions. Each reviewer needs a declared
input from the corresponding producer. The gate waits for its reviewers to
finish and counts decisions only for the current artifact digests and criteria.
An explicit request for changes blocks approval even if enough others accepted.
For an intake review, ask the reviewer to put the clarification question in
the decision reason. End the branch on a blocked gate to return that reason
in the run's answer instead of advancing the task.

For a gate that can return work for changes, select its eligible producer
steps and set a total attempt limit, including the first attempt. On a
substantive rejection the reviewer may name one of those steps. Otherwise
the first selected step is used. Only that step and its dependent results are
revisited. Earlier receipts are retained; reviewers must decide the new
version. Missing decisions and exhausted attempts do not start another run.

After a rejected MR review, the delivery owner can return the task to a step
that ran in the preparation graph. Configure the delivery gate with a published
return process. That process has a single enabled API entry, a required
`return_to` string choice using the gate's allowed step IDs, and independent
evidence checks. Use a condition to route that choice without a model call.
The host starts one private read-only run for the rejected candidate and
rejects a conflicting return or a return after the goal is cleared. Expiry of
the delivery's write deadline does not prevent this separate read-only run.
It can supply `return_reason`, `delivery_head` and `approved_upstream` as
declared string parameters. `approved_upstream` contains only text and JSON
data from approved gates in the retained step's explicit dependencies. A
control edge by itself does not carry data. Returning work does not transfer
approval or update the existing MR.

An eligible web run gives reviewers and the approved next agent step
separate sessions. They receive only the declared inputs, files and connection
grants, not the author's conversation or computer. Reviewers cannot write graph
files. Approved steps may write their own declared graph outputs, but the
gate does not grant GitLab writes, merge or deployment. Use the delivery
contract below for those operations.

In a shared chat, both preparation connections and the delivery connection must
be organization accounts explicitly available to shared chats. The delivery
connection stays out of preparation and is held by the private delivery child.

### Delivery after approval

On a terminal approved outcome, the gate can start a separate private engineering
goal from one reviewed text artifact. Select the exact published single-agent
delivery revision, writable GitLab account, numeric project, default branch,
deadline and authorized human approvers. The delivery process must explicitly
declare the selected account's commit and merge-request operations and
`submit_acceptance_candidate`; only the bounded GitLab project reads are allowed.
The preparation graph and reviewers do not receive the delivery account.

The host pins these terms when the owner launches from a private or shared web
chat and rechecks them before
dispatch. A blocked or stale gate does not start delivery. The child submits
only its own confirmed merge request and head for structured technical and
product review and an external human decision; it does not merge. GitLab
delivery requires the split/product setup with its existing connection and
identity authority. Native-only standalone without the connector service cannot
dispatch this delivery.

## MR-only processes

The deterministic `gitlab_create_merge_request` step uses one confirmed
`gitlab_create_commit` receipt for a new branch on the same GitLab grant. The
receipt supplies `project_id` and `branch` (used as `source_branch`). This
process requests a Draft MR by passing the step a title prefixed with
`Draft:`. The connector does not automatically make all MRs drafts. The MR
receipt records `source_sha`. Native `gitlab_merge_request_ci` checks the same
open MR at that exact SHA and reports required and advisory checks separately.

A confirmed `script_failure` in a required job can send work back for one
repair. The repair adds a direct child of the failed head only if the same
source branch still points to that head. CI then checks the same MR at the new
SHA.

This path does not merge the MR, deploy changes, or accept the task.

## Delivery process

1. The executor creates bounded changes with `gitlab_create_commit` and opens a
   merge request with `gitlab_create_merge_request` on an isolated branch.
2. The executor submits the exact merge request head with
   `submit_acceptance_candidate`, passing the merge request IID and head SHA.
   For a merge request opened by terminal delivery, the host checks the
   `merge_request_event` pipeline before accepting the submission. A new
   failure, including a failed advisory job, returns to the executor. The
   executor may make at most two repairs on the same isolated branch.
   A failed check is non-blocking only when comparable GitLab evidence shows
   its diagnostics are unchanged or reduced from the exact base push. The
   check is still reported as failed. Pending, cancelled, or unverifiable CI
   does not establish readiness.
3. The host reads the merge request from GitLab and builds the immutable
   `DeliverySubject`: admitted grant and origin, project, merge request IID and
   permanent ID, source and target branch, exact head SHA, head pipeline and the
   observed target protection. Caller text never supplies these fields.
4. The host dispatches one independent reviewer. The reviewer reads the pinned
   commit files through `read_acceptance_git_file` / `read_acceptance_git_tree`
   / `read_acceptance_material` and records a structured opinion with
   `submit_acceptance_opinion`. The opinion is retained only for the assigned
   reviewer turn.
5. Before any write the host proves the continuation from the saved
   `AcceptanceSubmission`, its origin `Turn` and the deterministic merge-turn
   ID: the live session, actor, goal generation, origin turn/frontier, accepted
   assigned review, grant ID/revision, merge request/head/target, operation and
   arguments must all match. A workflow prefix, a boolean scope flag or a
   caller-supplied turn ID is not proof. The host then checks the pinned merge
   request identity, the current target protection, the sealed `publish`
   allowance and every owner-required check, including `extra_required_checks`.
   The merge runs through the normal connector dispatch with a writable grant,
   the connection policy and the durable effect runtime. It is not a direct
   adapter call with read-only credentials.
6. The sealed `ConnectorBinding` carries the one origin `input_turn_id`, built
   only from the saved submission's turn by `merge_delivery`. Ordinary
   model/graph receipts leave it empty, so their identity and existing receipts
   are unchanged.
7. The provider changes the merge request from `opened` to `merged`. A positive
   `MergeReceipt` requires a saved result of this attempt's own successful PUT for
   the exact head/target, confirmed by readback. An MR already merged without
   this attempt's dispatch is `foreign`; a lost PUT response without a saved
   result is `unknown`. Neither is accepted, and no second PUT is sent. If a
   crash leaves a confirmed effect without `host_result`, the result is restored
   from that same effect's atomic acknowledgement and the verified merged MR with
   a matching merge SHA, while the continuation turn is still the server's own
   exact turn. After a proven own merge, a deleted or advanced source branch does
   not invalidate recovery: the saved preflight CI receipt for the reviewed SHA
   and the exact own acknowledgement are used, not the old branch head. A foreign
   merge or foreign MR is still rejected.
8. When a reviewer is already assigned, `start_acceptance_review` reuses that
   saved assignment without a new check against the active continuation frontier.
   Concurrent admissions re-read the assignment under the same lock before
   creating a delegated session, so the loser returns the winner's reviewer.
9. A pending effect blocks recovery except for this order's own merge effect
   with a saved acknowledgement for the exact head/target and a verifiable merge
   SHA. That narrow reconcile reads the merged MR and does not send another PUT;
   ordinary pending, foreign and unknown outcomes stay blocked.
10. The host continuation inherits the saved `ProductTurnAuthority` of the
    original order through the existing binding owner. It does not mint a new
    token, extend the deadline or widen the grant.
11. Settlement accepts only with an independent accepted review, successful
    required provider checks, and a `merged` receipt for the same merge request
    identity.

For a contract with `DeliveryAcceptancePolicy`, `gitlab_merge_merge_request` is
not a model operation: the host performs it. This rule is scoped to the delivery
contract. Other engineering contracts and the explicit non-engineering path are
unchanged. The model-facing catalog and the graph choice are not globally
narrowed, and no process or graph name is special-cased. A raw
`gitlab_api_write` to `/merge_requests/:iid/merge` or `/rebase` is refused; the
typed operation remains the only merge path used by the host.

## External human decision without a host merge

A delivery policy with `external_decision` replaces the host merge requirement;
other delivery policies keep their host merge. The owner names GitLab numeric
user IDs and usernames. The reviewer records one exact merge request note:

    <marker> accepted <sha>
    <marker> changes-requested <sha>
    <marker> withdrawn <sha>

`marker` defaults to `taskonaut-decision`. The host reads the note back through
the selected GitLab grant and requires the exact open merge request, pinned head
SHA and pipeline. The author must be an owner-approved active human, proven by
`GET /users?username=...&humans=true`; the machine principal and webhook bodies
never decide. Every writable GitLab grant in the saved `scope.grants` is checked
by its own principal: an allowed approver account there blocks the decision
before any note is read. This proof covers exactly those grants and assumes
human credentials are not otherwise available to the machine. The accepted
receipt is sealed only after every required check of the pinned pipeline
succeeds. A withdrawn or changed note cannot reuse an older acceptance, and an
unprovable head or author blocks instead of accepting. The receipt carries the
note ID and merge request note URL for audit.

## Structured technical and product judgments

A delivery policy explicitly opts in with
`structured_review: {"kind": "technical_product"}`. It must also configure
`external_decision`; the host rejects structured review without the human
decision path. The assigned independent reviewer records exactly one
`technical` and one `product` judgment in its opinion, each with an `accepted`
or `changes_requested` verdict and a rationale. The single overall opinion
outcome is derived from both parts: accepted only when both accept, otherwise
changes requested. The host does not accept a missing, one-sided or
contradictory opinion.

The judgments are bound to the same `ReviewReceipt` candidate as the review:
the admitted grant, merge request, exact head SHA and pipeline. A judgment for
another head, a different pipeline or another candidate never satisfies the
policy. Readiness still requires the exact external human decision, successful
required provider checks and every other gate; structured judgments replace
neither the human decision nor CI. Policies without the opt-in and historical
opinions, receipts and summaries keep their previous behavior.

The settlement projection carries both judgments beside the overall outcome,
and the acceptance evidence keeps the retained opinion. The developer can read
the verdicts and rationales in the existing goal acceptance view.

## Authoritative records

| Concern | Owner and record |
| --- | --- |
| Provider-confirmed delivery identity | `DeliverySubject` built from `GitLab.delivery_identity` |
| Candidate and implementers | `AcceptanceSubmission` plus the sealed `Submission` object |
| Reviewer assignment | `AcceptanceDispatch.reviewer_session_id` / `reviewer_turn_id` |
| Independent opinion | immutable `AcceptanceRecord` kind `opinion` |
| Structured judgments | `ReviewJudgment` on the assigned `ReviewReceipt` and settlement projection |
| Review receipt | `ReviewReceipt`, issuer `taskonaut:assigned-review` |
| Required checks | provider observation, `extra_required_checks`, `CheckReceipt` |
| Merge | `MergeReceipt` and the durable `Effect` reservation |
| Requested stand | `DeliveryStandReceipt` from an authenticated read on the selected API grant |
| Settlement | `AcceptanceSummary` / `AcceptanceDecision` |
| Target fence | `TargetClaim` on `grant:<id>` |

The merge authorization rechecks the current goal generation, the current input
frontier, an active dispatch and exactly the assigned reviewer turn. A changed
head, branch or project cannot reuse an earlier review or receipt.

## Stand acceptance

Without **Verify test environment after merge**, the goal closes after the
accepted merge without checking a stand. The option adds a read-only check; it
does not deploy. The target must already be served by its authorized deployment
process.

1. Select the stand's read-only API grant with the exact path of the scenario.
   The endpoint must perform the read that a user needs to verify, not just
   return a health status. It must return `application/json` with a full
   `source_sha` from the process serving the request and a nonempty `result`
   object holding the observed scenario data.
2. Set `acceptance_policy.stand` to `{"grant_id": "...", "result_sha256": "..."}`.
   Include `grant:<id>` in `allowed_targets` and allow `read`. For the expected
   result digest, hash the UTF-8 bytes of the expected `result` object serialized
   with `json.dumps(result, sort_keys=True, separators=(",", ":"), allow_nan=False)`;
   do not include `source_sha`. Choose the expected data before submitting the
   order.
3. After this order's own merge, Taskonaut reads the configured path for up to
   five minutes, subject to the goal deadline. The SHA must match the merge
   commit, not the pre-merge head. On that version the result must match the
   expected digest. A different result fails the check; if the merge SHA never
   appears, the stand remains unconfirmed. Neither outcome undoes the merge.

The receipt belongs to the original submission and goal generation. It records
the selected target fingerprint, merge SHA, observed SHA and result digest, not
the response body. A green pipeline, an operator checklist or a separate browser
goal cannot supply this receipt.

The owner policy pins the target branch, pipeline source, expected target
protection and extra required checks. To review an existing merge request,
set `acceptance_policy.pinned_candidate` with `iid`, `mr_id`, `sha` and
`pipeline_id`. Taskonaut refuses a different IID or SHA before reading GitLab
and will not assign a review if GitLab returns a different MR ID or pipeline.
When the executor creates the MR as part of the order, the host observes its
source branch and head at submission.

## Limits

- The provider is read at submission and re-read at observation; a drift between
  the candidate and the provider blocks the merge.
- Provider CI remains the final preflight: the merge requires the exact current
  successful required checks, and GitLab's `sha` guard rejects a moved head.
- Public or foreign GitLab projects are not used to accept this code.
