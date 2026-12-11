#!/usr/bin/env bash
# T001: create a new A attempt. Caller supplies a previously built native C2 directory.
set -euo pipefail
[[ $# == 1 ]] || { echo "usage: $0 <native-C2-build-directory>" >&2; exit 2; }
root=$(cd "$(dirname "$0")/../../.." && pwd); cd "$root"
H=hardware/coral_nexus; CN="$H/scripts/cn.sh"; build=$(realpath "$1")
mkdir -p out/coral_nexus/T001
E=$(mktemp -d out/coral_nexus/T001/attempt-XXXXXX); echo "T001 evidence: $E"
scratch=$(mktemp -d); trap 'rm -rf -- "$scratch"' EXIT
SPECIFY_FEATURE_DIRECTORY="$root/design/coral_nexus_compute_utilization" SPECIFY_FEATURE_NO_PERSIST=1 \
  .specify/scripts/bash/check-prerequisites.sh --json --require-tasks --include-tasks > "$E/prerequisites.json"
git rev-parse HEAD > "$E/commit.txt"
cp "$H/verification/matrix/cu_prereg.yaml" "$E/prereg.yaml"
"$CN" env verify --out "$E/env" > "$E/env.log" 2>&1
"$CN" sources verify --out "$E/sources" > "$E/sources.log" 2>&1
docker image inspect --format '{{.Id}}' "$(jq -er .tag "$H/env/image.lock")" > "$E/image-id.txt"
sha256sum "$H"/env/{image,requirements,sources,tools}.lock "$H/env/overlay.yaml" "$H/patches/series" \
  out/coral_nexus/cache/cosim_wheels/*.whl > "$E/source-wheel-pins.sha256"
python "$H/scripts/lib/sources_tool.py" materialize --lock "$H/env/sources.lock" --sources coralnpu \
  --out "$scratch/work" > "$E/current_materialization.json"
mkdir -p "$E/build/work"
cp "$build/build_meta.json" "$build/libcn_cosim.so" "$E/build/"
cp "$build/work/materialize_manifest.json" "$E/build/work/"
python - "$H/verification/scenarios/matmul_dual_onetile.yaml" "$E" <<'PY'
from pathlib import Path
import sys, yaml
src,e=map(Path,sys.argv[1:]); d=yaml.safe_load(src.read_text()); d['package_root']=str(e/'packages')
(e/'scenario.yaml').write_text(yaml.safe_dump(d,sort_keys=False))
PY
python "$H/scripts/cu_baseline.py" preflight "$E" > "$E/preflight.json"
"$CN" package --binding "$H/kernels/bindings/matmul_kblock.yaml" --config "$H/configs/cs1_c2.yaml" \
  --out "$E/packages/matmul_kblock" > "$E/package.log" 2>&1
"$CN" cosim --scenario "$E/scenario.yaml" --backend rtl --rtl-tile-mask 0x1 --config "$H/configs/cs1_c2.yaml" \
  --library "$E/build/libcn_cosim.so" --out "$E/run" > "$E/run.log" 2>&1
python "$H/scripts/cu_baseline.py" grade "$E" > "$E/grade.json"
for slot in A B; do
  docker run --rm --network none -v "$root:/repo:ro" "$(jq -er .tag "$H/env/image.lock")" \
    llvm-objdump-19 -d "/repo/$E/packages/matmul_kblock/$slot/image.elf" | \
    python "$H/scripts/zvt_disasm.py" > "$E/derived/matmul_kblock-$slot.disasm.txt"
done
jq '.modes' "$E/grade.json"
