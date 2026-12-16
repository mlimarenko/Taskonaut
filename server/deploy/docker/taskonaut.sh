#!/bin/sh
set -eu

directory=$(CDPATH= cd -P "$(dirname "$0")" && pwd)
cd "$directory"
python=/app/.venv/bin/python

fail() { printf '%s\n' "$1" >&2; exit 1; }
usage() {
    printf '%s\n' \
        'Usage: sh taskonaut.sh configure [--from-env] [--secrets-from-env] [--topology standalone|split] [--temporal external|bundled]' \
        '       sh taskonaut.sh prepare-runner BYTES_PER_VOLUME INODES_PER_VOLUME' \
        '       sh taskonaut.sh initialize' \
        '       sh taskonaut.sh install-first-graph MODEL LOGIN [--password-stdin]' \
        '       sh taskonaut.sh up [--timeout SECONDS]' \
        '       sh taskonaut.sh stop  (standalone maintenance)' \
        '       sh taskonaut.sh status|validate|check|recover-setup' \
        '       sh taskonaut.sh reset-administrator-password [--login LOGIN] [--password-stdin]' \
        '       sh taskonaut.sh pause|resume|maintenance-status  (split installations)' \
        '       sh taskonaut.sh upgrade registry/image:version sha256:manifest-digest source-sha'
}

action=${1:-help}
if [ "$#" -gt 0 ]; then shift; fi
case "$action" in help|--help|-h) usage; exit 0 ;; esac
command -v docker >/dev/null 2>&1 || fail 'Install Docker with Compose 2.30 or newer.'
version=$(docker compose version --short) || fail 'Docker Compose is unavailable.'
major=${version#v}; major=${major%%.*}
minor=${version#*.}; minor=${minor%%.*}
case "$major:$minor" in :*|*:|*[!0-9:]*) fail 'Could not determine the Docker Compose version.' ;; esac
if [ "$major" -lt 2 ] || { [ "$major" -eq 2 ] && [ "$minor" -lt 30 ]; }; then
    fail 'Docker Compose 2.30 or newer is required for raw configuration values.'
fi

valid_image() {
    case "$1" in ''|-*|*[!a-zA-Z0-9._/@:-]*) fail 'Select a valid release image reference.' ;; esac
}

