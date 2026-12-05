#!/usr/bin/env bash
set -euo pipefail

SETUP_ARGS=("setup" "--browser" "install")
LOCAL=0
for arg in "$@"; do
  case "$arg" in
    --login)
      SETUP_ARGS+=("--login")
      ;;
    --skip-init)
      SETUP_ARGS+=("--no-init")
      ;;
    --local)
      LOCAL=1
      ;;
    *)
      echo "Unknown option: $arg" >&2
      echo "Usage: update.sh [--login] [--skip-init] [--local]" >&2
      exit 1
      ;;
  esac
done

if ! command -v uv >/dev/null 2>&1; then
  echo "[scu-litget] uv is not installed." >&2
  exit 1
fi

uv tool uninstall scu-lit >/dev/null 2>&1 || true

if [ "$LOCAL" -eq 1 ]; then
  REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
  INSTALL_ARGS=(--python 3.12 --force --editable "$REPO_ROOT")
else
  INSTALL_ARGS=(--python 3.12 --force "git+https://github.com/refined-fish/scu-lit.git")
fi

echo "[1/3] Updating scu-litget (rebuild env, remove unused old deps)..."
uv tool install "${INSTALL_ARGS[@]}"

echo "[2/3] Updating shell PATH..."
uv tool update-shell >/dev/null 2>&1 || true

CLI_BIN="$(command -v scu-litget || true)"
if [ -z "$CLI_BIN" ] && [ -x "$HOME/.local/bin/scu-litget" ]; then
  CLI_BIN="$HOME/.local/bin/scu-litget"
fi
if [ -z "$CLI_BIN" ]; then
  echo "[scu-litget] Updated, but scu-litget is not on PATH. Reopen the shell and run scu-litget doctor." >&2
  exit 1
fi

echo "[3/3] Refreshing Skill/CloakBrowser kernel and onboarding..."
if [ -r /dev/tty ] && { : < /dev/tty; } 2>/dev/null; then
  "$CLI_BIN" "${SETUP_ARGS[@]}" < /dev/tty
else
  "$CLI_BIN" "${SETUP_ARGS[@]}"
fi

echo ""
echo "Update complete; unused old Python dependencies were removed by the environment rebuild."
