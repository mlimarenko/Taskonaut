# Verification

Run Python commands from the product repository root. Run npm commands from
`server/`. Install the one workspace environment and frontend dependencies
before checking:

```sh
uv sync --frozen --group server-dev
npm --prefix server ci
# Build with the emitted-package/CSS/runtime legal inventory:
npm --prefix server run build
```

The repository holds no non-product test suite. Verification is native source
validation, packaging and the operational checks below; a product surface that
ships its own tests is the only place repository tests live.

## Source validation

```sh
uv run --no-sync --directory server/native ruff check src
uv run --no-sync --directory server/native pyright
uv run --no-sync ruff check --isolated --target-version py313 --select F821 server/app
```

The isolated app check selects Python 3.13 builtin names explicitly.

## Schema evidence

Use an isolated database to verify [fresh v1 provisioning](schema-migrations.md),
restart with the recorded schema receipts, and check refusal on an unreceipted
or altered schema. These checks do not qualify a live upgrade or a restore.

## Package and image

```sh
npm --prefix server run typecheck
npm --prefix server run build
test -z "$(git ls-files -- server/native/src/taskonaut/static)"
uv build --project . --all-packages --out-dir dist
```

The asset check ensures generated frontend files have not been committed.

Build `taskonaut-local` using the [Docker build instructions](../deploy/docker/README.md#build-from-a-checkout).
From the repository root, run:

```sh
uv run --no-sync --directory server python scripts/docker_smoke.py taskonaut-local
```

Docker smoke uses disposable containers and volumes: it verifies login, CSRF,
credential redaction, persistent sessions and connections across restart, UID
and mounted-directory ownership, symlink handling, staging, and invalid
distributed configuration. It makes no model or cloud-computer requests. It does
not qualify the host's installation policy. Inspect the image's OCI source and
revision labels, upstream labels and installed `taskonaut/resources/legal` contents
before accepting an image that CI did not build.

## Finite inference qualification

`TASKONAUT_INFERENCE_ACCEPTANCE` remains disabled by default. Its shipping
configuration contract is described in the
[installation guide](../deploy/docker/README.md#finite-inference-qualification).
Qualification explicitly selects a gateway alias and provider-default effort:
`{"model": "YOUR_GATEWAY_ALIAS", "effort": null}`. Omission is not an authored
selection, and neither omission nor null means the unsupported explicit `none`.
The quote covers the cumulative Responses output ceiling, including reasoning;
gateway deployment, tariffs, ceiling enforcement and lower-layer no-repost
behavior remain separately verified operator prerequisites before any live
activation. Source checks prove the implementation, not provider entitlement,
live gateway enforcement or permission to spend.

## Deployment evidence

Source checks and local smoke do not certify every live provider token,
production identity policy, cloud image build or handoff. Before accepting a
deployment, check application health, user sign-in, historical files, a real
model/Modal task and continuation/approval recovery. Preserve uncertain external
effects for explicit reconciliation. No deployment is performed by these checks.

## Coding computer Node runtime

`native/src/taskonaut/coding_image.py` owns the exact Node version and the official
AMD64/ARM64 archive checksums. The prepared runner image uses its installer.
Install Node before any image-bundled npm dependencies. Do
not add a separate Node pin to a preview launcher.

The bundled npm configuration enables `engine-strict`, so an incompatible
dependency reports an install error instead of leaving a partially usable
preview. A repository that requires another Node version must select that
runtime before both installation and execution. Changing the image pin rebuilds
the Node layer and bundled dependencies. Existing live computers and filesystem
checkpoints retain their environments; reinstall project dependencies from the
lockfile when changing their runtime.

The exact-image gate in `images/runner/verify.py` checks Node and npm in the
published candidate. Installed runtime and network acceptance remain separate.
