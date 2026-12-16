#!/bin/sh
set -eu

if [ "$#" -ne 3 ]; then
    [ "$#" -eq 4 ] && [ "$4" = --admin-password-stdin ] ||
        { echo 'Usage: sh upgrade.sh repository:version sha256:manifest-digest source-sha [--admin-password-stdin]' >&2; exit 1; }
fi
candidate=$1
expected_digest=$2
expected_revision=$3
fail() { echo "$1" >&2; exit 1; }
admin_password=
admin_password_stdin=false
if [ "$#" -eq 4 ]; then
    admin_password_stdin=true
    IFS= read -r admin_password || :
    [ -n "$admin_password" ] || fail 'Administrator password input is empty.'
fi
events_pid=
events_dir=
cleanup_events() {
    if [ -n "$events_pid" ]; then
        kill "$events_pid" 2>/dev/null || :
        wait "$events_pid" 2>/dev/null || :
        events_pid=
    fi
    if [ -n "$events_dir" ]; then
        rm -f "$events_dir/events"
        rmdir "$events_dir"
        events_dir=
    fi
}
trap cleanup_events EXIT
trap 'exit 1' HUP INT TERM
printf '%s\n' "$candidate" | grep -Eq '^[a-z0-9][a-z0-9._/-]*(:[0-9]+)?(/[a-z0-9][a-z0-9._-]*)*:[0-9]+\.[0-9]+\.[0-9]+([.-][A-Za-z0-9][A-Za-z0-9.-]*)?$' || fail 'Select a versioned tag-only server image.'
printf '%s\n' "$expected_digest" | grep -Eq '^sha256:[0-9a-f]{64}$' || fail 'Supply the release manifest digest.'
printf '%s\n' "$expected_revision" | grep -Eq '^[0-9a-f]{40}$' || fail 'Supply the full release source SHA.'
repository=${candidate%:*}
pull_output=$(docker pull "$candidate")
pulled_digest=$(printf '%s\n' "$pull_output" | awk '/^Digest: sha256:[0-9a-f]+$/ {print $2}')
[ "$pulled_digest" = "$expected_digest" ] || fail 'Server image digest does not match the release receipt.'
image_id=$(docker image inspect --format '{{.Id}}' "$candidate")
[ "$(docker image inspect --format '{{.Id}}' "$repository@$expected_digest")" = "$image_id" ] || fail 'Server image digest does not match the release receipt.'
revision=$(docker run --pull never --rm --entrypoint /bin/cat "$image_id" /app/build-revision)
[ "$revision" = "$expected_revision" ] || fail 'Server image source SHA does not match the release receipt.'
check_tag() { [ "$(docker image inspect --format '{{.Id}}' "$candidate")" = "$image_id" ] || fail 'The verified server tag changed locally.'; }
check_container() {
    [ "$(docker inspect --format '{{.Image}}' "$1")" = "$image_id" ] &&
        [ "$(docker inspect --format '{{.Config.Image}}' "$1")" = "$candidate" ] ||
        fail "Unexpected image identity for $2; admission remains paused."
}
check_service() {
    container=$(docker compose ps --all --quiet "$1")
    case "$container" in ''|*[!a-zA-Z0-9]*) fail "Expected one container for $1." ;; esac
    check_container "$container" "$1"
}
check_ready() {
    check_service "$1"
    [ "$(docker inspect --format '{{.State.Status}}:{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$container")" = running:healthy ] ||
        fail "Service $1 is not healthy; admission remains paused."
}
run_candidate() {
    check_tag
    TASKONAUT_IMAGE="$image_id" TASKONAUT_PULL_POLICY=never docker compose run --rm --no-deps setup "$@"
    check_tag
}
run_candidate_with_password() {
    check_tag
    printf '%s\n' "$admin_password" | TASKONAUT_IMAGE="$image_id" TASKONAUT_PULL_POLICY=never \
        docker compose run --rm --no-deps -T setup "$@"
    check_tag
    admin_password=
}
start_candidate() {
    for service in "$@"; do
        check_tag
        TASKONAUT_IMAGE="$candidate" docker compose up --pull never --no-start --no-deps --force-recreate "$service"
        check_service "$service"
        [ "$(docker inspect --format '{{.State.Status}}' "$container")" = created ] ||
            fail "Container for $service was started before verification."
        started_at=$(date +%s)
        docker start "$container" >/dev/null
        state=$(docker inspect --format '{{.State.Status}}:{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$container")
        case "$state" in
            running:healthy) ;;
            running:starting)
                events_dir=$(mktemp -d "${TMPDIR:-/tmp}/taskonaut-health.XXXXXXXX")
                mkfifo "$events_dir/events"
                docker events --since "$started_at" --until "$((started_at + 600))" \
                    --filter "container=$container" --format '{{.Action}}' > "$events_dir/events" &
                events_pid=$!
                healthy=false
                while IFS= read -r event; do
                    case "$event" in
                        'health_status: healthy') healthy=true; break ;;
                        'health_status: unhealthy'|die|stop|destroy) break ;;
                    esac
                done < "$events_dir/events"
                cleanup_events
                [ "$healthy" = true ] || fail "Health check failed or timed out for $service."
                ;;
            *) fail "Unexpected health state for $service: $state" ;;
        esac
        check_container "$container" "$service"
        [ "$(docker inspect --format '{{.State.Status}}:{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$container")" = running:healthy ] ||
            fail "Service $service is not healthy."
    done
}

services=$(docker compose config --services)
check_tag
if printf '%s\n' "$services" | grep -qx app; then
    topology=standalone
    source_revision=$(docker compose exec -T app /bin/cat /app/build-revision)
    docker compose stop proxy app
    run_candidate /app/.venv/bin/python -m taskonaut.deployment standalone-upgrade --source-revision "$source_revision"
else
    topology=split
    TASKONAUT_PULL_POLICY=never docker compose run --rm --no-deps setup /app/.venv/bin/python -m taskonaut.deployment \
        begin-upgrade --revision "$revision"
    docker compose stop proxy api worker broker coordinator
    if [ "$admin_password_stdin" = true ]; then
        run_candidate_with_password /app/.venv/bin/python -m taskonaut.deployment apply-upgrade --admin-password-stdin
    else
        run_candidate /app/.venv/bin/python -m taskonaut.deployment apply-upgrade
    fi
fi

check_tag
umask 077
awk -v image="$candidate" '
    /^TASKONAUT_IMAGE=/ { print "TASKONAUT_IMAGE=" image; found=1; next }
    { print }
    END { if (!found) print "TASKONAUT_IMAGE=" image }
' .env > .env.next
mv .env.next .env

if [ "$topology" = split ]; then
    if printf '%s\n' "$services" | grep -qx runner-signer; then
        start_candidate runner-signer
    fi
    start_candidate coordinator
    start_candidate broker api
    start_candidate worker
    check_tag
    for service in coordinator broker api worker; do check_ready "$service"; done
    if printf '%s\n' "$services" | grep -qx runner-signer; then check_ready runner-signer; fi
    docker compose up --pull never -d --no-deps --wait proxy
    check_tag
    for service in coordinator broker api worker; do check_ready "$service"; done
    if printf '%s\n' "$services" | grep -qx runner-signer; then check_ready runner-signer; fi
    run_candidate /app/.venv/bin/python -m taskonaut.deployment resume
else
    start_candidate app
    docker compose up --pull never -d --no-deps proxy
fi
