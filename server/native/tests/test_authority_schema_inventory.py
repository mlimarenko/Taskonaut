import unittest

from sqlalchemy import Column, String

from taskonaut.models import Base
from taskonaut.product_schema import _manifest, application_metadata, register_application_models


class AuthoritySchemaInventoryTests(unittest.TestCase):
    def test_current_manifest_tracks_orm_columns(self):
        register_application_models()
        before = _manifest(application_metadata("tsk677_schema_test"))
        table = Base.metadata.tables["taskonaut_agent_graph_reservations"]
        later = Column("future_test_column", String(10), nullable=True)
        table.append_column(later)
        try:
            after = _manifest(application_metadata("tsk677_schema_test"))
            self.assertNotEqual(before, after)
        finally:
            table._columns.remove(later)
