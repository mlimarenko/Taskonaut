"""Application configuration. Credentials stay on the trusted API/worker hosts."""

import base64
import hashlib
import os
import secrets
import tempfile
from contextvars import ContextVar
from functools import cached_property
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import AliasChoices, Field, PrivateAttr, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from .acceptance_review import AcceptanceReviewSelection, validate_acceptance_review_selection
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

# Discovered gateway identifiers grant the installer's initial authority only;
# broader roles require an explicit route declaration.
DISCOVERED_ROUTE_ROLES: tuple[str, ...] = ("admin",)
UNPROVISIONED_MODELS = "The model catalog is not provisioned; read the gateway model list first."
RETIRED_STATIC_CATALOG = (
    "TASKONAUT_MODELS is retired; the gateway model list is the only model source. "
    "Declare TASKONAUT_MODEL_ROUTES to narrow it."
)
RETIRED_SUBSCRIPTION_ROUTE = (
    "Direct subscription routes are retired; configure the provider as a model at the LiteLLM gateway."
)


def gateway_secret_values(settings: object) -> tuple[str, ...]:
    """Values of the installation's gateway credentials, never their names in output."""
    values: list[str] = []
    for name in ("gateway_key", "gateway_included_key"):
        field = getattr(settings, name, None)
        if field is not None:
            value = field.get_secret_value()
            if value:
                values.append(value)
    return tuple(values)


