#!/bin/sh
# Studio entrypoint: initialise the data volume once (non-interactive jiuwenswarm-init: adds missing files,
# keeps existing ones), then run the command (default: jiuwenswarm-start, gateway + agent server + web).
set -eu
data="${JIUWENSWARM_DATA_DIR:-$HOME/.jiuwenswarm}"
if [ ! -f "$data/config/config.yaml" ]; then
  jiuwenswarm-init < /dev/null
fi
exec "$@"
