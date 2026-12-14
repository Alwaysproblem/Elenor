"""CU multi schedules: real compiler/Loader, private windows and owner-qualified closure."""

from __future__ import annotations

import hashlib
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_regrade import (
  CuExpected,
  check_pipeline_replay,
  check_retries,
  compare_quad,
  grade_results,
  quad_hold,
  retirement_identity,
)
from pipeline_validator.compiler import compile_program
from pipeline_validator.config import HardwareConfig, SimConfig
from pipeline_validator.cosim.abi import CN_RETIRE_WORD_NAMES, NativeRetirement, VmeTaskResult
from pipeline_validator.cosim.cu_abi import CuSetupIdentity
from pipeline_validator.cosim.cu_execution import compile_cu
from pipeline_validator.cosim.cu_launch import stimuli
from pipeline_validator.cosim.cu_plan import (
  QUAD_DRAIN_HOLD,
  check_bindings,
  resolve_inputs_plan,
  resolve_plan,
)
from pipeline_validator.cosim.cu_schedule import build_schedule, private_bindings
from pipeline_validator.cosim.cu_tasks import (
  _scheduled_chains,
  check_task_events,
  output_bindings,
  task_flags,
  validate_inputs,
)
from pipeline_validator.cosim.native_vme_dual import collect_dispatches, verify_case_roles
from pipeline_validator.cosim.run import REPO_ROOT, CosimInputError
from pipeline_validator.cosim.tile_port import TaskKey
from pipeline_validator.execution_ir import ExecGroupActionOp, ExecTileGroupTask, GlobalBinding
from pipeline_validator.loader import load_program
from pipeline_validator.workload_ir import parse_workload_ir

H = REPO_ROOT / "hardware/coral_nexus"


@pytest.mark.parametrize(
  ("case", "contexts"),
  [
    ("cu_pair_task", (0,)),
    ("cu_pair_task", (1,)),
    ("cu_pair_task", (0, 1)),
    ("cu_dual_chain", (0,)),
    ("cu_dual_chain", (0, 1)),
    ("cu_dual_chain", (1, 0)),
    ("cu_pipeline3", (0,)),
  ],
)
def test_each_dispatch_keeps_its_sealed_role_and_own_endpoints(case, contexts):
  template = compile_program(
    parse_workload_ir((H / f"kernels/library/cu/{case}.mlir").read_text()),
    HardwareConfig(),
    SimConfig(fidelity="runtime"),
  )
  kernel = yaml.safe_load((H / f"kernels/bindings/{case}.yaml").read_text())["manifest_kernel"]
  views = [*kernel["ins"], *kernel["outs"]]
  kernel["setup_policy"]["bindings"] = [{"name": v["external"]} for v in views]
  assert isinstance(template.entry, ExecTileGroupTask)
  (reference,) = template.entry.role_bindings.values()
  layout = (0, 1) if case == "cu_dual_chain" else None
  source = build_schedule(template.source_ir, template.entry, kernel, contexts, layout=layout)
  permissions = {v["external"]: v["permission"] for v in views}
  originals = {
    g.name: GlobalBinding(g.name, i * 4096, g.size_bytes, permissions[g.name])
    for i, g in enumerate(template.entry.global_inputs)
  }
  bindings = private_bindings(originals, 16384, contexts)
  hw = HardwareConfig().with_overrides(num_tiles=1)
  sim = SimConfig(fidelity="full_memory", context_count=2)
  compiled = compile_program(parse_workload_ir(source), hw, sim, binding_assumptions=bindings)
  entry = load_program(compiled, hw, sim, actual_bindings=bindings).compiled.entry
  assert isinstance(entry, ExecTileGroupTask)
  dispatches = collect_dispatches(entry)
  assert verify_case_roles(dispatches, reference, contexts) == []
  endpoints = {}
  for action in entry.actions:
    if action.op not in (ExecGroupActionOp.DMA_PREFETCH, ExecGroupActionOp.DMA_STORE):
      continue
    transfer = action.args[1]
    read = action.op == ExecGroupActionOp.DMA_PREFETCH
    outer, inner = (transfer.src, transfer.dst) if read else (transfer.dst, transfer.src)
    assert inner.base not in endpoints
    endpoints[inner.base] = (outer.base, transfer.bytes, read)
  if layout is not None:
    # A reversed dispatch cannot win arbitration if its inputs still prefetch last.
    assert [outer for outer, _, read in endpoints.values() if read] == [
      f"global:{'ctx1_' if ctx else ''}{v['external']}" for ctx in contexts for v in kernel["ins"]
    ]
  for _, _, role in dispatches:
    ctx = role.context_id
    for slot, view in zip(role.actuals, views, strict=True):
      name = view["external"] if ctx == 0 else f"ctx{ctx}_{view['external']}"
      assert endpoints[slot] == (f"global:{name}", bindings[name].size_bytes, view["permission"] == "r")
      if ctx == 1:
        assert bindings[name].base_iova >= 16384
  if len(contexts) == 2:
    assert set(dispatches[0][2].actuals).isdisjoint(dispatches[1][2].actuals)
    for name, control in private_bindings(originals, 16384, (1,)).items():
      assert bindings[name] == control


