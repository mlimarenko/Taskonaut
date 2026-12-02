"""A reproducible Node runtime shared by fresh and restored coding computers."""

from __future__ import annotations

import shlex
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import modal

# Official https://nodejs.org/dist/v22.23.5/SHASUMS256.txt.
# Debian's Node 18 cannot run the repository's current Vite toolchain.
NODE_VERSION = "22.23.5"
NODE_SHA256 = {
    "amd64": "cdeb8670a0c81f51b4dc4ac61919f9b1ad917b304bf8221eb939570663d240f8",
    "arm64": "2babb9eb5264860d540849f4b064a6fbdebcdc323657d9d382ce23d313fd5e09",
}
# The npm bundled with Node 22 still ships pacote 19/20, sigstore 3, picomatch
# and ip-address releases with published advisories. npm 11.21.2 is the
# earliest release whose own dependency set is free of the current ones.
NPM_VERSION = "11.21.2"


def node_install_script() -> str:
    """One installer for Modal images and the packaged Lambda image."""
    return f"""#!/bin/sh
set -eu
case "$(dpkg --print-architecture)" in
  amd64) arch=x64; checksum={NODE_SHA256['amd64']} ;;
  arm64) arch=arm64; checksum={NODE_SHA256['arm64']} ;;
  *) echo 'Unsupported Node architecture' >&2; exit 1 ;;
esac
archive="$(mktemp)"
trap 'rm -f "$archive"' EXIT
curl --fail --show-error --location "https://nodejs.org/dist/v{NODE_VERSION}/node-v{NODE_VERSION}-linux-$arch.tar.xz" -o "$archive"
printf '%s  %s\\n' "$checksum" "$archive" | sha256sum --check -
tar -xJf "$archive" --no-same-owner --strip-components=1 -C /usr/local
test "$(node --version)" = "v{NODE_VERSION}"
npm --version
npm install --global --no-fund --no-audit npm@{NPM_VERSION}
test "$(npm --version)" = "{NPM_VERSION}"
# Reject incompatible dependencies during installation, before a preview can
# run with optional native packages silently omitted by npm.
npm config set --global engine-strict true
"""


def with_node(image: modal.Image) -> modal.Image:
    # Modal emits each command as a Dockerfile RUN instruction. Literal newlines
    # in the shell script would become separate, invalid Dockerfile instructions.
    command = (
        "import subprocess; "
        f"subprocess.run(['sh'], input={node_install_script()!r}, text=True, check=True)"
    )
    return image.apt_install("xz-utils").run_commands(f"python3 -c {shlex.quote(command)}")
