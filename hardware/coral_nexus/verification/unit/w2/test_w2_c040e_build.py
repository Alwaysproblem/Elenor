"""Static-structure verification of the C040e Bazel build integration (host-only).

Covers the parts of the build slice that must fail closed BEFORE any container
runs: patch-series ordering, overlay entry validity, Bazel target structure
(variant exclusivity, real-top linkage, no stub dependency), the RTL closure
completeness of nexus/BUILD.bazel, and the handler's offline/cache discipline.
The dynamic evidence (materialize + offline build) is produced by the handler
itself; these tests never claim a build.
"""

from __future__ import annotations

import ast
import re
import subprocess
import sys
from copy import deepcopy
from itertools import product
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts" / "lib"))
from sources_tool import load_yaml_limited, parse_series

H = Path(__file__).resolve().parents[3]
ROOT = H.parent.parent
UPSTREAM = H / "upstream" / "coralnpu"
CORALNPU_COMMIT = "f79522157fc0f1d7311f44e209fc36c9c8b7a039"


def _upstream_files() -> set[str]:
  out = subprocess.run(
    ["git", "-C", str(UPSTREAM), "ls-tree", "-r", "--name-only", CORALNPU_COMMIT],
    capture_output=True,
    text=True,
    check=True,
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
    required += [str(p.relative_to(H / "rtl")) for p in (H / "rtl" / sub).glob("*.sv")]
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


class _BindInstance(ast.NodeTransformer):
  """Expand only literal projection/instance choices in the CU build matrix."""

  def __init__(self, bindings: dict[str, int | bool]) -> None:
    self.bindings = bindings

  def visit_Name(self, node: ast.Name) -> ast.AST:
    return ast.Constant(self.bindings[node.id]) if node.id in self.bindings else node

  def visit_Compare(self, node: ast.Compare) -> ast.AST:
    (op,) = node.ops
    (rhs,) = node.comparators
    left, right = ast.literal_eval(self.visit(node.left)), ast.literal_eval(self.visit(rhs))
    assert isinstance(op, (ast.Eq, ast.Gt))
    return ast.Constant(left == right if isinstance(op, ast.Eq) else left > right)

  def visit_BoolOp(self, node: ast.BoolOp) -> ast.AST:
    assert isinstance(node.op, ast.Or)
    return ast.Constant(any(ast.literal_eval(self.visit(value)) for value in node.values))

  def visit_IfExp(self, node: ast.IfExp) -> ast.AST:
    test = ast.literal_eval(self.visit(node.test))
    assert type(test) is bool
    return self.visit(node.body if test else node.orelse)

  def visit_BinOp(self, node: ast.BinOp) -> ast.AST:
    if isinstance(node.op, ast.Mod):
      return ast.Constant(ast.literal_eval(node.left) % ast.literal_eval(self.visit(node.right)))
    return self.generic_visit(node)


def _rules(text: str, kind: str) -> dict[str, dict[str, ast.expr]]:
  """Resolve literal declarations and simple per-instance rules without executing Starlark."""
  rules = {}
  for stmt in ast.parse(text).body:
    if not isinstance(stmt, ast.Expr):
      continue
    expr = stmt.value
    call = expr.elt if isinstance(expr, ast.ListComp) else expr
    if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == kind):
      continue
    arguments = {kw.arg: kw.value for kw in call.keywords if kw.arg is not None}
    variants = [arguments]
    if isinstance(expr, ast.ListComp):
      choices = {}
      for loop in expr.generators:
        assert isinstance(loop.target, ast.Name) and not loop.ifs
        choices[loop.target.id] = _literal_list(text, loop.iter)
      variants = []
      for values in product(*choices.values()):
        assert all(type(value) in (int, bool) for value in values)
        expand = _BindInstance(dict(zip(choices, values, strict=True)))
        variants.append({k: expand.visit(deepcopy(v)) for k, v in arguments.items()})
    for args in variants:
      name = ast.literal_eval(args["name"])
      assert name not in rules, f"duplicate {kind}({name})"
      rules[name] = args
  return rules


def _literal_list(text: str, expr: ast.expr) -> list:
  """Resolve a literal list or named constant in this file."""
  if isinstance(expr, ast.Name):
    for stmt in ast.parse(text).body:
      if (
        isinstance(stmt, ast.Assign)
        and isinstance(stmt.targets[0], ast.Name)
        and stmt.targets[0].id == expr.id
      ):
        return _literal_list(text, stmt.value)
    raise AssertionError(f"undefined flag list {expr.id}")
  return ast.literal_eval(expr)


