#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WITH_SCHEDULE=false
USE_EDITABLE=false

usage() {
  cat <<'EOF'
Usage: ./install.sh [options]

Options:
  --schedule    Also install the background timer using the current configuration
  --editable    Install in editable mode for local development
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

if command -v uv >/dev/null 2>&1; then
  echo "Installing quota-keeper with uv..."
  if [[ "$USE_EDITABLE" == "true" ]]; then
    uv tool install --reinstall --editable "$SCRIPT_DIR"
  else
    uv tool install --reinstall "$SCRIPT_DIR"
  fi
  BIN_DIR="$(uv tool dir --bin)"
  PATH_SETUP="uv tool update-shell"
elif command -v pipx >/dev/null 2>&1; then
  echo "Installing quota-keeper with pipx..."
  if [[ "$USE_EDITABLE" == "true" ]]; then
    pipx install --force --editable "$SCRIPT_DIR"
  else
    pipx install --force "$SCRIPT_DIR"
  fi
  BIN_DIR="$(pipx environment --value PIPX_BIN_DIR)"
  PATH_SETUP="pipx ensurepath"
else
  echo "Install uv or pipx and use Python 3.11 or newer, then rerun ./install.sh." >&2
  exit 1
fi

BIN_PATH="$BIN_DIR/quota-keeper"
if [[ ! -x "$BIN_PATH" ]]; then
  echo "Could not find the installed command at $BIN_PATH." >&2
  exit 1
fi

echo "Installed: $BIN_PATH"
"$BIN_PATH" --version

if [[ "$(command -v quota-keeper || true)" != "$BIN_PATH" ]]; then
  echo "For shell access, run '$PATH_SETUP' and open a new terminal, or use '$BIN_PATH'."
fi

if [[ "$WITH_SCHEDULE" == "true" ]]; then
  PATH="$BIN_DIR:$PATH" "$BIN_PATH" schedule install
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
