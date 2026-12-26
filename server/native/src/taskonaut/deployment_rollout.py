"""Bounded, read-only observations of one Deployment and its selected pods."""

import re
from datetime import UTC, datetime
from typing import Any, Never

from app.infrastructure_connections import is_kubernetes_container, is_kubernetes_name
from app.kubernetes_operations import TOOLS
from pydantic import Field, StrictInt, StrictStr

from .acceptance_contracts import AcceptanceValue, DeploymentSubject, Digest, Identifier
from .acceptance_models import AcceptanceDispatch
from .connection_policy import ConnectionPolicy
from .deployment_artifact import require_current_review, require_review_artifact
from .goal_models import Goal
from .integrations.youtrack_delivery import (
    confirmed_direct_source_review_settlement,
    review_completion_source,
)
from .models import Turn
from .runtime_operator import parse_runtime_evidence

_DIGEST = re.compile(r"[a-z0-9.-]+(?::[0-9]+)?(?:/[a-z0-9._-]+)+@sha256:[0-9a-f]{64}\Z")
_LABEL_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,61}[A-Za-z0-9])?\Z")
_LABEL_VALUE = re.compile(r"(?:[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,61}[A-Za-z0-9])?)?\Z")
_DNS = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")


class RolloutImageMismatch(ValueError):
    """A selected ready container reports a different immutable image."""


def _fail() -> Never:
    raise ValueError("Rollout observation could not be established.")


def _selector(value: Any) -> str:
    if not isinstance(value, dict) or set(value) - {"matchLabels", "matchExpressions"}:
        _fail()
    if value.get("matchExpressions") not in (None, []):
        _fail()
    labels = value.get("matchLabels")
    if not isinstance(labels, dict) or not labels:
        _fail()
    for key, label in labels.items():
        if not isinstance(key, str) or not isinstance(label, str):
            _fail()
        parts = key.split("/")
        if (len(parts) > 2 or not _LABEL_NAME.fullmatch(parts[-1])
                or (len(parts) == 2 and (len(parts[0]) > 253 or not all(
                    _DNS.fullmatch(part) for part in parts[0].split("."))))
                or not _LABEL_VALUE.fullmatch(label)):
            _fail()
    selector = ",".join(f"{key}={labels[key]}" for key in sorted(labels))
    if len(selector) > 512:
        _fail()
    return selector


def _deployment(result: Any, namespace: str, name: str) -> tuple[str, int, int, str, str]:
    if (not isinstance(result, dict) or result.get("namespace") != namespace or result.get("kind") != "deployment"
            or result.get("name") != name or result.get("status_code") != 200):
        _fail()
    obj = result.get("object")
    if not isinstance(obj, dict) or obj.get("apiVersion") != "apps/v1" or obj.get("kind") != "Deployment":
        _fail()
    metadata, spec, status = obj.get("metadata"), obj.get("spec"), obj.get("status")
    if not all(isinstance(part, dict) for part in (metadata, spec, status)):
        _fail()
    uid, generation, rv = metadata.get("uid"), metadata.get("generation"), metadata.get("resourceVersion")
    if (metadata.get("namespace") != namespace or metadata.get("name") != name
            or metadata.get("deletionTimestamp") is not None or not isinstance(uid, str) or not uid
            or type(generation) is not int or generation <= 0 or not isinstance(rv, str) or not rv.isdigit()
            or result.get("resource_version") != rv or spec.get("paused", False) is not False):
        _fail()
    replicas = spec.get("replicas", 1)
    if (type(replicas) is not int or replicas <= 0 or type(status.get("observedGeneration")) is not int
            or status["observedGeneration"] != generation
            or any(type(status.get(key)) is not int or status[key] != replicas
                   for key in ("replicas", "updatedReplicas", "readyReplicas", "availableReplicas"))
            or type(status.get("unavailableReplicas", 0)) is not int or status.get("unavailableReplicas", 0) != 0):
        _fail()
    return uid, generation, replicas, _selector(spec.get("selector")), rv


