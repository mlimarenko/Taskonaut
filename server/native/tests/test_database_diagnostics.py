"""Distinguish time entering a PostgreSQL connection from time inside it."""

import unittest
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from app import scheduling_diagnostics as diagnostics
from app.database import DatabaseBusyError
from app.db import Store


class DatabaseDiagnostics(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.store = Store(Path(tmp))
        self.clock = self.enterContext(patch("app.db.time.monotonic", return_value=10.0))
        self.log = self.enterContext(patch.object(diagnostics, "log_event"))
        self.enterContext(patch.object(diagnostics, "_database_warning_at", 0.0))

    def test_error_after_entry_preserves_successful_checkout(self):
        def acquire(**kwargs):
            self.clock.return_value = 10.025
            return nullcontext(SimpleNamespace())

        self.store.database = SimpleNamespace(connect=acquire)
        with self.assertRaises(RuntimeError), self.store.connect():
            self.clock.return_value = 10.15
            raise RuntimeError("inside transaction")
        fields = self.log.call_args.kwargs
        self.assertTrue(fields["checkout_ok"])
        self.assertEqual((fields["checkout_ms"], fields["duration_ms"]), (25, 150))

    def test_failed_checkout_consumes_whole_scope(self):
        def unavailable(**kwargs):
            self.clock.return_value = 10.2
            raise DatabaseBusyError("pool checkout timed out")

        self.store.database = SimpleNamespace(connect=unavailable)
        with self.assertRaises(DatabaseBusyError), self.store.connect():
            self.fail("unexpected connection")
        fields = self.log.call_args.kwargs
        self.assertFalse(fields["checkout_ok"])
        self.assertEqual((fields["checkout_ms"], fields["duration_ms"]), (200, 200))

    def test_threshold_rate_limit_and_sqlite_fields(self):
        diagnostics.slow_database(9.95, backend="postgresql", checkout_ms=10)
        self.log.assert_not_called()
        diagnostics.slow_database(9.85, backend="sqlite")
        diagnostics.slow_database(9.80, backend="postgresql", checkout_ms=0)
        self.log.assert_called_once()
        self.assertEqual(self.log.call_args.args[0], "db.slow_query")
        self.assertFalse({"checkout_ms", "checkout_ok"} & self.log.call_args.kwargs.keys())