if [ "$action" = configure ]; then
    for argument in "$@"; do
        case "$argument" in
            --image|--image=*|--directory|--directory=*)
                fail 'The bundle directory and image are selected by this helper.'
                ;;
        esac
    done
    [ ! -e .env ] && [ ! -L .env ] || fail 'Configuration already exists. It has not been changed.'
    image=${TASKONAUT_IMAGE:-}
    if [ -z "$image" ] && [ -f image.txt ]; then
        IFS= read -r image < image.txt || [ -n "$image" ]
    fi
    valid_image "$image"
    identity="$(id -u):$(id -g)"
    security_options=$(docker info --format '{{json .SecurityOptions}}') || fail 'Could not inspect Docker host security options.'
    case "$security_options" in
        *'"name=rootless"'*)
            [ -z "${TASKONAUT_RUNNER_IMAGE:-}" ] && [ "${SANDBOX_PROVIDER:-modal}" != docker ] ||
                fail 'Local runner storage requires a rootful Linux Docker host.'
            identity=0:0
            ;;
        *'"name=userns"'*)
            [ -z "${TASKONAUT_RUNNER_IMAGE:-}" ] && [ "${SANDBOX_PROVIDER:-modal}" != docker ] ||
                fail 'Local runner storage does not support user-namespace remapping.'
            ;;
    esac
    unset TASKONAUT_RUNNER_METADATA
    if [ -n "${TASKONAUT_RUNNER_IMAGE:-}" ]; then
        printf '%s\n' "$TASKONAUT_RUNNER_IMAGE" | grep -Eq '^[a-z0-9][a-z0-9._:/-]*@sha256:[0-9a-f]{64}$' ||
            fail 'Select an immutable runner image digest.'
        TASKONAUT_RUNNER_METADATA=$(docker run --rm --network none --read-only --user 10000:10000 \
            --cap-drop ALL --security-opt no-new-privileges --entrypoint /bin/sh "$TASKONAUT_RUNNER_IMAGE" \
            -ec 'python3 -I /opt/taskonaut/metadata.py verify && cat /opt/taskonaut/build-metadata.json') ||
            fail 'The selected runner image could not verify its installed metadata.'
        export TASKONAUT_RUNNER_METADATA
    fi
    terminal=-i
    if [ -t 0 ] && [ -t 1 ]; then terminal=-it; fi
    # Configuration validates a fresh installation, so /data stays empty. The
    # image ships /data mode 0700 for the runtime user; a rootful host running
    # this helper as an unprivileged account still needs to read the absent
    # installation.json. An ephemeral world-writable tmpfs keeps that check local.
    exec docker run --rm "$terminal" --network none --user "$identity" \
        --tmpfs /data:rw,nosuid,nodev,size=16m,mode=1777 \
        --volume "$directory:/install" --workdir /install --env HOME=/tmp \
        --env TASKONAUT_INSTALLATION_ID --env COMPOSE_PROJECT_NAME --env TASKONAUT_STATE_VOLUME \
        --env TASKONAUT_INSTALL_TOPOLOGY --env TASKONAUT_TEMPORAL_MODE --env TASKONAUT_BUNDLED_SERVICES \
        --env TASKONAUT_RUNNER_IMAGE --env TASKONAUT_RUNNER_STORAGE_ROOT --env TASKONAUT_RUNNER_METADATA \
        --env TASKONAUT_RUNNER_BINDINGS --env TASKONAUT_RUNNER_CAPACITY --env TASKONAUT_RUNNER_IDENTITY_TOKEN_FILE \
        --env TASKONAUT_BIND_ADDRESS --env TASKONAUT_PORT --env TASKONAUT_PUBLIC_URL --env TASKONAUT_BRANDING \
        --env TASKONAUT_DATABASE_URL --env OBJECT_STORAGE_BUCKET --env OBJECT_STORAGE_REGION \
        --env OBJECT_STORAGE_ENDPOINT --env OBJECT_STORAGE_PREFIX --env TASKONAUT_NATIVE_OBJECT_PREFIX \
        --env OBJECT_STORAGE_ACCESS_KEY_ID --env OBJECT_STORAGE_SECRET_ACCESS_KEY --env OBJECT_STORAGE_SESSION_TOKEN \
        --env LITELLM_API_BASE --env LITELLM_API_KEY --env LITELLM_INCLUDED_API_KEY --env AGENT_MODEL \
        --env LITELLM_SPEND_RECOVERY_BASE --env LITELLM_SPEND_RECOVERY_ENABLED \
        --env TASKONAUT_MODEL --env TASKONAUT_MODEL_ROUTES --env TASKONAUT_ACCEPTANCE_REVIEW \
        --env TASKONAUT_INFERENCE_BUDGET --env TASKONAUT_INFERENCE_ACCEPTANCE \
        --env MODAL_TOKEN_ID --env MODAL_TOKEN_SECRET --env MODAL_APP_NAME --env TASKONAUT_MODAL_RUNTIME \
        --env SANDBOX_PROVIDER --env LAMBDA_REGION --env LAMBDA_PROFILE \
        --env DOCKER_WORKSPACE_IMAGE --env DOCKER_WORKSPACE_INSTALLATION --env DOCKER_WORKSPACE_SOCKET \
        --env DOCKER_WORKSPACE_NETWORK --env DOCKER_WORKSPACE_STORAGE_SIZE --env DOCKER_WORKSPACE_RUNTIME \
        --env DOCKER_WORKSPACE_CPUS --env DOCKER_WORKSPACE_MEMORY --env DOCKER_WORKSPACE_PIDS \
        --env LAMBDA_IMAGE --env LAMBDA_IMAGE_VERSION --env LAMBDA_CHECKPOINT_BUCKET --env LAMBDA_CHECKPOINT_PREFIX \
        --env LAMBDA_EXECUTION_ROLE_ARN --env LAMBDA_EGRESS_CONNECTOR --env SNAPSHOT_TIMEOUT_SECONDS \
        --env TEMPORAL_ADDRESS --env TEMPORAL_NAMESPACE --env TEMPORAL_TLS --env TEMPORAL_API_KEY \
        --env TASKONAUT_TEMPORAL_DATABASE_PASSWORD --env TASKONAUT_TOOLBOX_ENABLED \
        --env CLOUDFLARE_ACCESS_CLIENT_ID --env CLOUDFLARE_ACCESS_CLIENT_SECRET \
        --env CLOUDFLARE_ACCESS_TEAM_DOMAIN --env CLOUDFLARE_ACCESS_AUDIENCE --env CLOUDFLARE_ACCESS_BROKER_AUDIENCE \
        --env CLOUDFLARE_ACCESS_WEBHOOK_PATHS --env CLOUDFLARE_ACCESS_LOGIN \
        --env AUTH_LOGIN_POLICY --env PASSWORD_LOGIN_ENABLED --env AUTH_LOGIN_POLICY_BOOTSTRAP \
        --env OIDC_ISSUER --env OIDC_CLIENT_ID --env OIDC_CLIENT_SECRET --env OIDC_ALLOWED_ENDPOINT_ORIGINS \
        --env OIDC_MACHINE_CLIENT_ID --env OIDC_MACHINE_AUDIENCE --env OIDC_MACHINE_SUBJECT \
        --env OIDC_MACHINE_USER_ID \
        --env OIDC_DISPLAY_NAME --env ORGANIZATION_NAME --env ORGANIZATION_ALLOWED_DOMAINS --env ORGANIZATION_ALLOWED_EMAILS --env ORGANIZATION_ADMIN_EMAILS \
        --env SESSION_SECRET --env ENCRYPTION_KEY --env TASKONAUT_NATIVE_ENCRYPTION_KEY \
        --entrypoint "$python" "$image" -m taskonaut.install_config --directory /install --image "$image" "$@"