def test_relocation_cannot_overwrite_a_sealed_global():
  bindings = {"A": GlobalBinding("A", 0, 32, "r"), "ctx1_A": GlobalBinding("ctx1_A", 32, 32, "w")}
  with pytest.raises(CosimInputError, match="duplicate CU global"):
    private_bindings(bindings, 128, (0, 1))


@pytest.mark.parametrize(
  "change",
  [
    {"modes": ["ctx0", "ctx1"]},
    {"modes": ["dual"]},
    {"target": "cu_c2_n3"},
    {"target": "cu_c2_n3_rvv", "modes": ["ctx0"]},
    {"inject": [{"mode": "dual", "kind": "missing_policy"}]},
  ],
)
def test_partial_or_unimplemented_schedule_is_not_a_multi_pass(change):
  doc = yaml.safe_load((H / "verification/scenarios/cu_pair_task_onetile.yaml").read_bytes())
  with pytest.raises(CosimInputError):
    resolve_plan(doc | change)


def test_quad_requires_both_cold_controls_and_does_not_authorize_a_physical_route():
  doc, kernel = _schedule("cu_quad")
  for modes in (["ctx0", "ctx1"], ["dual"], ["dual", "ctx0", "ctx1"]):
    with pytest.raises(CosimInputError, match="cold controls"):
      resolve_plan(doc | {"modes": modes})
  t = yaml.safe_load((H / "configs/cu_c2_n4.yaml").read_bytes())
  actions = kernel["setup_policy"]["actions"]
  chains = [a for a in actions if a["kind"] == "chain"]
  chains[1].update(logical_slot=chains[0]["logical_slot"], bank=1)
  with pytest.raises(CosimInputError, match="per granted slot"):
    _scheduled_chains(kernel["setup_policy"], t, {0, 1})
  with pytest.raises(CosimInputError, match="unknown fields"):
    resolve_plan(doc | {"physical_instance": 3})
  for target in ("n4_unit_only", "cu_c2_n4_rvv"):
    with pytest.raises(CosimInputError, match=r"scenario\.target"):
      resolve_plan(doc | {"target": target})


def test_reverse_order_cannot_hide_fixed_context_partitions():
  def window(order, mapping):
    tasks = {c: {"phase": {"accepted": order[c], "mapping": mapping[c]}} for c in (0, 1)}
    return {"witnesses": {"tasks": tasks}, "flags": [], "outputs": {}, "retirements": 2}

  groups = ([1, 4], [2, 8])
  base = window((10, 20), groups)
  with pytest.raises(CaptureError, match="actual phase grants"):
    compare_quad(base, window((10, 20), groups[::-1]), "reversed")
  with pytest.raises(CaptureError, match="fixed Context partition"):
    compare_quad(base, window((20, 10), ([4, 1], [8, 2])), "reversed")

