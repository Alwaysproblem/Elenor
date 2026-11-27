"""Static-structure verification of the C040e Bazel build integration (host-only).

Covers the parts of the build slice that must fail closed BEFORE any container
runs: patch-series ordering, overlay entry validity, Bazel target structure
(variant exclusivity, real-top linkage, no stub dependency), the RTL closure
completeness of nexus/BUILD.bazel, and the handler's offline/cache discipline.
The dynamic evidence (materialize + offline build) is produced by the handler
itself; these tests never claim a build.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts" / "lib"))
from sources_tool import load_yaml_limited, parse_series  # noqa: E402

H = Path(__file__).resolve().parents[3]
ROOT = H.parent.parent
UPSTREAM = H / "upstream" / "coralnpu"
CORALNPU_COMMIT = "f79522157fc0f1d7311f44e209fc36c9c8b7a039"


def _upstream_files() -> set[str]:
  out = subprocess.run(
    ["git", "-C", str(UPSTREAM), "ls-tree", "-r", "--name-only", CORALNPU_COMMIT],
    capture_output=True, text=True, check=True,
  )
  return set(out.stdout.split())


def _series_entries() -> list[tuple[str, str]]:
  return parse_series(H / "patches" / "series")


# ---------------------------------------------------------------------------
# patch series
# ---------------------------------------------------------------------------

def test_series_contains_0406_after_scalar_memory_export() -> None:
  entries = [p for _src, p in _series_entries()]
  mem = entries.index("w4/0401-scalar-memory-export.patch")
  exp = entries.index("w2/0406-c040e-core-top-exports.patch")
  assert exp == mem + 1, (
    f"0406 must directly follow w4/0401-scalar-memory-export "
    f"(uses its val scalarMemory context): positions mem={mem} exp={exp} series={entries}"
  )
  assert (H / "patches" / "w2" / "0406-c040e-core-top-exports.patch").is_file()


def test_series_every_patch_file_exists() -> None:
  for src, rel in _series_entries():
    assert src == "coralnpu", f"unexpected patch source {src}"
    assert (H / "patches" / rel).is_file(), f"series entry without patch file: {rel}"


# ---------------------------------------------------------------------------
# overlay entries
# ---------------------------------------------------------------------------

def test_overlay_srcs_exist_and_adds_absent_upstream() -> None:
  doc = load_yaml_limited(H / "env" / "overlay.yaml")
  upstream = _upstream_files()
  missing_srcs, collisions = [], []
  for e in doc["entries"]:
    if e.get("source") != "coralnpu":
      continue
    if not (ROOT / e["src"]).is_file():
      missing_srcs.append(e["src"])
    if e.get("mode") == "add" and e["dst"] in upstream:
      collisions.append(e["dst"])
  assert not missing_srcs, f"overlay srcs missing: {missing_srcs}"
  assert not collisions, f"mode:add dsts already upstream: {collisions}"


def test_overlay_covers_c040e_closure() -> None:
  """Every file in the top's recursive RTL instantiation closure must be overlaid."""
  doc = load_yaml_limited(H / "env" / "overlay.yaml")
  dsts = {e["dst"] for e in doc["entries"] if e.get("source") == "coralnpu"}
  required = []
  for sub in ("memory", "w1", "w5", "w6"):
    required += [str(p.relative_to(H / "rtl"))
                 for p in (H / "rtl" / sub).glob("*.sv")]
  required += [
    "scalar/c038_scalar_pkg.sv",
    "scalar/scalar_helper_issue.sv",
    "top/coral_tile_scalar_top.sv",
    "top/ctrl_fwd_consumer.sv",
    "top/ibus_fetch_adapter.sv",
    "top/launch_ctl.sv",
    "top/mem_bridge.sv",
    "top/program_bridge.sv",
    "top/generated/nexus_core_wrap_c1.sv",
    "top/generated/nexus_core_wrap_c2.sv",
  ]
  missing = [f"nexus/{rel}" for rel in required if f"nexus/{rel}" not in dsts]
  assert not missing, f"closure files missing from overlay: {missing}"
  for extra in (
    "nexus/BUILD.bazel",
    "nexus/protocol/cn_offsets.svh",
    "nexus/protocol/cn_layout.json",
    "nexus/protocol/cn_protocol_v1.yaml",
    "sim/cabi/cn_abi.h",
    "sim/cabi/cn_abi.cc",
    "sim/cabi/BUILD.bazel",
    "sim/cabi/cn_slot_table_gen.py",
  ):
    assert extra in dsts, f"required C040e overlay dst absent: {extra}"


# ---------------------------------------------------------------------------
# Bazel file structure
# ---------------------------------------------------------------------------

