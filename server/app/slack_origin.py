"""Authenticated provenance for our Slack posts, including bot events without user IDs."""
import hashlib
import hmac
import json

from .connector_errors import ConnectorError
from .slack_format import ID


def installation_authority(epoch, team, bot_user):
    return hashlib.sha256(json.dumps({
        'epoch': epoch, 'team': team, 'bot': bot_user,
    }, sort_keys=True).encode()).hexdigest()


async def verify_organization_installation(connectors, credentials, user_auth):
    """Bind an organization OAuth bot to its verified app and workspace."""
    team = user_auth.get('team_id')
    if user_auth.get('ok') is not True or not isinstance(team, str) or not team.startswith('T') or not ID.fullmatch(team):
        raise ConnectorError('Slack did not verify the organization workspace.', dispatched=False)
    if credentials.get('team_id') not in (None, team):
        raise ConnectorError('The Slack organization workspace changed.', dispatched=False)
    user_id = credentials.get('id')
    if user_id and user_auth.get('user_id') != user_id:
        raise ConnectorError('The Slack organization user changed.', dispatched=False)
    credentials['team_id'] = team
    bot = credentials.get('bot')
    if not isinstance(bot, dict) or not bot.get('access_token'):
        return
    bot.pop('slack_ingress', None)
    result = await connectors.request('POST', 'https://slack.com/api/auth.test',
        headers={'Authorization': 'Bearer ' + bot['access_token']})
    oauth_team = bot.get('team')
    bot_user, app = bot.get('bot_user_id'), bot.get('app_id')
    if (
        result.get('ok') is not True or result.get('team_id') != team
        or not isinstance(oauth_team, dict) or oauth_team.get('id') != team
        or not isinstance(bot_user, str) or result.get('user_id') != bot_user or not ID.fullmatch(bot_user)
        or not result.get('bot_id')
    ):
        raise ConnectorError('Slack did not verify that the organization user and bot share a workspace.', dispatched=False)
    if bot.get('bot_id') not in (None, result['bot_id']):
        raise ConnectorError('The Slack organization bot changed.', dispatched=False)
    bot['bot_id'] = result['bot_id']
    bot['slack_ingress'] = bool(
        credentials.get('kind') == 'oauth'
        and isinstance(app, str) and app.startswith('A') and ID.fullmatch(app)
        and bot.get('is_enterprise_install') is False and result.get('is_enterprise_install') is not True
    )


def signature(secret, instance_id, team, channel, text):
    payload = json.dumps(['taskonaut.slack.v1', instance_id, team, channel, text], ensure_ascii=False, separators=(',', ':'))
    return hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()


def metadata(connectors, channel, text, *, instance_id):
    team = connectors.slack_installation(instance_id).get('team_id')
    return {'event_type': 'taskonaut_message', 'event_payload': {
        'signature': signature(connectors.security.secret, instance_id, team, channel, text)}}


def is_self(connectors, message, channel, *, instance_id):
    bot = connectors.slack_installation(instance_id)
    if message.get('user') and message['user'] == bot.get('user_id'):
        return True
    if message.get('bot_id') and message['bot_id'] == bot.get('bot_id'):
        return True
    author_app = message.get('app_id') or (message.get('bot_profile') or {}).get('app_id')
    if author_app and author_app == bot.get('app_id'):
        return True
    data = message.get('metadata') or {}
    received = (data.get('event_payload') or {}).get('signature')
    if data.get('event_type') != 'taskonaut_message' or not isinstance(received, str):
        return False
    return hmac.compare_digest(received, signature(connectors.security.secret, instance_id,
        bot.get('team_id'), channel, message.get('text') or ''))
