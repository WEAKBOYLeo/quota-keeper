#!/usr/bin/env bash
set -euo pipefail

BIN_PATH="$(command -v quota-keeper || true)"
if [[ -z "$BIN_PATH" && -x "$HOME/.local/bin/quota-keeper" ]]; then
  BIN_PATH="$HOME/.local/bin/quota-keeper"
fi

if [[ -n "$BIN_PATH" ]]; then
  "$BIN_PATH" schedule uninstall || true
fi

if command -v uv >/dev/null 2>&1; then
  uv tool uninstall quota-keeper >/dev/null 2>&1 || true
fi

if command -v pipx >/dev/null 2>&1; then
  pipx uninstall quota-keeper >/dev/null 2>&1 || true
fi

if command -v python3 >/dev/null 2>&1; then
  python3 -m pip uninstall -y quota-keeper >/dev/null 2>&1 || true
fi

echo "quota-keeper scheduler and CLI removed."
echo "User config (~/.config/quota-keeper) and state (~/.local/state/quota-keeper) were preserved."
