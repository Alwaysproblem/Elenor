"""C045 (W3-03) Verilator driver for `vme_policy_store` + `vme_decl_front` & 5 paired mutants.

Generates `c045_loader_bundle.svh` directly from the REAL Python Loader
(`pipeline_validator/package/loader.py` + `vme_policy.py`), materializes the pinned
upstream `coralnpu` tree with the registered patch series (including
`patches/w3/0302-vme-policy-store.patch`), and compiles/runs inside the locked container
`coral-nexus-builder:c002` with `--network=none` and caller UID/GID:
  1. `tb_vme_policy.sv`: REAL Loader -> program_bridge -> install_service (real SHA-256)
     -> l1_program_port -> vme_policy_store -> vme_decl_front -> RvvCore.
  2. `tb_chain_decl.sv`: REAL vme_policy_store -> vme_region_lease -> W6 event_table
     -> vme_decl_front -> RvvCore (seed/chain, drain whitelist, END ordering, F1..F8, A7).
  3. 5 paired fail-first mutants:
     - `0302-global-whitelist-bypass.patch` -> MUST FAIL `tb_vme_policy` Case 02.
     - `0302-cleared-no-restore-check.patch` -> MUST FAIL `tb_vme_policy` Case 03.
     - `0302-vtzero-skip-mtd-align.patch` -> MUST FAIL `tb_vme_policy` Case 06.
     - `0302-chain-skip-seed-check.patch` -> MUST FAIL `tb_chain_decl` Case 02.
     - `0302-final-skip-drain-whitelist.patch` -> MUST FAIL `tb_chain_decl` Case 03.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import importlib.util
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[5]
if str(REPO_ROOT) not in sys.path:
  sys.path.insert(0, str(REPO_ROOT))

H_ROOT = REPO_ROOT / "hardware/coral_nexus"
C042_DRIVER_PATH = H_ROOT / "rtl/vme/percontext/tb_driver.py"
POLICY_RTL = H_ROOT / "rtl/vme/vme_policy_store.sv"
DECL_FRONT_RTL = H_ROOT / "rtl/vme/vme_decl_front.sv"
ADAPTER_RTL = H_ROOT / "rtl/vme/vme_program_policy_adapter.sv"
LEASE_RTL = H_ROOT / "rtl/vme/vme_region_lease.sv"
PATCH_0302 = H_ROOT / "patches/w3/0302-vme-policy-store.patch"
CN_OFFSETS_SVH = H_ROOT / "protocol/generated/cn_offsets.svh"
EXAMPLE_PKG = H_ROOT / "kernels/bindings/examples/k_vme_bf16_acc.package.json"
CCACHE_DIR = REPO_ROOT / "out/coral_nexus/cache/c045_ccache"

POLICY_MUTANTS: dict[str, Path] = {
  "global_whitelist_bypass": H_ROOT / "patches/w3/mutants/0302-global-whitelist-bypass.patch",
  "cleared_no_restore_check": H_ROOT / "patches/w3/mutants/0302-cleared-no-restore-check.patch",
  "vtzero_skip_mtd_align": H_ROOT / "patches/w3/mutants/0302-vtzero-skip-mtd-align.patch",
}
CHAIN_MUTANTS: dict[str, Path] = {
  "chain_skip_seed_check": H_ROOT / "patches/w3/mutants/0302-chain-skip-seed-check.patch",
  "final_skip_drain_whitelist": H_ROOT / "patches/w3/mutants/0302-final-skip-drain-whitelist.patch",
}


def _load_c042_driver() -> Any:
  spec = importlib.util.spec_from_file_location("c042_shared_driver_c045", C042_DRIVER_PATH)
  assert spec is not None and spec.loader is not None
  mod = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(mod)
  return mod


def _rvv_core_sources_bash(c042: Any) -> str:
  raw: str = c042._pcctx_sources_bash()
  lines = [ln for ln in raw.splitlines() if "/work/tb/percontext/tb_vme_pcctx.sv" not in ln]
  return "\n".join(lines).replace("PCCTX_SRCS=(", "RVV_CORE_SRCS=(")


def _sha256_file(path: Path) -> str:
  return hashlib.sha256(path.read_bytes()).hexdigest()


def _extract_json(stdout: str, begin_marker: str, end_marker: str) -> dict[str, Any]:
  b = stdout.find(begin_marker)
  e = stdout.find(end_marker)
  if b < 0 or e < 0 or e <= b:
    raise RuntimeError(f"Markers {begin_marker}..{end_marker} missing:\n{stdout[-2500:]}")
  return dict(json.loads(stdout[b + len(begin_marker) : e].strip()))


def _make_elf(
  *,
  entry: int,
  text_base: int,
  text_bytes: int,
  data_base: int,
  data_filesz: int,
  data_memsz: int,
  seed_byte: int,
) -> bytes:
  segments = [(text_base, text_bytes, text_bytes, 5), (data_base, data_filesz, data_memsz, 6)]
  header = struct.pack(
    "<4sBBBBB7xHHIIIIIHHHHHH",
    b"\x7fELF",
    1,
    1,
    1,
    0,
    0,
    2,
    243,
    1,
    entry,
    52,
    0,
    0,
    52,
    32,
    len(segments),
    0,
    0,
    0,
  )
  payload_at = 52 + 32 * len(segments)
  program, payload = b"", b""
  for vaddr, filesz, memsz, flags in segments:
    program += struct.pack(
      "<IIIIIIII", 1, payload_at + len(payload), vaddr, vaddr, filesz, memsz, flags, 16
    )
    payload += bytes((vaddr + seed_byte + i) & 0xFF for i in range(filesz))
  return header + program + payload


def _digest_to_sv256(digest_bytes: bytes) -> str:
  assert len(digest_bytes) == 32
  val = int.from_bytes(digest_bytes, "little")
  return f"256'h{val:064x}"


def _build_loader_bundle_svh(dest: Path) -> dict[str, Any]:
  """Compile 5 real programs through Loader -> ProgramService -> TrustedVmeProgramSetup."""
  from pipeline_validator.compiled_program import parse_compiled_program, serialize_compiled_program
  from pipeline_validator.compiler import compile_program
  from pipeline_validator.config import HardwareConfig, SimConfig
  from pipeline_validator.cosim.program_service import ProgramImage, ProgramService
  from pipeline_validator.cosim.run import trusted_vme_setup_for
  from pipeline_validator.cosim.tile_port import BoundaryMessage
  from pipeline_validator.execution_ir import GlobalBinding
  from pipeline_validator.package import compile_vme_policy, encode, load_text, seal
  from pipeline_validator.package.vme_policy import mtype_value
  from pipeline_validator.workloads import PowWorkload

  hw, sim = HardwareConfig(), SimConfig(fidelity="runtime")
  bindings = {"Y": GlobalBinding("Y", 0x100000, 131072, "rw")}
  compiled_text = serialize_compiled_program(
    compile_program(PowWorkload(num_group_chunks=1, hw=hw).module, hw, sim)
  )
  cp = parse_compiled_program(compiled_text)
  base_pkg = json.loads(EXAMPLE_PKG.read_text())
  base_pkg["control_plane"] = {
    "schema_version": cp.schema_version,
    "compiler_abi": cp.compiler_abi,
    "artifact_hash": cp.artifact_hash,
    "source_hash": cp.source_hash,
  }
  target = copy.deepcopy(base_pkg["target_fingerprint"])

  # Program 0: Real C014/C037 sealed `reference` package verified via load_text()
  img0_spec = base_pkg["image"]
  res0_spec = base_pkg["resource_manifest"]
  elf0 = _make_elf(
    entry=img0_spec["entry"],
    text_base=img0_spec["link_layout"]["text_base"],
    text_bytes=img0_spec["text_bytes"],
    data_base=img0_spec["link_layout"]["data_base"],
    data_filesz=img0_spec["link_layout"]["data_bytes"],
    data_memsz=img0_spec["link_layout"]["data_bytes"]
    + res0_spec["stack_bytes"]
    + res0_spec["scratch_bytes"],
    seed_byte=0x11,
  )
  pkg0 = copy.deepcopy(base_pkg)
  pkg0["image"]["bytes_sha256"] = hashlib.sha256(elf0).hexdigest()
  sealed0 = seal(pkg0, compiled_text=compiled_text, hw=hw, sim=sim, actual_bindings=bindings)
  loaded0 = load_text(
    encode(sealed0),
    compiled_text=compiled_text,
    hw=hw,
    sim=sim,
    actual_bindings=bindings,
    image_bytes=elf0,
    target=target,
  )
  text0 = loaded0.text[:128]
  pol0 = loaded0.vme_policy

  # Program 1: Frozen `tail` mode table (tm=9, mtype=9250) on Slot 1 (0x1000)
  pkg1 = copy.deepcopy(base_pkg)
  pkg1["binding_manifest"]["kernels"][0]["mode_table"] = "tail"
  pol1 = compile_vme_policy(pkg1)
  text1 = bytes((0x40 + i) & 0xFF for i in range(128))
  pkgh1 = hashlib.sha256(b"c045_tail_pkg_v1" + pol1.policy_sha256().encode()).digest()

  # Program 2: Bad-digest install candidate targeting Slot 1 (0x1000)
  pol2 = pol1
  text2 = bytes((0x70 + i) & 0xFF for i in range(128))
  pkgh2 = hashlib.sha256(b"c045_bad_digest_pkg_v1").digest()

  # Program 3: Custom separately-sealed C048 template (tm=12, mtype=12321/12322) on Slot 1
  c048_table = {
    "modes": [
      {
        "name": "FP32-TAIL12",
        "tm": 12,
        "tk": 1,
        "mtwiden": 1,
        "mtype": mtype_value(12, 1, 1),
        "vtype": 210,
        "enabled": True,
      },
      {
        "name": "BF16-TAIL12",
        "tm": 12,
        "tk": 1,
        "mtwiden": 2,
        "mtype": mtype_value(12, 1, 2),
        "vtype": 457,
        "enabled": True,
      },
    ],
    "transitions": [
      {"from": "NONE", "to": "FP32-TAIL12"},
      {"from": "FP32-TAIL12", "to": "BF16-TAIL12"},
      {"from": "BF16-TAIL12", "to": "FP32-TAIL12"},
      {"from": "FP32-TAIL12", "to": "CLEARED"},
      {"from": "CLEARED", "to": "FP32-TAIL12", "restore": True},
    ],
  }
  pkg3 = copy.deepcopy(base_pkg)
  pkg3["binding_manifest"]["kernels"][0]["mode_table"] = "c048_tm12"
  pol3 = compile_vme_policy(pkg3, custom_mode_tables={"c048_tm12": c048_table})
  text3 = bytes((0xA0 + i) & 0xFF for i in range(128))
  pkgh3 = hashlib.sha256(b"c045_c048_tm12_pkg_v1" + pol3.policy_sha256().encode()).digest()

  # Program 4: Multi-tile chain reference policy for tb_chain_decl
  #   chain 0 -> dst_tile_mask = 0b0011 (mt0 + mt1)
  #   chain 1 -> dst_tile_mask = 0b0100 (mt2)
  pkg4 = copy.deepcopy(base_pkg)
  pkg4["binding_manifest"]["kernels"][0]["region"]["chains"] = [
    {"id": 0, "steps": ["CHAIN_FIRST", "CHAIN_CONTINUE", "CHAIN_FINAL"]},
    {"id": 1, "steps": ["CHAIN_FIRST", "CHAIN_FINAL"]},
  ]
  pol4 = compile_vme_policy(pkg4, chain_dst_masks={0: 0b0011, 1: 0b0100})
  text4 = bytes((0xC0 + i) & 0xFF for i in range(128))
  pkgh4 = hashlib.sha256(b"c045_chain_decl_pkg_v1" + pol4.policy_sha256().encode()).digest()
  # Route every program through ProgramService + TrustedVmeProgramSetup so the
  # C039/C045 transport reader is exercised end-to-end (no dead ProgramImage field).
  ref_trusted = trusted_vme_setup_for(loaded0, program_epoch=1, program_id=1)
  assert ref_trusted.is_vme is True
  assert ref_trusted.vme_policy_words == pol0.to_setup_words()

  svc = ProgramService()
  raw_specs = [
    (1, 1, 1, 0x0000, bytes.fromhex(loaded0.package_hash), text0, pol0),
    (2, 1, 1, 0x1000, pkgh1, text1, pol1),
    (3, 1, 1, 0x1000, pkgh2, text2, pol2),
    (4, 1, 1, 0x1000, pkgh3, text3, pol3),
    (5, 1, 1, 0x0000, pkgh4, text4, pol4),
  ]
  payloads: list[dict[str, Any]] = []
  for idx, (pid, ver, epoch, slot_addr, pkg_hash, text_bytes, pol) in enumerate(raw_specs):
    img = ProgramImage(
      program_id=pid,
      version=ver,
      package_hash=pkg_hash,
      program_epoch=epoch,
      text=text_bytes,
      vme_policy_words=pol.to_setup_words(),
    )
    svc.register_image(img)
    setup = svc.trusted_vme_setup(
      pid,
      ver,
      pkg_hash,
      slot_address=slot_addr,
      text_base=slot_addr,
      entry_pc=slot_addr,
      epoch=epoch,
    )
    install_msg = BoundaryMessage(
      message_type="PROGRAM_INSTALL",
      channel="PROGRAM",
      direction="G2T",
      fields={
        "program_id": pid,
        "version": ver,
        "package_hash": pkg_hash,
        "program_epoch": epoch,
        "slot": idx,
      },
      message_seq=idx,
    )
    svc.handle_install(install_msg)
    served_words = svc.policy_words_for_install(install_msg)
    assert served_words == setup.vme_policy_words
    payloads.append({**setup.to_adapter_payload(), "text_bytes_raw": text_bytes})

  max_pol_words = max(len(p["vme_policy_words"]) for p in payloads)
  max_text_bytes = max(len(p["text_bytes_raw"]) for p in payloads)

  lines: list[str] = [
    "// Auto-generated by c045_tb_driver.py from Loader -> ProgramService -> TrustedVmeProgramSetup",
    f"localparam int unsigned NUM_PROGS = {len(payloads)};",
    f"localparam int unsigned MAX_POL_WORDS = {max_pol_words};",
    f"localparam int unsigned MAX_TEXT_BYTES = {max_text_bytes};",
    "",
  ]
  lines.append(
    "localparam logic [63:0] PROG_PID [NUM_PROGS] = '{"
    + ", ".join(f"64'd{p['program_id']}" for p in payloads)
    + "};"
  )
  lines.append(
    "localparam logic [63:0] PROG_VER [NUM_PROGS] = '{"
    + ", ".join(f"64'd{p['version']}" for p in payloads)
    + "};"
  )
  lines.append(
    "localparam logic [63:0] PROG_EPOCH [NUM_PROGS] = '{"
    + ", ".join(f"64'd{p['program_epoch']}" for p in payloads)
    + "};"
  )
  lines.append(
    "localparam logic [63:0] PROG_SLOT_ADDR [NUM_PROGS] = '{"
    + ", ".join(f"64'h{p['slot_address']:x}" for p in payloads)
    + "};"
  )
  lines.append(
    "localparam logic [63:0] PROG_TEXT_LEN [NUM_PROGS] = '{"
    + ", ".join(f"64'd{p['text_bytes']}" for p in payloads)
    + "};"
  )
  lines.append(
    "localparam int PROG_POL_LEN [NUM_PROGS] = '{"
    + ", ".join(str(len(p["vme_policy_words"])) for p in payloads)
    + "};"
  )
  lines.append("localparam logic [255:0] PROG_PKG_HASH [NUM_PROGS] = '{")
  for idx, p in enumerate(payloads):
    comma = "," if idx + 1 < len(payloads) else ""
    lines.append(f"  {_digest_to_sv256(p['package_hash'])}{comma}")
  lines.append("};")
  lines.append("localparam logic [255:0] PROG_TEXT_DIGEST [NUM_PROGS] = '{")
  for idx, p in enumerate(payloads):
    comma = "," if idx + 1 < len(payloads) else ""
    lines.append(f"  {_digest_to_sv256(p['text_sha256'])}{comma}")
  lines.append("};")

  lines.append("localparam logic [63:0] PROG_POL_WORDS [NUM_PROGS][MAX_POL_WORDS] = '{")
  for idx, p in enumerate(payloads):
    ws = list(p["vme_policy_words"])
    while len(ws) < max_pol_words:
      ws.append(0)
    comma = "," if idx + 1 < len(payloads) else ""
    lines.append("  '{" + ", ".join(f"64'h{w:016x}" for w in ws) + "}" + comma)
  lines.append("};")

  lines.append("localparam logic [7:0] PROG_TEXT_BYTES [NUM_PROGS][MAX_TEXT_BYTES] = '{")
  for idx, p in enumerate(payloads):
    bs = list(p["text_bytes_raw"])
    while len(bs) < max_text_bytes:
      bs.append(0)
    comma = "," if idx + 1 < len(payloads) else ""
    lines.append("  '{" + ", ".join(f"8'h{b:02x}" for b in bs) + "}" + comma)
  lines.append("};")

  dest.write_text("\n".join(lines) + "\n")
  return {
    "loader_ref_pkg_hash": loaded0.package_hash,
    "pol0_sha256": payloads[0]["policy_sha256"],
    "pol1_sha256": payloads[1]["policy_sha256"],
    "pol3_sha256": payloads[3]["policy_sha256"],
    "pol4_sha256": payloads[4]["policy_sha256"],
    "service_policy_setups_emitted": svc.stats["policy_setups_emitted"],
  }

def _apply_decl_front_mutant(mutant_patch: Path, dest_dir: Path) -> Path:
  dest_dir.mkdir(parents=True, exist_ok=True)
  target = dest_dir / "vme_decl_front.sv"
  shutil.copy2(DECL_FRONT_RTL, target)
  env = dict(os.environ)
  env["GIT_CEILING_DIRECTORIES"] = str(dest_dir.parent.resolve())
  res = subprocess.run(
    ["git", "apply", "--check", str(mutant_patch.resolve())],
    cwd=dest_dir,
    env=env,
    capture_output=True,
    text=True,
  )
  if res.returncode != 0:
    raise RuntimeError(f"Mutant {mutant_patch.name} --check failed:\n{res.stderr}")
  res = subprocess.run(
    ["git", "apply", str(mutant_patch.resolve())], cwd=dest_dir, env=env, capture_output=True, text=True
  )
  if res.returncode != 0:
    raise RuntimeError(f"Mutant {mutant_patch.name} apply failed:\n{res.stderr}")
  return target


def _run_tb(
  c042: Any,
  coralnpu_dir: Path,
  decl_front_sv: Path,
  bundle_svh: Path,
  build_dir: Path,
  out_dir: Path,
  tb_kind: str,
  label: str,
) -> dict[str, Any]:
  build_dir.mkdir(parents=True, exist_ok=True)
  out_dir.mkdir(parents=True, exist_ok=True)
  CCACHE_DIR.mkdir(parents=True, exist_ok=True)
  (build_dir / "rvv_backend_config.svh").write_text(c042.RVV_CONFIG_SVH)
  shutil.copy2(CN_OFFSETS_SVH, build_dir / "cn_offsets.svh")
  shutil.copy2(bundle_svh, build_dir / "c045_loader_bundle.svh")
  wflags = " ".join(c042.VERILATOR_WARN_FLAGS)
  mdir = f"/work/build/obj_{tb_kind}"

  if tb_kind == "policy":
    top = "tb_vme_policy"
    begin_m, end_m = "===C045_POLICY_JSON_BEGIN===", "===C045_POLICY_JSON_END==="
    extra_srcs = """\
  /work/rtl/w6/c033_event_pkg.sv \\
  /work/rtl/w6/c034_reset_pkg.sv \\
  /work/rtl/memory/c029_params_pkg.sv \\
  /work/rtl/memory/l1_program_port.sv \\
  /work/rtl/w5/install_service.sv \\
  /work/rtl/top/program_bridge.sv \\
  /work/rtl/vme/vme_region_lease.sv \\
  /work/rtl/vme/vme_policy_store.sv \\
  "${RVV_CORE_SRCS[@]}" \\
  /work/df/vme_decl_front.sv \\
  /work/rtl/vme/vme_program_policy_adapter.sv \\
  /work/rtl/vme/unit/tb_vme_policy.sv"""
  else:
    top = "tb_chain_decl"
    begin_m, end_m = "===C045_CHAIN_JSON_BEGIN===", "===C045_CHAIN_JSON_END==="
    extra_srcs = """\
  /work/rtl/w6/c033_event_pkg.sv \\
  /work/rtl/w6/completion_bus.sv \\
  /work/rtl/w6/wait_record.sv \\
  /work/rtl/w6/event_table.sv \\
  /work/rtl/vme/vme_region_lease.sv \\
  /work/rtl/vme/vme_policy_store.sv \\
  "${RVV_CORE_SRCS[@]}" \\
  /work/df/vme_decl_front.sv \\
  /work/rtl/vme/unit/tb_chain_decl.sv"""

  script = f"""
