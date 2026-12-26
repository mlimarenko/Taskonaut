import base64
import re
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from taskonaut.inference_routes import InferenceRoute
from taskonaut.identity_config_guard import guarded_configuration_sources
from taskonaut.runner_contracts import PreparedRunnerSlot, RunnerBinding
from taskonaut.settings import validate_runner_configuration
from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .context_budget import ModelContextLimits
from .model_selection import ASTRA_ULTRAFAST


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)

    @classmethod
    def settings_customise_sources(cls, settings_cls, init_settings, env_settings, dotenv_settings, file_secret_settings):
        # This standalone project's explicit .env should not silently inherit an
        # unrelated global gateway key. Containers do not contain the .env file.
        return guarded_configuration_sources(
            init_settings, dotenv_settings, env_settings, file_secret_settings,
        )
    data_dir: Path = Path(".data")
    taskonaut_wazuh_origin: str = ""
    taskonaut_wazuh_ca_file: str = ""

    @model_validator(mode="after")
    def validate_wazuh_origin(self):
        if bool(self.taskonaut_wazuh_origin) != bool(self.taskonaut_wazuh_ca_file):
            raise ValueError("Configure both Wazuh origin and CA file.")
        if self.taskonaut_wazuh_origin:
            origin = self.taskonaut_wazuh_origin
            try:
                url = urlsplit(origin)
                port = url.port
            except ValueError:
                raise ValueError("Invalid Wazuh origin.") from None
            if (url.scheme != "https" or not url.hostname or url.username is not None
                    or url.password is not None or url.path or url.query or url.fragment
                    or port == 0 or origin != origin.lower()
                    or any(c in origin for c in " %\\\r\n\t")):
                raise ValueError("Wazuh origin must be an exact HTTPS origin.")
        return self
    # Release/ownership contracts need these values without importing the new
    # framework into the legacy interpreter. Native validation is stricter at
    # the selected entrypoint; the legacy defaults preserve existing hashes.
    taskonaut_core: Literal["legacy", "pydantic"] = "legacy"
    taskonaut_native_schema: str = ""
    taskonaut_native_task_queue: str = ""
    taskonaut_native_encryption_key: str = Field(default="", repr=False)
    taskonaut_native_key_format: str = ""
    taskonaut_native_object_prefix: str = ""
    taskonaut_native_object_format: str = ""
    taskonaut_worker_deployment: str = Field(default="", pattern=r"^(?:[A-Za-z0-9][A-Za-z0-9_-]{0,127})?$")
    taskonaut_worker_build_id: str = Field(default="", pattern=r"^(?:[A-Za-z0-9][A-Za-z0-9_-]{0,127})?$")
    taskonaut_worker_adoption_bridge: bool = False
    taskonaut_database_url: str = Field(default='', repr=False)
    taskonaut_database_initialize: bool = False
    taskonaut_schema_mode: Literal['auto', 'verify'] = 'auto'
    taskonaut_database_schema: str = Field(default='taskonaut', pattern=r'^taskonaut(?:_[a-z][a-z0-9_]{0,49})?$')
    taskonaut_database_pool_size: int = Field(default=8, ge=1, le=256)
    taskonaut_runtime_role: Literal['standalone', 'coordinator', 'worker', 'broker', 'api'] = 'standalone'
    installation_id: str = Field(default='', validation_alias='TASKONAUT_INSTALLATION_ID')
    taskonaut_separate_broker: bool = False
    taskonaut_coordinator_handoff: bool = False
    temporal_startup_timeout_seconds: float = Field(default=60, ge=1, le=600)
    temporal_worker_activities: int = Field(default=120, ge=1, le=10000)
    temporal_workflow_cache_size: int = Field(default=200, ge=0, le=100000)
    temporal_dispatch_concurrency: int = Field(default=10, ge=1, le=1000)
    temporal_dispatch_batch_size: int = Field(default=200, ge=1, le=10000)
    # Retained for the existing database runtime fingerprint contract.
    sandbox_prepared_pool_size: int = Field(default=0, ge=0, le=20)
    sandbox_prepared_idle_seconds: int = Field(default=300, ge=30, le=3600)
    bundled_skills_enabled: bool = True

    @model_validator(mode='after')
    def worker_deployment_identity(self) -> Settings:
        if bool(self.taskonaut_worker_deployment) != bool(self.taskonaut_worker_build_id):
            raise ValueError('Worker deployment name and build ID must be configured together.')
        if self.taskonaut_worker_adoption_bridge and (
            self.taskonaut_core != 'pydantic' or not self.taskonaut_worker_deployment
            or self.taskonaut_runtime_role == 'standalone'
        ):
            raise ValueError('Worker adoption bridging requires a distributed native role and a worker version.')
        return self

    @model_validator(mode='after')
    def database_backend(self):
        if self.taskonaut_schema_mode == 'verify' and not self.taskonaut_database_url:
            raise ValueError('TASKONAUT_SCHEMA_MODE=verify requires PostgreSQL.')
        if self.temporal_enabled and self.checkpoint_dir and (
                not self.object_storage_bucket or not self.encryption_key or not self.session_secret):
            raise ValueError('Temporal with CHECKPOINT_DIR requires shared object storage and explicit '
                             'ENCRYPTION_KEY and SESSION_SECRET; periodic SQLite backups do not preserve workflow payloads.')
        if self.taskonaut_database_url:
            if urlsplit(self.taskonaut_database_url).scheme not in {'postgresql', 'postgres'}:
                raise ValueError('TASKONAUT_DATABASE_URL must be a Postgres connection URL.')
            if self.checkpoint_dir:
                raise ValueError('SQLite CHECKPOINT_DIR cannot be used with Postgres; use database backups and retain durable file storage.')
        if self.taskonaut_runtime_role != 'standalone':
            if not self.taskonaut_database_url or not self.temporal_enabled:
                raise ValueError('Distributed roles require PostgreSQL and Temporal.')
            if not self.object_storage_bucket or not self.session_secret or not self.encryption_key:
                raise ValueError('Distributed roles require shared object storage and explicit SESSION_SECRET and ENCRYPTION_KEY.')
        if self.taskonaut_runtime_role == 'api' and (self.taskonaut_schema_mode != 'verify' or not self.taskonaut_separate_broker):
            raise ValueError('API replicas require TASKONAUT_SCHEMA_MODE=verify and TASKONAUT_SEPARATE_BROKER=true.')
        if self.taskonaut_coordinator_handoff and (self.taskonaut_schema_mode != 'verify'
                or not self.taskonaut_separate_broker or not self.temporal_enabled):
            raise ValueError('Coordinator handoff requires verified schema, Temporal and a separate broker.')
        if self.taskonaut_runtime_role == 'broker' and not self.taskonaut_separate_broker:
            raise ValueError('The broker role requires TASKONAUT_SEPARATE_BROKER=true on every cluster process.')
        if self.taskonaut_separate_broker and self.taskonaut_runtime_role == 'standalone':
            raise ValueError('A separate broker requires coordinator and worker roles.')
        return self

    attachment_storage_limit_mb: int = Field(default=256, ge=50, le=100000)
    media_share_storage_limit_mb: int = Field(default=1024, ge=64, le=100000)
    media_share_receipt_limit: int = Field(default=4096, ge=128, le=100000)
    object_storage_bucket: str = ''
    object_storage_endpoint: str = ''
    object_storage_region: str = 'us-east-1'
    object_storage_prefix: str = 'taskonaut'
    object_storage_access_key_id: str = Field(default='', repr=False)
    object_storage_secret_access_key: str = Field(default='', repr=False)
    object_storage_session_token: str = Field(default='', repr=False)
    checkpoint_dir: Path | None = None
    modal_volume_name: str = ""
    trust_modal_proxy: bool = False
    trusted_proxy_hops: int = Field(default=0, ge=0, le=5)
    # Maintenance commands also need the private service's origin; they don't
    # inherit the environment updates performed inside the server process.
    public_url: str = Field(default='http://127.0.0.1:8787',
                            validation_alias=AliasChoices('TASKONAUT_PUBLIC_URL', 'PUBLIC_URL', 'public_url'))
    cloudflare_access_team_domain: str = ''
    cloudflare_access_audience: str = ''
    cloudflare_access_broker_audience: str = ''
    cloudflare_access_client_id: str = Field(default='', repr=False)
    cloudflare_access_client_secret: str = Field(default='', repr=False)
    cloudflare_access_webhook_paths: list[str] = Field(default_factory=list)
    cloudflare_access_login: bool = False

    @model_validator(mode='after')
    def validate_cloudflare_access(self):
        values = (self.cloudflare_access_team_domain, self.cloudflare_access_audience,
                  self.cloudflare_access_broker_audience)
        if any(values) and not all(values):
            raise ValueError('Configure the Cloudflare team domain and both application audiences together.')
        if self.cloudflare_access_login and (not all(values) or not self.organization_domains() or not self.organization_admins()
                or any(not self.organization_identity_allowed(email) for email in self.organization_admins())):
            raise ValueError('Access sign-in requires Cloudflare Access, allowed work domains and administrator emails.')
        if self.cloudflare_access_team_domain:
            if not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.cloudflareaccess\.com', values[0]):
                raise ValueError('Use the Cloudflare team hostname without a scheme or path.')
            if values[1] == values[2]:
                raise ValueError('Employee and broker Access applications must have different audiences.')
            origin = urlsplit(self.public_url)
            if (origin.scheme != 'https' or not origin.hostname or origin.username or origin.password
                    or origin.path not in {'', '/'} or origin.query or origin.fragment
                    or any(char in self.public_url for char in '\r\n')):
                raise ValueError('Cloudflare Access requires an HTTPS PUBLIC_URL origin without a path or credentials.')
        credentials = (self.cloudflare_access_client_id, self.cloudflare_access_client_secret)
        if any(credentials) and (not all(credentials) or not all(values)):
            raise ValueError('Configure both broker service credentials and Cloudflare Access.')
        if any('\r' in value or '\n' in value for value in (*values, *credentials)):
            raise ValueError('Cloudflare configuration cannot contain line breaks.')
        if any(not re.fullmatch(r'/hooks/automations/[0-9a-f]{32}(?:/[a-z][a-z0-9_-]*)?', path)
               for path in self.cloudflare_access_webhook_paths):
            raise ValueError('Only exact automation webhook paths can be exempted from Access.')
        return self

    def broker_environment(self, token: str) -> dict[str, str]:
        # Explicit empty values remove stale credentials on reused sandboxes.
        return {'WORKSPACE_RUN_TOKEN': token,
                'WORKSPACE_ACCESS_ORIGIN': self.public_url.rstrip('/') if self.cloudflare_access_client_id else '',
                'WORKSPACE_ACCESS_CLIENT_ID': self.cloudflare_access_client_id,
                'WORKSPACE_ACCESS_CLIENT_SECRET': self.cloudflare_access_client_secret}

    auth_login_policy_bootstrap: Literal['local', 'sso', 'both'] | None = None
    oidc_issuer: str = ""
    oidc_client_id: str = ""
    oidc_client_secret: str = Field(default="", repr=False)
    oidc_allowed_endpoint_origins: list[str] = Field(default_factory=list)
    oidc_display_name: str = Field(default="Organization", min_length=1, max_length=80)
    # One explicit, non-admin machine principal. The exact service-account client
    # and subject bind the short-lived RFC 9068 access token; the canonical user
    # row is provisioned separately and can never be an administrator account.
    oidc_machine_client_id: str = Field(default="", max_length=256)
    oidc_machine_audience: str = Field(default="", max_length=256)
    oidc_machine_subject: str = Field(default="", max_length=255)
    oidc_machine_user_id: str = Field(default="", max_length=512)
    organization_allowed_domains: str = ""
    organization_allowed_emails: str = Field(default="", max_length=16384)
    organization_admin_emails: str = ""

    @field_validator('organization_allowed_emails')
    @classmethod
    def validate_organization_allowed_emails(cls, value: str) -> str:
        if any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError('Organization allowed emails cannot contain control characters.')
        if not value.strip():
            return ''
        emails = [email.strip().lower() for email in value.split(',')]
        if any('*' in email or '?' in email or not cls.organization_email_valid(email) for email in emails):
            raise ValueError('Organization allowed emails must be exact email addresses separated by commas.')
        return ','.join(sorted(set(emails)))

    @model_validator(mode='after')
    def validate_organization_email_policy(self):
        if self.organization_allowed_emails and (
            not self.organization_domains()
            or any(not self.organization_identity_allowed(email) for email in self.organization_admins())
        ):
            raise ValueError('Exact email restrictions require organization domains and must allow every explicit administrator.')
        return self

    @model_validator(mode='after')
    def validate_oidc_machine(self):
        machine = (self.oidc_machine_client_id, self.oidc_machine_audience,
                   self.oidc_machine_subject, self.oidc_machine_user_id)
        if not any(machine):
            return self
        if not all(machine) or not self.oidc_enabled():
            raise ValueError('Configure the machine client, audience, subject and canonical user together with OIDC.')
        if not re.fullmatch(r"machine:[0-9a-f]{64}", self.oidc_machine_user_id):
            raise ValueError('The machine principal must use a machine: canonical user ID.')
        if self.oidc_machine_client_id == self.oidc_client_id:
            raise ValueError('The machine client must be a separate non-browser client.')
        if any(any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value) for value in machine):
            raise ValueError('Machine identity bindings cannot contain control characters or spaces.')
        return self

    @model_validator(mode='after')
    def validate_oidc(self):
        values = (self.oidc_issuer, self.oidc_client_id, self.oidc_client_secret,
                  self.oidc_allowed_endpoint_origins)
        if any(values):
            if not all(values):
                raise ValueError('Configure OIDC issuer, client credentials and allowed endpoint origins together.')
            if self.cloudflare_access_login:
                raise ValueError('OIDC sign-in cannot be combined with Access login.')
            self.validate_oidc_url(self.oidc_issuer)
            for origin in self.oidc_allowed_endpoint_origins:
                parsed = urlsplit(origin)
                if parsed.path or self.validate_oidc_url(origin) != origin:
                    raise ValueError('OIDC endpoint origins must be HTTPS origins without a path.')
            if self.validate_oidc_url(self.oidc_issuer) not in self.oidc_allowed_endpoint_origins:
                raise ValueError('Explicitly allow the OIDC issuer origin.')
            if (not self.organization_domains() or not self.organization_admins()
                    or any(not self.organization_identity_allowed(email)
                           for email in self.organization_admins())):
                raise ValueError('Configure organization domains and administrator emails within those domains.')
        return self

    @staticmethod
    def validate_oidc_url(value: str) -> str:
        parsed = urlsplit(value)
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.username is not None or parsed.password is not None
                or '?' in value or '#' in value or len(value) > 2048
                or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value)
                or '\\' in value):
            raise ValueError('OIDC endpoints must use explicit HTTPS URLs without credentials, queries or fragments.')
        # Accessing port also rejects malformed ports.
        port = parsed.port
        host = parsed.hostname
        if ':' in host:
            host = '[' + host + ']'
        return 'https://' + host + (f':{port}' if port and port != 443 else '')
    organization_name: str = Field(default="Internal team", min_length=1, max_length=80)
    session_secret: str = ""
    encryption_key: str = ""
    litellm_api_base: str = ""
    litellm_api_key: str = ""
    litellm_included_api_key: str = Field(default="", repr=False)
    litellm_spend_recovery_enabled: bool = True
    litellm_spend_recovery_base: str = ""

    @field_validator("litellm_spend_recovery_base")
    @classmethod
    def validate_spend_recovery_base(cls, value: str) -> str:
        if not value:
            return ""
        if (len(value) > 2048 or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value)
                or any(char in value for char in ("?", "#", "\\", "%"))):
            raise ValueError("Spend recovery requires an explicit origin without credentials, path, query or fragment.")
        parsed = urlsplit(value)
        host, port = parsed.hostname, parsed.port
        if (not host or parsed.username is not None or parsed.password is not None
                or parsed.path not in ("", "/") or port == 0
                or (parsed.scheme != "https"
                    and not (parsed.scheme == "http" and host.endswith((".svc", ".svc.cluster.local"))))):
            raise ValueError("Spend recovery requires an HTTPS origin or an HTTP Kubernetes service origin.")
        return value.rstrip("/")

    model_context_limits: dict[str, ModelContextLimits] = Field(default_factory=dict)
    session_titles_enabled: bool = True
    session_title_model: str = Field(default="openai/gpt-4.1-nano", min_length=1, max_length=200)
    session_title_timeout_seconds: float = Field(default=8, ge=0.1, le=60)
    session_title_concurrency: int = Field(default=2, ge=1, le=8)
    session_title_backfill_limit: int = Field(default=50, ge=0, le=128)
    repository_context_enabled: bool = True
    repository_context_refresh_seconds: int = Field(default=900, ge=60, le=86400)
    skill_learning_enabled: bool = True
    skill_learning_model: str = Field(default='', max_length=200)
    skill_learning_idle_seconds: float = Field(default=60, ge=0, le=3600)
    skill_learning_timeout_seconds: float = Field(default=60, ge=1, le=180)
    audio_transcription_model: str = "gpt-transcribe"
    audio_transcription_prompt: str = Field(default="", max_length=800)
    # Separate destination/key; enabling traces never reroutes inference.
    litellm_trace_endpoint: str = Field(default="", repr=False)
    litellm_trace_api_key: str = Field(default="", repr=False)
    lens_feedback_endpoint: str = ""
    lens_feedback_api_key: str = Field(default="", repr=False)
    raindrop_trace_endpoint: str = "https://api.raindrop.ai/v1/traces"
    raindrop_write_key: str = ""
    raindrop_project_id: str = ""
    langfuse_base_url: str = "https://us.cloud.langfuse.com"
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""
    langfuse_tracing_environment: str = Field(default="development", min_length=1, max_length=40,
                                             pattern=r"^[a-z0-9_-]+$")
    trace_environment: str = Field(default="development", min_length=1, max_length=40,
                                   pattern=r"^[a-z0-9_-]+$")
    taskonaut_build_sha: str = ""
    langsmith_endpoint: str = "https://api.smith.langchain.com"
    langsmith_api_key: str = ""
    # No installed Langsmith project identity exists; require an explicit one.
    langsmith_project: str = ""
    langsmith_workspace_id: str = ""
    braintrust_api_url: str = "https://api.braintrust.dev"
    braintrust_api_key: str = ""
    # Braintrust selects its destination per request; never guess a parent.
    braintrust_parent: str = ""
    agent_model: str = Field(default='', validation_alias=AliasChoices('TASKONAUT_MODEL', 'AGENT_MODEL', 'agent_model'))
    model_routes: list[InferenceRoute] = Field(
        default_factory=list, max_length=256, validation_alias=AliasChoices('TASKONAUT_MODEL_ROUTES', 'model_routes'),
    )

    @model_validator(mode='after')
    def validate_model_routes(self):
        if self.model_routes:
            aliases = [route.alias for route in self.model_routes]
            if len(aliases) != len(set(aliases)) or self.agent_model not in aliases:
                raise ValueError('Model routes require unique aliases and an explicitly routed default model.')
        return self
    agent_harness: str = 'deepagents-temporal'
    # Exact saved model IDs must opt in; no model name is assumed to support it.
    native_web_search_models: list[str] = Field(default_factory=list)
    sandbox_provider: Literal['runner'] = 'runner'
    runner_bindings: list[RunnerBinding] = Field(default_factory=list, max_length=256, validation_alias='TASKONAUT_RUNNER_BINDINGS')
    taskonaut_runner_capacity: list[PreparedRunnerSlot] = Field(default_factory=list, max_length=256, validation_alias='TASKONAUT_RUNNER_CAPACITY')
    runner_identity_token_file: Path | None = Field(default=None, validation_alias='TASKONAUT_RUNNER_IDENTITY_TOKEN_FILE')
    runner_public_readiness_file: Path | None = Field(default=None, validation_alias='TASKONAUT_RUNNER_PUBLIC_READINESS_FILE')
    @model_validator(mode='after')
    def runner_configuration(self):
        validate_runner_configuration(self.runner_bindings, self.taskonaut_runner_capacity)
        return self
    substrate_api_url: str = ''
    substrate_router_url: str = ''
    substrate_api_token: str = ''
    substrate_token_file: str = ''
    substrate_ca_cert: str = ''
    substrate_atespace: str = 'taskonaut'
    substrate_template: str = 'taskonaut'
    substrate_signing_key: str = ''
    substrate_egress_hosts: str = '*'
    modal_token_id: str = ""
    modal_token_secret: str = ""
    modal_app_name: str = "hermes-workspace"
    # Billing reports require Modal Team/Enterprise access. Additional objects
    # (e.g. dedicated Volumes) must belong only to Taskonaut.
    modal_billing_enabled: bool = False
    modal_billing_object_ids: str = ''
    # Separate billing permission; never reuse the namespace worker key implicitly.
    temporal_billing_api_key: str = ''

    auto_prepare_repositories: bool = True
    hermes_revision: str = "7968c72a3cb80beaae51948378944dd6e3423b96"
    # Zero means unlimited. A positive value caps active and warm sandboxes.
    max_concurrent_runs: int = Field(default=0, ge=0)
    max_pending_runs: int = Field(default=1000, ge=100)
    max_parallel_agents: int = Field(default=100, ge=1)
    swarm_models: str = ''
    # Zero means unlimited. A positive value bounds broker response buffers.
    max_concurrent_model_requests: int = Field(default=0, ge=0)
    # Zero means no overall response deadline or iteration cap.
    run_timeout_seconds: int = Field(default=0, ge=0, le=82800)
    snapshot_timeout_seconds: int = Field(default=180, ge=10, le=900)
    max_agent_iterations: int = Field(default=0, ge=0)
    sandbox_rotation_seconds: int = Field(default=82800, ge=60, le=82800)
    sandbox_idle_seconds: int = Field(default=300, ge=0, le=3600)
    codex_runtime_reuse: bool = True
    independent_agent_runtime: bool = True
    temporal_enabled: bool = False
    maintenance_drain: bool = False
    temporal_address: str = "localhost:7233"
    temporal_namespace: str = "default"
    temporal_api_key: str = ""
    temporal_tls: bool = True
    temporal_task_queue: str = "taskonaut-original-v1"
    temporal_checkpoint_seconds: int = Field(default=600, ge=30, le=3600)
    startup_recovery_seconds: int = Field(default=600, ge=30, le=3600)
    transport_recovery_seconds: int = Field(default=600, ge=30, le=3600)
    demo_step_seconds: float = Field(default=0.8, ge=0, le=10)
    linear_client_id: str = ""
    linear_client_secret: str = ""
    slack_client_id: str = ""
    slack_client_secret: str = ""
    slack_signing_secret: str = ""
    slack_bot_enabled: bool = False
    slack_thread_chat_enabled: bool = True
    slack_dm_enabled: bool = True
    slack_identity_linking_enabled: bool = True
    # Comma-separated Slack user IDs, or * for all users in the installed team.
    # Empty disables inbound sessions even when the bot is installed.
    slack_session_users: str = ""
    notion_client_id: str = ""
    notion_client_secret: str = ""
    # Public native MCP client: the exact resource ends in /mcp; no secret or DCR.
    glitchtip_client_id: str = ""
    glitchtip_mcp_url: str = ""

    @model_validator(mode='after')
    def maintenance_requires_durability(self):
        if self.maintenance_drain and not self.temporal_enabled:
            raise ValueError('Maintenance draining requires Temporal to preserve queued work.')
        return self

    @model_validator(mode='after')
    def object_storage_credentials(self):
        if bool(self.object_storage_access_key_id) != bool(self.object_storage_secret_access_key):
            raise ValueError('Set both object-storage access key and secret key, or leave both empty for the AWS credential chain.')
        if self.object_storage_session_token and not self.object_storage_access_key_id:
            raise ValueError('An object-storage session token requires its access key and secret key.')
        return self

    @field_validator('object_storage_bucket')
    @classmethod
    def validate_object_bucket(cls, value):
        if value and not re.fullmatch(r'[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]', value):
            raise ValueError('Use an S3-compatible bucket name.')
        return value

    @field_validator('object_storage_prefix')
    @classmethod
    def validate_object_prefix(cls, value):
        if not re.fullmatch(r'[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*', value) or len(value) > 200:
            raise ValueError('Use a nonempty object prefix containing letters, numbers, hyphens, underscores and slashes.')
        return value

    @field_validator('object_storage_endpoint')
    @classmethod
    def validate_object_endpoint(cls, value):
        from urllib.parse import urlsplit
        if not value:
            return value
        parsed = urlsplit(value)
        local = parsed.hostname in {'127.0.0.1', 'localhost', '::1'}
        if (not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment or
                parsed.path not in {'', '/'} or (parsed.scheme != 'https' and not (local and parsed.scheme == 'http'))):
            raise ValueError('Use an HTTPS object-storage endpoint without credentials or a path. HTTP is allowed only on loopback for testing.')
        _ = parsed.port
        return value.rstrip('/')

    @field_validator('modal_billing_object_ids')
    @classmethod
    def billing_objects(cls, value):
        items = sorted(set(x.strip() for x in value.split(',') if x.strip()))
        if len(items) > 100 or any(not re.fullmatch(r'[A-Za-z0-9-]{1,100}', item) for item in items):
            raise ValueError('Use at most 100 comma-separated Modal object IDs.')
        return ','.join(items)

    @field_validator('taskonaut_build_sha')
    @classmethod
    def validate_build_sha(cls, value: str) -> str:
        if value and not re.fullmatch(r'(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})', value):
            raise ValueError('TASKONAUT_BUILD_SHA must be a full 40- or 64-character hexadecimal commit ID.')
        return value.lower()

    @model_validator(mode='after')
    def validate_lens_pair(self):
        from taskonaut.lens_config import validate_lens_pair
        validate_lens_pair(self.litellm_trace_endpoint, self.litellm_trace_api_key)
        return self

    @field_validator('raindrop_trace_endpoint')
    @classmethod
    def validate_trace_endpoint(cls, value):
        from urllib.parse import urlsplit
        parsed = urlsplit(value)
        if value and (parsed.scheme != 'https' or not parsed.hostname or parsed.username or
                      parsed.password or parsed.query or parsed.fragment or not parsed.path.endswith('/v1/traces')):
            raise ValueError('Use an HTTPS trace endpoint ending in /v1/traces, without credentials or query parameters.')
        return value

    @field_validator('lens_feedback_endpoint')
    @classmethod
    def validate_lens_feedback_endpoint(cls, value):
        parsed = urlsplit(value)
        if value and (parsed.scheme != 'https' or not parsed.hostname or parsed.username or
                      parsed.password or parsed.query or parsed.fragment or
                      not parsed.path.endswith('/lens/feedback')):
            raise ValueError('Use an HTTPS feedback endpoint ending in /lens/feedback, without credentials or query parameters.')
        return value

    def lens_feedback_target(self) -> tuple[str, dict[str, str]] | None:
        endpoint = self.lens_feedback_endpoint
        if not endpoint and self.litellm_trace_endpoint:
            parsed = urlsplit(self.litellm_trace_endpoint)
            endpoint = f'{parsed.scheme}://{parsed.netloc}/lens/feedback'
        api_key = self.lens_feedback_api_key or self.litellm_trace_api_key
        if not endpoint or not api_key:
            return None
        return endpoint, {'Authorization': 'Bearer ' + api_key}

    @field_validator('langfuse_base_url', 'langsmith_endpoint', 'braintrust_api_url')
    @classmethod
    def validate_langfuse_base_url(cls, value):
        from urllib.parse import urlsplit
        parsed = urlsplit(value)
        if value and (parsed.scheme != 'https' or not parsed.hostname or parsed.username or
                      parsed.password or parsed.query or parsed.fragment):
            raise ValueError('Use an HTTPS tracing base URL without credentials or query parameters.')
        return value.rstrip('/')

    @field_validator('langsmith_project', 'langsmith_workspace_id', 'braintrust_parent')
    @classmethod
    def validate_trace_header(cls, value):
        if len(value) > 200 or any(ord(c) < 32 or ord(c) > 126 for c in value):
            raise ValueError('Trace routing headers must be at most 200 printable ASCII characters.')
        return value.strip()

    @field_validator('braintrust_parent')
    @classmethod
    def validate_braintrust_parent(cls, value):
        if value and not re.fullmatch(r'(project_id|project_name):\S[^\r\n]*', value):
            raise ValueError('Use project_id:<id> or project_name:<name> for Braintrust traces.')
        return value

    def trace_destinations(self) -> list[tuple[str, str, dict[str, str]]]:
        """(outbox table, endpoint, headers) for each configured trace receiver."""
        destinations = []
        if self.litellm_trace_endpoint and self.litellm_trace_api_key:
            destinations.append(('trace_outbox', self.litellm_trace_endpoint,
                                 {'Authorization': 'Bearer ' + self.litellm_trace_api_key}))
        if self.raindrop_trace_endpoint and self.raindrop_write_key:
            project = {'X-Raindrop-Project-Id': self.raindrop_project_id} if self.raindrop_project_id else {}
            destinations.append(('trace_outbox_raindrop', self.raindrop_trace_endpoint,
                                 {'Authorization': 'Bearer ' + self.raindrop_write_key, **project}))
        if self.langfuse_base_url and self.langfuse_public_key and self.langfuse_secret_key:
            credentials = base64.b64encode(f'{self.langfuse_public_key}:{self.langfuse_secret_key}'.encode()).decode()
            destinations.append(('trace_outbox_langfuse', self.langfuse_base_url + '/api/public/otel/v1/traces',
                                 {'Authorization': 'Basic ' + credentials, 'x-langfuse-ingestion-version': '4'}))
        if self.langsmith_endpoint and self.langsmith_api_key and self.langsmith_project:
            headers = {'x-api-key': self.langsmith_api_key, 'Langsmith-Project': self.langsmith_project}
            if self.langsmith_workspace_id:
                headers['X-Tenant-Id'] = self.langsmith_workspace_id
            destinations.append(('trace_outbox_langsmith', self.langsmith_endpoint + '/otel/v1/traces', headers))
        if self.braintrust_api_url and self.braintrust_api_key and self.braintrust_parent:
            destinations.append(('trace_outbox_braintrust', self.braintrust_api_url + '/otel/v1/traces',
                                 {'Authorization': 'Bearer ' + self.braintrust_api_key,
                                  'x-bt-parent': self.braintrust_parent}))
        return destinations

    @field_validator('run_timeout_seconds')
    @classmethod
    def validate_run_timeout(cls, value):
        if 0 < value < 120:
            raise ValueError('Use 0 for no response deadline, or at least 120 seconds.')
        return value

    def oidc_enabled(self) -> bool:
        return bool(self.oidc_issuer and self.oidc_client_id and self.oidc_client_secret)

    def allowed_models(self) -> list[str]:
        """Explicit route aliases only; no catalogue entry is implied."""
        if self.model_routes:
            return [route.alias for route in self.model_routes]
        return [self.agent_model] if self.agent_model else []

    @field_validator('agent_harness')
    @classmethod
    def valid_harness(cls, value):
        from .harnesses import resolve
        return resolve(value).id

    def default_harness(self, value: str | None = None) -> str:
        """All new model selections use the durable engine by default."""
        model = self.resolve_model(value)
        if model == ASTRA_ULTRAFAST and self.agent_harness != 'deepagents-temporal':
            return 'codex'  # Compatibility for explicitly configured legacy harnesses.
        return self.agent_harness

    def harness_model(self, harness: str, value: str | None = None) -> str:
        from .harnesses import validate_harness
        model = self.resolve_model(value)
        validate_harness(harness, model)
        return model

    def resolve_model(self, value: str | None = None, fallback: str = '') -> str:
        """Accept only an exact configured alias; never translate a name."""
        selected = value if value is not None else fallback or self.agent_model
        if not selected:
            raise ValueError('Select an explicitly configured model route.')
        if selected not in self.allowed_models():
            raise ValueError('Choose an explicitly enabled model route.')
        return selected

    def model_choices(self) -> list[dict[str, str]]:
        labels = {route.alias: route.label or route.alias for route in self.model_routes}
        return [{'id': model, 'name': labels.get(model, model)} for model in self.allowed_models()]

    def organization_domains(self) -> set[str]:
        return {value.strip().lower() for value in self.organization_allowed_domains.split(",") if value.strip()}

    @staticmethod
    def organization_email_valid(email: str) -> bool:
        if len(email) > 254 or not re.fullmatch(
            r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@"
            r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)*",
            email,
        ):
            return False
        local, domain = email.rsplit('@', 1)
        return (len(local) <= 64 and not local.startswith('.') and not local.endswith('.')
                and '..' not in local and all(len(label) <= 63 for label in domain.split('.')))

    def organization_emails(self) -> set[str]:
        return {value.strip().lower() for value in self.organization_allowed_emails.split(',') if value.strip()}

    def organization_identity_allowed(self, email: str) -> bool:
        if not isinstance(email, str):
            return False
        email = email.strip().lower()
        return (self.organization_email_valid(email)
                and email.rpartition('@')[2] in self.organization_domains()
                and (not self.organization_allowed_emails or email in self.organization_emails()))

    def organization_admins(self) -> set[str]:
        return {value.strip().lower() for value in self.organization_admin_emails.split(",") if value.strip()}

    @field_validator('substrate_api_url', 'substrate_router_url')
    @classmethod
    def substrate_endpoint(cls, value):
        from urllib.parse import urlsplit
        parsed = urlsplit(value)
        if value and (not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment
                      or parsed.path not in ('', '/') or (parsed.scheme != 'https' and not
                      (parsed.scheme == 'http' and parsed.hostname in {'localhost', '127.0.0.1', '::1'}))):
            raise ValueError('Use an HTTPS origin, or HTTP on loopback for a local port-forward.')
        return value.rstrip('/')

    @field_validator('substrate_atespace', 'substrate_template')
    @classmethod
    def substrate_name(cls, value):
        if value and not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', value):
            raise ValueError('Use a lowercase Substrate resource name, at most 63 characters.')
        return value

    @field_validator('substrate_signing_key')
    @classmethod
    def substrate_key(cls, value):
        if value:
            from app.substrate_protocol import private_key
            private_key(value)
        return value

    @field_validator('substrate_egress_hosts')
    @classmethod
    def substrate_hosts(cls, value):
        hosts = [host.strip() for host in value.split(',') if host.strip()]
        if not hosts:
            raise ValueError('Enter at least one outbound hostname pattern.')
        return ','.join(hosts)

    def missing_cloud(self, provider=None) -> list[str]:
        required = {'LITELLM_API_BASE': self.litellm_api_base, 'LITELLM_API_KEY': self.litellm_api_key,
                    'AGENT_MODEL': self.agent_model}
        if self.default_harness() == 'deepagents-temporal':
            required['TEMPORAL_ENABLED'] = self.temporal_enabled
        return [key for key, value in required.items() if not value]
