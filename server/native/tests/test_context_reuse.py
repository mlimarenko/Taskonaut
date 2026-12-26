"""Active context reuse follows persisted graph authority."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest import skip
from unittest.mock import patch

import test_host_connector_invocation
from app.context_contracts import ContextRequirements
from fastapi import HTTPException
from pydantic import TypeAdapter
from sqlalchemy import select, update

from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    DeterministicNode,
    LiteralBinding,
)
from taskonaut.agent_graph_models import AgentGraphAdmission, AgentGraphRun
from taskonaut.context.contracts import CaptureRef, ContextManifest
from taskonaut.context.preparation import MANIFEST_PREFIX, ContextPreparation
from taskonaut.context.wiring import ContextWiring
from taskonaut.contracts import PreparedTurn
from taskonaut.model_catalog import ModelSelection
from taskonaut.models import Artifact, Turn, User
from taskonaut.source_captures import SourceCaptures
from taskonaut.storage import ObjectStore


def clock_at(instant):
    """A datetime replacement whose ``now`` reads one fixed instant."""

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant

    return Clock


class ContextCollectionMixin:
    """One real collection visit and its retained capture, shared by the wiring tests."""

    async def collection_capture(self):
        """Run one real collection visit and return its retained capture reference."""
        objects = ObjectStore(self.database.settings, self.database.security)
        self.assertIsNone(objects.client)
        captures = SourceCaptures(self.database, objects, self.service)
        self.service.source_captures = captures
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, 'turn')).preparation = self.database.security.seal(
                TypeAdapter(PreparedTurn).dump_json(PreparedTurn(scope=self.scope, prompt='')))
        with patch('taskonaut.runtime.current', return_value=SimpleNamespace(product_connections=self.service)):
            result = await self.database.graphs.execute_deterministic(self.scope, 'turn')
        self.assertEqual(result.outcome, 'success')
        async with self.database.sessions() as db:
            row = (await db.scalars(select(Artifact))).one()
        ref = CaptureRef(turn_id='turn', run_id=self.scope.root_run_id, call_id='visit_1',
                         capture_id=row.id, digest=row.digest)
        return captures, objects, ref, result

    async def capture_fixture(self):
        captures, objects, ref, result = await self.collection_capture()
        service = ContextPreparation(captures)
        requirements = ContextRequirements.model_validate(self.context_arguments())
        manifest = await service.prepare(self.scope, 'turn', requirements, {'file': ref}, boundary='input')
        return service, requirements, ref, manifest, objects, result

    @staticmethod
    def agent_node(context=None):
        return AgentNode(id='write', label='Write', selection=ModelSelection(model='test', effort=None),
                         outcomes=('done',), context=context)


class ContextReuseTests(ContextCollectionMixin, test_host_connector_invocation.HostConnectorFixture):

    async def test_repository_file_context_completed_cursor_denies_package(self):
        service, _, _, manifest, _, _ = await self.capture_fixture()
        async with self.database.sessions.begin() as db:
            (await db.get(AgentGraphRun, 'turn')).state = 'completed'
        with self.assertRaises(PermissionError):
            await service.package(self.scope, 'turn', manifest, boundary='input', max_input_bytes=100000)

    async def test_repository_file_context_active_inspection(self):
        service, requirements, ref, manifest, objects, _ = await self.capture_fixture()
        before = len(self.calls)
        async with self.database.sessions() as db:
            count = len(list(await db.scalars(select(Artifact))))
        with (patch.object(objects, 'put', side_effect=AssertionError('inspection must not store objects')),
              patch.object(self.service.execution, 'tool', side_effect=AssertionError('connector dispatch')),
              patch.object(self.database.graphs, 'execute_deterministic', side_effect=AssertionError('graph dispatch')),
              patch('app.integrations.gitlab.GitLab.request', side_effect=AssertionError('GitLab HTTP')),
              patch('app.integrations.youtrack.YouTrack.request', side_effect=AssertionError('YouTrack HTTP')),
              patch('app.integrations.ironrag.IronRAG.request', side_effect=AssertionError('IronRAG HTTP')),
              patch('app.github.GitHub.request', side_effect=AssertionError('GitHub HTTP')),
              patch('app.github.GitHub.installation_token', side_effect=AssertionError('token mint')),
              patch('pydantic_ai.Agent.run', side_effect=AssertionError('model execution')),
              patch('pydantic_ai.Agent.run_stream', side_effect=AssertionError('model stream')),
              patch('httpx.AsyncClient.send', side_effect=AssertionError('HTTP transport')),
              patch('httpx2.AsyncClient.send', side_effect=AssertionError('HTTP transport'))):
            decision = await service.inspect(self.scope, 'turn', requirements, manifest, boundary='input')
        self.assertEqual((decision.status, decision.manifest), ('reusable', manifest))
        self.assertEqual(decision.evidence[0].capture, ref)
        self.assertNotIn('Привет', decision.model_dump_json())
        self.assertNotIn(self.credential, decision.model_dump_json())
        self.assertNotIn('body', decision.model_dump(mode='json')['evidence'][0]['observation'])
        self.assertEqual(len(self.calls), before)
        async with self.database.sessions() as db:
            self.assertEqual(len(list(await db.scalars(select(Artifact)))), count)
        self.assertEqual((await service.inspect(self.scope, 'turn', requirements, manifest,
                                                boundary='resume')).status, 'unsupported_boundary')
        changed = requirements.model_copy(update={'native_input_bytes': requirements.native_input_bytes - 1})
        self.assertEqual((await service.inspect(self.scope, 'turn', changed, manifest,
                                                boundary='input')).status, 'replan_required')
        with self.assertRaises(PermissionError):
            await service.refresh(self.scope, 'turn', changed, {'file': ref}, boundary='input')
        with self.assertRaises(PermissionError):
            await service.inspect(self.scope, 'wrong', requirements, manifest, boundary='input')
        self.assertEqual(await service.refresh(self.scope, 'turn', requirements, {'file': ref}, boundary='input'), manifest)

    async def test_repository_file_context_inspection_uses_observation_age(self):
        service, requirements, ref, manifest, _, _ = await self.capture_fixture()
        instant = datetime.now(UTC) + timedelta(seconds=601)
        async with self.database.sessions.begin() as db:
            (await db.get(Artifact, ref.capture_id)).created_at = instant.isoformat()

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return instant

        with patch('taskonaut.context.preparation.datetime', Clock):
            decision = await service.inspect(self.scope, 'turn', requirements, manifest, boundary='input')
        self.assertEqual(decision.status, 'refresh_required')
        self.assertIn('evidence_changed_or_stale', decision.reasons)

    async def test_repository_file_context_revocation_at_manifest_read(self):
        service, requirements, _, manifest, objects, _ = await self.capture_fixture()
        original_get = objects.get

        async def revoke_during_read(digest):
            content = await original_get(digest)
            if digest == manifest.digest:
                async with self.database.sessions.begin() as db:
                    await db.execute(update(User).where(User.id == 'actor').values(enabled=False))
            return content

        with (patch.object(objects, 'get', side_effect=revoke_during_read),
              self.assertRaises((PermissionError, HTTPException))):
            await service.inspect(self.scope, 'turn', requirements, manifest, boundary='input')

    async def test_repository_file_context_refresh_final_expiry(self):
        service, requirements, ref, manifest, _, _ = await self.capture_fixture()
        before = len(self.calls)
        instant = datetime.now(UTC)

        class Clock(datetime):
            expired = False

            @classmethod
            def now(cls, tz=None):
                return instant + timedelta(seconds=601 if cls.expired else 0)

        original = service._refresh_visit
        checks = 0

        async def visit_then_expire(scope, input_id, requested):
            nonlocal checks
            result = await original(scope, input_id, requested)
            checks += 1
            if checks == 3:
                Clock.expired = True
            return result

        with (patch('taskonaut.context.preparation.datetime', Clock),
              patch.object(service, '_refresh_visit', side_effect=visit_then_expire),
              patch('app.integrations.gitlab.GitLab.request', side_effect=AssertionError('provider reread'))):
            with self.assertRaisesRegex(ValueError, 'fresh|refresh'):
                await service.refresh(self.scope, 'turn', requirements, {'file': ref}, boundary='input')
            self.assertEqual(checks, 3)
            with self.assertRaises(ValueError):
                await service.package(self.scope, 'turn', manifest, boundary='input', max_input_bytes=100000)
        self.assertTrue(Clock.expired)
        Clock.expired = False
        original_loader = service._load_manifest

        async def load_then_expire(*args, **kwargs):
            result = await original_loader(*args, **kwargs)
            Clock.expired = True
            return result

        with (patch('taskonaut.context.preparation.datetime', Clock),
              patch.object(service, '_load_manifest', side_effect=load_then_expire),
              patch('app.integrations.gitlab.GitLab.request', side_effect=AssertionError('provider reread')),
              self.assertRaisesRegex(ValueError, 'fresh|refresh')):
            await service.refresh(self.scope, 'turn', requirements, {'file': ref}, boundary='input')
        self.assertTrue(Clock.expired)
        self.assertEqual(len(self.calls), before)


class ContextWiringTests(ContextCollectionMixin, test_host_connector_invocation.HostConnectorFixture):
    """The wiring binds retained captures, never an earlier visit's manifest."""

    async def test_repository_file_context_input_boundary_manifest(self):
        captures, objects, ref, _ = await self.collection_capture()
        wiring = ContextWiring(captures)
        async with self.database.sessions() as db:
            before = len(list(await db.scalars(select(Artifact).where(
                Artifact.name.like(MANIFEST_PREFIX + '%')))))
        self.assertEqual(before, 0)
        manifest = await wiring.refresh_input(self.scope, 'turn')
        self.assertIsNotNone(manifest)
        async with self.database.sessions() as db:
            rows = list(await db.scalars(select(Artifact).where(
                Artifact.name.like(MANIFEST_PREFIX + '%'))))
        self.assertEqual(len(rows), 1)
        saved = ContextManifest.model_validate_json(await objects.get(rows[0].digest))
        self.assertEqual((saved.boundary, saved.status), ('input', 'complete'))
        self.assertEqual(saved.evidence[0].capture.digest, ref.digest)
        self.assertEqual(manifest.digest, rows[0].digest)

    async def test_repository_file_context_stale_required_package_refused(self):
        _, requirements, _, manifest, objects, _ = await self.capture_fixture()
        wiring = ContextWiring(self.service.source_captures)
        prepared = PreparedTurn(scope=self.scope, prompt='', graph_node=self.agent_node(requirements))
        with (patch('taskonaut.context.preparation.datetime',
                    clock_at(datetime.now(UTC) + timedelta(seconds=601))),
              self.assertRaisesRegex(PermissionError, 'stale or unavailable')):
            await wiring.bind(prepared, 'input')
        async with self.database.sessions() as db:
            rows = list(await db.scalars(select(Artifact).where(
                Artifact.name.like(MANIFEST_PREFIX + '%'))))
        refused = [row for row in rows if row.digest != manifest.digest]
        self.assertEqual(len(refused), 1)
        re_evaluated = ContextManifest.model_validate_json(await objects.get(refused[0].digest))
        self.assertEqual((re_evaluated.boundary, re_evaluated.status), ('input', 'blocked'))
        self.assertEqual(re_evaluated.gaps[0].facet, 'file')
        self.assertEqual(re_evaluated.gaps[0].reason, 'freshness')

    async def test_repository_file_context_write_refused_when_evidence_stale(self):
        _, requirements, _, _, _, _ = await self.capture_fixture()
        wiring = ContextWiring(self.service.source_captures)
        node = self.agent_node(requirements)
        prepared = await wiring.bind(PreparedTurn(scope=self.scope, prompt='', graph_node=node), 'input')
        self.assertIsNotNone(prepared.context)
        await wiring.before_effect(prepared.scope, node)
        await wiring.before_effect(prepared.scope, self.agent_node())
        with (patch('taskonaut.context.preparation.datetime',
                    clock_at(datetime.now(UTC) + timedelta(seconds=601))),
              self.assertRaisesRegex(PermissionError, 'stale')):
            await wiring.before_effect(prepared.scope, node)
        await wiring.before_effect(prepared.scope, self.agent_node())

    async def test_repository_file_context_resume_refused_after_revocation(self):
        _, requirements, _, _, _, _ = await self.capture_fixture()
        wiring = ContextWiring(self.service.source_captures)
        node = self.agent_node(requirements)
        prepared = await wiring.bind(PreparedTurn(scope=self.scope, prompt='kept prompt', graph_node=node), 'input')
        self.assertIn('Mechanically prepared project context', prepared.prompt)
        self.assertIsNotNone(prepared.context)
        resumed = await wiring.bind(prepared, 'resume')
        self.assertEqual(resumed.prompt, prepared.prompt)
        self.assertEqual(resumed.context.manifest, prepared.context.manifest)
        self.assertEqual((resumed.context.status, resumed.context.used), ('complete', prepared.context.used))
        async with self.database.sessions.begin() as db:
            await db.execute(update(User).where(User.id == 'actor').values(enabled=False))
        with self.assertRaises(PermissionError):
            await wiring.bind(prepared, 'resume')


