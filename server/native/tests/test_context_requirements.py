"""Contract validation for native context requirements."""

import unittest

from app.context_contracts import ContextRequirements
from pydantic import ValidationError


class ContextRequirementsTests(unittest.TestCase):
    def test_requirements_reject_invalid_limits_and_duplicate_facets(self):
        facet = {"name": "issues", "operation": "gitlab_repository_file",
                 "arguments": {"project_id": "12", "file_path": "file.txt", "ref": "main"},
                 "required": True, "max_age_seconds": 60, "refresh": "input",
                 "limits": {"requests": 3, "pages": 1, "items": 3, "bytes": 128, "seconds": 2}}
        request = {"facets": [facet], "limits": facet["limits"], "native_input_bytes": 256}
        requirements = ContextRequirements.model_validate(request)
        self.assertEqual(requirements.facets[0].limits.bytes, 128)
        with self.assertRaises(ValidationError):
            requirements.native_input_bytes = 1
        with self.assertRaises(ValidationError):
            ContextRequirements.model_validate({**request, "facets": [facet, facet]})
        with self.assertRaises(ValidationError):
            ContextRequirements.model_validate({**request, "facets": [{**facet, "max_age_seconds": float("nan")}]})
        for key in ("requests", "pages", "items", "bytes", "seconds"):
            with self.assertRaises(ValidationError):
                ContextRequirements.model_validate({**request, "facets": [{**facet, "limits": {**facet["limits"], key: 0}}]})


if __name__ == "__main__":
    unittest.main()
