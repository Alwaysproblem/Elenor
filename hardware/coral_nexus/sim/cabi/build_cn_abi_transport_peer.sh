#!/usr/bin/env bash
# Build libcn_abi_transport_peer.so: the C040e ABI v2 transport peer (unit RTL, clearly not CS1)
# linked with the CN C ABI v2 in CN_ABI_TRANSPORT_PEER mode.
#
# Same container/Verilator discipline as build_cn_ctrl_endpoint_unit.sh: the locked Verilator
# 5.052 from the C004 seed, generated slot table + freeze-checked sealed protocol artifacts,
# content-addressed evidence in build_meta.json.
#
# Usage: build_cn_abi_transport_peer.sh --out <directory>
# Prints the output directory (libcn_abi_transport_peer.so, build_meta.json) on stdout.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
H="$(cd "$here/../.." && pwd)"
ROOT="$(cd "$H/../.." && pwd)"
out=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --out) out="$2"; shift 2 ;;
    *) printf 'unknown argument: %s\n' "$1" >&2; exit 2 ;;
  esac
done
[ -n "$out" ] || { echo '--out is required' >&2; exit 2; }
mkdir -p "$out"
out="$(realpath "$out")"
[ ! -e "$out/obj" ] || { echo 'use a fresh output directory' >&2; exit 2; }

verilator="${CN_VERILATOR_ROOT:-$ROOT/out/coral_nexus/C017/build/verilator-5.052}"
[ -x "$verilator/bin/verilator" ] || { echo 'missing locked Verilator 5.052' >&2; exit 2; }

inputs=(
  sim/cabi/cn_abi.h
  sim/cabi/cn_abi.cc
  sim/unit/cn_abi_transport_peer.sv
)
rtl_sources=()
for input in "${inputs[@]}"; do
  sha256sum "$H/$input"
  if [[ "$input" == sim/unit/* ]]; then rtl_sources+=("/repo/hardware/coral_nexus/$input"); fi
done > "$out/source-sha256.before"

image="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["tag"])' "$H/env/image.lock")"
docker run --rm --network=none --user "$(id -u):$(id -g)" \
  -e HOME=/tmp -e VERILATOR_ROOT=/verilator \
  -v "$ROOT:/repo:ro" -v "$verilator:/verilator:ro" -v "$out:/out" \
  "$image" bash -lc '
set -euo pipefail
H=/repo/hardware/coral_nexus
PYTHONPATH="$H/protocol" python3 -c "import freeze_check; e=freeze_check.verify_seal(); assert not e, e"
python3 "$H/scripts/lib/gen_slot_table.py" "$H/protocol/generated/cn_layout.json" \
  "$H/protocol/cn_protocol_v1.yaml" /out/cn_slot_table.h
/verilator/bin/verilator --cc --assert -Wno-fatal --top-module cn_abi_transport_peer \
  --Mdir /out/obj -I"$H/protocol/generated" \
  "$@" > /out/verilate.log 2>&1
g++ -std=c++20 -O0 -fPIC -shared -DCN_ABI_TRANSPORT_PEER \
  -I/out -I"$H/sim/cabi" -I/out/obj -I/verilator/include -I/verilator/include/vltstd \
  "$H/sim/cabi/cn_abi.cc" /out/obj/*.cpp \
  /verilator/include/verilated.cpp /verilator/include/verilated_cov.cpp \
  /verilator/include/verilated_threads.cpp -ldl -lpthread \
  -o /out/libcn_abi_transport_peer.so > /out/link.log 2>&1
' cn-abi-transport-peer "${rtl_sources[@]}"
sha256sum --check "$out/source-sha256.before" > "$out/source-check.log"
python3 - "$H" "$out" "$image" <<'PY'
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
    "schema": "cn_abi_transport_peer_build/v1",
    "evidence_tier": "unit_abi_transport_peer_rtl",
    "top": "cn_abi_transport_peer",
    "image": sys.argv[3],
    "inputs": inputs,
    "library_sha256": sha(out / "libcn_abi_transport_peer.so"),
}
(out / "build_meta.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
PY
printf '%s\n' "$out"