class ContextRefreshVisitsTests(test_host_connector_invocation.RepositoryContextChecks, ContextReuseTests):
    async def admit(self, operation, *, grant_id=None):
        if operation != 'gitlab_context_read':
            return await super().admit(operation, grant_id=grant_id)
        args = self.context_arguments()
        nodes = tuple(DeterministicNode(id=name, label=name, operation='gitlab_context_read',
            grant_id=grant_id or self.grant.id, inputs={key: LiteralBinding(value=value) for key, value in args.items()},
            outputs=('observations',), outcomes=('success',)) for name in ('fetch', 'refresh'))
        definition = AgentGraphDefinition(id='test-graph', name='Test graph', entry_node_id='fetch', nodes=nodes,
            edges=(AgentEdge(id='next', source_node_id='fetch', on_outcome='success', target_node_id='refresh'),
                   AgentEdge(id='end', source_node_id='refresh', on_outcome='success', target_node_id=None)))
        graphs = self.database.graphs
        routes = graphs.route_pins(definition)
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, 'turn')).prompt = self.database.security.seal('fixture')
            db.add(AgentGraphAdmission(turn_id='turn', root_turn_id='turn', graph_id=definition.id, revision=1,
                revision_digest='a' * 64, manifest=definition.model_dump_json(), routes=routes,
                manifest_digest=graphs.manifest_digest(definition, routes),
                deadline=(datetime.now(UTC) + timedelta(hours=1)).isoformat()))
            db.add(AgentGraphRun(turn_id='turn', node_id='fetch', visit=1, transitions=0, state='active'))
            from taskonaut.agent_graph_models import AgentGraphVisit
            db.add(AgentGraphVisit(turn_id='turn', ordinal=1, node_id='fetch', started_at=datetime.now(UTC).isoformat()))
        async with self.database.sessions() as db:
            binding, _ = await graphs.binding(db, 'turn')
        self.scope = replace(self.scope, graph=binding)

    async def test_repository_file_context_two_real_refresh_visits(self):
        from pydantic_ai import Conversation, ConversationTypeAdapter

        service, requirements, old_ref, old_manifest, objects, result = await self.capture_fixture()
        old_bytes = await objects.get(old_manifest.digest)
        old_revision = (await service.inspect(self.scope, 'turn', requirements, old_manifest,
                                              boundary='input')).evidence[0].observation.revisions
        conversation = ConversationTypeAdapter.dump_json(Conversation(conversation_id='turn')).decode()
        self.assertFalse(await self.database.graphs.complete(self.scope, result, conversation, objects))
        async with self.database.sessions() as db:
            binding, _ = await self.database.graphs.binding(db, 'turn')
        self.scope = replace(self.scope, graph=binding)
        with self.assertRaises(PermissionError):
            await service.inspect(self.scope, 'turn', requirements, old_manifest, boundary='input')
        with self.assertRaises(PermissionError):
            await service.refresh(self.scope, 'turn', requirements, {'file': old_ref}, boundary='input')
        self.large_file = True
        with patch('taskonaut.runtime.current', return_value=SimpleNamespace(product_connections=self.service)):
            second = await self.database.graphs.execute_deterministic(self.scope, 'turn')
        self.assertEqual(second.outcome, 'success')
        unavailable = await service.refresh(self.scope, 'turn', requirements, {}, boundary='input')
        self.assertEqual((await service.inspect(self.scope, 'turn', requirements, unavailable,
                                                boundary='input')).status, 'refresh_required')
        with self.assertRaises(ValueError):
            await service.package(self.scope, 'turn', unavailable, boundary='input', max_input_bytes=100000)
        async with self.database.sessions() as db:
            rows = list(await db.scalars(select(Artifact).where(Artifact.name.like('.taskonaut-source/%'))))
        capture = next(row for row in rows if row.name == '.taskonaut-source/' + service.captures.action_key(
            'turn', self.scope.root_run_id, 'visit_2'))
        new_ref = CaptureRef(turn_id='turn', run_id=self.scope.root_run_id, call_id='visit_2',
                             capture_id=capture.id, digest=capture.digest)
        new_manifest = await service.refresh(self.scope, 'turn', requirements, {'file': new_ref}, boundary='input')
        self.assertNotEqual(new_manifest, old_manifest)
        self.assertEqual(await objects.get(old_manifest.digest), old_bytes)
        decision = await service.inspect(self.scope, 'turn', requirements, new_manifest, boundary='input')
        self.assertEqual(decision.status, 'reusable')
        self.assertNotEqual(decision.evidence[0].observation.revisions, old_revision)


