#!/usr/bin/env bash
# cosim handler (C040e / W1-05): run one cosim scenario through the real harness.
#
#   cn cosim --scenario <path> --backend rtl --rtl-tile-mask 0x1 --config <path> --out <path> [--library <path>]
#
# Exit codes follow the run verdict contract, not the handler's own convenience:
#   0 PASS            controlled completion with exact golden comparison
#   1 non-PASS        controlled FAIL/FAULT or cn_cu_inputs/v1 capture without an oracle
#   2 INCOMPLETE      crash/timeout/closure violation (incomplete.json is the only verdict file)
#   3 validation error (missing prerequisites or invalid inputs) or uncaught exception
# Usage errors inside this handler (missing/unknown arguments) exit 2 before the harness starts.
# The harness never fabricates a drain: no PASS is possible without a real sealed run.
#
# The harness MUST run inside the locked builder container: libcn_cosim.so is built against
# the image's glibc (2.38) and cannot dlopen on any older host libc. The container supplies
# python3.13 + PyYAML; xdsl comes from the pinned offline wheel cache (out/coral_nexus/cache/
# cosim_wheels) installed into a throwaway venv at /tmp — the verdict-critical dependency set
# is the same one the conda environment pins (xdsl==0.69.0), never a network fetch.
set -uo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
H="$(cd "$here/../.." && pwd)"
ROOT="$(cd "$H/../.." && pwd)"

scenario=""
backend=""
mask=""
config=""
out=""
library=""
while [ $# -gt 0 ]; do
  case "$1" in
    --scenario) scenario="$2"; shift 2 ;;
    --backend) backend="$2"; shift 2 ;;
    --rtl-tile-mask) mask="$2"; shift 2 ;;
    --config) config="$2"; shift 2 ;;
    --out) out="$2"; shift 2 ;;
    --library) library="$2"; shift 2 ;;
    *) echo "error: cosim: unknown argument $1" >&2; exit 2 ;;
  esac
done

missing=""
[ -n "$scenario" ] || missing="$missing --scenario"
[ -n "$backend" ] || missing="$missing --backend"
[ -n "$mask" ] || missing="$missing --rtl-tile-mask"
[ -n "$config" ] || missing="$missing --config"
[ -n "$out" ] || missing="$missing --out"
if [ -n "$missing" ]; then
  echo "error: cosim: missing required arguments:$missing" >&2
  echo "usage: cn cosim --scenario <path> --backend rtl --rtl-tile-mask 0x1 --config <path> --out <path> [--library <path>]" >&2
  exit 2
fi

[ "$backend" = "rtl" ] || { echo "error: cosim: --backend must be rtl (the only non-stub backend), got '$backend'" >&2; exit 2; }
case "$mask" in
  0x[0-9a-fA-F]* | [0-9]*) ;;
  *) echo "error: cosim: --rtl-tile-mask must be an int (e.g. 0x1), got '$mask'" >&2; exit 2 ;;
esac
[ -f "$scenario" ] || { echo "error: cosim: scenario $scenario not found" >&2; exit 3; }
[ -f "$config" ] || { echo "error: cosim: config $config not found" >&2; exit 3; }
if [ -n "$library" ] && [ ! -f "$library" ]; then
  echo "error: cosim: library $library not found" >&2; exit 3
fi

# Every host path passed to the harness must resolve inside the repo: the container mounts the
# repo at /repo:ro, and a path outside it is unreachable evidence confusion (exit 3, never
# silently re-rooted).
rewire() {
  local p
  p="$(realpath -m "$1")"
  case "$p" in
    "$ROOT"/*) printf '/repo/%s' "${p#"$ROOT"/}" ;;
    *) echo "error: cosim: path $1 resolves outside the repo ($p); the container mounts only /repo" >&2; exit 3 ;;
  esac
}
c_scenario="$(rewire "$scenario")" || exit 3
c_config="$(rewire "$config")" || exit 3
c_library=""
if [ -n "$library" ]; then
  c_library="$(rewire "$library")" || exit 3
fi

mkdir -p "$out"
out_abs="$(cd "$out" && pwd)"

WHEELS="$ROOT/out/coral_nexus/cache/cosim_wheels"
[ -f "$WHEELS/xdsl-0.69.0-py3-none-any.whl" ] || {
  echo "error: cosim: offline wheel cache $WHEELS is missing xdsl-0.69.0 (run the C040e cache seeding)" >&2
  exit 3
}
IMAGE="$(python3 -c "import json;print(json.load(open('$H/env/image.lock'))['tag'])")"

# The native closed loop uses the same real RTL container, then grades the captured
# hardware state with the independent host-launched Spike oracle. No nested Docker.
schema="$(python3 - "$scenario" <<'PY'
import sys, yaml
with open(sys.argv[1]) as stream:
    print((yaml.safe_load(stream) or {}).get("schema", ""))
PY
)" || exit 3
module=pipeline_validator
if [[ "$schema" == cn_native_scalar_loop/v1 ]]; then
  module=pipeline_validator.cosim.native_scalar
  if [[ -z "$c_library" ]]; then
    variant="$(basename "$config" .yaml)"
    c_library="/repo/out/coral_nexus/C041/build/$variant/libcn_cosim.so"
  fi
fi

# In-container driver: throwaway --system-site-packages venv (yaml comes from the image),
# xdsl strictly offline from the pinned wheel cache, then the harness as `python -m
# pipeline_validator` with /repo on sys.path. The harness exit code IS the verdict contract.
inner_args=(
  --cosim-scenario "$c_scenario"
  --cosim-backend "$backend"
  --rtl-tile-mask "$mask"
  --cosim-config "$c_config"
  --cosim-out /out
)
if [ -n "$c_library" ]; then
  inner_args+=(--cosim-library "$c_library")
fi
docker run --rm --network=none \
  --user "$(id -u):$(id -g)" \
  --env HOME=/tmp \
  -v "$ROOT:/repo:ro" \
  -v "$WHEELS:/wheels:ro" \
  -v "$out_abs:/out" \
  -w /repo \
  "$IMAGE" \
  bash -exc '
    python3 -m venv --system-site-packages /tmp/cosim-venv
    /tmp/cosim-venv/bin/pip install --quiet --no-index --find-links /wheels xdsl
    cd /repo
    exec /tmp/cosim-venv/bin/python -m "$@"
  ' -- "$module" "${inner_args[@]}"
rc=$?
if [[ "$module" == pipeline_validator.cosim.native_scalar && "$rc" -le 2 && -f "$out_abs/capture.json" ]]; then
  exec conda run --no-capture-output -n elenor-validator python \
    "$H/verification/unit/w2/c041_grade.py" --scenario "$scenario" --config "$config" --out "$out_abs"
fi
exit "$rc"
