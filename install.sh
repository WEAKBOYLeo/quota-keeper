#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WITH_SCHEDULE=false
USE_EDITABLE=false

usage() {
  cat <<'EOF'
Usage: ./install.sh [options]

Options:
  --schedule    Also install and enable the background 5-minute timer
  --editable    Install in editable mode (uv/pipx/pip, useful for local dev)
  -h, --help    Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --schedule)
      WITH_SCHEDULE=true
      shift
      ;;
    --editable)
      USE_EDITABLE=true
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

install_package() {
  local target="$SCRIPT_DIR"
  if command -v uv >/dev/null 2>&1; then
    echo "Installing quota-keeper with uv tool..."
    if [[ "$USE_EDITABLE" == "true" ]]; then
      uv tool install --force --editable "$target"
    else
      uv tool install --force "$target"
    fi
    return 0
  fi

  if command -v pipx >/dev/null 2>&1; then
    echo "Installing quota-keeper with pipx..."
    if [[ "$USE_EDITABLE" == "true" ]]; then
      pipx install --force --editable "$target"
    else
      pipx install --force "$target"
    fi
    return 0
  fi

  if command -v python3 >/dev/null 2>&1; then
    echo "Installing quota-keeper with python3 -m pip --user..."
    if [[ "$USE_EDITABLE" == "true" ]]; then
      python3 -m pip install --user --break-system-packages -e "$target"
    else
      python3 -m pip install --user --break-system-packages "$target"
    fi
    return 0
  fi

  echo "Error: Python 3.11+ (with uv, pipx, or pip) is required." >&2
  exit 1
}

install_package

BIN_PATH="$(command -v quota-keeper || true)"
if [[ -z "$BIN_PATH" && -x "$HOME/.local/bin/quota-keeper" ]]; then
  BIN_PATH="$HOME/.local/bin/quota-keeper"
fi

if [[ -z "$BIN_PATH" ]]; then
  echo "Warning: quota-keeper was installed, but is not on your current PATH."
  echo "Ensure ~/.local/bin is in PATH."
  exit 0
fi

echo "Installed: $BIN_PATH"
"$BIN_PATH" --version

if [[ "$WITH_SCHEDULE" == "true" ]]; then
  "$BIN_PATH" schedule install
fi

echo ""
echo "Next steps:"
echo "  1. Run 'quota-keeper init' if you don't have a config yet."
echo "     For a single provider, add '--provider codex' or '--provider antigravity'."
echo "  2. Run 'quota-keeper config' to see the config path and warm-up settings."
echo "  3. Run 'quota-keeper status' to check quotas or 'quota-keeper check --dry-run' to preview warm-ups."
echo "     By default, quota checks run in strict mode and send no warm-up requests."
if [[ "$WITH_SCHEDULE" == "false" ]]; then
  echo "  4. Run 'quota-keeper schedule install' to enable the background timer."
fi
