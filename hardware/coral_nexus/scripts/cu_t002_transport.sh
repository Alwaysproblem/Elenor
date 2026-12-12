#!/usr/bin/env bash
# Run the standalone T002 transport gate, not the future T005/T007 execution route.
set -euo pipefail
if [[ $# != 4 ]]; then
  echo "usage: bash $0 <CU transport build dir> <legacy native C2 build dir> <matmul_kblock release dir> <new output dir>" >&2; exit 2
fi
root=$(cd "$(dirname "$0")/../../.." && pwd); cd "$root"
H=hardware/coral_nexus
inside() {
  local p; p=$(realpath -e "$1")
  case "$p" in "$root"/*) printf '/repo/%s\n' "${p#"$root"/}";; *) echo "input outside repository: $1" >&2; return 2;; esac
}
# Check receipts before loading either library. A missing symbol on an arbitrary scalar .so
# is not a compatibility witness for the archived native C2 deployment.
python3 - "$1" "$2" <<'PY'
import hashlib, json, sys
from pathlib import Path
for folder, variant in zip(sys.argv[1:], ("cu_c2", "vme_c2")):
    path = Path(folder)
    meta = json.loads((path / "build_meta.json").read_text())
    with (path / "libcn_cosim.so").open("rb") as library:
        digest = hashlib.file_digest(library, "sha256").hexdigest()
    if (meta["bazel_target"], meta["target"], meta["context_count"], meta["library_sha256"]) != (
        f"//sim/cabi:libcn_cosim_{variant}.so", "cs1_c2", 2, digest
    ) or "mutation" in meta:
        raise SystemExit(f"{folder}: not the requested unmodified C2 library")
PY
cu=$(inside "$1/libcn_cosim.so"); legacy=$(inside "$2/libcn_cosim.so"); pkg=$(inside "$3"); test -f "$3/release.yaml"
image=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["tag"])' "$H/env/image.lock")
mkdir "$4"; out=$(realpath "$4")
docker run --rm --network none --user "$(id -u):$(id -g)" -e HOME=/tmp -e PYTHONPATH=/repo \
  -e PYTHONDONTWRITEBYTECODE=1 -v "$root:/repo:ro" -v "$out:/evidence" -w /repo "$image" \
  bash -ceu 'python3 -m venv --system-site-packages /tmp/cosim; py=/tmp/cosim/bin/python
    "$py" -m pip install --quiet --no-index --find-links /repo/out/coral_nexus/cache/cosim_wheels xdsl
    "$py" hardware/coral_nexus/sim/cabi/in_container_cu_setup_verify.py --library "$1" --legacy-library "$2" \
      --targets-dir /repo/hardware/coral_nexus/configs --out /evidence
    "$py" hardware/coral_nexus/verification/contracts/cu_residency_replay.py --library "$1" --package "$3" \
      --target /repo/hardware/coral_nexus/configs/cu_c2_n3.yaml --out /evidence/residency.json
    names=$("$py" -c "from pipeline_validator.package.cu_policy_contract import operation_targets
print(*operation_targets())")
    for name in $names; do
      "$py" hardware/coral_nexus/verification/contracts/cu_residency_replay.py --operations \
        --library "$1" --package "$3" --target "/repo/hardware/coral_nexus/configs/$name.yaml" \
        --out "/evidence/$name.operations.json"
    done' -- "$cu" "$legacy" "$pkg"
