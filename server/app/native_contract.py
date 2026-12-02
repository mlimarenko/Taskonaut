"""Core compatibility declarations shared by release probes and both interpreters.

This module imports no agent framework. A legacy process retains its exact old
fingerprint; native participants add the reviewed core and storage contract.
"""
from __future__ import annotations

import hashlib
import re

CORE_IDENTITY = "pydantic-v1"
# Maintenance continuations require snapshot-aware workers and coordinated owners.
# An older worker cannot interpret the new continuation envelope or activities.
NATIVE_PROTOCOL_REVISION = 6
FRAMEWORK_VERSIONS = {
    "pydantic-ai": "2.55.0",
    "pydantic-ai-harness": "0.55.0",
    "openai": "3.29.0",
}


def core_contract(settings):
    bridge = getattr(settings, "taskonaut_worker_adoption_bridge", False)
    deployment = getattr(settings, "taskonaut_worker_deployment", "")
    if bridge and (getattr(settings, "taskonaut_core", "legacy") != "pydantic" or not deployment):
        raise ValueError("Worker adoption bridging requires the native core and an explicit deployment.")
    if getattr(settings, "taskonaut_core", "legacy") == "legacy":
        return None
    if settings.taskonaut_core != "pydantic":
        raise ValueError("Unsupported execution core.")
    schema = settings.taskonaut_native_schema
    queue = settings.taskonaut_native_task_queue
    key = settings.taskonaut_native_encryption_key
    prefix = settings.taskonaut_native_object_prefix
    if (
        not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", schema or "")
        or schema == settings.taskonaut_database_schema or not queue
        or queue in {settings.temporal_task_queue, settings.temporal_task_queue + "-agents-v1"}
        or not key or len(key) < 32 or not prefix
        or settings.taskonaut_native_key_format != "sha256-text-fernet-v1"
        or settings.taskonaut_native_object_format != "fernet-hmac-sha256-v1"
    ):
        raise ValueError("The native execution/storage contract is incomplete or incompatible.")
    contract = {
        "core": CORE_IDENTITY,
        "protocol": NATIVE_PROTOCOL_REVISION,
        "frameworks": dict(FRAMEWORK_VERSIONS),
        "schema": schema, "queue": queue,
        "key_format": settings.taskonaut_native_key_format,
        "key_digest": hashlib.sha256(key.encode()).hexdigest(),
        "object_format": settings.taskonaut_native_object_format,
        "object_prefix": prefix,
    }
    if deployment and not bridge:
        # The fleet identity and handoff protocol must agree across roles.
        # Build IDs intentionally differ during a reviewed release overlap.
        contract["worker_deployment"] = {
            "name": deployment, "protocol": "taskonaut-deployment-checkpoint-v1",
        }
    # An explicit bridge retains the legacy contract; startup must additionally
    # authorize the exact image/generation/deployment through WorkerAdoption.
    # Ordinary versioned configurations retain their existing named contract.
    return contract
