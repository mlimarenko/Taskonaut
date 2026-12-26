"""Pinned result-contract evaluation over admitted data and host receipts.

The authored contract selects terminal edges and declares typed inputs/outputs,
bounded predicates, required artifact references and host evidence classes. A
satisfied receipt is the only authority that completes a required outcome; model
text is evaluated as untrusted data and never accepts itself.
"""

import hashlib
import json
import math
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .acceptance_contracts import AcceptanceSubject, BrowserAcceptancePolicy, DeploymentSubject, GitSubject
from .acceptance_models import AcceptanceDispatch
from .acceptance_service import AcceptanceSummary
from .agent_graph_contracts import (
    GraphResultReceipt,
    ResultArtifactRequirement,
    ResultContract,
    ResultEvidenceReference,
    ResultFieldType,
    ResultReason,
    ResultRequirement,
    ResultState,
)
from .agent_graph_models import AgentGraphAdmission
from .agent_graph_predicates import PredicateError, PredicateMissing, evaluate_predicate, validate_json_value
from .goal_contracts import EngineeringGoalTerms
from .goal_models import Goal
from .models import Artifact, Event, Session


class AcceptanceEvidenceError(ValueError):
    """Retained acceptance provenance cannot be trusted for this run."""


def matches_result_type(value: Any, expected: ResultFieldType) -> bool:
    """Match one host JSON value against its authored result type."""
    kind = type(value)
    if expected == "string":
        return kind is str
    if expected == "integer":
        return kind is int
    if expected == "number":
        return kind in {int, float} and not (kind is float and not math.isfinite(value))
    if expected == "boolean":
        return kind is bool
    if expected == "object":
        return kind is dict
    if expected == "array":
        return kind is list
    return value is None


def _reason(requirement: ResultRequirement, code: str, message: str) -> ResultReason:
    return ResultReason(requirement=requirement, code=code, message=message)


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def contract_digest(contract: ResultContract) -> str:
    return _digest(contract.model_dump(mode="json"))


