"""Engineering delivery rules for typed GitLab commits and merge requests."""

import hashlib
import json
from typing import TYPE_CHECKING, Any

from app.connectors import TOOLS
from app.integrations.gitlab import REFRESH_OPERATION
from app.integrations.youtrack import CLAIM_OPERATION, STOP_OPERATION

from ..connections import scoped_operation_name
from ..contracts import Grant, RunScope

if TYPE_CHECKING:
    from ..connector_effects import ConnectorEffect


class EngineeringDelivery:
    connections: Any

    async def _review_repair_mutation(self, scope: RunScope, grant: Grant, name: str,
                                      args: dict[str, Any], effect: ConnectorEffect | None = None) -> None:
        """Constrain a generated repair and refuse mutations from delegated children."""
        from sqlalchemy import select

        from ..connector_effects import load_evidence
        from ..delegation_models import DelegatedSession
        from ..models import Effect, Turn
        from ..target_claims import inputs_digest
        from .delivery_review_return import repair_pin
        from .youtrack_claim import confirmed_claim

        database = self.connections.database
        async with database.sessions() as db:
            turn = await db.get(Turn, scope.turn_id)
            if turn is None or turn.session_id != scope.session_id or turn.actor_id != scope.actor_id:
                raise PermissionError("The mutation turn is unavailable.")
            pin = await repair_pin(database, db, turn, verify_release=True)
            if pin is None:
                # Delegation creates a different turn and session. It must not
                # escape the repair root's restriction through inherited grants.
                session_id = scope.session_id
                seen = set()
                while True:
                    if session_id in seen:
                        raise PermissionError("The delegation ancestry is invalid.")
                    seen.add(session_id)
                    link = await db.get(DelegatedSession, session_id)
                    if link is None:
                        return
                    parent = await db.get(Turn, link.parent_turn_id)
                    if parent is None or parent.session_id != link.parent_session_id:
                        raise PermissionError("The delegation ancestry is unavailable.")
                    if await repair_pin(database, db, parent) is not None:
                        raise PermissionError("A delegated repair cannot mutate connectors.")
                    session_id = link.parent_session_id

            subject = pin.get("subject")
            if (not isinstance(subject, dict) or pin.get("repair_turn_id") != scope.turn_id
                    or any(not isinstance(pin.get(key), str) or not pin[key]
                           for key in ("grant_id", "issue_id", "issue_key", "project"))
                    or any(not isinstance(subject.get(key), str) or not subject[key]
                           for key in ("grant_id", "project_id", "source_branch", "sha"))):
                raise PermissionError("The repair admission is invalid.")
            product = grant.policy.get("product") or {}
            project = args.get("project") if product.get("account_scope") == "full" else product.get("project_id")
            if effect is not None and name in {CLAIM_OPERATION, "gitlab_create_commit"}:
                # Different calls or payloads must not buy another dispatch for the same return.
                target = hashlib.sha256(f"{turn.request_key}:{name}".encode()).hexdigest()
                effect.once_fence = (
                    f"grant:review-repair/{target}", "write", name, inputs_digest(name, args, grant_id=grant.id),
                )
            if (grant.kind == "youtrack" and grant.id == pin.get("grant_id")
                    and project == pin.get("project")
                    and args.get("project") in (None, pin.get("project"))):
                if (name == "youtrack_issue_find_or_create" and args.get("query") == pin.get("issue_key")
                        and args.get("issue_id") == pin["issue_key"] and args.get("create_if_missing") is False):
                    return
                if name in {CLAIM_OPERATION, STOP_OPERATION} and args.get("issue_id") == pin.get("issue_id"):
                    return
            if (name == REFRESH_OPERATION and grant.kind == "gitlab"
                    and grant.id == subject.get("grant_id")
                    and str(args.get("project_id")) == subject.get("project_id")
                    and args.get("iid") == subject.get("iid")
                    and args.get("mr_id") == subject.get("mr_id")
                    and args.get("source_branch") == subject.get("source_branch")
                    and args.get("target_branch") == subject.get("target_branch")):
                return
            if (name == "gitlab_create_commit" and grant.kind == "gitlab"
                    and grant.id == subject.get("grant_id")
                    and str(args.get("project_id")) == subject.get("project_id")
                    and args.get("branch") == subject.get("source_branch")
                    and args.get("start_sha") == subject.get("sha")):
                tracker = next((item for item in scope.grants
                                if item.id == pin.get("grant_id") and item.kind == "youtrack"), None)
                if tracker is not None:
                    rows = list(await db.scalars(select(Effect).where(
                        Effect.session_id == scope.session_id, Effect.turn_id == scope.turn_id,
                        Effect.actor_id == scope.actor_id, Effect.state == "confirmed",
                        Effect.tool_name == scoped_operation_name("youtrack", tracker.id, CLAIM_OPERATION),
                    ).limit(2)))
                    if len(rows) == 1:
                        evidence = load_evidence(database, rows[0])
                        claim = confirmed_claim(evidence, tracker, pin["issue_id"], pin["project"])
                        if (evidence.binding.scope.session_id == scope.session_id
                                and evidence.binding.scope.turn_id == scope.turn_id
                                and evidence.binding.scope.actor_id == scope.actor_id
                                and evidence.binding.scope.grants_key == scope.grants_key
                                and claim and claim.get("id_readable") == pin["issue_key"]
                                and claim["comment_id"] != pin.get("claim_comment_id")):
                            return
                raise PermissionError("The repair commit requires this turn's confirmed tracker claim.")
            raise PermissionError("The mutation is outside the admitted review repair.")

    def _commit_from_reservation_rows(
        self, database, rows, reservation, grant: Grant, scope: RunScope, delivery,
    ) -> dict[str, Any]:
        """Return the one confirmed commit named by a permanent reservation."""
        import re

        from app.integrations.gitlab import CreateCommit
        from cryptography.fernet import InvalidToken

        from ..connector_effects import load_evidence
        from ..target_claims import inputs_digest

        matches = []
        for row in rows:
            evidence = load_evidence(database, row)
            if evidence.binding.operation != "gitlab_create_commit":
                continue
            try:
                original = json.loads(database.security.unseal(row.arguments))
                original_request = CreateCommit.model_validate(original)
                digest = inputs_digest("gitlab_create_commit", original, grant_id=grant.id)
                reserved = json.loads(reservation.digests)
            except (InvalidToken, ValueError, TypeError):
                raise PermissionError("The delivery commit reservation is invalid.") from None
            if reserved != [{"effect": "write", "digest": digest}]:
                continue
            dispatch, ack = evidence.dispatch, evidence.acknowledgement
            if (evidence.binding.grant_id != grant.id or evidence.binding.scope.turn_id != scope.turn_id
                    or evidence.binding.scope.session_id != scope.session_id
                    or evidence.binding.scope.actor_id != scope.actor_id
                    or evidence.binding.scope.grants_key != scope.grants_key
                    or evidence.phase != "dispatch_claimed" or dispatch is None or ack is None
                    or not any(item.outcome == "confirmed" for item in evidence.observations)):
                continue
            observed = evidence.readbacks[-1] if evidence.readbacks else None
            desired = dispatch.desired
            if (not isinstance(observed, dict) or observed != ack
                    or row.fingerprint != hashlib.sha256(
                        f"{row.tool_name}:{json.dumps(original, sort_keys=True, default=str)}".encode()
                    ).hexdigest()
                    or original_request.project_id != delivery.project_id
                    or original_request.start_sha != desired.get("start_sha")
                    or dispatch.method != "POST"
                    or dispatch.path != f"/projects/{delivery.project_id}/repository/commits"
                    or dispatch.payload.get("branch") != desired.get("branch")
                    or dispatch.payload.get("start_sha") != desired.get("start_sha")
                    or dispatch.payload.get("commit_message") != original_request.commit_message
                    or dispatch.payload.get("actions") != [
                        action.model_dump(exclude_none=True) for action in original_request.actions
                    ]
                    or dispatch.payload.get("force") is not False
                    or desired.get("project_id") != delivery.project_id
                    or ack.get("project_id") != delivery.project_id
                    or ack.get("branch") != desired.get("branch")
                    or ack.get("start_sha") != desired.get("start_sha")
                    or not isinstance(ack.get("branch"), str) or not ack["branch"].startswith("taskonaut/")
                    or not isinstance(ack.get("id"), str)
                    or re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", ack["id"]) is None):
                continue
            matches.append(ack)
        if len(matches) != 1:
            raise PermissionError("The delivery reservation has no unique confirmed commit.")
        return matches[0]

    async def terminal_delivery_fence(
        self, scope: RunScope, grant: Grant, name: str, args: dict[str, Any],
    ) -> tuple[tuple[str, str, str, str] | None, dict[str, Any] | None]:
        """Check a typed delivery mutation and derive its permanent reservation."""
        from app.integrations.gitlab import Create, CreateCommit
        from cryptography.fernet import InvalidToken
        from pydantic import MISSING
        from sqlalchemy import func, select

        from ..acceptance_contracts import DeliveryAcceptancePolicy, StructuredReviewPolicy
        from ..agent_graph_artifacts import approved_gate_version
        from ..agent_graph_contracts import EvidenceGateNode
        from ..agent_graph_delivery_plan import approved_delivery_plan, approved_delivery_text
        from ..agent_graph_rework import final_gate_visit
        from ..goal_models import Goal
        from ..models import Effect, Event, Turn
        from ..target_claim_models import TargetClaim
        from ..target_claims import inputs_digest

        reads = {
            "gitlab_project", "gitlab_repository_branch", "gitlab_repository_tree",
            "gitlab_repository_commits", "gitlab_repository_file",
            "gitlab_pipelines", "gitlab_pipeline_jobs", "gitlab_job_logs",
        }
        if name not in reads | {"gitlab_create_commit", "gitlab_create_merge_request"}:
            raise PermissionError("Terminal delivery permits only its selected project operations.")
        try:
            schema = CreateCommit if name == "gitlab_create_commit" else Create if name == "gitlab_create_merge_request" else TOOLS[name][2]
            request = schema.model_validate(args)
        except ValueError:
            raise PermissionError("The terminal delivery request is not a valid typed mutation.") from None
        database = self.connections.database
        async with database.sessions.begin() as db:
            goal = await db.get(Goal, scope.session_id)
            child = await db.get(Turn, scope.turn_id)
            if (
                goal is None or child is None or child.session_id != scope.session_id
                or child.actor_id != scope.actor_id or goal.owner_id != scope.actor_id or goal.status != "active"
                or scope.goal_generation != goal.generation or scope.goal_contract != database.goals.contract(goal)
            ):
                raise PermissionError("The terminal delivery child is not the admitted goal.")
            child_event = await db.scalar(select(Event).where(
                Event.identity == f"graph-terminal-delivery-child:{child.id}",
            ))
            if (child_event is None or child_event.kind != "graph_terminal_delivery_child"
                    or (child_event.session_id, child_event.turn_id) != (child.session_id, child.id)):
                raise PermissionError("The terminal delivery child identity is unavailable.")
            try:
                child_identity = json.loads(database.security.unseal(child_event.content))
                root_id = child_identity["root_turn_id"]
            except (InvalidToken, ValueError, TypeError, KeyError):
                raise PermissionError("The terminal delivery child identity is invalid.") from None
            if (not isinstance(root_id, str)
                    or goal.source_turn_id not in {child.id, root_id}
                    or child_identity != {"root_turn_id": root_id, "child_session_id": child.session_id,
                                          "child_turn_id": child.id}):
                raise PermissionError("The terminal delivery child identity changed.")
            event = await db.scalar(select(Event).where(Event.identity == f"graph-terminal-delivery:{root_id}"))
            if event is None or event.kind != "graph_terminal_delivery" or event.turn_id != root_id:
                raise PermissionError("The terminal delivery receipt is unavailable.")
            try:
                receipt = json.loads(database.security.unseal(event.content))
                proof = receipt["proof"]
            except (InvalidToken, ValueError, TypeError, KeyError):
                raise PermissionError("The terminal delivery receipt is invalid.") from None
            admission, definition, pin = await database.graphs.lock_terminal_delivery_pin(db, root_id)
            root = await db.get(Turn, root_id)
            if (not isinstance(proof, dict) or root is None or event.session_id != root.session_id
                    or receipt.get("child_turn_id") != child.id or receipt.get("child_session_id") != child.session_id
                    or proof.get("root_turn_id") != root.id or root.actor_id != scope.actor_id):
                raise PermissionError("The terminal delivery receipt belongs to another child.")
            gate = next((node for node in definition.nodes if node.id == proof.get("gate_id")), None)
            if not isinstance(gate, EvidenceGateNode) or gate.delivery is None:
                raise PermissionError("The approved terminal delivery is unavailable.")
            delivery = gate.delivery
            visit = await final_gate_visit(db, database, definition, root.id, gate.id)
            if visit is None:
                raise PermissionError("The approved terminal gate has no current visit.")
            parent_scope = RunScope(root.session_id, root.id, root.actor_id, root.model,
                                    graph=database.graphs.pin(admission, gate, visit.ordinal))
            subject = await approved_gate_version(db, database, parent_scope, definition, gate)
            plan = None
            if definition.executor is not None:
                statement = subject.criteria.get("graph_outputs", {}).get("statement")
                if statement is None:
                    raise PermissionError("The approved delivery statement is unavailable.")
                plan = approved_delivery_plan(
                    subject.values.get(delivery.artifact_id), delivery.project_id, delivery.target_ref,
                    statement=statement,
                )
                delivery = delivery.model_copy(update={"project_id": plan.project_id, "target_ref": plan.target_branch})
            else:
                approved_delivery_text(subject.values.get(delivery.artifact_id))
                if delivery.project_id is None or delivery.target_ref is None:
                    raise PermissionError("A static delivery requires an explicit target.")
            choice = next((item for item in pin["choices"] if item.get("gate_id") == gate.id), None)
            policy = scope.goal_contract.terms.acceptance_policy if scope.goal_contract is not None else None
            if (
                choice is None or proof != {
                    "root_turn_id": root.id, "gate_id": gate.id, "version": subject.digest,
                    "artifact_id": delivery.artifact_id,
                    "artifact_digest": subject.artifact_digests.get(delivery.artifact_id),
                }
                or grant.id != delivery.grant_id or grant.revision != choice["grant_revision"]
                or grant.kind != "gitlab" or grant.read_only or request.project_id != delivery.project_id
                or not isinstance(policy, DeliveryAcceptancePolicy)
                or (policy.grant_id, policy.project_id, policy.target_branch) != (
                    delivery.grant_id, delivery.project_id, delivery.target_ref,
                )
                or policy.external_decision != delivery.external_decision or policy.pinned_candidate is not MISSING
                or policy.stand is not None or not isinstance(policy.structured_review, StructuredReviewPolicy)
            ):
                raise PermissionError("The delivery request does not match the retained approval and grant.")
            if name in reads:
                return None, None
            token = hashlib.sha256(f"{root.id}:{child.id}".encode()).hexdigest()
            commit_prefix = f"grant:terminal-delivery:{token}:commit:"
            base_prefix = commit_prefix + "base:"
            repair_prefix = commit_prefix + "repair:"
            if isinstance(request, CreateCommit):
                if plan is not None and plan.single_commit_paths is not None:
                    if request.branch is not None:
                        raise PermissionError("The approved plan permits only one commit.")
                    if {action.file_path for action in request.actions} != set(plan.single_commit_paths):
                        raise PermissionError("The single commit must contain exactly the approved files.")
                base_target = base_prefix + request.start_sha
                base_exists = await db.scalar(select(TargetClaim.target).where(
                    TargetClaim.target.startswith(base_prefix),
                ).limit(1))
                if base_exists is None:
                    if request.branch is not None:
                        raise PermissionError("The first delivery commit must create an isolated branch.")
                    if plan is not None and request.start_sha != plan.base_sha:
                        raise PermissionError("The first delivery commit must start at the approved plan SHA.")
                    commit_target = base_target
                else:
                    if request.branch is None:
                        if base_target != base_exists:
                            raise PermissionError("A delivery repair must use the confirmed delivery branch.")
                        commit_target = base_target
                    else:
                        commit_target = repair_prefix + request.start_sha
                target = commit_target
            else:
                commit_target = await db.scalar(select(TargetClaim.target).where(
                    TargetClaim.target.startswith(base_prefix),
                ).limit(1))
                if commit_target is None:
                    raise PermissionError("The delivery merge request has no base commit reservation.")
                target = f"grant:terminal-delivery:{token}:mr"
            effect = "write" if name == "gitlab_create_commit" else "publish"
            fence = (target, effect, name, inputs_digest(name, args, grant_id=grant.id))
            if isinstance(request, CreateCommit):
                if any(action.action == "delete" for action in request.actions):
                    raise PermissionError("Terminal delivery does not authorize file deletion.")
                if request.branch is not None:
                    base_target = await db.scalar(select(TargetClaim.target).where(
                        TargetClaim.target.startswith(base_prefix),
                    ).limit(1))
                    reservation = await db.get(TargetClaim, base_target) if base_target is not None else None
                    if (reservation is None or reservation.state != "remediation_held"
                            or (reservation.actor_id, reservation.session_id, reservation.turn_id)
                            != (scope.actor_id, scope.session_id, scope.turn_id)
                            or reservation.intent != "gitlab_create_commit"
                            or reservation.policy_generation != (scope.goal_generation or 0)
                            or reservation.policy_key != scope.grants_key):
                        raise PermissionError("The repair commit has no base delivery reservation.")
                    rows = list(await db.scalars(select(Effect).where(
                        Effect.session_id == scope.session_id, Effect.turn_id == scope.turn_id,
                        Effect.actor_id == scope.actor_id, Effect.state == "confirmed",
                    )))
                    base_commit = self._commit_from_reservation_rows(
                        database, rows, reservation, grant, scope, delivery,
                    )
                    if request.branch != base_commit["branch"]:
                        raise PermissionError("The repair commit targets another delivery branch.")
                    confirmed = await self._confirmed_delivery_commits(scope, grant, rows=rows)
                    chain = self._delivery_commit_chain(confirmed, base_commit)
                    if chain is None or request.start_sha != chain[-1]["id"]:
                        raise PermissionError("The repair commit must start at the last confirmed delivery head.")
                    attempts = await db.scalar(select(func.count()).select_from(TargetClaim).where(
                        TargetClaim.target.startswith(repair_prefix),
                    ))
                    if (attempts or 0) >= 2 and await db.get(TargetClaim, commit_target) is None:
                        raise PermissionError("The delivery exhausted its two CI repair attempts.")
                return fence, None
            reservation = await db.get(TargetClaim, commit_target)
            if (reservation is None or reservation.state != "remediation_held"
                    or (reservation.actor_id, reservation.session_id, reservation.turn_id)
                    != (scope.actor_id, scope.session_id, scope.turn_id)
                    or reservation.intent != "gitlab_create_commit"
                    or reservation.policy_generation != (scope.goal_generation or 0)
                    or reservation.policy_key != scope.grants_key):
                raise PermissionError("The delivery commit has no permanent dispatch reservation.")
            rows = list(await db.scalars(select(Effect).where(
                Effect.session_id == scope.session_id, Effect.turn_id == scope.turn_id,
                Effect.actor_id == scope.actor_id, Effect.state == "confirmed",
            )))
            commit = self._commit_from_reservation_rows(
                database, rows, reservation, grant, scope, delivery,
            )
            if not isinstance(request, Create):
                raise PermissionError("The merge request does not match the confirmed delivery commit.")
            if request.target_branch == delivery.target_ref:
                if request.source_branch != commit["branch"]:
                    raise PermissionError("The merge request does not match the confirmed delivery commit.")
                return fence, commit
            # Stacked MR path: layer k's target_branch must equal layer[k-1].source_branch,
            # verified strictly against confirmed gitlab_create_commit / gitlab_create_merge_request rows.
            confirmed_commits = await self._confirmed_delivery_commits(scope, grant, rows=rows)
            confirmed_mrs = self._confirmed_delivery_mrs(database, rows, grant, scope, delivery.project_id)
            stack = self._resolve_mr_stack(confirmed_mrs, confirmed_commits, delivery.target_ref, commit["branch"])
            existing_index = next(
                (
                    idx for idx, layer in enumerate(stack)
                    if layer["source_branch"] == request.source_branch
                    and layer["target_branch"] == request.target_branch
                ),
                None,
            )
            if existing_index is not None:
                layer = stack[existing_index]
                layer_commit = next(
                    (c for c in confirmed_commits if c["branch"] == layer["source_branch"]),
                    None,
                )
                if layer_commit is None:
                    raise PermissionError("The stacked merge request has no confirmed branch commit.")
                stacked_target = (
                    f"grant:terminal-delivery:{token}:mr"
                    if existing_index == 0
                    else f"grant:terminal-delivery:{token}:mr:{existing_index}"
                )
                stacked_fence = (stacked_target, effect, name, inputs_digest(name, args, grant_id=grant.id))
                return stacked_fence, layer_commit
            if not stack:
                raise PermissionError("The stacked merge request has no confirmed base merge request.")
            parent = stack[-1]
            if request.target_branch != parent["source_branch"]:
                raise PermissionError(
                    "The stacked merge request does not target the previous confirmed layer branch."
                )
            if any(layer["source_branch"] == request.source_branch for layer in stack):
                raise PermissionError("The stacked merge request duplicates an existing layer branch.")
            parent_commit_ids = {
                c["id"] for c in confirmed_commits if c["branch"] == parent["source_branch"]
            }
            layer_commits = [
                c for c in confirmed_commits
                if c["branch"] == request.source_branch and c.get("start_sha") in parent_commit_ids
            ]
            if not layer_commits:
                raise PermissionError(
                    "The stacked merge request has no confirmed commit branched from the previous layer."
                )
            layer_commit = layer_commits[-1]
            ordinal = len(stack)
            stacked_target = f"grant:terminal-delivery:{token}:mr:{ordinal}"
            stacked_fence = (stacked_target, effect, name, inputs_digest(name, args, grant_id=grant.id))
            if scope.turn_id:
                from sqlalchemy.exc import IntegrityError

                lineage_identity = f"gitlab-mr-stack:{token}:{ordinal}"
                if await db.scalar(select(Event.id).where(Event.identity == lineage_identity)) is None:
                    lineage = {
                        "token": token,
                        "ordinal": ordinal,
                        "project_id": delivery.project_id,
                        "base_target_branch": delivery.target_ref,
                        "source_branch": request.source_branch,
                        "target_branch": request.target_branch,
                        "source_sha": layer_commit["id"],
                        "parent_source_branch": parent["source_branch"],
                        "parent_mr_iid": parent["iid"],
                        "parent_mr_id": parent["id"],
                        "layers": [
                            {
                                "ordinal": idx,
                                "source_branch": item["source_branch"],
                                "target_branch": item["target_branch"],
                                "iid": item["iid"],
                                "mr_id": item["id"],
                            }
                            for idx, item in enumerate(stack)
                        ],
                    }
                    try:
                        async with db.begin_nested():
                            db.add(Event(
                                session_id=scope.session_id,
                                turn_id=scope.turn_id,
                                kind="gitlab_mr_stack",
                                identity=lineage_identity,
                                content=database.security.seal(lineage),
                            ))
                            await db.flush()
                    except IntegrityError:
                        pass
            return stacked_fence, layer_commit

    def _confirmed_delivery_mrs(
        self, database, rows, grant: Grant, scope: RunScope, project_id: str,
    ) -> list[dict[str, Any]]:
        """Validate confirmed gitlab_create_merge_request Effect rows for this delivery turn."""
        from app.integrations.gitlab import Create
        from cryptography.fernet import InvalidToken

        from ..connector_effects import load_evidence

        mrs: list[dict[str, Any]] = []
        for row in rows:
            evidence = load_evidence(database, row)
            if evidence.binding.operation != "gitlab_create_merge_request":
                continue
            if (evidence.binding.grant_id != grant.id
                    or evidence.binding.scope.session_id != scope.session_id
                    or evidence.binding.scope.turn_id != scope.turn_id
                    or evidence.binding.scope.actor_id != scope.actor_id
                    or evidence.binding.scope.grants_key != scope.grants_key):
                continue
            try:
                original = json.loads(database.security.unseal(row.arguments))
                request = Create.model_validate(original)
            except (InvalidToken, ValueError, TypeError):
                raise PermissionError("The delivery merge request evidence is invalid.") from None
            dispatch, ack = evidence.dispatch, evidence.acknowledgement
            observed = evidence.readbacks[-1] if evidence.readbacks else None
            if (
                evidence.phase != "dispatch_claimed"
                or dispatch is None
                or not isinstance(ack, dict)
                or not isinstance(observed, dict)
                or not any(item.outcome == "confirmed" for item in evidence.observations)
                or row.fingerprint != hashlib.sha256(
                    f"{row.tool_name}:{json.dumps(original, sort_keys=True, default=str)}".encode()
                ).hexdigest()
                or request.project_id != project_id
                or dispatch.method != "POST"
                or dispatch.path != f"/projects/{project_id}/merge_requests"
                or dispatch.payload.get("source_branch") != request.source_branch
                or dispatch.payload.get("target_branch") != request.target_branch
                or type(ack.get("id")) is not int
                or type(ack.get("iid")) is not int
                or ack.get("project_id") != int(project_id)
                or observed.get("id") != ack.get("id")
                or observed.get("iid") != ack.get("iid")
                or observed.get("project_id") != ack.get("project_id")
                or observed.get("source_branch") != request.source_branch
                or observed.get("target_branch") != request.target_branch
            ):
                continue
            mrs.append({
                "id": ack["id"],
                "iid": ack["iid"],
                "project_id": project_id,
                "source_branch": request.source_branch,
                "target_branch": request.target_branch,
                "source_sha": observed.get("source_sha") or dispatch.desired.get("source_sha"),
            })
        return mrs

    @staticmethod
    def _resolve_mr_stack(
        mrs: list[dict[str, Any]],
        commits: list[dict[str, Any]],
        base_target_ref: str,
        base_branch: str,
    ) -> list[dict[str, Any]]:
        """Reconstruct the ordered confirmed MR stack rooted at (base_branch -> base_target_ref)."""
        commit_branches = {c["branch"] for c in commits if isinstance(c.get("branch"), str)}
        root_candidates = [
            mr for mr in mrs
            if mr["target_branch"] == base_target_ref and mr["source_branch"] == base_branch
        ]
        if len(root_candidates) != 1:
            return []
        stack = [root_candidates[0]]
        seen_branches = {base_target_ref, base_branch}
        while True:
            parent_branch = stack[-1]["source_branch"]
            next_candidates = [
                mr for mr in mrs
                if mr["target_branch"] == parent_branch
                and mr["source_branch"] in commit_branches
                and mr["source_branch"] not in seen_branches
            ]
            if not next_candidates:
                break
            if len(next_candidates) != 1:
                raise PermissionError("Ambiguous stacked merge request lineage.")
            stack.append(next_candidates[0])
            seen_branches.add(next_candidates[0]["source_branch"])
        return stack

    async def _confirmed_delivery_commits(
        self, scope: RunScope, grant: Grant, *, rows: list | None = None,
    ) -> list[dict[str, Any]]:
        """Validate every confirmed commit in this delivery child's linear loop."""
        import re

        from app.integrations.gitlab import CreateCommit
        from cryptography.fernet import InvalidToken
        from sqlalchemy import select

        from ..acceptance_contracts import DeliveryAcceptancePolicy
        from ..connector_effects import load_evidence
        from ..models import Effect

        policy = scope.goal_contract.terms.acceptance_policy if scope.goal_contract is not None else None
        if not isinstance(policy, DeliveryAcceptancePolicy):
            raise PermissionError("The delivery commit has no accepted policy.")
        database = self.connections.database
        if rows is None:
            async with database.sessions() as db:
                rows = list(await db.scalars(select(Effect).where(
                    Effect.session_id == scope.session_id, Effect.turn_id == scope.turn_id,
                    Effect.actor_id == scope.actor_id, Effect.state == "confirmed",
                )))
        commits = []
        for row in rows:
            evidence = load_evidence(database, row)
            if evidence.binding.operation != "gitlab_create_commit":
                continue
            if (evidence.binding.grant_id != grant.id
                    or evidence.binding.scope.session_id != scope.session_id
                    or evidence.binding.scope.turn_id != scope.turn_id
                    or evidence.binding.scope.actor_id != scope.actor_id
                    or evidence.binding.scope.grants_key != scope.grants_key):
                continue
            try:
                original = json.loads(database.security.unseal(row.arguments))
                request = CreateCommit.model_validate(original)
            except (InvalidToken, ValueError, TypeError):
                raise PermissionError("The delivery commit evidence is invalid.") from None
            dispatch, ack = evidence.dispatch, evidence.acknowledgement
            observed = evidence.readbacks[-1] if evidence.readbacks else None
            desired = dispatch.desired if dispatch is not None else None
            if (
                evidence.phase != "dispatch_claimed" or dispatch is None or ack is None
                or not isinstance(observed, dict) or observed != ack
                or not any(item.outcome == "confirmed" for item in evidence.observations)
                or row.fingerprint != hashlib.sha256(
                    f"{row.tool_name}:{json.dumps(original, sort_keys=True, default=str)}".encode()
                ).hexdigest()
                or not isinstance(desired, dict)
                or request.project_id != policy.project_id
                or request.start_sha != desired.get("start_sha")
                or dispatch.method != "POST"
                or dispatch.path != f"/projects/{policy.project_id}/repository/commits"
                or dispatch.payload.get("branch") != desired.get("branch")
                # A branch-bound repair omits start_sha from the payload; the
                # connector preflight-checked the branch head and the
                # acknowledgement records that parent as start_sha.
                or dispatch.payload.get("start_sha", desired.get("start_sha")) != desired.get("start_sha")
                or dispatch.payload.get("commit_message") != request.commit_message
                or dispatch.payload.get("actions") != [
                    action.model_dump(exclude_none=True) for action in request.actions
                ]
                or dispatch.payload.get("force") is not False
                or desired.get("project_id") != policy.project_id
                or ack.get("project_id") != policy.project_id
                or ack.get("branch") != desired.get("branch")
                or ack.get("start_sha") != desired.get("start_sha")
                or not isinstance(ack.get("branch"), str) or not ack["branch"].startswith("taskonaut/")
                or not isinstance(ack.get("id"), str)
                or re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", ack["id"]) is None
            ):
                continue
            commits.append(ack)
        return commits

    @staticmethod
    def _delivery_commit_chain(
        commits: list[dict[str, Any]], base: dict[str, Any],
    ) -> list[dict[str, Any]] | None:
        """Return the one linear chain rooted at the base commit, or None."""
        by_id = {commit["id"]: commit for commit in commits}
        if len(by_id) != len(commits) or base.get("id") not in by_id:
            return None
        if any(commit.get("branch") != base.get("branch") for commit in commits):
            return None
        children: dict[str, list[dict[str, Any]]] = {}
        roots = []
        for commit in commits:
            parent = commit.get("start_sha")
            if isinstance(parent, str) and parent in by_id:
                children.setdefault(parent, []).append(commit)
            else:
                roots.append(commit)
        if len(roots) != 1 or roots[0].get("id") != base.get("id"):
            return None
        chain = [base]
        seen = {base["id"]}
        while True:
            following = children.get(chain[-1]["id"], [])
            if not following:
                break
            if len(following) != 1 or following[0]["id"] in seen:
                return None
            chain.append(following[0])
            seen.add(following[0]["id"])
        return chain if len(chain) == len(commits) else None

    async def terminal_delivery_candidate(
        self, scope: RunScope, grant: Grant, iid: int, sha: str,
    ) -> dict[str, Any]:
        """Resolve only this child's confirmed, permanently reserved new MR."""
        from cryptography.fernet import InvalidToken
        from sqlalchemy import select

        from ..connector_effects import load_evidence
        from ..models import Effect
        from ..target_claim_models import TargetClaim

        database = self.connections.database
        async with database.sessions() as db:
            rows = list(await db.scalars(select(Effect).where(
                Effect.session_id == scope.session_id, Effect.turn_id == scope.turn_id,
                Effect.actor_id == scope.actor_id, Effect.state == "confirmed",
            )))
            candidates = []
            for row in rows:
                evidence = load_evidence(database, row)
                if evidence.binding.operation != "gitlab_create_merge_request":
                    continue
                try:
                    args = json.loads(database.security.unseal(row.arguments))
                except (InvalidToken, ValueError):
                    raise PermissionError("The delivery MR effect is invalid.") from None
                candidates.append((row.id, row.fingerprint, row.tool_name, args, evidence))
        commits = await self._confirmed_delivery_commits(scope, grant)
        commit_ids = {commit["id"] for commit in commits}
        matches = []
        for effect_id, fingerprint, tool_name, args, evidence in candidates:
            fence, commit = await self.terminal_delivery_fence(scope, grant, "gitlab_create_merge_request", args)
            if fence is None or commit is None:
                continue
            async with database.sessions() as db:
                reservation = await db.get(TargetClaim, fence[0])
                if (reservation is None or reservation.state != "remediation_held"
                        or (reservation.actor_id, reservation.session_id, reservation.turn_id)
                        != (scope.actor_id, scope.session_id, scope.turn_id)
                        or reservation.intent != fence[2]
                        or reservation.policy_generation != (scope.goal_generation or 0)
                        or reservation.policy_key != scope.grants_key):
                    continue
                try:
                    if json.loads(reservation.digests) != [{"effect": fence[1], "digest": fence[3]}]:
                        continue
                except ValueError:
                    continue
            dispatch, ack = evidence.dispatch, evidence.acknowledgement
            observed = evidence.readbacks[-1] if evidence.readbacks else None
            if (
                evidence.binding.grant_id != grant.id
                or evidence.binding.scope.session_id != scope.session_id
                or evidence.binding.scope.turn_id != scope.turn_id
                or evidence.binding.scope.actor_id != scope.actor_id
                or evidence.phase != "dispatch_claimed" or dispatch is None or not isinstance(ack, dict)
                or not isinstance(observed, dict) or not any(item.outcome == "confirmed" for item in evidence.observations)
                or fingerprint != hashlib.sha256(
                    f"{tool_name}:{json.dumps(args, sort_keys=True, default=str)}".encode()
                ).hexdigest()
                or dispatch.method != "POST" or dispatch.path != f"/projects/{args['project_id']}/merge_requests"
                or dispatch.desired.get("source_sha") not in commit_ids
                or dispatch.payload.get("source_branch") != commit["branch"]
                or dispatch.payload.get("target_branch") != args["target_branch"]
                or ack.get("iid") != iid or type(ack.get("id")) is not int
                or ack.get("project_id") != int(args["project_id"])
                or observed.get("iid") != iid or observed.get("id") != ack.get("id")
                or observed.get("project_id") != ack.get("project_id")
                or observed.get("source_branch") != commit["branch"]
                or observed.get("target_branch") != args["target_branch"]
                    or observed.get("source_sha") != dispatch.desired.get("source_sha")
            ):
                continue
            chain = self._delivery_commit_chain(commits, commit)
            if chain is None or chain[-1].get("id") != sha:
                continue
            matches.append({
                "effect_id": effect_id, "project_id": args["project_id"], "iid": iid,
                "mr_id": ack["id"], "source_branch": commit["branch"],
                "target_branch": args["target_branch"], "sha": sha, "base_sha": commit["start_sha"],
            })
        if len(matches) != 1:
            raise PermissionError("The candidate is not this delivery's confirmed new merge request and head.")
        return matches[0]
