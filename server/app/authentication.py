"""Persisted browser authentication policy and structural administrator readiness.

Callers performing authority changes must hold the source writer gate before
using these connection-scoped operations. No policy is created at runtime.
"""
from dataclasses import dataclass
from typing import Literal

from .database import identifier

LoginPolicy = Literal['local', 'sso', 'both']
MODES = frozenset(('local', 'sso', 'both'))


@dataclass(frozen=True)
class AuthenticationPolicy:
    login_policy: LoginPolicy
    revision: int

    def permits(self, method: str) -> bool:
        return (method == 'password' and self.login_policy in ('local', 'both')
                or method == 'oidc' and self.login_policy in ('sso', 'both'))


def policy_in(conn) -> AuthenticationPolicy:
    row = conn.execute('SELECT login_policy,revision FROM authentication_policy WHERE id=1').fetchone()
    if not row or row['login_policy'] not in MODES or type(row['revision']) is not int or row['revision'] < 1:
        raise ValueError('Authentication policy is unavailable or invalid.')
    return AuthenticationPolicy(row['login_policy'], row['revision'])


def current_policy(store):
    with store.connect() as conn:
        conn.begin_authority()
        return policy_in(conn)


def source_user_enabled(row) -> bool:
    values = dict(row)
    return (all(values[key] in (True, 1) for key in ('enabled', 'is_active') if key in values)
            and not any(values.get(key) for key in ('disabled', 'disabled_at', 'deleted_at', 'revoked_at')))


def _native_enabled(conn, native_schema, user_id):
    # Schema selection must be explicit: a search_path can point at a different
    # tenant and make a disabled account appear absent.
    if not native_schema:
        raise ValueError('An explicit native schema is required for authentication readiness.')
    table = identifier(native_schema) + '.' + identifier('taskonaut_users')
    row = conn.execute(f'SELECT enabled,auth_version FROM {table} WHERE id=?', (user_id,)).fetchone()
    return row is None or (row['enabled'] in (True, 1) and type(row['auth_version']) is int and row['auth_version'] >= 1)


def readiness_in(conn, settings, roles):
    native_schema = settings.taskonaut_native_schema
    if not native_schema:
        raise ValueError('An explicit native schema is required for authentication readiness.')
    table = identifier(native_schema) + '.' + identifier('taskonaut_users')
    # Validate the relation even if a first-time SSO candidate has no account.
    conn.execute(f'SELECT id,enabled,auth_version FROM {table} WHERE 1=0').fetchone()
    local = False
    if settings.workspace_password:
        row = conn.execute('SELECT * FROM users WHERE id=?', ('shared:password:admin',)).fetchone()
        local = ((row is None or (row['kind'] == 'shared' and source_user_enabled(row)))
                 and _native_enabled(conn, native_schema, 'shared:password:admin'))
    sso = False
    if settings.cloudflare_access_login:
        from .cloudflare_access import CloudflareAccess

        access = CloudflareAccess(settings)
        sso_configured, issuer = bool(access.enabled and access.audience), access.issuer
    else:
        sso_configured, issuer = settings.oidc_enabled(), settings.oidc_issuer
    if sso_configured:
        for email in roles.admins_in(conn):
            users = conn.execute("SELECT * FROM users WHERE kind IN ('google','cloudflare','oidc') AND email=?", (email,)).fetchall()
            binding = conn.execute('SELECT * FROM external_identities WHERE issuer=? AND email=?',
                                   (issuer, email)).fetchone()
            if not users and not binding:
                sso = True
                break
            if binding and binding['subject']:
                for user in users:
                    if (user['id'] == binding['user_id'] and source_user_enabled(user)
                            and _native_enabled(conn, native_schema, user['id'])):
                        sso = True
                        break
            if sso:
                break
    return local, sso


