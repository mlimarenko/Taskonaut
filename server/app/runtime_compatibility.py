"""Reviewed API-to-cluster contract, owned by the release source, never by env.

Bump API_PROTOCOL_REVISION for incompatible changes to API durable writes,
coordinator inboxes, execution state, broker capabilities or signed sessions.
Equal revisions declare compatibility; they do not establish it automatically.
See docs/pydantic-deployment.md for the review and cross-release rehearsal requirements.
"""
import hashlib
import hmac
import json

from .database import runtime_settings_v1
from .native_contract import core_contract
from .schema_migrations import SCHEMA_COMPATIBILITY_REVISION

# Unlimited swarms persist budget_seconds=0 and ends_at=''. Older roles parse
# every deadline as a timestamp and cannot safely read or execute these rows.
# Automation startup now references the broker's complete automation_history tool.
# Scoped automation definitions, grants and attributed inputs require all roles
# to understand self-management and immutable owner-authored workflow sources.
# Public progress is complete and requested goal checkpoints have durable
# reporting schedules/receipts; old roles can discard or omit their delivery.
# Side-chat snapshots retain complete attributed inputs; workers compose large
# instruction sources as immutable references using the selected model window.
# Immutable attachment manifests/parts must be understood by intake and workers.
# Publishing workflow files uses explicit per-operation Workflows permission.
# Snapshotless workers wait for shared preparation; restored services are verified.
# GitHub coding capabilities and shared environment-template publication policy.
# The default Deep Agents engine, separate activity queues and encrypted payload
# codec require a coordinated upgrade beyond the native protocol-17 release.
# Independent control guests can now be warm. Older workers would resume these
# as full workspace computers, so adoption/rollback requires matching roles.
API_PROTOCOL_REVISION = 18
# Bump for incompatible durable session state, Temporal workflow histories or
# activity payloads, sandbox journals/capabilities, and worker/broker writes.
# Matching revisions require a reviewed cross-release handoff and rollback.
WORKER_PROTOCOL_REVISION = 18
BROKER_PROTOCOL_REVISION = 18
COORDINATOR_PROTOCOL_REVISION = 18


def static_authentication_fingerprint(settings):
    """Opaque identity of static authority inputs, independent of saved policy."""
    names = (
        'workspace_password', 'workspace_member_password', 'session_secret', 'public_url',
        'oidc_issuer', 'oidc_client_id', 'oidc_client_secret', 'oidc_allowed_endpoint_origins',
        'oidc_machine_client_id', 'oidc_machine_audience', 'oidc_machine_subject', 'oidc_machine_user_id',
        'cloudflare_access_login', 'cloudflare_access_team_domain', 'cloudflare_access_audience',
        'cloudflare_access_broker_audience', 'cloudflare_access_client_id', 'cloudflare_access_client_secret',
        'cloudflare_access_webhook_paths', 'organization_allowed_domains', 'organization_allowed_emails',
        'organization_admin_emails', 'taskonaut_native_schema',
    )
    if not settings.session_secret:
        raise ValueError('Static authentication fingerprint requires an explicit session secret.')
    payload = json.dumps({name: getattr(settings, name) for name in names},
                         sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()
    return hmac.new(settings.session_secret.encode(), b'taskonaut-static-authentication-v1\0' + payload,
                    hashlib.sha256).hexdigest()


def api_fingerprint(settings):
    values = {
        'protocol': API_PROTOCOL_REVISION,
        'schema': SCHEMA_COMPATIBILITY_REVISION,
        'settings': runtime_settings_v1(settings, include_build=False),
        'static_authentication': static_authentication_fingerprint(settings),
    }
    native = core_contract(settings)
    if native is not None:
        values["execution_core"] = native
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def worker_fingerprint(settings):
    return background_fingerprint(settings, 'worker')


def broker_fingerprint(settings):
    return background_fingerprint(settings, 'broker')


def background_fingerprint(settings, role):
    """Conservative shared declaration for mutually dependent background roles."""
    values = {
        'role': role,
        'worker_protocol': WORKER_PROTOCOL_REVISION,
        'broker_protocol': BROKER_PROTOCOL_REVISION,
        'coordinator_protocol': COORDINATOR_PROTOCOL_REVISION,
        'api_protocol': API_PROTOCOL_REVISION,
        'schema': SCHEMA_COMPATIBILITY_REVISION,
        'settings': runtime_settings_v1(settings, include_build=False),
        'static_authentication': static_authentication_fingerprint(settings),
    }
    native = core_contract(settings)
    if native is not None:
        values["execution_core"] = native
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def coordinator_fingerprint(settings):
    return background_fingerprint(settings, 'coordinator')
