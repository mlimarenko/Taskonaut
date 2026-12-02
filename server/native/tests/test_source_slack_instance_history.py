import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from fastapi import HTTPException

from app.db import Store
from taskonaut.product_slack_conversations import SlackConversations


class SourceSlackInstanceHistoryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Store(Path(directory.name))
        self.addCleanup(self.store.close)
        self.conversations = SlackConversations(SimpleNamespace(
            store=self.store, runtime=SimpleNamespace(database=None)))

    def test_identity_and_history_are_instance_scoped(self):
        with self.store.connect() as conn:
            conn.execute("""INSERT INTO users(id,kind,name,created_at,updated_at,
                         slack_instance_id,slack_team_id,slack_user_id)
                         VALUES('preserved-id','slack','Earlier','now','now','one','team','user')""")
            first = self.store.slack_identity_in(conn, 'team', 'user', instance_id='one')
            second = self.store.slack_identity_in(conn, 'team', 'user', instance_id='two')
            self.assertEqual(first, 'preserved-id')
            self.assertNotEqual(first, second)
            self.assertEqual(second, self.store.slack_identity_in(conn, 'team', 'user', instance_id='two'))
            with self.assertRaises(ValueError):
                self.store.slack_identity_in(conn, 'team', 'user', instance_id='')
            for instance, run, owner in [('one', 'run-one', first), ('two', 'run-two', second)]:
                conn.execute("""INSERT INTO runs(id,prompt,repo_url,mode,status,plugins,created_at,updated_at,owner_id)
                             VALUES(?,'','','modal','idle','[]','now','now',?)""", (run, owner))
                conn.execute("""INSERT INTO slack_threads(instance_id,connection_authority,team_id,channel,thread_ts,run_id,started_ts)
                             VALUES(?,?,'team','channel','1',?,'1')""", (instance, 'authority-' + instance, run))
                conn.execute("""INSERT INTO slack_events(instance_id,event_id,run_id,channel,thread_ts,user_id,created_at)
                             VALUES(?,'same-event',?,'channel','1','user','now')""", (instance, run))
                conn.execute("""INSERT INTO slack_receipts(instance_id,event_id,team_id,channel,message_ts,user_id,run_id)
                             VALUES(?,'same-event','team','channel','1','user',?)""", (instance, run))
                message_id = conn.execute("""INSERT INTO messages(run_id,role,content,status,client_id,created_at,user_id)
                             VALUES(?,'user','Slack reply from user:\nhello','sent','reply','now',?) RETURNING id""",
                             (run, owner)).fetchone()[0]
                conn.execute("""INSERT INTO slack_receipts(instance_id,event_id,team_id,channel,message_ts,user_id,run_id,message_id)
                             VALUES(?,'reply-event','team','channel','2','user',?,?)""", (instance, run, message_id))
        self.assertEqual(self.store.messages('run-one')[0]['display_content'],
                         'Slack reply from Earlier:\nhello')
        self.assertEqual(self.store.messages('run-two')[0]['display_content'],
                         'Slack reply from Slack teammate:\nhello')
        origin = dict(instance_id='one', team_id='team', channel_id='channel', thread_ts='1',
                      message_ts='3', event_id='other', user_id='user')
        self.assertEqual(self.conversations._source(origin)['run_id'], 'run-one')
        origin['instance_id'] = 'two'
        self.assertEqual(self.conversations._source(origin)['run_id'], 'run-two')
        with self.assertRaises(HTTPException) as rejected:
            asyncio.run(self.conversations.resolve(
                None, SimpleNamespace(id=second), origin, {'authority': 'authority-one'},
                mentioned=True, command=''))
        self.assertEqual(rejected.exception.status_code, 403)
        accepted = asyncio.run(self.conversations.resolve(
            None, SimpleNamespace(id=second), origin, {'authority': 'authority-two'},
            mentioned=True, command=''))
        self.assertEqual(accepted.source['run_id'], 'run-two')


if __name__ == '__main__':
    unittest.main()
