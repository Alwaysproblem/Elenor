#!/usr/bin/env bash
# build handler: CS1 libraries, CU preparation and separately negotiated execution providers.
#
# --prepare-only with a cu_target (T002): strict requirements-only validation. It re-renders
#   and byte-checks the committed CU configs, audits the target against sources independent of
#   protocol/cu_target_v1.yaml (registered variants, scenario blocking, numeric profile, the
#   approved full-block decision text), then compiles GENERATED C and SV compile-time consumers
#   of the target constants -- the C one with the pinned C004 RV32 toolchain, the SV one with
#   the pinned C017 Verilator 5.052 inside the locked builder image (elaboration-time $error).
#   Prepare-only does not produce or authorize a library. Full builds exist for the
#   original RVV service at N=1,2,3,4; enhanced RVV is a separate target.
#
# --prepare-only with a cs1_target: generate + validate one cs1 target WITHOUT claiming any
#   full Tile compile. It (1) re-renders every target from its sources and byte-compares the
#   committed files, (2) validates the target through the C008 constraint consumer, (3) compiles
#   a GENERATED C consumer of the target constants with the pinned C004 RV32 toolchain.
#
# bare `cn build --config <cs1_target> --out <dir>`: the full C040e build. It validates the
#   target, re-checks the committed generated targets, materializes a FRESH coralnpu work
#   tree (source lock + overlay + patch series), and runs the offline locked-image Bazel
#   build of the variant-selected `//sim/cabi:libcn_cosim_c{1,2}.so` (or the negotiated
#   `vme_c2`/`cu_c2` transport extensions via CN_BUILD_VME_NATIVE / CN_BUILD_CU_TRANSPORT,
#   each cs1_c2-only and mutually exclusive) against the C004/C005 offline caches. The
#   container runs with --network=none: a build that cannot resolve every dependency offline
#   fails closed. The resulting library is copied to `$OUT/libcn_cosim.so`, an in-container
#   dlopen smoke records the REAL provider ABI facts into `provider_readback.json`, and the
#   receipt (with those facts bound in) is written to `build_meta.json`.
#
# Offline caches (all must exist, missing -> exit 3, never a network fallback):
#   out/coral_nexus/C005/work-coralnpu/{disk-cache,repo-cache,vendor-cache}
set -uo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
H="$(cd "$here/../.." && pwd)"
ROOT="$(cd "$H/../.." && pwd)"

prepare_only=0; config=""; out="out/coral_nexus/build"; mutant=""
while [ $# -gt 0 ]; do
  case "$1" in
    prepare-only|--prepare-only) prepare_only=1; shift ;;
    --config) config="$2"; shift 2 ;;
    --out) out="$2"; shift 2 ;;
    --verification-mutant) mutant="$2"; shift 2 ;;
    *) echo "error: build: unknown argument $1" >&2; exit 2 ;;
  esac
done
[ -n "$config" ] || { echo "error: build requires --config" >&2; exit 2; }
if [ -n "$mutant" ]; then
  case "$mutant" in
    0202-pc-key-store|0203-tie-owner-const|0203b-shared-read-scoreboard|0302-nonprefix-dispatch|0302b-held-suffix-deformation|0303-pc-only-fetch|0303b-drop-fetch-epoch|0402-disable-csr-interlock|0402b-stale-flags-read|0404-shared-retire-head|0501-retire-coupled-to-stalled-peer) ;;
    *) echo "error: unknown W2 verification mutant: $mutant" >&2; exit 2 ;;
  esac
  if [ "$prepare_only" = 1 ] || [ "$out" = out/coral_nexus/build ] || [ -e "$out/work" ] || [ -e "$out/libcn_cosim.so" ]; then
    echo "error: a verification mutant requires an explicit fresh full-build directory" >&2; exit 2
  fi
fi
mkdir -p "$out"
out="$(cd "$out" && pwd)"

# Config must be a cs1_target; resolve it once for both paths.
[ -f "$config" ] || { echo "error: build: config $config not found" >&2; exit 2; }
CFG_DIR="$(cd "$(dirname "$config")" && pwd)"
CFG_ABS="$CFG_DIR/$(basename "$config")"
[ -f "$CFG_ABS" ] || { echo "error: build: config $config not found" >&2; exit 2; }

KIND="$(python3 - "$CFG_ABS" <<'PY'
import re
import sys
from pathlib import Path
import yaml

cfg = yaml.safe_load(Path(sys.argv[1]).read_text())
kind = cfg.get("kind")
schema = cfg.get("schema", "")
name = cfg.get("name", "")
if kind == "cu_review_only" or schema == "cn_cu_review_family/v1":
    print("error: build: a cu_review_only family document is pre-review diagnostics, never a build config", file=sys.stderr)
    raise SystemExit(3)
if kind not in ("cs1_target", "cu_target"):
    print(f"error: build needs a cs1_target or cu_target config, got kind {kind!r}", file=sys.stderr)
    raise SystemExit(3)
if not re.fullmatch(r"[a-z][a-z0-9_]*", name):
    print(f"error: build: target name {name!r} is not a plain lowercase identifier; path injection is refused", file=sys.stderr)
    raise SystemExit(3)
print(kind)
PY
)" || exit 3

# The supplied config must BE the canonical committed target byte-for-byte.
# gen_targets --check (below) validates the committed files, but the evidence
# receipts record this file's fingerprints: a copy carrying altered constraint
# values or a foreign fingerprint under a canonical name would otherwise
# attest the canonical RTL against a forged config. Byte comparison is the
# only semantics-free test: the targets are machine-rendered, so any drift
# (even whitespace) fails closed. A target that differs legitimately is not a
# frozen C019 target and has no build path at all.
python3 - "$CFG_ABS" "$H/configs" <<'PY'
import sys
from pathlib import Path
import yaml

supplied = Path(sys.argv[1])
configs = Path(sys.argv[2])
name = yaml.safe_load(supplied.read_text()).get("name", "")
if supplied.name != f"{name}.yaml":
    print(f"error: build: supplied config file must be named {name}.yaml (the canonical target name)", file=sys.stderr)
    raise SystemExit(3)
canonical = configs / f"{name}.yaml"
if not canonical.is_file():
    print(f"error: build: target {name!r} has no canonical committed config at {canonical}", file=sys.stderr)
    raise SystemExit(3)
if canonical.read_bytes() != supplied.read_bytes():
    print(f"error: build: supplied config is not byte-identical to the canonical target {canonical}", file=sys.stderr)
    print("error: build: receipts attest the canonical target only; altered copies have no evidence path", file=sys.stderr)
    raise SystemExit(3)
PY
[ $? -eq 0 ] || exit 3

python3 "$H/scripts/lib/gen_targets.py" --check || { echo "error: committed targets are stale or hand-edited" >&2; exit 1; }

# ---- CU targets (T002/T004/T007/T014/T024/V4-07) -----------------------------
CU_EXEC_N=0
CU_R5="${CN_BUILD_CU_R5:-0}"
CU_V4="${CN_BUILD_CU_V4:-0}"
R5_SEAL_SHA=""
V4_SEAL_SHA=""
case "$CU_R5" in
  0|1) ;;
  *) echo "error: build: CN_BUILD_CU_R5 must be 0 or 1" >&2; exit 3 ;;
esac
case "$CU_V4" in
  0|1) ;;
  *) echo "error: build: CN_BUILD_CU_V4 must be 0 or 1" >&2; exit 3 ;;
esac
if [ "$CU_R5" = "1" ] && [ "$CU_V4" = "1" ]; then
  echo "error: build: CN_BUILD_CU_R5 and CN_BUILD_CU_V4 are mutually exclusive" >&2
  exit 3
fi
if [ "$CU_R5" = "1" ] && { [ "$KIND" != "cu_target" ] || [ "$prepare_only" = "1" ]; }; then
  echo "error: build: CN_BUILD_CU_R5=1 is limited to non-prepare original CU targets (cu_c2_n1..4)" >&2
  exit 3
fi
if [ "$CU_V4" = "1" ] && { [ "$KIND" != "cu_target" ] || [ "$prepare_only" = "1" ]; }; then
  echo "error: build: CN_BUILD_CU_V4=1 is limited to non-prepare original CU targets (cu_c2_n1..4)" >&2
  exit 3
fi
if [ "$KIND" = "cu_target" ]; then
  CU_NAME="$(python3 -c "import yaml,sys;print(yaml.safe_load(open(sys.argv[1]))['name'])" "$CFG_ABS")"
  if [ "$prepare_only" != "1" ]; then
    case "$CU_NAME" in
      cu_c2_n1|cu_c2_n2|cu_c2_n3|cu_c2_n4) CU_EXEC_N="${CU_NAME##*_n}" ;;
      *) echo "error: build: full CU build refused for $CU_NAME: enhanced RVV is pending T011" >&2; exit 3 ;;
    esac
    if [ -n "$mutant" ] || [ "${CN_BUILD_VME_NATIVE:-0}" != 0 ] || [ "${CN_BUILD_CU_TRANSPORT:-0}" != 0 ]; then
      echo "error: build: execution providers cannot be combined with CS1 variants or mutants" >&2
      exit 3
    fi
  fi
fi
if [ "$KIND" = "cu_target" ] && [ "$prepare_only" = "1" ]; then
  VBIN="$ROOT/out/coral_nexus/C017/build/verilator-5.052/bin/verilator_bin"
  VROOT="$ROOT/out/coral_nexus/C017/build/verilator-5.052"
  CU_IMAGE="$(python3 -c "import json;print(json.load(open('$H/env/image.lock'))['tag'])")"
  [ -f "$VBIN" ] || { echo "error: build: pinned Verilator 5.052 (C017 prebuilt) is missing at $VBIN" >&2; exit 3; }
  docker image inspect "$CU_IMAGE" >/dev/null 2>&1 || { echo "error: build: locked image $CU_IMAGE not present (SV consumer compile)" >&2; exit 3; }
  python3 - "$CFG_ABS" "$out" "$H" "$ROOT" "$VBIN" "$VROOT" "$CU_IMAGE" <<'PY'
import hashlib, json, subprocess, sys
from pathlib import Path
import yaml

cfg_path, out, H, ROOT = (Path(p) for p in sys.argv[1:5])
vbin, vroot, image = sys.argv[5:8]
sys.path.insert(0, str(H / "scripts/lib"))
import cu_operation_consumers
import cu_targets

doc = yaml.safe_load(cfg_path.read_bytes())
try:
    cu_targets.validate(doc)
except cu_targets.CuTargetError as exc:
    print(f"error: build: CU target refused by the independent audit: {exc}", file=sys.stderr)
    raise SystemExit(3)
