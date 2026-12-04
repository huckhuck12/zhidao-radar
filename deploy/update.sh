#!/usr/bin/env bash
set -euo pipefail
umask 077
cd -- "$(dirname -- "$0")"

releases_url=https://github.com/huckhuck12/zhidao-radar/releases
export APP_UID=$(id -u) APP_GID=$(id -g)
mkdir -p data
exec 9>.update.lock
flock -n 9 || exit 0

compose=(docker compose --project-name zhidao-radar --file compose.yaml)
export APP_IMAGE=zhidao-radar:candidate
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

release_url=$(curl -fsSLI --connect-timeout 10 --max-time 30 \
    --output /dev/null --write-out '%{url_effective}' "$releases_url/latest")
if [[ "$release_url" != "$releases_url/tag/"* || ! ${release_url##*/} =~ ^radar-([0-9a-f]{40})$ ]]; then
    echo "Unexpected release URL: $release_url" >&2
    exit 1
fi
revision=${BASH_REMATCH[1]}
image=zhidao-radar:$revision
if ! docker image inspect "$image" >/dev/null 2>&1; then
    curl -fsSL --connect-timeout 10 --max-time 300 \
        "$releases_url/download/radar-$revision/zhidao-radar-linux-amd64.tar.gz" | docker load
fi
if [[ $(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$image") != "$revision" ]]; then
    echo "Image revision does not match release $revision" >&2
    exit 1
fi
candidate=$(docker image inspect --format '{{.Id}}' "$image")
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