def _nexus_build() -> str:
  return (H / "env" / "overlay" / "coralnpu" / "nexus" / "BUILD.bazel").read_text()


def _cabi_build() -> str:
  return (H / "sim" / "cabi" / "BUILD.bazel").read_text()


def test_bazel_loads_resolve_in_upstream() -> None:
  upstream = _upstream_files()
  for name, text in (("nexus", _nexus_build()), ("sim/cabi", _cabi_build())):
    assert "@rules_verilator" not in text, f"{name}: bogus @rules_verilator load remains"
    assert "@coralnpu_host_cpus" not in text, f"{name}: bogus coralnpu_host_cpus load remains"
    for m in re.finditer(r'load\("//rules:([a-z_]+)\.bzl"', text):
      path = f"rules/{m.group(1)}.bzl"
      assert path in upstream, f"{name}: load of missing upstream file {path}"


def test_cabi_variant_macro_exclusivity() -> None:
  text = _cabi_build()
  # exactly two variant cc_library targets, each with exactly CN_TILE_SCALAR_TOP
  tile_defs = re.findall(r'"-DCN_TILE_SCALAR_TOP"', text)
  assert len(tile_defs) == 2, f"expected CN_TILE_SCALAR_TOP on exactly the two variants: {len(tile_defs)}"
  for banned in ("-DCN_ABI_TRANSPORT_PEER", "-DCN_CTRL_ENDPOINT_UNIT", "CN_TARGET_REAL"):
    assert banned not in text, f"forbidden macro in cabi BUILD: {banned}"
  # real variants depend on the full top model, never on the stub
  assert "//nexus:coral_tile_scalar_top_c1" in text
  assert "//nexus:coral_tile_scalar_top_c2" in text
  assert "cn_protocol_stub" not in text, "real build must never reference the protocol stub"


def test_nexus_variant_flags() -> None:
  text = _nexus_build()
  c1 = re.search(r'name = "coral_tile_scalar_top_c1".*?(?=\n# |\nverilog_library|\Z)', text, re.S)
  c2 = re.search(r'name = "coral_tile_scalar_top_c2".*?(?=\n# |\nverilog_library|\Z)', text, re.S)
  assert c1 and c2, "both variant verilator_cc_library targets must exist"
  c1t, c2t = c1.group(0), c2.group(0)
  assert '"+define+NEXUS_CORE_C1"' in c1t, "c1 must define NEXUS_CORE_C1"
  assert '"-GCONTEXT_COUNT=1"' in c1t
  assert "NEXUS_CORE_C1" not in c2t, "c2 must NOT define NEXUS_CORE_C1 (else-branch wrapper)"
  assert '"-GCONTEXT_COUNT=2"' in c2t
  for t in (c1t, c2t):
    assert "systemc = False" in t
    assert "trace = False" in t
    assert '"-fPIC"' in t
    assert '"-Inexus/protocol"' in t, "cn_offsets.svh include dir required"
    assert "--pins-bv" not in t, "pins-bv would break scalar pin access in cn_abi.cc"
  # the two core variants never share one verilog library
  assert "nexus_scalar_core_c1_verilog" in text and "nexus_scalar_core_c2_verilog" in text
  wrap_lines = [ln for ln in text.splitlines() if "nexus_core_wrap" in ln and ln.strip().startswith('"')]
  assert len(wrap_lines) == 2, "exactly the two committed generated wrappers are inputs"


def test_nexus_rtl_closure_files_listed() -> None:
  """nexus BUILD srcs must cover exactly the top's H-owned RTL closure."""
  text = _nexus_build()
  closure = [
    "memory/c029_params_pkg.sv", "memory/c031_lsu_pkg.sv", "memory/c032_mfe_pkg.sv",
    "memory/arena_ledger.sv", "memory/cache.sv", "memory/l1_bank.sv",
    "memory/l1_miss_path.sv", "memory/l1_program_port.sv", "memory/lsu_cache_path.sv",
    "memory/lsu_mslot.sv", "memory/mfe_l1_port.sv", "memory/mfe_top.sv",
    "memory/mshr_table.sv", "memory/slot_frame.sv", "memory/transfer_cancel_tracker.sv",
    "memory/transfer_outbridge.sv",
    "w1/c040_endpoint_pkg.sv", "w1/cn_t2g_fifo.sv", "w1/tile_ctrl_endpoint.sv",
    "w5/install_service.sv",
    "w6/c033_event_pkg.sv", "w6/c034_reset_pkg.sv", "w6/completion_bus.sv",
    "w6/event_table.sv", "w6/first_fault_latch.sv", "w6/reset_endpoint.sv",
    "w6/terminal_store.sv", "w6/wait_record.sv",
    "scalar/c038_scalar_pkg.sv", "scalar/scalar_helper_issue.sv",
    "top/ctrl_fwd_consumer.sv", "top/ibus_fetch_adapter.sv", "top/launch_ctl.sv",
    "top/mem_bridge.sv", "top/program_bridge.sv", "top/coral_tile_scalar_top.sv",
  ]
  missing = [f for f in closure if f'"{f}"' not in text]
  assert not missing, f"closure files missing from nexus BUILD: {missing}"
  assert '"protocol/cn_offsets.svh"' in text, "cn_offsets.svh must be a declared hdr"
  # testbench files never enter the sealed build
  assert "/tb/" not in text


