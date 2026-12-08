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
docker_root=$(docker info --format '{{.DockerRootDir}}')

require_free_space() {
    local directory=$1 minimum=$2 operation=$3 available
    if ! available=$(df --block-size=1 --output=avail -- "$directory" | tail -n 1) ||
        [[ ! "$available" =~ ^[[:space:]]*[0-9]+$ ]]; then
        echo "Cannot check free disk space on $directory before $operation" >&2
        return 1
    fi
    if (( available < minimum )); then
        echo "Insufficient disk space on $directory for $operation: $((available / 1024**2)) MiB available, $((minimum / 1024**2)) MiB required" >&2
        return 1
    fi
}

clean_old_releases() {
    local active=$1 rollback='' releases tag id containers
    rollback=$(docker image inspect --format '{{.Id}}' zhidao-radar:rollback 2>/dev/null) || rollback=''
    if ! releases=$(docker image ls --format '{{.Tag}}' zhidao-radar); then
        echo "Could not list old zhidao-radar images" >&2
        return
    fi
    while IFS= read -r tag; do
        [[ "$tag" =~ ^[0-9a-f]{40}$ ]] || continue
        id=$(docker image inspect --format '{{.Id}}' "zhidao-radar:$tag") || continue
        [[ "$id" != "$active" && "$id" != "$rollback" ]] || continue
        containers=$(docker ps --all --quiet --filter "ancestor=$id") || continue
        [[ -z "$containers" ]] || continue
        if ! docker image rm "zhidao-radar:$tag"; then
            echo "Could not remove old release zhidao-radar:$tag" >&2
        fi
    done <<< "$releases"
}

current=$("${compose[@]}" ps --all --quiet radar)
previous=''
current_healthy=false
if [[ -n "$current" ]]; then
    if [[ $(docker inspect --format '{{.State.Health.Status}}' "$current") == healthy ]]; then
        current_healthy=true
        previous=$(docker inspect --format '{{.Image}}' "$current")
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
    require_free_space "$docker_root" "$((5 * 1024**3))" "loading a release image"
    curl -fsSL --connect-timeout 10 --max-time 300 \
        "$releases_url/download/radar-$revision/zhidao-radar-linux-amd64.tar.gz" | docker load
fi
if [[ $(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$image") != "$revision" ]]; then
    echo "Image revision does not match release $revision" >&2
    exit 1
fi
candidate=$(docker image inspect --format '{{.Id}}' "$image")
if [[ "$candidate" == "$previous" ]] && "$current_healthy"; then
    clean_old_releases "$candidate"
    exit 0
fi

if [[ -f .failed-image && $(<.failed-image) == "$candidate" ]]; then
    echo "Skipping previously failed image $candidate"
    exit 0
fi

require_free_space "$docker_root" "$((512 * 1024**2))" "starting the release container"
require_free_space "$PWD/data" "$((512 * 1024**2))" "starting the release container"
if "$current_healthy"; then
    docker image tag "$previous" zhidao-radar:rollback
fi
docker image tag "$candidate" zhidao-radar:candidate
export APP_IMAGE=zhidao-radar:candidate
if "${compose[@]}" up --detach --pull never --wait --wait-timeout 60; then
    rm -f -- .failed-image
    docker image inspect --format 'Deployed commit {{index .Config.Labels "org.opencontainers.image.revision"}}' "$candidate"
    clean_old_releases "$candidate"
    exit 0
fi

echo "Health check failed for $candidate" >&2
if ! printf '%s\n' "$candidate" > .failed-image; then
    echo "Could not record failed image $candidate" >&2
fi
if [[ -n "$previous" ]]; then
    export APP_IMAGE=zhidao-radar:rollback
    "${compose[@]}" up --detach --pull never --wait --wait-timeout 60
    echo "Restored image $previous" >&2
else
    "${compose[@]}" stop radar
fi
exit 1