async def observe_rollout(read, *, namespace: str, deployment: str, container: str, digest_ref: str) -> dict:
    if (not isinstance(namespace, str) or not is_kubernetes_name(namespace)
            or not isinstance(deployment, str) or not is_kubernetes_name(deployment)
            or not isinstance(container, str) or not is_kubernetes_container(container)
            or not isinstance(digest_ref, str) or not _DIGEST.fullmatch(digest_ref)):
        _fail()
    target = {"namespace": namespace, "kind": "deployment", "name": deployment}
    first = _deployment(await read("kubernetes_get", target), namespace, deployment)
    uid, generation, replicas, selector, _ = first
    expected_labels = dict(pair.split("=", 1) for pair in selector.split(","))
    result = await read("kubernetes_list", {"namespace": namespace, "kind": "pod", "label_selector": selector,
                                           "pod_status": {"container": container}})
    if (not isinstance(result, dict) or result.get("namespace") != namespace or result.get("kind") != "pod"
            or result.get("status_code") != 200 or result.get("projection") != "pod_status"
            or result.get("complete") is not True or not isinstance(result.get("resource_version"), str)
            or not result["resource_version"].isdigit() or not isinstance(result.get("items"), list)
            or type(result.get("count")) is not int or result["count"] != replicas or len(result["items"]) != replicas):
        _fail()
    pods = []
    for pod in result["items"]:
        if not isinstance(pod, dict):
            _fail()
        name = pod.get("name")
        statuses = pod.get("containers")
        if (not isinstance(name, str) or not is_kubernetes_name(name) or name in pods
                or pod.get("selector_labels") != expected_labels
                or pod.get("ready") is not True or pod.get("terminating") is not False
                or pod.get("phase") != "Running" or not isinstance(statuses, list) or len(statuses) != 1
                or not isinstance(statuses[0], dict) or statuses[0].get("name") != container
                or statuses[0].get("ready") is not True):
            _fail()
        image_id = statuses[0].get("image_id")
        if not isinstance(image_id, str):
            _fail()
        image_id = image_id.removeprefix("docker-pullable://")
        if not _DIGEST.fullmatch(image_id):
            _fail()
        if image_id != digest_ref:
            raise RolloutImageMismatch("Rollout image differs from the producer image.")
        pods.append(name)
    if _deployment(await read("kubernetes_get", target), namespace, deployment) != first:
        _fail()
    return {"namespace": namespace, "deployment": deployment, "deployment_uid": uid,
            "generation": generation, "container": container, "digest_ref": digest_ref, "pods": sorted(pods)}


class RolloutTarget(AcceptanceValue):
    session_id: Identifier
    submission_id: Digest
    runtime_submission_id: Digest | None = None
    manifest_digest: Digest
    artifact_digest: Digest
    grant_id: Identifier
    grant_revision: int = Field(strict=True, gt=0)
    namespace: Identifier
    deployment: Identifier
    container: Identifier
    commit_path: tuple[StrictStr | StrictInt, ...] = Field(min_length=1, max_length=16)
    image_path: tuple[StrictStr | StrictInt, ...] = Field(min_length=1, max_length=16)


def _field(value: Any, path: tuple[str | int, ...]) -> str:
    for key in path:
        if not ((isinstance(value, dict) and isinstance(key, str) and key in value)
                or (isinstance(value, list) and type(key) is int and 0 <= key < len(value))):
            _fail()
        value = value[key]
    if not isinstance(value, str):
        _fail()
    return value


async def _pending_review(service, db, target):
    database = service.database
    row, value = await database.acceptance.load(db, target.runtime_submission_id)
    if row.id != target.runtime_submission_id or row.session_id != target.session_id:
        raise PermissionError("The runtime submission does not belong to this session.")
    goal = await database.acceptance.check(db, row, value)
    actor = await database.goals.saved_actor(db, goal)
    session = await database.allowed_session(db, target.session_id, actor, metadata_only=True)
    contract = value.scope.goal_contract
    terms = contract.terms if contract else None
    subject = value.candidate.subject
    if (session.owner_id != actor.id or session.visibility != "private" or session.surface != "web"
            or session.deleted or session.archived or value.scope.actor_id != actor.id
            or value.scope.session_id != target.session_id or value.scope.visibility != "private"
            or value.scope.surface != "web" or contract is None
            or contract.session_id != target.session_id or contract.generation != row.generation
            or value.scope.goal_generation != row.generation
            or value.candidate.generation != row.generation or value.candidate.session_id != target.session_id
            or value.candidate.phase != "runtime" or terms.acceptance_phase != "runtime"
            or not isinstance(subject, DeploymentSubject)
            or terms.review_completion is None or terms.review_completion.submission_id != target.submission_id
            or terms.deployment is None or terms.expired(datetime.now(UTC))
            or (subject.target, subject.source_sha, subject.manifest_digest, subject.artifact_digest) != (
                terms.deployment.target, terms.deployment.source_sha,
                target.manifest_digest, target.artifact_digest)
            or (terms.deployment.manifest_digest, terms.deployment.artifact_digest) != (
                target.manifest_digest, target.artifact_digest)):
        raise PermissionError("The pending deployment review does not match the requested source and artifact.")
    dispatch = await db.get(AcceptanceDispatch, row.id, populate_existing=True)
    if (dispatch is None or dispatch.state not in {"pending", "reviewing"}
            or not dispatch.reviewer_session_id or not dispatch.reviewer_turn_id
            or any(item.session_id == dispatch.reviewer_session_id
                   or item.principal_id == f"agent:{dispatch.reviewer_session_id}" for item in value.implementers)):
        raise PermissionError("The pending independent review assignment is unavailable.")
    reviewer = await db.get(Turn, dispatch.reviewer_turn_id, populate_existing=True)
    if (reviewer is None or reviewer.session_id != dispatch.reviewer_session_id
            or reviewer.status not in {"queued", "starting", "running", "waiting", "saving",
                                       "steering", "signal_sent", "accepted"}):
        raise PermissionError("The pending independent review assignment changed.")
    await database.acceptance.check_review_consistency(db, row.id, dispatch.reviewer_turn_id)
    source, artifact, raw = await review_completion_source(
        database, db, target.session_id, actor, terms, value.scope.grants, row.generation,
    )
    grants = [g for g in source.value.scope.grants if g.id == target.grant_id]
    runtime_grants = [g for g in value.scope.grants if g.id == target.grant_id]
    if (len(grants) != 1 or runtime_grants != grants or f"grant:{target.grant_id}" not in terms.allowed_targets
            or "read" not in terms.allowed_effects):
        raise PermissionError("The runtime goal lacks the original read-only grant authority.")
    pins = (row.id, row.generation, dispatch.state, dispatch.reviewer_session_id, dispatch.reviewer_turn_id)
    return actor, source, grants[0], artifact, raw, pins


