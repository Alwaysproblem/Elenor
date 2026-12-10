#!/usr/bin/env bash
# CN-G3 stage gate handler (C054 / W7-02, W7-03, W7-06).
# Invoked directly or via `cn gate --stage G3 --out <dir> [--evidence-index <path>]`.
# Preserves exact gate exit codes: 0=PASS, 1=FAIL, 2=BLOCKED, 3=MISSING_OR_TAMPERED.
set -uo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
H="$(cd "$here/../.." && pwd)"

if command -v conda >/dev/null 2>&1 && ! python3 -c "import xdsl, yaml" >/dev/null 2>&1; then
  exec conda run --no-capture-output -n elenor-validator python \
    "$H/verification/gates/g3_gate.py" "$@"
fi
exec python3 "$H/verification/gates/g3_gate.py" "$@"
