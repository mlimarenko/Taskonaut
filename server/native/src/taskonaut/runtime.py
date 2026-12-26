"""Trusted process resources. Workflows call only the registered native agent."""

from contextlib import suppress
from typing import TYPE_CHECKING

from pydantic_ai import Agent, DeferredToolRequests
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.durable_exec.temporal import PydanticAIPlugin, TemporalDurability
from pydantic_ai.models import Model
from temporalio.client import Client

from .agent import inference_models, make_agent
from .contracts import RunScope
from .database import Database
from .gateway_catalog import GatewayCatalogError, fetch_gateway_models
from .inference_routes import InferenceRoute
from .security import Security
from .settings import Settings
from .storage import ObjectStore, encrypted_converter
from .stores import NativeStores
from .structured_logging import exception_evidence, log_event
from .telemetry import CorrelationTracing

if TYPE_CHECKING:
    from .notification_delivery import NotificationDeliveryService
    from .product_automations import ProductAutomationService
    from .product_billing_routes import ProductBillingService
    from .product_config import ProductConfig
    from .product_connections import ProductConnections
    from .product_continuation import ProductContinuationService
    from .product_continuation_workspace import ProductWorkspaceCompatibility
    from .product_drain import ProductDrainService
    from .product_inference import ProductInferenceService
    from .product_resources import ProductResources
    from .product_secrets import ProductSecrets
    from .product_skill_catalog import ProductSkillCatalog
    from .product_slack import ProductSlack


