"""The settings workflow must be loadable by the product worker's sandbox."""

import inspect
import unittest

from temporalio import workflow
from temporalio.worker import Worker

from taskonaut.worker import SETTINGS_WORKFLOWS


class SettingsWorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def test_registered_workflows_prepare_with_worker_default_runner(self):
        # make_worker supplies no workflow_runner, so the SDK default is the
        # runner used for the registered settings workflows.
        runner = inspect.signature(Worker).parameters["workflow_runner"].default
        for registered in SETTINGS_WORKFLOWS:
            with self.subTest(workflow=registered.__name__):
                runner.prepare_workflow(workflow._Definition.must_from_class(registered))