def test_quad_drain_hold_targets_the_unique_first_drain():
  def base(edges: dict[int, tuple[int, int]]) -> dict:
    return {
      "witnesses": {
        "tasks": {
          ctx: {
            "chains": [
              {
                "entry": {"action": 3 + slot},
                "parents": [{"step": "drain", "e2": edge, "op_seq": 7 + 10 * ctx + slot}],
              }
              for slot, edge in enumerate(edges[ctx])
            ]
          }
          for ctx in (0, 1)
        }
      }
    }

  first = quad_hold(base({0: (60, 70), 1: (50, 80)}))
  assert first == {"kind": "hold_drain", "ctx": 1, "action": 3, "operand": 17, "hold": QUAD_DRAIN_HOLD}
  with pytest.raises(CosimInputError, match="ambiguous"):
    quad_hold(base({0: (50, 70), 1: (50, 80)}))

def test_quad_hold_must_delay_its_drain_and_each_variant_has_its_own_check():
  def window(delivered: int, inject: dict) -> dict:
    tasks: dict = {
      c: {
        "phase": {"accepted": 10 * (c + 1), "mapping": [c, 1]},
        "chains": [{"parents": [{"step": "mac"}]}],
      }
      for c in (0, 1)
    }
    tasks[1]["chains"].append({"parents": [{"step": "drain", "op_seq": 17, "delivered": delivered}]})
    return {"witnesses": {"tasks": tasks}, "flags": [], "outputs": {}, "retirements": 2, "inject": inject}

  inject = {"kind": "hold_drain", "ctx": 1, "action": 3, "operand": 17, "hold": QUAD_DRAIN_HOLD}
  compare_quad(window(90, {}), window(151, inject), "hold")
  with pytest.raises(CaptureError, match="not delayed"):
    compare_quad(window(90, {}), window(90, inject), "hold")
  with pytest.raises(CaptureError, match="without a dedicated comparison"):
    compare_quad(window(90, {}), window(120, inject), "relaxed")

def _schedule(case):
  doc = yaml.safe_load((H / f"verification/scenarios/{case}_onetile.yaml").read_bytes())
  kernel = yaml.safe_load((H / f"kernels/bindings/{case}.yaml").read_bytes())["manifest_kernel"]
  kernel["setup_policy"]["bindings"] = [{"name": v["external"]} for v in kernel["ins"] + kernel["outs"]]
  return doc, kernel


def test_same_slot_dual_am_does_not_satisfy_dual_instance_demand():
  doc, kernel = _schedule("cu_dual_chain")
  target = yaml.safe_load((H / "configs/cu_c2_n3.yaml").read_bytes())
  policy = kernel["setup_policy"]
  assert _scheduled_chains(policy, target, {0}) == 2
  policy["task_pairs"] = 1
  next(a for a in policy["actions"] if a["kind"] == "phase")["instances"] = 1
  second = next(a for a in policy["actions"] if a.get("logical_slot") == 1)
  second.update(logical_slot=0, bank=1)
  with pytest.raises(CosimInputError, match="phase demand"):
    _scheduled_chains(policy, target, {0})
  doc["inject"] = _schedule("cu_pipeline3")[0]["inject"]
  with pytest.raises(CosimInputError, match="verified operand stream"):
    check_bindings(doc, kernel)


def test_pipeline_stress_follows_dependencies_not_move_table_order():
  doc, kernel = _schedule("cu_pipeline3")
  target = yaml.safe_load((H / "configs/cu_c2_n3.yaml").read_bytes())
  policy = kernel["setup_policy"]
  actions = policy["actions"]
  # Keep every dependency and both Frame halves, but put C2's MOVE first.
  early, _, late = sorted(
    (i for i, a in enumerate(actions) if a.get("binding") == 0),
    key=lambda i: actions[i]["l2_offset"],
  )
  actions[early], actions[late] = actions[late], actions[early]
  doc["bindings"].reverse()
  resolve_plan(doc)
  check_bindings(doc, kernel)
  assert _scheduled_chains(policy, target, {0}) == 3
  planned = dict(stimuli(doc, kernel, "ctx0"))
  delayed = planned["0-delay_read"]
  assert (delayed["action"], delayed["l2_offset"], delayed["byte_length"]) == (early, 2048, 1024)
  assert planned["1-overlap-read"]["action"] == late
  consumer = actions[planned["1-overlap-consume"]["action"]]
  assert consumer["kind"] == "chain"
  assert actions[late]["event"] in policy["events"][consumer["event"]]["after"]
  with pytest.raises(CosimInputError, match="one N3 slot"):
    _scheduled_chains(policy, target, {1})


