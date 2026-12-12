"""Instance-scoped GitHub App registration/installation; no per-user GitHub OAuth.

Every admin route names one canonical connection instance. OAuth state rows carry
that instance and its captured generation, are redeemed once, and the final save
is a generation compare-and-set, so a revoke or re-enrollment between the GitHub
redirect and the save cannot enroll stale authority. The public callback URLs stay
fixed because a registered App stores them at GitHub.
"""
import html
import json
import re
import secrets
import time
from typing import Annotated, Any, Literal
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr, StrictInt, ValidationError

from .connection_authority import save_if_unchanged
from .connector_errors import ConnectorError
from .github import MANIFEST_PERMISSIONS, require_protection_permission, supports_permissions
from .github_repositories import positive_id
from .security import digest

EXPIRED = 'Expired or invalid GitHub setup. Start again from Connections.'
CHANGED = 'The GitHub connection changed. Start setup again from Connections.'


class ExistingApp(BaseModel):
    model_config = ConfigDict(extra='forbid')
    app_id: int = Field(gt=0)
    private_key: SecretStr = Field(min_length=100, max_length=20000)


class GitHubOrganization(BaseModel):
    organization: str = Field(pattern=r'^[A-Za-z0-9][A-Za-z0-9-]{0,38}$')


class GitHubRepositoryIds(BaseModel):
    repository_ids: list[Annotated[StrictInt, Field(gt=0)]] = Field(min_length=1, max_length=1000)


class GitHubSetupResponse(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)


class GitHubSetupRedirect(GitHubSetupResponse):
    """Continue setup on GitHub or the registration page (absolute GitHub or relative URL)."""
    url: str


class GitHubSetupConnected(GitHubSetupResponse):
    connected: Literal[True]


class GitHubRepositoryOption(GitHubSetupResponse):
    id: int
    full_name: str


class GitHubConnectionRefresh(GitHubSetupResponse):
    connected: Literal[True]
    repositories: list[GitHubRepositoryOption]


class GitHubRepositoryChoices(GitHubSetupResponse):
    repositories: list[GitHubRepositoryOption]
    selected_ids: list[int]
    installation_url: str


class GitHubRepositorySelection(GitHubSetupResponse):
    repositories: list[GitHubRepositoryOption]


def json_body(model: type[BaseModel], *, required: bool = True) -> dict[str, Any]:
    """Document a body the handler parses itself, keeping its size limit and friendly 422 text."""
    return {'requestBody': {'required': required, 'content': {'application/json': {
        'schema': model.model_json_schema(ref_template='#/components/schemas/{model}'),
    }}}}


REGISTRATION_STYLE = """
:root{color-scheme:light dark;--bg:#151b25;--surface:#1d2633;--fg:#edf2fa;--muted:#a7b5c9;--border:#334156;--primary:#8fb2ff;--primary-fg:#13203a;--focus:#8fb2ff;font-family:"Medeo Sans","Geist",ui-sans-serif,system-ui,sans-serif}
@media (prefers-color-scheme: light){:root{--bg:#f7f9fc;--surface:#fff;--fg:#1b2638;--muted:#5b6b82;--border:#e0e6ef;--primary:#315bcb;--primary-fg:#fff;--focus:#315bcb}}
*{box-sizing:border-box}
html,body{margin:0;background:var(--bg);color:var(--fg)}
body{min-height:100dvh;padding:clamp(16px,4vw,32px)}
main{width:min(720px,100%);margin:clamp(8px,6vw,56px) auto;background:var(--surface);border:1px solid var(--border);border-radius:12px;padding:clamp(18px,4vw,32px);box-shadow:0 16px 48px #0003}
h1{font-size:clamp(1.5rem,1.2rem + .9vw,1.875rem);line-height:1.2;margin:0 0 16px;font-weight:600}
p{max-width:70ch;margin:0 0 16px;line-height:1.55;overflow-wrap:anywhere}
code{font-family:"Medeo Mono","Geist Mono",ui-monospace,monospace;font-size:.875em;background:color-mix(in srgb,var(--fg) 8%,transparent);padding:.1em .3em;border-radius:4px;overflow-wrap:anywhere}
form{margin:24px 0 0}
button{min-height:44px;max-width:100%;padding:10px 18px;border:1px solid transparent;border-radius:8px;background:var(--primary);color:var(--primary-fg);font:inherit;font-weight:600;line-height:1.35;overflow-wrap:anywhere;cursor:pointer}
button:hover{background:color-mix(in srgb,var(--primary) 88%,var(--fg))}
button:focus-visible{outline:2px solid var(--focus);outline-offset:3px}
@media (max-width:480px){main{padding:16px}button{width:100%}}
@media (prefers-reduced-motion: reduce){*{transition:none !important;animation:none !important}}
"""


