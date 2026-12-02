# Source and ownership

Taskonaut was extracted from the product subtree of Harness at revision
`c1715a9386ac2dbc0c74b1dd498ff197b6b35741`. The extraction retains `server/`
as the product source, documentation and tests, `images/server/` for the server
image, and `images/runner/` for the prepared runner image. The root workspace,
lockfile and CI belong to Taskonaut. Workstation agent tooling and operational
configuration are not part of this product.

The imported server source, revision and license are recorded in
[server/UPSTREAM.toml](server/UPSTREAM.toml) and [server/LICENSE](server/LICENSE).
The root [LICENSE](LICENSE) and [NOTICE](NOTICE) retain the integration license
and required notices; bundled third-party components retain their own licenses.

The [sandbox API definition](server/app/sandboxes/proto/ateapi.proto) matches the
upstream [Agentic Substrate definition](https://github.com/agent-substrate/substrate/blob/6230e3473fe21a2b0e02bdb13a8ab7777eb799e1/pkg/proto/ateapipb/ateapi.proto)
byte for byte. Its [Apache-2.0 license](server/app/sandboxes/proto/LICENSE) is
the upstream license from the same revision.
