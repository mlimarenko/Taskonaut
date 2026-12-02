#!/bin/sh
set -eu

candidate=${1:?Usage: sh upgrade.sh registry/image@sha256:digest}
case "$candidate" in
    *@sha256:*) ;;
    *) echo "Select an immutable image digest." >&2; exit 1 ;;
esac

docker pull "$candidate"
revision=$(docker run --rm --entrypoint /bin/cat "$candidate" /app/build-revision)
if docker compose config --services | grep -qx app; then
    topology=standalone
    source_revision=$(docker compose exec -T app /bin/cat /app/build-revision)
    docker compose stop proxy app
    TASKONAUT_IMAGE="$candidate" docker compose run --rm --no-deps setup \
        /app/.venv/bin/python -m taskonaut.deployment standalone-upgrade --source-revision "$source_revision"
else
    topology=split
    docker compose run --rm --no-deps setup /app/.venv/bin/python -m taskonaut.deployment \
        begin-upgrade --revision "$revision"
    docker compose stop proxy api worker broker coordinator
    TASKONAUT_IMAGE="$candidate" docker compose run --rm --no-deps setup \
        /app/.venv/bin/python -m taskonaut.deployment apply-upgrade
fi

umask 077
awk -v image="$candidate" '
    /^TASKONAUT_IMAGE=/ { print "TASKONAUT_IMAGE=" image; found=1; next }
    { print }
    END { if (!found) print "TASKONAUT_IMAGE=" image }
' .env > .env.next
mv .env.next .env

if [ "$topology" = split ]; then
    TASKONAUT_IMAGE="$candidate" docker compose up -d --no-deps --wait coordinator
    TASKONAUT_IMAGE="$candidate" docker compose up -d --no-deps --wait broker api
    TASKONAUT_IMAGE="$candidate" docker compose up -d --no-deps --wait worker
    TASKONAUT_IMAGE="$candidate" docker compose up -d --no-deps --wait proxy
    TASKONAUT_IMAGE="$candidate" docker compose run --rm --no-deps setup \
        /app/.venv/bin/python -m taskonaut.deployment resume
else
    TASKONAUT_IMAGE="$candidate" docker compose up -d --wait app
    TASKONAUT_IMAGE="$candidate" docker compose up -d --no-deps proxy
fi