def registration_page(owner: str, action: str, manifest: dict[str, Any]) -> str:
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="color-scheme" content="light dark">'
        '<title>Connect GitHub · Taskonaut</title>'
        '<style>' + REGISTRATION_STYLE + '</style></head><body><main>'
        '<h1>Connect GitHub for your organization</h1><p>Organization: <strong>' + html.escape(owner) + '</strong>. Select repositories on GitHub; manage the selection in Taskonaut afterward.</p>'
        '<p>Taskonaut can read code, create normal pull requests, and update or comment on Taskonaut PRs created by any chat in this workspace under the current GitHub connection without an administrator approval step. It cannot approve or merge pull requests, '
        'enable auto-merge, or change credential and access-control files.</p>'
        '<p>Publishing changes to <code>.github/workflows/</code> requires Workflows write permission. '
        'For an existing app, an organization owner can enable this in GitHub → Organization settings → Developer settings → GitHub Apps → your app → Permissions &amp; events, '
        'then approve the updated installation permissions. Ordinary code and composite actions use Contents access.</p>'
        '<p>CI tools read check results, workflow runs, jobs and complete paginated job logs. They require Checks, Commit statuses and Actions read access; '
        'they cannot rerun, cancel or modify workflows.</p>'
        '<p>Taskonaut can inspect repository rulesets and change their required reviewing teams and file patterns when requested. '
        'Ruleset edits preserve approval counts, code owner review, status checks and other settings. '
        'This requires Administration write access in addition to Contents and Pull requests write permissions. The credential stays on the server; '
        'Taskonaut agents receive only the specific operations listed above. No personal GitHub sign-in is needed for teammates.</p>'
        '<form method="post" action="' + html.escape(action, quote=True) + '"><input type="hidden" name="manifest" value="'
        + html.escape(json.dumps(manifest), quote=True) + '"><button type="submit">Continue to GitHub</button></form></main></body></html>'
    )


