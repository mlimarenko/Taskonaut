# Sign-in and user roles

Local trials use native accounts. Set `WORKSPACE_PASSWORD` before first start,
sign in as `admin`, and manage users in Settings. Passwords are hashed; role and
enabled-state changes invalidate prior authorization. The final enabled
administrator cannot be removed or demoted.

Existing-product mode uses the canonical Taskonaut identity directory, signing
secret, cookie and role records. It cannot bootstrap a replacement native admin.
Private ownership, personal credentials and Slack identity links bind to
canonical account IDs. Native projections are created only after canonical
authentication succeeds.

### Offline sign-in policy change

A saved policy is normally changed in Settings by an authenticated
administrator. When no browser administrator session exists, for example after a
recovery that lost the only session, one bounded operator command performs the
same change through the same owner (`app.authentication.apply_policy_in`), so
there is no second mutation path:

```sh
kubectl -n taskonaut exec -i deploy/api-server -- python -m taskonaut.product_auth_cli status < body.json
kubectl -n taskonaut exec -i deploy/api-server -- python -m taskonaut.product_auth_cli policy < body.json
```

The command reads one bounded JSON document from stdin and prints one JSON
receipt. It runs only with `TASKONAUT_PRODUCT_MODE=existing` and the `api` role,
after the ordinary startability gate and the verified schema receipt, and only
for the installation's own product and native schema names. `status` reports the
stored policy, its revision, local/SSO readiness, supported modes, the
administrator list and whether a workspace password is configured; it never
prints the password.

`policy` requires the expected before-image:

```json
{"protocol": 1, "native_schema": "taskonaut_native", "product_schema": "taskonaut",
 "mode": "both", "expected_revision": 1, "expected_policy": "sso",
 "actor": "admin@example.org", "reason": "recover browser sign-in"}
```

The write holds the same exclusive schema advisory lock as the Settings route,
re-reads the policy row inside that lock, refuses a stale revision, a mode whose
credential is not configured (`local`/`both` need `WORKSPACE_PASSWORD`, `sso`
needs OIDC) and any change that would leave no usable administrator, then
increments the revision, records `operator:<email>` in `updated_by` and the time
in `updated_at`, and clears pending login states. The policy row durably records
only that operator string and the time: `reason` is receipt-only and is not
stored, so the invoking operator or evidence owner must keep the printed receipt.
The named actor must be an enabled administrator in the saved directory, but the
command does not authenticate that person; it is deployment/operator authority
over the installation policy, not the person's interactive login. A missing
acknowledgement fails closed. The command never sets the password, a policy value
in the environment, a session or a cookie.

After the change, sign-in is an ordinary request to `POST /api/login` with the
workspace password; the resulting session is method `password` and is distinct
from an Organization (OIDC) session. SSO remains separately unverified until a
real provider round trip happens.

## Organization OpenID Connect

The existing-product identity path uses one configured OIDC issuer and client.
It does not interpret Google client settings as generic provider configuration.
Configure these names explicitly; do not copy live credentials into examples:

| Setting | Contract |
| --- | --- |
| `OIDC_ISSUER` | Exact HTTPS issuer, including any tenant path. |
| `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET` | Confidential client credentials. |
| `OIDC_ALLOWED_ENDPOINT_ORIGINS` | JSON list of operator-approved HTTPS origins, including the issuer origin and any separate authorization, token or JWKS origins. |
| `OIDC_DISPLAY_NAME` | Public sign-in label; defaults to `Organization`. |
| `ORGANIZATION_ALLOWED_DOMAINS` | Comma-separated allowed verified-email domains. |
| `ORGANIZATION_ALLOWED_EMAILS` | Optional comma-separated exact email addresses. Empty keeps the domain policy; a nonempty list narrows it. Addresses are trimmed, lowercased and deduplicated; wildcards and malformed addresses are rejected. |
| `ORGANIZATION_ADMIN_EMAILS` | Comma-separated initial administrator emails within those domains. Saved roles take precedence. |
| `AUTH_LOGIN_POLICY_BOOTSTRAP` | Offline first-insertion selection: `local`, `sso`, or `both`. Not a runtime policy override. |

