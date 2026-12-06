#!/usr/bin/env bash
set -euo pipefail

BROWSER_MODE="install"
SKIP_INIT=0
LOCAL=0

for arg in "$@"; do
  case "$arg" in
    --browser=install|--browser=skip|--browser=none)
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
      echo "Usage: install.sh [--skip-init] [--local] [--browser=install|skip|none]" >&2
      exit 1
      ;;
  esac
done

ROOT_DIR="${SCU_LITGET_HOME:-$HOME/.scu-litget}"
BIN_DIR="$ROOT_DIR/bin"
TARGET_BIN="$BIN_DIR/scu-litget"
mkdir -p "$BIN_DIR"
chmod 700 "$ROOT_DIR" 2>/dev/null || true

if [ "$LOCAL" -eq 1 ]; then
  REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
  echo "[1/3] Building scu-litget release binary from local checkout..." >&2
  (cd "$REPO_ROOT" && cargo build --release)
  cp -f "$REPO_ROOT/target/release/scu-litget" "$TARGET_BIN"
  chmod 755 "$TARGET_BIN"
else
  ARCH="$(uname -m)"
  case "$ARCH" in
    x86_64|amd64) ASSET="scu-litget-x86_64-unknown-linux-gnu" ;;
    aarch64|arm64) ASSET="scu-litget-aarch64-unknown-linux-gnu" ;;
    *)
      echo "[scu-litget] Unsupported Linux architecture: $ARCH" >&2
      exit 1
      ;;
  esac
  URL="https://github.com/refined-fish/scu-litget/releases/latest/download/$ASSET"
  echo "[1/3] Downloading scu-litget binary..." >&2
  TMP_BIN="$BIN_DIR/scu-litget.tmp.$$"
  curl -fLsS "$URL" -o "$TMP_BIN"
  chmod 755 "$TMP_BIN"
  mv -f "$TMP_BIN" "$TARGET_BIN"
fi

export PATH="$BIN_DIR:$PATH"
echo "[2/3] Registering PATH, Skill, private runtime, and running first-time init..." >&2

INIT_ARGS=("init" "--install-self" "--browser" "$BROWSER_MODE")
if [ "$SKIP_INIT" -eq 1 ]; then
  INIT_ARGS+=("--skip")
  "$TARGET_BIN" "${INIT_ARGS[@]}"
elif [ -r /dev/tty ] && { : < /dev/tty; } 2>/dev/null; then
  "$TARGET_BIN" "${INIT_ARGS[@]}" < /dev/tty
else
  INIT_ARGS+=("--skip")
  "$TARGET_BIN" "${INIT_ARGS[@]}"
fi

echo "[3/3] Installed into $ROOT_DIR. Run 'scu-litget upgrade' to update or 'scu-litget uninstall' to remove." >&2
