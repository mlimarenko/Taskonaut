"""Owner-scoped personal Slack credentials and read selection. Never expose grant material."""
import asyncio
import json
import secrets
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Literal
from urllib.parse import urlencode
from uuid import uuid4

from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict

from .connector_errors import ConnectorError
from .database import INTEGRITY_ERRORS
from .db import database, now
from .security import digest

PERSONAL_SLACK_VERIFIED_ACCOUNT_REQUIRED = 'Sign in with a verified individual work account.'
PERSONAL_SLACK_NAME_TAKEN = 'Another personal Slack account uses that name.'
PERSONAL_SLACK_CONNECTION_NOT_FOUND = 'Personal Slack connection not found.'

LIMITATION = 'Personal Slack reads require your private web chat. Start a private chat, or disconnect personal Slack in Settings > Personal Slack to use organization access.'
FAILURE = 'Personal Slack access failed. Retry, or reconnect personal Slack in Settings > Personal Slack. Organization access was not used.'
KEYS = ('active_user_id', 'active_message_id', 'owner_id', 'private_owner_id', 'chat_enabled', 'token_hash', 'status', 'plugins', 'slack_instance_id', 'parent_run_id', 'deleted_at', 'deletion_requested_at')
OAUTH_STATE_PREFIX = 'personal-slack:'
NAME_MAX = 80
NOT_FOUND = 'personal_slack_not_found'
NAME_TAKEN = 'personal_slack_name_taken'
NAME_INVALID = 'personal_slack_name_invalid'


def _name(value: str) -> str:
    if not isinstance(value, str):
        raise ConnectorError('Enter a name for this personal Slack account.', code=NAME_INVALID)
    name = ' '.join(value.split())
    if (not 1 <= len(name) <= NAME_MAX
            or any(unicodedata.category(character).startswith('C') for character in name)):
        raise ConnectorError('Enter a personal Slack name of 1 to 80 characters without control characters.',
                             code=NAME_INVALID)
    return name


def _metadata(row) -> dict:
    connected = row['encrypted'] is not None
    health = row['health'] if connected and row['health'] in {'healthy', 'error'} else 'absent'
    return {'instance_id': row['instance_id'], 'name': row['name'],
            'label': row['label'] if connected else '', 'connected': connected, 'health': health}


def _policy(row) -> dict | None:
    """One stored policy or None; malformed material never becomes an empty exclusion list."""
    if row['enabled'] not in (0, 1) or row['read_only'] not in (0, 1) or not isinstance(row['excluded_tools'], str):
        return None
    try:
        excluded = json.loads(row['excluded_tools'])
    except (TypeError, ValueError):
        return None
    if (not isinstance(excluded, list) or any(not isinstance(name, str) or not name or len(name) > 150
                                              for name in excluded)):
        return None
    # A user token only reads; a stored read_only=0 never widens authority.
    return {'enabled': bool(row['enabled']), 'read_only': True,
            'excluded_tools': list(dict.fromkeys(excluded))}


class PersonalSlackInstance(BaseModel):
    """One named personal Slack credential; no grant material leaves the server."""
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    instance_id: str
    name: str
    label: str
    connected: bool
    health: Literal['healthy', 'error', 'absent']


