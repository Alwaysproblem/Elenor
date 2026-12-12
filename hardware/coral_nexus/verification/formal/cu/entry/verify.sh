#!/usr/bin/env bash
# After activating elenor-validator, put the pinned Yosys executable on PATH.
set -euo pipefail
[[ $# == 2 ]] || { echo "usage: bash $0 <LeanHardware> <new-output>" >&2; exit 2; }
F=$(realpath "$1"); O=$(realpath -m "$2"); here=$(cd "$(dirname "$0")" && pwd)
H=$(realpath "$here/../../../.."); mkdir "$O"; W="$O/work"; mkdir "$W"
source "$F/env.sh"; export ELAN_TOOLCHAIN; ELAN_TOOLCHAIN=$(cat "$F/lean-toolchain")
cp "$here"/{FrozenSpec.lean,iface.json,Rewrite.lean,proof.term} "$W/"
cp "$H/rtl/top/cu_entry_class_gate.sv" "$W/candidate.v"
cp "$F/lean-toolchain" "$W/"
cp -r "$F/method/stage1/leanspec/lean"/{SpecIR,SpecIR.lean} "$W/"
cp -r "$F/method/stage2/framework"/{LeanRTL,LeanRTL.lean} "$W/"
cp "$F/method/stage2/refinement/lean/FrozenRefinement.lean" "$W/"
printf '%s\n' 'Invalidate or transport-only blocks both, execute admits only a complete matching slot, otherwise only legacy is eligible. Stateless; producer correctness is not assumed proved.' > "$W/spec.txt"
{ echo 'name = "CuEntry"'; for l in SpecIR LeanRTL FrozenRefinement FrozenSpec FrozenContract Imported; do printf '\n[[lean_lib]]\nname = "%s"\n' "$l"; done; } > "$W/lakefile.toml"
python -m v2lean.import_refinement "$W/candidate.v" cu_entry_class_gate "$O/import" --kind symbolic --framework-root "$F" --no-build
cp "$O/import/Imported.lean" "$W/"; cp "$O/import/report.json" "$W/import-report.json"
python - "$W" <<'PY'
import json,sys
from pathlib import Path
from refinement_contract import write_contract
ws=Path(sys.argv[1]); write_contract(ws,'T004-cu-entry',json.loads((ws/'import-report.json').read_bytes()))
PY
(cd "$W" && lake update)
python - "$W" "$O" "$H/rtl/top/cu_entry_class_gate.sv" "$here" <<'PY'
import json,sys
from pathlib import Path
from refinement_checks import check,sha
ws,out,rtl,spec=map(Path,sys.argv[1:]); imp=json.loads((ws/'import-report.json').read_bytes()); r=check(ws,out/'cold',cold=True)
if not r['ok']: raise SystemExit(r.get('tail','cold check rejected'))
assert sha(rtl)==imp['source_sha256']==sha(ws/'candidate.v') and sha(spec/'FrozenSpec.lean')==sha(ws/'FrozenSpec.lean')
assert r['final_impl_sha256']==imp['implementation_sha256']
print(json.dumps({'classification':'PROVED','scope':'cu_entry_class_gate only','source_sha256':sha(rtl),'spec_sha256':sha(ws/'FrozenSpec.lean'),'imported_sha256':r['final_impl_sha256']}))
PY
