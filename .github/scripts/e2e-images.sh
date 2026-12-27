#!/usr/bin/env bash
set -euo pipefail

bundle="$RUNNER_TEMP/cloudrun-image"
infrastructure=(postgres:14-alpine registry:2)
images=(hummingbot-cloudrun:local "${infrastructure[@]}")

pull_image() {
    local image=$1 delay
    for delay in 5 15; do
        if timeout --kill-after=10s 3m docker pull "$image"; then
            return 0
        fi
        echo "::warning::Docker pull failed for $image. Retrying in ${delay}s." >&2
        sleep "$delay"
    done
    timeout --kill-after=10s 3m docker pull "$image"
}

case "$1" in
    archive)
        for image in "${infrastructure[@]}"; do
            pull_image "$image"
        done
        mkdir -p "$bundle"
        docker image inspect --format '{{.Id}}' "${images[@]}" > "$bundle/image-ids"
        docker save "${images[@]}" | gzip -1 > "$bundle/image.tar.gz"
        cp build/cloudrun-image.json "$bundle/"
        ;;
    restore)
        docker load --input "$bundle/image.tar.gz"
        docker image inspect --format '{{.Id}}' "${images[@]}" | diff -u "$bundle/image-ids" -
        mkdir -p build
        cp "$bundle/cloudrun-image.json" build/
        # The upgrade scenario needs the original registry manifest digest.
        if [[ -n "${CLOUDRUN_PREVIOUS_IMAGE:-}" ]]; then
            pull_image "$CLOUDRUN_PREVIOUS_IMAGE"
        fi
        ;;
    *) exit 2 ;;
esac