name = doc["name"]
authority = ROOT / doc["authority"]
toolchain = ROOT / "out/coral_nexus/cache/toolchain/extracted/toolchain_coralnpu_v2/bin"
files = {
    f"{name}_cu_params.h": cu_targets.c_header(doc),
    f"{name}_cu_consumer.c": cu_targets.c_consumer(name),
    f"{name}_cu_target_pkg.sv": cu_targets.sv_package(doc),
    f"{name}_cu_target_consumer.sv": cu_targets.sv_consumer(name),
}
operation = cu_operation_consumers.emit(doc, files)
for fname, text in files.items():
    (out / fname).write_text(text)
MARCH = "rv32imf_zve32f_zicsr_zifencei_zbb_zfbfmin_zvfbfmin_zvfbfwma"
c_proc = subprocess.run(
    [
        str(toolchain / "clang"), "--target=riscv32-unknown-elf", f"-march={MARCH}", "-mabi=ilp32",
        "-mcmodel=medany", "-ffreestanding", "-fno-builtin", "-Wall", "-Wextra", "-Werror",
        "-c", str(out / f"{name}_cu_consumer.c"), "-o", str(out / f"{name}_cu_consumer.o"),
    ],
    capture_output=True, text=True,
)
# The SV consumer is elaborated from exactly the two emitted files on the command line: no
# include path and no search path, so a tampered file elsewhere cannot supply numbers.
sv_proc = subprocess.run(
    [
        "docker", "run", "--rm", "--network=none",
        "--user", f"{ROOT.stat().st_uid}:{ROOT.stat().st_gid}",
        "-v", f"{ROOT}:/repo:ro", "-v", f"{out}:/out", "-w", "/out",
        "-e", f"VERILATOR_ROOT=/repo/{Path(vroot).relative_to(ROOT)}",
        "--entrypoint", f"/repo/{Path(vbin).relative_to(ROOT)}", image,
        "--lint-only", f"{name}_cu_target_pkg.sv", f"{name}_cu_target_consumer.sv",
    ],
    capture_output=True, text=True,
)
(out / "sv_lint.log").write_text(sv_proc.stdout + sv_proc.stderr)
verdict = {
    "schema": "cn_cu_build_prepare_only/v1",
    "config": str(cfg_path),
    "target": name,
    "capabilities_sha256": doc["capabilities_sha256"],
    "authority_sha256": hashlib.sha256(authority.read_bytes()).hexdigest(),
    "c_consumer": {
        "compiled": c_proc.returncode == 0,
        "compiler": "toolchain_coralnpu_v2 (locked RV32)",
        "march": MARCH,
        "object": f"{name}_cu_consumer.o",
    },
    "sv_consumer": {
        "compiled": sv_proc.returncode == 0,
        "tool": "verilator 5.052 (C017 prebuilt) inside the locked builder image, --lint-only elaboration",
        "sources": [f"{name}_cu_target_pkg.sv", f"{name}_cu_target_consumer.sv"],
        "log": "sv_lint.log",
    },
    "emitted_sha256": {fname: hashlib.sha256(text.encode()).hexdigest() for fname, text in files.items()},
    "executable_claimed": False,
    "full_build": "not requested; prepare-only creates no library or execution receipt",
    "provider_facts": f"none claimed: target fields are requirements ({authority.relative_to(H)}), not library readback",
}
if operation is not None:
    verdict["operation_selection"] = operation
(out / "prepare_only_verdict.json").write_text(json.dumps(verdict, indent=2) + "\n")
if c_proc.returncode != 0:
    print(c_proc.stderr, file=sys.stderr)
if sv_proc.returncode != 0:
    print(sv_proc.stderr or sv_proc.stdout, file=sys.stderr)
if c_proc.returncode != 0 or sv_proc.returncode != 0:
    raise SystemExit(1)
print(json.dumps(verdict, indent=2))
PY
  exit $?
fi

if [ "$CU_EXEC_N" != "0" ]; then
  EXEC_TARGET="$(python3 - "$CFG_ABS" "$H" "$CU_EXEC_N" <<'PY'
import sys
from pathlib import Path
import yaml
sys.path.insert(0, str(Path(sys.argv[2]) / "scripts/lib"))
import cu_targets
cfg = yaml.safe_load(Path(sys.argv[1]).read_text())
cu_targets.validate(cfg)
caps = cfg["capabilities"]
if caps["physical_instance_count"] != int(sys.argv[3]) or caps["rvv_service_variant"] != "original":
    raise SystemExit("error: full CU execution requires the selected N and original RVV service")
print(cfg["name"], caps["context_count"], cfg["capabilities_sha256"])
PY
)" || exit 3
  read -r TARGET_NAME CTX_COUNT CONSTRAINTS_SHA <<<"$EXEC_TARGET"
  if [ "$TARGET_NAME" != "cu_c2_n$CU_EXEC_N" ]; then
    echo "error: build: execution provider does not match target '$TARGET_NAME'" >&2
    exit 3
  fi
  VARIANT=c2
  VME_NATIVE=0
  CU_TRANSPORT=0
  if [ "$CU_R5" = "1" ]; then
    if command -v conda >/dev/null 2>&1 && ! python3 -c "import xdsl, yaml" >/dev/null 2>&1; then
      R5_PY=(conda run --no-capture-output -n elenor-validator python)
    else
      R5_PY=(python3)
    fi
    R5_SEAL_SHA="$("${R5_PY[@]}" - "$ROOT" <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
from pipeline_validator.package.cu_policy_contract import require_r5_interface
print(require_r5_interface())
PY
)" || exit 3
    [ "${#R5_SEAL_SHA}" -eq 64 ] || { echo "error: build: invalid R5 interface seal" >&2; exit 3; }
    BAZEL_TARGET="//sim/cabi:libcn_cosim_cu_exec_r5_n${CU_EXEC_N}.so"
  elif [ "$CU_V4" = "1" ]; then
    if command -v conda >/dev/null 2>&1 && ! python3 -c "import xdsl, yaml" >/dev/null 2>&1; then
      V4_PY=(conda run --no-capture-output -n elenor-validator python)
    else
      V4_PY=(python3)
    fi
    V4_SEAL_SHA="$("${V4_PY[@]}" - "$ROOT" <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
from pipeline_validator.package.cu_policy_contract import require_v4_interface
print(require_v4_interface())
PY
)" || exit 3
    [ "${#V4_SEAL_SHA}" -eq 64 ] || { echo "error: build: invalid V4 interface seal" >&2; exit 3; }
    BAZEL_TARGET="//sim/cabi:libcn_cosim_cu_exec_v4_n${CU_EXEC_N}.so"
  else
    BAZEL_TARGET="//sim/cabi:libcn_cosim_cu_exec_n${CU_EXEC_N}.so"
  fi
else


if [ "$prepare_only" = "1" ]; then
python3 - "$CFG_ABS" "$out" "$H" "$ROOT" <<'PY'
import hashlib, json, subprocess, sys
from pathlib import Path
import yaml

cfg_path, out, H, ROOT = (Path(p) for p in sys.argv[1:5])
cfg = yaml.safe_load(cfg_path.read_text())
name = cfg["name"]
c = cfg["constraints"]
toolchain = ROOT / "out/coral_nexus/cache/toolchain/extracted/toolchain_coralnpu_v2/bin"
header = out / f"{name}_params.h"
header.parent.mkdir(parents=True, exist_ok=True)
header.write_text(
    f"/* GENERATED consumer of the {name} target (C019); compiled to prove the config is usable. */\n"
    "#ifndef CN_CS1_PARAMS_H_\n#define CN_CS1_PARAMS_H_\n"
    f"#define CN_{name.upper()}_CONTEXT_COUNT {c['context_count']}\n"
    f"#define CN_{name.upper()}_CTX_SLOT_BITS {cfg['index_widths']['ctx_slot_bits']}\n"
    f"#define CN_{name.upper()}_PROGRAM_SLOTS {c['program_slots']}\n"
    f"#define CN_{name.upper()}_FETCH_OUTSTANDING_PER_CONTEXT {c['fetch_outstanding_per_context']}\n"
    f"#define CN_{name.upper()}_ITCM_BYTES {c['itcm_bytes']}\n"
    f"#define CN_{name.upper()}_DTCM_BYTES {c['dtcm_bytes']}\n"
    f"#define CN_{name.upper()}_TEXT_BYTES {cfg['envelope']['measured']['text_bytes']}\n"
    f"#define CN_{name.upper()}_STACK_BYTES {cfg['envelope']['measured']['stack_bytes']}\n"
    "#endif\n"
)
consumer = out / f"{name}_consumer.c"
consumer.write_text(
    f'#include "{name}_params.h"\n'
    "\n"
    f"_Static_assert(CN_{name.upper()}_CONTEXT_COUNT >= 1, \"a target with no Context is not a target\");\n"
    f"_Static_assert(CN_{name.upper()}_CTX_SLOT_BITS >= 1, \"C1 must not produce a zero-width index\");\n"
    f"_Static_assert(CN_{name.upper()}_FETCH_OUTSTANDING_PER_CONTEXT >= 1, \"fetch needs positive credit\");\n"
    f"_Static_assert(CN_{name.upper()}_PROGRAM_SLOTS * CN_{name.upper()}_TEXT_BYTES <= CN_{name.upper()}_ITCM_BYTES,\n"
    "                \"the measured images do not fit ITCM\");\n"
    f"_Static_assert(CN_{name.upper()}_STACK_BYTES <= CN_{name.upper()}_DTCM_BYTES, \"stack exceeds DTCM\");\n"
    f"\nint cn_cs1_target_consumer(void) {{ return CN_{name.upper()}_FETCH_OUTSTANDING_PER_CONTEXT; }}\n"
)
MARCH = "rv32imf_zve32f_zicsr_zifencei_zbb_zfbfmin_zvfbfmin_zvfbfwma"
compile_cmd = [
    str(toolchain / "clang"), "--target=riscv32-unknown-elf", f"-march={MARCH}", "-mabi=ilp32",
    "-mcmodel=medany", "-ffreestanding", "-fno-builtin", "-Wall", "-Wextra", "-Werror",
    "-c", str(consumer), "-o", str(out / f"{name}_consumer.o"),
]
proc = subprocess.run(compile_cmd, capture_output=True, text=True)
verdict = {
    "schema": "cn_build_prepare_only/v1",
    "config": str(cfg_path),
    "target": name,
    "constraints_sha256": cfg["fingerprints"]["constraints_sha256"],
    "consumer_compiled": proc.returncode == 0,
    "compiler": "toolchain_coralnpu_v2 (locked)",
    "executable_claimed": False,
    "note": "prepare-only: no full Tile top exists; C040 provides it",
}
(out / "prepare_only_verdict.json").write_text(json.dumps(verdict, indent=2) + "\n")
if proc.returncode != 0:
    print(proc.stderr, file=sys.stderr)
    raise SystemExit(1)
