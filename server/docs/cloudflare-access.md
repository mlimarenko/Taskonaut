# Cloudflare Access boundary

Existing-product mode retains Taskonaut's canonical Cloudflare Access verification
and optional employee identity handoff. Preserve the deployed tunnel, routing,
audiences and provider policies when upgrading the runtime. The application
release does not provision Cloudflare resources or move the origin.

Employees reach Access, then the existing tunnel and private API origin. Taskonaut
verifies the signed `Cf-Access-Jwt-Assertion` at the origin; the tunnel alone is
not identity verification. The private origin must not have a public bypass.
Keep its configured public HTTPS origin in `TASKONAUT_PUBLIC_URL`.

| Setting | Purpose |
| --- | --- |
| `CLOUDFLARE_ACCESS_TEAM_DOMAIN` | Trusted team's issuer and signing-key source |
| `CLOUDFLARE_ACCESS_AUDIENCE` | Employee application audience |
| `CLOUDFLARE_ACCESS_BROKER_AUDIENCE` | Separate machine/broker audience |
| `CLOUDFLARE_ACCESS_CLIENT_ID`, `CLOUDFLARE_ACCESS_CLIENT_SECRET` | Existing machine service credential |
| `CLOUDFLARE_ACCESS_LOGIN` | Optional verified employee identity handoff |
| `TUNNEL_TOKEN` | Connector credential, on the tunnel service only |

Retain the company identity-provider restriction and allowed-domain policy.
Machine assertions cannot become employee accounts. With identity handoff,
Taskonaut preserves an unambiguous existing account and pins the verified issuer and
subject. Conflicting identities fail closed. Saved roles remain authoritative;
CSRF, current authorization and session visibility checks still apply.

Keep webhook exceptions exact. The fixed existing-product Slack exceptions are
`/hooks/slack/events` for event callbacks and `/hooks/slack/interactions` for
interactions; both are registered by the existing-product Slack adapter and
verify the Slack signature before admission. The standalone bot documents
`/hooks/slack` as its event callback; that is a separate installation path and is
not an existing-product Access exception. Do not point an existing-product Slack
app at `/hooks/slack`: Access requires a signed assertion for any path outside
the fixed set, Slack cannot supply one, and `CLOUDFLARE_ACCESS_WEBHOOK_PATHS`
accepts only exact automation webhook paths. Configure the existing-product
Slack owner's event subscription on `/hooks/slack/events` and its interaction
request URL on `/hooks/slack/interactions`. Automation exceptions apply only to
configured individual webhook paths. Never bypass Access for all `/api/*` or
`/hooks/*`.
Provider OAuth callbacks and all new paths need their actual deployed policies.

During the maintenance release, preserve both source and candidate routing.
After activation verify an approved employee reaches the same account, a missing
or wrong-audience assertion is rejected, an unapproved identity is blocked,
and historical sessions and authorized downloads still open. Verify webhook
and machine callers independently of browser login. A valid browser session
does not prove service-token routing.

The local product authentication suite uses synthetic signed identities. It does
not certify a live Cloudflare policy or tunnel. Managed application upgrade
runbooks are maintained in a private repository. Follow Cloudflare's
[Access documentation](https://developers.cloudflare.com/cloudflare-one/access-controls/)
for edge changes. Rotate connector and application service credentials separately;
do not regenerate product encryption keys when rotating edge credentials.
