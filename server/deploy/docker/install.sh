#!/bin/sh
# Install a Taskonaut release bundle with PostgreSQL, S3-compatible storage and
# Temporal in one Compose project. Run it from a directory that may receive the
# `taskonaut-docker` bundle; the model gateway stays external.
set -eu

fail() { printf '%s\n' "$1" >&2; exit 1; }
usage() {
    printf '%s\n' \
        'Usage: sh install.sh [options]' \
        '  --version VERSION        Release version without the v prefix (default: latest)' \
        '  --gateway-url URL        Model gateway URL including /v1' \
        '  --gateway-key KEY        Model gateway API key' \
        '  --model ALIAS            Default model alias' \
        '  --public-url URL         Public origin (default: http://127.0.0.1:8787)' \
        '  --directory PATH         Bundle directory (default: taskonaut-docker)' \
        '  --bundle-url URL         Bundle download URL' \
        '  --bundle-sha256 SHA      Expected bundle SHA-256' \
        '' \
        'Environment: TASKONAUT_RELEASE_BASE_URL, TASKONAUT_BUNDLE_URL,' \
        'TASKONAUT_BUNDLE_SHA256. Credentials are never written to the terminal.'
}

version=latest
gateway_url=
gateway_key=
model=
public_url=http://127.0.0.1:8787
directory=taskonaut-docker
bundle_url=${TASKONAUT_BUNDLE_URL:-}
bundle_sha256=${TASKONAUT_BUNDLE_SHA256:-}
while [ "$#" -gt 0 ]; do
    case "$1" in
        --version) version=${2:-}; shift 2 ;;
        --gateway-url) gateway_url=${2:-}; shift 2 ;;
        --gateway-key) gateway_key=${2:-}; shift 2 ;;
        --model) model=${2:-}; shift 2 ;;
        --public-url) public_url=${2:-}; shift 2 ;;
        --directory) directory=${2:-}; shift 2 ;;
        --bundle-url) bundle_url=${2:-}; shift 2 ;;
        --bundle-sha256) bundle_sha256=${2:-}; shift 2 ;;
        --help|-h) usage; exit 0 ;;
        *) usage; exit 1 ;;
    esac
done
command -v curl >/dev/null 2>&1 || fail 'Install curl to download the release bundle.'
command -v tar >/dev/null 2>&1 || fail 'Install tar to extract the release bundle.'
[ -n "$version" ] || fail 'Select a release version.'
[ -e "$directory" ] && fail "Refusing to overwrite $directory. Remove it or choose --directory."

ask() {
    label=$1
    [ -r /dev/tty ] || fail "Set $label, or run this command from a terminal."
    printf '%s: ' "$label" >/dev/tty
    IFS= read -r answer </dev/tty || fail "Set $label, or run this command from a terminal."
    printf '%s' "$answer"
}
ask_secret() {
    label=$1
    [ -r /dev/tty ] || fail "Set $label, or run this command from a terminal."
    printf '%s: ' "$label" >/dev/tty
    stty -echo </dev/tty
    if ! IFS= read -r answer </dev/tty; then
        stty echo </dev/tty
        fail "Set $label, or run this command from a terminal."
    fi
    stty echo </dev/tty
    printf '\n' >/dev/tty
    printf '%s' "$answer"
}
[ -n "$gateway_url" ] || gateway_url=$(ask 'Model gateway URL including /v1')
[ -n "$gateway_key" ] || gateway_key=$(ask_secret 'Model gateway API key')
[ -n "$model" ] || model=$(ask 'Default model alias')
[ -n "$gateway_url" ] || fail 'The model gateway URL is required.'
[ -n "$gateway_key" ] || fail 'The model gateway API key is required.'
[ -n "$model" ] || fail 'The default model alias is required.'

base=${TASKONAUT_RELEASE_BASE_URL:-https://github.com/mlimarenko/taskonaut/releases}
if [ -z "$bundle_url" ]; then
    if [ "$version" = latest ]; then
        bundle_url=$base/latest/download/taskonaut-docker.tar.gz
    else
        bundle_url=$base/download/v$version/taskonaut-docker.tar.gz
    fi
fi
work=$(mktemp -d "${TMPDIR:-/tmp}/taskonaut-install.XXXXXX") || fail 'Could not create a temporary directory.'
trap 'rm -rf "$work"' EXIT HUP INT TERM
curl -fsSL "$bundle_url" -o "$work/taskonaut-docker.tar.gz" || fail 'The release bundle could not be downloaded.'
if [ -z "$bundle_sha256" ]; then
    curl -fsSL "$bundle_url.sha256" -o "$work/sha256" || fail 'The bundle checksum could not be downloaded.'
    bundle_sha256=$(awk 'NR==1 {print $1}' "$work/sha256")
fi
case "$bundle_sha256" in
    *[!0-9a-f]*|'') fail 'The bundle checksum is not a SHA-256 value.' ;;
esac
[ "${#bundle_sha256}" -eq 64 ] || fail 'The bundle checksum is not a SHA-256 value.'
actual=$(sha256sum "$work/taskonaut-docker.tar.gz" | awk '{print $1}')
[ "$actual" = "$bundle_sha256" ] || fail 'The release bundle checksum does not match.'
tar xzf "$work/taskonaut-docker.tar.gz" -C "$work" taskonaut-docker || fail 'The release bundle could not be extracted.'
mv "$work/taskonaut-docker" "$directory" || fail 'The release bundle could not be placed in the selected directory.'

printf '%s\n' "Starting Taskonaut from $directory. The model gateway remains external."
TASKONAUT_BUNDLED_SERVICES=true \
TASKONAUT_TEMPORAL_MODE=bundled \
TASKONAUT_PUBLIC_URL="$public_url" \
LITELLM_API_BASE="$gateway_url" \
LITELLM_API_KEY="$gateway_key" \
AGENT_MODEL="$model" \
    sh "$directory/taskonaut.sh" up