set -euo pipefail
export VERILATOR_ROOT=/opt/verilator
export CCACHE_DIR=/work/ccache
export CCACHE_COMPILERCHECK=content
export CCACHE_BASEDIR=/work
mkdir -p /tmp/ccbin
ln -sf /usr/bin/ccache /tmp/ccbin/g++
ln -sf /usr/bin/ccache /tmp/ccbin/c++
export PATH="/tmp/ccbin:$PATH"
{_rvv_core_sources_bash(c042)}
VCMD=(/opt/verilator/bin/verilator --binary --sv --timescale 1ns/1ps -j 8 -O1)
VCMD+=(-MAKEFLAGS "OPT_FAST=-O0 OPT_SLOW=-O0")
VCMD+=({wflags} --Mdir {mdir} --top-module {top})
VCMD+=(-I/work/build -I"$RVV/inc" -I"$CC/include")
VCMD+=(-y "$RVV/design/Zvt")
VCMD+=(-y "$CVFPU/vendor/openc910/C910_RTL_FACTORY/gen_rtl/vfdsu/rtl")
VCMD+=(-y "$CVFPU/vendor/opene906/E906_RTL_FACTORY/gen_rtl/clk/rtl")
"${{VCMD[@]}}" \\
{extra_srcs}
set +e
{mdir}/V{top}
sim_rc=$?
echo "SIM_EXIT_CODE=$sim_rc"
exit 0
"""
  uid, gid = os.getuid(), os.getgid()
  cname = f"c045_{label}_{uuid.uuid4().hex[:8]}"
  cmd = [
    "docker",
    "run",
    "--rm",
    "--name",
    cname,
    "--network=none",
    "-u",
    f"{uid}:{gid}",
    "-v",
    f"{coralnpu_dir.resolve()}:/work/coralnpu:ro",
    "-v",
    f"{(H_ROOT / 'rtl').resolve()}:/work/rtl:ro",
    "-v",
    f"{decl_front_sv.parent.resolve()}:/work/df:ro",
    "-v",
    f"{c042.VENDOR_DIR.resolve()}:/work/vendor:ro",
    "-v",
    f"{c042.VERILATOR_DIR.resolve()}:/opt/verilator:ro",
    "-v",
    f"{build_dir.resolve()}:/work/build:rw",
    "-v",
    f"{CCACHE_DIR.resolve()}:/work/ccache:rw",
    c042.IMAGE,
    "bash",
    "-c",
    script,
  ]
  try:
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=600, check=False)
  except subprocess.TimeoutExpired:
    subprocess.run(["docker", "rm", "-f", cname], capture_output=True, check=False)
    raise
  (out_dir / f"{label}.log").write_text(res.stdout + "\n--- STDERR ---\n" + res.stderr)
  if res.returncode != 0:
    raise RuntimeError(
      f"Verilator build failed for {label} (rc={res.returncode}):\n"
      f"{res.stderr[-2500:]}\n{res.stdout[-1500:]}"
    )
  sim_rc = -1
  for ln in reversed(res.stdout.splitlines()):
    if ln.startswith("SIM_EXIT_CODE="):
      sim_rc = int(ln.split("=", 1)[1].strip())
      break
  report = _extract_json(res.stdout, begin_m, end_m)
  report["sim_exit_code"] = sim_rc
  (out_dir / f"{label}.json").write_text(json.dumps(report, indent=2) + "\n")
  return report


def run_all(out_dir: Path, *, include_mutants: bool = True) -> dict[str, Any]:
  out_dir.mkdir(parents=True, exist_ok=True)
  c042 = _load_c042_driver()

  summary: dict[str, Any] = {
    "schema": "cn_c045_policy_chain_summary/v1",
    "patch_0302_sha256": _sha256_file(PATCH_0302),
    "policy_rtl_sha256": _sha256_file(POLICY_RTL),
    "decl_front_rtl_sha256": _sha256_file(DECL_FRONT_RTL),
    "adapter_rtl_sha256": _sha256_file(ADAPTER_RTL),
    "mutant_sha256": {
      **{k: _sha256_file(p) for k, p in POLICY_MUTANTS.items()},
      **{k: _sha256_file(p) for k, p in CHAIN_MUTANTS.items()},
    },
  }

  with tempfile.TemporaryDirectory(prefix="c045_w3_") as tmp:
    tmp_p = Path(tmp)
    bundle_svh = tmp_p / "c045_loader_bundle.svh"
    summary["loader_bundle"] = _build_loader_bundle_svh(bundle_svh)

    mat_dir = tmp_p / "mat"
    manifest = c042._materialize_coralnpu(mat_dir)
    coralnpu_dir = mat_dir / "coralnpu"
    summary["materialize_manifest_sha256"] = manifest.get("work_tree_digest", "")

    clean_df_dir = tmp_p / "clean_df"
    clean_df_dir.mkdir()
    clean_df_sv = clean_df_dir / "vme_decl_front.sv"
    shutil.copy2(DECL_FRONT_RTL, clean_df_sv)

    pol_bdir = tmp_p / "b_pol"
    chn_bdir = tmp_p / "b_chn"
    jobs: list[tuple[str, str, Path, Path, str]] = [
      ("clean_policy", "policy", clean_df_sv, pol_bdir, "c045_policy_clean"),
      ("clean_chain", "chain", clean_df_sv, chn_bdir, "c045_chain_clean"),
    ]
    if include_mutants:
      for name, patch_p in POLICY_MUTANTS.items():
        msv = _apply_decl_front_mutant(patch_p, tmp_p / f"mut_{name}")
        jobs.append((f"mut_{name}", "policy", msv, pol_bdir, f"c045_mut_{name}"))
      for name, patch_p in CHAIN_MUTANTS.items():
        msv = _apply_decl_front_mutant(patch_p, tmp_p / f"mut_{name}")
        jobs.append((f"mut_{name}", "chain", msv, chn_bdir, f"c045_mut_{name}"))

    results: dict[str, dict[str, Any]] = {}
    for key, kind, sv, bdir, lbl in jobs:
      results[key] = _run_tb(c042, coralnpu_dir, sv, bundle_svh, bdir, out_dir, kind, lbl)

    summary["policy_clean"] = results["clean_policy"]
    summary["chain_clean"] = results["clean_chain"]

    mutants_ok = True
    if include_mutants:
      m1 = results["mut_global_whitelist_bypass"]
      m1_killed = (
        m1["sim_exit_code"] != 0
        and m1["cases"]["02_per_slot_table_driven_dual_ctx"]["pass"] is False
        and m1["cases"]["02_per_slot_table_driven_dual_ctx"]["ref_rej_tail"] is False
      )
      m2 = results["mut_cleared_no_restore_check"]
      m2_killed = (
        m2["sim_exit_code"] != 0
        and m2["cases"]["03_cleared_interblock_vset_and_restore"]["pass"] is False
        and m2["cases"]["03_cleared_interblock_vset_and_restore"]["missing_restore_rej"] is False
      )
      m3 = results["mut_chain_skip_seed_check"]
      m3_killed = (
        m3["sim_exit_code"] != 0
        and m3["cases"]["02_single_step_first_final_and_seed"]["pass"] is False
        and m3["cases"]["02_single_step_first_final_and_seed"]["unseed_zero_neg"] is False
        and m3["cases"]["02_single_step_first_final_and_seed"]["unseed_partial_neg"] is False
      )
      m4 = results["mut_final_skip_drain_whitelist"]
      m4_killed = (
        m4["sim_exit_code"] != 0
        and m4["cases"]["03_f7_chain_order_and_drain_wl"]["pass"] is False
        and m4["cases"]["03_f7_chain_order_and_drain_wl"]["drain_wl_viol"] is False
        and m4["cases"]["03_f7_chain_order_and_drain_wl"]["seed_after_fin"] is False
      )
      m5 = results["mut_vtzero_skip_mtd_align"]
      m5_killed = (
        m5["sim_exit_code"] != 0
        and m5["cases"]["06_vtzero_mtd_alignment"]["pass"] is False
        and m5["cases"]["06_vtzero_mtd_alignment"]["seed1_fp32_rej"] is False
        and m5["cases"]["06_vtzero_mtd_alignment"]["seed2_bf16_rej"] is False
      )
      summary["mutants"] = {
        "global_whitelist_bypass": m1,
        "cleared_no_restore_check": m2,
        "chain_skip_seed_check": m3,
        "final_skip_drain_whitelist": m4,
        "vtzero_skip_mtd_align": m5,
      }
      summary["mutant_kills"] = {
        "global_whitelist_bypass": m1_killed,
        "cleared_no_restore_check": m2_killed,
        "chain_skip_seed_check": m3_killed,
        "final_skip_drain_whitelist": m4_killed,
        "vtzero_skip_mtd_align": m5_killed,
      }
      mutants_ok = m1_killed and m2_killed and m3_killed and m4_killed and m5_killed

    summary["overall_pass"] = (
      summary["policy_clean"]["overall_pass"] is True
      and summary["policy_clean"]["sim_exit_code"] == 0
      and summary["chain_clean"]["overall_pass"] is True
      and summary["chain_clean"]["sim_exit_code"] == 0
      and mutants_ok
    )

  (out_dir / "c045_summary.json").write_text(json.dumps(summary, indent=2) + "\n")
  return summary


def main(argv: list[str] | None = None) -> int:
  ap = argparse.ArgumentParser(description="C045 W3-03 policy store & chain declaration Verilator runner")
  ap.add_argument("--out", required=True, type=Path)
  ap.add_argument("--no-mutants", action="store_true")
  args = ap.parse_args(argv)
  res = run_all(args.out, include_mutants=not args.no_mutants)
  out_summary = {"overall_pass": res["overall_pass"], "mutant_kills": res.get("mutant_kills")}
  print(json.dumps(out_summary, indent=2))
  return 0 if res["overall_pass"] else 1


if __name__ == "__main__":
  sys.exit(main())
