"""Pure push-reobservation policy, inventory validation and provider CI helpers."""

import hashlib
import json
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, Literal, NamedTuple

from app.connector_errors import ConnectorError
from app.integrations.gitlab import (
    AcceptanceScope,
    acceptance_check,
    ci_state,
    delivery_pipeline_ref,
)
from pydantic import MISSING, BaseModel, ConfigDict, Field, field_validator, model_validator

from .acceptance import CheckReceipt, CheckState, MergeReceipt
from .acceptance_contracts import (
    AcceptanceSubject,
    AdvisoryCIPolicy,
    CommitSHA,
    DefaultBranchPushPolicy,
    DeliveryAcceptancePolicy,
    DeliverySubject,
    DeploymentSubject,
    GitAcceptancePolicy,
    GitSubject,
    Identifier,
)

REOBSERVATION_REQUIRES_PUSH = "Reobservation requires a default-branch push delivery."
MALFORMED_OBSERVATION_INVENTORY = "The push observation inventory is malformed."
PIPELINE_STATUS_CHECK = "pipeline"


def identity(*parts: str) -> str:
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


class PushReobservationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    submission_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    pipeline_id: int = Field(gt=0, strict=True)
    diagnostic_jobs: tuple[Identifier, ...]
    deferred_publication_jobs: tuple[Identifier, ...]
    consent: Literal[True]

    @field_validator("consent", mode="before")
    @classmethod
    def explicit_consent(cls, value):
        if value is not True:
            raise ValueError("Explicit consent is required.")
        return value

    @model_validator(mode="after")
    def unique_jobs(self):
        if (len(set(self.diagnostic_jobs)) != len(self.diagnostic_jobs)
                or len(set(self.deferred_publication_jobs)) != len(self.deferred_publication_jobs)
                or set(self.diagnostic_jobs) & set(self.deferred_publication_jobs)):
            raise ValueError("Selected job names must be unique and disjoint.")
        return self


