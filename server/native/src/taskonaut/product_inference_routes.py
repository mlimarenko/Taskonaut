"""Authenticated native model broker; Pydantic retains execution and streaming.

Existing deployment routing sends /broker/* to the broker role. Workers use
settings.public_url, exactly as the source runner does. The signed envelope is
bound to one materialized SDK request, original scope, and Temporal activity.
It is not a user login, run token, or permission to replay a paid request.
"""

import asyncio
import hashlib
import json
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import httpx2
from fastapi import APIRouter, HTTPException, Request
from itsdangerous import BadSignature, URLSafeTimedSerializer
from pydantic import ValidationError
from starlette.responses import Response, StreamingResponse

from .contracts import RUN_SCOPE, RunScope
from .inference_usage import INFERENCE_ACTIVITY, InferenceActivity
from .models import now
from .product_inference import (
    DENIAL_REASON_CODES,
    InferenceAdmissionError,
    denial_reason,
    drain,
    transported_denial_basis,
)
from .structured_logging import log_event
from .telemetry import PROPAGATOR, attached

if TYPE_CHECKING:
    from .inference_usage import UsageCapture
    from .product_inference import ProductInferenceService

MAX_ENVELOPE_BYTES = 64 * 1024
ROUTES = {"responses", "responses/compact", "chat/completions", "decisions"}
DENIED_HEADER = "x-taskonaut-inference-denied"
BASIS_HEADER = "x-taskonaut-inference-basis"


def _denied(
    error: Exception | None = None,
    status_code: int = 409,
    *,
    reason: str | None = None,
) -> Response:
    basis = transported_denial_basis(getattr(error, "basis", "other"))
    resolved_reason = reason if reason in DENIAL_REASON_CODES else denial_reason(error)
    log_event(
        "inference.denied", "Model request declined before dispatch", deduplicate=False,
        status=status_code, outcome=basis, reason=resolved_reason,
    )
    return Response(
        status_code=status_code,
        headers={DENIED_HEADER: "1", BASIS_HEADER: basis},
    )


def _signer(service: ProductInferenceService) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(service.settings.session_secret, salt="taskonaut-native-inference-v1")


def broker_request(
    service: ProductInferenceService, request: httpx2.Request, capture: UsageCapture,
) -> httpx2.Request:
    activity = capture.activity
    if activity.logical_identity is None or activity.scope.product_grant is None:
        raise InferenceAdmissionError("Native broker requests require original product activity authority.")
    content = request.content
    selected = service.model_route(activity.scope)
    base = service.settings.litellm_api_base
    prefix = httpx2.URL(base).path.rstrip("/") + "/"
    route = request.url.path.removeprefix(prefix)
    if route not in ROUTES:
        raise InferenceAdmissionError("The native model route is not supported.")
    # The broker never needs connector credentials to check inference authority.
    scope = replace(activity.scope, grants=[replace(grant, credential="") for grant in activity.scope.grants])
    envelope = _signer(service).dumps({
        "v": 1, "scope": RUN_SCOPE.dump_python(scope, mode="json"), "activity": activity.identity,
        "logical": activity.logical_identity, "ordinal": activity.requests,
        "foreground": activity.foreground,
        "body": hashlib.sha256(content).hexdigest(), "route": route,
        "model_route": selected.authority_identity,
        "acceptance_policy_digest": capture.acceptance_policy_digest,
        "budget_digest": capture.budget_digest,
    })
    if len(envelope) > MAX_ENVELOPE_BYTES:
        raise InferenceAdmissionError("The native inference authority envelope exceeds its bound.")
    headers = {
        "Authorization": "Bearer " + envelope, "Content-Type": "application/json",
        "Accept": request.headers.get("accept", "application/json"),
        "Accept-Encoding": "identity",
    }
    PROPAGATOR.inject(headers)
    if service.settings.cloudflare_access_client_id:
        headers.update({
            "CF-Access-Client-Id": service.settings.cloudflare_access_client_id,
            "CF-Access-Client-Secret": service.settings.cloudflare_access_client_secret,
        })
    return httpx2.Request(
        "POST", service.settings.public_url.rstrip("/") + "/broker/native/v1/" + route,
        content=content,
        headers=headers,
        extensions=request.extensions,
    )


def _verify(
    service: ProductInferenceService, authorization: str, route: str, content: bytes | None,
) -> tuple[RunScope, str, str, int, bool, str | None, str | None]:
    token = authorization.removeprefix("Bearer ")
    if not authorization.startswith("Bearer ") or len(token) > MAX_ENVELOPE_BYTES:
        raise InferenceAdmissionError("A valid native broker authority envelope is required.")
    try:
        value: Any = _signer(service).loads(token, max_age=300)
        if (
            not isinstance(value, dict) or value.get("v") != 1 or value.get("route") != route
            or not isinstance(value.get("body"), str) or len(value["body"]) != 64
            or (content is not None and value["body"] != hashlib.sha256(content).hexdigest())
            or type(value.get("ordinal")) is not int or not 1 <= value["ordinal"] <= 100
            or type(value.get("foreground", False)) is not bool
            or any(not isinstance(value.get(name), str) or not 1 <= len(value[name]) <= 2000
                   for name in ("activity", "logical"))
        ):
            raise ValueError
        scope = RUN_SCOPE.validate_python(value["scope"])
        policy = service.database.settings.inference_acceptance
        if ("acceptance_policy_digest" not in value or
            value["acceptance_policy_digest"] != (policy.policy_digest if policy is not None else None)):
            raise ValueError
        budget = service.database.settings.inference_budget
        if ("budget_digest" not in value or
            value["budget_digest"] != (budget.digest if budget is not None else None)):
            raise ValueError
        if value.get("model_route") != json.loads(json.dumps(service.model_route(scope).authority_identity)):
            raise ValueError
        if scope.product_grant is None or any(grant.credential for grant in scope.grants):
            raise ValueError
        return (
            scope, value["activity"], value["logical"], value["ordinal"], value.get("foreground", False),
            value["acceptance_policy_digest"], value["budget_digest"],
        )
    except (BadSignature, ValidationError, ValueError, TypeError, KeyError):
        raise InferenceAdmissionError("The native broker authority envelope is invalid or expired.") from None


