"""AT-06 (CU-07): host checker tests + oneTile RTL runner/replay for pure-RVV and fused VME+RVV.

Use the locked container (`--network none --read-only`) for RTL acquisition; `--replay`
never loads or executes `libcn_cosim.so`. Reports effective elements/edge strictly as
facts-only observations on authorized original RVV (`NUM_FALU=2`, `VLEN=128`).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import struct
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import yaml

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_pipeline_check import _LINE, _reference
from hardware.coral_nexus.verification.checkers.rvv_at06_check import (
  FALU_CMP,
  FALU_CVT,
  FALU_FMA,
  FALU_UOP_SCHEMA,
  PURE_IDENTITY_SCHEMA,
  grade_fused_rvv,
  grade_pure_rvv,
)
from pipeline_validator.compiled_program import parse_compiled_program
from pipeline_validator.compiler import compile_program
from pipeline_validator.config import HardwareConfig, SimConfig
from pipeline_validator.cosim import abi
from pipeline_validator.cosim.cu_capture import (
  admission_record,
  capture_inputs,
  evidence_digests,
  file_sha256,
  save_window,
)
from pipeline_validator.cosim.cu_exec_abi import verify_exec_receipt
from pipeline_validator.cosim.cu_exec_projection import project_exec
from pipeline_validator.cosim.cu_execution import CuProgram, compile_cu, compile_schedule, sealed_program
from pipeline_validator.cosim.cu_schedule import build_schedule, private_bindings
from pipeline_validator.cosim.cu_tasks import binding_inputs
from pipeline_validator.cosim.native_cu import _run as run_cu_native
from pipeline_validator.cosim.native_services import NativeTileServices
from pipeline_validator.cosim.native_vme_dual import (
  collect_dispatches,
  dispatch_symbol,
  sealed_context_name,
  split_sealed_module,
  verify_case_roles,
)
from pipeline_validator.cosim.program_prepare import (
  ProgramRelease,
  compose_exec_releases,
  load_program_release,
  prepare_program_release,
)
from pipeline_validator.cosim.rtl_backend import RtlTileBackend
from pipeline_validator.cosim.run import (
  REPO_ROOT,
  _fault_records,
  _residual_pending,
  drive_group,
  trusted_setup_for,
)
from pipeline_validator.cosim.w3_trace_capture import probe_env
from pipeline_validator.execution_ir import ExecTileGroupTask, GlobalBinding, launch_descriptors
from pipeline_validator.loader import load_program
from pipeline_validator.memory.byte_store import ByteStore
from pipeline_validator.package import parse_strict
from pipeline_validator.package.binding_ir import layouts_coexist
from pipeline_validator.package.cu_progress import report_digest
from pipeline_validator.tile_group import TileGroup
from pipeline_validator.workload_ir import parse_workload_ir

H = REPO_ROOT / "hardware/coral_nexus"
ORACLE_DIR = H / "verification/oracle"
CS1_CONFIG = H / "configs/cs1_c2.yaml"
N2_CONFIG = H / "configs/cu_c2_n2.yaml"
STREAM_ORACLE = H / "verification/scenarios/w5_rvv_stream.yaml"
SMOKE_ORACLE = H / "verification/scenarios/w5_rvv_smoke.yaml"
CU_ORACLE = H / "verification/scenarios/cu_multi_oracle.yaml"


def _ensure_oracle_path() -> None:
  if str(ORACLE_DIR) not in sys.path:
    sys.path.insert(0, str(ORACLE_DIR))


# ---------------------------------------------------------------------------
# Independent C047/C049 oracle builders for pure-RVV and fused AT-06 cases
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class PureCase:
  name: str
  family: str
  n: int
  package_dir: str
  launch_slot: str
  input_bytes: dict[str, bytes]
  expected_output_bytes: bytes
  rvv_flags_delta: int
  witness: dict[str, int]
  frame: dict[str, Any]
  output_binding: str = "Y"
  max_cycles: int = 120000


def _wrap_rvv_case(case: Any, *, launch_slot: str = "A") -> PureCase:
  return PureCase(
    name=case.name,
    family=case.family,
    n=int(case.n),
    package_dir=case.package_dir,
    launch_slot=launch_slot,
    input_bytes=dict(case.input_bytes),
    expected_output_bytes=bytes(case.expected_output_bytes),
    rvv_flags_delta=int(case.rvv_flags_delta),
    witness=dict(case.witness),
    frame=dict(case.frame),
    output_binding=case.output_binding,
    max_cycles=int(case.max_cycles),
  )


def _distinct_stream_ctx1(base: PureCase) -> PureCase:
  """Build an independent C047 384-element add_stream case with NV|OF|NX (0x15)."""
  _ensure_oracle_path()
  import bitwise_rvv_fp32 as rvv_fp32
  import vme_kernel_scenarios as vme
  from bitwise_scalar import FRM_RNE
  from w3_malignant_scenarios import BF16_MAX, BF16_ONE, BF16_SNAN

  n = 384
  xs = list(vme.generate_bf16_tensor(0xA601_0001, n))
  bs = list(vme.generate_bf16_tensor(0xA601_0002, n))
  # Lane 0: active sNaN raises NV (0x10).
  xs[0], bs[0] = BF16_SNAN, BF16_ONE
  # Lane 1: BF16_MAX + BF16_MAX overflows BF16 narrow -> OF|NX (0x05).
  xs[1], bs[1] = BF16_MAX, BF16_MAX

  out_lanes: list[int] = []
  flags = 0
  for start in range(0, n, 8):
    # Exact scalar bit-expansion widen (matches rvv_fadd_stream.S `slli t4,t4,16`).
    wx = [(v & 0xFFFF) << 16 for v in xs[start : start + 8]]
    wb = [(v & 0xFFFF) << 16 for v in bs[start : start + 8]]
    added = rvv_fp32.vfadd_vv(wx, wb, frm=FRM_RNE)
    narrowed = rvv_fp32.vfncvtbf16_f_f_w(added.lanes, frm=FRM_RNE)
    out_lanes.extend(narrowed.lanes)
    flags |= (added.fflags_delta | narrowed.fflags_delta) & 0x1F
  assert flags == 0x15, f"expected NV|OF|NX (0x15), got {flags:#04x}"
  x_bytes = vme.bf16_bytes(xs)
  b_bytes = vme.bf16_bytes(bs)
  y_bytes = vme.bf16_bytes(out_lanes)
  assert x_bytes != base.input_bytes["X"] and y_bytes != base.expected_output_bytes
  return replace(
    base,
    name="add_stream_ctx1_nv_of_nx",
    input_bytes={"X": x_bytes, "B": b_bytes},
    expected_output_bytes=y_bytes,
    rvv_flags_delta=flags,
  )


def _load_pure_oracle_cases() -> dict[str, Any]:
  _ensure_oracle_path()
  import rvv_kernel_scenarios as w5r

  (stream_raw,) = w5r.load_cases(STREAM_ORACLE)
  smoke_raw = {c.name: c for c in w5r.load_cases(SMOKE_ORACLE)}
  stream_c0 = _wrap_rvv_case(stream_raw, launch_slot="A")
  stream_c1 = _distinct_stream_ctx1(stream_c0)
  packing_tail_b = _wrap_rvv_case(smoke_raw["packing_tail"], launch_slot="B")
  controls = {
    name: _wrap_rvv_case(smoke_raw[name], launch_slot="A")
    for name in ("add", "add_tail", "packing", "packing_tail", "pow_tail")
  }
  return {
    "stream_c0": stream_c0,
    "stream_c1": stream_c1,
    "packing_tail_b": packing_tail_b,
    "controls": controls,
  }


def _build_fused_case(
  c0_ops: dict[str, list[int]], c1_ops: dict[str, list[int]], *, c0_k_rows: int = 32, c1_last_tn: int = 12
) -> Any:
  """Build an independent C047 fused 2-chain CuCase supporting K=32 or K=16 on C0."""
  _ensure_oracle_path()
  import cu_scenarios as cu_ref
  import vme_kernel_scenarios as vme

  a0 = vme.bf16_bytes(c0_ops["MAT_A"])
  b0 = vme.bf16_bytes(c0_ops["MAT_B"])
  a1 = vme.bf16_bytes(c1_ops["MAT_A"])
  b1 = vme.bf16_bytes(c1_ops["MAT_B"])
  a0_eff = a0[: c0_k_rows * _LINE.size]
  b0_eff = b0[: c0_k_rows * _LINE.size]

  _t0, f0, d0, y0, r0 = _reference(a0_eff, b0_eff, 16)
  _t1, f1, d1, y1, r1 = _reference(a1, b1, c1_last_tn)
  v0 = 0
  for fl in f0:
    v0 |= fl
  v1 = 0
  for fl in f1:
    v1 |= fl
  drain_sha = hashlib.sha256(vme.bf16_bytes(d0) + vme.bf16_bytes(d1)).hexdigest()
  pairs0 = 16 * 16 * c0_k_rows
  pairs1 = 16 * (16 * 30 + c1_last_tn * 2)
  return cu_ref.CuCase(
    inputs={"A": a0 + a1, "B": b0 + b1},
    outputs={"Y": y0 + y1},
    vme_flags=v0 | v1,
    rvv_flags=r0 | r1,
    pairs=pairs0 + pairs1,
    blocks=2,
    inplace=False,
    drain_sha256=drain_sha,
    chain_pairs=(pairs0, pairs1),
    chain_vme_flags=(v0, v1),
    chain_rvv_flags=(r0, r1),
    chain_last_tn=(16, c1_last_tn),
  )


def _fused_oracle_cases() -> dict[str, Any]:
  _ensure_oracle_path()
  import cu_scenarios as cu_ref

  c0_full = _build_fused_case(cu_ref._operands(0), cu_ref._inexact_tail(1, 12), c0_k_rows=32, c1_last_tn=12)
  c1_full = _build_fused_case(
    cu_ref._overflow_operands(0xA611, 16), cu_ref._unit_operands(0xA613, 12), c0_k_rows=32, c1_last_tn=12
  )
  c1_short = _build_fused_case(
    cu_ref._overflow_operands(0xA621, 16), cu_ref._unit_operands(0xA623, 12), c0_k_rows=16, c1_last_tn=12
  )
  assert (c0_full.vme_flags, c0_full.rvv_flags) != (c1_full.vme_flags, c1_full.rvv_flags)
  assert (c0_full.vme_flags, c0_full.rvv_flags) != (c1_short.vme_flags, c1_short.rvv_flags)
  assert c0_full.outputs["Y"] != c1_full.outputs["Y"] != c1_short.outputs["Y"]
  return {"c0_full": c0_full, "c1_full": c1_full, "c1_short": c1_short}


# ---------------------------------------------------------------------------
# Pure-RVV single/dual-Context oneTile runner on cu_c2_n2 (original RVV)
# ---------------------------------------------------------------------------
def _verify_pure_library_meta(library: Path) -> dict[str, Any]:
  """Verify the cu_c2_n2 RTL library used for pure-RVV acquisition.

  Pure RVV executes on `cu_c2_n2` (`rvv_service_variant: original`, `NUM_FALU=2`,
  `VLEN=128`) because `cu_c2_n2` wires `cuLsuOperandReady` -> `uop_lsu_ctx_ready_lsu2rvv`
  and `x.fire` gating on `LsuSuperSlot.vectorData`, avoiding legacy `cs1_c2` dual-Context
  concurrent `vse16.v` desync while preserving identical single-Context `add_stream` service
  behavior.
  """
  target = yaml.safe_load(N2_CONFIG.read_bytes())
  assert target["capabilities"]["rvv_service_variant"] == "original"
  verify_exec_receipt(library, target=target)
  return parse_strict((library.parent / "build_meta.json").read_text(encoding="utf-8"))


def _extract_tile_program_body(sealed_source: str) -> str:
  head = split_sealed_module(sealed_source)
  prefix = "builtin.module {\n"
  assert head.startswith(prefix), "unexpected sealed module prefix"
  return head[len(prefix) :]


def _build_pure_schedule_source(
  sealed_by_ctx: dict[int, tuple[str, ExecTileGroupTask, dict[str, Any]]],
) -> str:
  """Combine 1 or 2 sealed RVV tile.programs into one single/dual-Context nest.context."""
  tile_progs: list[str] = []
  seen_symbols: set[str] = set()
  for ctx in sorted(sealed_by_ctx):
    src, _, _ = sealed_by_ctx[ctx]
    sym = dispatch_symbol(src)
    if sym not in seen_symbols:
      seen_symbols.add(sym)
      tile_progs.append(_extract_tile_program_body(src))

  args_list: list[str] = []
  total_l2 = 0
  ctx_views: dict[int, tuple[str, Any, list[Any], list[int], list[int], list[str], list[str]]] = {}
  for ctx in sorted(sealed_by_ctx):
    src, task, kernel = sealed_by_ctx[ctx]
    sym = dispatch_symbol(src)
    (_, req, role) = collect_dispatches(task)[0]
    buffers = {b.slot: b for b in task.l2_buffers}
    views = [buffers[slot] for slot in role.actuals]
    ext_names = [v["handle"].upper() for v in (*kernel["ins"], *kernel["outs"])]
    assert len(ext_names) == len(views)
    ins = [i for i, b in enumerate(views) if b.role == "in"]
    outs = [i for i, b in enumerate(views) if b.role == "out"]
    types = ["x".join((*map(str, b.dims), b.dtype)) for b in views]
    for ext, ty in zip(ext_names, types, strict=True):
      gname = ext if ctx == 0 else f"ctx{ctx}_{ext}"
      args_list.append(f"%{gname} : !nest.global_memref<{ty}>")
    assert task.resource_contract is not None
    total_l2 += task.resource_contract.l2_spm_bytes
    ctx_views[ctx] = (sym, req, views, ins, outs, types, ext_names)

  first_src, first_task, _ = sealed_by_ctx[min(sealed_by_ctx)]
  first_contract = first_task.resource_contract
  assert first_contract is not None
  ctx_name = sealed_context_name(first_src)
  lines = [
    "builtin.module {",
    *tile_progs,
    f"  nest.context @{ctx_name}({', '.join(args_list)}) placement = 1 "
    f"resource_contract = #nest.context_resources<l2_mode = {first_contract.l2_mode}, "
    f"allowed_profiles = {list(first_contract.allowed_profiles)}, "
    f"logical_tasks = {len(sealed_by_ctx)}, l2_spm_bytes = {total_l2}, "
    f"requested_contexts_per_tile = {max(sealed_by_ctx) + 1}> {{",
  ]
  for ctx in sorted(sealed_by_ctx):
    sym, _req, views, ins, _outs, types, ext_names = ctx_views[ctx]
    for i, (view, ty, ext) in enumerate(zip(views, types, ext_names, strict=True)):
      gname = ext if ctx == 0 else f"ctx{ctx}_{ext}"
      rank = len(view.dims)
      lines.append(
        f"    %g{ctx}v{i} = nest.subview %{gname} offsets = {[0] * rank} "
        f"sizes = {list(view.dims)} strides = {[1] * rank} : !nest.global_view<{ty}>"
      )
    for i, (view, ty) in enumerate(zip(views, types, strict=True)):
      lines.append(
        f'    %s{ctx}v{i} = nest.alloc slot = "s{ctx}v{i}" role = "{view.role}" '
        f'shape = {list(view.dims)} dtype = "{view.dtype}" alignment = {view.alignment} '
        f": !nest.l2_buffer<{ty}>"
      )
    for i in ins:
      lines.append(
        f"    %p{ctx}v{i} = nest.dma.prefetch.async %g{ctx}v{i} into %s{ctx}v{i}"
        f' : !nest.event<"p{ctx}v{i}">'
      )
  lines.append("    %tasks = nest.task.range from = 0 to = 1 : !nest.task_range")
  for ctx in sorted(sealed_by_ctx):
    sym, req, views, ins, outs, _types, _ext = ctx_views[ctx]
    slots = [f"%s{ctx}v{i}" for i in range(len(views))]
    lines.append(
      f"    %done{ctx}, %released{ctx}, %ready{ctx} = nest.dispatch.tasks.async @{sym} "
      f"l1_mode = {req.requested_l1_mode} context = {ctx} tasks(%tasks) globals() "
      f"bindings({', '.join(slots)}) ins({', '.join(slots[i] for i in ins)}) "
      f"outs({', '.join(slots[i] for i in outs)}) "
      "signal_policy { input_released = #nest.aggregate<all_tasks>, "
      f"output_ready = #nest.aggregate<all_tasks> }} "
      f"depends_on({', '.join(f'%p{ctx}v{i}' for i in ins)}) "
      f': (!nest.event<"done{ctx}">, !nest.event<"released{ctx}">, !nest.event<"ready{ctx}">)'
    )
  waits: list[str] = []
  for ctx in sorted(sealed_by_ctx):
    _sym, _req, _views, ins, outs, _types, _ext = ctx_views[ctx]
    for i in ins:
      lines.append(f"    nest.release %s{ctx}v{i} depends_on(%p{ctx}v{i}, %released{ctx})")
    for i in outs:
      lines.append(
        f"    %stored{ctx}v{i} = nest.dma.store.async %s{ctx}v{i} into %g{ctx}v{i} "
        f'depends_on(%ready{ctx}) : !nest.event<"stored{ctx}v{i}">'
      )
      lines.append(f"    nest.release %s{ctx}v{i} depends_on(%stored{ctx}v{i})")
      waits.append(f"%stored{ctx}v{i}")
    waits.append(f"%done{ctx}")
  lines.extend((f"    nest.await {', '.join(waits)}", "    nest.return", "  }", "}", ""))
  return "\n".join(lines)


def _pure_identity(
  library: Path, packages: dict[int, tuple[Path, str]], cases: dict[int, PureCase], scenario: dict[str, Any]
) -> dict[str, Any]:
  build = library.parent / "build_meta.json"
  meta = parse_strict(build.read_text(encoding="utf-8"))
  tree = parse_strict((library.parent / "work/materialize_manifest.json").read_text(encoding="utf-8"))
  return {
    "schema": PURE_IDENTITY_SCHEMA,
    "source": tree["sources"],
    "work_tree_digest": tree["work_tree_digest"],
    "library_sha256": meta["library_sha256"],
    "build_sha256": file_sha256(build),
    "target_sha256": file_sha256(N2_CONFIG),
    "package_target_sha256": file_sha256(CS1_CONFIG),
    "releases": {
      str(ctx): {
        "slot": slot,
        "release_sha256": file_sha256(root / "release.yaml"),
        "elf_sha256": file_sha256(root / slot / "image.elf"),
        "slot_freeze_sha256": file_sha256(root / "slot_freeze.json"),
      }
      for ctx, (root, slot) in sorted(packages.items())
    },
    "inputs_sha256": {
      f"ctx{ctx}_{name}": hashlib.sha256(blob).hexdigest()
      for ctx, case in sorted(cases.items())
      for name, blob in sorted(case.input_bytes.items())
    },
    "scenario": scenario,
    "rvv_service_variant": "original",
    "threshold_registration_sha256": None,
  }


def _run_pure_once(
  cases: dict[int, PureCase],
  package_root: Path,
  library: Path,
  identity: dict[str, Any],
  out_dir: Path,
  *,
  passive: bool,
) -> None:
  out_dir.mkdir(parents=True, exist_ok=True)
  releases: dict[int, ProgramRelease] = {}
  sealed_by_ctx: dict[int, tuple[str, ExecTileGroupTask, dict[str, Any]]] = {}
  setups_by_slot: dict[str, Any] = {}
  slot_by_ctx: dict[int, str] = {}
  hbm_bindings: dict[str, GlobalBinding] = {}
  seed_blobs: dict[str, bytes] = {}
  prog_slots_meta: dict[str, dict[str, Any]] = {}
  prog_packages: dict[str, Any] = {}
  next_prog_iova = 0x300000

  for ctx in sorted(cases):
    case = cases[ctx]
    root = package_root / case.package_dir
    slot = case.launch_slot
    rel = load_program_release(root / "release.yaml", root, config_path=CS1_CONFIG)
    releases[ctx] = rel
    slot_by_ctx[ctx] = slot
    image = rel.packages[slot]
    (kernel,) = image.to_dict()["binding_manifest"]["kernels"]
    sealed = parse_compiled_program((root / slot / "compiled_program.json").read_text(encoding="utf-8"))
    assert isinstance(sealed.entry, ExecTileGroupTask)
    sealed_by_ctx[ctx] = (sealed.source_ir, sealed.entry, kernel)

    if slot in prog_packages:
      assert prog_packages[slot].package_hash == image.package_hash
    else:
      spec = dict(rel.scenario["slots"][slot])
      spec["hbm_iova"] = next_prog_iova
      next_prog_iova += ((len(image.text) + 0xFFF) // 0x1000) * 0x1000
      prog_slots_meta[slot] = spec
      prog_packages[slot] = image
      setups_by_slot[slot] = trusted_setup_for(image)

    # Disjoint HBM bindings: ctx0 keeps sealed IOVAs (0x100000..0x200000),
    # ctx1 shifts by +0x400000 (well above PROGRAM HBM at 0x300000).
    iova_shift = 0 if ctx == 0 else 0x400000
    for bname, binding in rel.bindings.items():
      gname = bname if ctx == 0 else f"ctx{ctx}_{bname}"
      hbm_bindings[gname] = replace(binding, name=gname, base_iova=binding.base_iova + iova_shift)
    for name, blob in case.input_bytes.items():
      gname = name if ctx == 0 else f"ctx{ctx}_{name}"
      seed_blobs[gname] = blob

  if len(prog_packages) == 2:
    layouts_coexist(prog_packages["A"].view, prog_packages["B"].view)

  storage = releases[min(releases)].storage
  for rel in releases.values():
    assert rel.storage == storage
  composed_release = ProgramRelease({"slots": prog_slots_meta}, prog_packages, hbm_bindings, storage)

  source = _build_pure_schedule_source(sealed_by_ctx)
  hw = HardwareConfig().with_overrides(num_tiles=1)
  sim = SimConfig(fidelity="full_memory", context_count=2)
  compiled = compile_program(parse_workload_ir(source), hw, sim, binding_assumptions=hbm_bindings)
  loaded = load_program(compiled, hw, sim, actual_bindings=hbm_bindings).compiled.entry
  assert isinstance(loaded, ExecTileGroupTask)
  dispatches = collect_dispatches(loaded)
  assert [role.context_id for _, _, role in dispatches] == sorted(cases)
  for ctx, dispatch in zip(sorted(cases), dispatches, strict=True):
    sealed_task = sealed_by_ctx[ctx][1]
    sealed_role = next(iter(sealed_task.role_bindings.values()))
    if sealed_task.binding_id != loaded.binding_id:
      old_prefix = f"{sealed_task.binding_id}:"
      new_prefix = f"{loaded.binding_id}:"
      assert all(ins.instruction_id.startswith(old_prefix) for ins in sealed_role.tile_program.insts)
      expected_role = replace(
        sealed_role,
        tile_program=replace(
          sealed_role.tile_program,
          insts=tuple(
            replace(ins, instruction_id=new_prefix + ins.instruction_id[len(old_prefix) :])
            for ins in sealed_role.tile_program.insts
          ),
        ),
      )
    else:
      expected_role = sealed_role
    errs = verify_case_roles([dispatch], expected_role, [ctx])
    assert not errs, f"ctx{ctx}: {errs}"

  store = ByteStore()
  budget = max(c.max_cycles for c in cases.values())

  def _execute() -> tuple[int, Any, list[dict[str, Any]], dict[str, bytes], list[dict[str, Any]]]:
    port = RtlTileBackend(
      0,
      library=library,
      is_unit_stub=False,
      setups=tuple(setups_by_slot.values()),
      incomplete_out_dir=out_dir,
    )
    admissions: dict[tuple[int, int], dict[str, Any]] = {}
    try:
      first_edge = int(port.abi.status().posedge_count) + 1
      ports = {0: port}
      group = TileGroup(
        hw,
        fidelity=sim.fidelity,
        context_count=2,
        memory_trace=False,
        byte_store=store,
        backend_kind="rtl",
        boundary_ports=ports,
      )
      cycle = 0
      while not group.profile_controller.initialized:
        group.profile_controller.step(cycle)
        cycle += 1
      group.begin_launch(compiled, hbm_bindings)
      prepared = prepare_program_release(composed_release, hbm=group.hbm)
      identities = prepared.attach(group.program_table, 0)
      for ctx, (_, _, role) in zip(sorted(cases), dispatches, strict=True):
        descs = tuple(launch_descriptors(role))
        group.admission.register_launch(
          loaded.binding_id, role_id=role.role_id, identity=identities[slot_by_ctx[ctx]], descriptors=descs
        )
      for gname, blob in seed_blobs.items():
        store.seed_hbm(hbm_bindings[gname].base_iova, blob)
      store.validate_seed_coverage()
      group.load_task(loaded, input_bindings=hbm_bindings)

      def observe(_cycle: int, machine: TileGroup) -> None:
        for ticket in machine.admission.tickets.values():
          key = (ticket.ctx_slot, ticket.ctx_generation)
          if ticket.accepted and key not in admissions and ticket.arena_alloc_gen is not None:
            admissions[key] = admission_record(ticket)

      window = drive_group(group, ports, cycle, budget, after_step=observe)
      assert window.incomplete is None, f"pure-RVV run incomplete: {window.incomplete}"
      assert not _residual_pending(group, ports)
      assert not _fault_records(group) and not group.sequencer.faulted and group.sequencer.done
      outputs: dict[str, bytes] = {}
      for ctx, case in sorted(cases.items()):
        gname = case.output_binding if ctx == 0 else f"ctx{ctx}_{case.output_binding}"
        b = hbm_bindings[gname]
        outputs[f"ctx{ctx}_Y"] = store.read_hbm(b.base_iova, b.size_bytes)

      # Compute per-owner RVV fflags ledger from native retirements
      flags_or = dict.fromkeys(cases, 0)
      for _tile, rec in window.retirements:
        ctx = rec.field("ctx_slot")
        if rec.field("flags_valid"):
          flags_or[ctx] |= rec.field("fflags") & 0x1F
      flags = [
        {
          "ctx_slot": ctx,
          "ctx_generation": next(g for c, g in admissions if c == ctx),
          "vme": 0,
          "rvv": flags_or[ctx],
        }
        for ctx in sorted(cases)
      ]
      return first_edge, window, list(admissions.values()), outputs, flags
    finally:
      port.close()

  if passive:
    with probe_env(out_dir / "probe"):
      first_edge, window, adm_list, outputs, flags = _execute()
  else:
    first_edge, window, adm_list, outputs, flags = _execute()

  save_window(
    out_dir,
    passive=False,
    inputs=identity,
    admissions=adm_list,
    first_edge=first_edge,
    window=window,
    flags=flags,
    outputs=outputs,
  )
  # Patch mode field to "passive" when passive=True (save_window only writes manifest when passive=False).
  if passive:
    mpath = out_dir / "manifest.json"
    mdoc = parse_strict(mpath.read_text(encoding="utf-8"))
    mdoc["mode"] = "passive"
    mpath.write_text(json.dumps(mdoc, sort_keys=True, indent=2) + "\n", encoding="utf-8")


def _run_pure_suite(package_root: Path, library: Path, out: Path, *, replay: bool) -> dict[str, Any]:
  _verify_pure_library_meta(library)
  oracle = _load_pure_oracle_cases()
  plan: list[tuple[str, dict[int, PureCase], bool, bool]] = [
    ("pure_single_stream", {0: oracle["stream_c0"]}, True, False),
    ("pure_dual_stream", {0: oracle["stream_c0"], 1: oracle["stream_c1"]}, True, True),
    ("pure_dual_mixed_tail", {0: oracle["stream_c0"], 1: oracle["packing_tail_b"]}, True, True),
    *((f"pure_ctrl_{name}", {0: case}, False, False) for name, case in oracle["controls"].items()),
  ]

  summary: dict[str, Any] = {}
  for name, cases, req_dual_falu, req_distinct in plan:
    dest = out / name
    pkg_map = {ctx: (package_root / case.package_dir, case.launch_slot) for ctx, case in cases.items()}
    programs: dict[int, tuple[int, bytes]] = {}
    freezes: dict[int, dict[str, Any]] = {}
    for ctx, (root, slot) in pkg_map.items():
      rel = load_program_release(root / "release.yaml", root, config_path=CS1_CONFIG)
      img = rel.packages[slot]
      setup = trusted_setup_for(img)
      programs[ctx] = (int(setup.text_base), bytes(img.text))
      freezes[ctx] = parse_strict((root / "slot_freeze.json").read_text(encoding="utf-8"))

    scenario = {
      "case": "at06_pure",
      "name": name,
      "contexts": sorted(cases),
      "require_dual_falu": req_dual_falu,
      "require_distinct_dual": req_distinct,
      "oracle_source": file_sha256(ORACLE_DIR / "rvv_kernel_scenarios.py"),
    }
    identity = _pure_identity(library, pkg_map, cases, scenario)
    if not replay:
      _run_pure_once(cases, package_root, library, identity, dest / "normal", passive=False)
      _run_pure_once(cases, package_root, library, identity, dest / "passive", passive=True)
    report = grade_pure_rvv(
      dest / "normal",
      dest / "passive",
      expected_cases=cases,
      programs=programs,
      expected_identity=identity,
      slot_freezes=freezes,
      require_dual_falu=req_dual_falu,
      require_distinct_dual=req_distinct,
    )
    encoded = json.dumps(report, sort_keys=True, indent=2) + "\n"
    rpath = dest / "at06_pure.json"
    if replay:
      assert encoded == rpath.read_text(encoding="utf-8"), f"{name}: pure AT-06 replay changed"
    else:
      rpath.write_text(encoded, encoding="utf-8")
    summary[name] = {
      "verdict": report["verdict"],
      "falu_effective_elements": report["falu_effective_elements"],
      "output_effective_elements": report["output_effective_elements"],
      "service_window_edges": report["service_window_edges"],
      "falu_issue_edges": report["falu_issue_edges"],
      "observation_window_edges": report["observation_window_edges"],
      "falu_effective_elements_per_service_window_edge": report[
        "falu_effective_elements_per_service_window_edge"
      ],
      "output_effective_elements_per_service_window_edge": report[
        "output_effective_elements_per_service_window_edge"
      ],
      "dual_falu_issue_edges": report["dual_falu_issue_edges"],
      "unit_pops": report["unit_pops"],
    }
    print(name, "PASS", summary[name], flush=True)
  return summary


# ---------------------------------------------------------------------------
# Fused VME+RVV oneTile runner on cu_c2_n2
# ---------------------------------------------------------------------------
_DRAIN_SKEW_DEFER = 72


class _LateCtx0B(NativeTileServices):
  """Deterministically defer ctx0's final 64 B leg of B so ctx0's Phase-2 vfmax.vv
  cluster aligns with ctx1's 64-edge VME drain_hold window. Applied identically to
  both `fused_drain_base` and `fused_drain_hold`; authorization/data stay with W4."""

  def _settle(self, item: Any, cycle: int) -> Any:
    f = item.frame
    if f.ctx_slot == 0 and f.binding_id == 2 and f.binding_offset == 1984:
      assert f.length == 64 and _DRAIN_SKEW_DEFER < self.max_defer_cycles
      if cycle < item.first_cycle + _DRAIN_SKEW_DEFER:
        return None
      assert cycle == item.first_cycle + _DRAIN_SKEW_DEFER
    return super()._settle(item, cycle)


class _SkewedCuProgram(CuProgram):
  def launch(self, port: Any, store: Any, inputs: Any, budget: int) -> Any:
    group, prepared, cycle = super().launch(port, store, inputs, budget)
    assert not group.native_services.execution_outstanding()
    group.native_services = _LateCtx0B(group)
    group.native_services.begin_run()
    return group, prepared, cycle


def _compose_fused_dual(
  root_a: Path, root_b: Path, target: dict[str, Any]
) -> tuple[CuProgram, dict[int, CuProgram], dict[int, dict[str, Any]], dict[int, dict[str, Any]]]:
  """Compose ctx0=slot A (`root_a`) + ctx1=slot B (`root_b`) via compose_exec_releases."""
  rel_a = load_program_release(root_a / "release.yaml", root_a, config_path=N2_CONFIG)
  rel_b = load_program_release(root_b / "release.yaml", root_b, config_path=N2_CONFIG)
  sealed_a = sealed_program(root_a, "A", rel_a)
  sealed_b = sealed_program(root_b, "B", rel_b)
  assert sealed_a.artifact_hash == sealed_b.artifact_hash and rel_a.bindings == rel_b.bindings
  proj_a = project_exec(rel_a.packages["A"], target=target, program_epoch=0)
  proj_b = project_exec(rel_b.packages["B"], target=target, program_epoch=0)
  kern_a = rel_a.packages["A"].to_dict()["binding_manifest"]["kernels"][0]
  kern_b = rel_b.packages["B"].to_dict()["binding_manifest"]["kernels"][0]
  prog_a = parse_strict((root_a / "A/cu_progress.json").read_text(encoding="utf-8"))
  prog_b = parse_strict((root_b / "B/cu_progress.json").read_text(encoding="utf-8"))
  assert report_digest(prog_a) == kern_a["cu_progress"]["sha256"]
  assert report_digest(prog_b) == kern_b["cu_progress"]["sha256"]

  sources = {"A": rel_a, "B": rel_b}
  high = max(r.scenario["slots"][s]["hbm_iova"] + len(r.packages[s].text) for s, r in sources.items())
  by_ctx = {c: private_bindings(rel_a.bindings, high, (c,)) for c in (0, 1)}
  merged: dict[str, GlobalBinding] = {**by_ctx[0], **by_ctx[1]}
  composed = compose_exec_releases(sources, merged)

  source = build_schedule(sealed_a.source_ir, sealed_a.entry, kern_a, (0, 1), layout=(0, 1))
  hw, compiled, entry = compile_schedule(source, target, merged)
  dispatches = collect_dispatches(entry)
  assert tuple(r.context_id for _, _, r in dispatches) == (0, 1)
  programs: dict[int, CuProgram] = {}
  for ctx, (rel, slot, proj, sealed, disp) in enumerate(
    ((rel_a, "A", proj_a, sealed_a, dispatches[0]), (rel_b, "B", proj_b, sealed_b, dispatches[1]))
  ):
    (ref_role,) = sealed.entry.role_bindings.values()
    errs = verify_case_roles([disp], ref_role, [ctx])
    assert not errs, f"ctx{ctx}: {errs}"
    programs[ctx] = CuProgram(
      target, rel, slot, (proj,), hw, sealed, sealed.entry, tuple(launch_descriptors(ref_role)), by_ctx[ctx]
    )
  composite = _SkewedCuProgram(
    target,
    replace(composed, bindings=merged),
    "A",
    (proj_a, proj_b),
    hw,
    compiled,
    entry,
    tuple(d for _, _, r in dispatches for d in launch_descriptors(r)),
    merged,
    {0: "A", 1: "B"},
  )
  return composite, programs, {0: kern_a, 1: kern_b}, {0: prog_a, 1: prog_b}


def _run_fused_suite(package_root: Path, library: Path, out: Path, *, replay: bool) -> dict[str, Any]:
  target = yaml.safe_load(N2_CONFIG.read_bytes())
  verify_exec_receipt(library, target=target)
  root_full = package_root / "cu_rvv_overlap"
  root_short = package_root / "cu_rvv_overlap_short"
  cases_bank = _fused_oracle_cases()

  # Prepare programs for fused_single, fused_dual, and fused_drain_{base,hold}
  single_prog = compile_cu(root_full, "A", N2_CONFIG, target, 0, pins=(0,))
  dual_prog = compile_cu(root_full, "A", N2_CONFIG, target, 0, pins=(0, 1))
  (full_kern,) = single_prog.image.to_dict()["binding_manifest"]["kernels"]
  full_audit = parse_strict((root_full / "A/cu_progress.json").read_text(encoding="utf-8"))
  assert report_digest(full_audit) == full_kern["cu_progress"]["sha256"]

  drain_comp, drain_progs, drain_kerns, drain_audits = _compose_fused_dual(root_full, root_short, target)

  summary: dict[str, Any] = {}
  drain_base_report: dict[str, Any] | None = None

  specs: list[
    tuple[
      str,
      Any,
      dict[int, Any],
      dict[int, Any],
      dict[int, Any],
      dict[int, Any],
      dict[int, tuple[int, int]],
      bool,
    ]
  ] = [
    (
      "fused_single",
      single_prog,
      {0: single_prog},
      {0: full_kern},
      {0: full_audit},
      {0: cases_bank["c0_full"]},
      {0: (32, 32)},
      False,
    ),
    (
      "fused_dual",
      dual_prog,
      {0: dual_prog, 1: dual_prog},
      {0: full_kern, 1: full_kern},
      {0: full_audit, 1: full_audit},
      {0: cases_bank["c0_full"], 1: cases_bank["c1_full"]},
      {0: (32, 32), 1: (32, 32)},
      False,
    ),
    (
      "fused_drain_base",
      drain_comp,
      drain_progs,
      drain_kerns,
      drain_audits,
      {0: cases_bank["c0_full"], 1: cases_bank["c1_short"]},
      {0: (32, 32), 1: (16, 32)},
      False,
    ),
    (
      "fused_drain_hold",
      drain_comp,
      drain_progs,
      drain_kerns,
      drain_audits,
      {0: cases_bank["c0_full"], 1: cases_bank["c1_short"]},
      {0: (32, 32), 1: (16, 32)},
      True,
    ),
  ]

  for name, prog, progs_map, kerns_map, audits_map, cases_map, k_rows_map, is_hold in specs:
    dest = out / name
    inputs: dict[str, bytes] = {}
    for ctx, case in sorted(cases_map.items()):
      inputs.update(binding_inputs(prog, {ctx: case}, kerns_map[ctx]))
    inject: dict[str, Any] = {}
    if is_hold:
      assert drain_base_report is not None
      op0 = drain_base_report["per_context"]["0"]["first_c0_vtmv_op_seq"]
      op1 = drain_base_report["per_context"]["1"]["first_c0_vtmv_op_seq"]
      assert op0 != op1, "ctx0 and ctx1 must have distinct first-VTMV op_seq"
      inject = {"kind": "hold_drain", "ctx": 1, "action": 3, "operand": op1, "hold": 64}

    scenario = {
      "case": "at06_fused",
      "name": name,
      "instances": 2,
      "pins": sorted(cases_map),
      "k_rows": {str(c): list(k) for c, k in k_rows_map.items()},
      "inject": inject,
      "drain_skew_defer": _DRAIN_SKEW_DEFER if prog.slots_by_context else 0,
      "schedule_sha256": prog.program.source_hash,
      "oracle_source": file_sha256(ORACLE_DIR / "cu_scenarios.py"),
      "short_release_sha256": file_sha256(root_short / "release.yaml") if prog.slots_by_context else None,
    }
    identity = capture_inputs(library, N2_CONFIG, root_full, 0, inputs, scenario, CU_ORACLE)
    if not replay:
      run_kw = {"programs": progs_map} if prog.slots_by_context is not None else {}
      normal_svc = run_cu_native(
        prog, library, cases_map, identity, inputs, 100000, inject, False, dest / "normal", None, **run_kw
      )
      probe_tmp = dest / "_probe_tmp"
      with probe_env(probe_tmp):
        passive_svc = run_cu_native(
          prog,
          library,
          cases_map,
          identity,
          inputs,
          100000,
          inject,
          False,
          dest / "passive",
          dest / "normal",
          **run_kw,
        )
      probe_tmp.rename(dest / "passive/probe")
      assert normal_svc == passive_svc, f"{name}: passive probes perturbed service transcript"

    report = grade_fused_rvv(
      dest / "normal",
      dest / "passive",
      expected_cases=cases_map,
      programs=progs_map,
      kernels=kerns_map,
      progress=audits_map,
      expected_identity=identity,
      k_rows_by_ctx=k_rows_map,
      injection=inject or None,
      base_report=drain_base_report if is_hold else None,
    )
    report["evidence"] = evidence_digests(dest)
    if name == "fused_drain_base":
      drain_base_report = report
    encoded = json.dumps(report, sort_keys=True, indent=2) + "\n"
    rpath = dest / "at06_fused.json"
    if replay:
      assert encoded == rpath.read_text(encoding="utf-8"), f"{name}: fused AT-06 replay changed"
    else:
      rpath.write_text(encoded, encoding="utf-8")
    summary[name] = {
      "verdict": report["verdict"],
      "overlap_counts": {c: p["overlap_count"] for c, p in report["per_context"].items()},
      "falu_effective_elements": report["falu_effective_elements"],
      "output_effective_elements": report["output_effective_elements"],
      "service_window_edges": report["service_window_edges"],
      "falu_issue_edges": report["falu_issue_edges"],
      "observation_window_edges": report["observation_window_edges"],
      "falu_effective_elements_per_service_window_edge": report[
        "falu_effective_elements_per_service_window_edge"
      ],
      "dual_falu_issue_edges": report["dual_falu_issue_edges"],
      "drain_hold": (
        {
          "window": [report["drain_hold"]["first_edge"], report["drain_hold"]["last_edge"]],
          "peer_vfmax_in_hold": len(report["drain_hold"]["peer_vfmax_issue_edges_in_hold"]),
          "peer_rvv_retires_in_hold": report["drain_hold"]["peer_rvv_retirements_in_hold"],
        }
        if report["drain_hold"] is not None
        else None
      ),
    }
    print(name, "PASS", summary[name], flush=True)
  return summary


# ---------------------------------------------------------------------------
# Host unit tests (pure Python, no RTL, registered under `cn unit --suite w7`)
# ---------------------------------------------------------------------------
def _make_synthetic_pure_pair(tmp: Path, *, dual: bool = True) -> tuple[Path, Path, dict[str, Any]]:
  """Build a minimal valid synthetic pure-RVV normal/passive evidence pair for unit tests."""
  # Two tiny sealed ELFs: 1 vfadd.vv (e32), 1 vfncvtbf16.f.f.w, 1 vse16.v per Context.
  # Use real RVV encodings recognized by instruction_coverage.decode_form.
  vfadd_word = 0x02411357  # vfadd.vv v6, v4, v2 (vm=1)
  vfncvt_word = 0x4A6E9D57  # vfncvtbf16.f.f.w v26, v6 (vm=1)
  vse16_word = 0x02055D27  # vse16.v v26, (a0) (vm=1)
  elf_text = struct.pack("<3I", vfadd_word, vfncvt_word, vse16_word)
  text_base = 0x1000
  dtcm_origin = 0x10000
  out_offset = 2048

  c0_y = struct.pack("<5H", 0x3F80, 0x4000, 0x4040, 0x4080, 0x40A0)  # N=5 tail (10 B)
  c1_y = struct.pack("<5H", 0x40C0, 0x40E0, 0x4100, 0x4120, 0x4140)
  c0 = PureCase(
    name="add_tail",
    family="add",
    n=5,
    package_dir="rvv_add_tail",
    launch_slot="A",
    input_bytes={"X": b"\x01" * 10, "B": b"\x02" * 10},
    expected_output_bytes=c0_y,
    rvv_flags_delta=0x01,
    witness={"vfadd.vv": 1, "vfncvtbf16.f.f.w": 1, "vse16.v": 1},
    frame={"out_offset": out_offset},
  )
  c1 = PureCase(
    name="add_tail_c1",
    family="add",
    n=5,
    package_dir="rvv_add_tail",
    launch_slot="A",
    input_bytes={"X": b"\x03" * 10, "B": b"\x04" * 10},
    expected_output_bytes=c1_y,
    rvv_flags_delta=0x15,
    witness={"vfadd.vv": 1, "vfncvtbf16.f.f.w": 1, "vse16.v": 1},
    frame={"out_offset": out_offset},
  )
  cases = {0: c0, 1: c1} if dual else {0: c0}
  programs = dict.fromkeys(cases, (text_base, elf_text))
  freezes = {
    ctx: {"slot_geometry": {"dtcm_origin": dtcm_origin}, "frame": {"reservation_bytes_per_context": 8192}}
    for ctx in cases
  }
  admissions = [
    {"owner": {"tile_id": 0, "ctx_slot": ctx, "ctx_generation": 1}, "frame_generation": 1, "bindings": []}
    for ctx in cases
  ]
  identity = {"schema": PURE_IDENTITY_SCHEMA, "case": "synth"}

  def _ret_word_list(ctx: int, seq: int, pc: int, insn: int, fv: int, ff: int) -> list[int]:
    w = [0] * len(abi.CN_RETIRE_WORD_NAMES)
    idx = {n: i for i, n in enumerate(abi.CN_RETIRE_WORD_NAMES)}
    w[idx["ctx_slot"]] = ctx
    w[idx["ctx_generation"]] = 1
    w[idx["op_seq"]] = seq
    w[idx["pc"]] = pc
    w[idx["instruction"]] = insn
    w[idx["flags_valid"]] = fv
    w[idx["fflags"]] = ff
    return w

  ret_lines: list[str] = []
  edge = 10
  for ctx, case in cases.items():
    for seq, (pc, insn, fv, ff) in enumerate(
      (
        (text_base, vfadd_word, 1, case.rvv_flags_delta),
        (text_base + 4, vfncvt_word, 0, 0),
        (text_base + 8, vse16_word, 0, 0),
      )
    ):
      ret_lines.append(
        json.dumps(
          {"tile": 0, "edge_ordinal": edge, "lane": 0, "words": _ret_word_list(ctx, seq, pc, insn, fv, ff)}
        )
      )
      edge += 1
  ret_bytes = ("\n".join(ret_lines) + "\n").encode()

  outputs_hash = {
    f"ctx{ctx}_Y": hashlib.sha256(c.expected_output_bytes).hexdigest() for ctx, c in cases.items()
  }
  flags = [
    {"ctx_slot": ctx, "ctx_generation": 1, "vme": 0, "rvv": c.rvv_flags_delta} for ctx, c in cases.items()
  ]
  window = {
    "admissions": admissions,
    "first_edge": 1,
    "status": {"0": {"posedge_count": 30}},
    "group_end_cycle": 30,
    "flags": flags,
    "outputs": outputs_hash,
    "closed": True,
    "incomplete": None,
  }

  normal, passive = tmp / "normal", tmp / "passive"
  for mode, path, nonce in (("normal", normal, "n1"), ("passive", passive, "n2")):
    path.mkdir(parents=True)
    (path / "manifest.json").write_text(
      json.dumps(identity | {"mode": mode, "nonce": nonce, "admissions": admissions}, sort_keys=True) + "\n"
    )
    (path / "window.json").write_text(json.dumps(window, sort_keys=True) + "\n")
    (path / "retirements.jsonl").write_bytes(ret_bytes)
    for ctx, case in cases.items():
      (path / f"ctx{ctx}_Y.bin").write_bytes(case.expected_output_bytes)

  # Build full 30-edge rvv_service.jsonl + matching rvv_falu_uop.jsonl bound 1-to-1 to retirements.
  # Each Context has 1 vfadd.vv (N=5, e32 -> 2 uops: 0xFFFF=4 + 0x000F=1) and
  # 1 vfncvtbf16.f.f.w (N=5, e16 -> 1 uop: 0x03FF=5).
  probe = passive / "probe"
  probe.mkdir()
  uops_plan: list[dict[str, Any]] = []
  for ctx in sorted(cases):
    uops_plan.extend(
      (
        {
          "ctx_slot": ctx,
          "ctx_generation": 1,
          "op_seq": 0,
          "rob_entry": 0,
          "uop_idx": 0,
          "last_uop": 0,
          "uop_type": FALU_FMA,
          "active_byte_mask": 0xFFFF,
          "sew": 2,
        },
        {
          "ctx_slot": ctx,
          "ctx_generation": 1,
          "op_seq": 0,
          "rob_entry": 1,
          "uop_idx": 1,
          "last_uop": 1,
          "uop_type": FALU_FMA,
          "active_byte_mask": 0x000F,
          "sew": 2,
        },
        {
          "ctx_slot": ctx,
          "ctx_generation": 1,
          "op_seq": 1,
          "rob_entry": 2,
          "uop_idx": 0,
          "last_uop": 1,
          "uop_type": FALU_CVT,
          "active_byte_mask": 0x03FF,
          "sew": 1,
        },
      )
    )
  _write_synth_falu_streams(probe, uops_plan, dual_issue=True, total_edges=30)

  # Passive issue_raw.jsonl: exact 10 B (0x3FF) strobe at dtcm_origin + out_offset for each Context
  iss_lines = [json.dumps({"schema": "cn_probe_issue/v1", "tile": 0})]
  e_st = 15
  for ctx in cases:
    iss_lines.append(
      json.dumps(
        {
          "event": "rvv_frame_store",
          "edge": e_st,
          "ctx_slot": ctx,
          "ctx_generation": 1,
          "op_seq": 2,
          "subop_id": 0,
          "pc": text_base + 8,
          "addr": dtcm_origin + out_offset,
          "enables": 0x03FF,  # 10 bytes = 5 BF16 active lanes
          "bank": 0,
        }
      )
    )
    e_st += 1
  iss_lines.append(json.dumps({"event": "end", "complete": True, "records": len(iss_lines) + 1}))
  (probe / "issue_raw.jsonl").write_text("\n".join(iss_lines) + "\n")

  ctx_info = {
    "cases": cases,
    "programs": programs,
    "identity": identity,
    "freezes": freezes,
    "uops_plan": uops_plan,
  }
  return normal, passive, ctx_info


def _write_synth_falu_streams(
  probe: Path, uops_plan: list[dict[str, Any]], *, dual_issue: bool, total_edges: int = 30
) -> None:
  """Write full-span [1..total_edges] rvv_service.jsonl + 1-to-1 rvv_falu_uop.jsonl."""
  step = 2 if dual_issue else 1
  batches = [uops_plan[i : i + step] for i in range(0, len(uops_plan), step)]
  svc_lines = [json.dumps({"schema": "cn_probe_rvv_service/v1", "tile": 0, "dp_lanes": 2, "rs_lanes": 2})]
  uop_lines = [json.dumps({"schema": FALU_UOP_SCHEMA, "tile": 0, "rs_lanes": 2, "vlenb": 16})]
  uop_records = 0

  prev_batch: list[dict[str, Any]] = []
  for edge in range(1, total_edges + 1):
    cur_batch = batches[edge - 1] if edge - 1 < len(batches) else []
    o_mask = (1 << len(cur_batch)) - 1
    g_val = 0x1B
    for lane in range(len(cur_batch)):
      g_val |= 1 << (3 * lane + 2)
    t_list = [cur_batch[i]["uop_type"] if i < len(cur_batch) else 0 for i in range(2)]
    p_mask = o_mask
    q_mask = o_mask
    u_mask = 0
    a_mask = 0
    for unit, item in enumerate(prev_batch):
      u_mask |= 3 << (2 * unit)
      a_mask |= 1 << unit
      uop_lines.append(json.dumps({"event": "return", "edge": edge, "unit": unit, **item}))
      uop_records += 1
    for unit, item in enumerate(cur_batch):
      uop_lines.append(json.dumps({"event": "issue", "edge": edge, "unit": unit, **item}))
      uop_records += 1
    svc_lines.append(
      json.dumps(
        {
          "edge": edge,
          "o": o_mask,
          "g": g_val,
          "e": 0 if cur_batch else 1,
          "v": o_mask,
          "t": t_list,
          "r": [15, 15],
          "p": p_mask,
          "q": q_mask,
          "u": u_mask,
          "a": a_mask,
        }
      )
    )
    prev_batch = cur_batch

  assert not prev_batch, "total_edges too small to drain synthetic uops"
  svc_lines.append(json.dumps({"event": "end", "records": total_edges, "complete": True}))
  uop_lines.append(
    json.dumps(
      {"event": "end", "records": uop_records, "first_edge": 1, "last_edge": total_edges, "complete": True}
    )
  )
  (probe / "rvv_service.jsonl").write_text("\n".join(svc_lines) + "\n")
  (probe / "rvv_falu_uop.jsonl").write_text("\n".join(uop_lines) + "\n")


def test_pure_rvv_positive_and_negatives(tmp_path: Path) -> None:
  import pytest

  normal, passive, info = _make_synthetic_pure_pair(tmp_path / "ok", dual=True)
  rep = grade_pure_rvv(
    normal,
    passive,
    expected_cases=info["cases"],
    programs=info["programs"],
    expected_identity=info["identity"],
    slot_freezes=info["freezes"],
    require_dual_falu=True,
    require_distinct_dual=True,
  )
  assert rep["verdict"] == "PASS"
  assert rep["schema"] == "cn_at06_pure_report/v2"
  assert rep["threshold_evaluated"] is False and rep["perf_verdict"] == "facts_only"
  assert rep["output_effective_elements"] == 10  # 5 + 5 active tail lanes, NOT 16
  assert rep["falu_effective_elements"] == 20
  assert rep["service_window_edges"] == 4
  assert rep["falu_issue_edges"] == 3
  assert rep["observation_window_edges"] == 30
  assert rep["dual_falu_issue_edges"] == 3
  assert "effective_elements_per_active_falu_edge" not in rep

  # Negative 1: normal-vs-passive perturbation
  n1, p1, i1 = _make_synthetic_pure_pair(tmp_path / "perturb", dual=True)
  (p1 / "retirements.jsonl").write_bytes((p1 / "retirements.jsonl").read_bytes() + b"\n")
  with pytest.raises(CaptureError, match="perturbed"):
    grade_pure_rvv(
      n1,
      p1,
      expected_cases=i1["cases"],
      programs=i1["programs"],
      expected_identity=i1["identity"],
      slot_freezes=i1["freezes"],
    )

  # Negative 2: queue-only / single-FALU masquerade (full 30-edge stream, q never 0b11)
  n2, p2, i2 = _make_synthetic_pure_pair(tmp_path / "single_falu", dual=True)
  _write_synth_falu_streams(p2 / "probe", i2["uops_plan"], dual_issue=False, total_edges=30)
  with pytest.raises(CaptureError, match="dual-FALU parallelism absent"):
    grade_pure_rvv(
      n2,
      p2,
      expected_cases=i2["cases"],
      programs=i2["programs"],
      expected_identity=i2["identity"],
      slot_freezes=i2["freezes"],
      require_dual_falu=True,
    )

  # Negative 3: extra strobe byte in masked/tail lane (0xFFFF instead of 0x03FF)
  n3, p3, i3 = _make_synthetic_pure_pair(tmp_path / "tail_leak", dual=True)
  raw_iss = (p3 / "probe/issue_raw.jsonl").read_text().replace("1023", "65535", 1)
  (p3 / "probe/issue_raw.jsonl").write_text(raw_iss)
  with pytest.raises(CaptureError, match="Frame-store byte-enable"):
    grade_pure_rvv(
      n3,
      p3,
      expected_cases=i3["cases"],
      programs=i3["programs"],
      expected_identity=i3["identity"],
      slot_freezes=i3["freezes"],
    )

  # Negative 4: same-input serial masquerade (ctx1 identical to ctx0)
  n4, p4, i4 = _make_synthetic_pure_pair(tmp_path / "same_dual", dual=True)
  dup_cases = {0: i4["cases"][0], 1: i4["cases"][0]}
  with pytest.raises(CaptureError, match="distinct inputs"):
    grade_pure_rvv(
      n4,
      p4,
      expected_cases=dup_cases,
      programs=i4["programs"],
      expected_identity=i4["identity"],
      slot_freezes=i4["freezes"],
      require_distinct_dual=True,
    )

  # Negative 5: dropped rvv_service transfer (conservation violation)
  n5, p5, i5 = _make_synthetic_pure_pair(tmp_path / "drop_u", dual=True)
  bad_svc = (p5 / "probe/rvv_service.jsonl").read_text().replace('"u": 15', '"u": 3', 1)
  (p5 / "probe/rvv_service.jsonl").write_text(bad_svc)
  with pytest.raises(CaptureError, match=r"exceeds|unmatched|conservation|missing"):
    grade_pure_rvv(
      n5,
      p5,
      expected_cases=i5["cases"],
      programs=i5["programs"],
      expected_identity=i5["identity"],
      slot_freezes=i5["freezes"],
    )

  # Negative 6: foreign owner write in issue_raw.jsonl
  n6, p6, i6 = _make_synthetic_pure_pair(tmp_path / "foreign_st", dual=False)
  iss_f = (p6 / "probe/issue_raw.jsonl").read_text().replace('"ctx_slot": 0', '"ctx_slot": 1', 1)
  (p6 / "probe/issue_raw.jsonl").write_text(iss_f)
  with pytest.raises(CaptureError, match="Frame-store owners"):
    grade_pure_rvv(
      n6,
      p6,
      expected_cases=i6["cases"],
      programs=i6["programs"],
      expected_identity=i6["identity"],
      slot_freezes=i6["freezes"],
    )

  # Negative 7a (R2): valid-trailer truncated rvv_service.jsonl + rvv_falu_uop.jsonl (10 < 30)
  n7, p7, i7 = _make_synthetic_pure_pair(tmp_path / "trunc_svc", dual=True)
  _write_synth_falu_streams(p7 / "probe", i7["uops_plan"], dual_issue=True, total_edges=10)
  with pytest.raises(CaptureError, match=r"edge span \[1\.\.10\] != DUT \[1\.\.30\]"):
    grade_pure_rvv(
      n7,
      p7,
      expected_cases=i7["cases"],
      programs=i7["programs"],
      expected_identity=i7["identity"],
      slot_freezes=i7["freezes"],
    )

  # Negative 7b (R2): valid-trailer truncated rvv_service.jsonl alone (uop stream keeps last_edge=30)
  n7b, p7b, i7b = _make_synthetic_pure_pair(tmp_path / "trunc_svc_only", dual=True)
  svc_lines7b = (p7b / "probe/rvv_service.jsonl").read_text().splitlines()
  trunc7b = [
    svc_lines7b[0],
    *svc_lines7b[1:11],
    json.dumps({"event": "end", "records": 10, "complete": True}),
  ]
  (p7b / "probe/rvv_service.jsonl").write_text("\n".join(trunc7b) + "\n")
  with pytest.raises(CaptureError, match=r"does not cover DUT \[1\.\.30\]"):
    grade_pure_rvv(
      n7b,
      p7b,
      expected_cases=i7b["cases"],
      programs=i7b["programs"],
      expected_identity=i7b["identity"],
      slot_freezes=i7b["freezes"],
    )

  # Negative 8 (R2): full-length 30-edge conserved rvv_service.jsonl + wrong uop_type/op_seq binding
  n8, p8, i8 = _make_synthetic_pure_pair(tmp_path / "bad_uop_type", dual=True)
  bad_uops = [dict(u) for u in i8["uops_plan"]]
  bad_uops[0]["uop_type"] = FALU_CMP  # vfadd.vv (op_seq=0) cannot execute as FALU_CMP
  _write_synth_falu_streams(p8 / "probe", bad_uops, dual_issue=True, total_edges=30)
  with pytest.raises(CaptureError, match="!= expected"):
    grade_pure_rvv(
      n8,
      p8,
      expected_cases=i8["cases"],
      programs=i8["programs"],
      expected_identity=i8["identity"],
      slot_freezes=i8["freezes"],
    )

  # Negative 9 (R1): reassign ctx_slot on rvv_falu_uop.jsonl while keeping rvv_service.jsonl identical
  n9, p9, i9 = _make_synthetic_pure_pair(tmp_path / "swap_owner", dual=True)
  uop_path9 = p9 / "probe/rvv_falu_uop.jsonl"
  uop_lines9 = uop_path9.read_text().splitlines()
  uop_lines9b: list[str] = []
  for raw in uop_lines9:
    obj = json.loads(raw)
    if obj.get("event") in ("issue", "return") and obj["op_seq"] == 1 and obj["ctx_slot"] == 1:
      obj["ctx_slot"] = 0
      obj["rob_entry"] = 9  # distinct rob_entry so issue/return pair cleanly, then fail retired binding
    uop_lines9b.append(json.dumps(obj))
  uop_path9.write_text("\n".join(uop_lines9b) + "\n")
  with pytest.raises(CaptureError, match=r"zero FALU uop records|non-contiguous|last_uop"):
    grade_pure_rvv(
      n9,
      p9,
      expected_cases=i9["cases"],
      programs=i9["programs"],
      expected_identity=i9["identity"],
      slot_freezes=i9["freezes"],
    )


def test_fused_overlap_and_hold_helper_invariants() -> None:
  """Exact same-DUT-edge overlap and FALU type nibble decoding reject adjacent/empty proxies."""
  import pytest

  from hardware.coral_nexus.verification.checkers.rvv_at06_check import (
    _enforce_governance,
    _issued_falu_types,
  )

  row_vfmax = {"p": 0b11, "q": 0b11, "t": [FALU_CMP, FALU_CVT]}
  assert _issued_falu_types(row_vfmax, 2) == [FALU_CMP, FALU_CVT]
  row_none = {"p": 0b00, "q": 0b00, "t": [FALU_CMP, FALU_CVT]}
  assert _issued_falu_types(row_none, 2) == []

  # Adjacent edges (edge 100 vs edge 101) MUST yield empty intersection
  falu_edges = {100}
  vme_edges_adj = {101}
  assert not (falu_edges & vme_edges_adj)
  assert (falu_edges & {100, 101}) == {100}

  # Governance refusals also cover fused checks
  with pytest.raises(CaptureError, match="unauthorized rvv_service_variant"):
    _enforce_governance(rvv_service_variant="d_variant", threshold_evaluated=False, design_only=False)
  with pytest.raises(CaptureError, match="CU_DESIGN_AS_MEASURED"):
    _enforce_governance(rvv_service_variant="original", threshold_evaluated=False, design_only=True)
  with pytest.raises(CaptureError, match="CU_THRESHOLD_INVENTED"):
    _enforce_governance(rvv_service_variant="original", threshold_evaluated=True, design_only=False)


def test_governance_refusals(tmp_path: Path) -> None:
  import pytest

  normal, passive, info = _make_synthetic_pure_pair(tmp_path / "gov", dual=False)
  with pytest.raises(CaptureError, match="unauthorized rvv_service_variant"):
    grade_pure_rvv(
      normal,
      passive,
      expected_cases=info["cases"],
      programs=info["programs"],
      expected_identity=info["identity"],
      slot_freezes=info["freezes"],
      rvv_service_variant="cu_c2_n3_rvv",
    )
  with pytest.raises(CaptureError, match="CU_DESIGN_AS_MEASURED"):
    grade_pure_rvv(
      normal,
      passive,
      expected_cases=info["cases"],
      programs=info["programs"],
      expected_identity=info["identity"],
      slot_freezes=info["freezes"],
      design_only=True,
    )
  with pytest.raises(CaptureError, match="CU_THRESHOLD_INVENTED"):
    grade_pure_rvv(
      normal,
      passive,
      expected_cases=info["cases"],
      programs=info["programs"],
      expected_identity=info["identity"],
      slot_freezes=info["freezes"],
      threshold_evaluated=True,
    )


def test_oracle_builders_distinct_and_reproducible() -> None:
  pure = _load_pure_oracle_cases()
  assert pure["stream_c0"].rvv_flags_delta == 0x01
  assert pure["stream_c1"].rvv_flags_delta == 0x15
  assert pure["packing_tail_b"].rvv_flags_delta == 0x00
  assert pure["packing_tail_b"].n == 5 and len(pure["packing_tail_b"].expected_output_bytes) == 20
  fused = _fused_oracle_cases()
  assert fused["c0_full"].chain_pairs == (8192, 8064)
  assert fused["c1_short"].chain_pairs == (4096, 8064)
  assert fused["c0_full"].outputs["Y"] != fused["c1_full"].outputs["Y"]
  assert fused["c1_full"].outputs["Y"] != fused["c1_short"].outputs["Y"]


def main() -> None:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--mode", choices=("pure", "fused"), required=True)
  parser.add_argument("--packages", type=Path, required=True)
  parser.add_argument("--library", type=Path, required=True)
  parser.add_argument("--out", type=Path, required=True)
  parser.add_argument("--replay", action="store_true")
  args = parser.parse_args()
  if not __debug__:
    parser.error("assertions required")
  if args.mode == "pure":
    _run_pure_suite(args.packages, args.library, args.out, replay=args.replay)
  else:
    _run_fused_suite(args.packages, args.library, args.out, replay=args.replay)


if __name__ == "__main__":
  main()
