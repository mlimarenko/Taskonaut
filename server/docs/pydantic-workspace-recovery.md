# Prepared runner workspace continuity

The native runtime uses the `runner` sandbox provider. A workspace is backed by
an explicitly prepared persistent runner slot, not by an automatically captured
filesystem image. The conversation checkpoint, the runner workspace reference
and saved downloads are distinct: a conversation checkpoint is not a backup of
the runner's files.

## New work and later turns

A text-only turn need not acquire a computer. On the first computer operation,
an authorized native session reserves prepared capacity. Taskonaut checks the
admitted capability, assigns the slot and records the preparation. If the
assignment reply is uncertain, it observes the same reservation rather than
blindly issuing another assignment. The saved workspace reference identifies
the runner and its storage; the binding also includes the actor and workspace
scope, image, source and helper identities.

Later work retains that reference and resolves the same scoped binding. It does
not allocate a fresh empty slot as a substitute for an unavailable workspace.
When recovery preparation is requested, Taskonaut checks current authority,
the session reference and scope, and unsettled effects or computer control.
For a runner it checks availability and then rechecks the same session revision
and turn preparation. Changed authority or identity, an unsettled operation,
or an unavailable runner blocks that path.

An accepted answer or deferred request is saved before workspace settlement.
For a runner, settlement checks the same binding and observes its availability
outside the publication transaction, then rechecks authority and identity. If
availability cannot be verified, the answer remains saved with a warning that
the persistent workspace is unavailable or could not be verified. No filesystem
capture, restore or replacement follows from that warning.

## Maintenance and history handoff

At a settled maintenance boundary, the host saves an encrypted agent checkpoint
and binds its reference to the session, turn, workflow run, pause generation,
preparation and workspace identity. For a runner it checks the existing
workspace; the maintenance envelope has no filesystem image. The direct
successor waits while paused. Before continuing it verifies the saved bindings,
authority, effects and maintenance receipt, and checks the same runner again.
An identical committed resume reconciles its existing receipt.

The ordinary history handoff likewise carries the conversation and workspace
reference into a new Temporal execution. Neither handoff copies runner storage
or restores files to a replacement. If the prepared runner or its storage is
unavailable, retaining the checkpoint does not make the filesystem available.
Do not replay an uncertain tool action to reconstruct it.

## Historical computers and saved material

Historical `modal`, `lambda` and `docker` workspace references can remain in
saved conversations. They are retained as history, not attached as executable
runner workspaces. Text-only work can retain such a reference without contacting
the historical computer; a computer operation against it is refused. Current
filesystem capture, provider observation and automatic restoration of these
retained computers are disabled. A historical environment image is not a
prepared runner slot.

Saved messages, accepted results, approvals, effect receipts and separately
published downloads remain their own durable records; a runner availability
check does not replace them. Files that existed only on unavailable runner
storage or a historical computer are not guaranteed to be accessible. Existing
historical checkpoint and recovery records are evidence, not permission to
create an empty workspace or repeat an action.

A stopped task with a held maintenance workspace checkpoint requires reviewed
recovery instead of adopting that checkpoint into a new turn. Check the actual
saved reference and records before deciding what can be recovered; do not treat
an old image identifier as proof that a current restore path exists.