def product_inference_routes(service: ProductInferenceService) -> APIRouter:
    router = APIRouter()

    @router.post("/broker/native/v1/{route:path}")
    async def infer(request: Request, route: str) -> Response:
        received_at = getattr(request.state, "taskonaut_received_at", None) or now()
        if route not in ROUTES:
            raise HTTPException(404, "Unknown native inference route.")
        if service.remote:
            raise HTTPException(503, "This process does not own native broker dispatch.")
        authorization = request.headers.get("authorization", "")
        try:
            _verify(service, authorization, route, None)
        except InferenceAdmissionError as error:
            return _denied(error, 403)
        content = bytearray()
        async for chunk in request.stream():
            content.extend(chunk)
        try:
            scope, identity, logical, ordinal, foreground, policy_digest, budget_digest = _verify(
                service, authorization, route, bytes(content),
            )
            await service.database.authorize_scope(scope)
        except InferenceAdmissionError as error:
            return _denied(error, 403)
        except (PermissionError, HTTPException):
            return _denied(None, 403, reason="scope_unauthorized")
        activity = InferenceActivity(
            service.database, scope, identity, requests=ordinal - 1, logical_identity=logical,
            foreground=foreground, broker_received_at=received_at,
            acceptance_policy_digest=policy_digest, acceptance_policy_verified=True,
            budget_digest=budget_digest, budget_verified=True,
        )
        # Correlation is accepted only after the independent signed authority
        # and live scope checks. It is never admission or a deduplication key.
        correlation = PROPAGATOR.extract(request.headers)
        try:
            client = service.upstream_client()
        except InferenceAdmissionError as error:
            return _denied(error, 409)
        token = INFERENCE_ACTIVITY.set(activity)
        try:
            with attached(correlation):
                upstream = await client.send(
                    service.upstream_request(client, route, bytes(content), activity.scope), stream=True,
                )
        except asyncio.CancelledError:
            await drain(asyncio.create_task(client.aclose()))
            raise
        except Exception:  # noqa: BLE001 - upstream errors can contain credentials; fixed safe response only
            await client.aclose()
            if activity.admission_error is not None:
                return _denied(activity.admission_error, 409)
            return Response(status_code=502)
        finally:
            INFERENCE_ACTIVITY.reset(token)

        started = False

        async def stream():
            nonlocal started
            deadline = asyncio.get_running_loop().time() + service.database.settings.model_timeout_seconds
            pending = None
            iterator = upstream.aiter_raw()
            exhausted = False
            capture = activity.latest
            included = capture is not None and capture.included and capture.streaming
            started = True
            try:
                # The client read timeout is per socket read. A provider that
                # sends keep-alive chunks can hold a response open forever, so
                # the whole forwarded body also has one hard wall-clock bound.
                async with asyncio.timeout_at(deadline):
                    while True:
                        with attached(correlation):
                            try:
                                if included:
                                    pending = asyncio.create_task(anext(iterator))
                                    chunk = await asyncio.shield(pending)
                                    pending = None
                                else:
                                    chunk = await anext(iterator)
                            except StopAsyncIteration:
                                pending = None
                                exhausted = True
                                break
                        yield chunk
            finally:
                async def close():
                    try:
                        capture = activity.latest
                        can_complete = (
                            not exhausted and included and capture is not None
                            and capture.included_completed and capture.responses_completed
                            and not capture.responses_invalid and not capture.disabled
                            and capture.values.get("coverage_error") is None
                            and asyncio.get_running_loop().time() < deadline
                        )
                        if can_complete:
                            try:
                                async with asyncio.timeout_at(deadline):
                                    if pending is not None:
                                        await pending
                                    async for _ in iterator:
                                        pass
                            except (PermissionError, HTTPException):
                                raise
                            except (Exception, asyncio.CancelledError):  # noqa: BLE001
                                # Interrupted, invalid or timed-out tails cannot prove inclusion.
                                log_event(
                                    "inference.tail_interrupted", "Included inference tail interrupted",
                                    status="error",
                                )
                        elif pending is not None:
                            pending.cancel()
                            (result,) = await asyncio.gather(pending, return_exceptions=True)
                            if isinstance(result, (PermissionError, HTTPException)):
                                raise result
                    finally:
                        try:
                            await upstream.aclose()
                        finally:
                            await client.aclose()
                with attached(correlation):
                    await drain(asyncio.create_task(close()))

        body = stream()

        class BrokerStreamingResponse(StreamingResponse):
            async def __call__(self, scope, receive, send):
                try:
                    await super().__call__(scope, receive, send)
                finally:
                    async def finalize():
                        try:
                            await body.aclose()
                        finally:
                            if not started:
                                try:
                                    await upstream.aclose()
                                finally:
                                    await client.aclose()
                    await drain(asyncio.create_task(finalize()))

        # Preserve provider bytes and encoding, but forward no keys or unneeded
        # provider headers. The broker already owns the authoritative receipt.
        headers = {name: upstream.headers[name] for name in (
            "content-type", "content-encoding", "x-litellm-call-id", "x-request-id",
        ) if name in upstream.headers}
        return BrokerStreamingResponse(body, status_code=upstream.status_code, headers=headers)

    return router