def _decode(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


class AcceptanceEvidence:
    """Current host-retained acceptance state for one session and goal generation."""

    def __init__(
        self, *, goal: Goal, summary: AcceptanceSummary | None, dispatch: AcceptanceDispatch | None,
        terms: EngineeringGoalTerms | None,
    ) -> None:
        self.goal = goal
        self.summary = summary
        self.dispatch = dispatch
        self.terms = terms

    @property
    def generation_current(self) -> bool:
        return self.summary is not None and self.summary.candidate.generation == self.goal.generation

    @property
    def accepted(self) -> bool:
        return bool(
            self.summary is not None
            and self.dispatch is not None
            and self.dispatch.state == "accepted"
            and self.summary.accepted
        )

    @property
    def subject(self) -> AcceptanceSubject | None:
        return self.summary.candidate.subject if self.summary is not None else None

    def reference(self) -> tuple[str, dict[str, Any]]:
        if self.summary is None:
            raise AcceptanceEvidenceError("No host acceptance submission is retained.")
        detail: dict[str, Any] = {
            "accepted": self.accepted,
            "generation": self.summary.candidate.generation,
            "phase": self.summary.candidate.phase,
            "pending": self.summary.pending,
            "outcome": self.summary.outcome,
            "decision_id": self.summary.decision_id,
            "gaps": [gap.model_dump(mode="json") for gap in self.summary.gaps],
        }
        return self.summary.submission_id, detail


async def load_acceptance_evidence(db: AsyncSession, database: Any, session_id: str) -> AcceptanceEvidence | None:
    """Read sealed goal provenance without touching remote object storage."""
    goal = await db.get(Goal, session_id)
    if goal is None or goal.status == "cleared":
        return None
    summary: AcceptanceSummary | None = None
    if goal.acceptance_summary:
        try:
            summary = AcceptanceSummary.model_validate_json(_decode(database.security.unseal(goal.acceptance_summary)))
        except Exception as error:
            raise AcceptanceEvidenceError("The retained acceptance summary is unreadable.") from error
    terms: EngineeringGoalTerms | None = None
    if goal.contract_terms:
        try:
            terms = EngineeringGoalTerms.model_validate_json(_decode(database.security.unseal(goal.contract_terms)))
        except Exception as error:
            raise AcceptanceEvidenceError("The retained engineering terms are unreadable.") from error
    dispatch = await db.get(AcceptanceDispatch, summary.submission_id) if summary is not None else None
    return AcceptanceEvidence(goal=goal, summary=summary, dispatch=dispatch, terms=terms)


class ResultContractEvaluator:
    """The single evaluator for authored result contracts and their receipts."""

    def __init__(self, database: Any):
        self.database = database

    async def evaluate(
        self,
        db: AsyncSession,
        *,
        admission: AgentGraphAdmission,
        contract: ResultContract,
        edge_id: str,
        output_data: dict[str, Any],
        output_artifacts: tuple[str, ...],
        input_values: dict[str, Any],
        session_id: str,
        run_id: str,
        visit: int,
    ) -> GraphResultReceipt:
        reasons: list[ResultReason] = []
        evidence: list[ResultEvidenceReference] = []

        for item in contract.inputs:
            if item.name not in input_values:
                reasons.append(_reason("input", "input_missing", f"Contract input '{item.name}' is unavailable."))
            elif not matches_result_type(input_values[item.name], item.type):
                reasons.append(_reason(
                    "input", "input_type", f"Contract input '{item.name}' does not carry its declared {item.type}.",
                ))

        for item in contract.outputs:
            if item.name not in output_data:
                reasons.append(_reason(
                    "output", "output_missing", f"Terminal result output '{item.name}' is missing.",
                ))
            elif not matches_result_type(output_data[item.name], item.type):
                reasons.append(_reason(
                    "output", "output_type", f"Terminal result output '{item.name}' is not {item.type}.",
                ))

        artifacts: list[Artifact] = []
        for artifact_id in output_artifacts:
            artifact = await db.get(Artifact, artifact_id)
            if artifact is None:
                reasons.append(_reason(
                    "artifact", "artifact_unavailable", f"Referenced artifact '{artifact_id}' does not exist.",
                ))
                continue
            if artifact.session_id != session_id:
                reasons.append(_reason(
                    "artifact", "artifact_foreign", f"Artifact '{artifact_id}' belongs to another session.",
                ))
                continue
            if artifact.turn_id != run_id:
                reasons.append(_reason(
                    "artifact", "artifact_stale", f"Artifact '{artifact_id}' was retained by another run.",
                ))
                continue
            artifacts.append(artifact)
            evidence.append(ResultEvidenceReference(
                kind="artifact", reference=artifact.id, digest=artifact.content_hash,
                detail={"name": artifact.name, "media_type": artifact.media_type, "size": artifact.size},
            ))

        for requirement in contract.required_artifacts:
            matches = [artifact for artifact in artifacts if artifact.name == requirement.name]
            if not matches:
                reasons.append(_reason(
                    "artifact", "artifact_missing", f"Required artifact '{requirement.name}' was not referenced.",
                ))
                continue
            if not any(self._artifact_matches(artifact, requirement) for artifact in matches):
                reasons.append(_reason(
                    "artifact", "artifact_mismatch", f"Artifact '{requirement.name}' does not meet its media/size bound.",
                ))

        referenced_artifacts = [
            {"name": artifact.name, "media_type": artifact.media_type, "size": artifact.size,
             "sha256": artifact.content_hash}
            for artifact in artifacts
        ]
        evidence_object: dict[str, Any] = {
            "artifacts": referenced_artifacts,
            "revision": {
                "graph_id": admission.graph_id,
                "revision": admission.revision,
                "digest": admission.revision_digest,
                "manifest_digest": admission.manifest_digest,
            },
            "source": None,
            "target": None,
            "acceptance": None,
        }
        evidence.append(ResultEvidenceReference(
            kind="revision",
            reference=f"{admission.graph_id}@{admission.revision}",
            digest=admission.revision_digest,
            detail={"manifest_digest": admission.manifest_digest},
        ))

        try:
            acceptance = await load_acceptance_evidence(db, self.database, session_id)
        except AcceptanceEvidenceError as error:
            return self._receipt(
                admission, contract, edge_id, run_id, visit, "failed",
                reasons=[*reasons, _reason("evidence", "acceptance_corrupt", str(error))],
                evidence=evidence, predicate_result=None, acceptance=None,
            )

        for requirement in contract.evidence:
            if requirement.kind == "revision":
                continue
            _resolved, failure = self._resolve_evidence(requirement.kind, acceptance, session_id)
            if failure is not None:
                reasons.append(failure)

        browser_reason = await self._browser_assertion_reason(db, acceptance, session_id, admission, artifacts)
        if browser_reason is not None:
            reasons.append(browser_reason)

        for kind in ("source", "target", "acceptance"):
            resolved, _failure = self._resolve_evidence(kind, acceptance, session_id)
            if resolved is not None:
                evidence.append(resolved)
                evidence_object[kind] = resolved.detail

        predicate_result: bool | None = None
        if contract.predicate is not None:
            context = {"inputs": input_values, "outputs": output_data, "evidence": evidence_object}
            try:
                validate_json_value(context)
                predicate_result = evaluate_predicate(contract.predicate, context)
            except PredicateMissing as error:
                reasons.append(_reason("predicate", "predicate_missing", str(error)))
            except PredicateError as error:
                reasons.append(_reason("predicate", "predicate_error", str(error)))
            else:
                if not predicate_result:
                    reasons.append(_reason("predicate", "predicate_false", "The authored result predicate is false."))

        failed_codes = {
            "artifact_unavailable", "artifact_foreign", "artifact_stale",
            "acceptance_corrupt", "acceptance_stale", "acceptance_foreign",
            "source_foreign", "source_stale", "target_foreign", "target_stale",
            "predicate_error", "assertion_failed", "assertion_corrupt", "assertion_mismatch",
            "assertion_target_binding",
        }
        if any(item.code in failed_codes for item in reasons):
            state: ResultState = "failed"
        elif reasons:
            state = "unsatisfied"
        else:
            state = "satisfied"
        return self._receipt(
            admission, contract, edge_id, run_id, visit, state,
            reasons=reasons, evidence=evidence, predicate_result=predicate_result, acceptance=acceptance,
        )

    @staticmethod
    def _validate_browser_receipt(
        receipt: dict[str, Any],
        policy: BrowserAcceptancePolicy,
        expected: list[dict[str, Any]],
        allowed: set[str | None],
        expected_binding: dict[str, Any] | None,
        *,
        preview_url: str | None = None,
    ) -> ResultReason | None:
        from .browser_policy import origin_key

        if receipt.get("assertions") != expected:
            return _reason(
                "evidence", "assertion_mismatch",
                "The recorded assertions differ from the owner-authored assertions.",
            )
        if receipt.get("refusal"):
            return _reason("evidence", "browser_refusal", str(receipt["refusal"]))
        url = receipt.get("url")
        if receipt.get("origin") not in allowed or receipt["origin"] != origin_key(url):
            return _reason(
                "evidence", "assertion_origin",
                "The host-recorded verdict was observed outside the owner's allowed origins.",
            )
        preview_matches = False
        if preview_url is not None and policy.allow_local_preview:
            base = preview_url.rstrip("/")
            destinations = [item.expected for item in policy.assertions if item.kind == "url"]
            if destinations:
                expected_urls = [base + item if item.startswith("/") else item for item in destinations]
                preview_matches = all(url == item for item in expected_urls)
            elif policy.target_url.startswith("/"):
                preview_matches = url == base + policy.target_url
        if receipt["passed"] and not (policy.matches_page(url) or preview_matches):
            return _reason(
                "evidence", "assertion_target",
                "The host did not observe the owner's target or declared final URL.",
            )
        if expected_binding is not None and receipt.get("target_binding") != expected_binding:
            return _reason(
                "evidence", "assertion_target_binding",
                "The host-recorded browser verdict does not match the required target binding.",
            )
        if not receipt.get("passed"):
            detail = "a truncated snapshot" if receipt.get("truncated") else "failed page assertions"
            return _reason("evidence", "assertion_failed", f"The host-evaluated browser assertions did not pass: {detail}.")
        return None

    async def _browser_assertion_reason(
        self, db: AsyncSession, acceptance: AcceptanceEvidence | None, session_id: str,
        admission: AgentGraphAdmission, artifacts: list[Artifact],
    ) -> ResultReason | None:
        """A sealed browser policy requires the host-recorded verdict, not the model's summary.

        Refusals (origin, sign-in, tool) and a stale verdict stay
        ``unsatisfied`` and are named separately from an ``assertion_failed``
        app defect, which the receipt state carries as ``failed``.
        """
        policy = getattr(getattr(acceptance, "terms", None), "acceptance_policy", None)
        if not isinstance(policy, BrowserAcceptancePolicy):
            return None
        from cryptography.fernet import InvalidToken

        from .browser_policy import active_preview_origin, origin_key

        expected = [item.model_dump(mode="json") for item in policy.assertions]
        expected_binding = (
            policy.target_binding.model_dump(mode="json") if policy.target_binding is not None else None
        )
        allowed = {origin_key(origin) for origin in policy.allowed_origins}
        preview_url: str | None = None
        if policy.allow_local_preview:
            session_row = await db.get(Session, session_id)
            workspace_id: str | None = None
            if session_row is not None and session_row.workspace:
                try:
                    parsed_workspace = json.loads(session_row.workspace)
                except ValueError:
                    parsed_workspace = None
                if isinstance(parsed_workspace, dict) and isinstance(parsed_workspace.get("id"), str):
                    workspace_id = parsed_workspace["id"]
            if workspace_id:
                preview_url = await active_preview_origin(self.database, session_id, workspace_id)
                if preview_url is not None:
                    allowed.add(origin_key(preview_url))
        rows = (await db.scalars(
            select(Event).where(Event.session_id == session_id, Event.kind == "browser_assertion")
        )).all()
        if not rows:
            return _reason(
                "evidence", "assertion_not_executed",
                "No host-recorded browser assertion verdict supports this result.",
            )
        receipts: list[dict[str, Any]] = []
        for row in rows:
            if row.kind != "browser_assertion" or row.session_id != session_id:
                return _reason("evidence", "assertion_corrupt", "The host-recorded browser verdict is malformed.")
            try:
                receipt = json.loads(self.database.security.unseal(row.content))
            except (InvalidToken, ValueError, TypeError):
                return _reason(
                    "evidence", "assertion_corrupt",
                    "The host-recorded browser assertion verdict is unreadable.",
                )
            if not isinstance(receipt, dict) or type(receipt.get("passed")) is not bool:
                return _reason("evidence", "assertion_corrupt", "The host-recorded browser verdict is malformed.")
            receipts.append(receipt)
        current = [item for item in receipts if item.get("turn_id") == admission.turn_id]
        stale = [item for item in receipts if item.get("turn_id") != admission.turn_id]
        if not current:
            return _reason(
                "evidence", "assertion_stale",
                "The host-recorded browser verdict belongs to another turn of this conversation.",
            )
        required_viewports = policy.required_viewports()
        unmatched = [
            item for item in current
            if not any(vp.matches(item.get("viewport")) for vp in required_viewports)
        ]
        missing_viewports: list[str] = []
        stale_missing = False
        for vp in required_viewports:
            matched = [item for item in current if vp.matches(item.get("viewport"))]
            if matched:
                for item in matched:
                    failure = self._validate_browser_receipt(
                        item, policy, expected, allowed, expected_binding, preview_url=preview_url,
                    )
                    if failure is not None:
                        return failure
            else:
                missing_viewports.append(vp.key())
                if any(vp.matches(item.get("viewport")) for item in stale):
                    stale_missing = True
        if missing_viewports:
            for item in unmatched:
                failure = self._validate_browser_receipt(
                    item, policy, expected, allowed, expected_binding, preview_url=preview_url,
                )
                if failure is not None:
                    return failure
            if stale_missing:
                return _reason(
                    "evidence", "assertion_stale",
                    "The host-recorded browser verdict belongs to another turn of this conversation.",
                )
            if len(required_viewports) == 1:
                return _reason(
                    "evidence", "assertion_viewport",
                    "The host did not observe the required browser viewport.",
                )
            return _reason(
                "evidence", "assertion_viewport",
                f"The host did not observe all required browser viewports: missing {', '.join(missing_viewports)}.",
            )
        missing: list[str] = []
        mismatched: list[str] = []
        retained = {item.name: item for item in artifacts}
        for artifact in policy.artifacts:
            saved = retained.get(artifact.name)
            if saved is None:
                missing.append(artifact.name)
            elif saved.media_type != artifact.media_type or saved.size < artifact.min_bytes:
                mismatched.append(artifact.name)
        if missing:
            return _reason(
                "evidence", "browser_artifact_missing",
                f"The owner-required browser artifacts were not retained: {', '.join(missing)}.",
            )
        if mismatched:
            return _reason(
                "evidence", "browser_artifact_mismatch",
                f"The retained browser artifacts do not meet their media/size bound: {', '.join(mismatched)}.",
            )
        return None

    @staticmethod
    def _artifact_matches(artifact: Artifact, requirement: ResultArtifactRequirement) -> bool:
        return (
            artifact.size >= requirement.min_bytes
            and (requirement.media_type is None or artifact.media_type == requirement.media_type)
        )

    @staticmethod
    def _resolve_evidence(
        kind: str,
        acceptance: AcceptanceEvidence | None,
        session_id: str,
    ) -> tuple[ResultEvidenceReference | None, ResultReason | None]:
        if kind == "revision":
            return None, None
        if acceptance is None:
            return None, _reason(
                "evidence", f"{kind}_missing",
                f"No host acceptance provenance supports the required {kind} evidence.",
            )
        summary = acceptance.summary
        if summary is not None and summary.candidate.session_id != session_id:
            return None, _reason(
                "evidence", f"{kind}_foreign",
                f"The retained {kind} evidence belongs to another session.",
            )
        if summary is not None and not acceptance.generation_current:
            return None, _reason(
                "evidence", f"{kind}_stale",
                f"The retained {kind} evidence belongs to another goal generation.",
            )
        if kind == "source":
            subject = acceptance.subject
            if not isinstance(subject, GitSubject):
                return None, _reason(
                    "evidence", "source_missing", "No host-retained Git source candidate supports this result.",
                )
            detail: dict[str, Any] = {"project_id": subject.project_id, "origin": subject.origin, "sha": subject.sha}
            if acceptance.terms is not None:
                from .acceptance_contracts import GitAcceptancePolicy
                policy = acceptance.terms.acceptance_policy
                if isinstance(policy, GitAcceptancePolicy):
                    detail["ref"] = policy.ref
            return ResultEvidenceReference(kind="source", reference=subject.sha, detail=detail), None
        if kind == "target":
            terms = acceptance.terms
            runtime = terms.runtime_requirement if terms is not None else None
            deployment = terms.deployment if terms is not None else None
            if runtime is None and deployment is None:
                return None, _reason(
                    "evidence", "target_missing", "The owner engineering terms have no target receipt.",
                )
            subject = acceptance.subject
            if subject is None:
                return None, _reason(
                    "evidence", "target_missing",
                    "The owner target has no host-retained source candidate.",
                )
            if runtime is not None:
                if not isinstance(subject, GitSubject):
                    return None, _reason(
                        "evidence", "target_missing", "The owner target has no host-retained source candidate.",
                    )
                target, artifact, source_sha = runtime.target, runtime.artifact_id, runtime.source_sha
                candidate_sha = subject.sha
            else:
                assert deployment is not None
                if not isinstance(subject, DeploymentSubject):
                    return None, _reason(
                        "evidence", "target_missing", "The owner deployment has no host-retained candidate.",
                    )
                target, artifact, source_sha = deployment.target, deployment.artifact_digest, deployment.source_sha
                candidate_sha = subject.source_sha
            if candidate_sha != source_sha:
                return None, _reason(
                    "evidence", "target_stale",
                    "The target does not bind the host-retained source candidate.",
                )
            if not acceptance.accepted:
                return None, _reason(
                    "evidence", "target_unaccepted",
                    "Target evidence is not covered by an accepted host decision.",
                )
            detail = {"target": target, "artifact_id": artifact, "source_sha": source_sha}
            return ResultEvidenceReference(
                kind="target", reference=target, detail=detail,
            ), None
        if not acceptance.accepted:
            return None, _reason(
                "evidence", "acceptance_not_accepted",
                "No accepted host acceptance decision covers this result.",
            )
        reference, detail = acceptance.reference()
        return ResultEvidenceReference(
            kind="acceptance", reference=reference, detail=detail,
        ), None

    def _receipt(
        self,
        admission: AgentGraphAdmission,
        contract: ResultContract,
        edge_id: str,
        run_id: str,
        visit: int,
        state: ResultState,
        *,
        reasons: list[ResultReason],
        evidence: list[ResultEvidenceReference],
        predicate_result: bool | None,
        acceptance: AcceptanceEvidence | None,
    ) -> GraphResultReceipt:
        unique: dict[tuple[str, str, str], ResultReason] = {}
        for reason in reasons:
            unique[(reason.requirement, reason.code, reason.message)] = reason
        policy = {
            "manifest_digest": admission.manifest_digest,
            "revision": [admission.graph_id, admission.revision, admission.revision_digest],
            "goal": None if acceptance is None else {
                "generation": acceptance.goal.generation,
                "status": acceptance.goal.status,
                "terms": acceptance.terms.model_dump(mode="json") if acceptance.terms is not None else None,
            },
        }
        return GraphResultReceipt(
            run_id=run_id,
            visit=visit,
            terminal_edge=edge_id,
            state=state,
            contract_digest=contract_digest(contract),
            manifest_digest=admission.manifest_digest,
            policy=policy,
            policy_digest=_digest(policy),
            contract=contract,
            predicate_result=predicate_result,
            reasons=tuple(unique.values()),
            evidence=tuple({(item.kind, item.reference): item for item in evidence}.values()),
            evaluated_at=datetime.now(UTC).isoformat(),
        )


async def read_result_receipt(db: AsyncSession, database: Any, run_id: str) -> GraphResultReceipt | None:
    from .models import Event

    row = await db.scalar(select(Event).where(Event.identity == f"graph-result:{run_id}:root"))
    if row is None:
        return None
    try:
        receipt = GraphResultReceipt.model_validate_json(_decode(database.security.unseal(row.content)))
        if receipt.run_id != run_id:
            raise ValueError("The retained result receipt belongs to another run.")
        if contract_digest(receipt.contract) != receipt.contract_digest:
            raise ValueError("The retained result contract does not match its digest.")
        if _digest(receipt.policy) != receipt.policy_digest:
            raise ValueError("The retained result policy does not match its digest.")
        admission = await db.get(AgentGraphAdmission, run_id)
        if admission is not None and receipt.manifest_digest != admission.manifest_digest:
            raise ValueError("The retained result manifest does not match its admission.")
        return receipt
    except Exception as error:
        raise ValueError("The retained result receipt is unreadable.") from error


async def record_result_receipt(db: AsyncSession, database: Any, scope: Any, receipt: GraphResultReceipt) -> None:
    from .models import Event

    invocation = scope.graph.invocation_id if scope.graph is not None else None
    identity = f"graph-result:{receipt.run_id}:{invocation or 'root'}"
    previous = await db.scalar(select(Event).where(Event.identity == identity))
    content = receipt.model_dump_json()
    if previous is not None:
        if _decode(database.security.unseal(previous.content)) != content:
            raise PermissionError("The retained result contract receipt cannot be replaced.")
        return
    db.add(Event(
        session_id=scope.session_id, turn_id=scope.turn_id, kind="graph_result",
        identity=identity, content=database.security.seal(content),
    ))
    await db.flush()
