import hashlib
import hmac
import ipaddress
import json
import secrets
import time
from pathlib import Path
from urllib.parse import urlparse

from cryptography.fernet import Fernet
from fastapi import HTTPException, Request
from starlette.responses import Response
from starlette.requests import HTTPConnection
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from .config import Settings


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def network_key(host: str) -> str:
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return host
    if address.version == 6 and address.ipv4_mapped:
        return str(address.ipv4_mapped)
    # One IPv6 subscriber usually controls a whole /56.
    return str(ipaddress.ip_network(f"{address}/56", strict=False)) if address.version == 6 else str(address)


def is_proxy_peer(host: str) -> bool:
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_private or address.is_loopback


class Throttle:
    """Allow `limit` hits per key per minute, tracking at most `max_keys` keys."""

    def __init__(self, limit: int, max_keys: int = 10000):
        self.limit, self.max_keys, self.hits, self.swept = limit, max_keys, {}, time.monotonic()

    def blocked(self, key: str) -> bool:
        cutoff = time.monotonic() - 60
        if self.swept < cutoff:
            self.hits, self.swept = {k: v for k, v in self.hits.items() if v[-1] > cutoff}, time.monotonic()
        stamps = [t for t in self.hits.pop(key, []) if t > cutoff]
        if stamps:
            self.hits[key] = stamps
        return len(stamps) >= self.limit

    def record(self, key: str):
        self.hits.setdefault(key, []).append(time.monotonic())
        if len(self.hits) > self.max_keys:
            del self.hits[next(iter(self.hits))]


def local_secret(path: Path, generate) -> str:
    try:
        with path.open("x") as handle:
            path.chmod(0o600)
            handle.write(generate())
    except FileExistsError:
        pass
    return path.read_text().strip()


