import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from pydantic import ValidationError
from temporalio.exceptions import ApplicationError

from app.broker_failure import exception_diagnostic
from app.config import Settings
from app.db import Store
from app.storage_maintenance import MaintenanceError, source_database


class CurrentConfigBehaviorTests(unittest.TestCase):
    def test_receipt_origin_is_explicit_and_never_uses_an_insecure_external_host(self):
        with patch.dict(os.environ, {}, clear=True):
            ordinary = Settings(_env_file=None, litellm_api_base="https://generation.example.test/v1")
            self.assertEqual(ordinary.litellm_spend_recovery_base, "")
            private = Settings(_env_file=None, litellm_spend_recovery_base="http://litellm-admin.llm.svc:9444/")
            self.assertEqual(private.litellm_spend_recovery_base, "http://litellm-admin.llm.svc:9444")
            for value in ("http://gateway.example.test", "https://user:fixture@host.test", "https://host.test/v1",
                          "https://host.test?x=1", "https://host.test/#fragment"):
                with self.subTest(value=value), self.assertRaises(ValidationError):
                    Settings(_env_file=None, litellm_spend_recovery_base=value)

    def test_trace_destinations_and_converted_selectors(self):
        with patch.dict(os.environ, {}, clear=True), tempfile.TemporaryDirectory() as directory:
            credentials = dict(langsmith_api_key='test-key', braintrust_api_key='test-key')
            fresh = Settings(_env_file=None, **credentials)
            self.assertEqual(fresh.trace_destinations(), [])
            explicit = Settings(_env_file=None, langsmith_project='custom', braintrust_parent='project_id:123', **credentials)
            headers = {name: headers for name, _, headers in explicit.trace_destinations()}
            self.assertEqual(headers['trace_outbox_langsmith']['Langsmith-Project'], 'custom')
            self.assertEqual(headers['trace_outbox_braintrust']['x-bt-parent'], 'project_id:123')

    def test_schema_boundary_before_connection_and_sqlite(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            with patch('app.db.PostgresDatabase') as postgres:
                with self.assertRaises(ValueError):
                    Store(path, database_url='postgresql://localhost/db')
                postgres.assert_not_called()
                with patch.object(Store, '_initialize'):
                    Store(path, database_url='postgresql://localhost/db', database_schema='taskonaut_existing')
                self.assertEqual(postgres.call_args.args[1], 'taskonaut_existing')
            with patch('psycopg.connect') as connect:
                with self.assertRaises(MaintenanceError), source_database(path, database_url='postgresql://localhost/db'):
                    pass
                connect.assert_not_called()
                raw = connect.return_value.__enter__.return_value
                with patch('app.storage_maintenance.PostgresConnection') as connection:
                    connection.return_value.table_names.return_value = {'runs'}
                    with source_database(path, database_url='postgresql://localhost/db', database_schema='taskonaut_existing'):
                        pass
                    self.assertEqual(connection.call_args.args[1], 'taskonaut_existing')
                    self.assertIn('taskonaut_existing', raw.execute.call_args_list[-1].args[0])
            with closing(sqlite3.connect(path / 'workspace.db')) as db, db:
                db.execute('CREATE TABLE sample (value TEXT)')
                db.execute("INSERT INTO sample VALUES ('retained')")
            with source_database(path) as db:
                self.assertEqual(db.execute('SELECT value FROM sample').fetchone()[0], 'retained')

    def test_typed_broker_provenance_is_preserved_without_message_leak(self):
        error = ApplicationError('private message', 429, {'error_code': 'rate_limit_error', 'stage': 'upstream'}, type='BrokerRejected')
        diagnostic = exception_diagnostic(error, stage='tool_dispatch')
        self.assertEqual(diagnostic['exception_type'], 'BrokerRejected')
        self.assertEqual(diagnostic['http_status'], 429)
        self.assertEqual(diagnostic['error_code'], 'rate_limit_error')
        self.assertNotIn('private message', str(diagnostic))
