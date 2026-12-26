"""Display-only Slack mentions. Names never create users or grant personal access."""
import asyncio
import json
import re
import time

from .connector_errors import ConnectorError
from .slack_origin import installation_authority

SLACK_MENTION_BINDING_CHANGED = 'Slack mention binding changed'

MENTION = re.compile(r'<@([UW][A-Z0-9]{7,30})(?:\|[^<>\n]*)?>')
MAX_MENTIONS = 50


def profile_name(value, user):
    if not isinstance(value, str):
        return ''
    name = ' '.join(value.split())[:160]
    return '' if name in {user, 'Slack ' + user} else name


class SlackMentions:
    def __init__(self, store):
        self.store = store
        if store.schema_updates:
            initialize_schema(store)

    @staticmethod
    def queue_in(conn, message_id, instance_id, authority, team, content):
        if not instance_id or not authority or not re.fullmatch(r'T[A-Z0-9]{7,30}', team or ''):
            return
        users = list(dict.fromkeys(MENTION.findall(content)))[:MAX_MENTIONS]
        SlackMentions.queue_users_in(conn, message_id, instance_id, authority, team, users)

    @staticmethod
    def queue_users_in(conn, message_id, instance_id, authority, team, users):
        conn.executemany('''INSERT INTO slack_mention_names(instance_id,authority,team_id,user_id)
                            VALUES(?,?,?,?) ON CONFLICT DO NOTHING''',
                         [(instance_id, authority, team, user) for user in users])
        conn.executemany('''INSERT INTO slack_message_mentions(message_id,instance_id,authority,team_id,user_id)
                            VALUES(?,?,?,?,?) ON CONFLICT DO NOTHING''',
                         [(message_id, instance_id, authority, team, user) for user in users])

    def backfill(self, sources):
        with self.store.connect() as conn:
            for entry in sources:
                self.queue_users_in(conn, *entry)

    def decorate(self, messages, *, connection=None):
        # Receipt-backed provenance only: never reinterpret web text or assistant
        # examples as Slack markup. This also discovers pre-upgrade history.
        for message in messages:
            message.pop('slack_message_team', None)
        authored = [message for message in messages if message['role'] == 'user' and MENTION.search(message['content'])]
        if not authored:
            return

        def read_names(conn):
            pending = []
            for message in authored:
                binding = conn.execute('''SELECT t.instance_id,t.connection_authority,t.team_id
                    FROM messages m JOIN slack_threads t ON t.run_id=m.run_id
                    JOIN users u ON u.id=m.user_id AND u.kind='slack'
                      AND u.slack_instance_id=t.instance_id AND u.slack_team_id=t.team_id
                    WHERE m.id=? AND (EXISTS(SELECT 1 FROM slack_receipts r
                      WHERE r.run_id=m.run_id AND r.message_id=m.id AND r.instance_id=t.instance_id
                        AND r.team_id=t.team_id AND r.user_id=u.slack_user_id)
                      OR (m.client_id='initial' AND EXISTS(SELECT 1 FROM slack_events e
                        WHERE e.run_id=m.run_id AND e.instance_id=t.instance_id AND e.user_id=u.slack_user_id)))''',
                    (message['id'],),
                ).fetchone()
                if not binding or not binding['connection_authority']:
                    continue
                instance_id, authority, team = (binding[key] for key in ('instance_id', 'connection_authority', 'team_id'))
                users = tuple(dict.fromkeys(MENTION.findall(message['content'])))[:MAX_MENTIONS]
                pending.append((message['id'], instance_id, authority, team, users))
                targets = ','.join('(?)' for _ in users)
                names = {row['user_id']: row['name'] for row in conn.execute(f'''WITH targets(user_id) AS (VALUES {targets})
                    SELECT targets.user_id,n.name FROM targets LEFT JOIN slack_mention_names n
                       ON n.instance_id=? AND n.authority=? AND n.team_id=? AND n.user_id=targets.user_id''',
                    (*users, instance_id, authority, team),
                )}
                content = message.get('display_content', message['content'])
                displayed = MENTION.sub(
                    lambda match, names=names: '@' + names[match[1]] if names.get(match[1]) else match[0], content,
                )
                if displayed != content:
                    message['display_content'] = displayed
            return pending

        if connection is None:
            with self.store.connect() as conn:
                for entry in read_names(conn):
                    self.queue_users_in(conn, *entry)
        else:
            # Chat detail holds a read-only snapshot. Reuse its slot for names;
            # Store.connect releases it before these legacy backfill writes run.
            if pending := read_names(connection):
                connection.commit_callbacks.append(lambda: self.backfill(pending))

    @staticmethod
    def enabled(connectors, instance_id, expected, team):
        from .connection_authority import authority

        encrypted = connectors.connection_revision(instance_id)
        if not encrypted:
            return False
        bot = connectors.slack_installation(instance_id)
        if not (bot.get('installed') and bot.get('team_id') == team and 'users:read' in bot.get('scopes', [])
                and connectors.policy(instance_id)['enabled'] and connectors.connection_revision(instance_id) == encrypted):
            return False
        epoch = authority(json.loads(connectors.security.decrypt(encrypted)), encrypted)
        return installation_authority(epoch, team, bot.get('user_id')) == expected

    async def sync_due(self, connectors):
        rows = self.store.rows('''SELECT n.* FROM slack_mention_names n WHERE next_check<=?
            AND EXISTS(SELECT 1 FROM slack_message_mentions r JOIN messages m ON m.id=r.message_id
                WHERE r.instance_id=n.instance_id AND r.authority=n.authority
                  AND r.team_id=n.team_id AND r.user_id=n.user_id AND m.status!='deleted')
            ORDER BY next_check,user_id LIMIT 10''', (time.time(),))
        for row in rows:
            instance_id, authority, team = (row[key] for key in ('instance_id', 'authority', 'team_id'))
            name = row['name']
            retry_after = 300
            try:
                async with asyncio.timeout(8):
                    if not self.enabled(connectors, instance_id, authority, team):
                        raise ValueError(SLACK_MENTION_BINDING_CHANGED)
                    token = await connectors.slack_bot_token(instance_id)
                    if not self.enabled(connectors, instance_id, authority, team):
                        raise ValueError(SLACK_MENTION_BINDING_CHANGED)
                    result = await connectors.request('GET', 'https://slack.com/api/users.info',
                        headers={'Authorization': f'Bearer {token}'}, params={'user': row['user_id']},
                        allowed_errors=('user_not_found', 'missing_scope', 'ratelimited'))
                if not self.enabled(connectors, instance_id, authority, team):
                    raise ValueError(SLACK_MENTION_BINDING_CHANGED)
                user = result.get('user')
                if (not result.get('ok') or not isinstance(user, dict)
                        or user.get('id') != row['user_id'] or user.get('team_id') != team):
                    raise ValueError('Mention profile did not match')
                profile = user.get('profile') or {}
                resolved = (profile_name(profile.get('real_name'), row['user_id'])
                        or profile_name(profile.get('display_name'), row['user_id'])
                        or profile_name(user.get('real_name'), row['user_id']))
                if not resolved:
                    raise ValueError('Mention profile has no name')
                name = resolved
                retry_after = 3600
            except (ConnectorError, OSError, TimeoutError, TypeError, ValueError):
                # Keep the last known name (or the original ID); do not guess.
                pass
            self.store.execute('''UPDATE slack_mention_names SET name=?,next_check=?
                WHERE instance_id=? AND authority=? AND team_id=? AND user_id=?''',
                (name, time.time() + retry_after, instance_id, authority, team, row['user_id']))
            if name != row['name']:
                runs = self.store.rows('''SELECT DISTINCT m.run_id FROM slack_message_mentions r
                    JOIN messages m ON m.id=r.message_id
                    WHERE r.instance_id=? AND r.authority=? AND r.team_id=? AND r.user_id=? AND m.status!='deleted' ''',
                    (instance_id, authority, team, row['user_id']))
                for run in runs:
                    self.store.event(run['run_id'], 'chat', 'Slack mention names updated')
        return bool(rows)


def initialize_schema(store):
    with store.connect() as conn:
        conn.executescript('''
            CREATE TABLE IF NOT EXISTS slack_mention_names (
                instance_id TEXT NOT NULL, authority TEXT NOT NULL,
                team_id TEXT NOT NULL, user_id TEXT NOT NULL,
                name TEXT NOT NULL DEFAULT '', next_check REAL NOT NULL DEFAULT 0,
                PRIMARY KEY(instance_id,authority,team_id,user_id)
            );
            CREATE TABLE IF NOT EXISTS slack_message_mentions (
                message_id INTEGER NOT NULL REFERENCES messages(id),
                instance_id TEXT NOT NULL, authority TEXT NOT NULL,
                team_id TEXT NOT NULL, user_id TEXT NOT NULL,
                PRIMARY KEY(message_id,instance_id,authority,team_id,user_id)
            );
            CREATE INDEX IF NOT EXISTS idx_slack_mention_due
                ON slack_mention_names(instance_id,authority,team_id,next_check);
            CREATE INDEX IF NOT EXISTS idx_slack_mention_messages
                ON slack_message_mentions(instance_id,authority,team_id,user_id);
        ''')
