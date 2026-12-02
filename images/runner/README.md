# Prepared runner image

`taskonaut-runner` is one image used by separate shell and desktop workloads. The
supervisor listens on port 8080 without opening a desktop profile. After assignment,
an authenticated explicit desktop start launches Xvfb, a window manager, Chromium
and two loopback-only VNC servers; port 5901 is server-side view-only. The read
operation never starts these processes. Startup requires virgin prepared storage
or a matching profile receipt and holds an exclusive lock on the private profile.
Under that lock the desktop UID removes only Chromium Singleton IPC symlinks;
unexpected file types and concurrent owners stop startup. Browser CDP must become
ready on loopback before desktop startup reports ready. An uncertain start remains
fenced and must not be retried as a new operation. The desktop supervisor must be
PID 1 in its private PID namespace with a matching private `/proc`; it holds an
exclusive journal lock. A graceful stop drains requests, kills and reaps all other
namespace processes, then records a clean stop for the exact start and generation.
Only that receipt permits a later new start ID; repeating the old ID only observes.
Forced or incomplete shutdown leaves the result uncertain. Profile data is retained.
The controller reaches them only through authenticated CONNECT on port 8080.
Never expose X11, CDP or VNC, or share the desktop home with shell. Ingress must
be restricted to the controller by installation network policy.

These paths apply to newly configured images and their controller. Before release,
qualify the controller against each selected runner image and explicitly configure
its mounts. Existing retained computers stay on their pinned images and storage;
the runner does not migrate profiles, journals or credentials and does not
establish compatibility with their historical helper paths.

Build from the repository root with the digest-pinned Python, uv and Go images
(`TASKONAUT_PYTHON_BASE_IMAGE`, `TASKONAUT_UV_IMAGE`, `TASKONAUT_GO_IMAGE` in
[the image toolchain](../toolchain.yml)). Set `TASKONAUT_BUILD_SHA` and
`TASKONAUT_SOURCE_URL` so the image records its source identity:

```sh
docker build --target runner -f images/runner/Dockerfile \
  --build-arg TASKONAUT_PYTHON_BASE_IMAGE="$TASKONAUT_PYTHON_BASE_IMAGE" \
  --build-arg TASKONAUT_UV_IMAGE="$TASKONAUT_UV_IMAGE" \
  --build-arg TASKONAUT_GO_IMAGE="$TASKONAUT_GO_IMAGE" \
  --build-arg TASKONAUT_BUILD_SHA="$(git rev-parse HEAD)" \
  --build-arg TASKONAUT_SOURCE_URL="$TASKONAUT_SOURCE_URL" -t taskonaut-runner-local .
```

The npm package `open-computer-use` publishes four native binaries compiled with an
older Go than the standard library fixes require. The image rebuilds those four
targets from the same public source commit and the same upstream flags with the
pinned Go builder, replaces only the package's `dist/<os>/<arch>` payload, and
keeps its JavaScript entrypoints, API and license untouched. The build fails if the
tag no longer points at the recorded commit, if the source version differs from the
npm pin, if Go is not the pinned release, or if any of the four outputs lacks
`vcs.revision`, `vcs.modified=false` or `-trimpath` buildinfo. `/opt/taskonaut/legal/open-computer-use/`
records the source commit, compiler and MIT license. There is no fallback to the
npm-shipped binaries; remove this rebuild when the package itself ships a fixed
compiler.

The image entrypoint accepts `--mode shell` or `--mode desktop` and launches
the `taskonaut.runner_service` main function in Python isolated mode, adding only
the immutable `/opt/taskonaut/python` package path. Desktop mode uses a private
session D-Bus socket at `/tmp/taskonaut-dbus` and a UID 10000 runtime directory at
`/tmp/taskonaut-xdg`. A prepared-slot supervisor requires container UID 0,
exactly `SETUID`, `SETGID`, `KILL`, `DAC_OVERRIDE` capabilities and no privilege escalation. All
desktop processes and task commands run as UID/GID 10000 with no supplementary
groups. Use a read-only root filesystem, bounded writable temporary storage at `/tmp`,
and distinct persistent mounts for each workload's `/home/taskonaut` and
`/var/lib/taskonaut-runtime`; mount the scoped project volume at `/workspace` and
the scoped downloads volume at its installation-selected path. Home and project
mounts must be writable by UID/GID 10000. Journal mounts must be root-owned mode
0700 and inaccessible to that UID. Do not mount host sockets, host paths, server
data, service-account tokens or connected-service credentials.
All writable destinations, including profile and browser caches, `/tmp`, `/dev/shm`,
projects, downloads and journals, need accepted hard byte and inode limits before
activation. Desktop child output is discarded rather than sent to container logs.

Shell commands, dependency hooks, repository instructions and browser pages are
untrusted. Actor/grant scoping and UID 10000 do not make them safe recipients of
operator credentials. The controller never injects vault credentials into this
shared runner; `credentials_run` refuses before secret access or command dispatch.
Use the existing connected-service tools for authenticated operations. Their
credentials and current-grant checks remain on the trusted worker, outside both
the shell and desktop workloads.