print(json.dumps(verdict, indent=2))
PY
exit $?
fi

# =============================================================================
# Full C040e build (bare `cn build`)
# =============================================================================

# ---- target/variant resolution (fail closed on anything but the frozen cs1 set)
read -r TARGET_NAME CTX_COUNT CONSTRAINTS_SHA <<<"$(python3 - "$CFG_ABS" <<'PY'
import sys
from pathlib import Path
import yaml
cfg = yaml.safe_load(Path(sys.argv[1]).read_text())
print(cfg["name"], cfg["constraints"]["context_count"], cfg["fingerprints"]["constraints_sha256"])
PY
)"
case "$TARGET_NAME:$CTX_COUNT" in
  cs1_c1:1) VARIANT=c1 ;;
  cs1_c2:2) VARIANT=c2 ;;
  *) echo "error: build: cs1 target '$TARGET_NAME' with context_count=$CTX_COUNT is not a frozen C019 target variant" >&2; exit 3 ;;
esac
# Independent CN_VME_NATIVE variant: same frozen target, same v2 ABI, extra
# negotiated carriers/snapshot pins. The scalar default is untouched.
VME_NATIVE="${CN_BUILD_VME_NATIVE:-0}"
# CN_BUILD_CU_TRANSPORT (CuProvider, T002): the same frozen cs1_c2 target plus the negotiated
# CU transport extension (//sim/cabi:libcn_cosim_cu_c2.so). This is NOT a CU-target full build:
# cu_c2_* configs are refused above and stay pending T007.
CU_TRANSPORT="${CN_BUILD_CU_TRANSPORT:-0}"
case "$VME_NATIVE:$CU_TRANSPORT" in
  0:0) BAZEL_TARGET="//sim/cabi:libcn_cosim_${VARIANT}.so" ;;
  1:0)
    if [[ "$VARIANT" != c2 ]]; then
      echo "error: native VME oneTile is a C2 target; use cs1_c2.yaml" >&2
      exit 3
    fi
    BAZEL_TARGET="//sim/cabi:libcn_cosim_vme_c2.so" ;;
  0:1)
    if [[ "$VARIANT" != c2 ]]; then
      echo "error: the CU transport extension is negotiated on cs1_c2; use cs1_c2.yaml" >&2
      exit 3
    fi
    BAZEL_TARGET="//sim/cabi:libcn_cosim_cu_c2.so" ;;
  *)
    echo "error: build: CN_BUILD_VME_NATIVE and CN_BUILD_CU_TRANSPORT are mutually exclusive; each must be 0 or 1" >&2
    exit 3 ;;
esac
fi

# ---- offline caches (exit 3 when missing; never a network fallback)
# CN_BUILD_SEED_ROOT overrides the cache location for tests of the fail-closed
# path; the default is the committed C005 offline seed location.
SEED_ROOT="${CN_BUILD_SEED_ROOT:-$ROOT/out/coral_nexus/C005/work-coralnpu}"
for cache in disk-cache repo-cache vendor-cache; do
  [ -d "$SEED_ROOT/$cache" ] || { echo "error: build: offline cache missing: $SEED_ROOT/$cache (C004/C005 seeds; run the C005 baseline first)" >&2; exit 3; }
done
image="$(python3 -c "import json;print(json.load(open('$H/env/image.lock'))['tag'])")"
docker image inspect "$image" >/dev/null 2>&1 || { echo "error: build: locked image $image not present" >&2; exit 3; }

# ---- fresh materialization inside the attempt dir
WORK="$out/work"
if [ -e "$WORK" ]; then
  if [ -f "$WORK/materialize_manifest.json" ]; then
    # Bazel output trees are read-only even for their owner: restore write permission
    # before deleting, or a rebuild into the same --out fails with permission errors.
    chmod -R u+w "$WORK" 2>/dev/null || true
    rm -rf "$WORK"
  else
    echo "error: build: $WORK exists and carries no materialize manifest; refusing to delete foreign data" >&2
    exit 3
  fi
fi
bash "$H/scripts/lib/materialize.sh" \
  --lock "$H/env/sources.lock" \
  --out "$WORK" \
  --sources coralnpu > "$out/materialize.log" 2>&1 || {
  echo "error: build: materialize failed; see $out/materialize.log" >&2; exit 1; }
MANIFEST_SHA="$(sha256sum "$WORK/materialize_manifest.json" | awk '{print $1}')"
EXEC_SOURCE_SHA=""
if [ "$CU_EXEC_N" -gt 0 ] || [ "$CU_TRANSPORT" = "1" ]; then
  EXEC_SOURCE_SHA="$(python3 - "$ROOT" "$WORK/materialize_manifest.json" <<'PY'
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from hardware.coral_nexus.scripts.lib.cu_exec_multi_sources import source_receipt
print(source_receipt(Path(sys.argv[1]), json.loads(Path(sys.argv[2]).read_bytes())))
PY
)" || exit 1
fi
echo "[build] materialized fresh work root: $WORK (manifest sha256 $MANIFEST_SHA)"
mutation_sha=""
if [ -n "$mutant" ]; then
  patch="$H/patches/w2/mutants/$mutant.patch"
  mutation_sha=$(sha256sum "$patch" | cut -d' ' -f1) || exit 1
  # As in sources_tool._apply_patches: this copy lives below the outer .git. Without a
  # discovery ceiling git can skip every hunk and return success against an unchanged model.
  for mode in --check --apply; do
    GIT_CEILING_DIRECTORIES="$WORK" git -C "$WORK/coralnpu" apply "$mode" --verbose "$patch" \
      >> "$out/mutation-apply.log" 2>&1 || { cat "$out/mutation-apply.log" >&2; exit 1; }
  done
  if grep -Fq 'Skipped patch' "$out/mutation-apply.log"; then
    echo "error: mutation not applied to the materialized sources" >&2; exit 1
  fi
  echo "[build] applied verification mutant $mutant ($mutation_sha) to the materialized copy only"
fi

SHARED_BAZEL_ROOT="${CN_BUILD_BAZEL_ROOT:-}"
if [ -n "$SHARED_BAZEL_ROOT" ]; then
  if [ -n "$mutant" ]; then
    echo "error: build: CN_BUILD_BAZEL_ROOT cannot be combined with --verification-mutant" >&2
    exit 3
  fi
  mkdir -p "$SHARED_BAZEL_ROOT"
  SHARED_BAZEL_ROOT="$(cd "$SHARED_BAZEL_ROOT" && pwd)"
fi

# ---- in-container offline build script (written into /out, executed inside)
cat > "$out/cosim_build_inside.sh" <<'INSIDE'
#!/usr/bin/env bash
# Runs INSIDE the locked container with --network=none. Builds the
# variant-selected CN C ABI shared library against the offline caches and
# copies it plus its digests into /out.
set -euo pipefail
TARGET="$1"
BAZEL_ROOT="${CN_INSIDE_BAZEL_ROOT:-/work/bazel-root}"
cd /work/coralnpu
mkdir -p "$BAZEL_ROOT" /tmp/bazel-out
bazel --output_user_root="$BAZEL_ROOT" build -c opt \
  --disk_cache=/bcache/disk --repository_cache=/bcache/repo \
  --vendor_dir=/bcache/vendor --symlink_prefix=/tmp/bazel- \
  "$TARGET" > /out/bazel-build.log 2>&1
rc=$?
echo "$rc" > /out/bazel-build-exit-code
cat /out/bazel-build.log
[ "$rc" = 0 ]
exec_root="$(bazel --output_user_root="$BAZEL_ROOT" info output_base)/execroot/_main"
soname="${TARGET##*:}"
so="$(ls "$exec_root"/bazel-out/*/bin/sim/cabi/"$soname" 2>/dev/null | head -1)"
[ -n "$so" ] && [ -f "$so" ] || { echo "error: built library not found under bazel-out" >&2; exit 1; }
rm -f /out/libcn_cosim.so
cp -f "$so" /out/libcn_cosim.so
sha256sum /out/libcn_cosim.so | awk '{print $1}' > /out/library.sha256
sha256sum "$so" | awk -v p="$so" '{print $1"  "p}' > /out/bazel-artifact.sha256
if [ "$BAZEL_ROOT" != "/work/bazel-root" ]; then
  bazel --output_user_root="$BAZEL_ROOT" shutdown >/dev/null 2>&1 || true
fi
# dynamic-link smoke: the library must load and export the ABI v2 entry points.
python3 - <<'PYEOF'
import ctypes
import os
lib = ctypes.CDLL("/out/libcn_cosim.so")
missing = []
for sym in ("bp_abi_info", "bp_begin", "bp_layout", "bp_drive", "bp_tick",
            "bp_collect", "bp_status", "bp_destroy"):
    try:
        getattr(lib, sym)
    except AttributeError:
        missing.append(sym)
if missing:
    raise SystemExit(f"missing exported ABI symbols: {missing}")
if os.environ.get("CN_EXPECT_VME_NATIVE") == "1":
    import ctypes as _ct
    buf = (_ct.c_uint8 * 129)()
    version = lib.bp_vme_abi_info(buf)
    if version != 1:
        raise SystemExit(f"CN_VME_NATIVE library reports extension version {version}, expected 1")
    for sym in ("bp_vme_abi_info", "bp_vme_attach", "bp_vme_status"):
        try:
            getattr(lib, sym)
        except AttributeError:
            raise SystemExit(f"missing CN_VME_NATIVE entry point: {sym}")
if os.environ.get("CN_EXPECT_CU_TRANSPORT") == "1":
    try:
        getattr(lib, "bp_cu_caps")
    except AttributeError:
        raise SystemExit("CN_BUILD_CU_TRANSPORT library does not export bp_cu_caps")
print("dlopen smoke: libcn_cosim.so loads and exports all 8 ABI v2 entry points")
# ---- T002 provider readback: REAL ABI facts of the library just built. Facts only: the CU
# target family (configs/cu_c2_*.yaml) is a separate requirements document and NO CU N or
# capability is claimed here. Export of bp_cu_* does not mean capability (value 0 = not
# compiled in); the receiver-side judgement lives with the provider evidence.
import ctypes as _ct
import json as _json

def _exported(sym):
    try:
        getattr(lib, sym)
        return True
    except AttributeError:
        return False

sbuf = (_ct.c_uint8 * 129)()
session = lib.bp_abi_info(sbuf)
if session != 2:
    raise SystemExit(f"provider readback: bp_abi_info returned {session}, expected frozen session ABI 2")
