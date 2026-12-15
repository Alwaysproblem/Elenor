"""Hermetic tests for the unified CU gate auditor (hardware/coral_nexus/verification/cu_gates.py)."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from hardware.coral_nexus.verification import cu_gates as gate
from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from pipeline_validator.cosim.cu_capture import EVIDENCE, PASSIVE_ONLY

CU_GATES_SCRIPT = Path(__file__).resolve().parents[1] / "cu_gates.py"
_PERF_CONTRACT = Path(__file__).resolve().parents[1] / "contracts/perf_gates_contract_v1.yaml"
_PERF_DOC = yaml.safe_load(_PERF_CONTRACT.read_bytes())
FORBIDDEN_CLAIMS = frozenset(str(x).lower() for x in _PERF_DOC["forbidden_claims"])
GATE_REJECTS = frozenset(str(x) for x in _PERF_DOC["gate_rejects"])
BANNED_CYCLE_KEYS = frozenset(
  {"cycles", "rtl_cycles", "dut_cycles", "python_cycles_reported_as_rtl_cycles"}
)


def _sha_bytes(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


def _sha_file(path: Path) -> str:
  return _sha_bytes(path.read_bytes())


def _fake_sha(tag: str) -> str:
  return _sha_bytes(tag.encode("utf-8"))


def _write_json(path: Path, obj: dict[str, Any]) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text(json.dumps(obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _write_yaml(path: Path, obj: dict[str, Any]) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text(yaml.safe_dump(obj, sort_keys=False), encoding="utf-8")


def _evidence_digests(tag: str) -> tuple[dict[str, str], str]:
  members = [
    *(f"normal/{name}" for name in EVIDENCE),
    *(f"passive/{name}" for name in (*EVIDENCE, *PASSIVE_ONLY)),
  ]
  digests = {member: _fake_sha(f"{tag}:{member}") for member in members}
  return digests, digests["passive/edges.jsonl"]


def _assert_output_clean(result: dict[str, Any]) -> None:
  assert result["schema"] == "cn_cu_gates/v1"
  assert result["e3"] == "NOT_EVALUATED"
  assert result["e3_reason"] == "CU_NO_REGISTERED_THRESHOLD"
  keys: set[str] = set()

  def walk(node: Any) -> None:
    if isinstance(node, dict):
      for key, val in node.items():
        keys.add(str(key).lower())
        walk(val)
    elif isinstance(node, list):
      for item in node:
        walk(item)

  walk(result)
  assert not (keys & FORBIDDEN_CLAIMS), f"forbidden claim key emitted: {keys & FORBIDDEN_CLAIMS}"
  assert not (keys & BANNED_CYCLE_KEYS), f"bare/RTL cycle key emitted: {keys & BANNED_CYCLE_KEYS}"
  for row in result["rows"]:
    assert row["levels"]["E3"] == "NOT_EVALUATED"
    assert row["grade"] in {"E0", "E1", "E2", "N/A"}


def _witness_b_matrix() -> dict[str, Any]:
  return {
    "owner": {"tile_id": 0, "ctx_slot": 0, "ctx_generation": 0},
    "input_released": 100,
    "output_ready": 500,
    "moves": [
      {"move_key": 1, "inbound": 1, "name": "A", "block": 0},
      {"move_key": 2, "inbound": 1, "name": "B", "block": 0},
      {"move_key": 3, "inbound": 0, "name": "Y", "block": 0},
    ],
    "blocks": [
      {
        "block": 0,
        "chain": {"move_key": 4, "accepted": 120, "published": 380},
        "mac_edges": [150, 152, 154],
        "operands": [{"move_key": 1, "reads": [{"op_seq": 10}], "refetches": []}],
        "drain_stores": [{"op_seq": 20}],
        "output_move_key": 3,
        "postprocessing": [{"read": {"op_seq": 30}, "store": {"op_seq": 31}}],
      }
    ],
    "overlap": None,
    "requests": [{"index": 0, "move_key": 1, "txn_id": 1}],
  }


def _witness_b_affine() -> dict[str, Any]:
  return {
    "owner": {"tile_id": 0, "ctx_slot": 0, "ctx_generation": 0},
    "input_released": 80,
    "output_ready": 300,
    "moves": [
      {"move_key": 1, "inbound": 1, "name": "X", "block": 0},
      {"move_key": 2, "inbound": 0, "name": "Y", "block": 0},
    ],
    "blocks": [
      {
        "block": 0,
        "output_move_key": 2,
        "postprocessing": [{"read": {"op_seq": 5}, "store": {"op_seq": 6}}],
      }
    ],
    "overlap": None,
    "requests": [{"index": 0, "move_key": 1, "txn_id": 1}],
  }


def _witness_pipeline(*, lm: int = 8, md: int = 10, lmd: int = 8) -> dict[str, Any]:
  common = [100 + i for i in range(lmd)]
  indexes = [
    {"edge": edge, "row_index": 3 * edge, "line": 3 * edge + 2, "L": 0, "compute": 0, "D": 0}
    for edge in common
  ]
  return {
    "instances": 3,
    "accepted_parents": 51,
    "common_mac_edges": [],
    "simultaneous_returns": [],
    "counts": {
      "l_fires": 384,
      "m_fires": 768,
      "d_fires": 768,
      "m_valid_lanes": 24384,
      "|L∩M|": lm,
      "|M∩D|": md,
      "|L∩M∩D|": lmd,
    },
    "pipeline": {
      "run": _fake_sha("pipeline-run"),
      "tile": 0,
      "instance": 0,
      "logical_slot": 0,
      "|L∩M|": lm,
      "|M∩D|": md,
      "|L∩M∩D|": lmd,
      "common_edges": common,
      "indexes": indexes,
      "l_edges": [90 + i for i in range(max(lm, 12))],
      "m_edges": [100 + i for i in range(max(lm, md, 12))],
      "d_edges": [100 + i for i in range(max(md, 12))],
      "injected": {},
    },
  }


def _witness_n2_single() -> dict[str, Any]:
  return {
    "instances": 2,
    "accepted_parents": 17,
    "common_mac_edges": [],
    "simultaneous_returns": [],
    "counts": {"m_fires": 256, "d_fires": 256, "m_valid_lanes": 8192},
  }


def _witness_n2_dual() -> dict[str, Any]:
  return {
    "instances": 2,
    "accepted_parents": 34,
    "common_mac_edges": [
      {
        "edge": 220,
        "instances": [
          {"instance": 0, "ctx_slot": 0, "phase_generation": 1, "logical_chain": 0, "valid_lanes": 32},
          {"instance": 1, "ctx_slot": 1, "phase_generation": 1, "logical_chain": 0, "valid_lanes": 32},
        ],
      }
    ],
    "simultaneous_returns": [],
    "counts": {"m_fires": 512, "d_fires": 512, "m_valid_lanes": 16384},
  }


def _witness_n4_single(ctx: int) -> dict[str, Any]:
  return {
    "instances": 4,
    "accepted_parents": 34,
    "common_mac_edges": [
      {
        "edge": 310,
        "instances": [
          {"instance": 0, "ctx_slot": ctx, "phase_generation": 1, "logical_chain": 0, "valid_lanes": 32},
          {"instance": 1, "ctx_slot": ctx, "phase_generation": 1, "logical_chain": 1, "valid_lanes": 32},
        ],
      }
    ],
    "simultaneous_returns": [],
    "counts": {"m_fires": 512, "d_fires": 512, "m_valid_lanes": 16256},
    "quad": {
      "full_grant": None,
      "by_context": {str(ctx): [310, 311]},
      "all_four": [],
      "retirement_identity_sha256": _fake_sha(f"n4-single-{ctx}"),
    },
  }


def _witness_n4_dual(
  *,
  all_four: list[int] | None = None,
  by_context: dict[str, list[int]] | None = None,
  hold: dict[str, Any] | None = None,
) -> dict[str, Any]:
  quad: dict[str, Any] = {
    "full_grant": {
      "edge": 300,
      "instances": [
        {"instance": i, "ctx_slot": i // 2, "logical_slot": i % 2, "phase_generation": 1, "line": 20 + i}
        for i in range(4)
      ],
    },
    "by_context": by_context if by_context is not None else {"0": [320, 321], "1": [340, 341]},
    "all_four": list(all_four) if all_four is not None else [],
    "retirement_identity_sha256": _fake_sha("n4-dual"),
  }
  if hold is not None:
    quad["hold"] = hold
  return {
    "instances": 4,
    "accepted_parents": 68,
    "common_mac_edges": [
      {
        "edge": 325,
        "instances": [
          {"instance": 0, "ctx_slot": 0, "phase_generation": 1, "logical_chain": 0, "valid_lanes": 32},
          {"instance": 2, "ctx_slot": 1, "phase_generation": 1, "logical_chain": 0, "valid_lanes": 32},
        ],
      }
    ],
    "simultaneous_returns": [],
    "counts": {"m_fires": 1024, "d_fires": 1024, "m_valid_lanes": 32512},
    "quad": quad,
  }


def _witness_terminal(
  *, case_name: str = "U4-a", instances: int = 3, accepted: int = 5, stored: int = 5, late_drops: int = 0
) -> dict[str, Any]:
  return {
    "case": case_name,
    "instances": instances,
    "trigger": "first_vtmv",
    "trigger_edge": 5186,
    "tasks": {
      "0": {
        "status": "RESET",
        "task_completion": 5505,
        "clear": 5509,
        "released": 5198,
        "chains": [
          {
            "instance": 0,
            "bank": 0,
            "chain": 0,
            "move_key": 3,
            "open": 2100,
            "sf": 5195,
            "stored": 5197,
            "outcome": "error",
          },
          {
            "instance": 1,
            "bank": 0,
            "chain": 1,
            "move_key": 4,
            "open": 2110,
            "sf": 5196,
            "stored": 5198,
            "outcome": "error",
          },
        ],
      }
    },
    "counts": {
      "accepted": accepted,
      "stored": stored,
      "sf": 2,
      "bank_releases": 2,
      "completed_chains": 0,
      "failed_chains": 2,
      "isolated_parents": 0,
      "accepted_parents": 35,
      "late_drops": late_drops,
      "terminals": 1,
      "fault_reports": 0,
      "vectors": 128,
      "waits": 3,
      "wait_releases": 3,
      "requests": 64,
      "terminal_acks": 64,
    },
  }


def _make_observed_case(
  tag: str,
  witnesses: dict[str, Any],
  *,
  outputs: dict[str, str] | None = None,
  flags: list[dict[str, Any]] | None = None,
  cycles: int = 4000,
  retirements: int = 500,
  inject: dict[str, Any] | None = None,
  withheld: int = 0,
) -> dict[str, Any]:
  digests, edges_sha = _evidence_digests(tag)
  case: dict[str, Any] = {
    "verdict": "PASS",
    "witnesses": witnesses,
    "evidence_sha256": digests,
    "edges_sha256": edges_sha,
    "outputs": outputs if outputs is not None else {"ctx0_Y": _fake_sha(f"{tag}:Y")},
    "flags": flags if flags is not None else [{"ctx_slot": 0, "ctx_generation": 0, "vme": 0, "rvv": 1}],
    "cycles": cycles,
    "retirements": retirements,
    "withheld": withheld,
  }
  if inject is not None:
    case["inject"] = inject
  return case


def _create_cu_run(
  root: Path,
  name: str,
  *,
  scenario_doc: dict[str, Any],
  target: str,
  instances: int,
  cases: dict[str, dict[str, Any]],
  extra_report: dict[str, Any] | None = None,
  seal_override: dict[str, Any] | None = None,
  write_seal: bool = True,
) -> tuple[dict[str, Any], dict[str, Any]]:
  scenario_path = root / "scenarios" / f"{name}.yaml"
  library_path = root / "libs" / f"{name}.so"
  run_dir = root / "runs" / name
  _write_yaml(scenario_path, scenario_doc)
  library_path.parent.mkdir(parents=True, exist_ok=True)
  library_path.write_bytes(f"lib:{name}:{target}".encode())
  run_dir.mkdir(parents=True, exist_ok=True)

  manifest: dict[str, Any] = {
    "scenario_sha256": _sha_file(scenario_path),
    "library_sha256": _sha_file(library_path),
    "config_sha256": _fake_sha(f"cfg:{target}"),
    "release_sha256": _fake_sha(f"rel:{name}"),
    "oracle_sha256": _fake_sha(f"ora:{name}"),
  }
  _write_json(run_dir / "manifest.json", manifest)

  report: dict[str, Any] = {"verdict": "PASS", "runs": cases}
  if extra_report:
    report.update(extra_report)
  _write_json(run_dir / "report.json", report)

  manifest_sha = _sha_file(run_dir / "manifest.json")
  report_sha = _sha_file(run_dir / "report.json")
  seal: dict[str, Any] = {
    "schema": "cn_cu_run_end/v1",
    "verdict": report["verdict"],
    "report_sha256": report_sha,
    "manifest_sha256": manifest_sha,
  }
  if seal_override:
    seal.update(seal_override)
  seal_sha = _fake_sha(f"absent-seal:{name}")
  if write_seal:
    _write_json(run_dir / "run_end.json", seal)
    seal_sha = _sha_file(run_dir / "run_end.json")

  row_ref = {
    "run": {"path": str(run_dir.relative_to(root)), "sha256": seal_sha},
    "scenario": {"path": str(scenario_path.relative_to(root)), "sha256": _sha_file(scenario_path)},
    "library": {"path": str(library_path.relative_to(root)), "sha256": _sha_file(library_path)},
  }
  core_keys = ("witnesses", "evidence_sha256", "edges_sha256", "outputs", "flags", "cycles", "retirements")
  regrade_cases: dict[str, dict[str, Any]] = {}
  for key, case in cases.items():
    if case.get("kind") == "missing_policy":
      regrade_cases[key] = dict(case)
    else:
      regrade_cases[key] = {k: case[k] for k in core_keys if k in case}
      if "inject" in case:
        regrade_cases[key]["inject"] = case["inject"]
  regrade_doc = {
    "schema": "cn_cu_regrade/v1",
    "verdict": "PASS",
    "target": target,
    "instances": instances,
    "cases": regrade_cases,
    "report_sha256": report_sha,
    "manifest_sha256": manifest_sha,
  }
  return row_ref, regrade_doc


def _create_legacy_run(
  root: Path,
  name: str,
  *,
  seal_schema: str = "cn_cosim_run_end/v1",
  controlled_completion: bool = True,
  extra_report: dict[str, Any] | None = None,
  manifest_override: dict[str, Any] | None = None,
  write_seal: bool = True,
) -> dict[str, Any]:
  scenario_path = root / "scenarios" / f"{name}.yaml"
  run_dir = root / "runs" / name
  # Use the checked-in W5 pins, not the grader's oracle implementation, to make a small
  # complete case. Never depend on a local build or a previous execution under out/.
  verification = CU_GATES_SCRIPT.parent
  scenario = yaml.safe_load((verification / "scenarios/matmul_onetile.yaml").read_bytes())
  _write_yaml(scenario_path, scenario)
  oracle = verification.parents[2] / scenario["oracle_scenario"]
  pins = yaml.safe_load(oracle.read_bytes())
  case = next(c for c in pins["cases"] if c["name"] == "matmul_kblock_tail")
  blob = pins["expected_blob"][case["name"]]
  run_dir.mkdir(parents=True, exist_ok=True)
  (run_dir / "output.bin").write_bytes(bytes.fromhex(blob["output_bf16_hex"]))
  retirements = run_dir / "retirements.jsonl"
  retirements.write_bytes(b'{"tile":0,"edge_ordinal":1,"lane":0}\n')
  scen_sha = _sha_file(scenario_path)
  manifest: dict[str, Any] = {
    "schema": "cn_cosim_manifest/v1",
    "target": "cs1_c2",
    "backend": "rtl",
    "rtl_tile_mask": 1,
    "config_sha256": _sha_file(verification.parent / "configs/cs1_c2.yaml"),
    "library_sha256": _fake_sha("native"),
    "scenario_sha256": scen_sha,
    "oracle_sha256": _sha_file(oracle),
    "case": case["name"],
    "inputs": {b["binding"]: b["sha256"] for b in case["input"]["blocks"]},
  }
  if manifest_override:
    manifest.update(manifest_override)
  _write_json(run_dir / "manifest.json", manifest)

  task = {
    "task_id": 0,
    "dispatch_ordinal": 0,
    "launch_generation": 0,
    "root_launch_generation": 0,
    "context_handle": 0,
  }
  # Include legitimate legacy native_vme fields (macs, cycles, accepted_tasks, observed_flags.edge).
  report: dict[str, Any] = {
    "schema": "cn_cosim_report/v1",
    "verdict": "PASS",
    "cycles": 2500,
    "macs": case["expect"]["vtfmm_steps"],
    "accepted_tasks": [task],
    "observed_flags": {
      "ctx_slot": 0,
      "task_key": task,
      "vme_valid": True,
      "flags_valid": True,
      "edge": 1200,
      "vme": blob["vme_flags_delta"],
      "rvv": blob["rvv_flags_delta"],
    },
    "expected_vme_flags": blob["vme_flags_delta"],
    "expected_rvv_flags": blob["rvv_flags_delta"],
    "expected_output_sha256": case["expect"]["output"]["sha256"],
    "actual_output_sha256": _sha_file(run_dir / "output.bin"),
    "retirements_sha256": _sha_file(retirements),
    "credit_ok": True,
    "seq_closed": True,
    "unclosed": [],
    "residual_pending": [],
    "failures": [],
    "fault_records": [],
    "sequencer_faulted": False,
  }
  if extra_report:
    report.update(extra_report)
  _write_json(run_dir / "report.json", report)

  seal: dict[str, Any] = {
    "schema": seal_schema,
    "verdict": report["verdict"],
    "manifest_sha256": _sha_file(run_dir / "manifest.json"),
    "report_sha256": _sha_file(run_dir / "report.json"),
  }
  if seal_schema == "cn_cosim_run_end/v1":
    seal["controlled_completion"] = controlled_completion
  seal_sha = _fake_sha(f"absent-legacy:{name}")
  if write_seal:
    _write_json(run_dir / "run_end.json", seal)
    seal_sha = _sha_file(run_dir / "run_end.json")

  return {
    "run": {"path": str(run_dir.relative_to(root)), "sha256": seal_sha},
    "scenario": {"path": str(scenario_path.relative_to(root)), "sha256": scen_sha},
  }


def _cu_scenario(target: str, case: str = "cu_case") -> dict[str, Any]:
  return {"schema": "cn_cu_onetile/v1", "case": case, "target": target, "modes": ["ctx0"]}


def _w6_scenario(case_name: str = "U4-a") -> dict[str, Any]:
  return {
    "case": case_name,
    "inject": {
      "plan": "hardware/coral_nexus/verification/scenarios/cu_dual_chain_onetile.yaml",
      "mode": "ctx0",
      "trigger": "first_vtmv",
      "ctx": 0,
      "hold_cycles": 6,
    },
    "expect": {"native": {"terminals": 1, "late_drops": 0, "fault_reports": 0}},
  }


def _install_fake_regrade(monkeypatch: pytest.MonkeyPatch, table: dict[Path, Any]) -> None:
  def fake(scenario: Path, out: Path, *, library: Path) -> dict[str, Any]:
    outcome = table[out.resolve()]
    if isinstance(outcome, Exception):
      raise outcome
    return outcome

  monkeypatch.setattr(gate, "regrade_plan", fake)


def _build_full_matrix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, dict[Path, Any]]:
  table: dict[Path, Any] = {}
  rows: list[dict[str, Any]] = []

  ref_a = _create_legacy_run(tmp_path, "legacy_a")
  rows.append({"id": "row-A", "configuration": "A", "kind": "legacy_run", **ref_a})

  ref_b, rg_b = _create_cu_run(
    tmp_path,
    "run_b",
    scenario_doc=_cu_scenario("cu_c2_n1", "cu_fuse"),
    target="cu_c2_n1",
    instances=1,
    cases={
      "ctx0/base": _make_observed_case("b-base", _witness_b_matrix(), outputs={"Y": _fake_sha("b-Y")}),
      "ctx0/0-delay_read": _make_observed_case(
        "b-delay",
        _witness_b_matrix(),
        outputs={"Y": _fake_sha("b-Y")},
        inject={"kind": "delay_read", "edges": 17},
        withheld=17,
      ),
      "ctx0/1-missing_policy": {
        "kind": "missing_policy",
        "verdict": "REJECTED_BEFORE_DRIVE",
        "drive_rc": -3,
        "posedge_count": 0,
        "evidence_sha256": {},
        "inject": {"kind": "missing_policy"},
      },
    },
  )
  table[(tmp_path / "runs/run_b").resolve()] = rg_b
  rows.append({"id": "row-B", "configuration": "B", "kind": "cu_run", **ref_b})

  ref_c, rg_c = _create_cu_run(
    tmp_path,
    "run_c",
    scenario_doc=_cu_scenario("cu_c2_n3", "cu_pipeline3"),
    target="cu_c2_n3",
    instances=3,
    cases={
      "ctx0/base": _make_observed_case("c-base", _witness_pipeline(lm=8, md=10, lmd=8), inject={}),
      "ctx0/0-delay_read": _make_observed_case(
        "c-delay",
        _witness_pipeline(lm=8, md=10, lmd=8),
        inject={"kind": "delay_read", "edges": 64},
        withheld=64,
      ),
    },
  )
  table[(tmp_path / "runs/run_c").resolve()] = rg_c
  rows.append({"id": "row-C", "configuration": "C", "kind": "cu_run", **ref_c})

  ref_d, rg_d = _create_cu_run(
    tmp_path,
    "run_d",
    scenario_doc=_cu_scenario("cu_c2_n3_rvv", "cu_pipeline3"),
    target="cu_c2_n3_rvv",
    instances=3,
    cases={"ctx0/base": _make_observed_case("d-base", _witness_pipeline(lm=9, md=11, lmd=9), inject={})},
  )
  table[(tmp_path / "runs/run_d").resolve()] = rg_d
  rows.append({"id": "row-D", "configuration": "D", "kind": "cu_run", **ref_d})

  ref_n2, rg_n2 = _create_cu_run(
    tmp_path,
    "run_n2",
    scenario_doc=_cu_scenario("cu_c2_n2", "cu_pair_task"),
    target="cu_c2_n2",
    instances=2,
    cases={
      "ctx0/base": _make_observed_case("n2-0", _witness_n2_single()),
      "ctx1/base": _make_observed_case("n2-1", _witness_n2_single()),
      "dual/base": _make_observed_case(
        "n2-dual", _witness_n2_dual(), outputs={"ctx0_Y": _fake_sha("n2-Y0"), "ctx1_Y": _fake_sha("n2-Y1")}
      ),
    },
  )
  table[(tmp_path / "runs/run_n2").resolve()] = rg_n2
  rows.append({"id": "row-N2", "configuration": "N2", "kind": "cu_run", **ref_n2})

  ref_n4, rg_n4 = _create_cu_run(
    tmp_path,
    "run_n4",
    scenario_doc=_cu_scenario("cu_c2_n4", "cu_dual_chain"),
    target="cu_c2_n4",
    instances=4,
    cases={
      "ctx0/base": _make_observed_case("n4-0", _witness_n4_single(0), inject={}),
      "ctx1/base": _make_observed_case("n4-1", _witness_n4_single(1), inject={}),
      "dual/base": _make_observed_case(
        "n4-dual",
        _witness_n4_dual(),
        outputs={"ctx0_Y": _fake_sha("n4-Y0"), "ctx1_Y": _fake_sha("n4-Y1")},
        inject={},
      ),
      "dual/hold": _make_observed_case(
        "n4-hold",
        _witness_n4_dual(hold={"kind": "hold_drain", "ctx": 0, "hold": 64}),
        outputs={"ctx0_Y": _fake_sha("n4-Y0"), "ctx1_Y": _fake_sha("n4-Y1")},
        inject={"kind": "hold_drain", "ctx": 0, "hold": 64},
      ),
      "dual/reversed": _make_observed_case(
        "n4-rev",
        _witness_n4_dual(),
        outputs={"ctx0_Y": _fake_sha("n4-Y0"), "ctx1_Y": _fake_sha("n4-Y1")},
        inject={},
      ),
    },
  )
  table[(tmp_path / "runs/run_n4").resolve()] = rg_n4
  rows.append({"id": "row-N4", "configuration": "N4", "kind": "cu_run", **ref_n4})

  ref_t, rg_t = _create_cu_run(
    tmp_path,
    "run_term",
    scenario_doc=_w6_scenario("U4-a"),
    target="cu_c2_n3",
    instances=3,
    cases={
      "ctx0/U4-a": _make_observed_case(
        "term-u4a", _witness_terminal(), outputs={}, flags=[], inject={"trigger": "first_vtmv", "ctx": 0}
      )
    },
  )
  table[(tmp_path / "runs/run_term").resolve()] = rg_t
  rows.append({"id": "row-term", "configuration": "terminal", "kind": "cu_run", **ref_t})

  index_path = tmp_path / "index.json"
  _write_json(
    index_path,
    {
      "schema": "cn_cu_gates_inputs/v1",
      "required": ["A", "B", "C", "D", "N2", "N4", "terminal"],
      "rows": rows,
    },
  )
  _install_fake_regrade(monkeypatch, table)
  return index_path, table


# ---------------------------------------------------------------------------------------------------
# Positive matrix: all seven configurations (A, B, C, D, N2, N4, terminal)
# ---------------------------------------------------------------------------------------------------


def test_full_matrix_all_configurations_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  index_path, _ = _build_full_matrix(tmp_path, monkeypatch)
  result = gate.evaluate(index_path)
  _assert_output_clean(result)
  assert result["verdict"] == "PASS"
  assert result["missing"] == []
  assert result["errors"] == []
  by_id = {row["id"]: row for row in result["rows"]}
  assert set(by_id) == {"row-A", "row-B", "row-C", "row-D", "row-N2", "row-N4", "row-term"}

  row_a = by_id["row-A"]
  assert row_a["verdict"] == "PASS"
  assert row_a["grade"] == "N/A"
  assert row_a["levels"] == {"E0": False, "E1": False, "E2": False, "E3": "NOT_EVALUATED"}
  assert set(row_a["facts"]["cu_metrics"]) == set(gate._contracts().cu_metrics)
  assert all(v == "N/A" for v in row_a["facts"]["cu_metrics"].values())
  assert row_a["facts"]["group_cycles"] == 2500

  for rid in ("row-B", "row-C", "row-D", "row-N2", "row-N4", "row-term"):
    row = by_id[rid]
    assert row["verdict"] == "PASS", f"{rid}: {row['reasons']}"
    assert row["grade"] == "E2"
    assert row["levels"] == {"E0": True, "E1": True, "E2": True, "E3": "NOT_EVALUATED"}
    assert row["reasons"] == []

  assert by_id["row-B"]["facts"]["witnesses"]["ctx0/base"]["mac_edge_count"] == 3
  assert by_id["row-B"]["facts"]["witnesses"]["ctx0/base"]["move_count"] == 3
  assert "ctx0/1-missing_policy" in by_id["row-B"]["facts"]["perturbed_cases"]
  assert by_id["row-C"]["facts"]["witnesses"]["ctx0/base"]["|L∩M∩D|"] == 8
  assert by_id["row-D"]["facts"]["witnesses"]["ctx0/base"]["|L∩M∩D|"] == 9
  assert by_id["row-N2"]["facts"]["witnesses"]["dual/base"]["cross_task_common_mac_edge_count"] == 1
  assert by_id["row-N4"]["facts"]["witnesses"]["dual/base"]["four_way_edge_count"] == 0
  assert by_id["row-N4"]["facts"]["witnesses"]["dual/base"]["by_context_common_mac_counts"] == {
    "ctx0": 2,
    "ctx1": 2,
  }
  assert by_id["row-term"]["facts"]["witnesses"]["ctx0/U4-a"]["counts"]["stored"] == 5


def test_n3_pipeline_is_owed_by_the_configuration_not_by_every_row(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  # A same-Task dual chain is a valid N=3 row, but C must also show the three-block pipeline.
  chain = {
    "common_mac_edges": [
      {
        "edge": 712,
        "instances": [
          {"instance": 0, "ctx_slot": 0, "valid_lanes": 4},
          {"instance": 1, "ctx_slot": 0, "valid_lanes": 4},
        ],
      }
    ],
    "counts": {"accepted": 4, "stored": 4},
  }
  ref_chain, rg_chain = _create_cu_run(
    tmp_path,
    "chain",
    scenario_doc=_cu_scenario("cu_c2_n3", "cu_dual_chain"),
    target="cu_c2_n3",
    instances=3,
    cases={"ctx0/base": _make_observed_case("chain-base", chain, inject={})},
  )
  ref_pipe, rg_pipe = _create_cu_run(
    tmp_path,
    "pipe",
    scenario_doc=_cu_scenario("cu_c2_n3", "cu_pipeline3"),
    target="cu_c2_n3",
    instances=3,
    cases={"ctx0/base": _make_observed_case("pipe-base", _witness_pipeline(), inject={})},
  )
  _install_fake_regrade(
    monkeypatch,
    {(tmp_path / "runs/chain").resolve(): rg_chain, (tmp_path / "runs/pipe").resolve(): rg_pipe},
  )
  chain_row = {"id": "chain", "configuration": "C", "kind": "cu_run", **ref_chain}
  pipe_row = {"id": "pipe", "configuration": "C", "kind": "cu_run", **ref_pipe}
  chain_only = tmp_path / "chain_only.json"
  _write_json(chain_only, {"schema": "cn_cu_gates_inputs/v1", "required": ["C"], "rows": [chain_row]})
  result = gate.evaluate(chain_only)
  _assert_output_clean(result)
  assert result["verdict"] == "INCOMPLETE"
  assert result["rows"][0]["verdict"] == "PASS" and result["rows"][0]["grade"] == "E2"
  assert result["rows"][0]["facts"]["witnesses"]["ctx0/base"]["witness"] == "dual_chain"
  assert result["errors"] == ["C: no passing row shows the three-block L/M/D pipeline"]
  both = tmp_path / "both.json"
  _write_json(both, {"schema": "cn_cu_gates_inputs/v1", "required": ["C"], "rows": [chain_row, pipe_row]})
  result = gate.evaluate(both)
  _assert_output_clean(result)
  assert result["verdict"] == "PASS" and result["errors"] == []
  assert [row["facts"]["witnesses"]["ctx0/base"]["witness"] for row in result["rows"]] == [
    "dual_chain",
    "pipeline",
  ]


def test_legacy_aggregate_cannot_replace_case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  ref_a = _create_legacy_run(tmp_path, "legacy_plan", seal_schema="cn_native_run_end/v1")
  ref_b, rg_b = _create_cu_run(
    tmp_path,
    "b_affine",
    scenario_doc=_cu_scenario("cu_c2_n1", "cu_affine_frame"),
    target="cu_c2_n1",
    instances=1,
    cases={
      "ctx0/base": _make_observed_case("b-aff", _witness_b_affine(), outputs={"Y": _fake_sha("aff-Y")})
    },
  )
  _install_fake_regrade(monkeypatch, {(tmp_path / "runs/b_affine").resolve(): rg_b})
  index_path = tmp_path / "index.json"
  _write_json(
    index_path,
    {
      "schema": "cn_cu_gates_inputs/v1",
      "required": ["A", "B"],
      "rows": [
        {"id": "a-plan", "configuration": "A", "kind": "legacy_run", **ref_a},
        {"id": "b-aff", "configuration": "B", "kind": "cu_run", **ref_b},
      ],
    },
  )
  result = gate.evaluate(index_path)
  _assert_output_clean(result)
  assert result["verdict"] == "input_error"
  assert [r["verdict"] for r in result["rows"]] == ["input_error", "PASS"]
  assert result["rows"][1]["grade"] == "E2"


def _legacy_mutation(tmp_path: Path, mutation: str) -> dict[str, Any]:
  ref = _create_legacy_run(tmp_path, mutation)
  folder = tmp_path / ref["run"]["path"]
  output = folder / "output.bin"
  retire = folder / "retirements.jsonl"
  report = json.loads((folder / "report.json").read_bytes())
  manifest = json.loads((folder / "manifest.json").read_bytes())
  if mutation == "missing_output":
    output.unlink()
  elif mutation == "missing_retirements":
    retire.unlink()
  elif mutation == "lost_retirement":
    retire.write_bytes(b"")
  elif mutation in ("output_bit", "relabelled_output"):
    data = bytearray(output.read_bytes())
    data[-1] ^= 1
    output.write_bytes(data)
    if mutation == "relabelled_output":
      report["actual_output_sha256"] = report["expected_output_sha256"] = _sha_file(output)
  elif mutation == "relabelled_flags":
    report["observed_flags"]["rvv"] ^= 1
    report["expected_rvv_flags"] = report["observed_flags"]["rvv"]
  elif mutation == "unclosed":
    report["unclosed"] = ["outstanding"]
  elif mutation == "oracle_digest":
    manifest["oracle_sha256"] = _fake_sha("different oracle")
  elif mutation == "input_digest":
    manifest["inputs"]["MAT_A"] = manifest["inputs"]["MAT_B"]
  elif mutation == "invalid_cases":
    scenario = tmp_path / ref["scenario"]["path"]
    _write_yaml(scenario, {**yaml.safe_load(scenario.read_bytes()), "cases": [[]]})
    ref["scenario"]["sha256"] = manifest["scenario_sha256"] = _sha_file(scenario)

  # Republish both digests and the index. A stale seal must not explain the refusal.
  seal = json.loads((folder / "run_end.json").read_bytes())
  for name, body in (("report", report), ("manifest", manifest)):
    path = folder / f"{name}.json"
    _write_json(path, body)
    seal[f"{name}_sha256"] = _sha_file(path)
  _write_json(folder / "run_end.json", seal)
  ref["run"]["sha256"] = _sha_file(folder / "run_end.json")
  return {"id": mutation, "configuration": "A", "kind": "legacy_run", **ref}


def test_legacy_rechecks_raw_evidence_and_oracle(tmp_path: Path) -> None:
  expected = {
    "control": "PASS",
    "missing_output": "INCOMPLETE",
    "invalid_cases": "input_error",
    "missing_retirements": "INCOMPLETE",
    "lost_retirement": "FAIL",
    "output_bit": "FAIL",
    "relabelled_output": "FAIL",
    "relabelled_flags": "FAIL",
    "unclosed": "FAIL",
    "oracle_digest": "input_error",
    "input_digest": "input_error",
  }
  rows = [_legacy_mutation(tmp_path, name) for name in expected]
  index = tmp_path / "index.json"
  _write_json(index, {"schema": "cn_cu_gates_inputs/v1", "required": ["A"], "rows": rows})
  result = gate.evaluate(index)
  assert result["verdict"] == "input_error"
  assert {r["id"]: r["verdict"] for r in result["rows"]} == expected
  reasons = {r["id"]: " ".join(r["reasons"]) for r in result["rows"]}
  assert "output.bin" in reasons["missing_output"]
  assert "retirements.jsonl" in reasons["missing_retirements"]


# ---------------------------------------------------------------------------------------------------
# Every gate_rejects entry of perf_gates_contract_v1.yaml (one test per entry)
# ---------------------------------------------------------------------------------------------------


def test_all_contract_gate_rejects_covered(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  covered: set[str] = set()

  def run_single(
    name: str,
    *,
    extra_report: dict[str, Any] | None = None,
    outcome: Any = None,
    cases: dict[str, dict[str, Any]] | None = None,
    write_seal: bool = True,
  ) -> dict[str, Any]:
    ref, rg = _create_cu_run(
      tmp_path,
      name,
      scenario_doc=_cu_scenario("cu_c2_n3", "cu_pipeline3"),
      target="cu_c2_n3",
      instances=3,
      cases=cases or {"ctx0/base": _make_observed_case(name, _witness_pipeline())},
      extra_report=extra_report,
      write_seal=write_seal,
    )
    _install_fake_regrade(
      monkeypatch, {(tmp_path / f"runs/{name}").resolve(): rg if outcome is None else outcome}
    )
    idx = tmp_path / f"idx_{name}.json"
    _write_json(
      idx,
      {
        "schema": "cn_cu_gates_inputs/v1",
        "required": ["C"],
        "rows": [{"id": f"row-{name}", "configuration": "C", "kind": "cu_run", **ref}],
      },
    )
    res = gate.evaluate(idx)
    _assert_output_clean(res)
    return res

  # 1. truncated_window -> INCOMPLETE
  res = run_single(
    "trunc", outcome=CaptureError("INCOMPLETE", "missing, truncated or oversized JSONL record")
  )
  assert res["verdict"] == "INCOMPLETE" and any("truncated_window" in r for r in res["rows"][0]["reasons"])
  covered.add("truncated_window")

  # 2. gap_window -> INCOMPLETE
  res = run_single("gap", outcome=CaptureError("INCOMPLETE", "non-dense window at edge 5"))
  assert res["verdict"] == "INCOMPLETE" and any("gap_window" in r for r in res["rows"][0]["reasons"])
  covered.add("gap_window")

  # 3. missing_blob -> INCOMPLETE
  res = run_single(
    "blob", outcome=CaptureError("INCOMPLETE", "missing raw evidence file: passive/edges.jsonl")
  )
  assert res["verdict"] == "INCOMPLETE" and any("missing_blob" in r for r in res["rows"][0]["reasons"])
  covered.add("missing_blob")

  # 4. missing_seal -> INCOMPLETE when absent, input_error when seal disagrees
  res_abs = run_single("seal_abs", write_seal=False)
  assert res_abs["verdict"] == "INCOMPLETE"
  assert any("missing_seal" in r for r in res_abs["rows"][0]["reasons"])
  res_bad = run_single(
    "seal_bad", outcome=CaptureError("input_error", "run_end.json: report_sha256 does not match")
  )
  assert res_bad["verdict"] == "input_error"
  assert any("missing_seal" in r for r in res_bad["rows"][0]["reasons"])
  covered.add("missing_seal")

  # 5. quota_window -> INCOMPLETE
  res = run_single("quota", outcome=CaptureError("INCOMPLETE", "OVERFLOW: m_valid_lanes"))
  assert res["verdict"] == "INCOMPLETE" and any("quota_window" in r for r in res["rows"][0]["reasons"])
  covered.add("quota_window")

  # 6. debug_perturbed_run_in_normal_numbers -> FAIL (baseline with stimulus, or no base variant)
  res_inj = run_single(
    "pert_inj",
    cases={
      "ctx0/base": _make_observed_case(
        "pi", _witness_pipeline(), inject={"kind": "delay_read", "edges": 64}
      )
    },
  )
  assert res_inj["verdict"] == "FAIL" and any(
    "debug_perturbed_run_in_normal_numbers" in r for r in res_inj["rows"][0]["reasons"]
  )
  res_nobase = run_single(
    "pert_nobase",
    cases={
      "ctx0/0-delay_read": _make_observed_case("pn", _witness_pipeline(), inject={"kind": "delay_read"})
    },
  )
  assert res_nobase["verdict"] == "FAIL" and any(
    "debug_perturbed_run_in_normal_numbers" in r for r in res_nobase["rows"][0]["reasons"]
  )
  covered.add("debug_perturbed_run_in_normal_numbers")

  # 7. unregistered_threshold -> FAIL
  res = run_single("thresh", extra_report={"pre_registered_threshold": 0.5})
  assert res["verdict"] == "FAIL" and any("unregistered_threshold" in r for r in res["rows"][0]["reasons"])
  res_e3 = run_single("e3pass", extra_report={"e3": "PASS"})
  assert res_e3["verdict"] == "FAIL"
  assert any("unregistered_threshold" in r for r in res_e3["rows"][0]["reasons"])
  covered.add("unregistered_threshold")
  # 8. python_cycles_reported_as_rtl_cycles -> FAIL
  res = run_single("rtlcyc", extra_report={"rtl_cycles": 4000})
  assert res["verdict"] == "FAIL" and any(
    "python_cycles_reported_as_rtl_cycles" in r for r in res["rows"][0]["reasons"]
  )
  res_tb = run_single("tbcyc", extra_report={"cycles_timebase": "rtl_edges"})
  assert res_tb["verdict"] == "FAIL" and any(
    "python_cycles_reported_as_rtl_cycles" in r for r in res_tb["rows"][0]["reasons"]
  )
  covered.add("python_cycles_reported_as_rtl_cycles")

  assert covered == GATE_REJECTS


# ---------------------------------------------------------------------------------------------------
# Forbidden claims, row-level policy keys, pre-regrade sealed report scan, design-vs-measured
# ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("claim", sorted(FORBIDDEN_CLAIMS))
def test_every_forbidden_claim_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, claim: str) -> None:
  ref_c, rg_c = _create_cu_run(
    tmp_path,
    f"claim_{claim}",
    scenario_doc=_cu_scenario("cu_c2_n3", "cu_pipeline3"),
    target="cu_c2_n3",
    instances=3,
    cases={"ctx0/base": _make_observed_case("c-base", _witness_pipeline())},
    extra_report={claim: 1},
  )
  _install_fake_regrade(monkeypatch, {(tmp_path / f"runs/claim_{claim}").resolve(): rg_c})
  index_path = tmp_path / "index.json"
  _write_json(
    index_path,
    {
      "schema": "cn_cu_gates_inputs/v1",
      "required": ["C"],
      "rows": [{"id": "row-C", "configuration": "C", "kind": "cu_run", **ref_c}],
    },
  )
  result = gate.evaluate(index_path)
  _assert_output_clean(result)
  assert result["verdict"] == "FAIL"
  assert any(claim in r for r in result["rows"][0]["reasons"])


def test_row_level_policy_key_is_fail_while_ordinary_unknown_is_input_error(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  ref_c, rg_c = _create_cu_run(
    tmp_path,
    "c_row_policy",
    scenario_doc=_cu_scenario("cu_c2_n3", "cu_pipeline3"),
    target="cu_c2_n3",
    instances=3,
    cases={"ctx0/base": _make_observed_case("c-base", _witness_pipeline())},
  )
  _install_fake_regrade(monkeypatch, {(tmp_path / "runs/c_row_policy").resolve(): rg_c})

  # Recognized policy key on row -> FAIL (not input_error)
  idx_fmax = tmp_path / "idx_fmax.json"
  _write_json(
    idx_fmax,
    {
      "schema": "cn_cu_gates_inputs/v1",
      "required": ["C"],
      "rows": [{"id": "row-fmax", "configuration": "C", "kind": "cu_run", "fmax": 1, **ref_c}],
    },
  )
  res_fmax = gate.evaluate(idx_fmax)
  _assert_output_clean(res_fmax)
  assert res_fmax["verdict"] == "FAIL"
  assert res_fmax["rows"][0]["verdict"] == "FAIL"
  assert any("fmax" in r for r in res_fmax["rows"][0]["reasons"])

  # Threshold key on row -> FAIL unregistered_threshold
  idx_thr = tmp_path / "idx_thr.json"
  _write_json(
    idx_thr,
    {
      "schema": "cn_cu_gates_inputs/v1",
      "required": ["C"],
      "rows": [
        {"id": "row-thr", "configuration": "C", "kind": "cu_run", "pre_registered_threshold": 0.5, **ref_c}
      ],
    },
  )
  res_thr = gate.evaluate(idx_thr)
  _assert_output_clean(res_thr)
  assert res_thr["verdict"] == "FAIL"
  assert any("unregistered_threshold" in r for r in res_thr["rows"][0]["reasons"])

  # Ordinary unknown key on row -> input_error
  idx_unk = tmp_path / "idx_unk.json"
  _write_json(
    idx_unk,
    {
      "schema": "cn_cu_gates_inputs/v1",
      "required": ["C"],
      "rows": [{"id": "row-unk", "configuration": "C", "kind": "cu_run", "unknown_field": 1, **ref_c}],
    },
  )
  res_unk = gate.evaluate(idx_unk)
  _assert_output_clean(res_unk)
  assert res_unk["verdict"] == "input_error"
  assert any("unknown row key" in r for r in res_unk["rows"][0]["reasons"])


def test_sealed_report_forbidden_claim_fails_even_when_regrade_is_incomplete(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  ref_c, _ = _create_cu_run(
    tmp_path,
    "c_fmax_inc",
    scenario_doc=_cu_scenario("cu_c2_n3", "cu_pipeline3"),
    target="cu_c2_n3",
    instances=3,
    cases={"ctx0/base": _make_observed_case("c-base", _witness_pipeline())},
    extra_report={"fmax": 1.2},
  )
  _install_fake_regrade(
    monkeypatch,
    {
      (tmp_path / "runs/c_fmax_inc").resolve(): CaptureError(
        "INCOMPLETE", "missing, truncated or oversized JSONL record"
      )
    },
  )
  index_path = tmp_path / "index.json"
  _write_json(
    index_path,
    {
      "schema": "cn_cu_gates_inputs/v1",
      "required": ["C"],
      "rows": [{"id": "row-C", "configuration": "C", "kind": "cu_run", **ref_c}],
    },
  )
  result = gate.evaluate(index_path)
  _assert_output_clean(result)
  assert result["verdict"] == "FAIL"
  assert result["rows"][0]["verdict"] == "FAIL"
  assert any("fmax" in r for r in result["rows"][0]["reasons"])


def test_rvv_service_variant_declaration_allowed_but_service_claim_rejected(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  # Mere presence of rvv_service_variant as a design declaration is legal.
  ref_decl, rg_decl = _create_cu_run(
    tmp_path,
    "d_decl",
    scenario_doc=_cu_scenario("cu_c2_n3_rvv", "cu_pipeline3"),
    target="cu_c2_n3_rvv",
    instances=3,
    cases={"ctx0/base": _make_observed_case("d-decl", _witness_pipeline())},
    extra_report={"rvv_service_variant": "enhanced"},
  )
  # Service/throughput claim keyed on rvv_service_variant -> FAIL CU_DESIGN_AS_MEASURED.
  ref_claim, rg_claim = _create_cu_run(
    tmp_path,
    "d_claim",
    scenario_doc=_cu_scenario("cu_c2_n3_rvv", "cu_pipeline3"),
    target="cu_c2_n3_rvv",
    instances=3,
    cases={"ctx0/base": _make_observed_case("d-claim", _witness_pipeline())},
    extra_report={"service_claim": {"basis": "rvv_service_variant", "rvv_service_variant": "enhanced"}},
  )
  # Claim whose stated basis is a design document / variant -> FAIL CU_DESIGN_AS_MEASURED.
  ref_basis, rg_basis = _create_cu_run(
    tmp_path,
    "d_basis",
    scenario_doc=_cu_scenario("cu_c2_n3_rvv", "cu_pipeline3"),
    target="cu_c2_n3_rvv",
    instances=3,
    cases={"ctx0/base": _make_observed_case("d-basis", _witness_pipeline())},
    extra_report={"claim": "higher_fp_service", "basis": "rvv_service_variant"},
  )
  _install_fake_regrade(
    monkeypatch,
    {
      (tmp_path / "runs/d_decl").resolve(): rg_decl,
      (tmp_path / "runs/d_claim").resolve(): rg_claim,
      (tmp_path / "runs/d_basis").resolve(): rg_basis,
    },
  )

  idx_ok = tmp_path / "idx_decl.json"
  _write_json(
    idx_ok,
    {
      "schema": "cn_cu_gates_inputs/v1",
      "required": ["D"],
      "rows": [{"id": "d-decl", "configuration": "D", "kind": "cu_run", **ref_decl}],
    },
  )
  res_ok = gate.evaluate(idx_ok)
  _assert_output_clean(res_ok)
  assert res_ok["verdict"] == "PASS"
  assert res_ok["rows"][0]["grade"] == "E2"

  idx_bad = tmp_path / "idx_claim.json"
  _write_json(
    idx_bad,
    {
      "schema": "cn_cu_gates_inputs/v1",
      "required": ["D"],
      "rows": [
        {"id": "d-claim", "configuration": "D", "kind": "cu_run", **ref_claim},
        {"id": "d-basis", "configuration": "D", "kind": "cu_run", **ref_basis},
      ],
    },
  )
  res_bad = gate.evaluate(idx_bad)
  _assert_output_clean(res_bad)
  assert res_bad["verdict"] == "FAIL"
  for row in res_bad["rows"]:
    assert row["verdict"] == "FAIL"
    assert any("CU_DESIGN_AS_MEASURED" in r for r in row["reasons"])


# ---------------------------------------------------------------------------------------------------
# Legacy N/A row (A): clean vs contract CU metric / estimate / perf claim / bad seal
# ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
  "bad_report",
  [
    {"cu_metrics": {"m_fires": 96}},
    {"l_fires": 384},
    {"|L∩M∩D|": 4},
    {"estimated_mac_edges": 96},
    {"perf_verdict": "PASS"},
    {"multi_vme_utilization": 0.5},
  ],
)
def test_legacy_row_rejects_metric_estimate_or_perf_claim(
  tmp_path: Path, bad_report: dict[str, Any]
) -> None:
  ref_a = _create_legacy_run(tmp_path, "legacy_bad", extra_report=bad_report)
  index_path = tmp_path / "index.json"
  _write_json(
    index_path,
    {
      "schema": "cn_cu_gates_inputs/v1",
      "required": ["A"],
      "rows": [{"id": "row-A", "configuration": "A", "kind": "legacy_run", **ref_a}],
    },
  )
  result = gate.evaluate(index_path)
  _assert_output_clean(result)
  assert result["verdict"] == "FAIL"
  assert result["rows"][0]["grade"] == "N/A"
  assert result["rows"][0]["verdict"] == "FAIL"


def test_legacy_row_uncontrolled_or_missing_seal(tmp_path: Path) -> None:
  ref_uncontrolled = _create_legacy_run(tmp_path, "legacy_uncontrolled", controlled_completion=False)
  idx1 = tmp_path / "idx1.json"
  _write_json(
    idx1,
    {
      "schema": "cn_cu_gates_inputs/v1",
      "required": ["A"],
      "rows": [{"id": "a1", "configuration": "A", "kind": "legacy_run", **ref_uncontrolled}],
    },
  )
  res1 = gate.evaluate(idx1)
  _assert_output_clean(res1)
  assert res1["verdict"] == "input_error"

  ref_absent = _create_legacy_run(tmp_path, "legacy_absent", write_seal=False)
  idx2 = tmp_path / "idx2.json"
  _write_json(
    idx2,
    {
      "schema": "cn_cu_gates_inputs/v1",
      "required": ["A"],
      "rows": [{"id": "a2", "configuration": "A", "kind": "legacy_run", **ref_absent}],
    },
  )
  res2 = gate.evaluate(idx2)
  _assert_output_clean(res2)
  assert res2["verdict"] == "INCOMPLETE"
  assert any("missing_seal" in r for r in res2["rows"][0]["reasons"])


# ---------------------------------------------------------------------------------------------------
# Structural E2 witness negatives (E0+E1 pass, E2 fails -> grade E1, verdict FAIL)
# ---------------------------------------------------------------------------------------------------


def test_e2_structural_witness_negatives(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  ref_c, rg_c = _create_cu_run(
    tmp_path,
    "c_notriple",
    scenario_doc=_cu_scenario("cu_c2_n3", "cu_pipeline3"),
    target="cu_c2_n3",
    instances=3,
    cases={"ctx0/base": _make_observed_case("c0", _witness_pipeline(lm=8, md=10, lmd=0))},
  )
  ref_n2, rg_n2 = _create_cu_run(
    tmp_path,
    "n2_nocross",
    scenario_doc=_cu_scenario("cu_c2_n2"),
    target="cu_c2_n2",
    instances=2,
    cases={"ctx0/base": _make_observed_case("n20", _witness_n2_single())},
  )
  ref_n4, rg_n4 = _create_cu_run(
    tmp_path,
    "n4_fourway",
    scenario_doc=_cu_scenario("cu_c2_n4"),
    target="cu_c2_n4",
    instances=4,
    cases={
      "dual/base": _make_observed_case(
        "n40",
        _witness_n4_dual(all_four=[325]),
        outputs={"ctx0_Y": _fake_sha("Y0"), "ctx1_Y": _fake_sha("Y1")},
      )
    },
  )
  ref_n4_half, rg_n4_half = _create_cu_run(
    tmp_path,
    "n4_half",
    scenario_doc=_cu_scenario("cu_c2_n4"),
    target="cu_c2_n4",
    instances=4,
    cases={
      "dual/base": _make_observed_case(
        "n4h",
        _witness_n4_dual(by_context={"0": [320, 321]}),
        outputs={"ctx0_Y": _fake_sha("Y0"), "ctx1_Y": _fake_sha("Y1")},
      )
    },
  )
  bad_b = _witness_b_matrix()
  bad_b["moves"] = []
  ref_b, rg_b = _create_cu_run(
    tmp_path,
    "b_nomove",
    scenario_doc=_cu_scenario("cu_c2_n1"),
    target="cu_c2_n1",
    instances=1,
    cases={"ctx0/base": _make_observed_case("b0", bad_b, outputs={"Y": _fake_sha("Y")})},
  )
  ref_t, rg_t = _create_cu_run(
    tmp_path,
    "t_unclosed",
    scenario_doc=_w6_scenario("U4-a"),
    target="cu_c2_n3",
    instances=3,
    cases={
      "ctx0/U4-a": _make_observed_case("t0", _witness_terminal(accepted=5, stored=4), outputs={}, flags=[])
    },
  )
  ref_t_late, rg_t_late = _create_cu_run(
    tmp_path,
    "t_late",
    scenario_doc=_w6_scenario("U4-a"),
    target="cu_c2_n3",
    instances=3,
    cases={"ctx0/U4-a": _make_observed_case("tl", _witness_terminal(late_drops=1), outputs={}, flags=[])},
  )
  _install_fake_regrade(
    monkeypatch,
    {
      (tmp_path / "runs/c_notriple").resolve(): rg_c,
      (tmp_path / "runs/n2_nocross").resolve(): rg_n2,
      (tmp_path / "runs/n4_fourway").resolve(): rg_n4,
      (tmp_path / "runs/n4_half").resolve(): rg_n4_half,
      (tmp_path / "runs/b_nomove").resolve(): rg_b,
      (tmp_path / "runs/t_unclosed").resolve(): rg_t,
      (tmp_path / "runs/t_late").resolve(): rg_t_late,
    },
  )
  index_path = tmp_path / "index.json"
  _write_json(
    index_path,
    {
      "schema": "cn_cu_gates_inputs/v1",
      "required": ["B", "C", "N2", "N4", "terminal"],
      "rows": [
        {"id": "c-bad", "configuration": "C", "kind": "cu_run", **ref_c},
        {"id": "n2-bad", "configuration": "N2", "kind": "cu_run", **ref_n2},
        {"id": "n4-bad", "configuration": "N4", "kind": "cu_run", **ref_n4},
        {"id": "n4-half", "configuration": "N4", "kind": "cu_run", **ref_n4_half},
        {"id": "b-bad", "configuration": "B", "kind": "cu_run", **ref_b},
        {"id": "t-bad", "configuration": "terminal", "kind": "cu_run", **ref_t},
        {"id": "t-late", "configuration": "terminal", "kind": "cu_run", **ref_t_late},
      ],
    },
  )
  result = gate.evaluate(index_path)
  _assert_output_clean(result)
  assert result["verdict"] == "FAIL"
  assert len(result["rows"]) == 7  # no row is ever dropped
  for row in result["rows"]:
    assert row["verdict"] == "FAIL"
    assert row["grade"] == "E1"
    assert row["levels"] == {"E0": True, "E1": True, "E2": False, "E3": "NOT_EVALUATED"}


# ---------------------------------------------------------------------------------------------------
# Mislabelled configurations, spliced runs, missing required configs, unknown keys, precedence
# ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
  ("claimed_cfg", "actual_target", "actual_instances", "is_w6"),
  [
    ("C", "cu_c2_n2", 2, False),
    ("D", "cu_c2_n3", 3, False),
    ("C", "cu_c2_n3_rvv", 3, False),
    ("terminal", "cu_c2_n3", 3, False),
    ("C", "cu_c2_n3", 3, True),
    ("A", "cu_c2_n1", 1, False),
  ],
)
def test_mislabelled_configuration_is_input_error(
  tmp_path: Path,
  monkeypatch: pytest.MonkeyPatch,
  claimed_cfg: str,
  actual_target: str,
  actual_instances: int,
  is_w6: bool,
) -> None:
  if is_w6:
    scen = _w6_scenario("U4-a")
    cases = {"ctx0/U4-a": _make_observed_case("m-w6", _witness_terminal(), outputs={}, flags=[])}
  else:
    scen = _cu_scenario(actual_target)
    witness = (
      _witness_b_matrix()
      if actual_instances == 1
      else _witness_n2_dual()
      if actual_instances == 2
      else _witness_pipeline()
    )
    cases = {"ctx0/base": _make_observed_case("m-cu", witness)}
  ref, rg = _create_cu_run(
    tmp_path, "mislabeled", scenario_doc=scen, target=actual_target, instances=actual_instances, cases=cases
  )
  _install_fake_regrade(monkeypatch, {(tmp_path / "runs/mislabeled").resolve(): rg})
  index_path = tmp_path / "index.json"
  _write_json(
    index_path,
    {
      "schema": "cn_cu_gates_inputs/v1",
      "required": [],
      "rows": [{"id": "bad-label", "configuration": claimed_cfg, "kind": "cu_run", **ref}],
    },
  )
  result = gate.evaluate(index_path)
  _assert_output_clean(result)
  assert result["verdict"] == "input_error"
  assert result["rows"][0]["verdict"] == "input_error"


def test_spliced_run_scenario_digest_mismatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  # CU run: regrade_plan raises input_error when scenario digest disagrees with manifest.json.
  ref_c, _ = _create_cu_run(
    tmp_path,
    "c_spliced",
    scenario_doc=_cu_scenario("cu_c2_n3", "cu_pipeline3"),
    target="cu_c2_n3",
    instances=3,
    cases={"ctx0/base": _make_observed_case("c-base", _witness_pipeline())},
  )
  _install_fake_regrade(
    monkeypatch,
    {
      (tmp_path / "runs/c_spliced").resolve(): CaptureError(
        "input_error", "manifest.json: scenario_sha256 differs from independently recomputed digest"
      )
    },
  )
  # Legacy run: gate itself checks scenario digest against legacy manifest.json.
  ref_a_spliced = _create_legacy_run(
    tmp_path, "a_spliced", manifest_override={"scenario_sha256": _fake_sha("other-scenario")}
  )
  index_path = tmp_path / "index.json"
  _write_json(
    index_path,
    {
      "schema": "cn_cu_gates_inputs/v1",
      "required": ["A", "C"],
      "rows": [
        {"id": "row-C", "configuration": "C", "kind": "cu_run", **ref_c},
        {"id": "row-A", "configuration": "A", "kind": "legacy_run", **ref_a_spliced},
      ],
    },
  )
  result = gate.evaluate(index_path)
  _assert_output_clean(result)
  assert result["verdict"] == "input_error"
  assert [r["verdict"] for r in result["rows"]] == ["input_error", "input_error"]


def test_missing_required_configuration_and_missing_disk_ref(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  ref_b, rg_b = _create_cu_run(
    tmp_path,
    "only_b",
    scenario_doc=_cu_scenario("cu_c2_n1"),
    target="cu_c2_n1",
    instances=1,
    cases={"ctx0/base": _make_observed_case("b-base", _witness_b_matrix(), outputs={"Y": _fake_sha("Y")})},
  )
  _install_fake_regrade(monkeypatch, {(tmp_path / "runs/only_b").resolve(): rg_b})
  index_path = tmp_path / "index.json"
  _write_json(
    index_path,
    {
      "schema": "cn_cu_gates_inputs/v1",
      "required": ["B", "C", "N2", "N4", "terminal"],
      "rows": [{"id": "row-B", "configuration": "B", "kind": "cu_run", **ref_b}],
    },
  )
  result = gate.evaluate(index_path)
  _assert_output_clean(result)
  assert result["verdict"] == "INCOMPLETE"
  assert result["missing"] == ["C", "N2", "N4", "terminal"]
  assert result["rows"][0]["verdict"] == "PASS"

  # Missing library on disk -> INCOMPLETE missing_blob; digest mismatch -> input_error.
  lib = tmp_path / "libs/only_b.so"
  lib.unlink()
  res_missing = gate.evaluate(index_path)
  assert res_missing["verdict"] == "INCOMPLETE"
  assert any("missing_blob" in r for r in res_missing["rows"][0]["reasons"])

  lib.write_bytes(b"tampered-library")
  res_bad_digest = gate.evaluate(index_path)
  assert res_bad_digest["verdict"] == "input_error"


def test_index_schema_rules_and_verdict_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  ref_a = _create_legacy_run(tmp_path, "prec_a")
  ref_b, rg_b = _create_cu_run(
    tmp_path,
    "prec_b",
    scenario_doc=_cu_scenario("cu_c2_n1"),
    target="cu_c2_n1",
    instances=1,
    cases={"ctx0/base": _make_observed_case("pb", _witness_b_matrix(), outputs={"Y": _fake_sha("Y")})},
  )
  ref_c_fail, rg_c_fail = _create_cu_run(
    tmp_path,
    "prec_c_fail",
    scenario_doc=_cu_scenario("cu_c2_n3", "cu_pipeline3"),
    target="cu_c2_n3",
    instances=3,
    cases={"ctx0/base": _make_observed_case("pc", _witness_pipeline(lm=4, md=4, lmd=0))},
  )
  ref_n2_inc, _ = _create_cu_run(
    tmp_path,
    "prec_n2_inc",
    scenario_doc=_cu_scenario("cu_c2_n2"),
    target="cu_c2_n2",
    instances=2,
    cases={"dual/base": _make_observed_case("pn2", _witness_n2_dual())},
    write_seal=False,
  )
  _install_fake_regrade(
    monkeypatch,
    {(tmp_path / "runs/prec_b").resolve(): rg_b, (tmp_path / "runs/prec_c_fail").resolve(): rg_c_fail},
  )

  # FAIL dominates INCOMPLETE and missing required, with no row dropped.
  idx_fi = tmp_path / "idx_fi.json"
  _write_json(
    idx_fi,
    {
      "schema": "cn_cu_gates_inputs/v1",
      "required": ["A", "B", "C", "N2", "N4"],
      "rows": [
        {"id": "a", "configuration": "A", "kind": "legacy_run", **ref_a},
        {"id": "b", "configuration": "B", "kind": "cu_run", **ref_b},
        {"id": "c", "configuration": "C", "kind": "cu_run", **ref_c_fail},
        {"id": "n2", "configuration": "N2", "kind": "cu_run", **ref_n2_inc},
      ],
    },
  )
  res_fi = gate.evaluate(idx_fi)
  _assert_output_clean(res_fi)
  assert res_fi["verdict"] == "FAIL"
  assert res_fi["missing"] == ["N4"]
  assert [r["verdict"] for r in res_fi["rows"]] == ["PASS", "PASS", "FAIL", "INCOMPLETE"]

  # Unknown top-level key, forbidden library on legacy, missing library on cu_run,
  # duplicate id, bad config, bad kind -> all input_error, none dropped.
  lib = tmp_path / "libs/prec_b.so"
  ref_b_nolib = {k: v for k, v in ref_b.items() if k != "library"}
  idx_ie = tmp_path / "idx_ie.json"
  _write_json(
    idx_ie,
    {
      "schema": "cn_cu_gates_inputs/v1",
      "required": ["A"],
      "extra_top": True,
      "rows": [
        {
          "id": "dup",
          "configuration": "A",
          "kind": "legacy_run",
          "library": {"path": "libs/prec_b.so", "sha256": _sha_file(lib)},
          **ref_a,
        },
        {"id": "dup", "configuration": "A", "kind": "legacy_run", "unknown_field": 1, **ref_a},
        {"id": "cu-nolib", "configuration": "B", "kind": "cu_run", **ref_b_nolib},
        {"id": "bad-cfg", "configuration": "Z", "kind": "legacy_run", **ref_a},
        {"id": "bad-kind", "configuration": "A", "kind": "other_run", **ref_a},
        {"id": "legacy-as-b", "configuration": "B", "kind": "legacy_run", **ref_a},
        {"id": "c-fail", "configuration": "C", "kind": "cu_run", **ref_c_fail},
      ],
    },
  )
  res_ie = gate.evaluate(idx_ie)
  _assert_output_clean(res_ie)
  assert res_ie["verdict"] == "input_error"
  assert len(res_ie["rows"]) == 7
  assert [r["verdict"] for r in res_ie["rows"]] == [
    "input_error",
    "input_error",
    "input_error",
    "input_error",
    "input_error",
    "input_error",
    "FAIL",
  ]


# ---------------------------------------------------------------------------------------------------
# CLI exit codes: 0 PASS, 1 FAIL, 2 INCOMPLETE, 3 input_error
# ---------------------------------------------------------------------------------------------------


def test_cli_exit_codes_via_subprocess_and_main(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  ref_ok = _create_legacy_run(tmp_path, "cli_ok")
  idx_pass = tmp_path / "cli_pass.json"
  out_pass = tmp_path / "out/report_pass.json"
  _write_json(
    idx_pass,
    {
      "schema": "cn_cu_gates_inputs/v1",
      "required": ["A"],
      "rows": [{"id": "a-ok", "configuration": "A", "kind": "legacy_run", **ref_ok}],
    },
  )
  proc_pass = subprocess.run(
    [sys.executable, str(CU_GATES_SCRIPT), "--index", str(idx_pass), "--out", str(out_pass)],
    capture_output=True,
    text=True,
    check=False,
  )
  assert proc_pass.returncode == 0, proc_pass.stderr
  written = json.loads(out_pass.read_text(encoding="utf-8"))
  assert written == json.loads(proc_pass.stdout)
  _assert_output_clean(written)

  ref_fail = _create_legacy_run(tmp_path, "cli_fail", extra_report={"m_fires": 42})
  idx_fail = tmp_path / "cli_fail.json"
  _write_json(
    idx_fail,
    {
      "schema": "cn_cu_gates_inputs/v1",
      "required": ["A"],
      "rows": [{"id": "a-fail", "configuration": "A", "kind": "legacy_run", **ref_fail}],
    },
  )
  proc_fail = subprocess.run(
    [sys.executable, str(CU_GATES_SCRIPT), "--index", str(idx_fail)],
    capture_output=True,
    text=True,
    check=False,
  )
  assert proc_fail.returncode == 1
  assert json.loads(proc_fail.stdout)["verdict"] == "FAIL"

  idx_inc = tmp_path / "cli_inc.json"
  _write_json(
    idx_inc,
    {
      "schema": "cn_cu_gates_inputs/v1",
      "required": ["A", "B"],
      "rows": [{"id": "a-ok", "configuration": "A", "kind": "legacy_run", **ref_ok}],
    },
  )
  proc_inc = subprocess.run(
    [sys.executable, str(CU_GATES_SCRIPT), "--index", str(idx_inc)],
    capture_output=True,
    text=True,
    check=False,
  )
  assert proc_inc.returncode == 2
  assert json.loads(proc_inc.stdout)["verdict"] == "INCOMPLETE"

  idx_err = tmp_path / "cli_err.json"
  _write_json(idx_err, {"schema": "cn_cu_gates_inputs/v1", "required": ["A"], "bogus": 1, "rows": []})
  proc_err = subprocess.run(
    [sys.executable, str(CU_GATES_SCRIPT), "--index", str(idx_err)],
    capture_output=True,
    text=True,
    check=False,
  )
  assert proc_err.returncode == 3
  assert json.loads(proc_err.stdout)["verdict"] == "input_error"

  matrix_index, _ = _build_full_matrix(tmp_path / "matrix", monkeypatch)
  out_matrix = tmp_path / "matrix/gate_report.json"
  assert gate.main(["--index", str(matrix_index), "--out", str(out_matrix)]) == 0
  _assert_output_clean(json.loads(out_matrix.read_text(encoding="utf-8")))


def _test_ledger(root: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[dict, dict, dict]:
  """Test signatures and planned sessions only. No actual target or measurement approval."""
  from hardware.coral_nexus.verification.checkers import (
    cu_gate_functional_v2 as functional,
    cu_gate_samples_v2 as samples,
    cu_gate_subject_v2 as subject,
  )
  from hardware.coral_nexus.verification.checkers.cu_gate_files_v2 import digest
  from hardware.coral_nexus.verification.checkers.test_cu_gate_review_v2 import signed_index
  from pipeline_validator.package.binding_ir import canonical

  policies = {k: canonical(v) for k, v in subject.scope().items()}
  h = CU_GATES_SCRIPT.parents[1]
  proposal = h / "configs/cu_c2_n3_rvv.yaml"
  policies.update(
    requirements=(
      h.parents[1] / "design/coral_nexus_tile/Coral_Nexus_Tile_Compute_Utilization_Requirements.md"
    ).read_bytes(),
    d_authorization=canonical(
      {
        "schema": "cn_cu_d_authorization/v2",
        "decision": "APPROVED",
        "target": "cu_c2_n3_rvv",
        "target_sha256": _sha_file(proposal),
        "capabilities_sha256": yaml.safe_load(proposal.read_bytes())["capabilities_sha256"],
        "service_budget_sha256": _fake_sha("test-budget"),
      }
    ),
  )
  index, trust = signed_index(root, monkeypatch, policies)
  identity = {k: trust[k] for k in ("batch", "launch_nonce", "subject_sha256", "registration_sha256")}
  enrolled = {
    key: identity
    | {
      "setup_sha256": digest([key, "test-only"]),
      "runs": {name: digest([key, name])[:32] for name in spec["runs"]},
    }
    for key, spec in functional.requirements()["rows"].items()
  }
  planned = [
    samples.coordinates(key) | {f"{m}_run": digest([key, m])[:32] for m in ("normal", "passive")}
    for key in samples.required()
  ]
  launch = {
    "schema": "cn_cu_enrollment/v2",
    **identity,
    "approved_at": trust["approved_at"],
    "launch_at": trust["launch_at"],
    "functional": enrolled,
    "samples": planned,
    "inventory": {},
    "calibration": {},
  }
  index["samples"] = [r | {"status": "captured", "members": {}} for r in planned]
  index["functional"] = {k: v | {"members": {}} for k, v in enrolled.items()}
  return index, trust, launch


def _closed(root: Path, index: dict, trust: dict, launch: dict) -> Path:
  from hardware.coral_nexus.verification.checkers.cu_gate_files_v2 import digest
  from pipeline_validator.package.binding_ir import canonical

  path = root / "index.json"
  (root / "enrollment.json").write_bytes(canonical(launch))
  index["enrollment"]["sha256"] = trust["enrollment_sha256"] = digest(launch)
  trust["evidence_sha256"] = digest(index)
  _write_json(path, index)
  return path


def test_v2_dispatch_requires_non_runner_authority_and_rejects_v1_thresholds(tmp_path: Path) -> None:
  idx = tmp_path / "index.json"
  _write_json(
    idx,
    {"schema": "cn_cu_gates_inputs/v2", "approved": True, "subject_sha256": _fake_sha("me"), "e3": "PASS"},
  )
  before = idx.read_bytes()
  p = subprocess.run(
    [sys.executable, str(CU_GATES_SCRIPT), "--index", str(idx)], capture_output=True, text=True
  )
  result = json.loads(p.stdout)
  assert p.returncode == 3 and result["schema"] == "cn_cu_gates/v2" and result["verdict"] == "input_error"
  assert (
    not result["threshold_evaluated"] and result["e3"] == "NOT_EVALUATED" and idx.read_bytes() == before
  )
  _write_json(
    idx,
    {
      "schema": "cn_cu_gates_inputs/v1",
      "rows": [],
      "required": [],
      "registration": {},
      "threshold": [1, 10],
    },
  )
  legacy = gate.evaluate(idx)
  assert legacy["schema"] == "cn_cu_gates/v1" and legacy["verdict"] == "input_error"
  assert legacy["e3"] == "NOT_EVALUATED"


def test_v2_signed_design_intent_is_not_physical_authorization(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  index, trust, launch = _test_ledger(tmp_path, monkeypatch)
  pending = gate.evaluate(_closed(tmp_path, index, trust, launch))
  assert (
    pending["verdict"] == "input_error"
    and "distinct independently approved" in pending["errors"][0]["reason"]
  )
  assert pending["e3"] == "NOT_EVALUATED" and len(pending["rows"]) == 258
  assert not any(r["verdict"] == "PASS" for r in pending["rows"])


def test_v2_erasing_a_required_sample_never_changes_the_denominator(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  index, trust, launch = _test_ledger(tmp_path, monkeypatch)
  path = _closed(tmp_path, index, trust, launch)
  wanted = index["samples"].pop()
  _write_json(path, index)
  result = gate.evaluate(path)
  assert result["verdict"] == "input_error" and "measurement close" in result["errors"][0]["reason"]
  result = gate.evaluate(_closed(tmp_path, index, trust, launch))
  assert result["verdict"] == "INCOMPLETE" and result["e3"] == "NOT_EVALUATED"
  assert result["required_pairs"] == 258 == len(result["rows"])
  assert result["rows"][-1]["normal_run"] == wanted["normal_run"]
  assert result["rows"][-1]["reason"] == "missing required sample"
  index["samples"][0]["status"] = "failed"
  result = gate.evaluate(_closed(tmp_path, index, trust, launch))
  assert result["verdict"] == "FAIL" and result["rows"][0]["state"] == "failed"
  assert len(result["errors"]) == 2 and not result["threshold_evaluated"]
  launch["samples"].pop()
  result = gate.evaluate(_closed(tmp_path, index, trust, launch))
  assert result["verdict"] == "INCOMPLETE" and "missing required row" in result["errors"][0]["reason"]


@pytest.mark.parametrize(
  ("change", "reason"),
  [
    ("old_batch", "launch subject"),
    ("warm_swap", "sample identity"),
    ("nonce_reuse", "reused mode"),
    ("forged_gain", "sample fields"),
    ("aliased_rep", "invalid sample key"),
    ("duplicate", "duplicate measurement"),
    ("debug", "invalid close record"),
    ("e3_status", "invalid close record"),
    ("functional_as_perf", "reused functional session"),
  ],
)
def test_v2_resealed_invalid_measurement_is_not_scored(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str, reason: str
) -> None:
  index, trust, launch = _test_ledger(tmp_path, monkeypatch)
  first = index["samples"][0]
  if change == "old_batch":
    launch["batch"] = "f" * 32
  elif change == "warm_swap":
    first["normal_run"] = index["samples"][3]["normal_run"]
  elif change == "nonce_reuse":
    first["passive_run"] = launch["samples"][0]["passive_run"] = first["normal_run"]
  elif change == "forged_gain":
    first["throughput_gain"] = [100, 1]
  elif change == "aliased_rep":
    first["repetition"] = True
  elif change == "duplicate":
    index["samples"].append(first)
  elif change == "debug":
    first["status"] = "perturbed"
  elif change == "e3_status":
    first["status"] = "PASS"
  else:
    launch["functional"]["quota"]["runs"]["normal"] = first["passive_run"]
  result = gate.evaluate(_closed(tmp_path, index, trust, launch))
  assert result["verdict"] == "input_error" and reason in result["errors"][0]["reason"]
  assert result["e3"] == "NOT_EVALUATED" and "performance" not in result


def test_v2_canonical_evidence_path_cannot_alias_a_different_run(tmp_path: Path) -> None:
  from hardware.coral_nexus.verification.checkers.cu_gate_files_v2 import ref

  target = tmp_path / "inputs.json"
  target.write_bytes(b"{}")
  path = tmp_path / "unrelated"
  path.mkdir()
  (path / "nested").symlink_to(tmp_path, target_is_directory=True)
  for name in (str(target), "unrelated/nested/inputs.json", "unrelated/../inputs.json", "./inputs.json"):
    with pytest.raises(CaptureError, match="input_error"):
      ref(tmp_path, {"path": name, "sha256": _sha_file(target)})


@pytest.mark.parametrize(
  ("change", "reason"),
  [
    ("generation", "changed owner"),
    ("old_txn", "non-live"),
    ("duplicate", "duplicate"),
    ("dropped", "unbalanced"),
    ("released", "unbalanced"),
    ("premature", "FINAL acknowledgement"),
    ("demoted", "FINAL acknowledgement"),
  ],
)
def test_v2_charges_keep_the_peer_until_completion(change: str, reason: str) -> None:
  from hardware.coral_nexus.verification.checkers.cu_gate_samples_v2 import _reservation_ledger

  def frame(kind: str, txn: int, stage: str = "") -> dict:
    fields: dict = {"txn_id": txn}
    if stage:
      fields.update(
        ack_for_message_type=stage, outcome="COMPENSATED" if stage == "TICKET_ROLLBACK" else "ACCEPTED"
      )
    return {"type": kind, "fields": fields}

  # 10 was paid and compensated. 11 and 12 have both issued FINAL before either ACK.
  owners = {i: {"ctx_slot": i, "ctx_generation": 3, "task_key": {"dispatch_ordinal": i}} for i in (0, 1)}
  messages = []
  for txn in (10, 11, 12):
    messages.extend([frame("ACK", txn, "TASK_PLAN"), frame("TASK_COMMIT", txn)])
    if txn == 10:
      messages.append(frame("ACK", txn, "TICKET_ROLLBACK"))
  for txn in (11, 12):
    messages.append(frame("TASK_COMMIT_FINAL", txn))
  for txn in (11, 12):
    messages.append(frame("ACK", txn, "TASK_COMMIT_FINAL"))
  for i in (0, 1):
    messages.append({"type": "TASK_COMPLETION", "fields": {"dispatch_ordinal": i}})
  journal = {
    "tickets": [{"txn_id": k, "task_key": owners[i]["task_key"]} for k, i in ((10, 0), (11, 0), (12, 1))],
    "messages": messages,
  }
  left: dict = {"txn_id": 11, "owner": owners[0], "state": "accepted"}
  right: dict = {"txn_id": 12, "owner": owners[1], "state": "accepted"}
  snapshots: list[dict] = [
    {
      "tile_id": 0,
      "reserves": 3,
      "releases": 1,
      "holders": [left.copy(), right | {"state": "final_commit"}],
    },
    {"tile_id": 0, "reserves": 3, "releases": 1, "holders": [left, right]},
  ]
  _reservation_ledger(journal, owners, snapshots)
  if change == "generation":
    left["owner"] = owners[0] | {"ctx_generation": 4}
  elif change == "old_txn":
    left["txn_id"] = 10
  elif change == "duplicate":
    snapshots[1]["holders"][0] = right.copy()
  elif change == "dropped":
    snapshots[1].update(holders=[right], reserves=2)
  elif change == "released":
    snapshots[1].update(holders=[right], releases=2)
  elif change == "premature":
    snapshots[0]["holders"][1]["state"] = "accepted"
  else:
    left["state"] = "final_commit"
  with pytest.raises(CaptureError, match=reason) as exc:
    _reservation_ledger(journal, owners, snapshots)
  assert exc.value.verdict == "FAIL"
