"""A reproducible Node runtime shared by fresh and restored coding computers."""

import shlex
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import modal

# https://nodejs.org/dist/v26.15.1/SHASUMS256.txt
NODE_VERSION = "26.15.1"
NODE_SHA256 = {
    "amd64": "382e7f8a496c242fcfa2063d23d7904cb5b0629a6cb059e26548f047511e41ae",
    "arm64": "47740c479c839dec174bfffccda8207540211c4d33031759fa168472f2fa6420",
}
NPM_VERSION = "12.2.3"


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
