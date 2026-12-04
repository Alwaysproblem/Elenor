#!/usr/bin/env bash
# build handler (C019 prepare-only + C040e full build).
#
# --prepare-only: generate + validate one cs1 target WITHOUT claiming any full Tile
#   compile. It (1) re-renders every target from its sources and byte-compares the committed
#   files, (2) validates the target through the C008 constraint consumer, (3) compiles a
#   GENERATED C consumer of the target constants with the pinned C004 RV32 toolchain.
#
# bare `cn build --config <cs1_target> --out <dir>`: the full C040e build. It validates the
#   target, re-checks the committed generated targets, materializes a FRESH coralnpu work
#   tree (source lock + overlay + patch series), and runs the offline locked-image Bazel
#   build of the variant-selected `//sim/cabi:libcn_cosim_c{1,2}.so` against the C004/C005
#   offline caches. The container runs with --network=none: a build that cannot resolve
#   every dependency offline fails closed. The resulting library is copied to
#   `$OUT/libcn_cosim.so` and evidence is written to `build_meta.json`.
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

python3 - "$CFG_ABS" <<'PY'
import sys
from pathlib import Path
import yaml

cfg = yaml.safe_load(Path(sys.argv[1]).read_text())
if cfg.get("kind") != "cs1_target":
    print(f"error: build needs a cs1_target config, got kind {cfg.get('kind')!r}", file=sys.stderr)
    raise SystemExit(3)
PY
[ $? -eq 0 ] || exit 3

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
case "$VME_NATIVE" in
  0) BAZEL_TARGET="//sim/cabi:libcn_cosim_${VARIANT}.so" ;;
  1)
    if [[ "$VARIANT" != c2 ]]; then
      echo "error: native VME oneTile is a C2 target; use cs1_c2.yaml" >&2
      exit 3
    fi
    BAZEL_TARGET="//sim/cabi:libcn_cosim_vme_c2.so" ;;
  *) echo "error: build: CN_BUILD_VME_NATIVE must be 0 or 1" >&2; exit 3 ;;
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
print("dlopen smoke: libcn_cosim.so loads and exports all 8 ABI v2 entry points")
PYEOF
INSIDE
chmod +x "$out/cosim_build_inside.sh"

echo "[build] starting offline Bazel build of $BAZEL_TARGET inside $image (network=none)"
docker run --rm --network=none --user "$(id -u):$(id -g)" \
  -e HOME=/tmp \
  -e "CN_EXPECT_VME_NATIVE=$VME_NATIVE" \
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

python3 - "$out" "$image" "$TARGET_NAME" "$CTX_COUNT" "$CONSTRAINTS_SHA" "$BAZEL_TARGET" "$MANIFEST_SHA" "$LIB_SHA" "$mutant" "$mutation_sha" "$VME_NATIVE" <<'PY'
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
    "offline": {
        "network": "none",
        "disk_cache": "out/coral_nexus/C005/work-coralnpu/disk-cache",
        "repo_cache": "out/coral_nexus/C005/work-coralnpu/repo-cache",
        "vendor_dir": "out/coral_nexus/C005/work-coralnpu/vendor-cache",
    },
}
if sys.argv[9]:
    meta["mutation"] = {"name": sys.argv[9], "sha256": sys.argv[10]}
(Path(out) / "build_meta.json").write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n")
print(json.dumps(meta, indent=2, sort_keys=True))
PY
echo "[build] libcn_cosim.so ($TARGET_NAME, sha256 $LIB_SHA) at $out/libcn_cosim.so"
