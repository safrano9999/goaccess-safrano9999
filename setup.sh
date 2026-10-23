#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$(readlink -f -- "$0")")"
umask 077
sot=../SCRIPTS/safrano9999/config/config.sh
if [[ -f "$sot" && ! config.sh -ef "$sot" ]]; then ln -f -- "$sot" config.sh; fi
export CONFIG_CONTAINER_IMAGE=ghcr.io/safrano9999/goaccess-safrano9999:latest
./config.sh "$@"
printf '\nGoAccess is configured. No images have been built or pulled.\n'
printf 'Bare metal: install GoAccess and requirements.txt, then run python3 goaccess.py serve.\n'
printf 'Pull Cloudflare logs: python3 goaccess.py pull\n'
printf 'Container: podman exec goaccess-safrano9999 goaccess-pull\n'
