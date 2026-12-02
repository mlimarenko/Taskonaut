"""Application configuration. Credentials stay on the trusted API/worker hosts."""

from __future__ import annotations

import base64
import hashlib
import os
import secrets
import tempfile
from contextvars import ContextVar
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal
from urllib.parse import urlsplit

from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from .branding import Branding
from .identity_config_guard import guarded_configuration_sources
from .inference_acceptance import InferenceAcceptance
from .inference_budget import InferenceBudget
from .inference_routes import InferenceRoute
from .lens_config import validate_lens_pair
from .model_catalog import validate_selection
from .runner_contracts import PreparedRunnerSlot, RunnerBinding, endpoint_key
from .runtime_verification_contracts import SelfRuntimeBinding

_operating_candidate: ContextVar[dict | None] = ContextVar("operating_candidate", default=None)


def validate_runner_configuration(bindings: list[RunnerBinding], capacity: list[PreparedRunnerSlot] | None = None) -> None:
    ids = [binding.runner_id for binding in bindings]
    scopes = [(binding.scope.actor_id, binding.scope.workspace_key) for binding in bindings]
    if len(ids) != len(set(ids)) or len(scopes) != len(set(scopes)):
        raise ValueError("Runner IDs and execution scopes must be unique")
    capacity = capacity or []
    all_ids = ids + [slot.runner_id for slot in capacity]
    storage = [item for slot in capacity for item in (slot.storage_id, *slot.component_ids())]
    endpoints = [endpoint_key(url) for slot in capacity for mode in slot.supported_modes()
                 if (url := slot.endpoint_for(mode)) is not None]
    historical_storage = {binding.storage_id for binding in bindings}
    historical_endpoints = {endpoint_key(url) for binding in bindings
                            for url in (binding.shell_url, binding.desktop_url) if url}
    if (any(len(values) != len(set(values)) for values in (all_ids, storage, endpoints))
            or historical_storage.intersection(storage) or historical_endpoints.intersection(endpoints)):
        raise ValueError("Runner capacity identities, storage and endpoints must be unique")

