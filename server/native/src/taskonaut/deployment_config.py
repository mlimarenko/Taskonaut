"""Persistent configuration for an isolated Docker installation."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import secrets
import tempfile
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.fernet import Fernet


class InstallationError(RuntimeError):
    """An operator-facing error that contains no credential values."""


SECRET_NAMES = (
    "SESSION_SECRET", "ENCRYPTION_KEY", "TASKONAUT_NATIVE_ENCRYPTION_KEY",
)

# Only the explicit preactivation install commands open this gate. It admits the
# configured budget before its protected grant on a closed fresh state; every
# other configuration read, including a serving role, stays fail-closed.
_PROVISIONING = ContextVar("taskonaut_preactivation_provisioning", default=False)


@contextmanager
def preactivation_provisioning():
    token = _PROVISIONING.set(True)
    try:
        yield
    finally:
        _PROVISIONING.reset(token)


def state_path(environment: Mapping[str, str]) -> Path:
    return Path(environment.get("DATA_DIR", "/data")) / "installation.json"


def read_state(environment: Mapping[str, str]) -> dict | None:
    path = state_path(environment)
    if not path.exists():
        return None
    if path.is_symlink() or path.stat().st_mode & 0o077:
        raise InstallationError("Protect installation.json with mode 0600; do not use a symlink.")
    try:
        state = json.loads(path.read_text())
        if (
            state["version"] != 2 or state.get("scope_protocol") != 2
            or not isinstance(state["scope"], str)
            or not isinstance(state.get("product_schema"), str)
            or not isinstance(state.get("native_schema"), str)
            or not isinstance(state["secrets"], dict)
            or any(not state["secrets"].get(name) for name in SECRET_NAMES)
            or state["phase"] not in {"prepared", "initialized", "failed", "upgrading"}
        ):
            raise ValueError
        return state
    except (ValueError, KeyError, TypeError):
        raise InstallationError("The installation state is invalid; restore its protected backup.") from None


def write_state(environment: Mapping[str, str], state: dict) -> None:
    path = state_path(environment)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, temporary = tempfile.mkstemp(prefix=".installation-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w") as handle:
            # The drained cutover still needs the old grant preimage on retry.
            if not state.get("upgrade") or state["upgrade"].get("phase") == "awaiting_resume":
                state["secrets"].pop("WORKSPACE_PASSWORD", None)
                state["secrets"].pop("WORKSPACE_MEMBER_PASSWORD", None)
            json.dump(state, handle, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        parent = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    finally:
        Path(temporary).unlink(missing_ok=True)


@contextmanager
def standalone_lock(environment: Mapping[str, str]):
    import fcntl

    path = state_path(environment).parent / ".standalone-runtime.lock"
    with path.open("a") as handle:
        os.chmod(path, 0o600)
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise InstallationError("The standalone application is still running; stop it before maintenance.") from None
        yield


def _required(environment: Mapping[str, str], name: str) -> str:
    value = environment.get(name, "").strip()
    if not value:
        raise InstallationError(f"Configure {name} in the installation's .env file.")
    return value


def _public_origin(value: str) -> str:
    try:
        parsed = urlsplit(value)
        loopback = parsed.hostname == "localhost"
        if parsed.hostname and not loopback:
            try:
                loopback = ipaddress.ip_address(parsed.hostname).is_loopback
            except ValueError:
                pass
        if (
            not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or parsed.path not in {"", "/"}
            or not (parsed.scheme == "https" or parsed.scheme == "http" and loopback)
        ):
            raise ValueError
        _ = parsed.port
        return value.rstrip("/")
    except ValueError:
        raise InstallationError("TASKONAUT_PUBLIC_URL must be an HTTPS origin, or loopback HTTP for local tests.") from None


def build_revision(environment: Mapping[str, str]) -> str:
    embedded = Path("/app/build-revision")
    revision = embedded.read_text().strip() if embedded.is_file() else environment.get("TASKONAUT_BUILD_SHA", "")
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise InstallationError("Use a release image built with its full TASKONAUT_BUILD_SHA.")
    supplied = environment.get("TASKONAUT_BUILD_SHA")
    if supplied and supplied != revision:
        raise InstallationError("TASKONAUT_BUILD_SHA differs from the image's embedded revision.")
    return revision


def _explicit_native_schema(values: Mapping[str, str]) -> str | None:
    """Read the one existing native-schema key pair without a parallel alias."""
    configured = values.get("TASKONAUT_NATIVE_SCHEMA", "").strip()
    runtime = values.get("TASKONAUT_NATIVE_DATABASE_SCHEMA", "").strip()
    if configured and runtime and configured != runtime:
        raise InstallationError(
            "TASKONAUT_NATIVE_SCHEMA and TASKONAUT_NATIVE_DATABASE_SCHEMA must name the same schema."
        )
    return configured or runtime or None


def fresh_schema_names(values: Mapping[str, str]) -> tuple[str, str]:
    """Derive the one canonical fresh product/native schema pair."""
    name = values.get("TASKONAUT_INSTALLATION_ID", "taskonaut")
    product_schema = "taskonaut" if name == "taskonaut" else f"taskonaut_{name}"
    native_schema = _explicit_native_schema(values) or f"{product_schema}_native"
    if (
        not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", native_schema)
        or native_schema == product_schema
        or native_schema in {"public", "information_schema"}
        or native_schema.startswith("pg_")
    ):
        raise InstallationError(
            "The native schema must be a dedicated PostgreSQL identifier, separate from the product schema."
        )
    return product_schema, native_schema


def _configuration_scope(environment: Mapping[str, str], state: dict | None) -> tuple[dict, dict, tuple]:
    """Derive the canonical scope without changing its versioned serialization."""
    values = dict(environment)
    values.setdefault("DATA_DIR", "/data")
    topology = values.get("TASKONAUT_INSTALL_TOPOLOGY", "standalone")
    if topology not in {"standalone", "split"}:
        raise InstallationError("TASKONAUT_INSTALL_TOPOLOGY must be standalone or split.")
    name = values.get("TASKONAUT_INSTALLATION_ID", "taskonaut")
    if not re.fullmatch(r"[a-z][a-z0-9]{0,8}", name):
        raise InstallationError("TASKONAUT_INSTALLATION_ID must have 1–9 lowercase letters/digits, starting with a letter.")
    database = _required(values, "TASKONAUT_DATABASE_URL")
    try:
        address = urlsplit(database)
        if (
            address.scheme not in {"postgres", "postgresql"} or not address.hostname or not address.path.strip("/")
            or address.fragment or any(character.isspace() for character in database)
        ):
            raise ValueError
        _ = address.port
    except ValueError:
        raise InstallationError("TASKONAUT_DATABASE_URL must select a PostgreSQL database.") from None
    _required(values, "OBJECT_STORAGE_BUCKET")
    if values.get("SANDBOX_PROVIDER", "runner") != "runner":
        raise InstallationError("Only the prepared runner is available; retained computers are read-only.")
    public_url = _public_origin(_required(values, "TASKONAUT_PUBLIC_URL"))
    temporal_mode = values.get("TASKONAUT_TEMPORAL_MODE", "external")
    if temporal_mode not in {"external", "bundled"}:
        raise InstallationError("TASKONAUT_TEMPORAL_MODE must be external or bundled.")
    namespace = values.get("TEMPORAL_NAMESPACE", "")
    if temporal_mode == "bundled":
        if not namespace:
            namespace = f"{name}-taskonaut"
        values.update(TEMPORAL_ADDRESS="temporal:7233", TEMPORAL_TLS="false", TEMPORAL_API_KEY="")
    else:
        _required(values, "TEMPORAL_ADDRESS")
        namespace = _required(values, "TEMPORAL_NAMESPACE")
    if state is not None:
        product_schema = state["product_schema"]
        native_schema = state["native_schema"]
        configured = _explicit_native_schema(values)
        if configured is not None and configured != native_schema:
            raise InstallationError(
                "The configured native schema differs from the persisted installation; use an explicit migration."
            )
    else:
        product_schema, native_schema = fresh_schema_names(values)
    original_prefix = values.get("OBJECT_STORAGE_PREFIX", "").strip("/") or f"{name}/product"
    native_prefix = values.get("TASKONAUT_NATIVE_OBJECT_PREFIX", "").strip("/") or f"{name}/native"
    if (
        original_prefix == native_prefix or original_prefix.startswith(native_prefix + "/")
        or native_prefix.startswith(original_prefix + "/")
    ):
        raise InstallationError("Product and native object prefixes must be separate.")
    scope = {
        "topology": topology, "installation": name, "database": address._replace(
            netloc=f"{address.hostname}:{address.port or 5432}", fragment="",
        ).geturl(),
        "product_schema": product_schema, "native_schema": native_schema,
        "bucket": values["OBJECT_STORAGE_BUCKET"], "endpoint": values.get("OBJECT_STORAGE_ENDPOINT", ""),
        "region": values.get("OBJECT_STORAGE_REGION", "us-east-1"),
        "product_prefix": original_prefix, "native_prefix": native_prefix,
        "temporal_address": values["TEMPORAL_ADDRESS"], "temporal_namespace": namespace,
        "public_url": public_url,
    }
    scope["scope_version"] = 2
    return values, scope, (topology, name, product_schema, native_schema, original_prefix, native_prefix, namespace, public_url)


def _scope_digest(scope: dict) -> str:
    return hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()


def _closed_preactivation(state: dict | None) -> bool:
    """A fresh install may carry its budget before the protected grant arrives."""
    if state is None:
        return True
    return (
        state.get("phase") in {"prepared", "failed", "initialized"}
        and state.get("activation_pending") is True
        and state.get("upgrade") is None
        and state.get("operating_inference_grant") is None
        and state.get("financial_carry_receipt") is None
        and not state.get("operating_inference_grant_history")
    )


def validate_operating_budget(budget, state: dict | None) -> None:
    from .inference_budget import OperatingInferenceGrant, read_grant_history, validate_grant_chain

    try:
        raw = state.get("operating_inference_grant") if state is not None else None
        history = read_grant_history(state.get("operating_inference_grant_history")) if state is not None else []
        if raw is None:
            if history:
                raise ValueError
            grant = None
        else:
            grant = OperatingInferenceGrant.model_validate(raw)
            validate_grant_chain([*history, grant])
        if grant is not None:
            if budget is None or budget.digest != grant.budget_digest:
                raise ValueError
        elif budget is not None and budget.since is not None and not (
            _PROVISIONING.get() and _closed_preactivation(state)
        ):
            raise ValueError
    except (ValueError, TypeError):
        raise InstallationError("The inference budget lacks its matching protected operating grant.") from None


def configuration(environment: Mapping[str, str], state: dict | None, *, role: str = "coordinator") -> dict[str, str]:
    values, scope, derived = _configuration_scope(environment, state)
    values.pop("WORKSPACE_PASSWORD", None)
    values.pop("WORKSPACE_MEMBER_PASSWORD", None)
    topology, name, product_schema, native_schema, original_prefix, native_prefix, namespace, public_url = derived
    digest = _scope_digest(scope)
    if state is not None:
        if state["scope"] != digest:
            raise InstallationError("The installation's data destination or topology changed; use an explicit migration.")
        for field in SECRET_NAMES:
            supplied = values.get(field)
            if supplied and supplied != state["secrets"][field]:
                raise InstallationError(f"{field} differs from the persisted installation key; restore the original value.")
        values.update({name: state["secrets"][name] for name in SECRET_NAMES})
    from .inference_budget import InferenceBudget

    try:
        raw_budget = json.loads(values.get("TASKONAUT_INFERENCE_BUDGET", "null"))
        budget = InferenceBudget.model_validate(raw_budget) if raw_budget is not None else None
        validate_operating_budget(budget, state)
    except (ValueError, TypeError):
        raise InstallationError("The inference budget lacks its matching protected operating grant.") from None
    values.update(
        TASKONAUT_CORE="pydantic",
        TASKONAUT_INSTALLATION_ID=name,
        TASKONAUT_PRODUCT_MODE="existing" if topology == "split" else "standalone",
        TASKONAUT_RUNTIME_ROLE=role if topology == "split" else "standalone",
        TASKONAUT_NATIVE_SCHEMA_MODE="verify",
        TASKONAUT_DATABASE_INITIALIZE="false",
        TASKONAUT_NATIVE_DATABASE_SCHEMA=native_schema,
        TASKONAUT_PUBLIC_URL=public_url,
        TASKONAUT_SECURE_COOKIES=str(public_url.startswith("https://")).lower(),
        TASKONAUT_BUILD_SHA=build_revision(values),
        TASKONAUT_WORKER_SHUTDOWN_SECONDS="240",
        TASKONAUT_HTTP_SHUTDOWN_SECONDS="270",
        TEMPORAL_ENABLED="true",
        TEMPORAL_TLS=values.get("TEMPORAL_TLS", "true"),
        TEMPORAL_NAMESPACE=namespace,
        TEMPORAL_TASK_QUEUE=f"{name}-original-v1" if topology == "split" else f"{name}-native-v1",
        OBJECT_STORAGE_PREFIX=original_prefix,
        TASKONAUT_NATIVE_OBJECT_PREFIX=native_prefix,
        TASKONAUT_ARTIFACT_BUCKET=values["OBJECT_STORAGE_BUCKET"],
        TASKONAUT_ARTIFACT_ENDPOINT=values.get("OBJECT_STORAGE_ENDPOINT", ""),
        TASKONAUT_ARTIFACT_REGION=values.get("OBJECT_STORAGE_REGION", "us-east-1"),
        TASKONAUT_NATIVE_ARTIFACT_PREFIX=native_prefix,
        TASKONAUT_NATIVE_TASK_QUEUE=f"{name}-native-v1",
        TASKONAUT_NATIVE_KEY_FORMAT="sha256-text-fernet-v1",
        TASKONAUT_NATIVE_OBJECT_FORMAT="fernet-hmac-sha256-v1",
        SESSION_TITLES_ENABLED=values.get("SESSION_TITLES_ENABLED", "false"),
        MAINTENANCE_DRAIN="false",
        TASKONAUT_INSTALL_SCOPE=digest,
    )
    if topology == "split":
        values.update(
            TASKONAUT_DATABASE_SCHEMA=product_schema, TASKONAUT_NATIVE_SCHEMA=native_schema,
            TASKONAUT_SCHEMA_MODE="verify", TASKONAUT_SEPARATE_BROKER="true", TASKONAUT_COORDINATOR_HANDOFF="true",
        )
    else:
        for field in ("TASKONAUT_DATABASE_SCHEMA", "TASKONAUT_NATIVE_SCHEMA", "TASKONAUT_SCHEMA_MODE"):
            values.pop(field, None)
        values.update(TASKONAUT_SEPARATE_BROKER="false", TASKONAUT_COORDINATOR_HANDOFF="false")
    if values.get("TASKONAUT_PRODUCT_LOCAL_REHEARSAL", "false") != "false":
        raise InstallationError("The deployment package does not enable local-rehearsal bypasses.")
    return values


def new_state(environment: Mapping[str, str], values: Mapping[str, str]) -> dict:
    native_schema = values["TASKONAUT_NATIVE_DATABASE_SCHEMA"]
    product_schema, _ = fresh_schema_names(values)
    generated = {
        "SESSION_SECRET": secrets.token_urlsafe(48),
        "ENCRYPTION_KEY": Fernet.generate_key().decode(),
        "TASKONAUT_NATIVE_ENCRYPTION_KEY": secrets.token_urlsafe(48),
    }
    for name in SECRET_NAMES:
        if environment.get(name):
            generated[name] = environment[name]
    if min(len(generated[name]) for name in SECRET_NAMES) < 32:
        raise InstallationError("Supply session/encryption keys with at least 32 characters.")
    try:
        Fernet(generated["ENCRYPTION_KEY"].encode())
    except (ValueError, TypeError):
        raise InstallationError("ENCRYPTION_KEY must be a Fernet key.") from None
    return {
        "version": 2, "scope_protocol": 2,
        "product_schema": product_schema, "native_schema": native_schema,
        "scope": values["TASKONAUT_INSTALL_SCOPE"], "secrets": generated,
        "phase": "prepared", "revision": values["TASKONAUT_BUILD_SHA"], "activation_pending": True,
        "standalone_lock_protocol": 1,
    }
