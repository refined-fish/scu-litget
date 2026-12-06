#!/usr/bin/env bash
set -euo pipefail

CHECK_ONLY=0
if [ "${1:-}" = "--check-only" ]; then
  CHECK_ONLY=1
fi

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

grep -q "PRINCIPLES.local" .gitignore || { echo "Governance violation: .gitignore missing PRINCIPLES.local exclusion" >&2; exit 1; }
grep -q "PRINCIPLES.local" Cargo.toml || { echo "Governance violation: Cargo.toml missing PRINCIPLES.local exclusion" >&2; exit 1; }

if command -v git >/dev/null 2>&1 && [ -d .git ]; then
  if git ls-files | grep -Eq '(\.local\.|PRINCIPLES\.local)'; then
    echo "Governance violation: *.local.* file tracked in git index!" >&2
    exit 1
  fi
fi

if [ "$CHECK_ONLY" -eq 1 ]; then
  echo "[package-check] Local governance exclusion checks passed."
  exit 0
fi

cargo build --release
mkdir -p dist
ARCH="$(uname -m)"
OUT_BIN="dist/scu-litget-${ARCH}-unknown-linux-gnu"
cp -f target/release/scu-litget "$OUT_BIN"

if grep -aq "HUMAN-AUTHORIZED-ONLY" "$OUT_BIN"; then
  rm -f "$OUT_BIN"
  echo "Governance violation: release binary embedded PRINCIPLES.local.md content!" >&2
  exit 1
fi

echo "[build-release] Clean single binary packaged at: $OUT_BIN"
