"""GitHub repository identity. Names are cached display metadata only."""
import asyncio
import json
import re
from contextlib import nullcontext
from typing import TypeGuard

from .connector_errors import ConnectorError

GITHUB_INSTALLATION_ID_INVALID = 'GitHub did not provide a valid installation ID.'

def positive_id(value: object) -> TypeGuard[int]:
    return type(value) is int and value > 0


class GitHubRepositories:
    def init_repositories(self):
        self.identity_lock = asyncio.Lock()
        if self.store.schema_updates:
            initialize_schema(self.store)

    def saved_credentials(self, *, connection=None):
        rows = self.store.rows("SELECT encrypted FROM connections WHERE instance_id=? AND provider='github'",
                               (self.require_instance(),), connection=connection)
        return json.loads(self.security.decrypt(rows[0]['encrypted'])) if rows and rows[0]['encrypted'] else {}

    def connected_ids(self, credentials):
        ids = credentials.get('repository_ids')
        if credentials.get('kind') != 'github_app' or not isinstance(ids, list) or not ids or not all(map(positive_id, ids)):
            raise ConnectorError('Refresh the GitHub connection to confirm repository IDs.')
        return list(dict.fromkeys(ids))

    def repository_options(self, credentials=None, *, connection=None):
        credentials = credentials if credentials is not None else self.saved_credentials(connection=connection)
        ids = credentials.get('repository_ids', [])
        rows = self.store.rows('SELECT * FROM github_repositories WHERE instance_id=? AND installation_id=?',
                               (self.require_instance(), credentials.get('installation_id', 0)), connection=connection)
        by_id = {r['repository_id']: r for r in rows}
        return [{'id': i, 'full_name': by_id[i]['full_name']} for i in ids if i in by_id]

    def targets(self):
        """Labels for the UI; never an authorization allowlist."""
        return [r['full_name'] for r in self.repository_options()]

    def connected_targets(self, credentials):
        return self.connected_ids(credentials)

    def target(self, repository: int | str | None = '', credentials=None, *, connection=None) -> int:
        self.require_instance()
        credentials = credentials if credentials is not None else self.saved_credentials(connection=connection)
        ids = self.connected_ids(credentials)
        if not positive_id(credentials.get('installation_id')):
            raise ConnectorError(GITHUB_INSTALLATION_ID_INVALID, dispatched=False)
        if repository in ('', None):
            raise ConnectorError('No repository is selected. Use github_repositories, then pass an explicit repository_id.', dispatched=False)
        if positive_id(repository):
            if repository in ids:
                return repository
        elif isinstance(repository, str):
            rows = self.store.rows('SELECT * FROM github_repositories WHERE instance_id=? AND installation_id=?',
                                   (self.require_instance(), credentials['installation_id']), connection=connection)
            matches = [row['repository_id'] for row in rows if row['repository_id'] in ids
                       and repository.lower() in json.loads(row['aliases'])]
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                raise ConnectorError('This name has belonged to multiple repositories. Choose a permanent repository ID.')
        raise ConnectorError('This repository is not selected in the organization GitHub connection.',
                             code='repository_not_selected', dispatched=False)

    def repository_name(self, repository_id, credentials=None):
        credentials = credentials if credentials is not None else self.saved_credentials()
        rows = self.store.rows('SELECT full_name FROM github_repositories WHERE instance_id=? AND installation_id=? AND repository_id=?',
                               (self.require_instance(), credentials.get('installation_id', 0), repository_id))
        if not rows:
            raise ConnectorError('Refresh GitHub to load repository details.')
        return rows[0]['full_name']

    def remember_repository(self, data, credentials, alias='', *, connection=None, expected_revision=None):
        identity, name = data.get('id'), data.get('full_name', '')
        owner_id = (data.get('owner') or {}).get('id')
        if (not positive_id(identity) or owner_id != credentials.get('account_id')
                or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*', name)):
            raise ConnectorError('GitHub returned a different repository owner or invalid repository identity.')
        instance_id = self.require_instance()
        if not positive_id(credentials.get('installation_id')):
            raise ConnectorError(GITHUB_INSTALLATION_ID_INVALID)
        with (self.store.connect() if connection is None else nullcontext(connection)) as conn:
            self.fence_instance(conn)
            if expected_revision is not None:
                current = self.store.rows("SELECT encrypted FROM connections WHERE instance_id=?",
                                          (instance_id,), connection=conn)
                if not current or current[0]['encrypted'] != expected_revision:
                    raise ConnectorError('The GitHub connection changed. Restart the operation.', dispatched=False)
            rows = self.store.rows('SELECT aliases,full_name FROM github_repositories WHERE instance_id=? AND installation_id=? AND repository_id=?',
                                   (instance_id, credentials['installation_id'], identity), connection=conn)
            aliases = set(json.loads(rows[0]['aliases'])) if rows else set()
            aliases.update(x.lower() for x in (name, alias) if x)
            conn.execute('''INSERT INTO github_repositories(instance_id,installation_id,repository_id,owner_id,full_name,aliases)
                VALUES(?,?,?,?,?,?)
                ON CONFLICT(instance_id,installation_id,repository_id) DO UPDATE SET
                owner_id=excluded.owner_id,full_name=excluded.full_name,aliases=excluded.aliases''',
                (instance_id, credentials['installation_id'], identity, owner_id, name, json.dumps(sorted(aliases))))
        return identity

    async def installation(self, credentials):
        from .github import supports_permissions
        config = self.app_config()
        if not positive_id(config.get('owner_id')):
            app = await self.request('GET', '/app', token=self.app_jwt())
            owner = app.get('owner') or {}
            if app.get('id') != config.get('id') or owner.get('type') != 'Organization' or not positive_id(owner.get('id')):
                raise ConnectorError('Connect an organization-owned GitHub App.')
            # Owner metadata is not a credential rotation. Concurrent key changes win.
            if self.app_config() != config:
                raise ConnectorError('The GitHub App changed during verification. Retry the connection check.')
            config = {**config, 'owner_id': owner['id'], 'owner_login': owner['login']}
            self.save_app(config)
        identity = credentials.get('installation_id')
        if not positive_id(identity):
            raise ConnectorError(GITHUB_INSTALLATION_ID_INVALID)
        data = await self.request('GET', f'/app/installations/{identity}', token=self.app_jwt())
        owner = data.get('account') or {}
        if (owner.get('type') != 'Organization' or owner.get('id') != config['owner_id']
                or data.get('suspended_at') or not supports_permissions(data.get('permissions'))):
            raise ConnectorError('Use the active installation belonging to this GitHub App’s organization with code and PR write permissions.')
        if credentials.get('account_id', owner['id']) != owner['id']:
            raise ConnectorError('The GitHub installation belongs to a different organization.')
        return data

    async def metadata_token(self, installation_id, repository_ids=None):
        # Broad discovery is metadata-only. Code/PR tokens always select exact IDs.
        scope = {'permissions': {'metadata': 'read'}}
        if repository_ids is not None:
            scope['repository_ids'] = repository_ids
        data = await self.request('POST', f'/app/installations/{installation_id}/access_tokens',
                                  token=self.app_jwt(), json=scope)
        return data['token']

    async def discover_repositories(self, installation_id):
        credentials = {'kind': 'github_app', 'installation_id': installation_id}
        installed = await self.installation(credentials)
        credentials['account_id'] = installed['account']['id']
        token = await self.metadata_token(installation_id)
        ids = []
        page = 1
        while True:
            data = await self.request('GET', '/installation/repositories', token=token,
                                      params={'per_page': 100, 'page': page})
            repositories = data.get('repositories', [])
            for repo in repositories:
                ids.append(self.remember_repository(repo, credentials))
            if len(repositories) < 100:
                break
            page += 1
        credentials['repository_ids'] = list(dict.fromkeys(ids))
        return credentials

    async def ensure_connection(self):
        credentials = self.saved_credentials()
        self.connected_ids(credentials)
        return credentials

    def credential_snapshot(self):
        rows = self.store.rows("SELECT encrypted,generation FROM connections WHERE instance_id=? AND provider='github'",
                               (self.require_instance(),))
        if (not rows or rows[0]['generation'] != self.enrollment_generation
                or not rows[0]['encrypted']):
            raise ConnectorError('The GitHub connection changed. Restart the operation.', dispatched=False)
        revision = rows[0]['encrypted']
        credentials = json.loads(self.security.decrypt(revision))
        self.connected_ids(credentials)
        return credentials, revision

    async def refresh_repository(self, repository_id, credentials=None, *, expected_revision=None):
        credentials = credentials if credentials is not None else await self.ensure_connection()
        if expected_revision is None:
            expected_revision = self.connectors.connection_revision(self.require_instance())
        if expected_revision is None:
            raise ConnectorError('The GitHub connection is no longer authorized.', dispatched=False)
        token = await self.installation_token(credentials, repository=repository_id, rules=True)
        repo = await self.request('GET', f'/repositories/{repository_id}', token=token)
        if repo.get('id') != repository_id:
            raise ConnectorError('GitHub returned a different repository ID.')
        self.remember_repository(repo, credentials, expected_revision=expected_revision)
        return repo

    async def selected_target(self, run, repository='', repository_id=None):
        credentials, revision = self.credential_snapshot()
        expected = self.connection_version()
        requested = repository_id if repository_id is not None else repository
        if not requested:
            requested = run.get('github_repository_id') or (run.get('repo_url') or '').removeprefix('https://github.com/').removesuffix('.git')
        try:
            target = self.target(requested, credentials)
        except ConnectorError as error:
            if error.code != 'repository_not_selected' or not requested or repository_id is not None or positive_id(requested):
                raise
            # A new spelling may be a rename of one of the already selected IDs.
            for identity in self.connected_ids(credentials):
                await self.refresh_repository(identity, credentials, expected_revision=revision)
            target = self.target(requested, credentials)
        await self.refresh_repository(target, credentials, expected_revision=revision)
        if self.connection_version() != expected:
            raise ConnectorError('The GitHub connection changed during repository lookup. Retry the operation.')
        if repository_id is not None and repository and self.target(repository, credentials) != target:
            raise ConnectorError('The repository name and ID identify different repositories.')
        return target

    async def public_repository(self, repository='', repository_id=None):
        # Public clones also pin identity, without granting any installation access.
        if repository_id is not None and not positive_id(repository_id):
            raise ConnectorError('Choose a valid GitHub repository ID.')
        if repository_id is None and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*', repository):
            raise ConnectorError('Choose a GitHub repository.')
        path = f'/repositories/{repository_id}' if repository_id else '/repos/' + repository
        repo = await self.request('GET', path, repository_redirect=repository_id is None)
        if (not positive_id(repo.get('id')) or repo.get('private') is not False
                or (repository_id and repo['id'] != repository_id)
                or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*', repo.get('full_name', ''))):
            raise ConnectorError('GitHub did not confirm this public repository.')
        return repo

    async def refresh_connection(self):
        from .github import require_protection_permission
        instance_id = self.require_instance()
        credentials, revision = self.credential_snapshot()
        expected = self.connection_version()
        installed = await self.installation(credentials)
        require_protection_permission(installed.get('permissions'))
        selected = self.connected_ids(credentials)
        repositories = []
        # Listing needs only metadata. GitHub accepts at most 500 IDs per token;
        # fetch pages of 100 instead of minting a code token for every repository.
        for offset in range(0, len(selected), 500):
            batch = selected[offset:offset + 500]
            token = await self.metadata_token(credentials['installation_id'], batch)
            items = []
            for page in range(1, (len(batch) + 99) // 100 + 1):
                data = await self.request('GET', '/installation/repositories', token=token,
                                          params={'per_page': 100, 'page': page})
                items.extend(data.get('repositories', []))
            if len(items) != len(batch) or {r.get('id') for r in items} != set(batch):
                raise ConnectorError('A selected repository ID is not accessible to this installation.')
            repositories.extend(items)
        if self.connection_version() != expected:
            raise ConnectorError('The GitHub connection changed during verification. Retry the connection check.')
        with self.store.connect() as conn:
            self.fence_instance(conn)
            current = self.store.rows("SELECT encrypted FROM connections WHERE instance_id=?",
                                      (instance_id,), connection=conn)
            if not current or current[0]['encrypted'] != revision:
                raise ConnectorError('The GitHub connection changed during verification. Retry the connection check.')
            for repo in repositories:
                self.remember_repository(repo, credentials, connection=conn, expected_revision=revision)
            names = {repo['id']: repo['full_name'] for repo in repositories}
            label = ', '.join(names[i] for i in selected)
            conn.execute("UPDATE connections SET label=? WHERE instance_id=?", (label, instance_id))
            self.connectors.record_check(instance_id, 'healthy', expected_generation=self.enrollment_generation,
                                         connection=conn)
        return credentials


from .schema_initializers import initialize_github_repositories as initialize_schema
