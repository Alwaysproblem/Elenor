#!/usr/bin/env bash
# Use elenor-validator, Lean/Lake 4.29, Yosys 0.50 and the prebuilt LeanHardware libraries.
# The accepted result is ONLY the shared writeback component, never the whole C2 tile.
set -euo pipefail
if [[ $# != 3 ]]; then echo "usage: bash $0 <C053-build> <empty-output> <LeanHardware>" >&2; exit 2; fi
here=$(cd "$(dirname "$0")" && pwd)
build=$(realpath "$1"); out=$(realpath -m "$2"); framework=$(realpath "$3")
mkdir -p "$out"
[[ -z $(ls -A "$out") ]] || { echo 'refusing nonempty output' >&2; exit 2; }
source "$framework/env.sh"
python "$here/prepare.py" "$build" "$out" "$framework"
ws="$out/writeback"
python -m v2lean.import_refinement "$ws/candidate.v" Arbiter6_OwnedRegfileWriteDataIO "$out/import" \
  --kind symbolic --framework-root "$framework" --no-build
cp "$out/import/Imported.lean" "$ws/Imported.lean"
cp "$out/import/report.json" "$ws/import-report.json"
python - "$ws" <<'PY'
import json, sys
from pathlib import Path
from refinement_contract import write_contract
ws = Path(sys.argv[1])
write_contract(ws, 'T05-writeback', json.loads((ws/'import-report.json').read_text()))
PY
# Lake creates its dependency manifest on first use. Freeze it before the checker's source-only copy.
(cd "$ws" && lake update)
python - "$out" <<'PY'
import json, sys
from pathlib import Path
from refinement_checks import check, sha
out = Path(sys.argv[1]); ws = out/'writeback'; p = json.loads((out/'provenance.json').read_text())
r = check(ws,out/'cold-check',cold=True)
if not r['ok']:
    raise SystemExit(r.get('tail','cold check rejected'))
imp = json.loads((ws/'import-report.json').read_text())
if (sha(ws/'FrozenSpec.lean') != p['spec_sha256'] or
    sha(ws/'candidate.v') != p['module_sha256'] or p['module_sha256'] != imp['source_sha256'] or
    r['final_impl_sha256'] != imp['implementation_sha256']):
    raise SystemExit('provenance mismatch: refusing certificate')
print('PROVED: Arbiter6_OwnedRegfileWriteDataIO; no end-to-end T-05 claim')
PY
