#!/usr/bin/env bash
set -euo pipefail

UV_BIN=""
PIPX_BIN=""

if command -v uv >/dev/null 2>&1; then
  UV_TOOLS="$(uv tool list)"
  if [[ "$UV_TOOLS" =~ (^|$'\n')quota-keeper[[:blank:]] ]]; then
    UV_BIN="$(uv tool dir --bin)/quota-keeper"
  fi
fi

if command -v pipx >/dev/null 2>&1; then
  PIPX_TOOLS="$(pipx list --short)"
  if [[ "$PIPX_TOOLS" =~ (^|$'\n')(package[[:blank:]])?quota-keeper[[:blank:]] ]]; then
    PIPX_BIN="$(pipx environment --value PIPX_BIN_DIR)/quota-keeper"
  fi
fi

BIN_PATH="${UV_BIN:-$PIPX_BIN}"
if [[ -z "$BIN_PATH" ]]; then
  echo "No uv or pipx installation found. For other installations, use the original installer."
  exit 0
fi
if [[ ! -x "$BIN_PATH" ]]; then
  echo "Could not run $BIN_PATH to remove the background schedule." >&2
  exit 1
fi

"$BIN_PATH" schedule uninstall
if [[ -n "$UV_BIN" ]]; then
  uv tool uninstall quota-keeper
fi
if [[ -n "$PIPX_BIN" ]]; then
  pipx uninstall quota-keeper
fi

echo "Configuration and history were preserved. Remove any manually added cron entry separately."