async def inspect_rollout(service, target: RolloutTarget) -> dict:
    """Observe rollout identity before a runtime goal or during its assigned review."""
    database = service.database
    connections = database.product_connections
    if connections is None:
        raise PermissionError("The deployment connection is unavailable.")
    async with database.sessions() as db:
        if target.runtime_submission_id is not None:
            actor, source, grant, artifact, raw, pins = await _pending_review(service, db, target)
        else:
            goal = await db.get(Goal, target.session_id)
            if goal is None or goal.status != "complete":
                raise PermissionError("The source review is unavailable.")
            actor = await database.goals.saved_actor(db, goal)
            source = await confirmed_direct_source_review_settlement(
                database, db, target.session_id, target.submission_id, actor,
            )
            await require_current_review(database, db, source)
            artifact, raw = await require_review_artifact(service, db, source, target)
            matches = [g for g in source.value.scope.grants if g.id == target.grant_id]
            if len(matches) != 1:
                raise PermissionError("The target must select exactly one source review grant.")
            grant = matches[0]
            pins = None
        if grant.kind != "kubernetes" or not grant.read_only or grant.revision != target.grant_revision:
            raise PermissionError("The source review lacks this read-only Kubernetes grant.")
        policy = ConnectionPolicy.model_validate(grant.policy)
        operations = ("kubernetes_get", "kubernetes_list")
        if not all(policy.permits_connector(TOOLS[op], kind=grant.kind, read_only=True) for op in operations):
            raise PermissionError("The Kubernetes grant does not permit rollout inspection.")
    document = parse_runtime_evidence(raw)
    if _field(document, target.commit_path) != artifact.source_sha:
        raise PermissionError("The release document identifies a different source commit.")
    digest_ref = _field(document, target.image_path)

    async def authorize():
        async with database.sessions() as db:
            if pins is None:
                await require_current_review(database, db, source)
            else:
                current_actor, _, current_grant, current_artifact, current_raw, current_pins = (
                    await _pending_review(service, db, target)
                )
                if (current_pins != pins or current_actor.id != actor.id or current_grant != grant
                        or current_artifact != artifact or current_raw != raw):
                    raise PermissionError("The pending review authority changed.")
            if await database.resolve_grants(db, actor.id, [grant.id]) != [grant]:
                raise PermissionError("The live Kubernetes grant changed.")

    instance = await connections.instance_id_for_grant(grant)
    credentials = await connections.credentials_for_grant(grant, authorize=authorize)

    async def inspect(bound):
        async def selected_credentials(requested):
            if requested != instance:
                raise PermissionError("The Kubernetes connection changed.")
            return credentials

        bound.credentials = selected_credentials

        async def read(operation, arguments):
            if operation not in operations:
                raise PermissionError("Only rollout reads are permitted.")
            return await bound.kubernetes.call(operation, arguments, instance_id=instance)

        return await observe_rollout(read, namespace=target.namespace, deployment=target.deployment,
                                     container=target.container, digest_ref=digest_ref)

    started = datetime.now(UTC)
    observed = await connections.execution.call(inspect, authorize=authorize, recheck=True)
    await authorize()
    return {"submission_id": target.submission_id, "manifest_digest": target.manifest_digest,
            "source_sha": artifact.source_sha, "job_id": artifact.job_id, "pipeline_id": artifact.pipeline_id,
            "grant_id": grant.id, "grant_revision": grant.revision, "rollout": observed,
            **({"runtime_submission_id": pins[0], "goal_generation": pins[1],
                "reviewer_session_id": pins[3], "reviewer_turn_id": pins[4]} if pins else {}),
            "started_at": started.isoformat(), "finished_at": datetime.now(UTC).isoformat()}
