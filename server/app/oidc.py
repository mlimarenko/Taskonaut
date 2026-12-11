"""One configured OpenID Connect authority for organization browser sign-in."""
import asyncio
import base64
import hashlib
import hmac
import re
import secrets
import time
from dataclasses import dataclass
from urllib.parse import urlencode

import httpx
import jwt
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict, Field

from .authentication import _native_enabled, current_policy, policy_in, source_user_enabled
from .db import database
from .file_links import valid_file_return_path
from .security import Throttle, digest

COOKIE = 'oidc_login'
ACCESS_TOKEN_HEADER = 'at+jwt'
ACCESS_TOKEN_TYPE = 'Bearer'


@dataclass(frozen=True)
class MachineAccess:
    """A verified service-account assertion; never a browser identity."""

    subject: str
    client_id: str
    audience: str
    issuer: str
    expires_at: int
    issued_at: int


class SignInStart(BaseModel):
    return_to: str = Field(default='/', max_length=1600)


class SignInRedirect(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    url: str


class OIDCSignIn:
    def __init__(self, settings, security, store, *, transport=None):
        self.settings, self.security, self.store = settings, security, store
        self.transport = transport
        self.metadata = None
        self.metadata_expires = 0
        self.keys = {}
        self.keys_expire = 0
        self.last_key_fetch = float('-inf')
        self.lock = asyncio.Lock()
        self.attempts = Throttle(30)

    @property
    def callback(self):
        return self.security.origin + '/auth/oidc/callback'

    def endpoint(self, value):
        if (not isinstance(value, str) or len(value) > 2048
                or self.settings.validate_oidc_url(value) not in self.settings.oidc_allowed_endpoint_origins):
            raise ValueError('Unapproved OIDC endpoint origin')
        return value

    async def document(self, method, url, **kwargs):
        self.endpoint(url)
        async with (
            httpx.AsyncClient(timeout=15, follow_redirects=False, transport=self.transport) as client,
            client.stream(method, url, **kwargs) as response,
        ):
            response.raise_for_status()
            content = bytearray()
            async for chunk in response.aiter_bytes():
                content.extend(chunk)
                if len(content) > 65536:
                    raise ValueError('Oversized OIDC response')
        import json
        document = json.loads(content)
        if not isinstance(document, dict):
            raise TypeError('Invalid OIDC document')
        return document

    async def discovery(self):
        async with self.lock:
            if self.metadata is not None and time.monotonic() < self.metadata_expires:
                return self.metadata
            value = await self.document('GET', self.settings.oidc_issuer.rstrip('/') + '/.well-known/openid-configuration')
            if value.get('issuer') != self.settings.oidc_issuer:
                raise ValueError('OIDC discovery issuer mismatch')
            for field in ('authorization_endpoint', 'token_endpoint', 'jwks_uri'):
                self.endpoint(value.get(field))
            required = {'response_types_supported': 'code', 'code_challenge_methods_supported': 'S256',
                        'id_token_signing_alg_values_supported': 'RS256', 'scopes_supported': 'openid'}
            for field, item in required.items():
                if not isinstance(value.get(field), list) or item not in value[field]:
                    raise ValueError('Unsupported OIDC provider capability')
            methods = value.get('token_endpoint_auth_methods_supported', ['client_secret_basic'])
            if not isinstance(methods, list) or not {'client_secret_basic', 'client_secret_post'}.intersection(methods):
                raise ValueError('Unsupported OIDC token endpoint authentication')
            self.metadata, self.metadata_expires = value, time.monotonic() + 3600
            return value

    async def signing_key(self, kid):
        metadata = await self.discovery()
        async with self.lock:
            now = time.monotonic()
            if kid in self.keys and now < self.keys_expire:
                return self.keys[kid]
            if now - self.last_key_fetch < 10:
                raise ValueError('OIDC signing key refresh throttled')
            self.last_key_fetch = now
            value = await self.document('GET', metadata['jwks_uri'])
            keys = value.get('keys')
            if not isinstance(keys, list) or len(keys) > 100 or any(not isinstance(key, dict) for key in keys):
                raise ValueError('Invalid OIDC key set')
            candidate = {}
            for key in keys:
                if (key.get('kty') != 'RSA' or key.get('alg') not in {None, 'RS256'}
                        or key.get('use') not in {None, 'sig'}
                        or ('key_ops' in key and key['key_ops'] != ['verify'])):
                    continue
                key_id = key.get('kid')
                if not isinstance(key_id, str) or not key_id or len(key_id) > 256 or key_id in candidate:
                    raise ValueError('Invalid OIDC key identifier')
                parsed = jwt.PyJWK.from_dict(key).key
                if parsed.key_size < 2048:
                    raise ValueError('Weak OIDC signing key')
                candidate[key_id] = parsed
            if not candidate:
                raise ValueError('No usable OIDC signing keys')
            self.keys, self.keys_expire = candidate, time.monotonic() + 3600
            if kid not in candidate:
                raise ValueError('Unknown OIDC signing key')
            return candidate[kid]

    async def verify(self, token, nonce):
        if not isinstance(token, str) or len(token) > 16000:
            raise ValueError('Invalid ID token')
        header = jwt.get_unverified_header(token)
        if (header.get('alg') != 'RS256' or not isinstance(header.get('kid'), str)
                or not header['kid'] or len(header['kid']) > 256 or header.get('crit')):
            raise ValueError('Invalid signing algorithm or header')
        claims = jwt.decode(token, await self.signing_key(header['kid']), algorithms=['RS256'],
                            audience=self.settings.oidc_client_id, issuer=self.settings.oidc_issuer, leeway=30,
                            options={'require': ['exp', 'iat', 'iss', 'aud', 'sub', 'nonce', 'email', 'email_verified']})
        if not isinstance(claims['nonce'], str) or not hmac.compare_digest(claims['nonce'], nonce):
            raise ValueError('Invalid nonce')
        if claims.get('azp', self.settings.oidc_client_id) != self.settings.oidc_client_id:
            raise ValueError('Invalid authorized party')
        if isinstance(claims['aud'], list) and len(claims['aud']) > 1 and 'azp' not in claims:
            raise ValueError('Missing authorized party')
        email, subject = claims['email'], claims['sub']
        if (claims['email_verified'] is not True or not isinstance(email, str) or len(email) > 254
                or not re.fullmatch(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+", email)
                or not self.settings.organization_identity_allowed(email)
                or not isinstance(subject, str) or not subject or len(subject) > 255):
            raise ValueError('Not an allowed organization identity')
        return {'issuer': self.settings.oidc_issuer, 'sub': subject, 'email': email.lower(),
                'domain': email.lower().rpartition('@')[2], 'name': str(claims.get('name', email))[:160]}

    @property
    def machine_configured(self) -> bool:
        return bool(
            self.settings.oidc_enabled() and self.settings.oidc_machine_client_id
            and self.settings.oidc_machine_audience and self.settings.oidc_machine_subject
            and self.settings.oidc_machine_user_id
        )

    async def verify_machine_access(self, token: str) -> MachineAccess:
        """Validate one RFC 9068 machine access token with the shared JWKS owner.

        The configured service client is the only accepted authorized party and
        subject. Browser ID tokens carry no ``at+jwt`` header type, no ``Bearer``
        access-token type, and a different audience, so they never authenticate
        here. There is no header-only or legacy JWT fallback.
        """
        if not self.machine_configured:
            raise ValueError('Machine access is not configured')
        if not isinstance(token, str) or not token or len(token) > 16000:
            raise ValueError('Invalid machine access token')
        header = jwt.get_unverified_header(token)
        if (header.get('alg') != 'RS256' or header.get('typ') != ACCESS_TOKEN_HEADER
                or not isinstance(header.get('kid'), str) or not header['kid']
                or len(header['kid']) > 256 or header.get('crit')):
            raise ValueError('Invalid machine token header')
        claims = jwt.decode(
            token, await self.signing_key(header['kid']), algorithms=['RS256'],
            audience=self.settings.oidc_machine_audience, issuer=self.settings.oidc_issuer,
            leeway=0,
            options={'require': ['exp', 'iat', 'iss', 'aud', 'sub', 'azp', 'typ'],
                     'verify_aud': True, 'verify_iss': True, 'verify_exp': True,
                     'verify_iat': True, 'verify_nbf': True},
        )
        if claims['typ'] != ACCESS_TOKEN_TYPE:
            raise ValueError('Not a machine access token')
        if isinstance(claims['aud'], list) and self.settings.oidc_machine_audience not in claims['aud']:
            raise ValueError('The machine token does not name the API audience')
        if not isinstance(claims['azp'], str) or not hmac.compare_digest(
            claims['azp'], self.settings.oidc_machine_client_id,
        ):
            raise ValueError('The machine token belongs to another client')
        if not isinstance(claims['sub'], str) or not hmac.compare_digest(
            claims['sub'], self.settings.oidc_machine_subject,
        ):
            raise ValueError('The machine token belongs to another subject')
        expires_at, issued_at = claims['exp'], claims['iat']
        if not isinstance(expires_at, int) or not isinstance(issued_at, int) or expires_at <= issued_at:
            raise ValueError('Invalid machine token lifetime')
        return MachineAccess(
            subject=claims['sub'], client_id=claims['azp'],
            audience=self.settings.oidc_machine_audience, issuer=claims['iss'],
            expires_at=expires_at, issued_at=issued_at,
        )

    async def exchange(self, code, verifier, nonce):
        metadata = await self.discovery()
        data = {
            'grant_type': 'authorization_code', 'code': code,
            'client_id': self.settings.oidc_client_id,
            'redirect_uri': self.callback, 'code_verifier': verifier,
        }
        methods = metadata.get('token_endpoint_auth_methods_supported', ['client_secret_basic'])
        auth = None
        if 'client_secret_basic' in methods:
            # OAuth Basic credentials are form-encoded before base64 encoding.
            from urllib.parse import quote_plus
            auth = httpx.BasicAuth(quote_plus(self.settings.oidc_client_id),
                                  quote_plus(self.settings.oidc_client_secret))
        else:
            data['client_secret'] = self.settings.oidc_client_secret
        result = await self.document('POST', metadata['token_endpoint'], data=data, auth=auth)
        return await self.verify(result.get('id_token'), nonce)

    def state_hash(self, state):
        return digest(self.security.oidc_policy() + '\0' + state)

    def _store_login(self, state, browser, nonce, verifier, return_to, client):
        with self.store.connect() as conn:
            conn.begin_write()
            if not policy_in(conn).permits('oidc'):
                raise HTTPException(409, 'Organization sign-in is not configured.')
            conn.execute('DELETE FROM login_states WHERE expires<?', (time.time(),))
            conn.execute('DELETE FROM login_states WHERE client=? AND state_hash NOT IN '
                         '(SELECT state_hash FROM login_states WHERE client=? ORDER BY expires DESC LIMIT 4)', (client, client))
            conn.execute('INSERT INTO login_states(state_hash, browser_hash, nonce, verifier, return_path, expires, client) '
                         'VALUES(?,?,?,?,?,?,?)', (self.state_hash(state), digest(browser), nonce, verifier, return_to, time.time() + 600, client))

    def _consume_login(self, state, browser):
        with self.store.connect() as conn:
            conn.begin_write()
            policy = policy_in(conn)
            if not self.settings.oidc_enabled() or not policy.permits('oidc'):
                raise HTTPException(409, 'Organization sign-in is not configured.')
            row = conn.execute('DELETE FROM login_states WHERE state_hash=? AND browser_hash=? AND expires>? RETURNING *',
                               (self.state_hash(state), digest(browser), time.time())).fetchone()
        return policy, row

    def _enroll_login(self, identity, policy):
        with self.store.connect() as conn:
            conn.begin_write()
            current = policy_in(conn)
            if current != policy or not current.permits('oidc'):
                return None
            role = self.security.organization_role(identity['email'], connection=conn)
            actor = self.store.external_actor_in(conn, identity)
            if actor:
                user = conn.execute('SELECT * FROM users WHERE id=?', (actor,)).fetchone()
                if not user or not source_user_enabled(user) or not _native_enabled(conn, self.settings.taskonaut_native_schema, actor):
                    return None
            actor = self.store.identity_in(conn, {'method': 'oidc', 'identity': identity, 'role': role})
            if not _native_enabled(conn, self.settings.taskonaut_native_schema, actor):
                raise ValueError('The account is disabled.')
        return role

    def routes(self):
        router = APIRouter()

        @router.post('/api/auth/oidc/start', operation_id='startOidcSignIn')
        async def start(body: SignInStart, request: Request, response: Response) -> SignInRedirect:
            self.security.check_origin(request)
            if not self.settings.oidc_enabled() or not (await database(current_policy, self.store)).permits('oidc'):
                raise HTTPException(409, 'Organization sign-in is not configured.')
            client = self.security.client_key(request)
            if self.attempts.blocked(client):
                raise HTTPException(429, 'Too many sign-in attempts. Wait a minute.')
            self.attempts.record(client)
            try:
                metadata = await self.discovery()
            except (httpx.HTTPError, ValueError, KeyError, TypeError):
                raise HTTPException(503, 'Organization sign-in is temporarily unavailable.') from None
            state, browser, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(4))
            allowed = re.fullmatch(r"/#(?:tasks|connections|runtime|spend|users|run=[a-f0-9]{32}(?:&credential=[a-f0-9]{32}&generation=(?:0|[1-9][0-9]{0,14}))?)", body.return_to)
            return_to = body.return_to if body.return_to == '/' or allowed or valid_file_return_path(body.return_to) else '/'
            await database(self._store_login, state, browser, nonce, verifier, return_to, client)
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
            params = {'client_id': self.settings.oidc_client_id, 'redirect_uri': self.callback,
                      'response_type': 'code', 'scope': 'openid email profile', 'state': state,
                      'nonce': nonce, 'code_challenge': challenge, 'code_challenge_method': 'S256'}
            response.set_cookie(COOKIE, browser, max_age=600, httponly=True,
                                secure=not self.security.local, samesite='lax', path='/auth/oidc')
            return SignInRedirect(url=metadata['authorization_endpoint'] + '?' + urlencode(params))

        @router.get('/auth/oidc/callback')
        async def callback(request: Request, state: str = '', code: str = '', error: str = ''):
            if len(state) > 200 or len(code) > 4096 or len(error) > 256:
                raise HTTPException(400, 'Invalid sign-in request.')
            browser = request.cookies.get(COOKIE, '')
            policy, row = await database(self._consume_login, state, browser)
            response = RedirectResponse('/?signin=failed', status_code=303)
            response.delete_cookie(COOKIE, path='/auth/oidc')
            if not row or not browser or error or not code:
                return response
            try:
                identity = await self.exchange(code, row['verifier'], row['nonce'])
                role = await database(self._enroll_login, identity, policy)
            except (httpx.HTTPError, jwt.PyJWTError, ValueError, KeyError, TypeError):
                # Provider errors and identity collisions disclose no claims, tokens or codes.
                return response
            if role is None:
                return response
            response = RedirectResponse(row['return_path'], status_code=303)
            response.delete_cookie(COOKIE, path='/auth/oidc')
            self.security.new_session(response, role, identity=identity)
            return response

        return router