fi

if [ "$action" = up ] && [ ! -e .env ] && [ ! -L .env ]; then
    printf '%s\n' 'Preparing a new installation from the exported environment.'
    sh "$directory/taskonaut.sh" configure --from-env --secrets-from-env
fi
[ -f .env ] || fail 'Export the required settings and run: sh taskonaut.sh up'
value() { awk -v name="$1" 'index($0,name "=")==1 {value=substr($0,length(name)+2)} END {sub(/\r$/,"",value); print value}' .env; }
COMPOSE_FILE=$(value COMPOSE_FILE)
COMPOSE_PROJECT_NAME=$(value COMPOSE_PROJECT_NAME)
TASKONAUT_STATE_VOLUME=$(value TASKONAUT_STATE_VOLUME)
TASKONAUT_IMAGE=$(value TASKONAUT_IMAGE)
TASKONAUT_RUNNER_IMAGE=$(value TASKONAUT_RUNNER_IMAGE)
TASKONAUT_RUNNER_STORAGE_ROOT=$(value TASKONAUT_RUNNER_STORAGE_ROOT)
if [ -n "$TASKONAUT_RUNNER_IMAGE" ]; then
    TASKONAUT_INSTALLATION_ID=$(value TASKONAUT_INSTALLATION_ID)
    TASKONAUT_RUNNER_CAPACITY=$(value TASKONAUT_RUNNER_CAPACITY)
    export TASKONAUT_INSTALLATION_ID TASKONAUT_RUNNER_IMAGE TASKONAUT_RUNNER_CAPACITY
fi
TASKONAUT_BIND_ADDRESS=$(value TASKONAUT_BIND_ADDRESS)
TASKONAUT_PORT=$(value TASKONAUT_PORT)
TASKONAUT_TOOLBOX_ENABLED=$(value TASKONAUT_TOOLBOX_ENABLED)
if [ "$(value SANDBOX_PROVIDER)" = docker ]; then
    security_options=$(docker info --format '{{json .SecurityOptions}}') || fail 'Could not inspect Docker host security options.'
    case "$security_options" in
        *'"name=rootless"'*) fail 'Docker workspace socket access requires a rootful Linux Docker host.' ;;
        *'"name=userns"'*) fail 'Docker workspace socket access does not support user-namespace remapping.' ;;
    esac
fi
stored_password=$(value TASKONAUT_TEMPORAL_DATABASE_PASSWORD)
if [ -n "$stored_password" ]; then TASKONAUT_TEMPORAL_DATABASE_PASSWORD=$stored_password; fi
case ":$COMPOSE_FILE:" in
    *:compose.bundled.yaml:*)
        bundled_database_password=$(value TASKONAUT_DATABASE_PASSWORD)
        bundled_object_storage_password=$(value TASKONAUT_OBJECT_STORAGE_PASSWORD)
        [ -n "$bundled_database_password" ] && [ -n "$bundled_object_storage_password" ] ||
            fail 'The bundled services configuration lacks its generated passwords.'
        TASKONAUT_DATABASE_PASSWORD=$bundled_database_password
        TASKONAUT_OBJECT_STORAGE_PASSWORD=$bundled_object_storage_password
        ;;