class Runtime:
    def __init__(self, settings: Settings, *, product_config: ProductConfig | None = None):
        if settings.product_mode == "existing" and product_config is None:
            from .product_config import load_product_config
            product_config = load_product_config()
            if product_config is None or product_config.product_mode != "existing":
                raise ValueError("Existing product mode requires explicit TASKONAUT_CORE=pydantic configuration.")
        if product_config is not None:
            if product_config.product_mode == "existing":
                from .product_deployment import require_startable
                # Also fence direct ASGI factories, not just the CLI/Render
                # selector. Constructing Runtime cannot bypass role admission.
                require_startable(product_config)
            settings = Settings.model_validate({**settings.model_dump(), **product_config.native_overrides()})
        self.product_config = product_config
        self.settings = settings
        self.security = Security(settings.master_key)
        self.objects = ObjectStore(settings, self.security)
        self.database = Database(settings, self.security)
        self.database.graphs.live_model_routes = self.visible_model_routes
        from .artifact_materialization import ArtifactMaterialization
        self.artifact_materialization = ArtifactMaterialization(self)
        self.database.artifact_materialization = self.artifact_materialization
        self.stores = NativeStores(settings)
        self.product: ProductResources | None = None
        if product_config is not None and product_config.product_mode == "existing":
            from .product_resources import ProductResources
            self.product = ProductResources(product_config.legacy_settings(), self.database.engine)
        self.product_identity = self.product.identity if self.product else None
        self.product_history = self.product.history if self.product else None
        self.product_files = self.product.files if self.product else None
        self.product_settings = self.product.settings if self.product else None
        self.product_engine = self.product.engine if self.product else None
        self.database.product_identity = self.product_identity
        self.product_billing: ProductBillingService | None = None
        self.product_automations: ProductAutomationService | None = None
        self.product_connections: ProductConnections | None = None
        self.product_inference: ProductInferenceService | None = None
        self.product_slack: ProductSlack | None = None
        self.product_skill_catalog: ProductSkillCatalog | None = None
        self.product_secrets: ProductSecrets | None = None
        self.product_notifications: NotificationDeliveryService | None = None
        self.product_automation_events = None
        self.product_workspace: ProductWorkspaceCompatibility | None = None
        self.product_continuations: ProductContinuationService | None = None
        self.product_drain: ProductDrainService | None = None
        if self.product is not None:
            from .notification_delivery import NotificationDeliveryService
            from .product_automations import ProductAutomationService
            from .product_billing_routes import ProductBillingService
            from .product_connections import ProductConnections
            from .product_continuation import ProductContinuationService
            from .product_continuation_workspace import ProductWorkspaceCompatibility
            from .product_inference import ProductInferenceService
            from .product_secrets import ProductSecrets
            from .product_skill_catalog import ProductSkillCatalog
            from .product_slack import ProductSlack, ProductSlackAuthority
            self.product_connections = ProductConnections(self.product, self.database)
            self.database.product_connections = self.product_connections
            if self.product_config is not None:
                from .runner_probe import remote_probe_for_role

                self.database.graphs.remote_runner_probe = remote_probe_for_role(
                    self.product_config.role, settings.installation_id, self.product.settings.session_secret,
                )
            from .source_captures import SourceCaptures
            self.product_connections.source_captures = SourceCaptures(self.database, self.objects, self.product_connections)
            self.product_workspace = ProductWorkspaceCompatibility(self)
            self.product_continuations = ProductContinuationService(self, workspace=self.product_workspace)
            self.product_inference = ProductInferenceService.from_runtime(self)
            self.database.product_inference = self.product_inference
            self.product.identity.slack_authority = ProductSlackAuthority(self.product.identity)
            self.product_slack = ProductSlack(self)
            self.product_skill_catalog = ProductSkillCatalog(self.product.identity)
            self.product_secrets = ProductSecrets(self)
            self.product_notifications = NotificationDeliveryService(self)
            self.product_billing = ProductBillingService.from_runtime(self)
            self.product_automations = ProductAutomationService.from_runtime(self)
            self.product_automation_events = self.product_automations.events if self.product_automations else None
            if self.product_config is not None and self.product_config.role != "standalone":
                from .product_drain import ProductDrainService
                self.product_drain = ProductDrainService.from_runtime(self)
                self.database.product_drain = self.product_drain
        self.client: Client | None = None
        from .skill_invocations import SkillInvocations
        from .slack_activity import SlackActivityService
        from .work_progress import WorkProgress
        self.skill_invocations = SkillInvocations(self)
        self.work_progress = WorkProgress(self)
        self.slack_activity = SlackActivityService(self)
        self.agent: Agent[RunScope, str | DeferredToolRequests]
        self.acceptance_agent: Agent[RunScope, str | DeferredToolRequests]
        self.durability: TemporalDurability[RunScope]
        self.models: dict[str, Model] = {}
        self._models_owned = False
        self._catalog_injected = False
        self._catalog_unavailable = False
        from .lens import Lens
        self.lens = Lens(settings)
        self.database.tracer = self.lens.tracer

    async def _gateway_model_ids(self) -> tuple[str, ...]:
        if (
            self.product_config is not None and self.product_config.role == "worker"
            and self.product_inference is not None and self.product_inference.remote
            and not self.settings.gateway_key
        ):
            from .catalog_provisioning import read_provisioned_models
            return read_provisioned_models(self.settings)
        if not self.settings.gateway_url and not self.settings.gateway_key:
            return ()
        return await fetch_gateway_models(self.settings.gateway_url, self.settings.gateway_key)

    async def _included_gateway_model_ids(self) -> tuple[str, ...]:
        if not getattr(self.settings, "included_routes", ()):
            return ()
        if (
            self.product_config is not None and self.product_config.role == "worker"
            and self.product_inference is not None and self.product_inference.remote
            and not self.settings.gateway_included_key
        ):
            from .catalog_provisioning import read_provisioned_included_models
            return read_provisioned_included_models(self.settings)
        if not self.settings.gateway_url:
            return ()
        return await fetch_gateway_models(self.settings.gateway_url, self.settings.gateway_included_key)

    async def provision_gateway_catalog(self) -> None:
        """Bind this role's public model IDs without starting services or admitting inference."""
        metered = await self._gateway_model_ids()
        included = await self._included_gateway_model_ids()
        self.settings.provision_models(metered, included_ids=included)

    async def visible_model_routes(self, role: str) -> list[InferenceRoute]:
        """Only offer models registered by this runtime and still visible to their gateway key."""
        listed = None
        included_listed = None
        if self._catalog_unavailable:
            # Only split roles without a local Temporal worker can finish registration late.
            if self.product_config is None or self.product_config.role not in {"api", "coordinator"}:
                raise GatewayCatalogError("This runtime could not provision its model catalog.")
            listed = await self._gateway_model_ids()
            included_listed = await self._included_gateway_model_ids()
            # Another request may have finished registration during the gateway read.
            if self._catalog_unavailable:
                self.settings.provision_models(listed, included_ids=included_listed)
                self.models.update(inference_models(self.settings))
                self._catalog_unavailable = False
        routes = [self.settings.route_for(alias) for alias in self.settings.models]
        authorized = [route for route in routes if role in route.roles]
        if self._catalog_injected or not authorized:
            return authorized
        if listed is None:
            listed = await self._gateway_model_ids()
        if included_listed is None and any(route.included_only for route in authorized):
            included_listed = await self._included_gateway_model_ids()
        current = set(listed)
        included_current = set(included_listed or ())
        return [
            route for route in authorized
            if route.model in (included_current if route.included_only else current)
        ]

    async def start(
        self, *, models: dict[str, Model] | None = None,
        workspace: AbstractCapability[RunScope] | None = None,
        skills_directory: str = "/opt/taskonaut/skills",
    ) -> None:
        try:
            if self.product is not None:
                await self.product.start()
            await self.database.start()
            await self.stores.start()
            if self.product is not None:
                from .product_continuation_schema import verify_source_continuation_fence
                await verify_source_continuation_fence(
                    self.database.engine,
                    source_schema=self.product.settings.taskonaut_database_schema,
                    native_schema=self.settings.database_schema,
                )
                authority = await self.product.admit_role()
                if authority is not None:
                    self.database.sessions = authority.sessions(self.database.engine)
                    self.stores.bind_authority(authority)
            if self.product_drain is not None:
                from .product_drain import require_bootstrap_receipt
                await require_bootstrap_receipt(self.database.sessions)
            if self.product_inference is not None:
                await self.product_inference.start()
            self._catalog_injected = models is not None
            self._catalog_unavailable = False
            if models is None:
                try:
                    await self.provision_gateway_catalog()
                except GatewayCatalogError:
                    if self.product_config is not None and self.product_config.role in {"worker", "broker"}:
                        raise
                    # The editor and saved conversations stay available during
                    # a gateway outage, without admitting unregistered models.
                    self.settings.provision_models(())
                    self._catalog_unavailable = True
            else:
                if self.settings.model_routes:
                    ids = tuple(
                        route.model for route in self.settings.model_routes
                        if route.alias in models and not route.included_only
                    )
                    included_ids = tuple(
                        route.model for route in self.settings.model_routes
                        if route.alias in models and route.included_only
                    )
                else:
                    ids, included_ids = tuple(models), ()
                self.settings.provision_models(ids, included_ids=included_ids)
            self.models = inference_models(self.settings) if models is None else models
            self._models_owned = models is None
            product_capabilities: list[AbstractCapability[RunScope]] = []
            if self.product_automations is not None:
                from .product_automation_tools import capability
                product_capabilities.append(capability(self.product_automations))
                if self.product_skill_catalog is not None:
                    from .product_skill_tools import capability as skill_capability
                    product_capabilities.append(skill_capability(self.product_skill_catalog, self.product_automations))
            if self.product_secrets is not None:
                from .product_credential_tools import capability as credential_capability
                product_capabilities.append(credential_capability(self.product_secrets.execution))
            if self.product is not None and self.product_connections is not None:
                from .context import ContextSource, SessionContext
                from .context.github import GitHubRepositories, make_repository_names
                from .context.repo_knowledge import (
                    RepoKnowledgeSource,
                    RepoKnowledgeStore,
                    make_repo_access_resolver,
                )
                from .context.slack import SlackThread, make_slack_thread_reader

                sources: list[ContextSource] = [
                    GitHubRepositories(make_repository_names(self.product_connections)),
                    RepoKnowledgeSource(
                        RepoKnowledgeStore(self.objects, database=self.database),
                        make_repo_access_resolver(self.product_connections),
                    ),
                ]
                if self.product_slack is not None:
                    sources.append(SlackThread(make_slack_thread_reader(self.product_slack)))
                product_capabilities.append(SessionContext(sources=sources))
            self.agent, self.durability = make_agent(
                self.settings, self.database, self.stores, self.objects, models=self.models, workspace=workspace,
                skills_directory=skills_directory, product_capabilities=product_capabilities,
            )
        except BaseException as error:
            if isinstance(error, Exception):
                with suppress(Exception):  # Trace extraction must not prevent cleanup.
                    log_event("exception", "Runtime startup failed", level="error", handled=False,
                              **exception_evidence(error))
            await self.close()
            raise

    @property
    def product_store(self):
        return self.product.store_proxy if self.product else None

    async def connect(self) -> Client:
        if self.client is None:
            self.client = await Client.connect(
                self.settings.temporal_address,
                namespace=self.settings.temporal_namespace,
                tls=self.settings.temporal_tls,
                api_key=self.settings.temporal_api_key.get_secret_value() or None,
                plugins=[PydanticAIPlugin()],
                interceptors=[CorrelationTracing(self.database.tracer)],
                data_converter=encrypted_converter(self.security, self.objects),
            )
        return self.client

    async def close(self) -> None:
        self.work_progress.clear()
        try:
            if self.product_inference is not None:
                await self.product_inference.close()
        finally:
            try:
                if self._models_owned:
                    from pydantic_ai.models.openai import OpenAIResponsesModel
                    # Registered models share one public provider client. Close
                    # it once, after worker/request drain, before DB resources.
                    clients = {
                        id(model.client): model.client for model in self.models.values()
                        if isinstance(model, OpenAIResponsesModel)
                    }
                    self._models_owned = False
                    for client in clients.values():
                        await client.close()
            finally:
                try:
                    await self.stores.close()
                finally:
                    try:
                        await self.database.close()
                    finally:
                        try:
                            if self.product is not None:
                                await self.product.close()
                        finally:
                            await self.lens.close()


_runtime: Runtime | None = None


def configure(runtime: Runtime) -> None:
    global _runtime
    _runtime = runtime


def current() -> Runtime:
    if _runtime is None:
        raise RuntimeError("Taskonaut runtime is not initialized.")
    return _runtime
