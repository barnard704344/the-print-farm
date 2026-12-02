#!/usr/bin/env sh
set -eu

if [ "$#" -gt 0 ]; then
  exec "$@"
fi

CONFIG_PATH="${FARM_CONFIG:-/app/config/config.yaml}"

if [ ! -f "$CONFIG_PATH" ]; then
  mkdir -p "$(dirname "$CONFIG_PATH")"
  cp /app/config.example.yaml "$CONFIG_PATH"
  chmod 600 "$CONFIG_PATH"
  echo "Created default config at $CONFIG_PATH. Configure an admin with python /app/init-config.py as documented before using the dashboard."
fi

exec python -m src.main -c "$CONFIG_PATH"
