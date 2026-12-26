"""Native push-job dispatch: physical-job fence, acceptance routing and refusals."""

import unittest
from dataclasses import replace

import test_gitlab_account_authority
from app.integrations.gitlab import PUSH_JOB_OPERATION
from pydantic_ai.exceptions import ToolFailed

from taskonaut.connector_effects import ConnectorBinding, ConnectorEffect
from taskonaut.goal_contracts import CONNECTOR_WRITE_EFFECTS
from taskonaut.product_connector_execution import HostInvocation
from taskonaut.integrations.remediation_admission import requires_host_only


class PushJobHostTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await test_gitlab_account_authority.AccountAuthorityTests.asyncSetUp(self)
        self.client_patch.stop()
        self.scope = replace(self.scope, graph=None, acceptance_continuation_id="sub")

    def invocation(self, args, call_id=None):
        return HostInvocation(
            run_id=self.scope.root_run_id,
            call_id=call_id or f"acceptance_push_job:{args['job_id']}",
            input_id="input",
            tool_name=f"gitlab_{self.grant.id[:8]}_play_push_job",
            arguments=args,
            input_turn_id="turn",
            continuation_id=self.scope.acceptance_continuation_id,
        )

    def args(self):
        return {"project_id": "7", "job_id": 12, "job_name": "check", "pipeline_id": 9,
                "ref": "main", "sha": "a" * 40, "inventory_digest": "b" * 64}

    async def test_push_job_is_deploy_effect(self):
        self.assertEqual(CONNECTOR_WRITE_EFFECTS[PUSH_JOB_OPERATION], "deploy")

    async def test_push_job_is_host_only(self):
        self.assertTrue(requires_host_only(PUSH_JOB_OPERATION))

    async def test_push_job_cannot_use_merge_continuation(self):
        with self.assertRaises(ToolFailed):
            self.service.execution._host_request(
                self.scope, self.grant, PUSH_JOB_OPERATION, self.args(), self.invocation(self.args(), "acceptance_merge"),
            )

    async def test_host_request_accepts_push_job_args(self):
        host = self.invocation(self.args())
        full_name, validated = self.service.execution._host_request(
            self.scope, self.grant, PUSH_JOB_OPERATION, self.args(), host,
        )
        self.assertEqual(full_name, f"gitlab_{self.grant.id[:8]}_play_push_job")
        self.assertEqual(validated, self.args())

    async def test_claim_guard_rejects_push_job_without_fence(self):
        binding = ConnectorBinding(
            scope=self.scope, operation=PUSH_JOB_OPERATION, grant_id=self.grant.id,
            run_id="run", call_id="call", input_id="input", input_turn_id="turn",
        )

        async def authorize():
            return None

        effect = ConnectorEffect(self.database, "identity", binding, PUSH_JOB_OPERATION, {}, authorize)
        with self.assertRaises(ToolFailed):
            await effect.claim("POST", "/projects/7/jobs/12/play", {})

    async def test_tool_refuses_push_job_without_host_invocation(self):
        with self.assertRaises(ToolFailed):
            await self.service.execution.tool(self.scope, self.grant, PUSH_JOB_OPERATION, self.args())

    async def test_tool_refuses_foreign_call_id(self):
        host = self.invocation(self.args(), call_id="acceptance_push_job:99")
        with self.assertRaises(ToolFailed):
            await self.service.execution.tool(self.scope, self.grant, PUSH_JOB_OPERATION, self.args(),
                                              host_invocation=host)
