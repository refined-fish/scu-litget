#!/usr/bin/env bash
set -euo pipefail

KEEP_CONFIG=0
PURGE=0
YES=0
for arg in "$@"; do
  case "$arg" in
    --keep-config) KEEP_CONFIG=1 ;;
    --purge) PURGE=1 ;;
    --yes) YES=1 ;;
    *)
      echo "Unknown option: $arg" >&2
      echo "Usage: uninstall.sh [--keep-config]" >&2
      exit 1
      ;;
  esac
done

if ! command -v uv >/dev/null 2>&1; then
  echo "[scu-litget] uv is not installed; cannot remove the uv tool environment." >&2
  exit 1
fi

CLI_BIN="$(command -v scu-litget || true)"
if [ -z "$CLI_BIN" ] && [ -x "$HOME/.local/bin/scu-litget" ]; then
  CLI_BIN="$HOME/.local/bin/scu-litget"
fi

if [ -n "$CLI_BIN" ]; then
  ARGS=(uninstall)
  if [ "$KEEP_CONFIG" -eq 1 ]; then ARGS+=(--keep-config); fi
  if [ "$PURGE" -eq 1 ]; then ARGS+=(--purge); fi
  if [ "$YES" -eq 1 ]; then ARGS+=(--yes); fi
  "$CLI_BIN" "${ARGS[@]}"
else
  echo "[scu-litget] scu-litget not found; skipping Skill/cache/credential cleanup." >&2
fi

uv tool uninstall scu-lit >/dev/null 2>&1 || true
uv tool uninstall scu-litget || true

echo "Uninstall complete. Removed scu-litget program, private caches, and credentials (system Chrome/Edge, uv, Playwright shared cache, and workspace files were not touched)."