class Security:
    def __init__(self, settings: Settings, user_roles=None):
        self.settings = settings
        self.user_roles = user_roles
        self.secret = settings.session_secret or local_secret(settings.data_dir / "session.key", lambda: secrets.token_urlsafe(48))
        key = settings.encryption_key or local_secret(settings.data_dir / "encryption.key", lambda: Fernet.generate_key().decode())
        self.fernet = Fernet(key.encode())
        self.signer = URLSafeTimedSerializer(self.secret, salt="workspace-session-v1")
        self.origin = settings.public_url.rstrip("/")
        self.local = urlparse(self.origin).hostname in {"localhost", "127.0.0.1", "::1"}
        if not self.local and not settings.oidc_enabled() and not settings.cloudflare_access_login and not settings.workspace_password:
            raise ValueError("Configure organization sign-in or WORKSPACE_PASSWORD before exposing the workspace.")
        if settings.workspace_password and len(settings.workspace_password) < 16:
            raise ValueError("Set WORKSPACE_PASSWORD to at least 16 characters before exposing the workspace.")
        if not self.local and not self.origin.startswith("https://"):
            raise ValueError("PUBLIC_URL must use HTTPS for a remote workspace.")
        if settings.workspace_member_password and (
            len(settings.workspace_member_password) < 16
            or not settings.workspace_password
            or hmac.compare_digest(settings.workspace_member_password, settings.workspace_password)
        ):
            raise ValueError("WORKSPACE_MEMBER_PASSWORD must be at least 16 characters and different from the administrator password.")

    def cookie_info(self, request: Request) -> dict | None:
        if self.settings.cloudflare_access_login:
            # Set only by the middleware after verifying THIS request's Access
            # assertion. Cookies alone, including legacy admin cookies, cannot
            # authenticate or override the currently signed-in Access identity.
            info = getattr(request.state, 'access_session', None)
            return info if info else None
        try:
            info = self.signer.loads(request.cookies.get("workspace_session", ""), max_age=43200)
            # Sessions from the original single-password deployment belong to
            # its administrator. New member sessions always carry a role/tag.
            role = info.get("role", "admin")
            if role not in {"admin", "member"} or not isinstance(info.get("sid"), str):
                return None
            method = info.get("method", "password")
            if method == "oidc":
                identity = info.get("identity", {})
                email, domain = identity.get("email", ""), identity.get("domain", "")
                if (not self.settings.oidc_enabled() or not self.settings.organization_identity_allowed(email)
                        or email.rpartition("@")[2] != domain or not identity.get("sub")
                        or identity.get('issuer') != self.settings.oidc_issuer
                        or info.get('policy') != self.oidc_policy()):
                    return None
                # The async adapter has no attached Store and performs this
                # check in its own read transaction. Synchronous routes must
                # also reject a removed/rebound subject before granting roles.
                role = info.get('role', 'member')
            elif method == "local":
                if not self.local or self.settings.workspace_password or self.settings.oidc_enabled():
                    return None
            elif method != "password":
                return None
            elif role == "member" and (
                not self.settings.workspace_member_password or not hmac.compare_digest(
                    info.get("password_tag", ""), digest(self.settings.workspace_member_password))
            ):
                return None
            return {**info, "role": role}
        except (BadSignature, SignatureExpired, KeyError, TypeError, AttributeError, ValueError):
            # Malformed cookies and bindings requiring review never authenticate.
            return None

    def session_info(self, request: Request) -> dict | None:
        from .authentication import _native_enabled, policy_in, source_user_enabled

        info = self.cookie_info(request)
        if not info or self.user_roles is None:
            return None
        with self.user_roles.store.connect() as conn:
            conn.begin_authority()
            policy = policy_in(conn)
            method = info.get('method', 'password')
            if not policy.permits('oidc' if method == 'cloudflare' else 'password' if method == 'local' else method):
                return None
            if method in {'oidc', 'cloudflare'}:
                identity = info['identity']
                actor = self.user_roles.store.external_actor_in(conn, identity)
                if actor is None:
                    return None
                info = {**info, 'role': self.organization_role(identity['email'], connection=conn)}
            else:
                actor = f"shared:{method}:{info['role']}"
            row = conn.execute('SELECT * FROM users WHERE id=?', (actor,)).fetchone()
            if (not row or (method in {'password', 'local'} and row['kind'] != 'shared')
                    or not source_user_enabled(row) or not _native_enabled(conn, self.settings.taskonaut_native_schema, actor)):
                return None
            return info

    def access_session(self, request: HTTPConnection, identity: dict) -> bytes | None:
        """Establish a browser session from a verified employee assertion only."""
        actor = self.user_roles.store.external_actor(identity)
        if actor is None:
            actor = self.user_roles.store.external_identity(identity, method='cloudflare')
        # Rechecked for every assertion and kept only on this request. Cookies
        # never provide an account id or bypass the live mapping validation.
        request.state.access_actor = actor
        try:
            info = self.signer.loads(request.cookies.get('workspace_session', ''), max_age=43200)
        except (BadSignature, SignatureExpired):
            info = {}
        if (isinstance(info, dict) and info.get('method') == 'cloudflare'
                and isinstance(info.get('sid'), str) and info['sid']
                and info.get('audience') == self.settings.cloudflare_access_audience
                and info.get('identity') == identity):
            request.state.access_session = info
            return None
        # The store pins issuer/subject to one account. Ambiguous emails and
        # attempts to rebind a different subject fail closed with ValueError.
        info = {'sid': secrets.token_urlsafe(32), 'method': 'cloudflare', 'identity': identity,
                'audience': self.settings.cloudflare_access_audience}
        request.state.access_session = info
        response = Response()
        self.set_session_cookie(response, info)
        return response.headers['set-cookie'].encode('latin-1')

    def organization_role(self, email: str, *, connection=None) -> str:
        if self.user_roles is not None:
            if connection is not None:
                return self.user_roles.role_in(connection, email.strip().lower())
            return self.user_roles.role(email)
        return 'admin' if email in self.settings.organization_admins() else 'member'

    def oidc_policy(self) -> str:
        return digest(json.dumps({
            'issuer': self.settings.oidc_issuer, 'client_id': self.settings.oidc_client_id,
            'endpoints': sorted(self.settings.oidc_allowed_endpoint_origins),
            'domains': sorted(self.settings.organization_domains()),
            'emails': sorted(self.settings.organization_emails()),
            'admins': sorted(self.settings.organization_admins()),
        }, sort_keys=True))

    def local_preview(self, policy=None) -> bool:
        return (policy is not None and policy.permits('password') and self.local
                and not self.settings.workspace_password and not self.settings.oidc_enabled())

    def session(self, request: Request) -> str | None:
        info = self.session_info(request)
        return info["sid"] if info else None

    def role(self, request: Request) -> str | None:
        info = self.session_info(request)
        return info["role"] if info else None

    def client_key(self, request: Request) -> str:
        host = request.client.host if request.client else ""
        hops = self.settings.trusted_proxy_hops
        if hops and is_proxy_peer(host):
            # Each trusted proxy appends one hop; anything further left is client-supplied.
            forwarded = [hop.strip() for line in request.headers.getlist("x-forwarded-for") for hop in line.split(",")]
            if len(forwarded) >= hops:
                host = forwarded[-hops]
        return network_key(host)

    def csrf(self, sid: str) -> str:
        return hmac.new(self.secret.encode(), f"csrf:{sid}".encode(), hashlib.sha256).hexdigest()

    def require(self, request: Request, *, mutation: bool = False, admin: bool = False) -> str:
        sid = self.session(request)
        if not sid:
            raise HTTPException(401, "Sign in to the workspace.")
        if admin and self.role(request) != "admin":
            raise HTTPException(403, "An organization administrator must perform this action.")
        if mutation:
            self.check_origin(request)
            if not hmac.compare_digest(request.headers.get("x-csrf-token", ""), self.csrf(sid)):
                raise HTTPException(403, "Refresh the page and try again.")
        privacy = getattr(self, 'session_privacy', None)
        if privacy:
            privacy.guard_request(request)
        return sid

    def check_origin(self, request: Request):
        if request.headers.get("origin") != self.origin:
            raise HTTPException(403, "This request must come from the workspace.")

    def new_session(self, response, role: str = "admin", *, identity: dict | None = None, local: bool = False) -> str:
        sid = secrets.token_urlsafe(32)
        info = {"sid": sid, "role": role, "method": "oidc" if identity else "local" if local else "password"}
        if identity:
            info.update(identity=identity, policy=self.oidc_policy())
        elif role == "member":
            info["password_tag"] = digest(self.settings.workspace_member_password)
        self.set_session_cookie(response, info)
        return sid

    def set_session_cookie(self, response, info):
        response.set_cookie('workspace_session', self.signer.dumps(info), max_age=43200,
                            httponly=True, secure=not self.local, samesite='lax', path='/')

    def encrypt(self, value: str) -> str:
        return self.fernet.encrypt(value.encode()).decode()

    def decrypt(self, value: str) -> str:
        return self.fernet.decrypt(value.encode()).decode()
