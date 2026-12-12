# Inference cost capture and receipt recovery

Taskonaut records the final cost reported by the configured gateway. It does not
calculate a replacement price from current model rates or interpret a missing
cost as zero.

## Large responses

Responses terminal events can repeat model output, instructions, and tool
definitions. A terminal event larger than 256 KiB must not lose its usage merely
because that unrelated content is large.

Usage capture incrementally validates JSON and retains only the allowlisted
request identity, model, timestamp, usage counters, and cost fields. Model
content is skipped. The selected metadata remains bounded to 256 KiB, nesting
to 64 levels, and individual numeric tokens to 256 characters. Compressed
responses are decoded in bounded chunks. Invalid JSON and oversized selected
metadata remain explicit coverage errors.

The bytes delivered to the model SDK are unchanged. Capture does not introduce
another model request, gateway lookup, database write, or awaited operation on
the response path. Parsing still takes CPU time proportional to the response.

## Recovering a missing cost

Set `LITELLM_SPEND_RECOVERY_BASE` to the explicit origin that serves
`GET /spend/logs/v2`. Configure it on the broker in a distributed installation.
Use HTTPS, or an HTTP Kubernetes service protected by a private mTLS route.
With `LITELLM_SPEND_RECOVERY_ENABLED` enabled, the recovery worker uses that
origin to read an exact receipt with the existing gateway key. An unset
origin makes no remote receipt lookups. Recovery does not derive its URL from
`LITELLM_API_BASE`; the generation URL and its recorded gateway/key scope stay
unchanged. Only validated, unambiguous charge evidence can settle a receipt,
and recovery never repeats inference.

Receipt lookups denied with HTTP 401 or 403 now retry with exponential backoff
from one minute to one hour. Requests previously parked with
`receipt_access_denied` become eligible again. The gateway credential must
already have permission to read the matching receipts; this change does not
grant it additional permissions or use an administrator credential.

Opaque receipt IDs up to 4,096 characters are accepted. IDs longer than the
existing 200-character reference column are represented there by a SHA-256
reference. Deduplication continues to hash the full original receipt ID
together with its gateway and key scope.

## Retention, redaction and export

The inference ledger is the only usage store. A row holds an allowlisted set of
columns: the durable request and receipt identities, session, turn, actor and
provider-scope IDs, model aliases, the recorded provider operation, timestamps,
token counters, cost fields, status and graph attribution. Capture drops model
content, tool payloads, credentials and reasoning text; nothing in the ledger is
reconstructed from a conversation.

Ledger rows are not foreign keys to conversations. Deleting a conversation or a
session therefore does not erase recorded spend, and a retained row keeps only
the scope identifiers it already had. Attribution to visits and runs is a
read-only projection over the same rows: each row is counted once by its primary
key, run totals cover every durable visit so a later page never changes them,
and a repeated or delegated visit stays explainable without duplicating its
attempts.

Export and reporting use the same exact decimal amounts. A provider amount that
was never reported stays unknown in the projection, the reports and any export;
it is never replaced by a zero, a current list price or a re-requested
generation. Reserved worst-case amounts and unit-only tool or computer
operations appear as recorded evidence and are not added to a known subtotal.

This projection adds no store, retention rule or backfill. The ledger keeps
whatever retention the installation already applies to stored spend, and
removing a projection consumer leaves the durable rows unchanged.

## Coverage and rollout

Failed product turns with no SDK usage and no dispatched attempt in either
durable ledger do not create fictitious missing-cost requests. They remain
visible as turns and are counted as `undispatched_failed_turns`. Standalone or
historical turns without that admission evidence, and any turn with an observed
or uncertain dispatched attempt, retain their unknown-cost treatment.

Receipt recovery itself requires no schema migration. The additive v31
`operation` column used by attribution is described in
[schema migrations](schema-migrations.md). Deploy through the normal release
process, then verify that new large responses retain their final cost and
usage. It also works after the separate billing-storage consolidation.

Deploying the fix does not guarantee that every historical missing amount is
recovered. Recovery still needs an exact, accessible gateway receipt and the
original recorded key scope. Ambiguous receipts, absent evidence, mismatched
scope, and unverified zero-valued logs remain unresolved. Historical requests
that bypassed Taskonaut accounting need a separate, reviewed reconciliation.
