#!/usr/bin/env bash
set -euo pipefail

PURGE=0
YES=0
for arg in "$@"; do
  case "$arg" in
    --purge) PURGE=1 ;;
    --yes) YES=1 ;;
    *)
      echo "Unknown option: $arg" >&2
      echo "Usage: uninstall.sh [--purge] [--yes]" >&2
      exit 1
      ;;
  esac
done

if ! command -v uv >/dev/null 2>&1; then
  echo "[scu-lit] uv is not installed; cannot remove the uv tool environment." >&2
  exit 1
fi

LITGET_BIN="$(command -v litget || true)"
if [ -z "$LITGET_BIN" ] && [ -x "$HOME/.local/bin/litget" ]; then
  LITGET_BIN="$HOME/.local/bin/litget"
fi

if [ -n "$LITGET_BIN" ]; then
  ARGS=(uninstall)
  if [ "$PURGE" -eq 1 ]; then ARGS+=(--purge); fi
  if [ "$YES" -eq 1 ]; then ARGS+=(--yes); fi
  "$LITGET_BIN" "${ARGS[@]}"
else
  echo "[scu-lit] litget not found; skipping Skill/cache cleanup." >&2
fi

uv tool uninstall scu-lit || true

echo "Uninstall complete. System Chrome/Edge, uv, Playwright shared cache and workspace files were not removed."
if [ "$PURGE" -eq 0 ]; then
  echo "Config/credentials/session are kept by default; use --purge to remove them."
fi