class PersonalSlackCatalog(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    available: bool
    oauth_configured: bool
    limitation: str
    instances: list[PersonalSlackInstance]


class PersonalSlackName(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    name: str


class PersonalSlackOAuthStart(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    url: str


@dataclass
class Selection:
    owner: str | None
    revision: str | None
    run: dict | None
    capability: str
    credentials: dict = field(repr=False)
    instance: str | None = None
    personal: bool = True


class PersonalSlack:
    def __init__(self, store, security, settings, connectors, same_requester=None):
        self.store, self.security, self.settings, self.connectors = store, security, settings, connectors
        self.same_requester = same_requester
        self.locks = {}
        if store.schema_updates:
            initialize_schema(store)

    def owner(self, actor, *, policy=None):
        """Resolve the personal owner.

        ``policy`` may be a zero-argument reader for callers that already hold
        the authority transaction; otherwise the current policy is read here.
        """
        rows = self.store.rows('SELECT * FROM users WHERE id=?', (actor,)) if actor else []
        if not rows:
            if actor and self._usable(actor):
                raise ConnectorError('Sign in again with your individual work account.')
            return None
        user = rows[0]
        if user['kind'] in {'google', 'cloudflare', 'oidc'}:
            from .authentication import current_policy
            resolved = policy() if callable(policy) else policy
            if resolved is None:
                resolved = current_policy(self.store)
            if (not (self.settings.cloudflare_access_login or resolved.permits('oidc'))
                    or not self.settings.organization_identity_allowed(user['email'])):
                if self._usable(user['id']):
                    raise ConnectorError('Sign in again with your individual work account.')
                return None
            return user['id']
        if user['kind'] == 'slack':
            match = self.same_requester or getattr(self.connectors.slack_identities, 'same_requester', None)
            individuals = self.store.rows("SELECT id,email FROM users WHERE kind IN ('google','cloudflare','oidc')")
            candidates = [u['id'] for u in individuals if match and match(u['id'], actor)]
            if len(candidates) != 1:
                # A never-linked Slack sender has no personal owner/grant.
                # A stale or conflicting association is different: do not
                # silently treat it as absence and select shared credentials.
                associated = user.get('linked_user_id') or any(
                    user.get('email') and u['email'] == user['email'] for u in individuals)
                if (not candidates and not associated and not user.get('profile_conflict')
                        and user.get('link_status') not in {'review', 'email_changed'}):
                    return None
                raise ConnectorError('Verify your individual Slack account link before reading Slack.')
            return self.owner(candidates[0], policy=policy)
        return None

    def grants(self, owner, *, connection=None):
        """Exact grant rows for authority composition. Internal: never routed."""
        return self.store.rows('SELECT * FROM personal_slack_grants WHERE owner_id=? ORDER BY instance_id',
                               (owner,), connection=connection) if owner else []

    def grant(self, owner, instance_id, *, connection=None):
        rows = self.store.rows('SELECT * FROM personal_slack_grants WHERE owner_id=? AND instance_id=?',
                               (owner, instance_id), connection=connection) if owner and isinstance(instance_id, str) and instance_id else []
        return rows[0] if rows else None

    def _usable(self, owner):
        """A configured, enabled personal credential.

        A disabled or null-policy row never blocks an unrelated provider grant.
        """
        for row in self.grants(owner):
            policy = _policy(row)
            if row['encrypted'] is not None and policy and policy['enabled']:
                return True
        return False

    def instances(self, owner, *, connection=None):
        """Every usable named personal Slack credential, without grant material."""
        rows = [row for row in self.grants(owner, connection=connection) if _policy(row)]
        return [_metadata(row) for row in sorted(rows, key=lambda row: (row['name'].lower(), row['instance_id']))]

    def instance(self, owner, instance_id, *, connection=None):
        row = self.grant(owner, instance_id, connection=connection)
        return _metadata(row) if row else None

    def create(self, owner, name):
        if not isinstance(owner, str) or not owner:
            raise ConnectorError(PERSONAL_SLACK_VERIFIED_ACCOUNT_REQUIRED)
        name = _name(name)
        instance_id, stamp = str(uuid4()), now()
        try:
            with self.store.connect() as conn:
                conn.begin_write()
                if conn.execute('SELECT 1 FROM personal_slack_grants WHERE owner_id=? AND lower(name)=lower(?)',
                                (owner, name)).fetchone():
                    raise ConnectorError(PERSONAL_SLACK_NAME_TAKEN, code=NAME_TAKEN)
                conn.execute("""INSERT INTO personal_slack_grants
                    (owner_id,instance_id,name,revision,encrypted,label,health,enabled,read_only,excluded_tools,policy_audit,created_at,updated_at)
                    VALUES(?,?,?,?,NULL,'','absent',1,1,'[]',NULL,?,?)""",
                    (owner, instance_id, name, secrets.token_hex(24), stamp, stamp))
        except INTEGRITY_ERRORS as error:
            raise ConnectorError(PERSONAL_SLACK_NAME_TAKEN, code=NAME_TAKEN) from error
        return self.instance(owner, instance_id)

    def rename(self, owner, instance_id, name):
        name = _name(name)
        row = self.grant(owner, instance_id)
        if not row:
            raise ConnectorError(PERSONAL_SLACK_CONNECTION_NOT_FOUND, code=NOT_FOUND)
        try:
            with self.store.connect() as conn:
                conn.begin_write()
                if conn.execute('SELECT 1 FROM personal_slack_grants WHERE owner_id=? AND lower(name)=lower(?) '
                                'AND instance_id!=?', (owner, name, instance_id)).fetchone():
                    raise ConnectorError(PERSONAL_SLACK_NAME_TAKEN, code=NAME_TAKEN)
                conn.execute('UPDATE personal_slack_grants SET name=?,updated_at=? WHERE owner_id=? AND instance_id=?',
                             (name, now(), owner, instance_id))
        except INTEGRITY_ERRORS as error:
            raise ConnectorError(PERSONAL_SLACK_NAME_TAKEN, code=NAME_TAKEN) from error
        return self.instance(owner, instance_id)

    def disconnect(self, owner, instance_id):
        if not self.grant(owner, instance_id):
            raise ConnectorError(PERSONAL_SLACK_CONNECTION_NOT_FOUND, code=NOT_FOUND)
        self.store.execute("UPDATE personal_slack_grants SET encrypted=NULL,label='',health='absent',revision=?,updated_at=? "
                           "WHERE owner_id=? AND instance_id=?",
                           (secrets.token_hex(24), now(), owner, instance_id))
        return self.instance(owner, instance_id)

    def policy(self, owner, instance_id):
        row = self.grant(owner, instance_id)
        return _policy(row) if row else None

    def save(self, owner, instance_id, credentials, label, revision, *, refresh=False):
        from .connection_authority import AUTHORITY, authority, new_credentials
        if refresh:
            previous = self.grant(owner, instance_id)
            if not previous or previous["revision"] != revision or previous["encrypted"] is None:
                raise ConnectorError('Personal Slack changed. Retry from Settings > Personal Slack.')
            original = json.loads(self.security.decrypt(previous["encrypted"]))
            credentials = {**credentials, AUTHORITY: authority(original, previous["encrypted"])}
        else:
            credentials = new_credentials(credentials)
        fresh_revision = secrets.token_hex(24)
        changed = self.store.execute('''UPDATE personal_slack_grants SET encrypted=?,label=?,health='healthy',
            revision=?,updated_at=? WHERE owner_id=? AND instance_id=? AND revision=?''',
            (self.security.encrypt(json.dumps(credentials)), label, fresh_revision, now(), owner, instance_id, revision))
        if not changed:
            raise ConnectorError('Personal Slack changed. Retry from Settings > Personal Slack.')
        return fresh_revision

    def record_error(self, owner, instance_id, revision):
        self.store.execute("UPDATE personal_slack_grants SET health='error' "
                           "WHERE owner_id=? AND instance_id=? AND revision=?", (owner, instance_id, revision))

    def selected_owner(self, run):
        if not run:
            return None
        actor = run.get('active_user_id') or run.get('owner_id')
        return self.owner(actor)

    def eligible(self, run, owner):
        requester = (run.get('active_user_id') or run.get('owner_id')) if run else None
        if (not run or requester != owner or run.get('private_owner_id') != owner or not run.get('chat_enabled')
                or run.get('deleted_at') or run.get('deletion_requested_at') or run.get('swarm')
                or run.get('parent_run_id') or self.store.slack_source(run['id'])
                or self.store.rows('SELECT 1 FROM automation_runs WHERE run_id=?', (run['id'],))):
            raise ConnectorError(LIMITATION)

    def recheck(self, selection):
        run = selection.run
        if run:
            current = self.store.run(run['id'])
            if (not current or any(current.get(k) != run.get(k) for k in KEYS)
                    or self.selected_owner(current) != selection.owner):
                raise ConnectorError('The requester or turn changed. Retry your Slack read.')
            if 'plugins' in current and selection.instance not in current['plugins']:
                raise ConnectorError('Select this personal Slack account for the chat before reading it.')
        row = self.grant(selection.owner, selection.instance) if selection.instance else None
        if not row or row['encrypted'] is None or row['revision'] != selection.revision:
            raise ConnectorError('Personal Slack changed. Retry your Slack read.')
        policy = self.policy(selection.owner, selection.instance)
        if not policy or not policy['enabled']:
            raise ConnectorError('Personal Slack is disabled for this account.')
        self.eligible(run, selection.owner)

    async def select(self, run=None, capability='slack_thread', instance_id=None):
        owner = self.selected_owner(run)
        row = self.grant(owner, instance_id) if owner and instance_id else None
        if not row or row['encrypted'] is None:
            # A personal read never substitutes another instance or organization credentials.
            raise ConnectorError('Select a connected personal Slack account for this chat.')
        selected = Selection(owner, row['revision'], dict(run) if run else None, capability, {},
                             instance=instance_id, personal=True)
        self.recheck(selected)
        selected.credentials, selected.revision = await self.credentials(
            owner, instance_id, expected_revision=selected.revision)
        self.recheck(selected)
        return selected

    async def exchange(self, *, code=None, refresh_token=None):
        payload = {'client_id': self.settings.slack_client_id, 'client_secret': self.settings.slack_client_secret}
        if refresh_token:
            payload.update(grant_type='refresh_token', refresh_token=refresh_token)
        else:
            payload.update(code=code, redirect_uri=self.redirect_uri())
        result = await self.connectors.request('POST', 'https://slack.com/api/oauth.v2.access', data=payload)
        user = dict(result.get('authed_user') or result)
        if not user.get('access_token') or user.get('token_type') != 'user':
            raise ConnectorError(FAILURE)
        return {k: v for k, v in {**user, 'team_id': (result.get('team') or {}).get('id'),
                'user_id': user.get('id'), 'expires_at': time.time() + user['expires_in'] if user.get('expires_in') else 0}.items()
                if k in {'access_token', 'refresh_token', 'scope', 'team_id', 'user_id', 'expires_at'}}

    async def verify(self, credentials):
        result = await self.connectors.request('POST', 'https://slack.com/api/auth.test',
            headers={'Authorization': 'Bearer ' + credentials['access_token']})
        if not result.get('user_id') or not result.get('team_id'):
            raise ConnectorError(FAILURE)
        for key in ('team_id', 'user_id'):
            if credentials.get(key) and credentials[key] != result[key]:
                raise ConnectorError(FAILURE)
            credentials[key] = result[key]
        return str(result.get('team', 'Slack')) + ' · ' + str(result.get('user', result['user_id']))

    async def credentials(self, owner, instance_id, expected_revision=None):
        async with self.locks.setdefault((owner, instance_id), asyncio.Lock()):
            row = await database(self.grant, owner, instance_id)
            if not row or row['encrypted'] is None or (
                    expected_revision is not None and row['revision'] != expected_revision):
                raise ConnectorError('Personal Slack changed. Retry.')
            try:
                value = json.loads(self.security.decrypt(row['encrypted']))
                revision = row['revision']
                if value.get('expires_at') and value['expires_at'] < time.time() + 90:
                    if not value.get('refresh_token'):
                        raise ConnectorError(FAILURE)
                    fresh = await self.exchange(refresh_token=value['refresh_token'])
                    fresh['team_id'], fresh['user_id'] = value['team_id'], value['user_id']
                    label = await self.verify(fresh)
                    # Return the revision this CAS wrote. A later reauth may
                    # replace the grant; the caller's recheck catches that instead
                    # of pairing fresh credentials with another grant revision.
                    revision = await database(self.save, owner, instance_id, fresh, label, row['revision'], refresh=True)
                    value = fresh
                if not value.get('access_token'):
                    raise ConnectorError(FAILURE)
                return value, revision
            except Exception:  # noqa: BLE001 - credential reads fail closed for this grant only
                await database(self.record_error, owner, instance_id, row['revision'])
                raise ConnectorError(FAILURE) from None

    def redirect_uri(self):
        return self.connectors.redirect_uri('slack')

    @staticmethod
    def is_oauth_state(state):
        # Organization states use token_urlsafe, which cannot contain ':'.
        # The prefix selects the handler; its stored hash still authorizes it.
        return state.startswith(OAUTH_STATE_PREFIX)

    def catalog(self, owner):
        return {'available': bool(owner), 'oauth_configured': self.connectors.configured_oauth('slack'),
                'limitation': LIMITATION, 'instances': self.instances(owner)}

    def routes(self, app, checkpoints=None):
        async def flush():
            if checkpoints:
                await checkpoints.flush()

        def actor(request, mutation=False, required=True):
            sid = self.security.require(request, mutation=mutation)
            try:
                owner = self.owner(self.store.identity(self.security.session_info(request)))
            except ConnectorError:
                raise HTTPException(403, PERSONAL_SLACK_VERIFIED_ACCOUNT_REQUIRED) from None
            if required and not owner:
                raise HTTPException(403, PERSONAL_SLACK_VERIFIED_ACCOUNT_REQUIRED)
            return sid, owner

        def found(owner, instance_id):
            row = self.instance(owner, instance_id)
            if not row:
                raise HTTPException(404, PERSONAL_SLACK_CONNECTION_NOT_FOUND)
            return row

        def failed(error):
            if error.code == NOT_FOUND:
                return HTTPException(404, PERSONAL_SLACK_CONNECTION_NOT_FOUND)
            if error.code == NAME_TAKEN:
                return HTTPException(409, PERSONAL_SLACK_NAME_TAKEN)
            if error.code == NAME_INVALID:
                return HTTPException(422, str(error))
            return HTTPException(409, str(error))

        @app.get('/api/connections/slack/personal', operation_id='getPersonalSlack')
        async def catalog(request: Request) -> PersonalSlackCatalog:
            _, owner = await database(actor, request, required=False)
            return await database(self.catalog, owner)

        @app.post('/api/connections/slack/personal', operation_id='createPersonalSlack')
        async def create(request: Request, body: PersonalSlackName) -> PersonalSlackInstance:
            _, owner = await database(actor, request, True)
            try:
                return await database(self.create, owner, body.name)
            except ConnectorError as error:
                raise failed(error) from None

        @app.patch('/api/connections/slack/personal/{instance_id}', operation_id='renamePersonalSlack')
        async def rename(request: Request, body: PersonalSlackName, instance_id: str) -> PersonalSlackInstance:
            _, owner = await database(actor, request, True)
            try:
                return await database(self.rename, owner, instance_id, body.name)
            except ConnectorError as error:
                raise failed(error) from None

        @app.delete('/api/connections/slack/personal/{instance_id}', operation_id='disconnectPersonalSlack')
        async def disconnect(request: Request, instance_id: str) -> PersonalSlackInstance:
            _, owner = await database(actor, request, True)
            found(owner, instance_id)
            result = await database(self.disconnect, owner, instance_id)
            await flush()
            return result

        @app.post('/api/connections/slack/personal/{instance_id}/oauth', operation_id='startPersonalSlackOAuth')
        async def start(request: Request, instance_id: str) -> PersonalSlackOAuthStart:
            sid, owner = await database(actor, request, True)
            found(owner, instance_id)
            if not self.connectors.configured_oauth('slack'):
                raise HTTPException(409, 'Configure the Slack OAuth client first.')
            state = OAUTH_STATE_PREFIX + secrets.token_urlsafe(32)
            row = await database(self.grant, owner, instance_id)
            await database(self.store.execute, 'INSERT INTO personal_slack_states(state_hash,session_hash,owner_id,instance_id,revision,expires) VALUES(?,?,?,?,?,?)',
                (digest(state), digest(sid), owner, instance_id, row['revision'], time.time() + 600))
            await flush()
            return PersonalSlackOAuthStart(url='https://slack.com/oauth/v2/authorize?' + urlencode({
                'client_id': self.settings.slack_client_id, 'redirect_uri': self.redirect_uri(), 'state': state,
                'user_scope': 'search:read,channels:history,groups:history,im:history,mpim:history'}))

        async def callback(request: Request, state: str = '', code: str = '', error: str = ''):
            sid, owner = await database(actor, request)
            def consume():
                # Consume exactly the state the start route stored, including its
                # instance and revision. A changed owner, instance or grant
                # revision leaves no state row and stops before any provider call.
                with self.store.connect() as conn:
                    conn.begin_write()
                    row = conn.execute('SELECT s.instance_id,s.revision FROM personal_slack_states s '
                        'JOIN personal_slack_grants g ON g.owner_id=s.owner_id AND g.instance_id=s.instance_id '
                        'WHERE s.state_hash=? AND s.session_hash=? AND s.owner_id=? AND s.expires>? '
                        'AND g.revision=s.revision',
                        (digest(state), digest(sid), owner, time.time())).fetchone()
                    if not row:
                        return None
                    changed = conn.execute('DELETE FROM personal_slack_states WHERE state_hash=? AND session_hash=? '
                        'AND owner_id=? AND instance_id=? AND revision=? AND expires>?',
                        (digest(state), digest(sid), owner, row['instance_id'], row['revision'], time.time())).rowcount
                    return row if changed == 1 else None
            row = await database(consume)
            await flush()
            if not row:
                raise HTTPException(400, 'Expired or invalid personal Slack request. Start again.')
            if error or not code:
                return RedirectResponse('/?connection=cancelled#settings/connections/personal', status_code=303)
            instance_id = row['instance_id']
            if not await database(self.instance, owner, instance_id):
                raise HTTPException(400, 'Expired or invalid personal Slack request. Start again.')
            try:
                credentials = await self.exchange(code=code)
                label = await self.verify(credentials)
                current_sid, current_owner = await database(actor, request)
                if (current_sid, current_owner) != (sid, owner):
                    raise HTTPException(403, 'Sign in again with your verified individual work account.')
                await database(self.save, owner, instance_id, credentials, label, row['revision'])
            except HTTPException:
                raise
            except Exception:  # noqa: BLE001 - provider and storage failures share one safe receipt
                raise HTTPException(409, FAILURE) from None
            await flush()
            return RedirectResponse('/?connection=success#settings/connections/personal', status_code=303)

        @app.post('/api/connections/slack/personal/{instance_id}/check', operation_id='checkPersonalSlack')
        async def check(request: Request, instance_id: str) -> PersonalSlackInstance:
            sid, owner = await database(actor, request, True)
            found(owner, instance_id)
            revision = None
            try:
                credentials, revision = await self.credentials(owner, instance_id)
                label = await self.verify(credentials)
                current_sid, current_owner = await database(actor, request)
                if (current_sid, current_owner) != (sid, owner):
                    raise HTTPException(403, 'Sign in again with your verified individual work account.')
                await database(self.save, owner, instance_id, credentials, label, revision, refresh=True)
            except HTTPException:
                raise
            except Exception:  # noqa: BLE001 - provider and storage failures share one safe receipt
                if revision:
                    await database(self.record_error, owner, instance_id, revision)
                await flush()
                raise HTTPException(409, FAILURE) from None
            await flush()
            return await database(self.instance, owner, instance_id)

        return callback


from .schema_initializers import initialize_personal_slack as initialize_schema
