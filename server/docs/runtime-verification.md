# Operator-verified self-installation acceptance

This guide covers the `taskonaut:self` target and its
`artifact_materialization_sha256_v1` scenario. The trusted installation operator
collects the running-image observation. Taskonaut then authorizes and materializes a
configured retained artifact under the goal owner's current server-derived actor
and computes its byte count and SHA-256.

This proves authenticated server artifact materialization and its binding to the
observed installation. It is not autonomous Kubernetes polling, an HTTP-boundary
test, a guest restore, or proof of data recovery. Those criteria need their own
real observations and must not be claimed from this receipt.

## Installation configuration

The operator sets `TASKONAUT_SELF_RUNTIME_BINDING` in the private installation
configuration. Its closed Pydantic contract is `SelfRuntimeBinding` in
`native/src/taskonaut/runtime_verification_contracts.py`. It has no default binding.
It pins the installation ID, cluster and namespace, GitLab origin/project/source
SHA, immutable running-image digest, configured operator principal, probe owner
and artifact ID, exact expected size and content digest, target and scenario.

The running-image digest and the probe artifact identify different things.
Release/GitOps evidence must establish the image-to-source mapping. A later
release needs its actual source and image binding; reusing an earlier release's
values does not qualify the later build.

The installed application must have protected initialized installation state and
exactly four current native owners: API, coordinator, broker and worker. The
operator attests that each tuple is the main session identity reported by the
actual role process inside its observed Pod. PostgreSQL does not expose whether
an advisory lock is session- or transaction-scoped. The host checks the exact
backend PID/start, current source locks, published source/role policies and the
single registered worker against the maintenance generation. Marked subordinate
connections are excluded; any additional unmarked holder, including an online
migration, blocks verification. Pending activation/upgrade, paused maintenance,
stale owners and ambiguous ownership fail closed.

The caller retains maintenance and final published-policy share locks through
settlement. A backend can disappear after its observation: PostgreSQL does not
hold another session alive. Later probes, reviewer reads and settlement recheck
the retained tuples; the operator attestation does not remove this lifetime limit.

## Operator ingress

Run the matching official image's privileged native installer command with the
existing installation's private configuration and state:

```sh
python -m taskonaut.deployment verify-runtime-acceptance \
  --operator-evidence /private/runtime-observation.json \
  --evidence-sha256 "$OBSERVATION_SHA256" \
  --timeout 60
```

The command takes the existing installation advisory lock and verifies schemas
without migrating, draining, activating, starting a worker or requesting a model.
Its authority is privileged installer access to the existing installation, not
the JSON schema, a signing capability granted to an agent, or a public upload
endpoint. No runner token or Kubernetes credential is copied into Taskonaut or a
guest.

Before invocation, an independent operator verifier checks the actual Kubernetes
Pod/controller/container identities and immutable imageID for all four native
roles, the official release/source mapping, and their correspondence to the
current native role owner tuples. Keep full control-plane projections private.
The finite content-free input contract is `OperatorRuntimeObservation` in the
same Python module. It includes the exact submission/candidate/input frontier,
assigned reviewer and turn, current owner/auth version, independent configured
observer, collection time, installation snapshot, release binding and four role
observations. For this scenario the host computes the outcome; the observation
file supplies neither a claimed test result nor the artifact contents.
The retained reviewer-visible record labels this basis
`operator_attested_main_session`.

The observation file must be an absolute, private regular file, owned by the
operator or root, without symlinks, hard links or foreign-writable ancestors.
The reader bounds the file, rejects duplicate JSON keys, checks stable file
identity and verifies the explicitly supplied SHA-256. Collection time must be
no more than 60 seconds old, including at acceptance settlement. Identical retry
is idempotent; a different observation cannot overwrite the candidate's retained
observation. An expired or superseded candidate requires fresh owner intent and
evidence, not replacement of immutable history.

## Dispatch and receipts

The normal host-owned acceptance flow assigns one independent reviewer, but
holds that turn before model dispatch while operator verification is missing.
The goal exposes `runtime_operator_verification_pending`. A successful operator
admission runs the real artifact materialization service, records a passed or
failed content-free probe, and queues that same reviewer. The existing durable
acceptance backstop observes the new record; no second acceptance engine or paid
verification role is introduced.

The reviewer must call `read_acceptance_runtime_verification` and assess the
retained operator/host observation against the owner's actual criterion before
submitting an opinion. That read is recorded. The model cannot supply a receipt,
change the probe configuration or replace the observation.

The host creates a `RuntimeReceipt` only after current required CI and accepted
independent review are consistent with the retained evidence. Required-red or
pending CI, missing reviewer consumption, failed materialization, unavailable
proof and target/source/artifact mismatches cannot produce accepted completion.
The final settlement rechecks input/generation, actor/grants, the configured
binding, observation freshness and live installation/role tuples.

The native acceptance-evidence payload exposes `operator_runtime` and `runtime`
records with content-free identities, file digest, observed image/owner tuples,
probe digest/size/outcome and gaps. It does not expose object bytes or credentials.
