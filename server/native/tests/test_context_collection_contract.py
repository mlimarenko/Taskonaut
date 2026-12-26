"""Finite collection contracts and pre-I/O accounting."""

import unittest
from datetime import UTC, datetime, timedelta

from app.context_budget import SourceContextBudget, SourceContextBudgetExceeded
from app.context_contracts import ContextCollection, ContextRequirements, ContextUsage
from app.context_policy import ContextLimits
from pydantic import ValidationError


class ContextCollectionContractTests(unittest.TestCase):
    def setUp(self):
        self.limits = {"requests": 2, "pages": 1, "items": 2, "bytes": 4, "seconds": 5}
        self.policy = {"name": "file", "required": True, "max_age_seconds": 60,
                       "refresh": "input", "limits": self.limits}

    def test_discriminator_correlates_provider_arguments(self):
        facet = {**self.policy, "operation": "gitlab_repository_file",
                 "arguments": {"project_id": "12", "file_path": "a.txt", "ref": "main"}}
        request = ContextRequirements.model_validate({"facets": [facet], "limits": self.limits,
                                                       "native_input_bytes": 1024})
        self.assertEqual(request.facets[0].arguments.project_id, "12")
        for invalid in ({**facet, "operation": "github_file"}, {**facet, "operation": "gitlab_api_read"},
                        {**facet, "arguments": {"project_id": "12", "file_path": "a.txt", "ref": "main", "x": 1}}):
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                ContextRequirements.model_validate({"facets": [invalid], "limits": self.limits,
                                                    "native_input_bytes": 1024})
        schema = ContextRequirements.model_json_schema()
        discriminator = schema["properties"]["facets"]["items"]["discriminator"]
        self.assertEqual(discriminator["propertyName"], "operation")
        for operation in ("gitlab_repository_commits", "github_repository", "github_file", "github_commits", "github_pull_request",
                          "github_ci_checks", "github_workflow_runs", "github_workflow_jobs", "youtrack_issue_read",
                          "youtrack_article_read", "ironrag_read_document", "ironrag_search_documents"):
            self.assertIn(operation, discriminator["mapping"])
        with self.assertRaises(ValidationError):
            request.native_input_bytes = 1

    def test_host_observation_rejects_false_complete_and_invalid_time(self):
        now = datetime.now(UTC)
        usage = {"requests": 1, "pages": 1, "items": 1, "wire_bytes": 2, "seconds": 0.1}
        observation = {"facet": "file", "operation": "gitlab_repository_file",
                       "selected": {"provider": "gitlab", "resource_type": "file", "name": "a"},
                       "observed": [], "revisions": [], "started_at": now, "finished_at": now,
                       "coverage": {"state": "complete", "scope": ["file content"]},
                       "gaps": [], "usage": usage, "body": {"content": "é"}}
        collection = ContextCollection.model_validate({"observations": [observation], "usage": usage})
        self.assertEqual(collection.observations[0].body, {"content": "é"})
        with self.assertRaises(ValidationError):
            ContextCollection.model_validate({"observations": [{**observation, "gaps": [{"reason": "limit_bytes"}]}],
                                              "usage": usage})
        with self.assertRaises(ValidationError):
            ContextCollection.model_validate({"observations": [{**observation, "finished_at": now - timedelta(seconds=1)}],
                                              "usage": usage})

    def test_gitlab_plan_declares_ref_bracketing_before_io(self):
        from app.integrations.gitlab import GitLab

        facet = {**self.policy, "operation": "gitlab_repository_file",
                 "arguments": {"project_id": "12", "file_path": "a.txt", "ref": "main"}}
        requirements = ContextRequirements.model_validate({"facets": [facet], "limits": self.limits,
                                                            "native_input_bytes": 1024})
        plan = GitLab.context_operations(requirements)
        self.assertEqual([operation for operation, _ in plan], ["gitlab_repository_branch",
                         "gitlab_repository_file", "gitlab_repository_branch"])
        self.assertEqual(plan[0][1], {"project_id": "12", "branch": "main"})
        facet["arguments"]["ref"] = "a" * 40
        pinned = ContextRequirements.model_validate({"facets": [facet], "limits": self.limits,
                                                      "native_input_bytes": 1024})
        self.assertEqual([operation for operation, _ in GitLab.context_operations(pinned)],
                         ["gitlab_repository_file"])

    def test_budget_exact_bounds_utf8_and_deadline(self):
        clock = [10.0]
        budget = SourceContextBudget(ContextLimits.model_validate(self.limits), clock=lambda: clock[0])
        self.assertEqual(budget.before_request(), 5)
        self.assertEqual(budget.before_request(), 5)
        with self.assertRaises(SourceContextBudgetExceeded) as error:
            budget.before_request()
        self.assertEqual(error.exception.reason, "limit_requests")
        budget.admit_page()
        with self.assertRaises(SourceContextBudgetExceeded):
            budget.admit_page()
        budget.admit_items(2)
        with self.assertRaises(SourceContextBudgetExceeded):
            budget.admit_items(1)
        budget.admit_chunk("éé".encode())
        with self.assertRaises(SourceContextBudgetExceeded):
            budget.admit_chunk(b"x")
        self.assertEqual(ContextUsage.model_validate(budget.usage()).wire_bytes, 5)
        clock[0] = 15.0
        with self.assertRaises(SourceContextBudgetExceeded) as error:
            budget.remaining_timeout()
        self.assertEqual(error.exception.reason, "limit_time")
