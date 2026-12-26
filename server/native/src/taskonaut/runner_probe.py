"""Read prepared-runner availability from the worker before graph admission.

The probe calls the private in-cluster worker Service over plain HTTP. The
request carries a short-lived signed proof and never leaves the cluster network.
"""

import asyncio
import hashlib
from typing import TYPE_CHECKING, Annotated, Any

import httpx
from fastapi import APIRouter, HTTPException, Request
from itsdangerous import BadData, URLSafeTimedSerializer
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pydantic_ai.workspaces import WorkspaceRef

from .contracts import WORKSPACE_REF
from .runner_capacity import RunnerCapacity
from .runner_contracts import RunnerAdmission, RunnerMode, RunnerScope

if TYPE_CHECKING:
    from .database import Database
    from .product_config import Role

RUNNER_PROBE_UNAUTHORIZED = "The runner availability request is not authorized."

RUNNER_PROBE_PATH = "/_taskonaut/runner-capability"
MAX_PROOF_BYTES = 8192
PROBE_AGE_SECONDS = 10


class RunnerProbeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    installation: Annotated[str, Field(min_length=1, max_length=256)]
    session_id: Annotated[str, Field(min_length=1, max_length=64)]
    scope: RunnerScope
    modes: tuple[RunnerMode, ...] = Field(min_length=1, max_length=2)
    required: bool
    workspace: WorkspaceRef | None
    workspace_scope: Annotated[str, Field(max_length=1024)] | None


class RunnerProbeResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    proof_sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    admission: RunnerAdmission


def _signer(secret: str) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(secret, salt="taskonaut-worker-runner-probe-v1")


def _unavailable(modes: tuple[RunnerMode, ...], required: bool, detail: str) -> RunnerAdmission:
    return RunnerAdmission(
        required=required, admissible=False, modes=modes, reason="runner_unavailable", detail=detail,
    )


class RemoteRunnerProbe:
    def __init__(
        self, installation: str, secret: str, *, transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.installation = installation
        self.signer = _signer(secret)
        self.transport = transport

    async def capability(
        self, session_id: str, scope: RunnerScope, *, modes: tuple[RunnerMode, ...], required: bool,
        workspace: dict[str, Any] | None, workspace_scope: str | None,
    ) -> RunnerAdmission:
        try:
            request = RunnerProbeRequest(
                installation=self.installation, session_id=session_id, scope=scope, modes=modes, required=required,
                workspace=WORKSPACE_REF.validate_python(workspace) if workspace is not None else None,
                workspace_scope=workspace_scope,
            )
        except ValidationError:
            return _unavailable(modes, required, "The runner scope or saved reference is invalid.")
        proof = self.signer.dumps(request.model_dump(mode="json"))
        if len(proof) > MAX_PROOF_BYTES:
            return _unavailable(modes, required, "The admitted runner scope exceeds the worker probe limit.")
        try:
            async with (
                asyncio.timeout(2),
                httpx.AsyncClient(
                    timeout=2, follow_redirects=False, trust_env=False, transport=self.transport,
                ) as client,
            ):
                response = await client.post(
                    # Private Kubernetes Service; signed proof never leaves the cluster.
                    f"http://worker:8787{RUNNER_PROBE_PATH}",  # NOSONAR: private in-cluster Service
                    headers={"Authorization": f"Bearer {proof}"},
                )
        except (httpx.RequestError, TimeoutError):
            return _unavailable(modes, required, "The worker could not report runner availability.")
        if response.status_code in {401, 403}:
            return _unavailable(modes, required, "The worker did not accept the runner availability request.")
        if not response.is_success:
            return _unavailable(modes, required, "The worker could not report runner availability.")
        try:
            reply = RunnerProbeResponse.model_validate_json(response.content)
        except ValidationError:
            raise HTTPException(503, "The worker returned an invalid runner availability result.") from None
        result = reply.admission
        if (
            reply.proof_sha256 != hashlib.sha256(proof.encode()).hexdigest()
            or result.required != required or result.modes != modes
            or (result.admissible and result.identity is None)
        ):
            raise HTTPException(503, "The worker returned a runner result for a different request.")
        return result


def remote_probe_for_role(
    role: Role, installation: str, secret: str, *, transport: httpx.AsyncBaseTransport | None = None,
) -> RemoteRunnerProbe | None:
    if role in {"api", "coordinator"}:
        return RemoteRunnerProbe(installation, secret, transport=transport)
    return None


def runner_probe_routes(database: Database, installation: str, secret: str) -> APIRouter:
    router = APIRouter(include_in_schema=False)
    signer = _signer(secret)

    @router.post(RUNNER_PROBE_PATH)
    async def runner_capability(request: Request) -> RunnerProbeResponse:
        scheme, _, proof = request.headers.get("authorization", "").partition(" ")
        if not installation or scheme != "Bearer" or not proof or len(proof) > MAX_PROOF_BYTES:
            raise HTTPException(403, RUNNER_PROBE_UNAUTHORIZED)
        try:
            probe = RunnerProbeRequest.model_validate(signer.loads(proof, max_age=PROBE_AGE_SECONDS))
        except (BadData, ValidationError):
            raise HTTPException(403, RUNNER_PROBE_UNAUTHORIZED) from None
        if probe.installation != installation or tuple(sorted(set(probe.modes))) != probe.modes:
            raise HTTPException(403, RUNNER_PROBE_UNAUTHORIZED)
        # The issuing role holds the actor/scope admission transaction. Here
        # only inspect availability; the new turn does not exist in this
        # snapshot and this reply is not authority to reserve or execute.
        async with database.sessions() as db:
            admission = await RunnerCapacity(database).capability(
                db, probe.session_id, probe.scope, modes=probe.modes, required=probe.required,
                workspace=WORKSPACE_REF.dump_python(probe.workspace, mode="json") if probe.workspace is not None else None,
                workspace_scope=probe.workspace_scope,
            )
        return RunnerProbeResponse(proof_sha256=hashlib.sha256(proof.encode()).hexdigest(), admission=admission)

    return router
