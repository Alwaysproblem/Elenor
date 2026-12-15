"""Five oneTile workload controls. See cu_validation_cases.py workloads --help for frozen-input replay."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any
from uuid import uuid4

import yaml

from hardware.coral_nexus.scripts.lib.cu_validation_cases import WORKLOAD_SUITES
from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError, fail
from hardware.coral_nexus.verification.checkers.cu_regrade import same_json
from hardware.coral_nexus.verification.checkers.cu_workload_boundary import WorkloadPort
from hardware.coral_nexus.verification.checkers.cu_workload_plan import workload_rows
from hardware.coral_nexus.verification.checkers.cu_workload_run import capture_pair, inventory, prepare_row
from hardware.coral_nexus.verification.checkers.cu_workload_schedule import (
  WaveSpec,
  _build_multiwave_mlir,
  _build_wave_hbm_bindings,
)
from hardware.coral_nexus.verification.checkers.cu_workloads_check import (
  WorkloadCase,
  _inflight_spans,
  _load_json_strict,
  dense_steady_pair_cases,
  dual_contention_cases,
  enforce_facts_only,
  fused3_full_case,
  grade_rvv_steady_4k,
  grade_suite,
  grade_workload,
  rvv_relu_256_oracle,
  rvv_steady_4k_case,
  verify_wave_flags,
)
from hardware.coral_nexus.verification.checkers.rvv_at06_check import PURE_IDENTITY_SCHEMA
from hardware.coral_nexus.verification.checkers.rvv_widen_check import widened_add
from hardware.coral_nexus.verification.contracts.cu_perf_observation_v1 import ObservationError
from pipeline_validator.compiled_program import parse_compiled_program
from pipeline_validator.compiler import compile_program
from pipeline_validator.config import HardwareConfig, SimConfig
from pipeline_validator.cosim import abi
from pipeline_validator.cosim.cu_capture import admission_record, file_sha256
from pipeline_validator.cosim.cu_exec_abi import CuExecError, verify_exec_receipt
from pipeline_validator.cosim.native_vme_dual import collect_dispatches
from pipeline_validator.cosim.program_prepare import load_program_release, prepare_program_release
from pipeline_validator.cosim.run import (
  REPO_ROOT,
  CosimInputError,
  _write_json,
  drive_group,
  trusted_setup_for,
)
from pipeline_validator.cosim.w3_trace_capture import probe_env
from pipeline_validator.execution_ir import ExecTileGroupTask, launch_descriptors
from pipeline_validator.loader import load_program
from pipeline_validator.memory.byte_store import ByteStore
from pipeline_validator.package import PackageError, parse_strict
from pipeline_validator.package.binding_ir import canonical
from pipeline_validator.tile_group import TileGroup
from pipeline_validator.workload_ir import parse_workload_ir

H = REPO_ROOT / "hardware/coral_nexus"
CONFIGS: dict[str, Path] = {
  "cs1_c2": H / "configs/cs1_c2.yaml",
  "cu_c2_n1": H / "configs/cu_c2_n1.yaml",
  "cu_c2_n2": H / "configs/cu_c2_n2.yaml",
  "cu_c2_n3": H / "configs/cu_c2_n3.yaml",
}


def _run_rvv_steady_4k(
  *,
  case_label: str,
  contexts: tuple[int, ...],
  pkg_dir: Path,
  library: Path,
  out: Path,
  replay: bool,
  budget: int = 300000,
  passive_nonce: str | None = None,
  integer_widen: bool = False,
) -> dict[str, Any]:
  """Run paired normal/passive `rvv_fadd_4096` on `cu_c2_n3` + T011 Phase A attribution."""
  n3_target = yaml.safe_load(CONFIGS["cu_c2_n3"].read_bytes())
  verify_exec_receipt(library, target=n3_target)
  build_meta = parse_strict((library.parent / "build_meta.json").read_text(encoding="utf-8"))
  rel = load_program_release(pkg_dir / "release.yaml", pkg_dir, config_path=CONFIGS["cs1_c2"])
  slot_freeze = parse_strict((pkg_dir / "slot_freeze.json").read_text(encoding="utf-8"))
  img = rel.packages["A"]
  (kernel,) = img.to_dict()["binding_manifest"]["kernels"]
  sealed = parse_compiled_program((pkg_dir / "A/compiled_program.json").read_text(encoding="utf-8"))
  assert isinstance(sealed.entry, ExecTileGroupTask)

  cases = {ctx: rvv_steady_4k_case(ctx) for ctx in contexts}
  if integer_widen:
    cases = {ctx: widened_add(case) for ctx, case in cases.items()}
  waves = [
    WaveSpec(
      wave_id=f"ctx{ctx}",
      ctx=ctx,
      slot="A",
      case=WorkloadCase(
        name=cases[ctx].name,
        inputs=cases[ctx].input_bytes,
        outputs={"Y": cases[ctx].expected_output_bytes},
        vme_flags=0,
        rvv_flags=cases[ctx].rvv_flags_delta,
        useful_macs=0,
        blocks=1,
      ),
    )
    for ctx in contexts
  ]
  source, wave_out_globals = _build_multiwave_mlir(
    waves, {"A": (sealed.source_ir, sealed.entry, kernel)}, context_name=f"rvv4k_{case_label}"
  )
  hbm_bindings, seed_inputs = _build_wave_hbm_bindings(
    waves, {"A": rel}, {"A": (sealed.source_ir, sealed.entry, kernel)}
  )
  hw = HardwareConfig().with_overrides(num_tiles=1)
  sim = SimConfig(fidelity="full_memory", context_count=2)
  program = compile_program(parse_workload_ir(source), hw, sim, binding_assumptions=hbm_bindings)
  entry = load_program(program, hw, sim, actual_bindings=hbm_bindings).compiled.entry
  assert isinstance(entry, ExecTileGroupTask)

  identity = {
    "schema": PURE_IDENTITY_SCHEMA,
    "case": case_label,
    "target": "cu_c2_n3",
    "library_sha256": build_meta["library_sha256"],
    "package_hash": img.package_hash,
    "schedule_sha256": program.source_hash,
    "contexts": list(contexts),
    "inputs_sha256": {k: hashlib.sha256(v).hexdigest() for k, v in sorted(seed_inputs.items())},
  }

  def _one_pass(dest: Path, *, passive: bool) -> None:
    dest.mkdir(parents=True)
    cm = probe_env(dest / "probe") if passive else contextlib.nullcontext()
    with cm:
      port = WorkloadPort(library, dest, setups=(trusted_setup_for(img),))
      store = ByteStore()
      try:
        first = int(port.abi.status().posedge_count) + 1
        group = TileGroup(
          hw, context_count=2, backend_kind="rtl", byte_store=store, boundary_ports={0: port}
        )
        cycle = 0
        while not group.profile_controller.initialized:
          group.profile_controller.step(cycle)
          cycle += 1
        group.begin_launch(program, hbm_bindings)
        prepared = prepare_program_release(rel, hbm=group.hbm)
        identities = prepared.attach(group.program_table, 0)
        dispatches = collect_dispatches(entry)
        for (_ord, _req, role), _w in zip(dispatches, waves, strict=True):
          group.admission.register_launch(
            entry.binding_id,
            role_id=role.role_id,
            identity=identities["A"],
            descriptors=tuple(launch_descriptors(role)),
          )
        for name, blob in seed_inputs.items():
          store.seed_hbm(hbm_bindings[name].base_iova, blob)
        store.validate_seed_coverage()
        group.load_task(entry, input_bindings=hbm_bindings)

        admissions: dict[tuple[int, int], dict[str, Any]] = {}

        def observe(_c: int, machine: Any) -> None:
          for ticket in machine.admission.tickets.values():
            key = (ticket.ctx_slot, ticket.ctx_generation)
            if ticket.accepted and key not in admissions and ticket.arena_alloc_gen is not None:
              admissions[key] = admission_record(ticket)

        window = drive_group(group, {0: port}, cycle, budget, after_step=observe)
        if window.incomplete is not None:
          raise CaptureError("INCOMPLETE", f"rvv_steady/{case_label}: {window.incomplete}")
        by_owner_flags: dict[tuple[int, int], int] = dict.fromkeys(admissions, 0)
        for _e, rec in window.retirements:
          key = (rec.field("ctx_slot"), rec.field("ctx_generation"))
          if rec.field("flags_valid"):
            by_owner_flags[key] |= rec.field("fflags") & 0x1F
        flags_out = [
          {"ctx_slot": c, "ctx_generation": g, "vme": 0, "rvv": rvv_f}
          for (c, g), rvv_f in sorted(by_owner_flags.items())
        ]
        outputs_raw = {}
        for ctx in contexts:
          gname, _ = wave_out_globals[f"ctx{ctx}"]
          b = hbm_bindings[gname]
          outputs_raw[f"ctx{ctx}_Y"] = store.read_hbm(b.base_iova, b.size_bytes)

        manifest = identity | {
          "mode": "passive" if passive else "normal",
          "nonce": passive_nonce if passive and passive_nonce is not None else uuid4().hex,
          "admissions": list(admissions.values()),
        }
        _write_json(dest / "manifest.json", manifest)
        for label, blob in outputs_raw.items():
          (dest / f"{label}.bin").write_bytes(blob)
        (dest / "retirements.jsonl").write_bytes(window.retire_bytes())
        _write_json(
          dest / "window.json",
          {
            "admissions": list(admissions.values()),
            "first_edge": first,
            "status": window.status,
            "group_end_cycle": window.end_cycle,
            "flags": flags_out,
            "outputs": {k: hashlib.sha256(v).hexdigest() for k, v in outputs_raw.items()},
            "closed": window.credit_closed
            and window.seq_closed
            and window.staged_clear
            and not window.unclosed,
            "incomplete": window.incomplete,
          },
        )
        _write_json(
          dest / "services.json",
          {
            "retirements": len(window.retirements),
            "cycles": window.end_cycle,
            "task_window": port.task_window(),
          },
        )
      finally:
        port.close()

  if not replay:
    _one_pass(out / "normal", passive=False)
    _one_pass(out / "passive", passive=True)
  if passive_nonce is not None:
    manifest = parse_strict((out / "passive/manifest.json").read_text(encoding="utf-8"))
    if manifest.get("nonce") != passive_nonce:
      raise CaptureError("input_error", f"{case_label}: passive nonce differs from invocation")

  text_base = int(img.view["image"]["link_layout"]["text_base"])
  rep = grade_rvv_steady_4k(
    out / "normal",
    out / "passive",
    expected_cases=cases,
    programs=dict.fromkeys(contexts, (text_base, img.text)),
    expected_identity=identity,
    slot_freezes=dict.fromkeys(contexts, slot_freeze),
    target_name="cu_c2_n3",
    require_distinct_dual=(len(contexts) == 2),
  )
  if not replay:
    _write_json(out / "report.json", rep)
  else:
    if parse_strict((out / "report.json").read_text(encoding="utf-8")) != rep:
      fail(f"rvv_steady/{case_label}: replay differs from published report.json")
  return rep


def _publish(path: Path, value: dict, replay: bool) -> str:
  if replay:
    if not same_json(_load_json_strict(path), value):
      fail(f"{path.name} differs from independently recomputed evidence")
  else:
    _write_json(path, value)
  return file_sha256(path)


def evaluate_workloads(args: argparse.Namespace) -> int:
  """Explicitly non-candidate collection. Authenticate inputs and reconstruct every selected row."""
  if args.suite == "ablation":
    from hardware.coral_nexus.verification.checkers.cu_ablation_check import (
      ablation_rows,
      check_programs,
      grade_ablation_cell,
      grade_ablation_suite,
    )

    plans = {"ablation": ablation_rows(args.temperature)}
  else:
    suites = WORKLOAD_SUITES if args.suite == "all" else (args.suite,)
    plans = {s: workload_rows(s, args.temperature) for s in suites}
  rows = tuple(row for plan in plans.values() for row in plan)
  inputs = inventory(args.builds, args.packages, rows)
  pin = hashlib.sha256(canonical(inputs)).hexdigest()
  if not args.describe and args.inputs_sha256 != pin:
    raise CaptureError("input_error", "workload build or release differs from the external input lock")
  if args.describe:
    if args.replay or args.out is not None:
      raise CaptureError("input_error", "input inspection cannot capture or replay")
    batch = uuid4().hex
  else:
    if args.out is None:
      raise CaptureError("input_error", "capture or replay needs --out")
    out = args.out
    if args.replay:
      batch = _load_json_strict(args.out / "workloads.json")["batch"]
      if not isinstance(batch, str) or not re.fullmatch("[0-9a-f]{32}", batch):
        raise CaptureError("input_error", "invalid workload batch identity")
    else:
      if args.out.exists() and (not args.out.is_dir() or any(args.out.iterdir())):
        raise CaptureError("input_error", "collection requires an empty destination")
      batch = uuid4().hex
  # Reopen and recompile the full selected population before the first DUT session.
  ready = {
    (suite, row.name): prepare_row(row, args.builds, args.packages, inputs, batch)
    for suite, plan in plans.items()
    for row in plan
  }
  if args.suite == "ablation":
    check_programs({row.name: ready["ablation", row.name] for row in rows})
  if args.describe:
    print(
      json.dumps(
        {"inputs": inputs, "inputs_sha256": pin, "row_counts": {s: len(p) for s, p in plans.items()}},
        indent=2,
        sort_keys=True,
      )
    )
    return 0
  session = {
    "schema": "cn_cu_workloads/v2",
    "purpose": "functional_diagnostic",
    "batch": batch,
    "temperature": args.temperature,
    "inputs": inputs,
    "inputs_sha256": pin,
    "workloads": {s: [r.name for r in plan] for s, plan in plans.items()},
  }
  if not args.replay:
    out.mkdir(parents=True, exist_ok=True)
  _publish(out / "workloads.json", session, args.replay)
  summaries = {}
  for suite, plan in plans.items():
    reports = {}
    for row in plan:
      dest = out / suite / row.name
      prepared = ready[suite, row.name]
      print(f"{suite}/{row.name} {row.temperature}", file=sys.stderr, flush=True)
      if not args.replay:
        capture_pair(prepared, dest)
      result = (
        grade_ablation_cell(prepared, dest) if suite == "ablation" else grade_workload(prepared, dest)
      )
      result["evidence_sha256"] = {
        p.relative_to(dest).as_posix(): file_sha256(p)
        for mode in ("normal", "passive")
        for p in sorted((dest / mode).rglob("*"))
        if p.is_file()
      }
      _publish(dest / "report.json", result, args.replay)
      reports[row.name] = result
    summary = grade_ablation_suite(plan, reports) if suite == "ablation" else grade_suite(plan, reports)
    summary["reports_sha256"] = {name: file_sha256(out / suite / name / "report.json") for name in reports}
    summaries[suite] = _publish(out / suite / "summary.json", summary, args.replay)
  receipt = {
    "schema": "cn_cu_workloads_summary/v2",
    "batch": batch,
    "session_sha256": file_sha256(out / "workloads.json"),
    "suites": summaries,
    "functional": "PASS",
    "perf_verdict": "facts_only",
    "threshold_evaluated": False,
    "e3": "NOT_EVALUATED",
  }
  digest = _publish(out / "workloads_summary.json", receipt, args.replay)
  print(json.dumps({**receipt, "sha256": digest}, sort_keys=True))
  return 0


def workloads_main(args: argparse.Namespace) -> int:
  try:
    return evaluate_workloads(args)
  except CaptureError as exc:
    print(exc, file=sys.stderr)
    return {"FAIL": 1, "INCOMPLETE": 2, "input_error": 3}[exc.verdict]
  except (CosimInputError, CuExecError, PackageError, ObservationError, ValueError) as exc:
    print(f"input_error: {exc}", file=sys.stderr)
    return 3
  except abi.CnAbiError as exc:
    print(exc, file=sys.stderr)
    return 1 if exc.code == "DUT_FATAL" else 3
  except (OSError, KeyError, IndexError, TypeError) as exc:
    print(f"INCOMPLETE: missing or malformed workload evidence: {exc}", file=sys.stderr)
    return 2


def main(argv: list[str] | None = None) -> int:
  from hardware.coral_nexus.scripts.lib import cu_validation_cases

  return cu_validation_cases.main(["workloads", *(sys.argv[1:] if argv is None else argv)])


def test_v2_nonfused_and_short_controls_have_no_oracle_operand_or_substitution() -> None:
  for temp in ("cold", "warm"):
    a, b, c = workload_rows("fused", temp)
    assert len(a.measured) == 6 and len(b.measured) == len(c.measured) == 1
    assert not any(w.case.inputs for w in a.waves if w.input_from is not None)
    assert [w.input_from for w in a.measured[3:]] == [w.wave_id for w in a.measured[:3]]
    assert (
      b.measured[0].case.outputs["Y"]
      == c.measured[0].case.outputs["Y"]
      == b"".join(w.case.outputs["Y"] for w in a.measured[3:])
    )
    for row in workload_rows("short_tail", temp):
      assert sum(w.case.useful_macs for w in row.measured) == (660 if row.name.endswith("single") else 1320)
      assert all(
        tuple(map(len, w.case.inputs.values())) == (120, 110) and len(w.case.outputs["Y"]) == 264
        for w in row.waves
      )
      assert len(row.waves) - len(row.measured) == int(temp == "warm")


def test_v2_dense_controls_change_fetch_order_not_role_or_data_assignment() -> None:
  rows = {r.name: r for r in workload_rows("dense_steady", "warm")}
  for variant in ("B", "pool_control", "C"):
    g = rows[f"{variant}_dual_grouped"]
    s = rows[f"{variant}_dual_interleaved"]
    assert g.waves == s.waves and g.programs == s.programs
    assert g.prefetch != s.prefetch and set(g.prefetch) == set(s.prefetch) == {w.wave_id for w in g.waves}
    assert [w.ctx for w in g.measured] == [0, 1] * 4
    assert {w.slot for w in g.waves if w.warmup} == {w.slot for w in g.measured}
    assert [w.case for w in g.measured] == [w.case for w in rows["B_serial"].measured]
  assert set(rows["C_dual_grouped"].measured[2].dependencies) == {"p0", "p1"}
  assert set(rows["C_dual_grouped"].measured[3].dependencies) == {"p0", "p1"}


def test_v2_4k_output_units_and_dual_contention_baselines_are_disjoint() -> None:
  for row in workload_rows("rvv_steady", "warm"):
    assert all(len(w.case.outputs["Y"]) == 8192 for w in row.measured)
    assert len(row.measured) == (1 if row.name == "C_single" else 2)
  rows = {r.name: r for r in workload_rows("dual_contention", "cold")}
  for v in ("A", "B", "pool_control", "C"):
    solo0, solo1, dual = (rows[f"{v}_{mode}"] for mode in ("ctx0", "ctx1", "dual"))
    assert solo0.waves + solo1.waves == dual.waves
    assert dual.waves[0].case.outputs["Y"] != dual.waves[1].case.outputs["Y"]


# ---- Host unit tests (independent C047/C049 oracles + governance refusals) ----
def test_inflight_windows_only_include_observed_uop_lifetimes() -> None:
  # Out of order, overlapping owners, adjacent spans, and a one-edge hole.
  # The gap is neither a FALU interval nor evidence of scalar work.
  pairs = [
    {"issue_edge": start, "return_edge": end, "ctx_slot": ctx}
    for start, end, ctx in ((15, 16, 1), (2, 9, 0), (3, 6, 1), (10, 13, 0), (2, 4, 0))
  ]
  assert _inflight_spans(pairs) == [(2, 13), (15, 16)]


def test_workloads_governance_refuses_threshold_design_and_enhanced() -> None:
  import pytest

  with pytest.raises(CaptureError, match="CU_THRESHOLD_INVENTED"):
    enforce_facts_only(threshold_evaluated=True)
  with pytest.raises(CaptureError, match="CU_DESIGN_AS_MEASURED"):
    enforce_facts_only(design_only=True)
  with pytest.raises(CaptureError, match="unauthorized rvv_service_variant"):
    enforce_facts_only(rvv_service_variant="enhanced")


def test_workloads_independent_oracles_distinct_and_consistent() -> None:
  dense = dense_steady_pair_cases()
  assert len(dense) == 8
  assert sum(c.useful_macs for c in dense) == 1_048_576
  assert len({blk for c in dense for blk in c.per_block_y}) == 16

  fused = fused3_full_case()
  assert fused.useful_macs == 24_576
  assert len(fused.outputs["Y"]) == 1536
  for b in range(3):
    y_b, _rf = rvv_relu_256_oracle(fused.per_block_c[b])
    assert y_b == fused.per_block_y[b]

  dual = dual_contention_cases()
  assert dual[0].vme_flags == 0 and dual[0].rvv_flags == 1
  assert dual[1].vme_flags == 0 and dual[1].rvv_flags == 0
  assert dual[0].outputs["Y"] != dual[1].outputs["Y"]

  r0, r1 = rvv_steady_4k_case(0), rvv_steady_4k_case(1)
  assert r0.n == 4096 and r1.n == 4096
  assert r0.rvv_flags_delta == 0x01 and r1.rvv_flags_delta == 0x05
  assert r0.expected_output_bytes != r1.expected_output_bytes


def test_wave_flags_require_each_engine_and_raw_architectural_result(tmp_path: Path) -> None:
  import pytest

  # Two generations of ctx0 and a concurrent ctx1. Dispatch order differs
  # from the admission order, and zero is legal only if expected.
  owners = [{"ctx_slot": c, "ctx_generation": g} for c, g in ((0, 0), (0, 1), (1, 0), (1, 1))]
  names = ("cold", "warm", "peer", "mixed")
  deltas = [(0, 0), (0, 1), (4, 0), (16, 1)]
  expected = {
    name: {"ctx_slot": owner["ctx_slot"], "dispatch_ordinal": i, "vme": vme, "rvv": rvv}
    for i, (name, owner, (vme, rvv)) in enumerate(zip(names, owners, deltas, strict=True))
  }
  admissions = []
  snapshots = []
  arch = []
  waves = []
  rows: list[dict[str, Any]] = []
  for idx, (owner, name, (vme, rvv)) in enumerate(zip(owners, names, deltas, strict=True)):
    task = dict.fromkeys(("context_handle", "task_id", "launch_generation", "root_launch_generation"), 0)
    task["dispatch_ordinal"] = idx
    admissions.append({"owner": {**owner, "tile_id": 0, "task_key": task}})
    waves.append({**owner, "wave_id": name})
    snapshots.append({**owner, "vme": vme, "rvv": rvv})
    arch.append({**owner, "rvv": vme | rvv})
    for seq, flags in enumerate((vme, rvv)):
      fields = {**owner, "op_seq": seq, "flags_valid": int(bool(flags)), "fflags": flags}
      words = [fields.get(key, 0) for key in abi.CN_RETIRE_WORD_NAMES]
      rows.append({"words": words, "edge_ordinal": len(rows) + 1, "lane": 0, "tile": 0})
  window: dict[str, Any] = {
    "admissions": admissions,
    "flags": snapshots,
    "first_edge": 1,
    "status": {"0": {"posedge_count": len(rows), "retire_records": len(rows)}},
  }
  services: dict[str, Any] = {
    "wave_windows": [waves[i] for i in (0, 2, 1, 3)],
    "arch_retire_rvv_flags": arch,
    "retirements": len(rows),
  }
  raw = tmp_path / "retirements.jsonl"
  original = "".join(json.dumps(row) + "\n" for row in rows)
  raw.write_text(original)

  def grade() -> None:
    verify_wave_flags(
      label="run", expected_by_wave=expected, run_dir=tmp_path, window=window, services=services
    )

  grade()
  # OR alone cannot distinguish a crossed VME/RVV pair. There must also
  # be no zero-value exception for either side on a reused Context.
  for idx, bad in ((0, (0, 1)), (1, (0, 0)), (2, (0, 0)), (3, (0, 1)), (3, (16, 0)), (3, (1, 16))):
    window["flags"] = [*snapshots]
    window["flags"][idx] = {**owners[idx], "vme": bad[0], "rvv": bad[1]}
    with pytest.raises(CaptureError, match=rf"FAIL: .*{names[idx]}.*snapshot"):
      grade()
  window["flags"] = snapshots
  services["arch_retire_rvv_flags"] = [*arch, arch[-1]]
  with pytest.raises(CaptureError, match="FAIL"):
    grade()
  services["arch_retire_rvv_flags"] = arch
  window["flags"] = [*snapshots, snapshots[1]]
  with pytest.raises(CaptureError, match="FAIL"):
    grade()
  window["flags"] = snapshots
  services["wave_windows"] = [waves[0], {**waves[1], "wave_id": "cold"}, *waves[2:]]
  with pytest.raises(CaptureError, match="FAIL"):
    grade()
  services["wave_windows"] = waves
  services["arch_retire_rvv_flags"] = [*arch[:-1], {**arch[-1], "rvv": 0}]
  with pytest.raises(CaptureError, match="architectural"):
    grade()
  services["arch_retire_rvv_flags"] = arch
  for changed in ({"ctx_generation": 7}, {"ctx_slot": 0}, {"rvv": True}):
    window["flags"] = [*snapshots[:-1], {**snapshots[-1], **changed}]
    with pytest.raises(CaptureError, match="INCOMPLETE" if "rvv" in changed else "FAIL"):
      grade()
  window["flags"] = snapshots
  # The producer's summary is intact; only the real retirement differs.
  prefix, last_row = original.rstrip().rsplit("\n", 1)
  forged = json.loads(last_row)
  forged["words"][abi.CN_RETIRE_WORD_NAMES.index("fflags")] = 0
  raw.write_text(f"{prefix}\n{json.dumps(forged)}\n")
  with pytest.raises(CaptureError, match="FAIL"):
    grade()
  raw.write_text(original[:-2])
  with pytest.raises(CaptureError, match="INCOMPLETE"):
    grade()
  raw.unlink()
  with pytest.raises(CaptureError, match="INCOMPLETE"):
    grade()


if __name__ == "__main__":
  raise SystemExit(main())