def validate_runner_configuration(bindings: list[RunnerBinding], capacity: list[PreparedRunnerSlot] | None = None) -> None:
    ids = [binding.runner_id for binding in bindings]
    scopes = [(binding.scope.actor_id, binding.scope.workspace_key) for binding in bindings]
    if len(ids) != len(set(ids)) or len(scopes) != len(set(scopes)):
        raise ValueError("Runner IDs and execution scopes must be unique")
    capacity = capacity or []
    all_ids = ids + [slot.runner_id for slot in capacity]
    storage = [item for slot in capacity for item in (slot.storage_id, *slot.component_ids())]
    endpoints = [
        endpoint_key(url) for slot in capacity
        for url in dict.fromkeys(
            filter(None, (slot.endpoint_for(mode) for mode in slot.supported_modes()))
        )
    ]
    historical_storage = {binding.storage_id for binding in bindings}
    historical_endpoints = {
        endpoint_key(url) for binding in bindings
        for url in (binding.shell_url, binding.desktop_url) if url
    }
    if (any(len(values) != len(set(values)) for values in (all_ids, storage, endpoints))
            or historical_storage.intersection(storage) or historical_endpoints.intersection(endpoints)):
        raise ValueError("Runner capacity identities, storage and endpoints must be unique")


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
    youtrack_claim_grant: str = Field(default="", validation_alias="TASKONAUT_YOUTRACK_CLAIM_GRANT")

    @model_validator(mode="after")
    def claim_configuration(self):
        if self.youtrack_claim_grant:
            from importlib import import_module
            from importlib.metadata import version

            try:
                if version("agent-workspace") != "0.2.0":
                    raise ValueError("YouTrack claims require agent-workspace 0.2.0.")
                import_module("agent_workspace.youtrack.work")
                import_module("agent_workspace.youtrack.transport")
            except ImportError as exc:
                raise ValueError("Install agent-workspace 0.2.0 before enabling YouTrack claims.") from exc
            if not self.installation_id:
                raise ValueError("YouTrack claims require an installation identity.")
        return self

    build_version: str = Field(default="", validation_alias="TASKONAUT_VERSION")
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
    admin_login: str = Field(default="", validation_alias="TASKONAUT_ADMIN_LOGIN")
    admin_password: SecretStr = Field(default=SecretStr(""), validation_alias="TASKONAUT_ADMIN_PASSWORD")
    gateway_url: str = Field(default="", validation_alias="LITELLM_API_BASE")
    gateway_key: SecretStr = Field(default=SecretStr(""), validation_alias="LITELLM_API_KEY")
    gateway_included_key: SecretStr = Field(
        default=SecretStr(""), validation_alias="LITELLM_INCLUDED_API_KEY",
    )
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
        # No catalogue fallback: a missing explicit model is never replaced.
        default="", validation_alias=AliasChoices("TASKONAUT_MODEL", "AGENT_MODEL")
    )
    model_catalog: str = Field(default="", exclude=True, validation_alias="TASKONAUT_MODELS")
    model_routes: list[InferenceRoute] = Field(
        default_factory=list, max_length=256, validation_alias="TASKONAUT_MODEL_ROUTES",
    )
    # Optional installation selection for the independent acceptance reviewer.
    # Omission keeps the existing source-model behavior and no fallback.
    acceptance_review: AcceptanceReviewSelection | None = Field(
        default=None, validation_alias="TASKONAUT_ACCEPTANCE_REVIEW",
    )
    # Host-selected Decisions route for structured acceptance verdicts. It is
    # never supplied by an agent prompt and must resolve to a Decisions route.
    decision_model: str = Field(
        default="jev", validation_alias="TASKONAUT_DECISION_MODEL",
    )
    _provisioned_routes: tuple[InferenceRoute, ...] | None = PrivateAttr(default=None)

    @field_validator("model_catalog")
    @classmethod
    def retire_static_catalog(cls, value: str) -> str:
        if value.strip():
            raise ValueError(RETIRED_STATIC_CATALOG)
        return ""

    @field_validator("model_routes")
    @classmethod
    def gateway_routes_only(cls, routes: list[InferenceRoute]) -> list[InferenceRoute]:
        if any(route.transport != "litellm" for route in routes):
            raise ValueError(RETIRED_SUBSCRIPTION_ROUTE)
        return routes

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
    delivery_checks: bool = Field(default=False, validation_alias="TASKONAUT_DELIVERY_CHECKS")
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
    session_auto_archive_interval_seconds: int = Field(
        default=600, ge=30, le=86400, validation_alias="TASKONAUT_SESSION_AUTO_ARCHIVE_INTERVAL_SECONDS",
    )
    session_auto_archive_automation_failed_hours: int = Field(
        default=24, ge=0, le=8760, validation_alias="TASKONAUT_SESSION_AUTO_ARCHIVE_AUTOMATION_FAILED_HOURS",
    )
    session_auto_archive_automation_idle_hours: int = Field(
        default=72, ge=0, le=8760, validation_alias="TASKONAUT_SESSION_AUTO_ARCHIVE_AUTOMATION_IDLE_HOURS",
    )
    session_auto_archive_slack_failed_hours: int = Field(
        default=48, ge=0, le=8760, validation_alias="TASKONAUT_SESSION_AUTO_ARCHIVE_SLACK_FAILED_HOURS",
    )
    session_auto_archive_slack_idle_hours: int = Field(
        default=168, ge=0, le=8760, validation_alias="TASKONAUT_SESSION_AUTO_ARCHIVE_SLACK_IDLE_HOURS",
    )
    session_auto_archive_web_failed_hours: int = Field(
        default=48, ge=0, le=8760, validation_alias="TASKONAUT_SESSION_AUTO_ARCHIVE_WEB_FAILED_HOURS",
    )
    session_auto_archive_web_idle_hours: int = Field(
        default=168, ge=0, le=8760, validation_alias="TASKONAUT_SESSION_AUTO_ARCHIVE_WEB_IDLE_HOURS",
    )
    optional_question_timeout_seconds: int = Field(
        default=90, ge=5, le=900, validation_alias="TASKONAUT_OPTIONAL_QUESTION_TIMEOUT",
    )
    secure_cookies: bool = Field(default=False, validation_alias="TASKONAUT_SECURE_COOKIES")
    telemetry_enabled: bool = Field(default=True, validation_alias="TASKONAUT_TELEMETRY_ENABLED")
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
        metered_key = self.gateway_key.get_secret_value()
        included_key = self.gateway_included_key.get_secret_value()
        if metered_key and included_key and metered_key == included_key:
            raise ValueError("The included-only gateway credential must differ from the metered gateway credential.")
        if budget := self.inference_budget:
            if self.product_mode != "existing" or not self.postgres_url:
                raise ValueError("A standing inference budget requires canonical PostgreSQL product admission.")
            for tariff in budget.tariffs:
                try:
                    route = self.policy_route(tariff.alias)
                except ValueError:
                    raise ValueError("Each budget tariff needs a configured model route.") from None
                if route.included_only:
                    raise ValueError("Included-only routes cannot carry a paid tariff.")
                if tariff.native is not None and tariff.native.model != route.model:
                    raise ValueError("The configured model differs from its protected tariff.")
                if route.protocol == "responses" and budget.reservation(route.alias) is None:
                    raise ValueError("A metered Responses route requires finite provider bounds.")
                if tariff.output_usd_per_million == 0 and (
                    route.decision_bound is None or route.decision_bound.max_input_tokens is None
                ):
                    raise ValueError("A free output tariff requires an input-only Decisions bound.")
        aliases = [route.alias for route in self.model_routes]
        if len(aliases) != len(set(aliases)):
            raise ValueError("Model route aliases must be unique.")
        if aliases and self.default_model not in aliases:
            raise ValueError("The default model must have an explicit route.")
        if review := self.acceptance_review:
            validate_acceptance_review_selection(self, review)
        for route in self.model_routes:
            bound = route.decision_bound
            if bound is None:
                continue
            if bound.max_output_tokens is not None:
                if self.inference_output_limit is not None and (
                    bound.max_output_tokens > self.inference_output_limit
                ):
                    raise ValueError("A Decisions output bound may not exceed the admitted output ceiling.")
            elif budget is not None:
                tariff = budget.tariff(route.alias)
                if tariff is None or tariff.output_usd_per_million != 0:
                    raise ValueError("An input-only Decisions route requires a free output tariff.")
                if bound.max_input_tokens is None or (
                    budget.max_input_tokens is not None and bound.max_input_tokens > budget.max_input_tokens
                ):
                    raise ValueError("A Decisions input bound may not exceed the admitted input ceiling.")
        if aliases and self.default_model:
            default_route = self.policy_route(self.default_model)
            if default_route.protocol != "responses":
                raise ValueError("The default model must use the Responses protocol.")
            if not default_route.selectable:
                raise ValueError("The default model must be offered for new selections.")
        if policy := self.inference_acceptance:
            try:
                route = self.policy_route(policy.selection.model)
            except ValueError:
                raise ValueError("Inference qualification requires a configured model route.") from None
            if route.protocol != "responses":
                raise ValueError("Inference qualification supports only the Responses protocol.")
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
            if policy is not None and policy.output_limit is not None
        ]
        return min(limits) if limits else None

    @property
    def models(self) -> list[str]:
        """The aliases provisioned for this process; never an invented fallback."""
        return [route.alias for route in self._route_table()]

    @property
    def included_routes(self) -> tuple[InferenceRoute, ...]:
        return tuple(route for route in self.model_routes if route.included_only)

    def provision_models(self, ids: tuple[str, ...], *, included_ids: tuple[str, ...] = ()) -> None:
        """Bind the gateway's actual model IDs to the declared route policy.

        An empty route policy exposes each public gateway ID under its own name
        with the closed initial role. A nonempty policy is a strict allowlist:
        only declared routes whose credential catalog lists their model are visible.
        Included-only routes bind to the included credential's catalog, never the
        metered one. Replacing the table keeps one ordered view for the process.
        """
        listed = list(dict.fromkeys(ids))
        if self.model_routes:
            available = set(listed)
            included_available = set(included_ids)
            routes = [
                route for route in self.model_routes
                if route.model in (included_available if route.included_only else available)
            ]
        else:
            routes = [
                InferenceRoute(
                    alias=model, model=model, transport="litellm", roles=DISCOVERED_ROUTE_ROLES,
                )
                for model in listed
            ]
        self._provisioned_routes = tuple(routes)

    def route_for(self, alias: str) -> InferenceRoute:
        for route in self._route_table():
            if route.alias == alias:
                return route
        raise ValueError("Choose an explicitly enabled model route.")

    def policy_route(self, alias: str) -> InferenceRoute:
        """Declared route for offline budget, acceptance and build validation.

        It reads no gateway and authorizes no inference: only provisioned routes
        do that.
        """
        for route in self.model_routes:
            if route.alias == alias:
                return route
        raise ValueError("The route policy declares no model with this alias.")

    def _route_table(self) -> tuple[InferenceRoute, ...]:
        if self._provisioned_routes is None:
            raise ValueError(UNPROVISIONED_MODELS)
        return self._provisioned_routes

    def authorize_model(self, alias: str, role: str) -> InferenceRoute:
        route = self.route_for(alias)
        route.authorize(role)
        return route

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

    def gateway_key_for(self, route: InferenceRoute) -> SecretStr:
        """Select the one credential bound to this route's configured scope."""
        return self.gateway_included_key if route.included_only else self.gateway_key

    def validate_worker(self, *, brokered: bool = False) -> None:
        # Every admitted transport is the LiteLLM gateway, so its endpoint is
        # required before provisioning and does not depend on the model list.
        if not self.gateway_url.strip():
            raise ValueError("Set LITELLM_API_BASE before starting an execution worker.")
        if not self.gateway_key.get_secret_value() and not (
            self.product_mode == "existing" and brokered
        ):
            raise ValueError("Set LITELLM_API_KEY before starting an execution worker.")
        if any(route.included_only for route in self.model_routes) and (
            not self.gateway_included_key.get_secret_value()
            and not (self.product_mode == "existing" and brokered)
        ):
            raise ValueError("Set LITELLM_INCLUDED_API_KEY before starting an execution worker.")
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