This runner has no task-secret execution policy. A separate least-privilege
environment with enforced lifetime and egress is required before task-authorized
secrets may enter code; command timeouts, anonymous files and output redaction do
not provide that boundary. Network ingress restrictions, mount ownership and
control-token isolation must be verified on the installed workload. `DAC_OVERRIDE`
also permits the supervisor to bypass ordinary write permissions on its writable
mounts, so guest capability removal and mount isolation are essential. These image
instructions alone do not prove deployment isolation.

For a local installation with already provisioned named volumes, the container
invocation has this shape (set each variable to the selected private resource;
the network must restrict ingress to the controller):

```sh
docker run --read-only --cap-drop ALL --cap-add SETUID --cap-add SETGID --cap-add KILL --cap-add DAC_OVERRIDE \
  --security-opt no-new-privileges --network "$RUNNER_PRIVATE_NETWORK" \
  --tmpfs "/tmp:rw,nosuid,nodev,size=$RUNNER_TMP_BYTES,nr_inodes=$RUNNER_TMP_INODES" \
  --mount "type=volume,src=$RUNNER_HOME,dst=/home/taskonaut" \
  --mount "type=volume,src=$RUNNER_JOURNAL,dst=/var/lib/taskonaut-runtime" \
  --mount "type=volume,src=$RUNNER_PROJECTS,dst=/workspace" \
  --mount "type=volume,src=$RUNNER_DOWNLOADS,dst=/downloads" \
  --mount "type=volume,src=$RUNNER_CONFIG,dst=/etc/taskonaut,readonly" \
  "$RUNNER_IMAGE_DIGEST" --mode "$RUNNER_MODE"
```

Mount exactly one of `/etc/taskonaut/runner-slot.json` or `/etc/taskonaut/runner-identity.json`
and mount `/etc/taskonaut/runner-authority.json`
as root-owned immutable files. The latter contains `issuer`, `subject` and `jwks`:
the exact worker ServiceAccount subject and public RS256 signing keys. The trusted
worker alone reads a projected token with sole audience `taskonaut-runner-control`
and at most 600 seconds lifetime. Runners receive no bearer or Kubernetes access.
The journal must already contain root-owned mode 0600 `storage-id` with
the configured `storage_id` and a newline. New-storage initialization and secret
provisioning belong to the installation operator; never initialize or substitute
retained storage implicitly. Configure the same identity on the trusted
controller, and pin the published OCI digest externally. Public-key rotation requires
explicit replacement of immutable authority configuration and runner rollout; an
unknown key fails closed. Offline verification cannot detect pod deletion before
the assertion expires. The persisted workspace
reference is `runner_id:storage_id`; it is not a provider fallback. No example identity
or image digest in this document is deployable configuration.

`/opt/taskonaut/build-metadata.json` records `source_sha`, `helpers_sha256` and `service_sha256`.
The helper digest is SHA-256 over each regular helper file in sorted relative
path order, with each UTF-8 path and file content preceded by its unsigned
8-byte big-endian length. `python3 /opt/taskonaut/metadata.py verify` recomputes it.
The service digest applies the same encoding to the installed runner Python modules.
Actual image identity is verified externally against the OCI digest and source
receipt; the image does not try to embed its own digest. Root system packages
are defined by the image, not persistent apt changes.

The Catalog receipt is `.ci/images/taskonaut-runner/image.json`, produced by
`taskonaut-runner:build`, with `TASKONAUT_RUNNER_IMAGE` as its dotenv prefix and
`taskonaut-runner` as artifact key and repository. The exact-image runtime diagnostic
is `taskonaut-runner:image:runtime:verify`. Old Docker guest receipts do not prove
this image. Source configuration alone does not establish installed behavior.

## Bounded capacity for new sessions

`TASKONAUT_RUNNER_BINDINGS` retains exact installation-bound references. It is not a
free-capacity pool. New ordinary sessions acquire only an explicitly configured
`TASKONAUT_RUNNER_CAPACITY` slot; its default is an empty list. Unconfigured or full
capacity returns unavailable. The server does not create workloads, mount storage,
reclaim assignments or automatically rebind an existing computer.

Each `PreparedRunnerSlot` declares `runner_id`, `image`, `source_sha`,
`storage_id`, `helpers_sha256`, `shell_url`, `projects_id`, `home_id`,
`downloads_id` and `journal_id`. An optional `desktop` descriptor adds `url`,
`home_id` and `journal_id` for the same logical slot. Without that descriptor,
the serialized shell slot and its identity remain unchanged. The paired form
shares projects and downloads but has distinct shell and desktop homes and
journals. Slot identities, all component resources and both endpoints must not
overlap another slot or a retained binding. The image is digest-pinned; source
and helper pins must match its installed metadata. A shell-only slot cannot
satisfy a desktop request or acquire a desktop descriptor after reservation.