def test_overlay_nexus_build_matches_repo_copy() -> None:
  """The overlay copy of sim/cabi/BUILD.bazel is the repo file itself (src == repo path)."""
  doc = load_yaml_limited(H / "env" / "overlay.yaml")
  entries = {e["dst"]: e["src"] for e in doc["entries"] if e.get("source") == "coralnpu"}
  assert entries["sim/cabi/BUILD.bazel"] == "hardware/coral_nexus/sim/cabi/BUILD.bazel"
  assert entries["nexus/BUILD.bazel"] == "hardware/coral_nexus/env/overlay/coralnpu/nexus/BUILD.bazel"


# ---------------------------------------------------------------------------
# handler discipline
# ---------------------------------------------------------------------------

def test_handler_offline_discipline() -> None:
  text = (H / "scripts" / "handlers" / "build_config_stage.sh").read_text()
  assert "--network=none" in text, "container must run with network disabled"
  assert "vendor-cache" in text and "disk-cache" in text and "repo-cache" in text
  assert re.search(r"exit 3", text), "missing caches must exit 3"
  assert "--prepare-only" in text and "prepare_only" in text, "prepare-only path preserved"
  assert "cn_build_prepare_only/v1" in text, "prepare-only verdict schema preserved"
  assert "cn_cosim_build/v1" in text, "full build writes cn_cosim_build/v1 meta"
  assert "materialize_manifest" in text
  assert "byte-identical to the canonical target" in text, (
    "receipts attest fingerprints from the supplied config; without a canonical "
    "byte comparison a copy carrying altered constraints but a canonical name "
    "would build the canonical RTL and attest a forged config"
  )
  # never a network fallback nor a fetch-enabling flag
  for banned in ("--nofetch=false", "apt-get", "pip install"):
    assert banned not in text, f"network fallback pattern in handler: {banned}"

# ---------------------------------------------------------------------------
# ABI pin-name consistency against the real top (caught first by the real
# compile: the real top exports dbg_last_g2t_word0_64, not dbg_last_g2t_word0)
# ---------------------------------------------------------------------------

def test_cabi_pin_accesses_documented_against_real_top() -> None:
  """Pin-name consistency of cn_abi.cc against the real top is the cosim
  integrator's contract, not the build slice's. The build slice verified the
  mismatch end-to-end (the real compile fails on `top->dbg_last_g2t_word0` for
  CN_TILE_SCALAR_TOP, whose uniform name is dbg_last_g2t_word0_64) and handed
  the exact fix to the integrator. This test pins the FACTS the integrator's
  fix must satisfy: the real top's port names, so a future top rename that
  invalidates the handoff is caught here."""
  sv = (H / "rtl" / "top" / "coral_tile_scalar_top.sv").read_text()
  header = re.search(r"module coral_tile_scalar_top[\s\S]*?\n\);", sv)
  assert header, "top module header not found"
  ports = set(
    m.group(1)
    for m in re.finditer(
      r"(?:input|output)\s+logic\s*(?:\[[^\]]*\]\s*)?\s*([A-Za-z_][A-Za-z0-9_]*)",
      header.group(0),
    )
  )
  # the real top exports the debug mirror under its uniform _64 pin name;
  # any rename invalidates both the ABI integrator fix and the verified build
  assert "dbg_last_g2t_word0_64" in ports, "the real top's uniform _64 pin name is part of its contract"
  assert "dbg_last_g2t_word0" not in ports
  for required in (
    "posedge_count", "fatal_code", "retire_valid_o", "retire_records_o",
    "program_handle_valid_o", "program_handle_o64", "setup_valid_i", "setup_ready_o",
    "g2t_valid", "g2t_ready", "g2t_words_flat", "g2t_frame_flat",
    "t2g_valid", "t2g_ready", "t2g_words_flat", "t2g_frame_flat",
  ):
    assert required in ports, f"ABI-consumed pin missing from the real top: {required}"