vbuf = (_ct.c_uint8 * 129)()
lib.bp_vme_abi_info.restype = _ct.c_uint32
vver = lib.bp_vme_abi_info(vbuf)
# bp_vme_abi_info is exported unconditionally and returns 1 only when the CN_VME_NATIVE
# extension is compiled in; 0 is a legitimate fact of the scalar default, not a fault.
if os.environ.get("CN_EXPECT_VME_NATIVE") == "1" and vver != 1:
    raise SystemExit(f"provider readback: VME-native build reports bp_vme_abi_info={vver}, expected 1")
cu_caps = {"exported": _exported("bp_cu_caps")}
if cu_caps["exported"]:
    # Frozen provider contract (CuProvider, cn_cu.h): version+size-checked query; the value
    # comes from *out_version (1 = CU transport receiver built in, 0 = legacy). Bad size or
    # version writes NOTHING. rc != 0 is a provider fault and fails the build fail-closed.
    _fn = lib.bp_cu_caps
    _fn.restype = _ct.c_int
    _fn.argtypes = [
        _ct.c_uint32, _ct.c_void_p, _ct.c_uint32,
        _ct.c_void_p, _ct.c_uint32, _ct.POINTER(_ct.c_uint32),
    ]
    _ver = _ct.c_uint32(0)
    _rc = int(_fn(1, None, 0, None, 0, _ct.byref(_ver)))
    cu_caps["rc"] = _rc
    cu_caps["cu_transport_abi"] = int(_ver.value)
    if _rc != 0:
        raise SystemExit(f"provider readback: bp_cu_caps returned rc={_rc} (provider fault)")
    if os.environ.get("CN_EXPECT_CU_TRANSPORT") == "1" and _ver.value != 1:
        raise SystemExit(
            f"CU transport library reports cu_transport_abi={_ver.value}, expected 1"
        )
facts = {
    "schema": "cn_provider_readback/v1",
    "method": "in-container dlopen of the built libcn_cosim.so (build_config_stage.sh)",
    "dlopen": "ok",
    "symbols": {
        "bp_abi_info": {
            "exported": True,
            "session_abi": int(session),
            "layout_identity": bytes(sbuf).split(b"\0")[0].decode("ascii", "replace"),
        },
        "bp_vme_abi_info": {
            "exported": True,
            "vme_extension_abi": int(vver),
            "protocol_layout_identity": bytes(vbuf).split(b"\0")[0].decode("ascii", "replace"),
        },
        "bp_cu_caps": cu_caps,
        "bp_cu_attach": {"exported": _exported("bp_cu_attach")},
        "bp_cu_bind_commits": {"exported": _exported("bp_cu_bind_commits")},
        "bp_cu_status": {"exported": _exported("bp_cu_status")},
    },
    "scope": "real facts of this build only; exported != capable; no CU requirement or N is claimed",
}
if _exported("bp_cu_n1_pe_open_v1"):
    facts["symbols"]["bp_cu_n1_pe_open_v1"] = {"exported": True}
if os.environ.get("CN_EXPECT_CU_TRANSPORT") == "1":
    query = lib.bp_cu_r5_caps
    query.argtypes = [_ct.c_uint32, _ct.c_uint32, _ct.c_void_p, _ct.c_uint32]
    pins = {}
    for n in range(1, 5):
        row = (_ct.c_uint8 * 96)()
        if query(3, n, row, len(row)) != 0:
            raise SystemExit("provider readback: R5 staging metadata unavailable")
        pins[f"cu_c2_n{n}"] = bytes(row).hex()
    facts["r5_staging"] = pins
    for sym in ("bp_cu_v4_caps", "bp_cu_v4_bind", "bp_cu_v4_attach", "bp_cu_v4_read", "bp_cu_v4_last_reject"):
        if not _exported(sym):
            raise SystemExit(f"provider readback: missing V4 staging symbol {sym}")
    v4_query = lib.bp_cu_v4_caps
    v4_query.restype = _ct.c_int
    v4_query.argtypes = [_ct.c_uint32, _ct.c_uint32, _ct.c_void_p, _ct.c_uint32]
    v4_pins = {}
    for n in range(1, 5):
        row = (_ct.c_uint8 * 96)()
        if v4_query(4, n, row, len(row)) != 0:
            raise SystemExit("provider readback: V4 staging metadata unavailable")
        v4_pins[f"cu_c2_n{n}"] = bytes(row).hex()
    facts["v4_staging"] = v4_pins
    import hashlib as _hashlib
    with open("/work/coralnpu/sim/cabi/cu_exec_v4.json", "rb") as _fh:
        _v4_doc = _json.loads(_fh.read())
    with open("/work/coralnpu/sim/cabi/CU_PROTOCOL_FREEZE.v6.json", "rb") as _fh:
        _v6_raw = _fh.read()
    facts["v4_session_pins"] = {
        "review_revision": int(_v4_doc["review_revision"]),
        "policy_schema": _v4_doc["versions"]["policy_schema"],
        "progress_schema": _v4_doc["versions"]["progress_schema"],
        "table_schema": _v4_doc["versions"]["table_schema"],
        "observation_native_base": _v4_doc["versions"]["observation_native_base"],
        "observation_side_streams": _v4_doc["versions"]["observation_side_streams"],
        "interface_seal_sha256": _hashlib.sha256(_v6_raw).hexdigest(),
    }
with open("/out/provider_readback.json", "w") as fh:
    fh.write(_json.dumps(facts, indent=2, sort_keys=True) + "\n")
print("provider readback: " + _json.dumps(facts["symbols"], sort_keys=True))
PYEOF
INSIDE
chmod +x "$out/cosim_build_inside.sh"

DOCKER_BAZEL_ARGS=()
if [ -n "$SHARED_BAZEL_ROOT" ]; then
  DOCKER_BAZEL_ARGS+=(-e CN_INSIDE_BAZEL_ROOT=/bazel-root -v "$SHARED_BAZEL_ROOT:/bazel-root")
fi
echo "[build] starting offline Bazel build of $BAZEL_TARGET inside $image (network=none)"
docker run --rm --network=none --user "$(id -u):$(id -g)" \
  -e HOME=/tmp \
  -e "CN_EXPECT_VME_NATIVE=$VME_NATIVE" \
  -e "CN_EXPECT_CU_TRANSPORT=$CU_TRANSPORT" \
  "${DOCKER_BAZEL_ARGS[@]}" \
  -v "$WORK:/work" -v "$out:/out" \
  -v "$SEED_ROOT/disk-cache:/bcache/disk" \
  -v "$SEED_ROOT/repo-cache:/bcache/repo" \
  -v "$SEED_ROOT/vendor-cache:/bcache/vendor" \
  "$image" \
  bash /out/cosim_build_inside.sh "$BAZEL_TARGET" > "$out/build-container.log" 2>&1
rc=$?
tail -40 "$out/build-container.log" || true
if [ "$rc" != 0 ]; then
  echo "error: build: container build failed (rc=$rc); see $out/build-container.log and $out/bazel-build.log" >&2
  exit 1
fi
[ -f "$out/libcn_cosim.so" ] || { echo "error: build: libcn_cosim.so missing after successful container rc" >&2; exit 1; }
LIB_SHA="$(cat "$out/library.sha256")"

python3 - "$out" "$image" "$TARGET_NAME" "$CTX_COUNT" "$CONSTRAINTS_SHA" "$BAZEL_TARGET" "$MANIFEST_SHA" "$LIB_SHA" "$mutant" "$mutation_sha" "$VME_NATIVE" "$CU_TRANSPORT" "$CU_EXEC_N" "$EXEC_SOURCE_SHA" "$CU_R5" "$CU_V4" <<'PY' || exit 1
import json, sys
from pathlib import Path

out, image, target, ctx, constraints_sha, bazel_target, manifest_sha, lib_sha = sys.argv[1:9]
exec_n = int(sys.argv[13])
cu_r5 = sys.argv[15] == "1"
cu_v4 = sys.argv[16] == "1"
meta = {
    "schema": "cn_cosim_build/v1",
    "image": image,
    "target": target,
    "context_count": int(ctx),
    "constraints_sha256": constraints_sha,
    "bazel_target": bazel_target,
    "materialize_manifest_sha256": manifest_sha,
    "library_sha256": lib_sha,
    "vme_native": sys.argv[11] == "1",
    "cu_transport": sys.argv[12] == "1",
    "cu_exec_n1": exec_n == 1 and not cu_r5 and not cu_v4,
    "offline": {
        "network": "none",
        "disk_cache": "out/coral_nexus/C005/work-coralnpu/disk-cache",
        "repo_cache": "out/coral_nexus/C005/work-coralnpu/repo-cache",
        "vendor_dir": "out/coral_nexus/C005/work-coralnpu/vendor-cache",
    },
}
if cu_r5:
    meta[f"cu_exec_r5_n{exec_n}"] = True
elif cu_v4:
    meta[f"cu_exec_v4_n{exec_n}"] = True
elif exec_n > 1:
    meta[f"cu_exec_n{exec_n}"] = True
if exec_n or meta["cu_transport"]:
    meta["cu_source_sha256"] = sys.argv[14]
if sys.argv[9]:
    meta["mutation"] = {"name": sys.argv[9], "sha256": sys.argv[10]}
# The in-container dlopen smoke wrote REAL provider facts next to the library; bind them into
# the receipt keyed by the library digest (independent of any self-reported value).
readback = Path(out) / "provider_readback.json"
if readback.is_file():
    facts = json.loads(readback.read_text())
    if facts.get("schema") != "cn_provider_readback/v1":
        raise SystemExit("provider_readback.json carries an unknown schema")
    if ("bp_cu_n1_pe_open_v1" in facts["symbols"]) != (exec_n == 1):
        raise SystemExit("N1 verification observer export does not match the execution target")
    meta["provider_readback"] = facts
else:
    raise SystemExit("provider readback missing: the build receipt must carry real ABI facts")
(Path(out) / "build_meta.json").write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n")
print(json.dumps(meta, indent=2, sort_keys=True))
PY
echo "[build] libcn_cosim.so ($TARGET_NAME, sha256 $LIB_SHA) at $out/libcn_cosim.so"

# Real-model execution readback: R5 (v3) checks live v3 caps/canaries, overlaid
# digests, real cu_hw shape and ABI v3 symbols without running legacy v1/v2
# bind/attach; legacy (v1/v2) remains unchanged.
if [ "$CU_EXEC_N" -gt 0 ] && [ "$CU_R5" = "1" ]; then
docker run --rm -i --network=none --user "$(id -u):$(id -g)" \
  -e "CU_EXEC_N=$CU_EXEC_N" -e "R5_SEAL_SHA=$R5_SEAL_SHA" \
  -v "$WORK:/work:ro" -v "$out:/out" "$image" python3 - <<'PYEOF' || exit 1