@pytest.mark.parametrize("change", ["missing", "partial", "write", "overflow", "other_operand"])
def test_pipeline_requires_both_supported_stresses_on_first_operand(change):
  doc, kernel = _schedule("cu_pipeline3")
  if change == "missing":
    del doc["inject"]
  elif change == "partial":
    doc["inject"].pop()
  elif change == "write":
    doc["inject"][0].update(kind="delay_write", binding="Y")
  elif change == "overflow":
    doc["inject"][0]["edges"] = 1 << 32
  else:
    for item in doc["inject"]:
      item["binding"] = "B"
  with pytest.raises(CosimInputError):
    resolve_plan(doc)
    check_bindings(doc, kernel)


def test_aliasing_late_read_would_perturb_the_earlier_block():
  doc, kernel = _schedule("cu_pipeline3")
  for rows, binding in ((doc["bindings"], "A"), (kernel["setup_policy"]["actions"], 0)):
    late = max((r for r in rows if r.get("binding") == binding), key=lambda r: r["l2_offset"])
    late["l2_offset"] -= 32
  with pytest.raises(CosimInputError, match="unique late source"):
    check_bindings(doc, kernel)


@pytest.mark.parametrize(
  ("stimulus", "last_read", "first_pe", "release"),
  [("hold_read", 62, 170, 190), ("hold_consume", 62, 110, 190), ("hold_consume", 62, 170, 130)],
)
def test_hold_must_delay_the_target_not_just_a_later_stage(stimulus, last_read, first_pe, release):
  def window(read, pe, end):
    pipeline = {
      "targets": {"hold_read": 8, "hold_consume": 10},
      "halves": [{"last_response": read}],
      "groups": [{"first_pe": [40, pe], "release": end}],
    }
    return {
      "admissions": [],
      "retirements": 11,
      "retirement_identity_sha256": "same",
      "outputs": {},
      "flags": [],
      "inject": {"kind": "overlap", "stimulus": stimulus},
      "witnesses": {"pipeline": pipeline},
    }

  with pytest.raises(CaptureError, match="did not delay"):
    check_pipeline_replay(window(62, 110, 130), window(last_read, first_pe, release))

def test_retiming_may_repack_lanes_but_cannot_change_retired_identity():
  fields = {"ctx_generation": 3, "op_seq": 7, "pc": 28, "instruction": 0x13}
  words = tuple(fields.get(name, 0) for name in CN_RETIRE_WORD_NAMES)
  original = NativeRetirement(lane=1, edge_ordinal=20, words=words)
  delayed = replace(original, lane=0, edge_ordinal=29)
  expected = retirement_identity([(0, original)])
  assert retirement_identity([(0, delayed)]) == expected
  for field in ("ctx_slot", "ctx_generation", "op_seq", "subop_id", "pc", "instruction"):
    changed = list(words)
    changed[CN_RETIRE_WORD_NAMES.index(field)] ^= 1
    assert retirement_identity([(0, replace(delayed, words=tuple(changed)))]) != expected

def _key(ctx):
  # Both dispatches run logical task zero at identical PCs in the same program epoch.
  return TaskKey(launch_generation=3, root_launch_generation=3, dispatch_ordinal=ctx, task_id=0)


def _admissions():
  return {
    (c, 5): {
      "owner": {"tile_id": 0, "ctx_slot": c, "ctx_generation": 5, "task_key": _key(c).to_wire_fields()}
    }
    for c in (0, 1)
  }


def test_out_of_order_results_must_still_name_their_exact_task():
  setup = CuSetupIdentity(2, 7, bytes(range(32)), 9, 4096, 4096, 4, bytes(32), 4096)
  first = VmeTaskResult(0, 5, 2, 7, 9, 4096, setup.package_hash, 16, 1, True, True, _key(0), 501)
  second = replace(first, ctx_slot=1, task_key=_key(1), vme_flags=0, rvv_flags=0, edge_ordinal=499)
  flags = task_flags([second, first], _admissions(), setup)
  assert {f["ctx_slot"]: (f["vme"], f["rvv"]) for f in flags} == {0: (16, 1), 1: (0, 0)}
  for wrong in (
    replace(second, task_key=_key(0)),
    replace(second, ctx_generation=4),
    replace(second, program_epoch=8),
    replace(second, program_version=8),
    replace(second, package_hash=bytes(32)),
    first,
  ):
    with pytest.raises(CaptureError, match="FAIL: terminal ownership"):
      task_flags([first, wrong], _admissions(), setup)
  with pytest.raises(CaptureError, match="INCOMPLETE: missing terminal"):
    task_flags([first], _admissions(), setup)