`AUTH_LOGIN_POLICY_BOOTSTRAP` is an offline first-insertion selection: `local`,
`sso`, or `both`. A fresh v1 installation starts without a saved policy, so this
selection is written once at bootstrap; it is not a runtime override. Runtime
reads the saved policy; administrator changes are made through Settings, not
environment. Existing rows are not overwritten.
SSO readiness requires an eligible administrator who can enroll as a new account
or has a usable reviewed binding; existing unbound historical accounts do not
qualify. It does not establish provider reachability or verify provider subjects.
`local` requires a usable local administrator; `sso` requires configured OIDC and
a usable SSO administrator; `both` requires both methods configured and at least
one usable administrator across them. Existing-product password login uses the shared administrator
or member workspace password, not an individual username/password. Standalone
mode uses individual native accounts and does not support OIDC. Disabling a browser
method rejects its existing sessions and execution authority; machine OIDC remains
separately configured. Changes do not migrate identities or grant new roles.

Register `PUBLIC_URL/auth/oidc/callback` with the provider. The provider must
advertise authorization code flow, S256 PKCE, OpenID scope and RS256 ID tokens.
Token authentication supports `client_secret_basic` or `client_secret_post`.
Discovery issuer matching is exact. Metadata cannot expand the configured origin
allowlist; requests use TLS verification, bounded responses and no redirects.
Private IdPs need their issuer and endpoint origins explicitly allowed and a
trusted TLS certificate. Startup constructs no provider request; discovery occurs
only when sign-in or token verification needs it.

The callback requires single-use, expiring, browser-bound state, nonce and PKCE.
ID tokens require issuer, audience/authorized party, signature, expiry, issued-at,
subject and verified allowed-domain email. Provider role claims grant no role.
When the exact email restriction is configured, the verified email must also be
listed. For a private one-account deployment, explicitly configure that account's
domain, exact email and administrator email. Every explicit administrator must
remain eligible; an excluded administrator makes configuration fail closed.
The allowlist does not assign roles, select a first administrator or merge accounts.
OIDC failure never enables password login or creates a native administrator.
An explicitly configured standalone native trial still uses native accounts.

Use the canonical Users page for role changes. It checks optimistic revisions,
last-admin protection and the actor within the write transaction. Existing cookies
recheck login policy and current roles; execution grants additionally bind the
external identity mapping, role revision and native enabled/authentication epoch.
Changing a role back does not revive an old execution grant. IdP-side revocation
is not continuously introspected: browser cookies retain their twelve-hour
maximum lifetime unless local policy, binding or account checks revoke them.
Changing the exact email policy invalidates existing OIDC cookies and saved
execution grants, including automation authority. Removed accounts cannot regain
access through a saved identity or personal Slack connection. Apply the same
configuration to every service; this is local policy enforcement, not live IdP
introspection.

### Reviewed identity migration required before activation

The source adaptation requires a canonical `external_identities` table with
`issuer`, `subject`, `email`, `user_id` and `created_at` columns. Its primary key
is `(issuer, subject)`; `(issuer, user_id)` and `(issuer, email)` must be unique,
and `user_id` references the existing `users.id`.

Migrate existing Access bindings into this relation and install explicitly
reviewed issuer-subject bindings for historical accounts before activating the
new authentication path. Preserve historical `google:` and `cloudflare:` account
IDs, ownership, credentials, role assignments and Slack links. The old Google
cookie/route is not an alternate sign-in path; users must sign in again.
New OIDC accounts use an issuer-subject-derived `oidc:` ID in the same directory.
An unbound subject asserting an existing account's email is rejected, not adopted.
Changed email, subject collisions and ambiguous mappings require review.

Canonical source schema revision 23 provisions this relation on fresh installs.
For existing PostgreSQL installations, drain and stop all runtime owners, back up
the database and run `python -m app.schema_migrations --apply` from the target
release with the original database/schema and signing/encryption keys. This
maintenance transition renames `access_identities` in place, preserving every
binding and constraint; it neither copies a second directory nor guesses Google
subjects. If both binding tables exist, migration refuses to reconcile them and
keeps the schema dirty until an operator reviews the conflict. Compatibility
floor 23 prevents old verified binaries and old migrators from reopening it.
It is not an online/additive migration. SQLite local trials initialize the same
canonical table and upgrade an existing binding table transactionally.

After the structural migration, existing Google accounts are deliberately unable
to sign in until their issuer-subject bindings have been reviewed and installed.
An operator must verify the configured provider's immutable subject independently
for the exact existing account ID, then insert the reviewed issuer, subject,
canonical email, unchanged user ID and review timestamp into `external_identities`
under maintenance ownership. An asserted same-email callback is not that review.
Preserve any existing Cloudflare binding exactly; it is already issuer-qualified.
No callback or native projection installs historical-account bindings.