import ctypes, hashlib, json, os, yaml
from pathlib import Path

out = Path("/out")
instances = int(os.environ["CU_EXEC_N"])
seal_sha = os.environ["R5_SEAL_SHA"]
provider = f"cu_exec_r5_n{instances}"
lib = ctypes.CDLL(str(out / "libcn_cosim.so"))

def _sym(name):
  try:
    return getattr(lib, name)
  except AttributeError:
    raise SystemExit(f"r5 smoke: missing exported symbol {name}")

class Caps(ctypes.Structure):
  _fields_ = [
    ("version", ctypes.c_uint32), ("tile_count", ctypes.c_uint32),
    ("context_count", ctypes.c_uint32), ("physical_instance_count", ctypes.c_uint32),
    ("target_sha256", ctypes.c_uint8 * 32), ("contract_sha256", ctypes.c_uint8 * 32),
    ("t002_candidate_sha256", ctypes.c_uint8 * 32),
  ]

caps_fn = _sym("bp_cu_exec_caps_v1")
caps_fn.restype = ctypes.c_int
caps_fn.argtypes = [ctypes.c_uint32, ctypes.POINTER(Caps), ctypes.c_uint32]

# Canaries: both earlier versions (1, 2) and short output must refuse without writing.
bad = Caps()
bad.version = 0xDEAD
for wrong_ver in (1, 2):
  if caps_fn(wrong_ver, ctypes.byref(bad), ctypes.sizeof(Caps)) == 0 or bad.version != 0xDEAD:
    raise SystemExit(f"r5 smoke: version-{wrong_ver} caps query must refuse without writing")
if caps_fn(3, ctypes.byref(bad), ctypes.sizeof(Caps) - 1) == 0 or bad.version != 0xDEAD:
  raise SystemExit("r5 smoke: short caps output must refuse without writing")

caps = Caps()
if caps_fn(3, ctypes.byref(caps), ctypes.sizeof(Caps)) != 0 or caps.version != 3:
  raise SystemExit("r5 smoke: version-3 caps query failed")
if (caps.tile_count, caps.context_count, caps.physical_instance_count) != (1, 2, instances):
  raise SystemExit(f"r5 smoke: cu_hw readback shape is not 1/2/{instances}")

# Recompute all three digests independently from the overlaid work-tree artifacts.
protocol = Path("/work/coralnpu/nexus/protocol")
cabi = Path("/work/coralnpu/sim/cabi")
v3_raw = (cabi / "cu_exec_v3.json").read_bytes()
v3_doc = json.loads(v3_raw)
policy_raw = (cabi / "cu_program_policy_v3.yaml").read_bytes()
cfg_doc = yaml.safe_load((protocol / f"cu_c2_n{instances}.yaml").read_bytes())
target = hashlib.sha256(
  json.dumps(cfg_doc["capabilities"], sort_keys=True, separators=(",", ":")).encode()
).digest()
if (
  target.hex() != cfg_doc["capabilities_sha256"]
  or target.hex() != v3_doc["targets"]["supported"][f"cu_c2_n{instances}"]["capabilities_sha256"]
):
  raise SystemExit("r5 smoke: inconsistent target digest")
pins = {
  "hardware/coral_nexus/protocol/cu_exec_v3.json": hashlib.sha256(v3_raw).hexdigest(),
  "hardware/coral_nexus/protocol/cu_program_policy_v3.yaml": hashlib.sha256(policy_raw).hexdigest(),
}
contract = hashlib.sha256(
  json.dumps(pins, sort_keys=True, separators=(",", ":")).encode()
).digest()
r4_seal = hashlib.sha256((protocol / "CU_PROTOCOL_FREEZE.v4.json").read_bytes()).digest()
if r4_seal.hex() != v3_doc["predecessor"]["t002_r4_seal_sha256"]:
  raise SystemExit("r5 smoke: inconsistent R4 predecessor seal")
for field, expect in (
  ("target_sha256", target),
  ("contract_sha256", contract),
  ("t002_candidate_sha256", r4_seal),
):
  got = bytes(getattr(caps, field))
  if got != expect:
    raise SystemExit(f"r5 smoke: caps {field} {got.hex()} != overlaid artifact {expect.hex()}")

# ABI v3 symbol readback + unconditional refusal of legacy v1/v2 exec entry points.
required_v3 = (
  "bp_cu_exec_caps_v1",
  "bp_cu_exec_bind_v3",
  "bp_cu_exec_attach_v3",
  "bp_cu_exec_drive_v1",
  "bp_cu_r5_read",
)
for name in required_v3:
  _sym(name)

bind_v3 = _sym("bp_cu_exec_bind_v3")
bind_v3.restype = ctypes.c_int
bind_v3.argtypes = [
  ctypes.c_uint32, ctypes.POINTER(Caps), ctypes.c_uint32, ctypes.c_void_p,
  ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p,
  ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p),
]
for wrong_ver in (1, 2):
  sim_v3 = ctypes.c_void_p(0x1234)
  if bind_v3(wrong_ver, ctypes.byref(caps), ctypes.sizeof(Caps), None, 0, None, 0, None, 0, 0, ctypes.byref(sim_v3)) == 0 or sim_v3.value != 0x1234:
    raise SystemExit(f"r5 smoke: bp_cu_exec_bind_v3 version-{wrong_ver} must refuse untouched")

bind_v1 = _sym("bp_cu_exec_bind_v1")
bind_v1.restype = ctypes.c_int
bind_v1.argtypes = [
  ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p,
  ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
  ctypes.POINTER(ctypes.c_void_p),
]
sim_out = ctypes.c_void_p(0x1234)
rc_bind_v1 = int(bind_v1(1 if instances == 1 else 2, None, 0, None, 0, None, 0, 0, ctypes.byref(sim_out)))
if rc_bind_v1 != 4 or sim_out.value != 0x1234:
  raise SystemExit(f"r5 smoke: legacy bp_cu_exec_bind_v1 must return CN_ERR_ABI(4) untouched, got rc={rc_bind_v1}")

attach_v1 = _sym("bp_cu_exec_attach_v1")
attach_v1.restype = ctypes.c_int
attach_v1.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32]
rc_attach_v1 = int(attach_v1(None, 1 if instances == 1 else 2, None, 0, 0))
if rc_attach_v1 != 4:
  raise SystemExit(f"r5 smoke: legacy bp_cu_exec_attach_v1 must return CN_ERR_ABI(4), got rc={rc_attach_v1}")

# Verify bp_cu_caps reports the exact compiled physical instance count for this N.
class CuCaps(ctypes.Structure):
  _fields_ = [
    ("abi_version", ctypes.c_uint32), ("capability", ctypes.c_uint32),
    ("session_abi_version", ctypes.c_uint32), ("vme_ext_version", ctypes.c_uint32),
    ("cu_transport_version", ctypes.c_uint32), ("cu_execute_grant", ctypes.c_uint32),
    ("tile_count", ctypes.c_uint32), ("context_count", ctypes.c_uint32),
    ("physical_instance_count", ctypes.c_uint32), ("supported_entry_class_mask", ctypes.c_uint32),
    ("max_envelopes", ctypes.c_uint32), ("envelope_max_bytes", ctypes.c_uint32),
    ("reserved0", ctypes.c_uint32), ("numeric_profile_id", ctypes.c_char * 32),
    ("provider_caps_sha256", ctypes.c_uint8 * 32), ("contract_sha256", ctypes.c_uint8 * 32),
  ]

cu_caps_fn = _sym("bp_cu_caps")
cu_caps_fn.restype = ctypes.c_int
cu_caps_fn.argtypes = [
  ctypes.c_uint32, ctypes.POINTER(CuCaps), ctypes.c_uint32,
  ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32),
]
cu_caps = CuCaps()
cu_ver = ctypes.c_uint32(0)
if cu_caps_fn(1, ctypes.byref(cu_caps), ctypes.sizeof(CuCaps), None, 0, ctypes.byref(cu_ver)) != 0:
  raise SystemExit("r5 smoke: bp_cu_caps query failed")
if (cu_ver.value, cu_caps.tile_count, cu_caps.context_count, cu_caps.physical_instance_count) != (1, 1, 2, instances):
  raise SystemExit(f"r5 smoke: bp_cu_caps shape mismatch for N={instances}")

facts = {
  "schema": f"cn_{provider}_readback/v3",
  "method": f"in-container dlopen of the built {provider} provider",
  "interface_seal_sha256": seal_sha,
  "symbols": {
    **{name: {"exported": True} for name in required_v3},
    "bp_cu_exec_bind_v1": {"exported": True, "refused_rc": rc_bind_v1},
    "bp_cu_exec_attach_v1": {"exported": True, "refused_rc": rc_attach_v1},
  },
  "caps": {
    "version": int(caps.version),
    "tile_count": int(caps.tile_count),
    "context_count": int(caps.context_count),
    "physical_instance_count": int(caps.physical_instance_count),
    "hw_shape_source": "cu_hw_tiles_o32/cu_hw_contexts_o32/cu_hw_instances_o32 of a real model",
    "contract_sha256": bytes(caps.contract_sha256).hex(),
    "target_caps_sha256": bytes(caps.target_sha256).hex(),
    "t002_candidate_sha256": bytes(caps.t002_candidate_sha256).hex(),
  },
  "provider_caps_sha256": bytes(cu_caps.provider_caps_sha256).hex(),
  "refusals": [
    "version-1 and version-2 caps queries refused without writing",
    "short caps output refused without writing",
    "bp_cu_exec_bind_v3 version-1 and version-2 refused untouched",
    "legacy bp_cu_exec_bind_v1 refused unconditionally (CN_ERR_ABI)",
    "legacy bp_cu_exec_attach_v1 refused unconditionally (CN_ERR_ABI)",
  ],
  "positive": "caps digests == overlaid R5 artifacts; live cu_hw shape == 1/2/N; v3 ABI symbols exported",
}
(out / f"{provider}_readback.json").write_text(json.dumps(facts, indent=2, sort_keys=True) + "\n")
print(f"{provider} readback: " + json.dumps(facts["caps"], sort_keys=True))
PYEOF
elif [ "$CU_EXEC_N" -gt 0 ] && [ "$CU_V4" = "1" ]; then
docker run --rm -i --network=none --user "$(id -u):$(id -g)" \
  -e "CU_EXEC_N=$CU_EXEC_N" -e "V4_SEAL_SHA=$V4_SEAL_SHA" \
  -v "$WORK:/work:ro" -v "$out:/out" "$image" python3 - <<'PYEOF' || exit 1
import ctypes, hashlib, json, os, yaml
from pathlib import Path

