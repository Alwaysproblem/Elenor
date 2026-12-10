#!/usr/bin/env bash
set -uo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
H="$(cd "$here/../.." && pwd)"
ROOT="$(cd "$H/../.." && pwd)"
MANIFEST=""
OUT="${OUT:-out/coral_nexus/C007/verify}"
while [ $# -gt 0 ]; do
  case "$1" in
    --manifest) MANIFEST="$2"; shift 2 ;;
    --out) OUT="$2"; shift 2 ;;
    *) echo "error: verify: unknown argument $1" >&2; exit 2 ;;
  esac
done
[ -n "$MANIFEST" ] || { echo "error: verify requires --manifest" >&2; exit 2; }
if [ -f "$ROOT/$MANIFEST" ]; then MANIFEST_ABS="$ROOT/$MANIFEST"; else MANIFEST_ABS="$MANIFEST"; fi
mkdir -p "$OUT"
if command -v conda >/dev/null 2>&1 && ! python3 -c "import xdsl" >/dev/null 2>&1; then
  exec conda run --no-capture-output -n elenor-validator python "$H/verification/checkers/c4_numeric.py" --manifest "$MANIFEST_ABS" --out "$OUT"
fi
exec python3 "$H/verification/checkers/c4_numeric.py" --manifest "$MANIFEST_ABS" --out "$OUT"
