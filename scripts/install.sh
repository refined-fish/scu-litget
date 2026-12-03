#!/usr/bin/env bash
set -euo pipefail

SETUP_ARGS=("setup")
for arg in "$@"; do
  case "$arg" in
    --login|--claude|--codex)
      SETUP_ARGS+=("$arg")
      ;;
    *)
      echo "Unknown option: $arg" >&2
      echo "Usage: install.sh [--login] [--claude] [--codex]" >&2
      exit 1
      ;;
  esac
done

if ! command -v uv >/dev/null 2>&1; then
  echo "[scu-lit] uv is not installed. Install uv first:" >&2
  echo "  curl -LsSf https://astral.sh/uv/install.sh | sh" >&2
  exit 1
fi

echo "[1/4] Installing scu-lit (litget CLI) globally..."
uv tool install --python 3.12 --force "git+https://github.com/refined-fish/scu-lit.git"

echo "[2/4] Installing companion paper-search CLI..."
uv tool install --python 3.12 paper-search-mcp

echo "[3/4] Updating shell PATH..."
uv tool update-shell >/dev/null 2>&1 || true

LITGET_BIN="$(command -v litget || true)"
if [ -z "$LITGET_BIN" ] && [ -x "$HOME/.local/bin/litget" ]; then
  LITGET_BIN="$HOME/.local/bin/litget"
fi

if [ -z "$LITGET_BIN" ]; then
  echo "[scu-lit] Installed, please reopen your shell and run: litget setup"
  exit 0
fi

echo "[4/4] Installing global Agent skill & running doctor..."
"$LITGET_BIN" "${SETUP_ARGS[@]}"

echo ""
echo "Installation complete!"
