#!/usr/bin/env bash
set -euo pipefail

SETUP_ARGS=("setup")
BROWSER_MODE="install"
SKIP_INIT=0
LOCAL=0
for arg in "$@"; do
  case "$arg" in
    --login|--claude|--codex)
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
      echo "Usage: install.sh [--login] [--claude] [--codex] [--skip-init] [--local] [--browser=install|skip]" >&2
      exit 1
      ;;
  esac
done
SETUP_ARGS+=("--browser" "$BROWSER_MODE")
if [ "$SKIP_INIT" -eq 1 ]; then SETUP_ARGS+=("--no-init"); fi

if ! command -v uv >/dev/null 2>&1; then
  echo "[scu-lit] uv is not installed; installing uv..."
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$PATH"
fi
if ! command -v uv >/dev/null 2>&1; then
  echo "[scu-lit] uv installation failed; install uv manually and retry." >&2
  exit 1
fi

if [ "$LOCAL" -eq 1 ]; then
  REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
  INSTALL_ARGS=(--python 3.12 --force --editable "$REPO_ROOT")
else
  INSTALL_ARGS=(--python 3.12 --force "git+https://github.com/refined-fish/scu-lit.git")
fi

echo "[1/4] Installing scu-lit (Playwright 1.62 / CloakBrowser 0.6.5 / OCR)..."
uv tool install "${INSTALL_ARGS[@]}"

echo "[2/4] Updating shell PATH..."
uv tool update-shell >/dev/null 2>&1 || true

LITGET_BIN="$(command -v litget || true)"
if [ -z "$LITGET_BIN" ] && [ -x "$HOME/.local/bin/litget" ]; then
  LITGET_BIN="$HOME/.local/bin/litget"
fi
if [ -z "$LITGET_BIN" ]; then
  echo "[scu-lit] Installed, but litget is not on PATH. Reopen the shell and run: litget setup" >&2
  exit 1
fi

echo "[3/4] Installing Skill, CloakBrowser kernel & onboarding..."
if [ -r /dev/tty ] && { : < /dev/tty; } 2>/dev/null; then
  "$LITGET_BIN" "${SETUP_ARGS[@]}" < /dev/tty
else
  "$LITGET_BIN" "${SETUP_ARGS[@]}"
fi

echo "[4/4] Running doctor..."
"$LITGET_BIN" doctor --compact

echo ""
echo "Installation complete! Credentials live in the user config file; a skipped onboarding asks again next start."