esac
valid_image "$TASKONAUT_IMAGE"
[ -n "$COMPOSE_FILE" ] && [ -n "$COMPOSE_PROJECT_NAME" ] || fail 'The configuration lacks its Compose files or project name.'
[ -n "$TASKONAUT_STATE_VOLUME" ] || fail 'The configuration lacks its explicit state volume; convert it before starting.'
COMPOSE_PATH_SEPARATOR=:
# Only the interpolation settings above are read by the shell. Service settings
# remain raw env_file values, including literal dollars and quotes in credentials.
COMPOSE_ENV_FILES=/dev/null
export COMPOSE_FILE COMPOSE_PROJECT_NAME COMPOSE_PATH_SEPARATOR COMPOSE_ENV_FILES TASKONAUT_IMAGE
export TASKONAUT_BIND_ADDRESS TASKONAUT_PORT TASKONAUT_STATE_VOLUME
export TASKONAUT_TOOLBOX_ENABLED
if [ "${TASKONAUT_TEMPORAL_DATABASE_PASSWORD+x}" ]; then export TASKONAUT_TEMPORAL_DATABASE_PASSWORD; fi
if [ "${TASKONAUT_DATABASE_PASSWORD+x}" ]; then export TASKONAUT_DATABASE_PASSWORD; fi
if [ "${TASKONAUT_OBJECT_STORAGE_PASSWORD+x}" ]; then export TASKONAUT_OBJECT_STORAGE_PASSWORD; fi
compose() { docker compose --project-directory "$directory" --env-file /dev/null --project-name "$COMPOSE_PROJECT_NAME" "$@"; }
command_in_image() { compose run --rm --no-deps setup "$python" -m taskonaut.deployment "$@"; }

# Setup credentials may come from the exported environment or the private
# configuration file. The password travels only on stdin to a disposable setup
# container, never in a Compose service environment or the persistent state.
if [ -n "${TASKONAUT_ADMIN_LOGIN-}" ]; then
    admin_login=$TASKONAUT_ADMIN_LOGIN
else
    admin_login=$(value TASKONAUT_ADMIN_LOGIN)
fi
if [ -n "${TASKONAUT_ADMIN_PASSWORD-}" ]; then
    bootstrap_password=$TASKONAUT_ADMIN_PASSWORD
else
    bootstrap_password=$(value TASKONAUT_ADMIN_PASSWORD)
fi
unset TASKONAUT_ADMIN_PASSWORD
export TASKONAUT_ADMIN_LOGIN=$admin_login
bootstrap_with_password() {
    printf '%s\n' "$bootstrap_password" | compose run --rm -T setup "$python" -m taskonaut.deployment "$1" --admin-password-stdin
    bootstrap_password=
}