def routes(connectors, security, store, settings):
    router = APIRouter()
    if store.schema_updates:
        initialize_schema(store)

    def bound(instance_id, request, sid):
        """Keep every setup request, including token minting, on the admitted generation."""
        try:
            github = connectors.github.for_instance(instance_id)
        except ValueError:
            raise HTTPException(404, 'This GitHub connection was not found. Reload Connections.') from None
        except ConnectorError as error:
            if error.code == 'connection_not_found':
                raise HTTPException(404, 'This GitHub connection was not found. Reload Connections.') from None
            raise HTTPException(409, 'The selected connection is not a GitHub App connection. Start again from Connections.') from None
        generation = github.enrollment_generation
        send = github.request

        def authorize():
            if security.require(request, admin=True) != sid:
                raise HTTPException(409, 'The administrator session changed. Start setup again from Connections.')
            require_generation(instance_id, generation)

        async def guarded_request(*args, **kwargs):
            authorize()
            response = await send(*args, **kwargs)
            authorize()
            return response

        github.request = guarded_request
        return github

    def require_generation(instance_id, expected):
        if connectors.instance(instance_id)['generation'] != expected:
            raise HTTPException(409, CHANGED)

    def state_for(sid, provider, github, *, registration=None):
        """One opaque state bound to this session, purpose, instance and generation."""
        state = secrets.token_urlsafe(32)
        with store.connect() as conn:
            conn.begin_write()
            github.fence_instance(conn)
            conn.execute('DELETE FROM oauth_states WHERE expires<?', (time.time(),))
            conn.execute('DELETE FROM github_registration WHERE state_hash NOT IN (SELECT state_hash FROM oauth_states)')
            conn.execute('INSERT INTO oauth_states(state_hash,provider,session_id,expires,instance_id,expected_generation) '
                         'VALUES(?,?,?,?,?,?)', (digest(state), provider, digest(sid), time.time() + 900,
                                                  github.require_instance(), github.enrollment_generation))
            if registration is not None:
                conn.execute('INSERT INTO github_registration(state_hash,owner_id,owner_login) VALUES(?,?,?)',
                             (digest(state), registration['id'], registration['login']))
        return state

    def peek_state(sid, provider, state):
        """Read a pending state without consuming it; the registration form stays repeatable."""
        if not state or len(state) > 200:
            raise HTTPException(400, EXPIRED)
        rows = store.rows('SELECT instance_id,expected_generation FROM oauth_states '
                          'WHERE state_hash=? AND provider=? AND session_id=? AND expires>?',
                          (digest(state), provider, digest(sid), time.time()))
        if not rows or not rows[0]['instance_id'] or type(rows[0]['expected_generation']) is not int:
            raise HTTPException(400, EXPIRED)
        return rows[0]['instance_id'], rows[0]['expected_generation']

    def redeem_state(sid, provider, state):
        """Delete the exact session/purpose/unexpired state; a replay finds no row."""
        if not state or len(state) > 200:
            raise HTTPException(400, EXPIRED)
        with store.connect() as conn:
            conn.begin_write()
            row = conn.execute(
                'DELETE FROM oauth_states WHERE state_hash=? AND provider=? AND session_id=? AND expires>? '
                'RETURNING instance_id,expected_generation',
                (digest(state), provider, digest(sid), time.time())).fetchone()
            if row is None or not row['instance_id'] or type(row['expected_generation']) is not int:
                raise HTTPException(400, EXPIRED)
            owner = None
            if provider == 'github_app':
                owner = conn.execute('DELETE FROM github_registration WHERE state_hash=? RETURNING owner_id,owner_login',
                                     (digest(state),)).fetchone()
                if owner is None:
                    raise HTTPException(400, 'Start GitHub registration again from Connections.')
        return row['instance_id'], row['expected_generation'], owner

    def registration_owner(state):
        rows = store.rows('SELECT * FROM github_registration WHERE state_hash=?', (digest(state),))
        if not rows:
            raise HTTPException(400, 'Start GitHub registration again from Connections.')
        return rows[0]

    def install_url(github, sid):
        slug = github.app_config()['slug']
        state = state_for(sid, 'github', github)
        return 'https://github.com/apps/' + slug + '/installations/new?' + urlencode({'state': state})

    def app_headers(github, config):
        return {'Authorization': 'Bearer ' + github.app_jwt(config)}

    def locked_snapshot(request, sid, github, instance_id, expected, app_revision):
        """Re-admit the same session, redeemed generation and App after the lock wait.

        A setup request redeems its state, binds the facade and only then waits
        for ``setup_lock``; the instance, the administrator session and the App
        row must still be the redeemed ones before any provider request.
        """
        if security.require(request, admin=True) != sid:
            raise HTTPException(409, 'The administrator session changed. Start setup again from Connections.')
        if connectors.instance(instance_id)['generation'] != expected:
            raise HTTPException(409, CHANGED)
        if github.app_revision() != app_revision:
            raise HTTPException(409, 'The GitHub App changed. Start setup again from Connections.')

    @router.post('/api/product/connections/{instance_id}/github/app', operation_id='connectExistingGitHubApp',
                 openapi_extra=json_body(ExistingApp))
    async def existing_app(instance_id: str, request: Request) -> GitHubSetupRedirect:
        sid = security.require(request, mutation=True, admin=True)
        raw = await request.body()
        if len(raw) > 24000:
            raise HTTPException(413, 'The GitHub App key file is too large.')
        try:
            args = ExistingApp.model_validate_json(raw)
        except ValidationError:
            raise HTTPException(422, 'Provide a GitHub App ID and its PEM private key.') from None
        github = bound(instance_id, request, sid)
        expected, revision = github.enrollment_generation, github.app_revision()
        async with github.setup_lock:
            locked_snapshot(request, sid, github, instance_id, expected, revision)
            previous = github.app_config()
            if previous and previous.get('id') != args.app_id:
                raise HTTPException(409, 'A different GitHub App is already registered. Keep the existing organization app.')
            config = {'id': args.app_id, 'pem': args.private_key.get_secret_value()}
            data = await github.request('GET', '/app', headers=app_headers(github, config))
            if (data.get('id') != args.app_id or data.get('owner', {}).get('type') != 'Organization'
                    or not positive_id(data.get('owner', {}).get('id'))
                    or not supports_permissions(data.get('permissions'))
                    or not re.fullmatch(r'[a-z0-9][a-z0-9-]*', data.get('slug', ''))):
                raise ConnectorError('Use the organization-owned App with Contents and Pull requests write access, plus Metadata read access. Additional permissions are supported.')
            require_protection_permission(data.get('permissions'))
            config.update(slug=data['slug'], owner_id=data['owner']['id'], owner_login=data['owner']['login'])
            # A renamed organization login or App slug is display metadata: the
            # signing identity hashed by connection_version is unchanged, so the
            # write takes no audit revision and no extra generation.
            audit_action = None
            if github.app_identity(previous) != github.app_identity(config):
                audit_action = ('Registered organization GitHub App; repository access awaits installation'
                                if not previous else
                                'Replaced the organization GitHub App signing key; repository access awaits installation')
            if previous != config:
                github.save_app(config, expected_generation=expected,
                                expected_app=revision, audit_action=audit_action)
            return GitHubSetupRedirect(url=install_url(github, sid))

    @router.post('/api/product/connections/{instance_id}/github/oauth', operation_id='startGitHubConnection',
                 openapi_extra=json_body(GitHubOrganization, required=False))
    async def start(instance_id: str, request: Request) -> GitHubSetupConnected | GitHubSetupRedirect:
        """Without a registered App, ``organization`` is required to register one."""
        sid = security.require(request, mutation=True, admin=True)
        github = bound(instance_id, request, sid)
        if github.app_config():
            if github.saved_credentials():
                await github.refresh_connection()
                return GitHubSetupConnected(connected=True)
            return GitHubSetupRedirect(url=install_url(github, sid))
        try:
            owner = GitHubOrganization.model_validate_json(await request.body() or b'{}').organization
        except ValidationError:
            raise HTTPException(422, 'Enter your GitHub organization.') from None
        organization = await github.request('GET', '/orgs/' + owner)
        if not positive_id(organization.get('id')) or organization.get('type') != 'Organization' or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9-]{0,38}', organization.get('login', '')):
            raise ConnectorError('GitHub did not confirm the organization.')
        state = state_for(sid, 'github_app', github, registration=organization)
        return GitHubSetupRedirect(url='/auth/github/register?' + urlencode({'state': state}))

    @router.post('/api/product/connections/{instance_id}/github/refresh', operation_id='refreshGitHubConnection')
    async def refresh(instance_id: str, request: Request) -> GitHubConnectionRefresh:
        sid = security.require(request, mutation=True, admin=True)
        github = bound(instance_id, request, sid)
        await github.refresh_connection()
        return GitHubConnectionRefresh(connected=True, repositories=github.repository_options())

    @router.get('/api/product/connections/{instance_id}/github/repositories', operation_id='listGitHubRepositories')
    async def repositories(instance_id: str, request: Request) -> GitHubRepositoryChoices:
        sid = security.require(request, admin=True)
        github = bound(instance_id, request, sid)
        current = await github.ensure_connection()
        discovered = await github.discover_repositories(current['installation_id'])
        options = {r['id']: r for r in github.repository_options(discovered)}
        options.update({r['id']: r for r in github.repository_options(current)})
        return GitHubRepositoryChoices(
            repositories=sorted(options.values(), key=lambda r: r['full_name'].lower()),
            selected_ids=github.connected_ids(current),
            installation_url=f"https://github.com/apps/{github.app_config()['slug']}/installations/{current['installation_id']}")

    @router.post('/api/product/connections/{instance_id}/github/repositories', operation_id='selectGitHubRepositories',
                 openapi_extra=json_body(GitHubRepositoryIds))
    async def select_repositories(instance_id: str, request: Request) -> GitHubRepositorySelection:
        sid = security.require(request, mutation=True, admin=True)
        try:
            ids = GitHubRepositoryIds.model_validate_json(await request.body()).repository_ids
        except ValidationError:
            raise HTTPException(422, 'Select at least one repository using its GitHub ID.') from None
        github = bound(instance_id, request, sid)
        async with github.setup_lock:
            current, revision = github.credential_snapshot()
            generation = github.enrollment_generation
            discovered = await github.discover_repositories(current['installation_id'])
            allowed = set(discovered['repository_ids']) | set(current['repository_ids'])
            if not set(ids) <= allowed:
                raise HTTPException(403, 'A selected repository is unavailable to this installation.')
            if set(ids) == set(current['repository_ids']):
                # Same selection: refresh rewrites only display labels and health
                # under its own generation fence, so the canonical authority and
                # its audit revision stay untouched.
                await github.refresh_connection()
                updated = current
            else:
                updated = {**current, 'repository_ids': list(dict.fromkeys(ids))}
                label = await github.verify(updated)
                save_if_unchanged(
                    store, security, instance_id, updated, label, revision,
                    expected_generation=generation,
                    audit_action='Updated selected permanent repository IDs: ' + ', '.join(map(str, ids)))
            return GitHubRepositorySelection(repositories=github.repository_options(updated))

    @router.get('/auth/github/register')
    async def registration(request: Request, state: str = ''):
        sid = security.require(request, admin=True)
        instance_id, expected = peek_state(sid, 'github_app', state)
        require_generation(instance_id, expected)
        bound(instance_id, request, sid)
        owner = registration_owner(state)['owner_login']
        origin = settings.public_url.rstrip('/')
        manifest = {'name': 'Taskonaut ' + owner, 'url': origin,
                    'description': 'Shared Taskonaut integration for code, PRs and ruleset required reviewers; agents cannot approve or merge PRs.',
                    'redirect_url': origin + '/oauth/github/app-callback',
                    'setup_url': origin + '/oauth/github/callback', 'setup_on_update': True,
                    'hook_attributes': {'url': origin + '/hooks/github', 'active': False},
                    'public': False, 'request_oauth_on_install': False, 'default_events': [],
                    'default_permissions': MANIFEST_PERMISSIONS}
        action = 'https://github.com/organizations/' + owner + '/settings/apps/new?' + urlencode({'state': state})
        return HTMLResponse(registration_page(owner, action, manifest))

    @router.get('/oauth/github/app-callback')
    async def app_callback(request: Request, state: str = '', code: str = ''):
        sid = security.require(request, admin=True)
        instance_id, expected, owner = redeem_state(sid, 'github_app', state)
        if not re.fullmatch(r'[A-Za-z0-9_-]{10,200}', code):
            raise HTTPException(400, 'GitHub did not provide a valid registration code.')
        github = bound(instance_id, request, sid)
        # The App row this callback must still see when it leaves the lock wait.
        app_revision = github.app_revision()
        async with github.setup_lock:
            locked_snapshot(request, sid, github, instance_id, expected, app_revision)
            if app_revision is not None:
                raise HTTPException(409, 'An organization GitHub App is already registered. Connect that app instead.')
            data = await github.request('POST', '/app-manifests/' + code + '/conversions')
            if (data.get('owner', {}).get('id') != owner['owner_id'] or not supports_permissions(data.get('permissions'))
                    or not re.fullmatch(r'[a-z0-9][a-z0-9-]*', data.get('slug', ''))):
                raise ConnectorError('The registered GitHub App has a different owner or permissions. An administrator must inspect it.')
            require_protection_permission(data.get('permissions'))
            config = {k: data[k] for k in ('id', 'slug', 'pem')}
            config.update(owner_id=owner['owner_id'], owner_login=owner['owner_login'])
            github.app_jwt(config)
            github.save_app(config, expected_generation=expected, expected_app=app_revision,
                            audit_action='Registered organization GitHub App; repository access awaits installation')
            return RedirectResponse(install_url(github, sid), status_code=303)

    @router.get('/oauth/github/callback')
    async def install_callback(request: Request, state: str = '', installation_id: str = '', setup_action: str = ''):
        sid = security.require(request, admin=True)
        instance_id, expected, _ = redeem_state(sid, 'github', state)
        # Captured before any remote call: the final save must match both values.
        revision = connectors.connection_revision(instance_id)
        github = bound(instance_id, request, sid)
        app_revision = github.app_revision()
        if github.enrollment_generation != expected:
            raise HTTPException(409, CHANGED)
        if not installation_id.isdecimal() or len(installation_id) > 20 or setup_action not in {'install', 'update'}:
            raise HTTPException(400, 'GitHub did not confirm an installation. Start again from Connections.')
        async with github.setup_lock:
            locked_snapshot(request, sid, github, instance_id, expected, app_revision)
            if app_revision is None:
                raise HTTPException(409, 'Register the organization GitHub App before installing it.')
            current = github.saved_credentials()
            credentials = await github.discover_repositories(int(installation_id))
            if current:
                if current['installation_id'] != credentials['installation_id']:
                    raise HTTPException(409, 'Disconnect the old installation before connecting a different one.')
                # Updating GitHub access never widens Taskonaut's selection; the
                # canonical refresh rewrites only the label and fenced health, so
                # the canonical authority and its audit revision stay untouched.
                await github.refresh_connection()
            else:
                label = await github.verify(credentials)
                save_if_unchanged(
                    store, security, instance_id, credentials, label, revision,
                    expected_generation=expected,
                    audit_action='Connected ' + label + ': PR publishing and ruleset inspection; '
                                 'reviewer edits require Administration write; PR reviews and merges blocked')
        return RedirectResponse('/?connection=success#connections', status_code=303)

    return router


from .schema_initializers import initialize_github_setup as initialize_schema