class PushReobservationReceipt(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    receipt_id: str
    submission_id: str
    pipeline_id: int


def push_reobservation_record_id(submission_id: str, key: Literal["consent", "success"]) -> str:
    """The deterministic immutable record id of one reobservation authority."""
    return identity(submission_id, "push_reobservation", key)


def push_reobservation_now() -> datetime:
    """The single clock owner for bounded push reobservation authority."""
    return datetime.now(UTC)


def push_inventory(observation: Any) -> dict[str, tuple[str, dict[str, Any]]]:
    """Map every canonical push job and trigger row by its unique check name."""
    if not isinstance(observation, dict):
        raise PermissionError("The push observation inventory is invalid.")
    inventory: dict[str, tuple[str, dict[str, Any]]] = {}
    ids: set[int] = set()
    for collection in ("jobs", "trigger_jobs"):
        rows = observation.get(collection)
        if not isinstance(rows, list):
            raise PermissionError("The push observation inventory is incomplete.")
        for item in rows:
            if not isinstance(item, dict):
                raise PermissionError(MALFORMED_OBSERVATION_INVENTORY)
            item_id = item.get("id")
            name = item.get("name")
            stage = item.get("stage")
            allow_failure = item.get("allow_failure")
            if (type(item_id) is not int or not isinstance(name, str) or not name.strip()
                    or not isinstance(stage, str) or type(allow_failure) is not bool):
                raise PermissionError(MALFORMED_OBSERVATION_INVENTORY)
            if collection == "trigger_jobs":
                downstream = item.get("downstream_pipeline")
                if "downstream_pipeline" not in item or (downstream is not None and (
                    not isinstance(downstream, dict) or type(downstream.get("id")) is not int
                    or not isinstance(downstream.get("status"), str)
                )):
                    raise PermissionError(MALFORMED_OBSERVATION_INVENTORY)
            if item_id in ids:
                raise PermissionError("The push observation inventory has duplicate job IDs.")
            if name in inventory:
                raise PermissionError("The push observation inventory has duplicate check names.")
            ids.add(item_id)
            inventory[name] = (collection, item)
    return inventory


def push_selected_jobs(push: DefaultBranchPushPolicy) -> tuple[frozenset[str], frozenset[str]]:
    """The effective sealed diagnostic and deferred-publication job names."""
    diagnostics = () if push.diagnostic_jobs is MISSING else push.diagnostic_jobs
    publications = () if push.deferred_publication_jobs is MISSING else push.deferred_publication_jobs
    return frozenset(diagnostics), frozenset(publications)


def same_push_policy(original: DefaultBranchPushPolicy, replacement: DefaultBranchPushPolicy) -> bool:
    """Whether one reobservation keeps the exact original exceptions and policy fields."""
    excluded = {"diagnostic_jobs", "deferred_publication_jobs"}
    return (
        push_selected_jobs(original) == push_selected_jobs(replacement)
        and original.model_dump(mode="json", exclude=excluded)
        == replacement.model_dump(mode="json", exclude=excluded)
    )


def validate_push_job_history(
    observation: dict[str, Any], fresh_inventory: dict[str, tuple[str, dict[str, Any]]],
) -> dict[int, dict[str, Any]]:
    """Revalidate the sealed attempts against the same current GitLab inventory."""
    rows = observation.get("job_history")
    if not isinstance(rows, list):
        raise PermissionError("The fresh push job history is unavailable.")
    try:
        scope = AcceptanceScope(project_id=observation["project_id"], sha=observation["sha"],
                                ref=observation["ref"], source="push")
        pipeline_id = observation["pipeline"]["id"]
    except (ValueError, KeyError, TypeError) as error:
        raise PermissionError("The fresh push job history identity is invalid.") from error
    by_id: dict[int, dict[str, Any]] = {}
    for item in rows:
        try:
            if acceptance_check(item, scope, pipeline_id, historical=True) != item:
                raise PermissionError("The fresh push job history is malformed.")
        except ConnectorError as error:
            raise PermissionError("The fresh push job history identity is invalid.") from error
        if item["id"] in by_id:
            raise PermissionError("The fresh push job history has duplicate job IDs.")
        entry = fresh_inventory.get(item["name"])
        if entry is None or entry[0] != "jobs":
            raise PermissionError("The fresh push job history contains an unknown job.")
        current = entry[1]
        if (item["stage"], item["allow_failure"]) != (current["stage"], current["allow_failure"]):
            raise PermissionError("The fresh push job history contains a substituted attempt.")
        if item["id"] != current["id"] and (
            item["status"] not in {"failed", "canceled"} or current.get("status") == "manual"
        ):
            raise PermissionError("The fresh push job history contains an ambiguous retry attempt.")
        by_id[item["id"]] = item
    for collection, current in fresh_inventory.values():
        if collection == "trigger_jobs":
            if current["id"] in by_id:
                raise PermissionError("A push trigger was substituted with a job.")
        elif by_id.get(current["id"]) != current:
            raise PermissionError("The fresh push job history omits a current job.")
    if any(item["id"] > fresh_inventory[item["name"]][1]["id"] for item in rows):
        raise PermissionError("The fresh push job history has a newer attempt than the current job.")
    return by_id


def reobservation_policy(context: Any, request: PushReobservationRequest) -> DefaultBranchPushPolicy:
    """Validate the opted-in push-check gaps and return the replacement policy."""
    push = context.policy.default_branch_push
    if push is None:
        raise PermissionError(REOBSERVATION_REQUIRES_PUSH)
    replacement = DefaultBranchPushPolicy.model_validate({
        **push.model_dump(mode="json"),
        "diagnostic_jobs": request.diagnostic_jobs,
        "deferred_publication_jobs": request.deferred_publication_jobs,
    })
    selected = set(replacement.diagnostic_jobs) | set(replacement.deferred_publication_jobs)
    inventory = push_inventory(context.observation)
    required = {item.name: item.state for item in context.final.required_checks}
    actual_gaps = {gap.code for gap in context.final.gaps}
    same_policy = same_push_policy(push, replacement)
    for name in selected:
        entry = inventory.get(name)
        if same_policy:
            if entry is None or entry[0] != "jobs":
                raise PermissionError("The selected push job is missing from the original inventory.")
            continue
        if (entry is None or entry[0] != "jobs"
                or entry[1].get("allow_failure") is not True
                or name in context.policy.extra_required_checks):
            raise PermissionError("The selected push job cannot be made advisory.")
        job = entry[1]
        if name in replacement.diagnostic_jobs:
            eligible = (job.get("status") == "failed" and required.get(name) == "failed"
                        and f"check_not_successful:{name}:failed" in actual_gaps)
        else:
            eligible = (job.get("status") in {"created", "manual"}
                        and required.get(name) == "pending"
                        and f"check_pending:{name}" in actual_gaps and "started_at" in job
                        and "finished_at" in job and job["started_at"] is None
                        and job["finished_at"] is None)
        if not eligible:
            raise PermissionError("The selected push job does not match its opted-in category.")
    expected_gaps = set()
    for name, state in required.items():
        if state == "success":
            continue
        if state in {"pending", "running"}:
            expected_gaps.add(f"check_pending:{name}")
        elif same_policy and state in {"failed", "cancelled"}:
            expected_gaps.add(f"check_not_successful:{name}:{state}")
        elif state == "failed" and name in replacement.diagnostic_jobs:
            expected_gaps.add(f"check_not_successful:{name}:failed")
        else:
            raise PermissionError("The original decision has a gap outside the selected push checks.")
    summary_gaps = {"delivery_push_checks_unfinished", "delivery_push_manual_check"}
    if actual_gaps - summary_gaps != expected_gaps:
        raise PermissionError("The original decision has a gap outside the selected push checks.")
    if not context.final.gaps:
        raise PermissionError("The original decision has no eligible push-check gap.")
    return push if same_policy else replacement


def validate_fresh_push_observation(
    context: Any, replacement: DefaultBranchPushPolicy, observed: Any,
) -> None:
    """Check one fresh exact pipeline against the entire original canonical inventory."""
    if not isinstance(observed, dict):
        raise PermissionError("The fresh push observation is invalid.")
    pipeline = observed.get("pipeline")
    original_pipeline = context.observation.get("pipeline") if isinstance(context.observation, dict) else None
    if (not isinstance(original_pipeline, dict) or type(original_pipeline.get("id")) is not int):
        raise PermissionError("The original push observation inventory is invalid.")
    if (not isinstance(pipeline, dict) or type(pipeline.get("id")) is not int
            or pipeline["id"] != original_pipeline["id"]
            or pipeline.get("web_url") != context.pipeline_url):
        raise PermissionError("The fresh observation is not the decision-linked pipeline.")
    original_inventory = push_inventory(context.observation)
    fresh_inventory = push_inventory(observed)
    required = {item.name: item.state for item in context.final.required_checks}
    required_names = set(required)
    if not required_names <= set(original_inventory) | {PIPELINE_STATUS_CHECK}:
        raise PermissionError("The original required push check is missing from its inventory.")
    original_push = context.policy.default_branch_push
    if original_push is None:
        raise PermissionError(REOBSERVATION_REQUIRES_PUSH)
    same_policy = same_push_policy(original_push, replacement)
    history = None
    for name, (collection, original) in original_inventory.items():
        entry = fresh_inventory.get(name)
        if entry is None:
            raise PermissionError("An original push check is missing from the fresh inventory.")
        fresh_collection, fresh = entry
        if fresh_collection != collection:
            raise PermissionError("An original push job was substituted with a bridge or vice versa.")
        if fresh["id"] != original["id"]:
            if not (same_policy and collection == "jobs" and name in required_names
                    and name != PIPELINE_STATUS_CHECK):
                raise PermissionError("An original push check ID was substituted in the fresh inventory.")
            if ((original.get("status"), required[name]) not in {("failed", "failed"), ("canceled", "cancelled")}
                    or fresh.get("status") != "success"):
                raise PermissionError("A substituted push job is not a successful retry.")
            if history is None:
                history = validate_push_job_history(observed, fresh_inventory)
            if original["id"] >= fresh["id"] or history.get(original["id"]) != original:
                raise PermissionError("The substituted push job lacks provider retry history.")
        elif same_policy and collection == "jobs" and required.get(name) in {"failed", "cancelled"}:
            raise PermissionError("The failed push job has no successful retry.")
        if (fresh["name"], fresh["stage"], fresh["allow_failure"]) != (
            original["name"], original["stage"], original["allow_failure"],
        ):
            raise PermissionError("An original push check was substituted in the fresh inventory.")
        if collection == "trigger_jobs":
            original_downstream = original.get("downstream_pipeline")
            fresh_downstream = fresh.get("downstream_pipeline")
            if original_downstream is not None and (
                not isinstance(fresh_downstream, dict)
                or fresh_downstream.get("id") != original_downstream.get("id")
            ):
                raise PermissionError(
                    "An original push trigger downstream pipeline ID was substituted in the fresh inventory."
                )
    if set(fresh_inventory) != set(original_inventory):
        raise PermissionError("The fresh push inventory contains additional or substituted checks.")
    if not required_names <= set(fresh_inventory) | {PIPELINE_STATUS_CHECK}:
        raise PermissionError("An original required push check is missing from the fresh inventory.")
    changed_policy = context.policy.model_copy(update={"default_branch_push": replacement})
    contract = context.value.scope.goal_contract
    if contract is None:
        raise PermissionError("Reobservation requires the admitted goal contract.")
    terms = contract.terms.model_copy(update={"acceptance_policy": changed_policy})
    scope = replace(context.value.scope, goal_contract=contract.model_copy(update={"terms": terms}))
    selected_value = context.value.model_copy(update={"scope": scope})
    try:
        checked = provider_checks(selected_value, observed, "reobservation", merge_receipt=context.merge)
    except (ValueError, KeyError, TypeError) as error:
        raise PermissionError("The fresh push observation is invalid.") from error
    if pipeline.get("status") != "success" or not checked.ready(context.subject):
        raise PermissionError("The fresh push observation does not meet the selected policy.")
    selected_diagnostics, selected_publications = push_selected_jobs(replacement)
    expected_required = required_names if same_policy else required_names - selected_diagnostics - selected_publications
    if not expected_required <= set(checked.required):
        raise PermissionError("An original required push check is missing from the fresh policy inventory.")
    for name in selected_publications:
        entry = fresh_inventory.get(name)
        if entry is None or entry[0] != "jobs":
            raise PermissionError("An original selected push job was substituted in the fresh inventory.")
        fresh = entry[1]
        if (fresh.get("status") != "manual" or "started_at" not in fresh or "finished_at" not in fresh
                or fresh["started_at"] is not None or fresh["finished_at"] is not None):
            raise PermissionError("A deferred push publication was started or is not manual.")


def pinned_sha(subject: object) -> str | None:
    """The one provider SHA a subject pins for review and owner checks."""
    if isinstance(subject, GitSubject | DeliverySubject):
        return subject.sha
    if isinstance(subject, DeploymentSubject):
        return subject.source_sha
    return None


def delivery_merge_args(subject: DeliverySubject, policy: DeliveryAcceptancePolicy) -> dict[str, object]:
    """The one typed merge request for this owner-approved delivery identity."""
    return {
        "project_id": subject.project_id, "iid": subject.iid, "sha": subject.sha,
        "ref": subject.source_branch, "source": policy.pipeline_source,
        "pipeline_id": subject.pipeline_id, "target_branch": policy.target_branch,
    }


class ProviderChecks(NamedTuple):
    required: tuple[str, ...]
    advisory: tuple[str, ...]
    receipts: list[CheckReceipt]
    pending: bool

    def ready_for_merge(self) -> bool:
        """A baseline can explain a failure, never replace a required success at publication."""
        return bool(self.required) and not self.pending and set(self.required) <= {
            receipt.check for receipt in self.receipts if receipt.state == "success"
        }

    def ready(self, subject: AcceptanceSubject) -> bool:
        return bool(self.required) and not self.pending and all(
            any(receipt.check == name and receipt.meets_requirement(subject) for receipt in self.receipts)
            for name in self.required
        )


class DeliveryPipelineMismatch(ValueError):
    """The newest provider pipeline is not the pinned delivery pipeline."""


class UnconfirmedAdvisoryFailure(PermissionError):
    """The all-advisory inventory contains a failure without a verified baseline."""


class DeliveryCIComparison(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    base_sha: CommitSHA
    base_pipeline_id: int | None = Field(gt=0, strict=True)
    state: Literal["green", "unchanged_failures", "regression", "pending", "unverifiable"]
    checks: list[Identifier]
    degraded: list[Identifier]


def delivery_ci_comparison(subject: DeliverySubject, observation: dict[str, Any]) -> DeliveryCIComparison:
    comparison = DeliveryCIComparison.model_validate(observation.get("comparison"))
    ref = delivery_pipeline_ref(subject.iid, subject.source_branch, subject.pipeline_source)
    if observation.get("complete") is not True or any(
        observation.get(key) != expected for key, expected in {
            "project_id": subject.project_id, "sha": subject.sha, "ref": ref, "source": subject.pipeline_source,
        }.items()
    ) or comparison.base_sha != subject.base_sha:
        raise PermissionError("The CI comparison does not match the confirmed delivery head and base.")
    if "diff_refs" in observation and observation.get("diff_refs") != {
        "base_sha": subject.base_sha, "head_sha": subject.sha,
    }:
        raise PermissionError("The CI comparison diff refs do not match the confirmed delivery head and base.")
    pipeline = observation.get("pipeline")
    if not isinstance(pipeline, dict) or type(pipeline.get("id")) is not int or pipeline["id"] != subject.pipeline_id:
        raise DeliveryPipelineMismatch("The compared pipeline is not the pinned merge request head pipeline.")
    if any(str(pipeline.get(key)) != str(expected) for key, expected in {
        "project_id": subject.project_id, "sha": subject.sha, "ref": ref, "source": subject.pipeline_source,
    }.items()):
        raise PermissionError("The compared pipeline does not match the admitted merge request identity.")
    if (
        comparison.base_pipeline_id == subject.pipeline_id
        or len(set(comparison.degraded)) != len(comparison.degraded)
        or len(set(comparison.checks)) != len(comparison.checks)
        or set(comparison.degraded) & set(comparison.checks)
        or comparison.state == "green" and (comparison.degraded or comparison.checks or pipeline.get("status") != "success")
        or comparison.state == "unchanged_failures" and (
            comparison.base_pipeline_id is None or not comparison.degraded or comparison.checks
        )
    ):
        raise PermissionError("The GitLab CI comparison evidence is inconsistent.")
    return comparison


def provider_checks(value: Any, observation: dict[str, Any], reference: str, *,
                    merge_receipt: MergeReceipt | None = None) -> ProviderChecks:
    """Fail-closed current provider policy, independent of model-selected names."""
    subject = value.candidate.subject
    terms = value.scope.goal_contract.terms if value.scope.goal_contract else None
    policy = terms.acceptance_policy if terms else None
    if isinstance(policy, DeliveryAcceptancePolicy) and isinstance(subject, DeliverySubject):
        if policy.default_branch_push is not None:
            if (merge_receipt is None or merge_receipt.candidate != value.candidate
                    or not merge_receipt.matches(subject) or merge_receipt.outcome != "merged"
                    or merge_receipt.merge_commit_sha is None):
                raise PermissionError("The exact own merge receipt is required for default push CI.")
            sha, source, ref = merge_receipt.merge_commit_sha, "push", policy.target_branch
        else:
            sha, source = subject.sha, policy.pipeline_source
            ref = delivery_pipeline_ref(subject.iid, subject.source_branch, source)
    elif isinstance(policy, GitAcceptancePolicy) and isinstance(subject, GitSubject | DeploymentSubject):
        sha = subject.sha if isinstance(subject, GitSubject) else subject.source_sha
        ref, source = policy.ref, policy.pipeline_source
    else:
        raise PermissionError("GitLab policy/subject mismatch.")
    if observation.get("complete") is not True or any(observation.get(k) != expected for k, expected in (
        ("project_id", policy.project_id), ("sha", sha), ("ref", ref), ("source", source),
    )):
        raise ValueError("Provider observation is incomplete or does not match the owner-selected candidate.")
    pipeline = observation.get("pipeline")
    if not isinstance(pipeline, dict) or type(pipeline.get("id")) is not int:
        raise PermissionError("No applicable exact-SHA pipeline is available.")
    if any(str(pipeline.get(k)) != str(expected) for k, expected in (
        ("project_id", policy.project_id), ("sha", sha), ("ref", ref), ("source", source),
    )):
        raise PermissionError("Pipeline identity mismatch.")
    if (isinstance(policy, DeliveryAcceptancePolicy) and isinstance(subject, DeliverySubject)
            and policy.external_decision is not None and pipeline["id"] != subject.pipeline_id):
        raise DeliveryPipelineMismatch("The observed pipeline is not the pinned delivery head pipeline.")
    if (isinstance(policy, DeliveryAcceptancePolicy) and isinstance(subject, DeliverySubject)
            and policy.external_decision is None and policy.default_branch_push is None
            and pipeline["id"] != subject.pipeline_id):
        raise PermissionError("The observed pipeline is not the pinned delivery head pipeline.")
    advisory_ci = (
        isinstance(policy, DeliveryAcceptancePolicy) and isinstance(subject, DeliverySubject)
        and isinstance(policy.advisory_ci, AdvisoryCIPolicy)
        and policy.external_decision is None
    )
    if advisory_ci and policy.pipeline_source != "merge_request_event":
        raise PermissionError("All-advisory CI acceptance requires a merge_request_event pipeline.")
    comparison = delivery_ci_comparison(subject, observation) if (
        isinstance(subject, DeliverySubject) and subject.base_sha is not None
        and not isinstance(policy.default_branch_push, DefaultBranchPushPolicy)
    ) else None
    if comparison is not None and comparison.state in {"regression", "unverifiable"}:
        raise PermissionError("The current merge request CI no longer establishes a non-regressing result.")
    states: dict[str, CheckState] = {"success": "success", "canceled": "cancelled", "failed": "failed",
                                   "running": "running", "skipped": "skipped"}
    required: set[str] = set()
    advisory: set[str] = set()
    receipts = []
    push = policy.default_branch_push if isinstance(policy, DeliveryAcceptancePolicy) else None
    diagnostics = set() if push is None or push.diagnostic_jobs is MISSING else set(push.diagnostic_jobs)
    publications = set() if push is None or push.deferred_publication_jobs is MISSING else set(push.deferred_publication_jobs)
    manual_checks = set() if push is None or push.manual_check_jobs is MISSING else set(push.manual_check_jobs)
    selected_jobs = diagnostics | publications
    observed_jobs: set[str] = set()

    def receipt(name: str, status: Any):
        if not ci_state(status):
            raise ValueError("Unknown provider check state.")
        state = states.get(status, "pending")
        baseline = comparison.base_pipeline_id if (
            comparison is not None and name in comparison.degraded and state == "failed"
            and (not advisory_ci or (name in advisory and name not in policy.extra_required_checks))
        ) else None
        receipts.append(CheckReceipt(receipt_id=identity(identity(value.scope.turn_id, value.input_id), "check", identity(reference, name)), candidate=value.candidate,
                                     issuer="taskonaut:gitlab-observer", evidence_reference=reference,
                                     check=name, state=state, baseline_pipeline_id=baseline))

    if not ci_state(pipeline.get("status")):
        raise ValueError("Unknown provider pipeline state.")
    seen_ids = set()
    names = set()
    for collection in ("jobs", "trigger_jobs"):
        rows = observation.get(collection)
        if not isinstance(rows, list):
            raise PermissionError("Provider job/trigger-job coverage is unavailable.")
        for item in rows:
            if not isinstance(item, dict) or type(item.get("id")) is not int or (
                collection, item["id"]
            ) in seen_ids or not isinstance(item.get("name"), str) or not item["name"].strip() or (
                type(item.get("allow_failure")) is not bool or not isinstance(item.get("stage"), str)
            ):
                raise ValueError("Malformed or duplicate provider check.")
            seen_ids.add((collection, item["id"]))
            for key, expected in (("project_id", policy.project_id), ("pipeline_id", pipeline["id"]),
                                  ("sha", sha), ("ref", ref), ("source", source)):
                if key in item and str(item[key]) != str(expected):
                    raise ValueError("Provider check identity mismatch.")
            name, status = item["name"], item.get("status")
            if not ci_state(status):
                raise ValueError("Unknown provider check state.")
            if collection == "trigger_jobs" and "downstream_pipeline" not in item:
                raise ValueError("Trigger-job downstream coverage is unavailable.")
            if collection == "trigger_jobs" and item["downstream_pipeline"] is not None:
                downstream = item["downstream_pipeline"]
                if not isinstance(downstream, dict) or type(downstream.get("id")) is not int or (
                    not ci_state(downstream.get("status"))
                ):
                    raise ValueError("Downstream pipeline summary is malformed or unavailable.")
                if downstream["status"] != "success":
                    status = downstream["status"]
            if name in names:
                raise ValueError("Provider check names must identify one current check.")
            names.add(name)
            if collection == "jobs":
                observed_jobs.add(name)
            deferred_release = (
                value.candidate.phase == "source" and item["stage"].casefold() == "release"
                and item.get("status") == "manual" and status == "manual" and name not in policy.extra_required_checks
                and (collection != "trigger_jobs" or item["downstream_pipeline"] is None)
                and "started_at" in item and "finished_at" in item
                and item["started_at"] is None and item["finished_at"] is None
            )
            selected_advisory = (
                push is not None and value.candidate.phase == "source" and collection == "jobs"
                and item["allow_failure"] and name not in policy.extra_required_checks
                and (name in diagnostics and status == "failed" or (
                    name in publications and status == "manual"
                    and "started_at" in item and "finished_at" in item
                    and item["started_at"] is None and item["finished_at"] is None
                ))
            )
            if selected_advisory or ((item["allow_failure"] or deferred_release) and push is None):
                advisory.add(name)
            else:
                required.add(name)
            receipt(name, status)
    default_push = isinstance(policy, DeliveryAcceptancePolicy) and policy.default_branch_push is not None
    if not names and not (default_push and pipeline["status"] in {"failed", "canceled"}):
        raise PermissionError("The pipeline has no provider checks.")
    if advisory_ci and not required and any(item.state == "cancelled" for item in receipts):
        raise PermissionError("A canceled delivery check cannot establish readiness.")
    if not set(policy.extra_required_checks) <= names:
        raise ValueError("An owner-required extra check is absent from the current pipeline.")
    if not selected_jobs <= observed_jobs:
        raise ValueError("A selected advisory job is absent from the current pipeline jobs.")
    if not manual_checks <= observed_jobs:
        raise ValueError("A selected manual check is absent from the current pipeline jobs.")
    required.update(policy.extra_required_checks)
    if default_push:
        if PIPELINE_STATUS_CHECK in names:
            raise PermissionError("A provider check cannot share the pipeline status identity.")
        required.add(PIPELINE_STATUS_CHECK)
        receipt(PIPELINE_STATUS_CHECK, pipeline["status"])
    if not required and not advisory_ci and not default_push:
        raise PermissionError("The pipeline has no effective required check.")
    if comparison is not None and comparison.state in {"green", "unchanged_failures"} and (
        {item.check for item in receipts if item.state == "failed"} != set(comparison.degraded)
    ):
        raise PermissionError("The current GitLab jobs differ from the CI comparison evidence.")
    if not required:
        if PIPELINE_STATUS_CHECK in names:
            raise PermissionError("A provider check cannot share the pipeline status identity.")
        if any(item.state == "failed" for item in receipts) and comparison is None:
            raise UnconfirmedAdvisoryFailure("An advisory failure requires confirmed non-regression evidence.")
        required.add(PIPELINE_STATUS_CHECK)
        receipts.append(CheckReceipt(
            receipt_id=identity(identity(value.scope.turn_id, value.input_id), "check",
                                identity(reference, PIPELINE_STATUS_CHECK)),
            candidate=value.candidate, issuer="taskonaut:gitlab-observer",
            evidence_reference=reference, check=PIPELINE_STATUS_CHECK,
            state=states.get(pipeline["status"], "pending"),
        ))
    advisory -= required
    pending = (comparison is not None and comparison.state == "pending"
               or any(item.check in required and item.state in {"pending", "running"} for item in receipts))
    if default_push and any(item.check in required and item.state not in {"success", "pending", "running"}
                            for item in receipts):
        pending = False
    return ProviderChecks(tuple(sorted(required)), tuple(sorted(advisory)), receipts, pending)