out = Path("/out")
instances = int(os.environ["CU_EXEC_N"])
seal_sha = os.environ["V4_SEAL_SHA"]
provider = f"cu_exec_v4_n{instances}"
lib = ctypes.CDLL(str(out / "libcn_cosim.so"))

def _sym(name):
  try:
    return getattr(lib, name)
  except AttributeError:
    raise SystemExit(f"v4 smoke: missing exported symbol {name}")

def _has(name):
  try:
    getattr(lib, name)
    return True
  except AttributeError:
    return False

class Caps(ctypes.Structure):
  _fields_ = [
    ("version", ctypes.c_uint32), ("tile_count", ctypes.c_uint32),
    ("context_count", ctypes.c_uint32), ("physical_instance_count", ctypes.c_uint32),
    ("target_sha256", ctypes.c_uint8 * 32), ("contract_sha256", ctypes.c_uint8 * 32),
    ("t002_candidate_sha256", ctypes.c_uint8 * 32),
  ]

caps_fn = _sym("bp_cu_exec_caps_v1")
caps_fn.restype = ctypes.c_int
caps_fn.argtypes = [ctypes.c_uint32, ctypes.POINTER(Caps), ctypes.c_uint32]

# Canaries: non-v4 versions (1, 2, 3, 5) and short output must refuse without writing.
bad = Caps()
bad.version = 0xDEAD
for wrong_ver in (1, 2, 3, 5):
  if caps_fn(wrong_ver, ctypes.byref(bad), ctypes.sizeof(Caps)) == 0 or bad.version != 0xDEAD:
    raise SystemExit(f"v4 smoke: version-{wrong_ver} caps query must refuse without writing")
if caps_fn(4, ctypes.byref(bad), ctypes.sizeof(Caps) - 1) == 0 or bad.version != 0xDEAD:
  raise SystemExit("v4 smoke: short caps output must refuse without writing")

caps = Caps()
if caps_fn(4, ctypes.byref(caps), ctypes.sizeof(Caps)) != 0 or caps.version != 4:
  raise SystemExit("v4 smoke: version-4 caps query failed")
if (caps.tile_count, caps.context_count, caps.physical_instance_count) != (1, 2, instances):
  raise SystemExit(f"v4 smoke: cu_hw readback shape is not 1/2/{instances}")

# Recompute all three digests independently from the overlaid work-tree artifacts.
protocol = Path("/work/coralnpu/nexus/protocol")
cabi = Path("/work/coralnpu/sim/cabi")
v4_raw = (cabi / "cu_exec_v4.json").read_bytes()
v4_doc = json.loads(v4_raw)
policy_raw = (cabi / "cu_program_policy_v4.yaml").read_bytes()
probe_raw = (cabi / "cu_v4_control_and_probe.yaml").read_bytes()
cfg_doc = yaml.safe_load((protocol / f"cu_c2_n{instances}.yaml").read_bytes())
target = hashlib.sha256(
  json.dumps(cfg_doc["capabilities"], sort_keys=True, separators=(",", ":")).encode()
).digest()
if (
  target.hex() != cfg_doc["capabilities_sha256"]
  or target.hex() != v4_doc["targets"]["supported"][f"cu_c2_n{instances}"]["capabilities_sha256"]
):
  raise SystemExit("v4 smoke: inconsistent target digest")
pins = {
  "hardware/coral_nexus/protocol/cu_exec_v4.json": hashlib.sha256(v4_raw).hexdigest(),
  "hardware/coral_nexus/protocol/cu_program_policy_v4.yaml": hashlib.sha256(policy_raw).hexdigest(),
  "hardware/coral_nexus/protocol/cu_v4_control_and_probe.yaml": hashlib.sha256(probe_raw).hexdigest(),
}
contract = hashlib.sha256(
  json.dumps(pins, sort_keys=True, separators=(",", ":")).encode()
).digest()
r5_seal = hashlib.sha256((cabi / "CU_PROTOCOL_FREEZE.v5.json").read_bytes()).digest()
if r5_seal.hex() != v4_doc["predecessor"]["t002_r5_seal_sha256"]:
  raise SystemExit("v4 smoke: inconsistent R5 predecessor seal")
v6_seal_hex = hashlib.sha256((cabi / "CU_PROTOCOL_FREEZE.v6.json").read_bytes()).hexdigest()
if v6_seal_hex != seal_sha:
  raise SystemExit(f"v4 smoke: overlaid R6 seal {v6_seal_hex} != expected {seal_sha}")
for field, expect in (
  ("target_sha256", target),
  ("contract_sha256", contract),
  ("t002_candidate_sha256", r5_seal),
):
  got = bytes(getattr(caps, field))
  if got != expect:
    raise SystemExit(f"v4 smoke: caps {field} {got.hex()} != overlaid artifact {expect.hex()}")

# ABI v4 symbol readback + strict absence of R5 staging symbols.
required_v4 = (
  "bp_cu_exec_caps_v1",
  "bp_cu_exec_bind_v4",
  "bp_cu_exec_attach_v4",
  "bp_cu_exec_drive_v1",
  "bp_cu_v4_read",
  "bp_cu_v4_last_reject",
  "bp_cu_v4_probe_open_v1",
  "bp_cu_v4_probe_w1_event_v1",
)
for name in required_v4:
  _sym(name)
for forbidden in ("bp_cu_r5_caps", "bp_cu_r5_bind", "bp_cu_r5_attach", "bp_cu_r5_read"):
  if _has(forbidden):
    raise SystemExit(f"v4 smoke: forbidden R5 staging symbol {forbidden} exported in V4 library")

bind_v4 = _sym("bp_cu_exec_bind_v4")
bind_v4.restype = ctypes.c_int
bind_v4.argtypes = [
  ctypes.c_uint32, ctypes.POINTER(Caps), ctypes.c_uint32, ctypes.c_void_p,
  ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p,
  ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p),
]
for wrong_ver in (1, 2, 3):
  sim_v4 = ctypes.c_void_p(0x1234)
  if bind_v4(wrong_ver, ctypes.byref(caps), ctypes.sizeof(Caps), None, 0, None, 0, None, 0, 0, ctypes.byref(sim_v4)) == 0 or sim_v4.value != 0x1234:
    raise SystemExit(f"v4 smoke: bp_cu_exec_bind_v4 version-{wrong_ver} must refuse untouched")

# Unconditional CN_ERR_ABI(4) refusal of v1/v2 and v3 exec entry points.
bind_v1 = _sym("bp_cu_exec_bind_v1")
bind_v1.restype = ctypes.c_int
bind_v1.argtypes = [
  ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p,
  ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
  ctypes.POINTER(ctypes.c_void_p),
]
sim_out = ctypes.c_void_p(0x1234)
rc_bind_v1 = int(bind_v1(1 if instances == 1 else 2, None, 0, None, 0, None, 0, 0, ctypes.byref(sim_out)))
if rc_bind_v1 != 4 or sim_out.value != 0x1234:
  raise SystemExit(f"v4 smoke: legacy bp_cu_exec_bind_v1 must return CN_ERR_ABI(4) untouched, got rc={rc_bind_v1}")

attach_v1 = _sym("bp_cu_exec_attach_v1")
attach_v1.restype = ctypes.c_int
attach_v1.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32]
rc_attach_v1 = int(attach_v1(None, 1 if instances == 1 else 2, None, 0, 0))
if rc_attach_v1 != 4:
  raise SystemExit(f"v4 smoke: legacy bp_cu_exec_attach_v1 must return CN_ERR_ABI(4), got rc={rc_attach_v1}")

bind_v3 = _sym("bp_cu_exec_bind_v3")
bind_v3.restype = ctypes.c_int
bind_v3.argtypes = [
  ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p,
  ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p,
  ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p),
]
sim_v3 = ctypes.c_void_p(0x5678)
rc_bind_v3 = int(bind_v3(3, None, 0, None, 0, None, 0, None, 0, 0, ctypes.byref(sim_v3)))
if rc_bind_v3 != 4 or sim_v3.value != 0x5678:
  raise SystemExit(f"v4 smoke: R5 bp_cu_exec_bind_v3 must return CN_ERR_ABI(4) untouched, got rc={rc_bind_v3}")

attach_v3 = _sym("bp_cu_exec_attach_v3")
attach_v3.restype = ctypes.c_int
attach_v3.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32]
rc_attach_v3 = int(attach_v3(None, 3, None, 0, 0))
if rc_attach_v3 != 4:
  raise SystemExit(f"v4 smoke: R5 bp_cu_exec_attach_v3 must return CN_ERR_ABI(4), got rc={rc_attach_v3}")

# Legacy bp_begin handle refused by bp_cu_exec_attach_v4 without mutating v4_last_reject.
class BeginCfg(ctypes.Structure):
  _fields_ = [
    ("abi_version", ctypes.c_uint32), ("tile_count", ctypes.c_uint32),
    ("ready_seed", ctypes.c_uint32), ("inject_fatal_at_tick", ctypes.c_int32),
    ("inject_abort_at_tick", ctypes.c_int32), ("trace", ctypes.c_uint8),
    ("stub_flags", ctypes.c_uint8), ("cfg_reserved", ctypes.c_uint16),
    ("tile_id", ctypes.c_uint32), ("setup_count", ctypes.c_uint32),
    ("cfg_reserved2", ctypes.c_uint32), ("setups", ctypes.c_void_p),
  ]

lib.bp_begin.argtypes = [ctypes.POINTER(BeginCfg)]
lib.bp_begin.restype = ctypes.c_void_p
lib.bp_destroy.argtypes = [ctypes.c_void_p]
lib.bp_destroy.restype = None
attach_v4 = _sym("bp_cu_exec_attach_v4")
attach_v4.restype = ctypes.c_int
attach_v4.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32]
last_rej_fn = _sym("bp_cu_v4_last_reject")
last_rej_fn.restype = ctypes.c_int
last_rej_fn.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32)]

legacy_ptr = lib.bp_begin(ctypes.byref(BeginCfg(abi_version=2, tile_count=1,
                                                inject_fatal_at_tick=-1,
                                                inject_abort_at_tick=-1)))
if not legacy_ptr:
  raise SystemExit("v4 smoke: legacy bp_begin failed")
legacy_h = ctypes.c_void_p(legacy_ptr)
rc_legacy_attach = int(attach_v4(legacy_h, 4, None, 0, 0))
rej_code = ctypes.c_uint32(0xBEEF)
rc_last_rej = int(last_rej_fn(legacy_h, 4, ctypes.byref(rej_code)))
lib.bp_destroy(legacy_h)
if rc_legacy_attach != 2 or rc_last_rej != 0 or rej_code.value != 0:
  raise SystemExit(
    f"v4 smoke: legacy bp_begin attach must return CN_ERR_STATE(2) leaving v4_last_reject=0, "
    f"got attach={rc_legacy_attach} last_rej_rc={rc_last_rej} code={rej_code.value}"
  )

