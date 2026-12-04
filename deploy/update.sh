#!/usr/bin/env bash
set -euo pipefail
umask 077
cd -- "$(dirname -- "$0")"

registry_image=${REGISTRY_IMAGE:-ghcr.io/huckhuck12/zhidao-radar:main}
export APP_UID=$(id -u) APP_GID=$(id -g)
mkdir -p data
exec 9>.update.lock
flock -n 9 || exit 0

compose=(docker compose --project-name zhidao-radar --file compose.yaml)
export APP_IMAGE=$registry_image
current=$("${compose[@]}" ps --all --quiet radar)
previous=''
if [[ -n "$current" ]]; then
    if [[ $(docker inspect --format '{{.State.Health.Status}}' "$current") == healthy ]]; then
        previous=$(docker inspect --format '{{.Image}}' "$current")
        docker image tag "$previous" zhidao-radar:rollback
    elif docker image inspect zhidao-radar:rollback >/dev/null 2>&1; then
        previous=$(docker image inspect --format '{{.Id}}' zhidao-radar:rollback)
    fi
fi

docker pull "$registry_image"
candidate=$(docker image inspect --format '{{.Id}}' "$registry_image")
if [[ "$candidate" == "$previous" && -n "$current" ]] &&
    [[ $(docker inspect --format '{{.State.Health.Status}}' "$current") == healthy ]]; then
    exit 0
fi

if [[ -f .failed-image && $(<.failed-image) == "$candidate" ]]; then
    echo "Skipping previously failed image $candidate"
    exit 0
fi

docker image tag "$candidate" zhidao-radar:candidate
export APP_IMAGE=zhidao-radar:candidate
if "${compose[@]}" up --detach --pull never --wait --wait-timeout 60; then
    rm -f -- .failed-image
    docker image inspect --format 'Deployed commit {{index .Config.Labels "org.opencontainers.image.revision"}}' "$candidate"
    exit 0
fi

echo "Health check failed for $candidate" >&2
if [[ -n "$previous" ]]; then
    export APP_IMAGE=zhidao-radar:rollback
    "${compose[@]}" up --detach --pull never --wait --wait-timeout 60
    echo "Restored image $previous" >&2
else
    "${compose[@]}" stop radar
fi
printf '%s\n' "$candidate" > .failed-image
exit 1
