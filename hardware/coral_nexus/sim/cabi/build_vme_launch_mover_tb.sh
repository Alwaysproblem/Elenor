#!/usr/bin/env bash
# Narrow C048 launch-mover bench: real mfe_top + vme_launch_mover at C1/C2.
# No Core, no oneTile build and no repository mutation.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
H="$(cd "$here/../.." && pwd)"
ROOT="$(cd "$H/../.." && pwd)"
contexts=2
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
rm -rf "$out/obj"
verilator="${CN_VERILATOR_ROOT:-$ROOT/out/coral_nexus/C017/build/verilator-5.052}"
[[ -x "$verilator/bin/verilator" ]] || { echo 'missing locked Verilator 5.052' >&2; exit 2; }
image="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["tag"])' "$H/env/image.lock")"
inputs=(
  rtl/memory/c029_params_pkg.sv rtl/w6/c033_event_pkg.sv rtl/memory/c032_mfe_pkg.sv
  rtl/w1/c040_endpoint_pkg.sv rtl/memory/transfer_cancel_tracker.sv
  rtl/memory/mfe_top.sv rtl/top/vme_launch_mover.sv
  rtl/top/tb/tb_vme_launch_mover.sv sim/cabi/build_vme_launch_mover_tb.sh
)
rtl_sources=()
for input in "${inputs[@]}"; do
  sha256sum "$H/$input"
  if [[ "$input" == rtl/* ]]; then rtl_sources+=("/repo/hardware/coral_nexus/$input"); fi
done > "$out/source-sha256.before"
extra=""
[[ "$contexts" == 1 ]] && extra="-Wno-SELRANGE"
docker run --rm --network=none --user "$(id -u):$(id -g)" \
  -e HOME=/tmp -e VERILATOR_ROOT=/verilator -e CN_CONTEXTS="$contexts" \
  -e CN_MOVER_EXTRA="$extra" \
  -v "$ROOT:/repo:ro" -v "$verilator:/verilator:ro" -v "$out:/out" \
  "$image" bash -lc '
set -euo pipefail
H=/repo/hardware/coral_nexus
/verilator/bin/verilator --binary --timing --assert $CN_MOVER_EXTRA -j 4 \
  --top-module tb_vme_launch_mover -GCONTEXT_COUNT="$CN_CONTEXTS" \
  --Mdir /out/obj -I"$H/rtl" "$@" > /out/verilate.log 2>&1
/out/obj/Vtb_vme_launch_mover > /out/run.log 2>&1
grep -q "C048M_PASS" /out/run.log
' vme-launch-mover-tb "${rtl_sources[@]}"
# Only this slice's files are expected to be stable while the shared worktree
# is edited by other agents; shared dependency hashes stay recorded above.
grep -E 'vme_launch_mover' "$out/source-sha256.before" | sha256sum --check - > "$out/source-check.log"
grep -m1 "C048M_PASS" "$out/run.log"
printf '%s\n' "$out"