class ContextOptionalBudgetTests(test_host_connector_invocation.RepositoryContextChecks, ContextReuseTests):
    @staticmethod
    def context_arguments():
        arguments = test_host_connector_invocation.HostConnectorFixture.context_arguments()
        arguments['facets'][0]['required'] = False
        arguments['limits'] = {**arguments['limits'], 'bytes': 1}
        return arguments

    @skip("This fixture deliberately exceeds its acquisition budget; package success is covered by ContextReuseTests.")
    async def test_repository_file_context_active_inspection(self):
        pass

    @skip("This fixture deliberately exceeds its acquisition budget; final package release is covered by ContextReuseTests.")
    async def test_repository_file_context_refresh_final_expiry(self):
        pass

    @skip("This fixture deliberately exceeds its acquisition budget; the roundtrip package is covered by ContextReuseTests.")
    async def test_repository_file_context_roundtrip(self):
        pass

    @skip("This fixture deliberately exceeds its acquisition budget; freshness release is covered by ContextReuseTests.")
    async def test_repository_file_context_release_freshness(self):
        pass

    async def test_repository_file_context_optional_over_budget_is_not_reusable(self):
        service, requirements, _, manifest, objects, _ = await self.capture_fixture()
        _, saved = await service._load_manifest(self.scope, 'turn', manifest, boundary='input')
        self.assertEqual(saved.status, 'partial')
        self.assertGreater(saved.usage.wire_bytes, requirements.limits.bytes)
        self.assertFalse(saved.gaps[0].required)
        before = len(self.calls)
        async with self.database.sessions() as db:
            count = len(list(await db.scalars(select(Artifact))))
        with (patch('app.integrations.gitlab.GitLab.request', side_effect=AssertionError('provider reread')),
              patch.object(objects, 'put', side_effect=AssertionError('inspection write'))):
            decision = await service.inspect(self.scope, 'turn', requirements, manifest, boundary='input')
        self.assertEqual(decision.status, 'refresh_required')
        self.assertIn('combined_acquisition_budget_exceeded', decision.reasons)
        self.assertEqual(len(self.calls), before)
        async with self.database.sessions() as db:
            self.assertEqual(len(list(await db.scalars(select(Artifact)))), count)
        with self.assertRaisesRegex(ValueError, 'combined acquisition budget'):
            await service.package(self.scope, 'turn', manifest, boundary='input', max_input_bytes=100000)


class ContextOptionalFreshnessTests(test_host_connector_invocation.RepositoryContextChecks, ContextReuseTests):
    @staticmethod
    def context_arguments():
        arguments = test_host_connector_invocation.HostConnectorFixture.context_arguments()
        arguments['facets'][0]['required'] = False
        return arguments