def _events(c):
  key = _key(c).to_wire_fields()
  return [
    {"cycle": 1, "type": "PHASE_SIGNAL", "fields": key | {"direction": "input_released"}},
    {"cycle": 2, "type": "PHASE_SIGNAL", "fields": key | {"direction": "output_ready"}},
    {"cycle": 3, "type": "RETIRE_READY", "fields": key | {"ctx_slot": c, "ctx_generation": 5}},
    {"cycle": 4, "type": "TASK_COMPLETION", "fields": key | {"status": "DONE", "first_fault_ref": 0}},
  ]


@pytest.mark.parametrize("index", [0, 1, 2, 3])
def test_phase_or_completion_cannot_be_borrowed_from_the_other_task(index):
  a, b = _events(0), _events(1)
  b[index]["fields"]["dispatch_ordinal"] = 0
  with pytest.raises(CaptureError, match="duplicate or unowned Task event"):
    check_task_events(sorted(a + b, key=lambda e: e["cycle"]), _admissions())


@pytest.mark.parametrize("i", [0, 1, 2])
def test_earlier_task_event_is_mandatory_even_with_both_owners_present(i):
  events = sorted(_events(0) + _events(1), key=lambda e: e["cycle"])
  check_task_events(events, _admissions())
  a, b = events[2 * i], events[2 * i + 2]
  a["type"], b["type"] = b["type"], a["type"]
  a["fields"], b["fields"] = b["fields"], a["fields"]
  with pytest.raises(CaptureError, match="out-of-order Task"):
    check_task_events(events, _admissions())


def test_done_cannot_hide_a_fault_or_reverse_the_clock():
  events = sorted(_events(0) + _events(1), key=lambda e: e["cycle"])
  events[-1]["fields"]["first_fault_ref"] = 7
  with pytest.raises(CaptureError, match="unsuccessful Task"):
    check_task_events(events, _admissions())
  events[-1]["fields"]["first_fault_ref"] = 0
  events[-1]["cycle"] = 2
  with pytest.raises(CaptureError, match="out-of-order firmware"):
    check_task_events(events, _admissions())


def test_wrong_per_task_charge_is_not_hidden_by_the_right_tile_total():
  from pipeline_validator.cosim.cu_budget import CuCapacity
  from pipeline_validator.cosim.cu_tasks import check_reservation
  from pipeline_validator.runtime.program_table import ProgramIdentity

  target = yaml.safe_load((H / "configs/cu_c2_n2.yaml").read_bytes())
  digest = target["capabilities_sha256"]
  capacity = CuCapacity.for_target(bytes.fromhex(digest))
  setup = CuSetupIdentity(2, 7, bytes(range(32)), 9, 4096, 4096, 4, bytes(32), 4096)
  image = ProgramIdentity(setup.program_id, setup.program_version, setup.package_hash)
  budget = capacity.budget(image, setup.program_epoch, 1)
  holders = [
    {
      "owner": row["owner"],
      "txn_id": ctx + 1,
      "program_id": image.program_id,
      "version": image.version,
      "package_hash": image.package_hash.hex(),
      "program_epoch": setup.program_epoch,
      "pairs": budget.pairs,
      "am_payload_bytes": budget.am_payload_bytes,
      "terminal_records": budget.terminal_records,
    }
    for (ctx, _), row in _admissions().items()
  ]
  live = {
    "target_sha256": digest,
    "pair_capacity": capacity.pair_capacity,
    "task_limit": capacity.task_limit,
    "terminal_capacity": capacity.terminal_capacity,
    "used_pairs": 2,
    "used_terminals": 2 * budget.terminal_records,
    "holders": holders,
  }
  owner = holders[0]["owner"]
  check_reservation(live, owner, setup, target, 1, 1)
  for field in ("pairs", "am_payload_bytes", "terminal_records"):
    original = holders[0][field]
    holders[0][field] = 0
    holders[1][field] = 2 * original
    with pytest.raises(CaptureError, match="W1 capacity charge"):
      check_reservation(live, owner, setup, target, 1, 1)
    holders[0][field] = holders[1][field] = original


