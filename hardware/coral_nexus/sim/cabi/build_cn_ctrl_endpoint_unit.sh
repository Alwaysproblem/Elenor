#!/usr/bin/env bash
# C040a module-unit library. No Core and never a cn build / CS1 target.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
H="$(cd "$here/../.." && pwd)"
ROOT="$(cd "$H/../.." && pwd)"
contexts=""
out=""
while (($#)); do
  case "$1" in
    --contexts) contexts="${2:?missing Context count}"; shift 2 ;;
    --out) out="${2:?missing output directory}"; shift 2 ;;
    *) printf 'unknown argument: %s\n' "$1" >&2; exit 2 ;;
  esac
done
case "$contexts" in 1|2) ;; *) echo '--contexts must select C1 or C2 (1 or 2)' >&2; exit 2 ;; esac
[[ -n "$out" ]] || { echo '--out is required' >&2; exit 2; }
mkdir -p "$out"
out="$(realpath "$out")"
[[ ! -e "$out/obj" ]] || { echo 'use a fresh output directory' >&2; exit 2; }
verilator="${CN_VERILATOR_ROOT:-$ROOT/out/coral_nexus/C017/build/verilator-5.052}"
[[ -x "$verilator/bin/verilator" ]] || { echo 'missing locked Verilator 5.052' >&2; exit 2; }
inputs=(
  sim/cabi/cn_abi.h sim/cabi/cn_abi.cc sim/cabi/build_cn_ctrl_endpoint_unit.sh
  scripts/lib/gen_slot_table.py env/image.lock protocol/PROTOCOL_FREEZE.json protocol/freeze_check.py
  protocol/generated/cn_layout.json protocol/generated/cn_offsets.svh protocol/cn_protocol_v1.yaml
  rtl/memory/c029_params_pkg.sv rtl/w6/c033_event_pkg.sv rtl/w6/c034_reset_pkg.sv
  rtl/w1/c040_endpoint_pkg.sv rtl/w1/cn_t2g_fifo.sv rtl/memory/slot_frame.sv
  rtl/memory/arena_ledger.sv rtl/memory/l1_bank.sv rtl/w6/terminal_store.sv
  rtl/w6/reset_endpoint.sv rtl/w1/tile_ctrl_endpoint.sv rtl/w1/tb/cn_ctrl_endpoint_unit.sv
)
rtl_sources=()
for input in "${inputs[@]}"; do
  sha256sum "$H/$input"
  if [[ "$input" == rtl/* ]]; then rtl_sources+=("/repo/hardware/coral_nexus/$input"); fi
done > "$out/source-sha256.before"
image="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["tag"])' "$H/env/image.lock")"
docker run --rm --network=none --user "$(id -u):$(id -g)" \
  -e HOME=/tmp -e VERILATOR_ROOT=/verilator -e CN_CONTEXTS="$contexts" \
  -v "$ROOT:/repo:ro" -v "$verilator:/verilator:ro" -v "$out:/out" \
  "$image" bash -lc '
set -euo pipefail
H=/repo/hardware/coral_nexus
PYTHONPATH="$H/protocol" python3 -c "import freeze_check; e=freeze_check.verify_seal(); assert not e, e"
python3 "$H/scripts/lib/gen_slot_table.py" "$H/protocol/generated/cn_layout.json" \
  "$H/protocol/cn_protocol_v1.yaml" /out/cn_slot_table.h
/verilator/bin/verilator --cc --assert --top-module cn_ctrl_endpoint_unit \
  -GCONTEXT_COUNT="$CN_CONTEXTS" --Mdir /out/obj -I"$H/protocol/generated" \
  "$@" > /out/verilate.log 2>&1
g++ -std=c++20 -O0 -fPIC -shared -DCN_CTRL_ENDPOINT_UNIT \
  -I/out -I"$H/sim/cabi" -I/out/obj -I/verilator/include -I/verilator/include/vltstd \
  "$H/sim/cabi/cn_abi.cc" /out/obj/*.cpp \
  /verilator/include/verilated.cpp /verilator/include/verilated_cov.cpp \
  /verilator/include/verilated_threads.cpp -ldl -lpthread \
  -o /out/libcn_ctrl_endpoint_unit.so > /out/link.log 2>&1
' cn-ctrl-endpoint-unit "${rtl_sources[@]}"
sha256sum --check "$out/source-sha256.before" > "$out/source-check.log"
python3 - "$H" "$out" "$contexts" "$image" <<'PY'
import hashlib
import json
import sys
from pathlib import Path

h, out = Path(sys.argv[1]), Path(sys.argv[2])
inputs = {}
for line in (out / "source-sha256.before").read_text().splitlines():
    digest, source = line.split(maxsplit=1)
    inputs[str(Path(source).relative_to(h))] = digest
sha = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
report = {
    "schema": "cn_ctrl_endpoint_unit_build/v1",
    "evidence_tier": "unit_ctrl_endpoint_rtl",
    "top": "cn_ctrl_endpoint_unit",
    "contexts": int(sys.argv[3]),
    "image": sys.argv[4],
    "inputs": inputs,
    "library_sha256": sha(out / "libcn_ctrl_endpoint_unit.so"),
}
(out / "build_meta.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
PY
printf '%s\n' "$out"
