"""Schema digest registration must follow the canonical manifest normalization.

Ported from the owner test
``native/tests/test_canonical_schema_migrations.py::test_schema_initializers_have_a_versioned_manifest``
in the upstream source. A schema edit without a new revision must fail, including
optional components and backend-specific functions/triggers used by the
migrator.
"""
import ast
import hashlib
import json
import unittest
from pathlib import Path

from app import schema_migrations as migration
from app.schema_initializers import TABLES


def manifest_node(node: ast.AST) -> str:
    """Revision 2 includes Load contexts but omits empty lists and default import flags."""
    for child in list(ast.walk(node)):
        for name, value in list(ast.iter_fields(child)):
            if (name == "is_lazy" and value == 0) or (
                value == [] and getattr(child._field_types[name], "__origin__", None) is list
            ):
                delattr(child, name)
    return ast.dump(node, show_empty=True)


class SchemaManifestTests(unittest.TestCase):
    def test_schema_initializers_have_a_versioned_manifest(self):
        root = Path(__file__).resolve().parents[2]
        sources = {}
        for path in (root / 'app').glob('*.py'):
            tree = ast.parse(path.read_text())
            for node in ast.walk(tree):
                if (path.name == 'schema_initializers.py' and isinstance(node, ast.FunctionDef)
                        and node.name.startswith('initialize_')):
                    component = node.name.removeprefix('initialize_')
                    node.name = 'initialize_schema'
                    sources[f'{component}.py:initialize_schema'] = manifest_node(node)
                    continue
                if isinstance(node, ast.FunctionDef) and node.name in {
                        'initialize_schema', '_initialize_schema', 'initialize_defaults'}:
                    sources[f'{path.name}:{node.name}'] = manifest_node(node)
        sources['database_schema'] = manifest_node(ast.parse((root / 'app/database_schema.py').read_text()))
        sources['components'] = list(migration.COMPONENTS)
        sources['trace_tables'] = sorted(TABLES)
        self.assertEqual(
            {key.split(':')[0][:-3] for key in sources if key.endswith(':initialize_schema')},
            set(migration.COMPONENTS) | {'attachments', 'slack_mentions', 'blob_storage', 'trace_outbox'})
        signature = hashlib.sha256(json.dumps(sources, sort_keys=True).encode()).hexdigest()
        versions = json.loads((root / 'app/schema_versions.json').read_text())
        self.assertEqual(migration.SCHEMA_REVISION, 2)
        self.assertEqual(versions, {'2': signature},
            'Schema changed. Update revision 2 digest in app/schema_versions.json: ' + signature)


if __name__ == '__main__':
    unittest.main()