@pytest.fixture(scope="module")
def input_programs(tmp_path_factory):
  """Build genuine v3 releases; none of these launches looks up a registered oracle."""
  root = tmp_path_factory.mktemp("input-releases")
  programs = {}
  for name, n, pins in (
    ("cu_affine_bias_v3", 1, (1,)),
    ("cu_pair_task_v3", 3, (1,)),
    ("cu_dual_full_v3", 3, (1, 0)),
  ):
    config = H / f"configs/cu_c2_n{n}.yaml"
    target = yaml.safe_load(config.read_bytes())
    binding = H / f"kernels/bindings/{name}.yaml"
    if name == "cu_pair_task_v3":
      # Select a different build target before linking. Never patch the sealed release.
      authored = yaml.safe_load(binding.read_bytes())
      binding = root / f"{name}.yaml"
      binding.write_text(yaml.safe_dump(authored | {"target": target["name"]}))
    dest = root / name
    subprocess.run(
      [H / "scripts/cn.sh", "package", "--binding", binding, "--config", config, "--out", dest], check=True
    )
    programs[name] = (
      compile_cu(dest, "A", config, target, 1 << 40, ctx=1)
      if n == 1
      else compile_cu(dest, "B", config, target, 1 << 40, pins=pins)
    )
  return programs


@pytest.mark.parametrize(
  ("name", "pairs", "lengths", "labels"),
  [
    ("cu_affine_bias_v3", 0, {"X": 32}, {1: {"Y": 32}}),
    ("cu_pair_task_v3", 1, {"ctx1_A": 1024, "ctx1_B": 1024}, {1: {"ctx1_Y": 512}}),
    (
      "cu_dual_full_v3",
      2,
      {"A": 2048, "B": 2048, "ctx1_A": 2048, "ctx1_B": 2048},
      {1: {"ctx1_Y": 1024}, 0: {"ctx0_Y": 1024}},
    ),
  ],
)
def test_user_schedule_derives_only_its_own_writable_views(input_programs, name, pairs, lengths, labels):
  program = input_programs[name]
  assert all(p.task_pairs == pairs for p in program.projections)
  validate_inputs(program, {key: bytes(size) for key, size in lengths.items()})
  writable = output_bindings(program)
  assert tuple(writable) == tuple(labels)
  for ctx, views in writable.items():
    assert {label: b.size_bytes for label, b in views.items()} == labels[ctx]
    assert all(b.permissions == "w" for b in views.values())
  if len(labels) == 2:
    assert writable[1]["ctx1_Y"].base_iova != writable[0]["ctx0_Y"].base_iova


@pytest.mark.parametrize("bad", ["short", "long", "missing", "wrong_owner", "seed_output", "mutable"])
def test_input_only_never_relocates_or_seeds_an_output(input_programs, bad: str) -> None:
  program = input_programs["cu_pair_task_v3"]
  data: dict[str, Any] = {"ctx1_A": bytes(1024), "ctx1_B": bytes(1024)}
  if bad in ("short", "long"):
    data["ctx1_A"] = bytes(1023 if bad == "short" else 1025)
  elif bad == "missing":
    del data["ctx1_B"]
  elif bad == "wrong_owner":
    data["A"] = data.pop("ctx1_A")
  elif bad == "mutable":
    data["ctx1_A"] = bytearray(1024)
  else:
    data["ctx1_Y"] = bytes(512)
  with pytest.raises(CosimInputError):
    validate_inputs(program, data)


def test_raw_binding_cannot_gain_permission_or_overlap_a_write(input_programs):
  program = input_programs["cu_affine_bias_v3"]
  x, y = program.bindings["X"], program.bindings["Y"]
  for wrong in (
    {"X": replace(x, permissions="w")},
    {"Y": replace(y, permissions="r")},
    {"Y": replace(y, base_iova=x.base_iova)},
    {"X": replace(x, size_bytes=31)},
  ):
    with pytest.raises(CosimInputError):
      validate_inputs(replace(program, scheduled_bindings=program.bindings | wrong), {"X": bytes(32)})


