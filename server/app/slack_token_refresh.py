"""Rotate Slack credentials once and persist them before honoring cancellation."""

import asyncio
import time

from .connection_authority import authority, refresh_connection
from .connector_errors import ConnectorError
from .connectors import fenced_credential_transport, published_dispatch_authorization


async def _exchange(connectors, refresh_token):
    """The token exchange belongs to the fence, not to the dispatched operation.

    The refresh authorized its exact instance before taking the fence, so the
    exchange must not enter the per-dispatch recheck that would reborrow the
    Store transaction the fence holds.
    """
    with fenced_credential_transport():
        return await connectors.exchange('slack', refresh_token=refresh_token)


def _retain_audience(current, fresh, *, bot):
    if fresh.get('token_type') not in (None, 'bot' if bot else 'user'):
        raise ConnectorError('Slack returned a different grant type. Reconnect this instance.', dispatched=False)
    keys = ('bot_user_id', 'bot_id', 'app_id') if bot else ('id', 'user_id', 'team_id')
    for key in keys:
        value = current.get(key)
        if value is not None:
            if fresh.get(key) not in (None, value):
                raise ConnectorError('Slack returned a different account. Reconnect this instance.', dispatched=False)
            fresh[key] = value
    if bot:
        team = (current.get('team') or {}).get('id')
        refreshed_team = (fresh.get('team') or {}).get('id')
        if team and refreshed_team not in (None, team):
            raise ConnectorError('Slack returned a different workspace. Reconnect this instance.', dispatched=False)
        if team and refreshed_team is None:
            fresh['team'] = current['team']


def refresh_slack_token(connectors, instance_id, original, *, bot=False):
    """Called through drained database work, with no database handle on the event loop.

    Acquire write ownership before consuming a rotating provider credential.
    The instance-scoped writer shares canonical admission's read lock, so a
    browser awaiting this refresh cannot block its own credential persistence.
    It also serializes user/bot refreshes across processes. Revocation retains
    the exclusive canonical writer lock and the saved installation epoch.

    The dispatch authorization runs once before that fence: it re-reads the
    source Store, which cannot be borrowed again while this refresh owns the
    instance's write transaction.
    """
    previous = connectors._require_credentials(original)
    authorize = published_dispatch_authorization()
    if authorize is not None:
        asyncio.run(authorize())
    with connectors.store.connect(write_scope=f'connection-refresh:{instance_id}') as connection:
        connection.begin_write()
        row = connectors._for_provider(instance_id, 'slack', connection=connection)
        if (row['instance_id'] != original['instance_id'] or row['generation'] != original['generation']
                or row['encrypted'] is None):
            raise ConnectorError('The Slack connection changed.', code='access_changed', dispatched=False)
        credentials = connectors._decrypt(row)
        if authority(credentials, row['encrypted']) != authority(previous, original['encrypted']):
            raise ConnectorError('The Slack connection changed.', code='access_changed', dispatched=False)
        selected = credentials.get('bot', {}) if bot else credentials
        if selected.get('expires_at', 0) and selected['expires_at'] < time.time() + 90:
            if not selected.get('refresh_token'):
                raise ConnectorError('The Slack connection expired. Reconnect Slack.', dispatched=False)
            # The caller drains this entire operation. A browser timeout must
            # not discard the replacement after Slack consumes the old token.
            fresh = asyncio.run(_exchange(connectors, selected['refresh_token']))
            _retain_audience(selected, fresh, bot=bot)
            if bot:
                credentials['bot'] = {**selected, **fresh}
            else:
                fresh.pop('bot', None)
                if credentials.get('bot'):
                    fresh['bot'] = credentials['bot']
                credentials = fresh
            credentials = refresh_connection(
                connectors.store, connectors.security, instance_id, row, credentials, connection=connection,
            )
        return credentials
