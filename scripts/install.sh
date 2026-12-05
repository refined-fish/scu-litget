#!/usr/bin/env bash
set -euo pipefail

SETUP_ARGS=("setup")
BROWSER_MODE="install"
SKIP_INIT=0
LOCAL=0
for arg in "$@"; do
  case "$arg" in
    --login)
      SETUP_ARGS+=("$arg")
      ;;
    --browser=install|--browser=skip)
      BROWSER_MODE="${arg#--browser=}"
      ;;
    --skip-init)
      SKIP_INIT=1
      ;;
    --local)
      LOCAL=1
      ;;
    *)
      echo "Unknown option: $arg" >&2
      echo "Usage: install.sh [--login] [--skip-init] [--local] [--browser=install|skip]" >&2
      exit 1
      ;;
  esac
done
SETUP_ARGS+=("--browser" "$BROWSER_MODE")
if [ "$SKIP_INIT" -eq 1 ]; then SETUP_ARGS+=("--no-init"); fi

if ! command -v uv >/dev/null 2>&1; then
  echo "[scu-litget] uv is not installed; installing uv..."
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$PATH"
fi
if ! command -v uv >/dev/null 2>&1; then
  echo "[scu-litget] uv installation failed; install uv manually and retry." >&2
  exit 1
fi

uv tool uninstall scu-lit >/dev/null 2>&1 || true

if [ "$LOCAL" -eq 1 ]; then
  REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
  INSTALL_ARGS=(--python 3.12 --force --editable "$REPO_ROOT")
else
  INSTALL_ARGS=(--python 3.12 --force "git+https://github.com/refined-fish/scu-lit.git")
fi

echo "[1/4] Installing scu-litget (Playwright 1.62 / CloakBrowser 0.6.5 / OCR)..."
uv tool install "${INSTALL_ARGS[@]}"

echo "[2/4] Updating shell PATH..."
uv tool update-shell >/dev/null 2>&1 || true

CLI_BIN="$(command -v scu-litget || true)"
if [ -z "$CLI_BIN" ] && [ -x "$HOME/.local/bin/scu-litget" ]; then
  CLI_BIN="$HOME/.local/bin/scu-litget"
fi
if [ -z "$CLI_BIN" ]; then
  echo "[scu-litget] Installed, but scu-litget is not on PATH. Reopen the shell and run: scu-litget setup" >&2
  exit 1
fi

echo "[3/4] Installing Skill, CloakBrowser kernel & onboarding..."
if [ -r /dev/tty ] && { : < /dev/tty; } 2>/dev/null; then
  "$CLI_BIN" "${SETUP_ARGS[@]}" < /dev/tty
else
  "$CLI_BIN" "${SETUP_ARGS[@]}"
fi

echo "[4/4] Running doctor..."
"$CLI_BIN" doctor --compact

echo ""
echo "Installation complete! Credentials live in the user config file; a skipped onboarding asks again next start."