def test_equal_flags_cannot_hide_swapped_results_or_a_stale_snapshot(tmp_path: Path):
  # The output has two distinct logical chain intervals per Task. A valid hash of
  # the *observed* file cannot establish the intended order of the two results.
  dest = tmp_path / "passive"
  dest.mkdir()
  blocks = [bytes([k]) * 512 for k in range(4)]
  cases = {c: CuExpected({"Y": blocks[2 * c] + blocks[2 * c + 1]}, 0, 0) for c in (0, 1)}
  flags = [{"ctx_slot": c, "ctx_generation": 5, "vme": 0, "rvv": 0} for c in (1, 0)]
  outputs: dict[str, str] = {}
  window = {"admissions": list(_admissions().values()), "flags": flags, "outputs": outputs}

  def observed(c, data):
    label = f"ctx{c}_Y"
    (dest / f"{label}.bin").write_bytes(data)
    outputs[label] = hashlib.sha256(data).hexdigest()

  for ctx, case in cases.items():
    observed(ctx, case.outputs["Y"])
  grade_results(tmp_path, window, cases, multi=True)
  for wrong in (blocks[1] + blocks[0], cases[1].outputs["Y"]):
    observed(0, wrong)
    with pytest.raises(CaptureError, match="FAIL: .*ctx0_Y"):
      grade_results(tmp_path, window, cases, multi=True)
  observed(0, cases[0].outputs["Y"])
  for key, value in (("vme", 1), ("rvv", 1), ("ctx_generation", 4), ("ctx_slot", 0)):
    with pytest.raises(CaptureError, match="FAIL"):
      grade_results(tmp_path, window | {"flags": [flags[0] | {key: value}, flags[1]]}, cases, multi=True)


@pytest.mark.parametrize(
  "change",
  [
    {"pins": [True]},
    {"pins": [0, 0]},
    {"program_epoch": 1 << 64},
    {"slot": 0},
    {"target": "cu_c2_n3_rvv"},
    {"package_root": "out/../foreign"},
    {"receipt_sha256": None},
    {"oracle_scenario": "answers.yaml"},
    {"expected": {"Y": "00"}},
    {"physical_instance": 1},
    {"inputs": {"X": {"path": "input.bin", "sha256": "1" * 64, "permission": "w"}}},
  ],
)
def test_raw_plan_rejects_noncanonical_or_authority_bearing_fields(change):
  doc = {
    "schema": "cn_cu_inputs/v1",
    "target": "cu_c2_n3",
    "package_root": "out/release",
    "slot": "B",
    "pins": [1, 0],
    "program_epoch": 1 << 40,
    "receipt_sha256": "a" * 64,
    "max_cycles": 8000,
    "inputs": {"X": {"path": "input.bin", "sha256": "1" * 64}},
  }
  assert resolve_inputs_plan(doc)[1] == (1, 0)
  with pytest.raises(CosimInputError):
    resolve_inputs_plan(doc | change)


def test_compensated_hold_requires_a_fresh_transaction_for_the_same_task():
  accepted = {1: (1, _key(1).to_wire_fields()), 0: (3, _key(0).to_wire_fields())}
  stages = {"TASK_PLAN": "ACCEPTED", "TASK_COMMIT": "STALE", "TICKET_ROLLBACK": "COMPENSATED"}
  stale = {"ctx_slot": 0, "txn_id": 2, "task_key": accepted[0][1], "resolved": stages}
  check_retries([stale], accepted)
  for wrong in (
    {"txn_id": 1},
    {"txn_id": 3},
    {"txn_id": 4},
    {"task_key": accepted[1][1]},
    {"resolved": stages | {"TICKET_ROLLBACK": "STALE"}},
    {"resolved": stages | {"TASK_COMMIT_FINAL": "ACCEPTED"}},
  ):
    with pytest.raises(CaptureError, match="W1 rollback"):
      check_retries([stale | wrong], accepted)
  with pytest.raises(CaptureError, match="W1 rollback"):
    check_retries([stale, stale], accepted)
