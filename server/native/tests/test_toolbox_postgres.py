import os
import unittest
from unittest.mock import patch

from app.connector_errors import ConnectorError
from app.toolbox_managed import _run, execute_sql, query, relations
from app.toolbox_models import PostgresSource, Query, QueryParameter


def source():
    return PostgresSource(host=os.environ.get('TOOLBOX_TEST_HOST', '127.0.0.1'),
                          port=int(os.environ.get('TOOLBOX_TEST_PORT', '5432')),
                          database='postgres', username='postgres',
                          password=os.environ.get('TOOLBOX_TEST_PASSWORD', 'unused'), sslmode='disable')


def item_query(**overrides):
    data = {'name': 'items', 'description': 'Read items', 'schema_name': 'public', 'table': 'items',
            'columns': ['id', 'label'], 'parameters': [QueryParameter(name='item', column='id', type='integer')]}
    data.update(overrides)
    return Query(**data)


class ToolboxPostgresTests(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_sql_arguments_never_start_toolbox(self):
        with patch("app.toolbox_managed._execute") as run:
            for arguments in ({}, {"sql": " "}, {"sql": 1}, {"sql": "SELECT 1", "source": "other"}):
                with self.assertRaises(ConnectorError) as raised:
                    await execute_sql(source(), arguments)
                self.assertFalse(raised.exception.dispatched)
            run.assert_not_called()

    @unittest.skipUnless(os.environ.get('TOOLBOX_TEST_PORT'), 'requires isolated PostgreSQL and official Toolbox')
    async def test_sql_command_is_data_and_database_controls_changes(self):
        from unittest.mock import AsyncMock

        s = source()
        claim = AsyncMock()
        await execute_sql(s, {"sql": "CREATE TABLE toolbox_orders (id int, label text)"}, before_call=claim)
        claim.assert_awaited_once()
        try:
            await execute_sql(s, {"sql": "INSERT INTO toolbox_orders VALUES (42, '${HOME}')"})
            self.assertEqual(await execute_sql(s, {"sql": "SELECT * FROM toolbox_orders"}),
                             [{"id": 42, "label": "${HOME}"}])
            self.assertEqual(await execute_sql(s, {"sql": "UPDATE toolbox_orders SET id=43 RETURNING id"}),
                             [{"id": 43}])
            self.assertEqual(await execute_sql(s, {"sql": "DELETE FROM toolbox_orders RETURNING id"}), [{"id": 43}])
        finally:
            await execute_sql(s, {"sql": "DROP TABLE toolbox_orders"})

    async def test_missing_binary_is_clear(self):
        with (patch.dict(os.environ, {'TASKONAUT_TOOLBOX_BINARY': ''}),
              self.assertRaisesRegex(ConnectorError, 'TASKONAUT_TOOLBOX_BINARY')):
            await relations(source())

    @unittest.skipUnless(os.environ.get('TOOLBOX_TEST_PORT'), 'requires isolated PostgreSQL and official Toolbox')
    async def test_real_toolbox_read_and_guards(self):
        s = source()
        found = await relations(s)
        self.assertTrue(any(r.table == 'items' and r.schema_name == 'public' and r.columns == ['id', 'label'] for r in found))
        self.assertEqual(await query(s, item_query(), {'item': 1}), [{'id': 1, 'label': 'hello'}])
        self.assertEqual(await query(s, item_query(), {'item': 999}), [])
        self.assertEqual(len(await query(s, item_query(parameters=[]), {})), 100)
        text_query = item_query(parameters=[QueryParameter(name='label', column='label', type='string')])
        self.assertEqual(await query(s, text_query, {'label': "' OR TRUE --"}), [])
        with self.assertRaises(ConnectorError):
            await query(s, item_query(), {'item': '1 OR 1=1'})
        with self.assertRaises(ConnectorError):
            await query(s, item_query(columns=['missing']), {'item': 1})
        with self.assertRaises(ConnectorError):
            await query(s, item_query(table='missing'), {'item': 1})
        with self.assertRaises(ConnectorError):
            await relations(s.model_copy(update={'password': type(s.password)('${HOME}')}))
        with self.assertRaises(ConnectorError):
            await _run(s, "INSERT INTO public.items VALUES (3, 'forbidden') RETURNING id", [], {})
        self.assertEqual(await query(s, item_query(), {'item': 3}), [])