case "$action" in
    initialize)
        [ "$#" -eq 0 ] || { usage; exit 1; }
        if [ -n "$bootstrap_password" ]; then
            bootstrap_with_password initialize
        else
            compose run --rm -T setup </dev/null
        fi
        ;;
    install-first-graph)
        [ "$(value TASKONAUT_INSTALL_TOPOLOGY)" = split ] || fail 'The first graph is installed in a fresh split installation.'
        case "$#" in
            2)
                [ -t 0 ] && [ -t 1 ] || fail 'Use a private terminal, or provide the administrator password with --password-stdin.'
                compose run --rm --no-deps setup "$python" -m taskonaut.deployment install-first-graph --model "$1" --login "$2"
                ;;
            3)
                [ "$3" = --password-stdin ] || { usage; exit 1; }
                compose run --rm --no-deps -T setup "$python" -m taskonaut.deployment install-first-graph --model "$1" --login "$2" --password-stdin
                ;;
            *) usage; exit 1 ;;
        esac
        ;;
    prepare-runner)
        [ "$#" -eq 2 ] || { usage; exit 1; }
        [ -n "$TASKONAUT_RUNNER_IMAGE" ] || fail 'Configure the packaged split runner before preparing its storage.'
        bash "$directory/runner-storage.sh" create "$TASKONAUT_RUNNER_STORAGE_ROOT" "$COMPOSE_PROJECT_NAME" "$1" "$2"
        compose run --rm --no-deps runner-prepare
        ;;
    stop)
        [ "$#" -eq 0 ] || { usage; exit 1; }
        [ "$(value TASKONAUT_INSTALL_TOPOLOGY)" != split ] ||
            fail 'The maintenance stop applies to the standalone installation.'
        compose config --services | grep -qx app || fail 'The standalone application service is not configured.'
        compose stop app
        ;;
    up)
        timeout=600
        if [ "$#" -eq 2 ] && [ "$1" = --timeout ]; then timeout=$2; shift 2; fi
        [ "$#" -eq 0 ] || { usage; exit 1; }
        case "$timeout" in ''|*[!0-9]*) fail 'The startup timeout must be a positive number of seconds.' ;; esac
        timeout=$(awk -v value="$timeout" 'BEGIN {value+=0; if(value<1 || value>86400) exit 1; printf "%.0f",value}') ||
            fail 'The startup timeout must be between 1 and 86400 seconds.'
        if [ -n "$TASKONAUT_RUNNER_IMAGE" ]; then
            [ -d "$TASKONAUT_RUNNER_STORAGE_ROOT" ] || fail 'Run sh taskonaut.sh prepare-runner BYTES_PER_VOLUME INODES_PER_VOLUME first.'
            bash "$directory/runner-storage.sh" recover "$TASKONAUT_RUNNER_STORAGE_ROOT" "$COMPOSE_PROJECT_NAME"
        fi
        # This cannot migrate or rotate keys, and runs before replacing services.
        command_in_image validate
        if [ -n "$bootstrap_password" ]; then
            bootstrap_with_password initialize
        fi
        compose up -d --wait --wait-timeout "$timeout"
        if compose config --services | grep -qx activate; then
            container=$(compose ps --all --quiet activate)
            [ -n "$container" ] || fail 'The activation service was not created.'
            remaining=$timeout
            while [ "$(docker inspect --format '{{.State.Running}}' "$container")" = true ]; do
                [ "$remaining" -gt 0 ] || fail 'Activation is still pending. Inspect: docker compose logs activate'
                sleep 1
                remaining=$((remaining - 1))
            done
            [ "$(docker inspect --format '{{.State.ExitCode}}' "$container")" = 0 ] ||
                fail 'Activation failed. Inspect: docker compose logs activate'
        fi
        command_in_image ready
        printf '%s\n' 'Sign in and run a real file task to verify model and computer access.'
        ;;
    recover-setup)
        [ "$#" -eq 0 ] || { usage; exit 1; }
        if [ -n "$bootstrap_password" ]; then
            bootstrap_with_password recover-setup
        else
            command_in_image recover-setup
        fi
        ;;
    status|validate|check)
        [ "$#" -eq 0 ] || { usage; exit 1; }
        if [ "$action" = status ]; then action=ready; fi
        command_in_image "$action"
        ;;
    reset-administrator-password)
        login=admin
        if [ "$#" -ge 2 ] && [ "$1" = --login ]; then login=$2; shift 2; fi
        if [ "$#" -eq 1 ] && [ "$1" = --password-stdin ]; then
            [ ! -t 0 ] || fail 'Pipe the new password on standard input; --password-stdin does not accept a terminal.'
            compose run --rm --no-deps -T setup "$python" -m taskonaut.deployment reset-administrator-password --login "$login" --password-stdin
        elif [ "$#" -eq 0 ]; then
            [ -t 0 ] && [ -t 1 ] || fail 'Use a private terminal, or provide the administrator password with --password-stdin.'
            command_in_image reset-administrator-password --login "$login"
        else
            usage; exit 1
        fi
        ;;
    pause|resume|maintenance-status)
        [ "$#" -eq 0 ] || { usage; exit 1; }
        if compose config --services | grep -qx app; then
            fail 'Coordinated maintenance commands require the split topology.'
        fi
        if [ "$action" = maintenance-status ]; then action=status; fi
        command_in_image "$action"
        ;;
    upgrade)
        [ "$#" -eq 3 ] || { usage; exit 1; }
        if [ -n "$bootstrap_password" ]; then
            printf '%s\n' "$bootstrap_password" | sh "$directory/upgrade.sh" "$@" --admin-password-stdin
            bootstrap_password=
        else
            sh "$directory/upgrade.sh" "$@"
        fi
        ;;
    *) usage; exit 1 ;;
esac