if TYPE_CHECKING:
    from .openai_subscription import SubscriptionStore


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", extra="ignore", populate_by_name=True, hide_input_in_errors=True,
    )

    @classmethod
    def settings_customise_sources(
        cls, settings_cls, init_settings, env_settings, dotenv_settings, file_secret_settings,
    ):
        # The protected root is an internal product-boundary input, never an
        # independently selectable environment or dotenv setting.
        for source in (env_settings, dotenv_settings):
            getattr(source, "env_vars", {}).pop("installation_root", None)
        def internal_free_secrets():
            return {key: value for key, value in file_secret_settings().items() if key != "installation_root"}

        return guarded_configuration_sources(
            init_settings, env_settings, dotenv_settings, internal_free_secrets,
        )

    data_dir: Path = Field(default=Path(".data"), validation_alias="DATA_DIR")
    installation_root: Path | None = Field(default=None, exclude=True)
    installation_id: str = Field(default="", validation_alias="TASKONAUT_INSTALLATION_ID")
    database_url: str = Field(default="", validation_alias="TASKONAUT_DATABASE_URL")
    database_pool_size: int = Field(default=8, ge=1, le=256, validation_alias="TASKONAUT_DATABASE_POOL_SIZE")
    product_mode: Literal["standalone", "existing"] = Field(
        default="standalone", validation_alias="TASKONAUT_PRODUCT_MODE",
    )
    database_schema: str = Field(
        default="", pattern=r"^(?:[a-z][a-z0-9_]{0,62})?$",
        validation_alias="TASKONAUT_NATIVE_DATABASE_SCHEMA",
    )
    native_schema_mode: Literal["auto", "bootstrap", "verify"] = Field(
        default="auto", validation_alias="TASKONAUT_NATIVE_SCHEMA_MODE",
    )
    encryption_key: SecretStr = Field(default=SecretStr(""), validation_alias="ENCRYPTION_KEY")
    workspace_password: SecretStr = Field(default=SecretStr(""), validation_alias="WORKSPACE_PASSWORD")
    administrator: str = Field(default="admin", validation_alias="TASKONAUT_ADMIN_USER")
    gateway_url: str = Field(default="", validation_alias="LITELLM_API_BASE")
    gateway_key: SecretStr = Field(default=SecretStr(""), validation_alias="LITELLM_API_KEY")
    litellm_trace_endpoint: str = Field(default="", repr=False, validation_alias="LITELLM_TRACE_ENDPOINT")
    litellm_trace_api_key: SecretStr = Field(
        default=SecretStr(""), repr=False, validation_alias="LITELLM_TRACE_API_KEY",
    )

    @model_validator(mode="after")
    def lens_pair(self):
        validate_lens_pair(self.litellm_trace_endpoint, self.litellm_trace_api_key.get_secret_value())
        return self

    source_capture_bytes: int = Field(
        default=512 * 1024, ge=16384, le=8 * 1024 * 1024,
        validation_alias="TASKONAUT_SOURCE_CAPTURE_BYTES",
    )
    source_turn_bytes: int = Field(
        default=4 * 1024 * 1024, ge=16384, le=64 * 1024 * 1024,
        validation_alias="TASKONAUT_SOURCE_TURN_BYTES",
    )
    source_turn_captures: int = Field(
        default=64, ge=1, le=1000, validation_alias="TASKONAUT_SOURCE_TURN_CAPTURES",
    )
    default_model: str = Field(
        default="openai/gpt-6-astra", validation_alias=AliasChoices("TASKONAUT_MODEL", "AGENT_MODEL")
    )
    model_catalog: str = Field(default="", validation_alias="TASKONAUT_MODELS")
    model_routes: list[InferenceRoute] = Field(
        default_factory=list, max_length=256, validation_alias="TASKONAUT_MODEL_ROUTES",
    )
    temporal_address: str = Field(default="127.0.0.1:7233", validation_alias="TEMPORAL_ADDRESS")
    temporal_namespace: str = Field(default="default", validation_alias="TEMPORAL_NAMESPACE")
    temporal_queue: str = Field(default="taskonaut-native-v1", validation_alias="TEMPORAL_TASK_QUEUE")
    worker_deployment: str = Field(
        default="", pattern=r"^(?:[A-Za-z0-9][A-Za-z0-9_-]{0,127})?$",
        validation_alias="TASKONAUT_WORKER_DEPLOYMENT",
    )
    worker_build_id: str = Field(
        default="", pattern=r"^(?:[A-Za-z0-9][A-Za-z0-9_-]{0,127})?$",
        validation_alias="TASKONAUT_WORKER_BUILD_ID",
    )
    worker_adoption_bridge: bool = Field(default=False, validation_alias="TASKONAUT_WORKER_ADOPTION_BRIDGE")
    temporal_api_key: SecretStr = Field(default=SecretStr(""), validation_alias="TEMPORAL_API_KEY")
    temporal_tls: bool = Field(default=False, validation_alias="TEMPORAL_TLS")
    compress_temporal_payloads: bool = Field(
        default=False, validation_alias="TASKONAUT_COMPRESS_TEMPORAL_PAYLOADS",
    )
    history_continue_bytes: int = Field(
        default=8 * 1024 * 1024, ge=16384, le=20 * 1024 * 1024,
        validation_alias="TASKONAUT_HISTORY_CONTINUE_BYTES",
    )
    history_continue_events: int = Field(
        default=8000, ge=100, le=10000, validation_alias="TASKONAUT_HISTORY_CONTINUE_EVENTS",
    )
    worker_shutdown_seconds: int = Field(
        default=0, ge=0, le=240, validation_alias="TASKONAUT_WORKER_SHUTDOWN_SECONDS",
    )
    http_shutdown_seconds: int = Field(
        default=20, ge=1, le=270, validation_alias="TASKONAUT_HTTP_SHUTDOWN_SECONDS",
    )
    temporal_worker_activities: int = Field(default=120, ge=1, le=10000, validation_alias="TEMPORAL_WORKER_ACTIVITIES")
    temporal_workflow_cache_size: int = Field(default=200, ge=0, le=100000, validation_alias="TEMPORAL_WORKFLOW_CACHE_SIZE")
    temporal_dispatch_concurrency: int = Field(default=10, ge=1, le=1000, validation_alias="TEMPORAL_DISPATCH_CONCURRENCY")
    temporal_dispatch_batch_size: int = Field(default=200, ge=1, le=10000, validation_alias="TEMPORAL_DISPATCH_BATCH_SIZE")
    runner_bindings: list[RunnerBinding] = Field(
        default_factory=list, max_length=256, validation_alias="TASKONAUT_RUNNER_BINDINGS",
    )
    runner_capacity: list[PreparedRunnerSlot] = Field(
        default_factory=list, max_length=256, validation_alias="TASKONAUT_RUNNER_CAPACITY",
    )
    runner_identity_token_file: Path | None = Field(default=None, validation_alias="TASKONAUT_RUNNER_IDENTITY_TOKEN_FILE")
    runner_public_readiness_file: Path | None = Field(
        default=None, validation_alias="TASKONAUT_RUNNER_PUBLIC_READINESS_FILE",
    )
    self_runtime_binding: SelfRuntimeBinding | None = Field(
        default=None, validation_alias="TASKONAUT_SELF_RUNTIME_BINDING",
    )
    sandbox_provider: Literal["runner"] = Field(default="runner", validation_alias="SANDBOX_PROVIDER")

    @model_validator(mode="after")
    def runner_configuration(self):
        validate_runner_configuration(self.runner_bindings, self.runner_capacity)
        return self
    computer_lifetime: int = Field(default=3600, ge=60, le=86400, validation_alias="TASKONAUT_COMPUTER_TIMEOUT")
    computer_idle_timeout: int = Field(
        default=600, ge=60, le=86400, validation_alias="TASKONAUT_COMPUTER_IDLE_TIMEOUT"
    )
    # Replay-only: new turns and delegates have no model-request-count cap.
    model_request_limit: int = Field(default=100, ge=1, le=1000, validation_alias="TASKONAUT_MODEL_CALL_LIMIT")
    inference_acceptance: InferenceAcceptance | None = Field(default=None, validation_alias="TASKONAUT_INFERENCE_ACCEPTANCE")
    inference_budget: InferenceBudget | None = Field(default=None, validation_alias="TASKONAUT_INFERENCE_BUDGET")
    model_timeout_seconds: int = Field(default=300, ge=10, le=900, validation_alias="TASKONAUT_MODEL_TIMEOUT")
    optional_question_timeout_seconds: int = Field(
        default=90, ge=5, le=900, validation_alias="TASKONAUT_OPTIONAL_QUESTION_TIMEOUT",
    )
    secure_cookies: bool = Field(default=False, validation_alias="TASKONAUT_SECURE_COOKIES")
    branding: Annotated[Branding | None, NoDecode] = Field(default=None, validation_alias="TASKONAUT_BRANDING")

    @field_validator("branding", mode="before")
    @classmethod
    def parse_branding(cls, value: object) -> object:
        return Branding.model_validate_json(value) if isinstance(value, str) else value

    public_url: str = Field(default="", validation_alias=AliasChoices("TASKONAUT_PUBLIC_URL", "PUBLIC_URL"))
    slack_signing_secret: SecretStr = Field(default=SecretStr(""), validation_alias="SLACK_SIGNING_SECRET")
    slack_bot_token: SecretStr = Field(default=SecretStr(""), validation_alias="SLACK_BOT_TOKEN")
    slack_team_id: str = Field(default="", validation_alias="SLACK_TEAM_ID")
    artifact_bucket: str = Field(default="", validation_alias="TASKONAUT_ARTIFACT_BUCKET")
    artifact_endpoint: str = Field(default="", validation_alias="TASKONAUT_ARTIFACT_ENDPOINT")
    artifact_region: str = Field(default="us-east-1", validation_alias="TASKONAUT_ARTIFACT_REGION")
    artifact_prefix: str = Field(default="taskonaut", validation_alias="TASKONAUT_NATIVE_ARTIFACT_PREFIX")
    artifact_access_key_id: SecretStr = Field(
        default=SecretStr(""), validation_alias="OBJECT_STORAGE_ACCESS_KEY_ID",
    )
    artifact_secret_access_key: SecretStr = Field(
        default=SecretStr(""), validation_alias="OBJECT_STORAGE_SECRET_ACCESS_KEY",
    )
    artifact_session_token: SecretStr = Field(
        default=SecretStr(""), validation_alias="OBJECT_STORAGE_SESSION_TOKEN",
    )

    @model_validator(mode="after")
    def worker_version_is_complete(self) -> Settings:
        from .deployment_config import InstallationError, read_state, validate_operating_budget

        try:
            state = _operating_candidate.get()
            if state is None:
                if self.product_mode == "existing" and self.installation_root is None:
                    raise InstallationError("The product installation root is missing.")
                root = self.installation_root if self.product_mode == "existing" else self.data_dir
                state = read_state({"DATA_DIR": str(root)})
            validate_operating_budget(self.inference_budget, state)
        except InstallationError:
            raise ValueError("The inference budget lacks its matching protected operating grant.") from None
        if self.inference_acceptance and (self.product_mode != "existing" or not self.postgres_url):
            raise ValueError("Inference acceptance requires canonical PostgreSQL product admission.")
        if budget := self.inference_budget:
            if self.product_mode != "existing" or not self.postgres_url:
                raise ValueError("A standing inference budget requires canonical PostgreSQL product admission.")
            for tariff in budget.tariffs:
                try:
                    route = self.route_for(tariff.alias)
                except ValueError:
                    raise ValueError("Each budget tariff needs a configured model route.") from None
                if route.transport != "litellm":
                    raise ValueError("Subscription routes cannot carry a per-token budget tariff.")
        aliases = [route.alias for route in self.model_routes]
        if len(aliases) != len(set(aliases)):
            raise ValueError("Model route aliases must be unique.")
        if aliases and self.default_model not in aliases:
            raise ValueError("The default model must have an explicit route.")
        if policy := self.inference_acceptance:
            route = self.route_for(policy.selection.model)
            if route.transport != "litellm":
                raise ValueError("Inference qualification requires a gateway route with an enforceable output ceiling.")
            validate_selection(route, policy.selection)
        if bool(self.worker_deployment) != bool(self.worker_build_id):
            raise ValueError("Worker deployment name and build ID must be configured together.")
        if self.worker_adoption_bridge and (self.product_mode != "existing" or not self.worker_deployment):
            raise ValueError("Worker adoption bridging requires an existing product and an explicit worker version.")
        return self

    @property
    def inference_output_limit(self) -> int | None:
        """The smallest admitted output ceiling; no route may exceed it."""
        limits = [
            policy.output_limit for policy in (self.inference_budget, self.inference_acceptance)
            if policy is not None
        ]
        return min(limits) if limits else None

    @property
    def models(self) -> list[str]:
        if self.model_routes:
            return [route.alias for route in self.model_routes]
        return list(dict.fromkeys([
            self.default_model,
            *(value.strip() for value in self.model_catalog.split(",") if value.strip()),
        ]))

    def route_for(self, alias: str) -> InferenceRoute:
        # Without an explicit route table, the configured gateway catalog remains
        # gateway-only. This is a configuration default, never failure recovery.
        for route in self.model_routes:
            if route.alias == alias:
                return route
        if not self.model_routes and alias in self.models:
            return InferenceRoute(alias=alias, model=alias, transport="litellm")
        raise ValueError("Choose an explicitly enabled model route.")

    def authorize_model(self, alias: str, role: str) -> InferenceRoute:
        route = self.route_for(alias)
        route.authorize(role)
        return route

    def subscription_store(self, account: str) -> SubscriptionStore:
        from .openai_subscription import SubscriptionStore
        from .security import Security
        if not any(route.account == account for route in self.model_routes):
            raise ValueError("Choose a configured subscription account.")
        return SubscriptionStore(self.data_dir / "subscriptions", account, Security(self.master_key))

    @property
    def sqlalchemy_url(self) -> str:
        value = self.database_url
        if value.startswith(("postgres://", "postgresql://")):
            return "postgresql+asyncpg://" + value.split("://", 1)[1]
        return value or f"sqlite+aiosqlite:///{self.data_dir.resolve() / 'taskonaut.db'}"

    @property
    def postgres_url(self) -> str | None:
        if self.sqlalchemy_url.startswith("postgresql+asyncpg://"):
            return self.sqlalchemy_url.replace("postgresql+asyncpg://", "postgresql://", 1)
        return None

    @cached_property
    def master_key(self) -> bytes:
        """Use an explicit key in production, or one private local development key."""
        supplied = self.encryption_key.get_secret_value()
        if supplied:
            if len(supplied) < 32:
                raise ValueError("ENCRYPTION_KEY must contain at least 32 characters.")
            return base64.urlsafe_b64encode(hashlib.sha256(supplied.encode()).digest())
        if self.postgres_url:
            raise ValueError("PostgreSQL deployments require a shared ENCRYPTION_KEY.")
        self.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = self.data_dir / ".master-key"
        if path.is_file():
            value = path.read_bytes()
        else:
            value = base64.urlsafe_b64encode(secrets.token_bytes(32))
            descriptor, temporary = tempfile.mkstemp(prefix=".key-", dir=self.data_dir)
            try:
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(value)
                    handle.flush()
                    os.fsync(handle.fileno())
                try:
                    os.link(temporary, path)
                except FileExistsError:
                    value = path.read_bytes()
            finally:
                Path(temporary).unlink(missing_ok=True)
        if len(base64.urlsafe_b64decode(value)) != 32:
            raise ValueError("Invalid local master key.")
        return value

    def validate_worker(self, *, brokered: bool = False) -> None:
        if not any(self.route_for(name).transport == "litellm" for name in self.models):
            return
        if not self.gateway_url.strip():
            raise ValueError("Set LITELLM_API_BASE before starting an execution worker.")
        if not self.gateway_key.get_secret_value() and not (
            self.product_mode == "existing" and brokered
        ):
            raise ValueError("Set LITELLM_API_KEY before starting an execution worker.")
        message = "The model gateway must be a complete HTTPS or explicit loopback test endpoint without credentials, query or fragment."
        try:
            origin = urlsplit(self.gateway_url)
            port = origin.port  # Validate malformed/out-of-range ports before any provider request.
            valid = bool(origin.hostname) and port != 0 and not (
                origin.username or origin.password or origin.query or origin.fragment
                or any(ord(char) <= 32 or ord(char) == 127 for char in self.gateway_url)
            ) and (
                origin.scheme == "https"
                or (origin.scheme == "http" and origin.hostname in {"localhost", "127.0.0.1", "::1"})
            )
        except ValueError:
            raise ValueError(message) from None
        if not valid:
            raise ValueError(message)