def _flags(text: str, expr: ast.expr) -> list[str]:
  if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
    return _flags(text, expr.left) + _flags(text, expr.right)
  return _literal_list(text, expr)


def test_cabi_variant_macro_exclusivity() -> None:
  text = _cabi_build()
  # The legacy providers remain scalar-only. Transport and execution may share the
  # native C2 model only where their independent capability contracts allow it.
  expected = {
    "c1": ("c1", set()),
    "c2": ("c2", set()),
    "vme_c2": ("vme_c2", {"CN_VME_NATIVE"}),
    "cu_c2": ("vme_c2", {"CN_VME_NATIVE", "CN_CU_NATIVE", "CN_CU_R5_STAGE", "CN_CU_V4_STAGE"}),
    "cu_exec_n1": ("cu_exec_n1", {"CN_VME_NATIVE", "CN_CU_NATIVE", "CN_CU_EXEC_N1"}),
    **{
      f"cu_exec_n{n}": (f"cu_exec_n{n}", {"CN_VME_NATIVE", "CN_CU_NATIVE", "CN_CU_EXEC_N1", "CN_CU_MULTI"})
      for n in (2, 3, 4)
    },
  }
  for n in range(1, 5):
    model, flags = expected[f"cu_exec_n{n}"]
    expected[f"cu_exec_r5_n{n}"] = (
      model.replace("exec_n", "exec_r5_n"),
      flags | {"CN_CU_R5_EXEC", "CN_CU_R5_STAGE"},
    )
    expected[f"cu_exec_v4_n{n}"] = (
      model.replace("exec_n", "exec_v4_n"),
      flags | {"CN_CU_V4_EXEC", "CN_CU_V4_STAGE"},
    )
  libraries, binaries = _rules(text, "cc_library"), _rules(text, "cc_binary")
  providers = {n for n, lib in libraries.items() if "cn_abi.cc" in ast.literal_eval(lib["srcs"])}
  assert providers == {f"cn_abi_{variant}" for variant in expected}
  assert len(providers) == 16
  settings = {"CN_CU_CONTEXT_COUNT", "CN_CU_VME_INSTANCES", "CN_CU_PROG_SLOTS", "CN_CU_NUMERIC_PROFILE_ID"}
  settings.add("CN_CU_INSTANCES")
  base = _flags(text, ast.Name(id="_CABI_COPTS", ctx=ast.Load()))
  for variant, (model, extensions) in expected.items():
    name = f"cn_abi_{variant}"
    lib = libraries[name]
    assert "cn_abi.cc" in ast.literal_eval(lib["srcs"])
    copts = _flags(text, lib["copts"])
    assert copts[: len(base)] == base
    count = [s for s in copts if s.startswith("-DCN_CU_INSTANCES=")]
    multi = "CN_CU_MULTI" in extensions
    r5 = "CN_CU_R5_EXEC" in extensions
    v4 = "CN_CU_V4_EXEC" in extensions
    assert count == ([f"-DCN_CU_INSTANCES={variant[-1]}"] if multi or r5 or v4 else [])
    if multi or r5 or v4:
      assert f"-DCN_CU_VME_INSTANCES={variant[-1]}u" in copts
    defines = [s[2:].split("=", 1)[0] for s in copts if s.startswith("-D")]
    modes = [s for s in defines if s not in settings]
    assert sorted(modes) == sorted({"CN_TILE_SCALAR_TOP", *extensions}), name
    deps = [d for d in ast.literal_eval(lib["deps"]) if d.startswith("//nexus:")]
    assert deps == [f"//nexus:coral_tile_scalar_top_{model}"], name
    if variant.startswith("cu_exec_"):
      local_deps = [d for d in ast.literal_eval(lib["deps"]) if d.startswith(":")]
      if v4:
        assert local_deps == [":cu_exec_bind_check", ":cu_v4_stage_check"], name
        assert "CN_CU_R5_STAGE" not in defines and "CN_CU_R5_EXEC" not in defines, name
      elif r5:
        assert local_deps == [":cu_r5_stage_check"], name
        assert "CN_CU_V4_STAGE" not in defines and "CN_CU_V4_EXEC" not in defines, name
      else:
        assert local_deps == [":cu_exec_bind_check"], name
        assert "CN_CU_V4_STAGE" not in defines and "CN_CU_V4_EXEC" not in defines, name
    so = binaries[f"libcn_cosim_{variant}.so"]
    assert ast.literal_eval(so["linkshared"]) is True
    assert ast.literal_eval(so["deps"]) == [f":{name}"]
  for banned in ("-DCN_ABI_TRANSPORT_PEER", "-DCN_CTRL_ENDPOINT_UNIT", "CN_TARGET_REAL"):
    assert banned not in text, f"forbidden macro in cabi BUILD: {banned}"
  # real variants depend on the full top model, never on the stub
  assert "//nexus:coral_tile_scalar_top_c1" in text
  assert "//nexus:coral_tile_scalar_top_c2" in text
  assert "cn_protocol_stub" not in text, "real build must never reference the protocol stub"


