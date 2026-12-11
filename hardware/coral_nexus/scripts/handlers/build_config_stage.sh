#!/usr/bin/env bash
# build handler (C019 prepare-only + C040e full build + T002 CU prepare-only).
#
# --prepare-only with a cu_target (T002): strict requirements-only validation. It re-renders
#   and byte-checks the committed CU configs, audits the target against sources independent of
#   protocol/cu_target_v1.yaml (registered variants, scenario blocking, numeric profile, the
#   approved full-block decision text), then compiles GENERATED C and SV compile-time consumers
#   of the target constants -- the C one with the pinned C004 RV32 toolchain, the SV one with
#   the pinned C017 Verilator 5.052 inside the locked builder image (elaboration-time $error).
#   It claims NO executability: the full CU build is refused (physical N-way is T007) and no
#   fake .so is ever produced.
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

# ---- CU targets (T002): requirements-only family. Strict prepare-only; the full build is
# refused because physical N-way elaboration, queues and routable completions are T007. There
# is no Bazel variant, no libcn_cosim.so path and deliberately no fake fallback library.
if [ "$KIND" = "cu_target" ]; then
  if [ "$prepare_only" != "1" ]; then
    echo "error: build: full CU build refused: physical N-way elaboration is T007; the CU target family has no Bazel variant and no .so path (prepare-only is the only real consumer today)" >&2
    exit 3
  fi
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
import cu_targets

doc = yaml.safe_load(cfg_path.read_bytes())
try:
    cu_targets.validate(doc)
except cu_targets.CuTargetError as exc:
    print(f"error: build: CU target refused by the independent audit: {exc}", file=sys.stderr)
    raise SystemExit(3)
name = doc["name"]
toolchain = ROOT / "out/coral_nexus/cache/toolchain/extracted/toolchain_coralnpu_v2/bin"
files = {
    f"{name}_cu_params.h": cu_targets.c_header(doc),
    f"{name}_cu_consumer.c": cu_targets.c_consumer(name),
    f"{name}_cu_target_pkg.sv": cu_targets.sv_package(doc),
    f"{name}_cu_target_consumer.sv": cu_targets.sv_consumer(name),
}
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
    "authority_sha256": hashlib.sha256((H / "protocol/cu_target_v1.yaml").read_bytes()).hexdigest(),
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
    "full_build": "rejected pending T007; no Bazel variant, no libcn_cosim.so path, no fake fallback",
    "provider_facts": "none claimed: target fields are requirements (protocol/cu_target_v1.yaml), not library readback",
}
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

# ---- in-container offline build script (written into /out, executed inside)
cat > "$out/cosim_build_inside.sh" <<'INSIDE'
#!/usr/bin/env bash
# Runs INSIDE the locked container with --network=none. Builds the
# variant-selected CN C ABI shared library against the offline caches and
# copies it plus its digests into /out.
set -euo pipefail
TARGET="$1"
cd /work/coralnpu
mkdir -p /work/bazel-root /tmp/bazel-out
bazel --output_user_root=/work/bazel-root build -c opt \
  --disk_cache=/bcache/disk --repository_cache=/bcache/repo \
  --vendor_dir=/bcache/vendor --symlink_prefix=/tmp/bazel- \
  "$TARGET" > /out/bazel-build.log 2>&1
rc=$?
echo "$rc" > /out/bazel-build-exit-code
cat /out/bazel-build.log
[ "$rc" = 0 ]
exec_root="$(bazel --output_user_root=/work/bazel-root info output_base)/execroot/_main"
soname="${TARGET##*:}"
so="$(ls "$exec_root"/bazel-out/*/bin/sim/cabi/"$soname" 2>/dev/null | head -1)"
[ -n "$so" ] && [ -f "$so" ] || { echo "error: built library not found under bazel-out" >&2; exit 1; }
rm -f /out/libcn_cosim.so
cp -f "$so" /out/libcn_cosim.so
sha256sum /out/libcn_cosim.so | awk '{print $1}' > /out/library.sha256
sha256sum "$so" | awk -v p="$so" '{print $1"  "p}' > /out/bazel-artifact.sha256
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
with open("/out/provider_readback.json", "w") as fh:
    fh.write(_json.dumps(facts, indent=2, sort_keys=True) + "\n")
print("provider readback: " + _json.dumps(facts["symbols"], sort_keys=True))
PYEOF
INSIDE
chmod +x "$out/cosim_build_inside.sh"

echo "[build] starting offline Bazel build of $BAZEL_TARGET inside $image (network=none)"
docker run --rm --network=none --user "$(id -u):$(id -g)" \
  -e HOME=/tmp \
  -e "CN_EXPECT_VME_NATIVE=$VME_NATIVE" \
  -e "CN_EXPECT_CU_TRANSPORT=$CU_TRANSPORT" \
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

python3 - "$out" "$image" "$TARGET_NAME" "$CTX_COUNT" "$CONSTRAINTS_SHA" "$BAZEL_TARGET" "$MANIFEST_SHA" "$LIB_SHA" "$mutant" "$mutation_sha" "$VME_NATIVE" "$CU_TRANSPORT" <<'PY' || exit 1
import json, sys
from pathlib import Path

out, image, target, ctx, constraints_sha, bazel_target, manifest_sha, lib_sha = sys.argv[1:9]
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
    "offline": {
        "network": "none",
        "disk_cache": "out/coral_nexus/C005/work-coralnpu/disk-cache",
        "repo_cache": "out/coral_nexus/C005/work-coralnpu/repo-cache",
        "vendor_dir": "out/coral_nexus/C005/work-coralnpu/vendor-cache",
    },
}
if sys.argv[9]:
    meta["mutation"] = {"name": sys.argv[9], "sha256": sys.argv[10]}
# The in-container dlopen smoke wrote REAL provider facts next to the library; bind them into
# the receipt keyed by the library digest (independent of any self-reported value).
readback = Path(out) / "provider_readback.json"
if readback.is_file():
    facts = json.loads(readback.read_text())
    if facts.get("schema") != "cn_provider_readback/v1":
        raise SystemExit("provider_readback.json carries an unknown schema")
    meta["provider_readback"] = facts
else:
    raise SystemExit("provider readback missing: the build receipt must carry real ABI facts")
(Path(out) / "build_meta.json").write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n")
print(json.dumps(meta, indent=2, sort_keys=True))
PY
echo "[build] libcn_cosim.so ($TARGET_NAME, sha256 $LIB_SHA) at $out/libcn_cosim.so"