# Verify bp_cu_caps reports the exact compiled physical instance count for this N.
class CuCaps(ctypes.Structure):
  _fields_ = [
    ("abi_version", ctypes.c_uint32), ("capability", ctypes.c_uint32),
    ("session_abi_version", ctypes.c_uint32), ("vme_ext_version", ctypes.c_uint32),
    ("cu_transport_version", ctypes.c_uint32), ("cu_execute_grant", ctypes.c_uint32),
    ("tile_count", ctypes.c_uint32), ("context_count", ctypes.c_uint32),
    ("physical_instance_count", ctypes.c_uint32), ("supported_entry_class_mask", ctypes.c_uint32),
    ("max_envelopes", ctypes.c_uint32), ("envelope_max_bytes", ctypes.c_uint32),
    ("reserved0", ctypes.c_uint32), ("numeric_profile_id", ctypes.c_char * 32),
    ("provider_caps_sha256", ctypes.c_uint8 * 32), ("contract_sha256", ctypes.c_uint8 * 32),
  ]

cu_caps_fn = _sym("bp_cu_caps")
cu_caps_fn.restype = ctypes.c_int
cu_caps_fn.argtypes = [
  ctypes.c_uint32, ctypes.POINTER(CuCaps), ctypes.c_uint32,
  ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32),
]
cu_caps = CuCaps()
cu_ver = ctypes.c_uint32(0)
if cu_caps_fn(1, ctypes.byref(cu_caps), ctypes.sizeof(CuCaps), None, 0, ctypes.byref(cu_ver)) != 0:
  raise SystemExit("v4 smoke: bp_cu_caps query failed")
if (cu_ver.value, cu_caps.tile_count, cu_caps.context_count, cu_caps.physical_instance_count) != (1, 1, 2, instances):
  raise SystemExit(f"v4 smoke: bp_cu_caps shape mismatch for N={instances}")

session_pins = {
  "review_revision": int(v4_doc["review_revision"]),
  "policy_schema": v4_doc["versions"]["policy_schema"],
  "progress_schema": v4_doc["versions"]["progress_schema"],
  "table_schema": v4_doc["versions"]["table_schema"],
  "observation_native_base": v4_doc["versions"]["observation_native_base"],
  "observation_side_streams": v4_doc["versions"]["observation_side_streams"],
  "interface_seal_sha256": v6_seal_hex,
}
facts = {
  "schema": f"cn_{provider}_readback/v4",
  "method": f"in-container dlopen of the built {provider} provider",
  "interface_seal_sha256": seal_sha,
  "session_pins": session_pins,
  "symbols": {
    **{name: {"exported": True} for name in required_v4},
    "bp_cu_exec_bind_v1": {"exported": True, "refused_rc": rc_bind_v1},
    "bp_cu_exec_attach_v1": {"exported": True, "refused_rc": rc_attach_v1},
    "bp_cu_exec_bind_v3": {"exported": True, "refused_rc": rc_bind_v3},
    "bp_cu_exec_attach_v3": {"exported": True, "refused_rc": rc_attach_v3},
  },
  "caps": {
    "version": int(caps.version),
    "tile_count": int(caps.tile_count),
    "context_count": int(caps.context_count),
    "physical_instance_count": int(caps.physical_instance_count),
    "hw_shape_source": "cu_hw_tiles_o32/cu_hw_contexts_o32/cu_hw_instances_o32 of a real model",
    "contract_sha256": bytes(caps.contract_sha256).hex(),
    "target_caps_sha256": bytes(caps.target_sha256).hex(),
    "t002_candidate_sha256": bytes(caps.t002_candidate_sha256).hex(),
  },
  "provider_caps_sha256": bytes(cu_caps.provider_caps_sha256).hex(),
  "refusals": [
    "version-1, version-2, version-3, and version-5 caps queries refused without writing",
    "short caps output refused without writing",
    "bp_cu_exec_bind_v4 version-1/2/3 refused untouched",
    "legacy bp_cu_exec_bind_v1 refused unconditionally (CN_ERR_ABI)",
    "legacy bp_cu_exec_attach_v1 refused unconditionally (CN_ERR_ABI)",
    "R5 bp_cu_exec_bind_v3 refused unconditionally (CN_ERR_ABI)",
    "R5 bp_cu_exec_attach_v3 refused unconditionally (CN_ERR_ABI)",
    "bp_cu_exec_attach_v4 on legacy bp_begin handle refused (CN_ERR_STATE) without mutating v4_last_reject",
  ],
  "positive": "caps digests == overlaid V4 artifacts; live cu_hw shape == 1/2/N; v4 ABI symbols exported; R5 staging symbols absent",
}
(out / f"{provider}_readback.json").write_text(json.dumps(facts, indent=2, sort_keys=True) + "\n")
print(f"{provider} readback: " + json.dumps(facts["caps"], sort_keys=True))
PYEOF
elif [ "$CU_EXEC_N" -gt 0 ]; then
docker run --rm -i --network=none --user "$(id -u):$(id -g)" \
  -e "CU_EXEC_N=$CU_EXEC_N" -v "$WORK:/work:ro" -v "$out:/out" "$image" python3 - <<'PYEOF' || exit 1
import ctypes, hashlib, json, os, struct, yaml
from pathlib import Path

out = Path("/out")
instances = int(os.environ["CU_EXEC_N"])
version = 1 if instances == 1 else 2
provider = f"cu_exec_n{instances}"
lib = ctypes.CDLL(str(out / "libcn_cosim.so"))

class Caps(ctypes.Structure):
  _fields_ = [
    ("version", ctypes.c_uint32), ("tile_count", ctypes.c_uint32),
    ("context_count", ctypes.c_uint32), ("physical_instance_count", ctypes.c_uint32),
    ("target_sha256", ctypes.c_uint8 * 32), ("contract_sha256", ctypes.c_uint8 * 32),
    ("t002_candidate_sha256", ctypes.c_uint8 * 32),
  ]

caps_fn = lib.bp_cu_exec_caps_v1
caps_fn.restype = ctypes.c_int
caps_fn.argtypes = [ctypes.c_uint32, ctypes.POINTER(Caps), ctypes.c_uint32]

# canary: wrong version / short output write NOTHING
bad = Caps()
bad.version = 0xDEAD
if caps_fn(3 - version, ctypes.byref(bad), ctypes.sizeof(Caps)) == 0 or bad.version != 0xDEAD:
  raise SystemExit("exec smoke: wrong-version caps query must refuse without writing")
if caps_fn(version, ctypes.byref(bad), ctypes.sizeof(Caps) - 1) == 0 or bad.version != 0xDEAD:
  raise SystemExit("exec smoke: short caps output must refuse without writing")

caps = Caps()
if caps_fn(version, ctypes.byref(caps), ctypes.sizeof(Caps)) != 0 or caps.version != version:
  raise SystemExit("exec smoke: caps query failed")

protocol = Path("/work/coralnpu/nexus/protocol")
if instances == 4:
  identity, revision = "cu_exec_quad.json", 4
elif instances == 1:
  identity, revision = "cu_exec_n1_candidate.json", 2
else:
  identity, revision = "cu_exec_multi.json", 3
candidate = (protocol / identity).read_bytes()
cand = json.loads(candidate)
seal = (protocol / f"CU_PROTOCOL_FREEZE.v{revision}.json").read_bytes()
freeze = json.loads(seal)
if instances == 4:
  projection = (protocol / "cu_exec_multi.json").read_bytes()
  if (cand["target"] != "cu_c2_n4" or cand["t002_seal_sha256"] != hashlib.sha256(seal).hexdigest()
      or cand["projection_sha256"] != hashlib.sha256(projection).hexdigest()):
    raise SystemExit("exec smoke: N4 requires the exact T002 r4 seal and inherited v2 projection")
cfg_doc = yaml.safe_load((protocol / f"cu_c2_n{instances}.yaml").read_bytes())
target = hashlib.sha256(json.dumps(cfg_doc["capabilities"], sort_keys=True, separators=(",", ":")).encode()).digest()
if target.hex() != cfg_doc["capabilities_sha256"] or (instances == 1 and target.hex() != cand["target_caps_sha256"]):
  raise SystemExit("exec smoke: inconsistent target digest")
if cand["t002_candidate_sha256"] != freeze["candidate_sha256"]:
  raise SystemExit("exec smoke: stale T002 predecessor")
digests = {
  "contract_sha256": hashlib.sha256(candidate).digest(),
  "target_sha256": target,
  "t002_candidate_sha256": bytes.fromhex(freeze["candidate_sha256"]),
}
for field, expect in digests.items():
  got = bytes(getattr(caps, field))
  if got != expect:
    raise SystemExit(f"exec smoke: caps {field} {got.hex()} != overlaid artifact {expect.hex()}")
if (caps.tile_count, caps.context_count, caps.physical_instance_count) != (1, 2, instances):
  raise SystemExit(f"exec smoke: cu_hw readback shape is not 1/2/{instances}")

# Structural inputs, not execution evidence. Reuse the signed action vector;
# v2 appends independently selected overlapping operation permissions.
if instances == 1:
  vectors = [cand["vectors"][name] for name in ("cu_affine_frame", "cu_fuse_matmul_relu")]
else:
  base = json.loads((protocol / "cu_exec_n1_candidate.json").read_bytes())
  actions = base["vectors"]["cu_fuse_matmul_relu"]
  ref = json.loads((protocol / "w3_vme_mode_tables_v1.json").read_bytes())["reference"]
  modes = {r["name"]: (r["mtype"], r["vtype"]) for r in ref["modes"] if r["enabled"] is True}
  vectors = []
  for mode in ("BF16-MAC-TK1", "BF16-MAC-TK2"):
    ops = [
      [0, 1, 0, 0, 4, 328, *modes["FP32-MAC"], 0],
      [0, 0, 1, 0, 4, 328, *modes[mode], 1],
      [0, 0, 0, 1, 4, 328, *modes["FP32-MAC"], 0],
    ]
    vectors.append([[*actions[0], len(ops)], *actions[1:], *ops])
class Setup(ctypes.Structure):
  _fields_ = [
    ("program_id", ctypes.c_uint64), ("version", ctypes.c_uint64),
    ("package_hash", ctypes.c_uint8 * 32), ("program_epoch", ctypes.c_uint64),
    ("slot_address", ctypes.c_uint64), ("text_base", ctypes.c_uint64),
    ("text_bytes", ctypes.c_uint64), ("text_sha256", ctypes.c_uint8 * 32),
    ("entry_pc", ctypes.c_uint64),
  ]