Do not reopen OIDC ingress until the administrator binding is installed and
independent access-control/data-preservation acceptance is complete. Live
configured-provider login and target verification remain deployment checks.

## Machine API clients

A separate, non-admin machine principal is available on the same configured
OIDC issuer. It uses the existing discovery, JWKS and PyJWT owner; there is no
second token store, product-minted secret or browser-cookie copy.

| Setting | Contract |
| --- | --- |
| `OIDC_MACHINE_CLIENT_ID` | Separate service-account client; must differ from the browser client. |
| `OIDC_MACHINE_AUDIENCE` | Exact API audience mapped to that client. |
| `OIDC_MACHINE_SUBJECT` | Exact opaque service-account subject. |
| `OIDC_MACHINE_USER_ID` | Canonical `machine:` account ID, provisioned before activation. |

All four are required together and only with configured OIDC. The canonical
account is a `users` row of kind `machine` with no email; the adapter always
assigns the `member` role, so a machine token cannot act as an administrator.
Provision that canonical row before activation; its native profile projection is
created only after the first verified machine request, and the browser sign-in
path, `external_identities` and `UserRoles` are not modified.

The accepted access-token profile is explicit:

* JOSE header `typ=at+jwt`, produced by the provider's supported
  `access.token.header.type.rfc9068=true`; payload `typ=Bearer`.
* RS256 signature over the configured JWKS, exact issuer, the configured API
  audience (a single `aud` value or a list that includes it), `azp` equal to the
  machine client and `sub` equal to the configured subject. `exp` and `iat` are
  required; the token lifetime is not a workflow deadline.
* Browser ID tokens are rejected even when the `azp` matches: they lack the
  `at+jwt` header type, carry no `Bearer` payload type and use the browser
  audience. Only `Authorization: Bearer` is accepted; a raw or legacy header
  JWT, an invalid bearer token, or a missing bearer token never falls back to a
  browser cookie.

Send `Authorization: Bearer <token>` for create, status, actions, caller-driven
resume and reads. Browser Origin/CSRF rules remain unchanged, and the token is
never placed in UI artifacts or workflow inputs.

### Durable execution delegation

A short-lived token authenticates its caller; durable execution may outlive it
only through an immutable `taskonaut_product_execution_delegations` row created
by an administrator at `POST /api/admin/machine-delegations`. It names the
principal, workflow, revision, target sessions, operations (`create`, `resume`,
`read`, `notify`) and output readership (`none` or `outputs`), with a monotonic
epoch and a finite deadline. Machine requests name it explicitly in
`X-Taskonaut-Delegation`.

Admission persists the minimum of the delegation and graph-root
deadlines, or the initial token expiry when no delegation is named, on
`taskonaut_product_turn_authority`. A resumed turn copies
the original row: a new token never rebinds, extends, revives or resets the
accepted run. `POST /api/admin/machine-delegations/{id}/revoke` appends the next
epoch, which blocks new admission, actions, reads and notification delivery
immediately; epochs never decrease, so revocation cannot be undone. Pending
notification delivery for an expired or revoked authority is suppressed. A
machine principal cannot own product automations, session goals, swarms or
cross-source continuations: those durable owners stay outside this delegation.

This is local application revocation. An offline JWT does not prove immediate
issuer-side client deletion; continuous provider introspection is a separate
contract and is not implemented here. A signed webhook, external event or
provider assertion confers no machine authority: only a verified bearer token
and an admitted application delegation do.

## Cloudflare Access

If Cloudflare Access is enabled, retain its existing audience, team and identity
policy. With `CLOUDFLARE_ACCESS_LOGIN=true`, Taskonaut verifies the employee assertion
on each request and maps it to the canonical identity. A plain forwarded-email
header or machine token cannot establish an employee session. See
[the edge boundary](cloudflare-access.md).

Cloudflare employee-login mode and OIDC browser-login mode are exclusive. Access
uses the same canonical external binding relation and organization domain/role
policy. An existing same-email account also requires a reviewed binding; no
forwarded header or automatic email match adopts its ownership.

Preserve `SESSION_SECRET`,
`ENCRYPTION_KEY` and existing data; do not rotate them as part of consolidation.
Shared passwords do not identify an individual for personal data access.

Authorization is checked at admission and again at model/tool boundaries.
Approval does not override revoked permissions. Personal credentials
remain private to their owner even when a viewer is an administrator. UI tests
use synthetic accounts; validate the actual identity provider during deployment.