def supported_modes(settings, local, sso) -> list[LoginPolicy]:
    modes: list[LoginPolicy] = []
    if local:
        modes.append('local')
    if sso:
        modes.append('sso')
    if settings.workspace_password and settings.oidc_enabled() and (local or sso):
        modes.append('both')
    if settings.cloudflare_access_login:
        return [mode for mode in modes if mode == 'sso']
    return modes


def seed_authentication_policy_in(conn, store, settings):
    """Validate or seed policy in the caller's existing writer transaction."""
    from .db import now
    from .user_roles import UserRoles

    existing = conn.execute('SELECT 1 FROM authentication_policy WHERE id=1').fetchone()
    policy = policy_in(conn) if existing else None
    mode = policy.login_policy if policy else settings.auth_login_policy_bootstrap
    if mode not in MODES:
        raise ValueError('An explicit authentication policy bootstrap mode is required.')
    local, sso = readiness_in(conn, settings, UserRoles(store, settings, initialize=False))
    if mode not in supported_modes(settings, local, sso):
        raise ValueError('Authentication policy has no usable administrator.')
    if policy:
        return policy
    conn.execute('INSERT INTO authentication_policy(id,login_policy,revision,updated_by,updated_at) VALUES(1,?,1,?,?)',
                 (mode, 'bootstrap', now()))
    return AuthenticationPolicy(mode, 1)


def seed_authentication_policy(store, settings):
    """Seed or validate during offline migration under the writer gate."""
    with store.connect() as conn:
        conn.begin_write()
        return seed_authentication_policy_in(conn, store, settings)


class PolicyError(ValueError):
    """Safe operator-facing refusal; the message never contains a credential."""


class PolicyConflict(PolicyError):
    """The stored policy no longer matches the caller's expected version."""


class PolicyNotConfigured(PolicyError):
    """The requested sign-in method has no configured credential."""


class PolicyNoAdministrator(PolicyError):
    """The requested mode would leave no usable administrator."""


def mode_configured(settings, mode: str) -> bool:
    return (
        (mode == 'local' and bool(settings.workspace_password))
        or (mode == 'sso' and settings.oidc_enabled())
        or (mode == 'both' and bool(settings.workspace_password) and settings.oidc_enabled())
    )


def apply_policy_in(conn, settings, roles, *, mode: str, revision: int, actor: str):
    """The one sign-in-policy mutation, inside the caller's writer transaction.

    ``revision`` is the expected before-image version. The policy row durably
    records only ``updated_by`` (the operator identity string) and
    ``updated_at``; any human-supplied reason belongs to the caller's receipt and
    is deliberately not persisted. Both the authenticated settings route and the
    offline operator command call this function, so a second mutation path cannot
    drift.
    """
    from .db import now

    if mode not in MODES or type(revision) is not int or revision < 1:
        raise PolicyError('Invalid authentication policy.')
    if settings.cloudflare_access_login:
        raise PolicyError('Sign-in policy cannot be changed in this installation.')
    actor = (actor or '').strip()
    if not actor:
        raise PolicyError('An administering operator identity is required.')
    policy = policy_in(conn)
    if revision != policy.revision:
        raise PolicyConflict('Authentication policy changed. Refresh and try again.')
    local, sso = readiness_in(conn, settings, roles)
    if mode == policy.login_policy:
        return policy, local, sso, False
    if not mode_configured(settings, mode):
        raise PolicyNotConfigured('The selected sign-in method is not configured.')
    if mode not in supported_modes(settings, local, sso):
        raise PolicyNoAdministrator('The selected policy would leave no usable administrator.')
    conn.execute(
        'UPDATE authentication_policy SET login_policy=?,revision=?,updated_by=?,updated_at=? WHERE id=1',
        (mode, revision + 1, actor, now()),
    )
    conn.execute('DELETE FROM login_states')
    updated = policy_in(conn)
    if (updated.login_policy, updated.revision) != (mode, revision + 1):
        raise PolicyError('The authentication policy change was not acknowledged.')
    return updated, local, sso, True