Provision four genuinely new, empty roots for shell-only capacity, or all six
roots together for paired capacity, plus a separate configuration mount.
Projects, home and downloads must be UID/GID10000 mode `0700`; the journal must
be root:root mode `0700`. Using the one-shot operator Job, initialize only those
explicit mounts with the prepared image's canonical owner:

```sh
python3 -I -c 'import sys; sys.path.insert(0,"/opt/taskonaut/python"); from taskonaut.runner_preparation import main; main()' \
  --slot /etc/taskonaut/runner-slot.json --projects /workspace \
  --home /home/taskonaut --journal /var/lib/taskonaut-runtime --downloads /downloads
```

For a paired slot, the same preparation invocation also takes
`--desktop-home /desktop-home --desktop-journal /desktop-journal`; those mounts
are available only to the one-shot operator, not to the running shell workload.
Each running workload mounts its own home and journal at the canonical paths
above, together with the shared projects and downloads. The supervisor validates
that visible subset against the common preparation receipt.

Preparation rejects nonempty, overlapping or symlinked roots. It records physical
device/inode identities and private component markers. Run it against the final
mounted resources, not copies whose physical identities change afterward. The
operator may need `CHOWN`, `DAC_OVERRIDE` and `FOWNER`; these are preparation
privileges, not guest privileges. Never run preparation against retained storage.
These physical receipts do not enforce storage capacity. The installation must
independently establish the hard storage boundary before exposing writable roots.

For each prepared workload, mount root-owned immutable `runner-slot.json` and
`runner-authority.json`, with no `runner-identity.json`. Static identity and virgin
slot inputs are mutually exclusive. Keep all normal metadata and authority
checks and the supervisor/guest capability boundary described above. A missing
capability or damaged preparation receipt prevents startup; no fallback adopts
another path or copied root.

Before transport, the controller commits a session-unique reservation and unique
resource claims in native Event records. The reservation retains its original
actor, visibility, grant and surface context. Two sessions with the same shared
workspace key still need two slots. A paired reservation claims every component
and endpoint before transport; both exact assignment receipts are required before
publishing a usable workspace reference. Retry and restart recover the same assignment;
a failed or uncertain preparation does not release it or select another slot.
Changed context or immutable pins are refused. Existing exact references resolve
without allocation.

The virgin supervisor accepts only authenticated `/assignment` and
`/assignment/read` requests with the exact slot digest and reserved identity.
The first assignment is durable and cannot be overwritten. An identical retry
observes it; a different reservation or identity is refused, including after
restart. Slot authentication never authorizes commands or desktop access. Normal
identity-authenticated command execution begins only after exact assignment.

The server rechecks native authority before publishing the resulting reference.
Generic credential commands remain refused without acquiring a slot. Anonymous
public GitHub bootstrap uses the existing trusted fetch and credential-free
bundle transfer; no private account or guest credential materialization is needed.

## Accepted recovery onto restored storage

Filesystem restoration changes device/inode pins. Never run ordinary preparation
against copied nonempty roots or edit the database to attach them. Restore the
checked backup to the explicitly selected roots, then independently verify its
manifest, fencing of the old workloads, and the hard storage boundary, including
mount topology. A local PV request is not a quota. Retain the accepted fencing
and storage receipt files with their exact SHA-256 digests.

Use the canonical preparation entrypoint above with the slot and root arguments,
then add:

```text
--recovery-plan
--recovery-id <64-hex recovery ID>
--backup-manifest-sha256 <accepted manifest digest>
--fencing-receipt <file> --fencing-sha256 <accepted receipt digest>
--storage-receipt <file> --storage-sha256 <accepted receipt digest>
```

For an assigned slot, supply `--assignment <file>`. For a proven wholly
unassigned slot, supply `--unassigned`; planning verifies the absence of both
assignments and pending assignments. Paired recovery includes both desktop root
arguments. One-sided or conflicting assignments, unresolved launch state and
unproven profile provenance are refused. The plan binds all roots, logical
identities, preparation and lifecycle receipts, physical pins and accepted evidence.

Inspect and retain the generated plan. Apply it with the same slot/root arguments
and the same fencing/storage receipt files:

```text
--apply-recovery-plan <file> --accept-plan-sha256 <exact plan digest>
--fencing-receipt <file> --storage-receipt <file>
```

After interruption, resume only that accepted plan. Admission rejects incomplete
or mixed recovery generations. A later restoration needs another accepted plan
bound to the completed predecessor. Independently retain the SHA-256 of the exact
completed `recovery.json` bytes and supply it as `--predecessor-sha256` when
planning that restoration; do not erase predecessor records. The chain is bounded
to 256 generations and the private-receipt size limit, failing closed at either
bound. Recovery
preserves assignment identities, profile contents and command journals. It neither
starts a workload nor replays commands, desktop actions or inference.