def test_nexus_variant_flags() -> None:
  text = _nexus_build()
  tops, modules = _rules(text, "verilator_cc_library"), _rules(text, "verilog_library")
  # Follow each model's own module edge. No wrapper or core emission from another ABI
  # may appear alongside its own, including the generated (not checked-in) N1 wrapper.
  variants = {
    "c1": ("top/generated/nexus_core_wrap_c1.sv", "c1", 1),
    "c2": ("top/generated/nexus_core_wrap_c2.sv", "c2", 2),
    "vme_c2": ("top/generated/nexus_core_wrap_c2_vme.sv", "c2_native", 2),
    "cu_exec_n1": (":nexus_core_wrap_cu_exec_n1_gen", "cu_exec_n1", 2),
    **{f"cu_exec_n{n}": (":nexus_core_wrap_cu_exec_multi_gen", "cu_exec_multi", 2) for n in (2, 3, 4)},
  }
  for n in range(1, 5):
    variants[f"cu_exec_r5_n{n}"] = variants[f"cu_exec_n{n}"]
    variants[f"cu_exec_v4_n{n}"] = variants[f"cu_exec_n{n}"]
  assert set(tops) == {f"coral_tile_scalar_top_{variant}" for variant in variants}
  assert len(tops) == 15
  assert ast.literal_eval(modules["nexus_cu_v4_exec_rtl"]["srcs"]) == [
    "memory/cu_v4_source_lock_gate.sv",
    "vme/cu_v4_operand_group_gate.sv",
    "vme/cu_v4_n1_select_gate.sv",
    "vme/cu_v4_supply_arb_gate.sv",
    "vme/cu_v4_supply_arb.sv",
    "top/cu_v4_entry_gate.sv",
    "top/cu_v4_end_gate.sv",
    "top/cu_v4_last_use_gate.sv",
    "w6/cu_v4_late_echo_gate.sv",
    "top/cu_v4_probe_pack.sv",
  ]
  assert "memory/cu_v4_source_lock_gate.sv" not in _flags(text, modules["nexus_cu_exec_rtl"]["srcs"])
  assert "vme/cu_v4_operand_group_gate.sv" not in _flags(text, modules["nexus_cu_exec_rtl"]["srcs"])
  assert "vme/cu_v4_n1_select_gate.sv" not in _flags(text, modules["nexus_cu_exec_rtl"]["srcs"])
  assert "vme/cu_v4_supply_arb_gate.sv" not in _flags(text, modules["nexus_cu_exec_rtl"]["srcs"])
  assert "vme/cu_v4_supply_arb.sv" not in _flags(text, modules["nexus_cu_exec_rtl"]["srcs"])
  assert "top/cu_v4_entry_gate.sv" not in _flags(text, modules["nexus_cu_exec_rtl"]["srcs"])
  assert "top/cu_v4_end_gate.sv" not in _flags(text, modules["nexus_cu_exec_rtl"]["srcs"])
  assert "top/cu_v4_last_use_gate.sv" not in _flags(text, modules["nexus_cu_exec_rtl"]["srcs"])
  assert "w6/cu_v4_late_echo_gate.sv" not in _flags(text, modules["nexus_cu_exec_rtl"]["srcs"])
  assert "top/cu_v4_probe_pack.sv" not in _flags(text, modules["nexus_cu_exec_rtl"]["srcs"])
  for variant, (wrapper, core, contexts) in variants.items():
    model = tops[f"coral_tile_scalar_top_{variant}"]
    module = modules[ast.literal_eval(model["module"]).removeprefix(":")]
    assert set(ast.literal_eval(module["srcs"])) == {wrapper, "top/coral_tile_scalar_top.sv"}, variant
    taps = [d for d in ast.literal_eval(module["deps"]) if d.endswith("_verilog_store_tap")]
    assert taps == [f":nexus_scalar_core_{core}_verilog_store_tap"], variant
    v4_dep = ":nexus_cu_v4_exec_rtl" in ast.literal_eval(module["deps"])
    assert v4_dep == variant.startswith("cu_exec_v4_"), variant
    flags = _flags(text, model["vopts"])
    assert [s for s in flags if s.startswith("-GCONTEXT_COUNT=")] == [f"-GCONTEXT_COUNT={contexts}"]
    assert ("+define+NEXUS_CORE_C1" in flags) == (contexts == 1)
    assert ("+define+CN_VME_NATIVE" in flags) == (variant == "vme_c2" or variant.startswith("cu_exec_"))
    assert ("+define+CN_CU_EXEC_N1" in flags) == variant.startswith("cu_exec_")
    assert ("+define+CN_CU_R5_EXEC" in flags) == variant.startswith(("cu_exec_r5_", "cu_exec_v4_"))
    assert ("+define+CN_CU_V4_EXEC" in flags) == variant.startswith("cu_exec_v4_")
    multi = core == "cu_exec_multi"
    assert ("+define+CN_CU_MULTI" in flags) == multi
    count = [s for s in flags if s.startswith("+define+CN_CU_INSTANCES=")]
    assert count == ([f"+define+CN_CU_INSTANCES={variant[-1]}"] if multi else [])
    assert ast.literal_eval(model["systemc"]) is False and ast.literal_eval(model["trace"]) is False
    assert "-fPIC" in ast.literal_eval(model["copts"])
    assert "-Inexus/protocol" in flags and "--pins-bv" not in flags