class Commit(ctypes.Structure):
  _fields_ = [
    ("setup", Setup), ("target_sha256", ctypes.c_uint8 * 32),
    ("table_sha256", ctypes.c_uint8 * 32),
    ("table_bytes", ctypes.c_uint32), ("reserved_zero", ctypes.c_uint32),
  ]

class Upload(ctypes.Structure):
  _fields_ = [
    ("setup", Setup), ("table", ctypes.POINTER(ctypes.c_uint8)),
    ("table_bytes", ctypes.c_uint32), ("reserved_zero", ctypes.c_uint32),
  ]

class BeginCfg(ctypes.Structure):
  _fields_ = [
    ("abi_version", ctypes.c_uint32), ("tile_count", ctypes.c_uint32),
    ("ready_seed", ctypes.c_uint32), ("inject_fatal_at_tick", ctypes.c_int32),
    ("inject_abort_at_tick", ctypes.c_int32), ("trace", ctypes.c_uint8),
    ("stub_flags", ctypes.c_uint8), ("cfg_reserved", ctypes.c_uint16),
    ("tile_id", ctypes.c_uint32), ("setup_count", ctypes.c_uint32),
    ("cfg_reserved2", ctypes.c_uint32), ("setups", ctypes.POINTER(Setup)),
  ]

EPOCH64 = (1 << 40) + 7  # prove the 64-bit epoch survives (a 32-bit cap would drop it)
setups = (Setup * 2)()
commits = (Commit * 2)()
uploads = (Upload * 2)()
tables = []
for j, vector in enumerate(vectors):
  blob = b"".join(struct.pack("<Q", w) for row in vector for w in row)
  tables.append((ctypes.c_uint8 * len(blob)).from_buffer_copy(blob))
  s = setups[j]
  s.program_id, s.version, s.program_epoch = j + 1, 1, EPOCH64 + j
  s.slot_address = s.text_base = j * (cfg_doc["memory"]["itcm_bytes"] // 2)
  s.text_bytes, s.entry_pc = 328, s.text_base
  for arr in (s.package_hash, s.text_sha256):
    for k in range(32):
      arr[k] = (j * 31 + k) & 0xFF
  commits[j].setup = s
  commits[j].target_sha256[:] = target
  commits[j].table_sha256[:] = hashlib.sha256(blob).digest()
  commits[j].table_bytes = len(blob)
  uploads[j].setup = s
  uploads[j].table = ctypes.cast(tables[j], ctypes.POINTER(ctypes.c_uint8))
  uploads[j].table_bytes = len(blob)

cfg = BeginCfg(abi_version=2, tile_count=1, inject_fatal_at_tick=-1,
               inject_abort_at_tick=-1, setup_count=2, setups=setups)
bind_fn = lib.bp_cu_exec_bind_v1
bind_fn.restype = ctypes.c_int
bind_fn.argtypes = [
  ctypes.c_uint32, ctypes.POINTER(Caps), ctypes.c_uint32, ctypes.POINTER(BeginCfg),
  ctypes.c_uint32, ctypes.POINTER(Commit), ctypes.c_uint32, ctypes.c_uint32,
  ctypes.POINTER(ctypes.c_void_p),
]
attach_fn = lib.bp_cu_exec_attach_v1
attach_fn.restype = ctypes.c_int
attach_fn.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(Upload), ctypes.c_uint32, ctypes.c_uint32]

sim = ctypes.c_void_p()
# A shared v2 layout is not a shared identity. Change one field at a time,
# retaining valid N4 commitments and requiring refusal before session creation.
foreign = {"tile_count": 2}
if instances == 4:
  n3 = yaml.safe_load((protocol / "cu_c2_n3.yaml").read_bytes())
  foreign.update(
    physical_instance_count=3,
    target_sha256=bytes.fromhex(n3["capabilities_sha256"]),
    contract_sha256=hashlib.sha256(projection).digest(),
    t002_candidate_sha256=bytes.fromhex(json.loads(projection)["t002_candidate_sha256"]),
  )
for field, value in foreign.items():
  wrong = Caps.from_buffer_copy(caps)
  if isinstance(value, bytes):
    getattr(wrong, field)[:] = value
  else:
    setattr(wrong, field, value)
  if bind_fn(version, ctypes.byref(wrong), ctypes.sizeof(Caps), ctypes.byref(cfg),
             ctypes.sizeof(BeginCfg), commits, 2, ctypes.sizeof(Commit),
             ctypes.byref(sim)) != 4 or sim.value:
    raise SystemExit(f"exec smoke: bind did not refuse foreign {field} without creating a session")
rc = bind_fn(version, ctypes.byref(caps), ctypes.sizeof(Caps), ctypes.byref(cfg),
             ctypes.sizeof(BeginCfg), commits, 2, ctypes.sizeof(Commit),
             ctypes.byref(sim))
if rc != 0 or not sim.value:
  raise SystemExit(f"exec smoke: positive bind failed rc={rc}")
lib.bp_drive.restype = ctypes.c_int
lib.bp_drive.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
if lib.bp_drive(sim, None) != 2:
  raise SystemExit("exec smoke: bare bp_drive must refuse an exec handle")
lib.bp_cu_attach.restype = ctypes.c_int
if lib.bp_cu_attach(sim, 1, 0, None, 0) not in (1, 2):
  raise SystemExit("exec smoke: v1 bp_cu_attach must refuse an exec handle")
lib.bp_tick.restype = ctypes.c_int
lib.bp_tick.argtypes = [ctypes.c_void_p]
if lib.bp_tick(sim) != 2:
  raise SystemExit("exec smoke: tick before attach/frozen exec drive must refuse")
uploads[1].setup.program_epoch ^= 1 << 40
if attach_fn(sim, version, uploads, 2, ctypes.sizeof(Upload)) != 4:
  raise SystemExit("exec smoke: uncounted second-slot high epoch bits were accepted")
uploads[1].setup.program_epoch ^= 1 << 40
if attach_fn(sim, 3 - version, uploads, 2, ctypes.sizeof(Upload)) != 4:
  raise SystemExit("exec smoke: wrong projection version accepted")
if attach_fn(sim, version, uploads, 2, ctypes.sizeof(Upload)) != 0:
  raise SystemExit("exec smoke: atomic retry with both correct vectors failed")
if attach_fn(sim, version, uploads, 2, ctypes.sizeof(Upload)) != 2:
  raise SystemExit("exec smoke: a second attach must be refused")
lib.bp_destroy.argtypes = [ctypes.c_void_p]
lib.bp_destroy.restype = None
lib.bp_destroy(sim)

# the reverse direction: a legacy bp_begin session never reaches exec entries
lib.bp_begin.argtypes = [ctypes.POINTER(BeginCfg)]
lib.bp_begin.restype = ctypes.c_void_p
legacy = lib.bp_begin(ctypes.byref(BeginCfg(abi_version=2, tile_count=1,
                                            inject_fatal_at_tick=-1,
                                            inject_abort_at_tick=-1)))
if not legacy:
  raise SystemExit("exec smoke: legacy bp_begin failed")
legacy_h = ctypes.c_void_p(legacy)
if attach_fn(legacy_h, version, uploads, 2, ctypes.sizeof(Upload)) != 2:
  raise SystemExit("exec smoke: exec attach must refuse a legacy handle")
lib.bp_destroy(legacy_h)

facts = {
  "schema": f"cn_{provider}_readback/v{version}",
  "method": f"in-container dlopen of the built {provider} provider",
  "caps": {
    "version": int(caps.version),
    "tile_count": int(caps.tile_count),
    "context_count": int(caps.context_count),
    "physical_instance_count": int(caps.physical_instance_count),
    "hw_shape_source": "cu_hw_tiles_o32/cu_hw_contexts_o32/cu_hw_instances_o32 of a real model",
    "contract_sha256": bytes(caps.contract_sha256).hex(),
    "target_caps_sha256": bytes(caps.target_sha256).hex(),
    "t002_candidate_sha256": bytes(caps.t002_candidate_sha256).hex(),
  },
  "refusals": [
    "wrong-version/short caps writes nothing",
    "bind with wrong cu_hw shape refused (CN_ERR_ABI)",
    *[f"bind with N3 {field} refused (CN_ERR_ABI)" for field in foreign if field != "tile_count"],
    "bare bp_drive on exec handle refused (CN_ERR_STATE)",
    "v1 bp_cu_attach on exec handle refused",
    "tick before attach refused (CN_ERR_STATE)",
    "wrong high epoch in second slot and wrong projection version refused before atomic retry",
    "second attach refused",
    "exec attach on legacy bp_begin handle refused (CN_ERR_STATE)",
  ],
  "positive": "caps digests == overlaid artifacts; two-slot structural bind+attach on a real session",
  "program_epoch_64bit_preserved": True,
}
(out / f"{provider}_readback.json").write_text(json.dumps(facts, indent=2, sort_keys=True) + "\n")
print(f"{provider} readback: " + json.dumps(facts["caps"], sort_keys=True))
PYEOF
fi

# The exec provider smoke ran after the receipt above; bind its REAL readback
# facts into the same receipt (fail closed when the flag says they must exist).
if [ "$CU_EXEC_N" -gt 0 ]; then
python3 - "$out" "$CU_EXEC_N" "$CU_R5" "$R5_SEAL_SHA" "$CU_V4" "$V4_SEAL_SHA" <<'PY' || exit 1
import json, sys
from pathlib import Path

out = Path(sys.argv[1])
meta = json.loads((out / "build_meta.json").read_text())
exec_n = sys.argv[2]
cu_r5 = sys.argv[3] == "1"
cu_v4 = sys.argv[5] == "1"
if cu_r5:
    key = f"cu_exec_r5_n{exec_n}_readback"
    version = 3
elif cu_v4:
    key = f"cu_exec_v4_n{exec_n}_readback"
    version = 4
else:
    key = f"cu_exec_n{exec_n}_readback"
    version = 1 if exec_n == "1" else 2
readback = out / f"{key}.json"
if not readback.is_file():
    raise SystemExit(f"{key} missing: the exec build receipt must carry real provider facts")
facts = json.loads(readback.read_text())
if facts.get("schema") != f"cn_{key}/v{version}":
    raise SystemExit(f"{key}.json carries an unknown schema")
if cu_r5 and facts.get("interface_seal_sha256") != sys.argv[4]:
    raise SystemExit(f"{key}.json interface_seal_sha256 mismatch")
if cu_v4 and facts.get("interface_seal_sha256") != sys.argv[6]:
    raise SystemExit(f"{key}.json interface_seal_sha256 mismatch")
meta[key] = facts
(out / "build_meta.json").write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n")
print(f"build_meta bound with {key}")
PY
fi