def test_nexus_rtl_closure_files_listed() -> None:
  """nexus BUILD srcs must cover exactly the top's H-owned RTL closure."""
  text = _nexus_build()
  closure = [
    "memory/c029_params_pkg.sv",
    "memory/c031_lsu_pkg.sv",
    "memory/c032_mfe_pkg.sv",
    "memory/arena_ledger.sv",
    "memory/cache.sv",
    "memory/l1_bank.sv",
    "memory/l1_miss_path.sv",
    "memory/l1_program_port.sv",
    "memory/lsu_cache_path.sv",
    "memory/cu_v4_cross_order_gate.sv",
    "memory/lsu_mslot.sv",
    "memory/mfe_l1_port.sv",
    "memory/mfe_top.sv",
    "memory/mshr_table.sv",
    "memory/slot_frame.sv",
    "memory/transfer_cancel_tracker.sv",
    "memory/transfer_outbridge.sv",
    "w1/c040_endpoint_pkg.sv",
    "w1/cn_t2g_fifo.sv",
    "w1/tile_ctrl_endpoint.sv",
    "w5/install_service.sv",
    "w6/c033_event_pkg.sv",
    "w6/c034_reset_pkg.sv",
    "w6/completion_bus.sv",
    "w6/event_table.sv",
    "w6/first_fault_latch.sv",
    "w6/reset_endpoint.sv",
    "w6/terminal_store.sv",
    "w6/wait_record.sv",
    "scalar/c038_scalar_pkg.sv",
    "scalar/scalar_helper_issue.sv",
    "top/ctrl_fwd_consumer.sv",
    "top/ibus_fetch_adapter.sv",
    "top/launch_ctl.sv",
    "top/mem_bridge.sv",
    "top/program_bridge.sv",
    "top/coral_tile_scalar_top.sv",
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
  ports = {
    m.group(1)
    for m in re.finditer(
      r"(?:input|output)\s+logic\s*(?:\[[^\]]*\]\s*)?\s*([A-Za-z_][A-Za-z0-9_]*)", header.group(0)
    )
  }
  # the real top exports the debug mirror under its uniform _64 pin name;
  # any rename invalidates both the ABI integrator fix and the verified build
  assert "dbg_last_g2t_word0_64" in ports, "the real top's uniform _64 pin name is part of its contract"
  assert "dbg_last_g2t_word0" not in ports
  for required in (
    "posedge_count",
    "fatal_code",
    "retire_valid_o",
    "retire_records_o",
    "program_handle_valid_o",
    "program_handle_o64",
    "setup_valid_i",
    "setup_ready_o",
    "g2t_valid",
    "g2t_ready",
    "g2t_words_flat",
    "g2t_frame_flat",
    "t2g_valid",
    "t2g_ready",
    "t2g_words_flat",
    "t2g_frame_flat",
  ):
    assert required in ports, f"ABI-consumed pin missing from the real top: {required}"
