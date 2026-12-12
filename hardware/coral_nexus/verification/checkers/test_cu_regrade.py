"""Hermetic tests for offline cn_cu_onetile/v1 regrade (seal, digests, controls, verdicts)."""

from __future__ import annotations

import hashlib
import json
import shutil
import struct
import sys
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from hardware.coral_nexus.verification.checkers import cu_regrade
from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.contracts import cu_perf_observation_v1 as obs
from pipeline_validator.cosim import abi, cu_launch
from pipeline_validator.cosim.cu_capture import evidence_digests, file_sha256
from pipeline_validator.cosim.run import REPO_ROOT


def _write_json(path: Path, payload: Any) -> str:
  path.parent.mkdir(parents=True, exist_ok=True)
  data = (json.dumps(payload, sort_keys=True, indent=2) + "\n").encode()
  path.write_bytes(data)
  return hashlib.sha256(data).hexdigest()


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> str:
  path.parent.mkdir(parents=True, exist_ok=True)
  data = "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows).encode()
  path.write_bytes(data)
  return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class _FakeCase:
  inputs: dict[str, bytes]
  outputs: dict[str, bytes]
  vme_flags: int = 0
  rvv_flags: int = 1
  pairs: int = 0
  blocks: int = 0
  inplace: bool = False


def _owner(ctx: int, dispatch: int = 0) -> dict[str, Any]:
  return {
    "ctx_generation": 0,
    "ctx_slot": ctx,
    "task_key": {
      "context_handle": 0,
      "dispatch_ordinal": dispatch,
      "launch_generation": 0,
      "root_launch_generation": 0,
      "task_id": 0,
    },
    "tile_id": 0,
  }


def _admission(ctx: int, dispatch: int = 0) -> dict[str, Any]:
  return {
    "owner": _owner(ctx, dispatch),
    "frame_generation": 1,
    "bindings": [
      {
        "binding_bytes": 32,
        "binding_generation": 1,
        "binding_id": 1 + 2 * ctx,
        "binding_offset": 0,
        "bytes": 32,
        "desc_index": 0,
        "dir_in": 1,
        "frame_offset": 0,
        "readable": 1,
        "writable": 0,
      },
      {
        "binding_bytes": 32,
        "binding_generation": 1,
        "binding_id": 2 + 2 * ctx,
        "binding_offset": 0,
        "bytes": 32,
        "desc_index": 1,
        "dir_in": 0,
        "frame_offset": 1024,
        "readable": 0,
        "writable": 1,
      },
    ],
  }


def _capacity_services(
  admissions: list[dict[str, Any]],
  *,
  pairs: int,
  target_sha: str,
  package_hash: str,
  multi: bool,
  text_bytes: int,
) -> dict[str, Any]:
  count = len(admissions)
  holders = [
    {
      "am_payload_bytes": 2048,
      "owner": adm["owner"],
      "package_hash": package_hash,
      "pairs": pairs,
      "program_epoch": 0,
      "program_id": 1,
      "state": "accepted",
      "terminal_records": 6,
      "txn_id": idx + 1,
      "version": 1,
    }
    for idx, adm in enumerate(admissions)
  ]
  admitted = [
    {
      "holders": holders[: idx + 1],
      "pair_capacity": pairs * count,
      "releases": 0,
      "reserves": idx + 1,
      "target_sha256": target_sha,
      "task_limit": pairs,
      "terminal_capacity": 10 + 2 * count,
      "tile_id": 0,
      "used_pairs": pairs * (idx + 1),
      "used_terminals": 6 * (idx + 1),
    }
    for idx in range(count)
  ]
  closed = {
    "holders": [],
    "pair_capacity": pairs * count,
    "releases": count,
    "reserves": count,
    "target_sha256": target_sha,
    "task_limit": pairs,
    "terminal_capacity": 10 + 2 * count,
    "tile_id": 0,
    "used_pairs": 0,
    "used_terminals": 0,
  }
  out: dict[str, Any] = {"capacity": {"admitted": admitted, "closed": closed}}
  if multi:
    out["private_l2"] = [
      {
        "allocation_id": f"alloc-{adm['owner']['ctx_slot']}-{b['binding_id']}",
        "backing_id": f"backing-{adm['owner']['ctx_slot']}-{b['binding_id']}",
        "binding_id": b["binding_id"],
        "ctx_generation": adm["owner"]["ctx_generation"],
        "ctx_slot": adm["owner"]["ctx_slot"],
        "generation": b["binding_generation"],
      }
      for adm in admissions
      for b in adm["bindings"]
    ]
    out["program"] = {
      "admitted": [
        {
          "bytes_served": text_bytes,
          "epoch": 0,
          "owner": adm["owner"],
          "ready_seq": 10 + idx,
          "refs": idx + 1,
          "slot_address": 0,
        }
        for idx, adm in enumerate(admissions)
      ],
      "releases": count,
    }
    out["task_events"] = []
  return out


def _retire_row(ctx: int, pc: int, insn: int, edge: int = 1, lane: int = 0) -> dict[str, Any]:
  words = [0] * len(abi.CN_RETIRE_WORD_NAMES)
  words[abi.CN_RETIRE_WORD_NAMES.index("ctx_slot")] = ctx
  words[abi.CN_RETIRE_WORD_NAMES.index("pc")] = pc
  words[abi.CN_RETIRE_WORD_NAMES.index("instruction")] = insn
  return {"tile": 0, "lane": lane, "edge_ordinal": edge, "words": words}


def _write_framed_edges(
  passive: Path, manifest_sha: str, *, first_edge: int, last_edge: int, instances: int
) -> dict[str, Any]:
  request = {
    "run": manifest_sha,
    "max_edges": 1000,
    "max_edge_records": 4000,
    "max_row_bytes": 4096,
    "max_total_bytes": 1 << 20,
  }
  _write_json(passive / "request.json", request)
  bounds = obs.CaptureSession(manifest_sha).negotiate(request)
  header = {
    "schema": obs.STREAM_SCHEMA,
    "run_identity_digest": manifest_sha,
    "capture_request_digest": bounds["request_sha256"],
  }
  rows: list[dict[str, Any]] = [header]
  records = 0
  for edge in range(first_edge, last_edge + 1):
    for inst in range(instances):
      rows.append(
        {
          "edge": edge,
          "run": manifest_sha,
          "tile": 0,
          "instance": inst,
          "phase_generation": 0,
          "owner": None,
        }
      )
      records += 1
  rows.append({"complete": True, "records": records})
  _write_jsonl(passive / "edges.jsonl", rows)
  return request


def _reseal(
  out: Path, *, manifest: dict[str, Any] | None = None, report: dict[str, Any] | None = None
) -> None:
  if manifest is not None:
    _write_json(out / "manifest.json", manifest)
  if report is not None:
    _write_json(out / "report.json", report)
  _write_json(
    out / "run_end.json",
    {
      "schema": cu_regrade.RUN_END_SCHEMA,
      "verdict": "PASS",
      "report_sha256": file_sha256(out / "report.json"),
      "manifest_sha256": file_sha256(out / "manifest.json"),
    },
  )


def _setup_n1_env(
  tmp_path: Path,
  monkeypatch: pytest.MonkeyPatch,
  *,
  inject_items: list[dict[str, Any]] | None = None,
  build_nonce: str = "build-1",
) -> tuple[Path, Path, Path, dict[str, Any]]:
  """Build a complete, genuinely sealed N=1 run directory and patch only heavy compile/build hooks."""
  build_dir = tmp_path / f"build-{build_nonce}"
  (build_dir / "work").mkdir(parents=True, exist_ok=True)
  library = build_dir / "libcn_cosim.so"
  library.write_bytes(f"fake-so-{build_nonce}".encode())
  lib_sha = file_sha256(library)
  _write_json(build_dir / "build_meta.json", {"library_sha256": lib_sha, "build_id": build_nonce})
  _write_json(
    build_dir / "work/materialize_manifest.json",
    {"sources": {"coralnpu": {"archive_sha256": "a" * 64}}, "work_tree_digest": "b" * 64},
  )

  pkg_root = tmp_path / "packages"
  for slot in ("A", "B"):
    (pkg_root / slot).mkdir(parents=True, exist_ok=True)
    (pkg_root / slot / "image.elf").write_bytes(f"elf-{slot}".encode())
  progress_doc = {"event_incarnations": {"0": 2}, "effective_forms": {"add": 1}}
  _write_json(pkg_root / "A/cu_progress.json", progress_doc)
  _write_json(pkg_root / "B/cu_progress.json", progress_doc)
  (pkg_root / "release.yaml").write_text("schema: fake_release/v1\n")

  oracle_path = tmp_path / "cu_oracle.yaml"
  oracle_path.write_text("schema: cn_cu_oracle/v1\n")

  config_path = REPO_ROOT / "hardware/coral_nexus/configs/cu_c2_n1.yaml"
  target = yaml.safe_load(config_path.read_bytes())

  inject_list = (
    [{"mode": "ctx0", "kind": "missing_policy"}, {"mode": "ctx0", "kind": "stale_generation"}]
    if inject_items is None
    else inject_items
  )
  scenario_doc: dict[str, Any] = {
    "schema": "cn_cu_onetile/v1",
    "case": "cu_affine_frame",
    "target": "cu_c2_n1",
    "package_root": str(pkg_root),
    "oracle_scenario": str(oracle_path),
    "modes": ["ctx0"],
    "max_cycles": 5000,
    "carrier": "dynamic_range",
    "bindings": [
      {
        "binding": "X",
        "frame_view": "l1:0",
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 0,
        "byte_length": 32,
      },
      {
        "binding": "Y",
        "frame_view": "l1:1",
        "direction": "frame_to_l2",
        "l2_offset": 0,
        "frame_offset": 1024,
        "byte_length": 32,
      },
    ],
    "inject": inject_list,
  }
  scenario_path = tmp_path / "scenario.yaml"
  scenario_path.write_text(yaml.safe_dump(scenario_doc, sort_keys=False))

  insn = 0x00000013  # addi x0, x0, 0
  text_bytes = struct.pack("<I", insn)
  package_hash = "c" * 64
  kernel = {
    "ins": [{"handle": "x", "external": "X"}],
    "outs": [{"handle": "y", "external": "Y"}],
    "cu_progress": {"sha256": "d" * 64},
    "setup_policy": {
      "task_pairs": 1,
      "frame_bytes": 4096,
      "bindings": [{"name": "X", "byte_length": 32}, {"name": "Y", "byte_length": 32}],
      "actions": [{"kind": "move", "binding": 0, "byte_length": 32, "event": 0}],
    },
  }
  setup = SimpleNamespace(
    program_epoch=0,
    slot_address=0,
    text_bytes=len(text_bytes),
    package_hash=bytes.fromhex(package_hash),
    program_id=1,
    program_version=1,
  )
  fake_image = SimpleNamespace(
    text=text_bytes,
    package_hash=package_hash,
    view={"image": {"link_layout": {"text_base": 0x1000}}, "binding_manifest": {"kernels": [kernel]}},
    to_dict=lambda: {"binding_manifest": {"kernels": [kernel]}},
  )
  fake_program = SimpleNamespace(
    target=target,
    slot="A",
    setup=setup,
    image=fake_image,
    release=SimpleNamespace(scenario={"name": "cu_affine_frame"}),
    program=SimpleNamespace(source_hash="e" * 64),
    entry=SimpleNamespace(),
    bindings={
      "X": SimpleNamespace(base_iova=0x2000, size_bytes=32, permissions="r"),
      "Y": SimpleNamespace(base_iova=0x3000, size_bytes=32, permissions="w"),
    },
  )
  oracle_case = _FakeCase(inputs={"X": b"\x01" * 32}, outputs={"Y": b"\x02" * 32}, vme_flags=0, rvv_flags=1)

  monkeypatch.setattr(cu_launch, "resolve_plan", lambda _doc: (pkg_root, oracle_path))
  monkeypatch.setattr(
    cu_launch, "verify_exec_receipt", lambda lib, *, target=None: {"library_sha256": file_sha256(Path(lib))}
  )
  monkeypatch.setattr(cu_launch, "compile_cu", lambda *_a, **_kw: fake_program)
  monkeypatch.setattr(cu_launch, "check_bindings", lambda *_a, **_kw: None)
  monkeypatch.setattr(cu_launch, "task_inputs", lambda *_a, **_kw: oracle_case.inputs)
  monkeypatch.setattr(cu_launch, "report_digest", lambda _p: "d" * 64)
  monkeypatch.setattr(
    cu_regrade, "collect_dispatches", lambda _entry: [(0, None, SimpleNamespace(context_id=0))]
  )
  monkeypatch.setattr(cu_regrade, "check_reservation", lambda *_a, **_kw: None)
  monkeypatch.setitem(sys.modules, "cu_scenarios", SimpleNamespace(load_case=lambda _p, _c: oracle_case))

  # Stub check_n1 and check_execution while keeping real read_pair, read_framed_rows,
  # grade_n1, check_retirements, grade_output, check_admissions and all seal/digest checks.
  def fake_check_n1(
    rows: list[dict[str, Any]], admissions: list[dict[str, Any]], *, work: dict, outcome: str
  ):
    if outcome == "fault":
      return {
        "frame_bases": {0: 0x10000},
        "pairs": 0,
        "mac_edges": {0: []},
        "counts": {"transport_events": 0},
        "actions": [],
        "vectors": [],
        "holds": [],
        "phases": [],
        "helpers": [
          {"stage": "fault", "action": 0, "op_seq": 9, "edge": 2, "owner": admissions[0]["owner"]}
        ],
      }
    return {
      "frame_bases": {0: 0x10000},
      "pairs": 0,
      "mac_edges": {0: []},
      "counts": {"transport_events": 2},
      "actions": [{"stage": "submit"}],
      "vectors": [{"stage": "request"}],
      "holds": [],
      "phases": [{"index": 0, "edge": 1}, {"index": 1, "edge": 2}],
      "helpers": [],
    }

  positive_witness = {
    "owner": _owner(0),
    "input_released": 1,
    "output_ready": 2,
    "moves": [],
    "blocks": [{"block": 0, "output_move_key": 1}],
    "overlap": None,
    "requests": [],
  }
  monkeypatch.setattr(cu_regrade, "check_n1", fake_check_n1)
  monkeypatch.setattr(cu_regrade, "check_execution", lambda *_a, **_kw: deepcopy(positive_witness))

  # Construct the sealed run directory using CuSchedule itself.
  out = tmp_path / f"run-{build_nonce}"
  schedule = cu_launch.CuSchedule(scenario_doc, scenario_path, config_path, library, 1)
  launch = schedule.compile("ctx0")
  runs_report: dict[str, Any] = {}

  for name, inject in cu_launch.stimuli(scenario_doc, launch.kernel, "ctx0"):
    key = f"ctx0/{name}"
    dest = out / key
    if inject.get("kind") == "missing_policy":
      rep = {
        "kind": "missing_policy",
        "drive_rc": abi.CN_ERR_STATE,
        "posedge_count": 0,
        "verdict": "REJECTED_BEFORE_DRIVE",
      }
      _write_json(dest / "report.json", rep)
      runs_report[key] = rep
      continue

    rejected = inject.get("kind") in cu_regrade.REJECT_KINDS
    adm = [_admission(0)]
    identity = schedule.identity("ctx0", launch, inject)
    retire_rows = [_retire_row(0, 0x1000, insn, edge=1, lane=0)]
    outputs_bytes = {} if rejected else oracle_case.outputs
    outputs_sha = {k: hashlib.sha256(v).hexdigest() for k, v in outputs_bytes.items()}
    flags = [] if rejected else [{"ctx_slot": 0, "ctx_generation": 0, "vme": 0, "rvv": 1}]
    faults = [{"code": "INVALID_DESCRIPTOR", "aux0": 9, "tile_id": 0, "context_id": 0}] if rejected else []
    cap_svc = _capacity_services(
      adm,
      pairs=1,
      target_sha=target["capabilities_sha256"],
      package_hash=package_hash,
      multi=False,
      text_bytes=len(text_bytes),
    )
    delay_edges = inject.get("edges", 0)
    delays = [{"first": 10, "release": 10 + delay_edges, "segment": 1}] if delay_edges else []
    withheld = delay_edges if delay_edges else 0
    services = cap_svc | {
      "requests": [],
      "delays": delays,
      "withheld": withheld,
      "faults": faults,
      "retirements": len(retire_rows),
      "residual_pending": [],
      "unclosed": [],
      "cycles": 42,
    }
    window = {
      "admissions": adm,
      "first_edge": 1,
      "status": {"0": {"posedge_count": 2, "retire_records": len(retire_rows)}},
      "group_end_cycle": 42,
      "flags": flags,
      "outputs": outputs_sha,
      "closed": True,
      "incomplete": None,
    }
    for run_mode, nonce in (("normal", f"nonce-n-{name}"), ("passive", f"nonce-p-{name}")):
      run_dir = dest / run_mode
      run_dir.mkdir(parents=True, exist_ok=True)
      m_sha = _write_json(
        run_dir / "manifest.json", identity | {"mode": run_mode, "nonce": nonce, "admissions": adm}
      )
      _write_json(run_dir / "window.json", window)
      _write_json(run_dir / "services.json", services)
      _write_jsonl(run_dir / "retirements.jsonl", retire_rows)
      for out_name, payload in outputs_bytes.items():
        (run_dir / f"{out_name}.bin").write_bytes(payload)
      if run_mode == "passive":
        _write_framed_edges(run_dir, m_sha, first_edge=1, last_edge=2, instances=1)

    fault_event = {"stage": "fault", "action": 0, "op_seq": 9, "edge": 2, "owner": adm[0]["owner"]}
    witness = {"rejected": fault_event, "faults": faults} if rejected else deepcopy(positive_witness)
    case_report = {
      "verdict": "PASS",
      "witnesses": witness,
      "retirements": len(retire_rows),
      "cycles": 42,
      "withheld": withheld,
      "outputs": outputs_sha,
      "flags": flags,
      "edges_sha256": file_sha256(dest / "passive/edges.jsonl"),
      "evidence_sha256": evidence_digests(dest),
    }
    _write_json(dest / "report.json", case_report)
    runs_report[key] = case_report

  top_manifest = {
    "scenario_sha256": file_sha256(scenario_path),
    "library_sha256": lib_sha,
    "config_sha256": file_sha256(config_path),
    "release_sha256": file_sha256(pkg_root / "release.yaml"),
    "oracle_sha256": file_sha256(oracle_path),
  }
  top_report = {"verdict": "PASS", "runs": runs_report}
  _reseal(out, manifest=top_manifest, report=top_report)
  return scenario_path, out, library, top_report


def test_regrade_plan_passes_n1_with_missing_policy_and_rejected_descriptor(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  scenario, out, library, _ = _setup_n1_env(tmp_path, monkeypatch)
  result = cu_regrade.regrade_plan(scenario, out, library=library)
  assert result["schema"] == "cn_cu_regrade/v1"
  assert result["verdict"] == "PASS"
  assert result["target"] == "cu_c2_n1"
  assert result["instances"] == 1
  assert result["report_sha256"] == file_sha256(out / "report.json")
  assert result["manifest_sha256"] == file_sha256(out / "manifest.json")
  assert set(result["cases"]) == {"ctx0/base", "ctx0/0-missing_policy", "ctx0/1-stale_generation"}
  base = result["cases"]["ctx0/base"]
  assert base["cycles"] == 42
  assert base["retirements"] == 1
  assert base["edges_sha256"] == file_sha256(out / "ctx0/base/passive/edges.jsonl")
  assert base["evidence_sha256"] == evidence_digests(out / "ctx0/base")
  assert result["cases"]["ctx0/0-missing_policy"]["evidence_sha256"] == {}
  assert result["cases"]["ctx0/0-missing_policy"]["verdict"] == "REJECTED_BEFORE_DRIVE"
  assert result["cases"]["ctx0/1-stale_generation"]["witnesses"]["rejected"]["stage"] == "fault"


def test_seal_missing_run_end_is_incomplete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  scenario, out, library, _ = _setup_n1_env(tmp_path, monkeypatch)
  (out / "run_end.json").unlink()
  with pytest.raises(CaptureError) as exc:
    cu_regrade.regrade_plan(scenario, out, library=library)
  assert exc.value.verdict == "INCOMPLETE"
  assert "run_end.json" in str(exc.value)


def test_seal_incomplete_marker_is_incomplete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  scenario, out, library, _ = _setup_n1_env(tmp_path, monkeypatch)
  _write_json(out / "incomplete.json", {"verdict": "INCOMPLETE", "reason": "timeout"})
  with pytest.raises(CaptureError) as exc:
    cu_regrade.regrade_plan(scenario, out, library=library)
  assert exc.value.verdict == "INCOMPLETE"
  assert "incomplete.json" in str(exc.value)


@pytest.mark.parametrize("bad_schema", ["cn_cu_run_end/v0", None, 123])
def test_seal_wrong_schema_is_input_error(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_schema: Any
) -> None:
  scenario, out, library, _ = _setup_n1_env(tmp_path, monkeypatch)
  seal = json.loads((out / "run_end.json").read_text())
  if bad_schema is None:
    del seal["schema"]
  else:
    seal["schema"] = bad_schema
  _write_json(out / "run_end.json", seal)
  with pytest.raises(CaptureError) as exc:
    cu_regrade.regrade_plan(scenario, out, library=library)
  assert exc.value.verdict == "input_error"
  assert "schema" in str(exc.value)


@pytest.mark.parametrize("field", ["report_sha256", "manifest_sha256"])
def test_seal_wrong_digest_is_input_error(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
  scenario, out, library, _ = _setup_n1_env(tmp_path, monkeypatch)
  seal = json.loads((out / "run_end.json").read_text())
  seal[field] = "0" * 64
  _write_json(out / "run_end.json", seal)
  with pytest.raises(CaptureError) as exc:
    cu_regrade.regrade_plan(scenario, out, library=library)
  assert exc.value.verdict == "input_error"
  assert field in str(exc.value)


@pytest.mark.parametrize(("verdict", "expected"), [("FAIL", "FAIL"), ("INCOMPLETE", "INCOMPLETE")])
def test_seal_non_pass_verdict(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verdict: str, expected: str
) -> None:
  scenario, out, library, _ = _setup_n1_env(tmp_path, monkeypatch)
  seal = json.loads((out / "run_end.json").read_text())
  seal["verdict"] = verdict
  _write_json(out / "run_end.json", seal)
  with pytest.raises(CaptureError) as exc:
    cu_regrade.regrade_plan(scenario, out, library=library)
  assert exc.value.verdict == expected


@pytest.mark.parametrize(
  "field", ["scenario_sha256", "library_sha256", "config_sha256", "release_sha256", "oracle_sha256"]
)
def test_manifest_wrong_digest_is_input_error(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
  scenario, out, library, _ = _setup_n1_env(tmp_path, monkeypatch)
  manifest = json.loads((out / "manifest.json").read_text())
  manifest[field] = "f" * 64
  _reseal(out, manifest=manifest)
  with pytest.raises(CaptureError) as exc:
    cu_regrade.regrade_plan(scenario, out, library=library)
  assert exc.value.verdict == "input_error"
  assert field in str(exc.value)


@pytest.mark.parametrize("edit_case_report", [False, True])
def test_published_witness_edited_in_report_is_fail(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch, edit_case_report: bool
) -> None:
  scenario, out, library, top_report = _setup_n1_env(tmp_path, monkeypatch)
  top_report["runs"]["ctx0/base"]["witnesses"]["output_ready"] = 999
  if edit_case_report:
    _write_json(out / "ctx0/base/report.json", top_report["runs"]["ctx0/base"])
  _reseal(out, report=top_report)
  with pytest.raises(CaptureError) as exc:
    cu_regrade.regrade_plan(scenario, out, library=library)
  assert exc.value.verdict == "FAIL"


def test_published_form_equivalence_ignores_key_type_and_order() -> None:
  # A recomputed witness keeps int keys; on disk they are strings, and from ten keys on the
  # string order differs from the numeric one, so byte forms alone report a false mismatch.
  recomputed = {index: {"edge": index} for index in range(12)}
  published = json.loads(json.dumps(recomputed))
  assert cu_regrade.canonical(recomputed) != cu_regrade.canonical(published)
  assert cu_regrade.same_json(recomputed, published)
  assert not cu_regrade.same_json(recomputed, published | {"12": {"edge": 12}})


def test_edges_jsonl_byte_changed_is_input_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  scenario, out, library, _ = _setup_n1_env(tmp_path, monkeypatch)
  edges = out / "ctx0/base/passive/edges.jsonl"
  raw = bytearray(edges.read_bytes())
  raw[-2] ^= 0x01
  edges.write_bytes(bytes(raw))
  with pytest.raises(CaptureError) as exc:
    cu_regrade.regrade_plan(scenario, out, library=library)
  assert exc.value.verdict == "input_error"
  assert "edges.jsonl" in str(exc.value)


def test_missing_raw_edges_file_is_incomplete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  scenario, out, library, _ = _setup_n1_env(tmp_path, monkeypatch)
  (out / "ctx0/base/passive/edges.jsonl").unlink()
  with pytest.raises(CaptureError) as exc:
    cu_regrade.regrade_plan(scenario, out, library=library)
  assert exc.value.verdict == "INCOMPLETE"
  assert "edges.jsonl" in str(exc.value)


def test_missing_expected_case_is_incomplete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  scenario, out, library, top_report = _setup_n1_env(tmp_path, monkeypatch)
  del top_report["runs"]["ctx0/1-stale_generation"]
  _reseal(out, report=top_report)
  with pytest.raises(CaptureError) as exc:
    cu_regrade.regrade_plan(scenario, out, library=library)
  assert exc.value.verdict == "INCOMPLETE"
  assert "ctx0/1-stale_generation" in str(exc.value)


def test_extra_unexpected_case_is_input_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  scenario, out, library, top_report = _setup_n1_env(tmp_path, monkeypatch)
  top_report["runs"]["ctx0/unscheduled"] = deepcopy(top_report["runs"]["ctx0/base"])
  _reseal(out, report=top_report)
  with pytest.raises(CaptureError) as exc:
    cu_regrade.regrade_plan(scenario, out, library=library)
  assert exc.value.verdict == "input_error"
  assert "ctx0/unscheduled" in str(exc.value)


@pytest.mark.parametrize(
  ("field", "mutator"),
  [
    ("cycles", lambda _v: 999),
    ("retirements", lambda _v: 999),
    ("withheld", lambda _v: 5),
    ("flags", lambda _v: []),
    ("outputs", lambda _v: {"Y": "0" * 64}),
  ],
)
def test_published_scalar_field_mismatch_is_fail(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str, mutator: Any
) -> None:
  scenario, out, library, top_report = _setup_n1_env(tmp_path, monkeypatch)
  case_rep = top_report["runs"]["ctx0/base"]
  case_rep[field] = mutator(case_rep[field])
  _write_json(out / "ctx0/base/report.json", case_rep)
  _reseal(out, report=top_report)
  with pytest.raises(CaptureError) as exc:
    cu_regrade.regrade_plan(scenario, out, library=library)
  assert exc.value.verdict == "FAIL"
  assert field in str(exc.value)


def test_missing_persisted_services_field_is_incomplete(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  scenario, out, library, top_report = _setup_n1_env(tmp_path, monkeypatch)
  dest = out / "ctx0/base"
  for run_mode in ("normal", "passive"):
    svc = json.loads((dest / run_mode / "services.json").read_text())
    del svc["capacity"]
    _write_json(dest / run_mode / "services.json", svc)
  case_rep = top_report["runs"]["ctx0/base"]
  case_rep["evidence_sha256"] = evidence_digests(dest)
  _write_json(dest / "report.json", case_rep)
  _reseal(out, report=top_report)
  with pytest.raises(CaptureError) as exc:
    cu_regrade.regrade_plan(scenario, out, library=library)
  assert exc.value.verdict == "INCOMPLETE"
  assert "capacity" in str(exc.value)


def test_tampered_missing_policy_report_is_fail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  scenario, out, library, top_report = _setup_n1_env(tmp_path, monkeypatch)
  bad = top_report["runs"]["ctx0/0-missing_policy"] | {"posedge_count": 1}
  top_report["runs"]["ctx0/0-missing_policy"] = bad
  _write_json(out / "ctx0/0-missing_policy/report.json", bad)
  _reseal(out, report=top_report)
  with pytest.raises(CaptureError) as exc:
    cu_regrade.regrade_plan(scenario, out, library=library)
  assert exc.value.verdict == "FAIL"


def test_regrade_case_standalone_and_cross_directory_stitching(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  inject_items = [{"mode": "ctx0", "kind": "delay_read", "binding": "X", "edges": 21}]
  scenario_a, out_a, _lib_a, _ = _setup_n1_env(
    tmp_path, monkeypatch, inject_items=inject_items, build_nonce="build-1"
  )
  base = cu_regrade.regrade_case(scenario_a, out_a / "ctx0/base")
  assert base["cycles"] == 42
  assert base["evidence_sha256"] == evidence_digests(out_a / "ctx0/base")
  assert base["build_identity"]["library_sha256"] == file_sha256(_lib_a)

  # Same build in another directory with NO sibling base/ passes cross-directory regrade.
  same_dir = tmp_path / "run-same-build"
  shutil.copytree(out_a / "ctx0/0-delay_read", same_dir / "ctx0/0-delay_read")
  assert not (same_dir / "ctx0/base").exists()
  same = cu_regrade.regrade_case(scenario_a, same_dir / "ctx0/0-delay_read", base=base)
  assert same["withheld"] == 21

  # Different build in another directory with NO sibling base/ must fail as cross-run stitching.
  scenario_b, out_b, _lib_b, _ = _setup_n1_env(
    tmp_path, monkeypatch, inject_items=inject_items, build_nonce="build-2"
  )
  shutil.rmtree(out_b / "ctx0/base")
  assert not (out_b / "ctx0/base").exists()
  with pytest.raises(CaptureError) as exc:
    cu_regrade.regrade_case(scenario_b, out_b / "ctx0/0-delay_read", base=base)
  assert exc.value.verdict == "FAIL"
  assert "cross-run stitching" in str(exc.value)

  # Hand-crafted base lacking build_identity with no matching sibling manifest fails INCOMPLETE.
  stripped_base = {k: v for k, v in base.items() if k != "build_identity"}
  with pytest.raises(CaptureError) as exc:
    cu_regrade.regrade_case(scenario_b, out_b / "ctx0/0-delay_read", base=stripped_base)
  assert exc.value.verdict == "INCOMPLETE"
  assert "build_identity" in str(exc.value)


def test_regrade_plan_missing_library_is_input_error(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  scenario, out, _library, _ = _setup_n1_env(tmp_path, monkeypatch)
  missing_lib = tmp_path / "does_not_exist.so"
  with pytest.raises(CaptureError) as exc:
    cu_regrade.regrade_plan(scenario, out, library=missing_lib)
  assert exc.value.verdict == "input_error"
  assert "missing library" in str(exc.value)


def test_grade_n1_rejects_forged_fault_on_positive_run() -> None:
  with pytest.raises(CaptureError) as exc:
    cu_regrade.grade_n1(
      [],
      {"admissions": [_admission(0)], "flags": [], "outputs": {}},
      {0: _FakeCase(inputs={}, outputs={})},
      {},
      {"faults": [{"code": "INVALID_DESCRIPTOR", "aux0": 9}], "requests": []},
      {"event_incarnations": {}},
      {},
    )
  assert exc.value.verdict == "FAIL"
  assert "fault outcome mismatch" in str(exc.value)


def test_offline_quad_controls_compare_against_recomputed_base(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  """Quad hold and reversed must be judged against the recomputed dual/base offline."""
  build_dir = tmp_path / "build-q"
  (build_dir / "work").mkdir(parents=True, exist_ok=True)
  library = build_dir / "libcn_cosim.so"
  library.write_bytes(b"fake-quad-so")
  lib_sha = file_sha256(library)
  _write_json(build_dir / "build_meta.json", {"library_sha256": lib_sha})
  _write_json(
    build_dir / "work/materialize_manifest.json",
    {"sources": {"coralnpu": {"archive_sha256": "a" * 64}}, "work_tree_digest": "b" * 64},
  )

  pkg_root = tmp_path / "pkg-quad"
  for slot in ("A", "B"):
    (pkg_root / slot).mkdir(parents=True, exist_ok=True)
    (pkg_root / slot / "image.elf").write_bytes(f"quad-elf-{slot}".encode())
  _write_json(pkg_root / "A/cu_progress.json", {"event_incarnations": {}, "effective_forms": {"op": 1}})
  (pkg_root / "release.yaml").write_text("schema: fake_release/v1\n")
  oracle_path = tmp_path / "cu_quad_oracle.yaml"
  oracle_path.write_text("schema: cn_cu_task_oracle/v1\n")

  config_path = REPO_ROOT / "hardware/coral_nexus/configs/cu_c2_n4.yaml"
  target = yaml.safe_load(config_path.read_bytes())

  scenario_doc: dict[str, Any] = {
    "schema": "cn_cu_onetile/v1",
    "case": "cu_dual_chain",
    "target": "cu_c2_n4",
    "package_root": str(pkg_root),
    "oracle_scenario": str(oracle_path),
    "modes": ["dual"],
    "max_cycles": 8000,
    "carrier": "static_index",
    "bindings": [],
  }
  scenario_path = tmp_path / "quad_scenario.yaml"
  scenario_path.write_text(yaml.safe_dump(scenario_doc, sort_keys=False))

  insn = 0x00000013
  text_bytes = struct.pack("<I", insn)
  package_hash = "9" * 64
  kernel = {
    "ins": [],
    "outs": [],
    "cu_progress": {"sha256": "8" * 64},
    "setup_policy": {"task_pairs": 2, "bindings": [], "actions": []},
  }
  setup = SimpleNamespace(
    program_epoch=0,
    slot_address=0,
    text_bytes=len(text_bytes),
    package_hash=bytes.fromhex(package_hash),
    program_id=1,
    program_version=1,
  )
  fake_image = SimpleNamespace(
    text=text_bytes,
    package_hash=package_hash,
    view={"image": {"link_layout": {"text_base": 0x1000}}, "binding_manifest": {"kernels": [kernel]}},
    to_dict=lambda: {"binding_manifest": {"kernels": [kernel]}},
  )

  def fake_compile(_root, _slot, _cfg, _tgt, _epoch, _ctx=None, *, pins=(0, 1)):
    return SimpleNamespace(
      target=target,
      slot="A",
      setup=setup,
      image=fake_image,
      release=SimpleNamespace(scenario={"name": "cu_dual_chain"}),
      program=SimpleNamespace(source_hash=f"sched-{pins}"),
      entry=SimpleNamespace(pins=pins),
      bindings={"A": SimpleNamespace(base_iova=0x2000, size_bytes=32, permissions="r")},
    )

  monkeypatch.setattr(cu_launch, "resolve_plan", lambda _doc: (pkg_root, oracle_path))
  monkeypatch.setattr(
    cu_launch, "verify_exec_receipt", lambda lib, *, target=None: {"library_sha256": file_sha256(Path(lib))}
  )
  monkeypatch.setattr(cu_launch, "compile_cu", fake_compile)
  monkeypatch.setattr(cu_launch, "check_bindings", lambda *_a, **_kw: None)
  monkeypatch.setattr(cu_launch, "task_inputs", lambda *_a, **_kw: {"A": b"\x00" * 32})
  monkeypatch.setattr(cu_launch, "report_digest", lambda _p: "8" * 64)
  monkeypatch.setattr(
    cu_regrade,
    "collect_dispatches",
    lambda entry: [(i, None, SimpleNamespace(context_id=c)) for i, c in enumerate(entry.pins)],
  )
  monkeypatch.setattr(cu_regrade, "check_reservation", lambda *_a, **_kw: None)
  monkeypatch.setattr(cu_regrade, "check_task_events", lambda *_a, **_kw: None)
  monkeypatch.setitem(
    sys.modules,
    "cu_scenarios",
    SimpleNamespace(
      load_task_case=lambda _p, _c, ctx, quad=True: _FakeCase(
        inputs={"A": bytes([ctx]) * 32}, outputs={"Y": bytes([ctx + 1]) * 32}
      )
    ),
  )

  def _ret_id(rows: list[dict[str, Any]]) -> str:
    recs = [
      (
        r["tile"],
        abi.NativeRetirement(lane=r["lane"], edge_ordinal=r["edge_ordinal"], words=tuple(r["words"])),
      )
      for r in rows
    ]
    return cu_regrade.retirement_identity(recs)

  retire_rows = [_retire_row(0, 0x1000, insn, edge=1, lane=0), _retire_row(1, 0x1000, insn, edge=1, lane=1)]
  ret_sha = _ret_id(retire_rows)

  hold_delivered = {"value": 160}

  def fake_check_multi(_rows, _window, *, programs, injection=None, **_kw):
    pins = tuple(programs)
    if injection is not None:
      return {
        "tasks": {
          0: {
            "phase": {"accepted": 10, "mapping": [0, 1]},
            "chains": [
              {
                "entry": {"action": 3},
                "parents": [{"step": "drain", "e2": 60, "op_seq": 7, "delivered": 95}],
              }
            ],
          },
          1: {
            "phase": {"accepted": 20, "mapping": [2, 3]},
            "chains": [
              {
                "entry": {"action": 4},
                "parents": [
                  {"step": "drain", "e2": 50, "op_seq": 17, "delivered": hold_delivered["value"]}
                ],
              }
            ],
          },
        },
        "quad": {"retirement_identity_sha256": ret_sha},
      }
    if pins == (1, 0):
      return {
        "tasks": {
          0: {
            "phase": {"accepted": 20, "mapping": [2, 3]},
            "chains": [
              {
                "entry": {"action": 3},
                "parents": [{"step": "drain", "e2": 60, "op_seq": 7, "delivered": 95}],
              }
            ],
          },
          1: {
            "phase": {"accepted": 10, "mapping": [0, 1]},
            "chains": [
              {
                "entry": {"action": 4},
                "parents": [{"step": "drain", "e2": 50, "op_seq": 17, "delivered": 90}],
              }
            ],
          },
        },
        "quad": {"retirement_identity_sha256": ret_sha},
      }
    return {
      "tasks": {
        0: {
          "phase": {"accepted": 10, "mapping": [0, 1]},
          "chains": [
            {"entry": {"action": 3}, "parents": [{"step": "drain", "e2": 60, "op_seq": 7, "delivered": 95}]}
          ],
        },
        1: {
          "phase": {"accepted": 20, "mapping": [2, 3]},
          "chains": [
            {
              "entry": {"action": 4},
              "parents": [{"step": "drain", "e2": 50, "op_seq": 17, "delivered": 90}],
            }
          ],
        },
      },
      "quad": {"retirement_identity_sha256": ret_sha},
    }

  monkeypatch.setattr(cu_regrade, "check_multi", fake_check_multi)

  out = tmp_path / "run-quad"
  schedule = cu_launch.CuSchedule(scenario_doc, scenario_path, config_path, library, 1)
  runs_report: dict[str, Any] = {}
  hold_inject = {"kind": "hold_drain", "ctx": 1, "action": 4, "operand": 17, "hold": 64}
  variants = [
    ("base", {}, schedule.compile("dual")),
    ("hold", hold_inject, schedule.compile("dual")),
    ("reversed", {}, schedule.compile("dual", reverse=True)),
  ]
  for name, inject, launch in variants:
    key = f"dual/{name}"
    dest = out / key
    pins = tuple(launch.cases)
    adm = [_admission(ctx, i) for i, ctx in enumerate(pins)]
    identity = schedule.identity("dual", launch, inject)
    outputs_bytes = {f"ctx{c}_Y": bytes([c + 1]) * 32 for c in pins}
    outputs_sha = {k: hashlib.sha256(v).hexdigest() for k, v in outputs_bytes.items()}
    flags = [{"ctx_slot": c, "ctx_generation": 0, "vme": 0, "rvv": 1} for c in pins]
    cap_svc = _capacity_services(
      adm,
      pairs=2,
      target_sha=target["capabilities_sha256"],
      package_hash=package_hash,
      multi=True,
      text_bytes=len(text_bytes),
    )
    services = cap_svc | {
      "requests": [],
      "delays": [],
      "withheld": 0,
      "faults": [],
      "retirements": len(retire_rows),
      "retirement_identity_sha256": ret_sha,
      "residual_pending": [],
      "unclosed": [],
      "cycles": 100,
    }
    window = {
      "admissions": adm,
      "first_edge": 1,
      "status": {"0": {"posedge_count": 2, "retire_records": len(retire_rows)}},
      "group_end_cycle": 100,
      "flags": flags,
      "outputs": outputs_sha,
      "closed": True,
      "incomplete": None,
    }
    for run_mode, nonce in (("normal", f"q-n-{name}"), ("passive", f"q-p-{name}")):
      run_dir = dest / run_mode
      run_dir.mkdir(parents=True, exist_ok=True)
      m_sha = _write_json(
        run_dir / "manifest.json", identity | {"mode": run_mode, "nonce": nonce, "admissions": adm}
      )
      _write_json(run_dir / "window.json", window)
      _write_json(run_dir / "services.json", services)
      _write_jsonl(run_dir / "retirements.jsonl", retire_rows)
      for out_name, payload in outputs_bytes.items():
        (run_dir / f"{out_name}.bin").write_bytes(payload)
      if run_mode == "passive":
        _write_framed_edges(run_dir, m_sha, first_edge=1, last_edge=2, instances=4)

    witness = fake_check_multi(
      [], window, programs=dict.fromkeys(pins, launch.program), injection=inject or None
    )
    case_report = {
      "verdict": "PASS",
      "witnesses": witness,
      "retirements": len(retire_rows),
      "cycles": 100,
      "withheld": 0,
      "outputs": outputs_sha,
      "flags": flags,
      "inject": inject,
      "admissions": adm,
      "retirement_identity_sha256": ret_sha,
      "edges_sha256": file_sha256(dest / "passive/edges.jsonl"),
      "evidence_sha256": evidence_digests(dest),
    }
    _write_json(dest / "report.json", case_report)
    runs_report[key] = case_report

  top_manifest = {
    "scenario_sha256": file_sha256(scenario_path),
    "library_sha256": lib_sha,
    "config_sha256": file_sha256(config_path),
    "release_sha256": file_sha256(pkg_root / "release.yaml"),
    "oracle_sha256": file_sha256(oracle_path),
  }
  top_report: dict[str, Any] = {"verdict": "PASS", "runs": runs_report}
  _reseal(out, manifest=top_manifest, report=top_report)

  res = cu_regrade.regrade_plan(scenario_path, out, library=library)
  assert res["target"] == "cu_c2_n4"
  assert res["instances"] == 4
  assert set(res["cases"]) == {"dual/base", "dual/hold", "dual/reversed"}

  # If the held drain is NOT delayed relative to the recomputed base, compare_quad fails offline.
  hold_delivered["value"] = 90
  bad_hold = deepcopy(runs_report["dual/hold"])
  bad_hold["witnesses"]["tasks"][1]["chains"][0]["parents"][0]["delivered"] = 90
  _write_json(out / "dual/hold/report.json", bad_hold)
  top_report["runs"]["dual/hold"] = bad_hold
  _reseal(out, report=top_report)
  with pytest.raises(CaptureError) as exc:
    cu_regrade.regrade_plan(scenario_path, out, library=library)
  assert exc.value.verdict == "FAIL"
  assert "not delayed" in str(exc.value)


def test_missing_and_extra_case_directories(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  scenario, out, library, _ = _setup_n1_env(tmp_path, monkeypatch)
  (out / "ctx0/extra_case").mkdir(parents=True)
  with pytest.raises(CaptureError) as exc:
    cu_regrade.regrade_plan(scenario, out, library=library)
  assert exc.value.verdict == "input_error"
  assert "extra_case" in str(exc.value)
  (out / "ctx0/extra_case").rmdir()

  shutil.rmtree(out / "ctx0/1-stale_generation")
  with pytest.raises(CaptureError) as exc:
    cu_regrade.regrade_plan(scenario, out, library=library)
  assert exc.value.verdict == "INCOMPLETE"
  assert "1-stale_generation" in str(exc.value)


def test_offline_pipeline_controls_compare_against_recomputed_base(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  """Pipeline perturbations resolve overlap operands and check replay against recomputed base."""
  build_dir = tmp_path / "build-p"
  (build_dir / "work").mkdir(parents=True, exist_ok=True)
  library = build_dir / "libcn_cosim.so"
  library.write_bytes(b"fake-pipe-so")
  lib_sha = file_sha256(library)
  _write_json(build_dir / "build_meta.json", {"library_sha256": lib_sha})
  _write_json(
    build_dir / "work/materialize_manifest.json",
    {"sources": {"coralnpu": {"archive_sha256": "a" * 64}}, "work_tree_digest": "b" * 64},
  )

  pkg_root = tmp_path / "pkg-pipe"
  for slot in ("A", "B"):
    (pkg_root / slot).mkdir(parents=True, exist_ok=True)
    (pkg_root / slot / "image.elf").write_bytes(f"pipe-elf-{slot}".encode())
  _write_json(pkg_root / "A/cu_progress.json", {"event_incarnations": {}, "effective_forms": {"op": 1}})
  (pkg_root / "release.yaml").write_text("schema: fake_release/v1\n")
  oracle_path = tmp_path / "cu_multi_oracle.yaml"
  oracle_path.write_text("schema: cn_cu_task_oracle/v1\n")

  config_path = REPO_ROOT / "hardware/coral_nexus/configs/cu_c2_n3.yaml"
  target = yaml.safe_load(config_path.read_bytes())
  scenario_doc: dict[str, Any] = {
    "schema": "cn_cu_onetile/v1",
    "case": "cu_pipeline3",
    "target": "cu_c2_n3",
    "package_root": str(pkg_root),
    "oracle_scenario": str(oracle_path),
    "modes": ["ctx0"],
    "max_cycles": 8000,
    "carrier": "static_index",
    "bindings": [],
    "inject": [
      {"mode": "ctx0", "kind": "delay_read", "binding": "A", "edges": 64},
      {"mode": "ctx0", "kind": "overlap", "binding": "A"},
    ],
  }
  scenario_path = tmp_path / "pipe_scenario.yaml"
  scenario_path.write_text(yaml.safe_dump(scenario_doc, sort_keys=False))

  insn = 0x00000013
  text_bytes = struct.pack("<I", insn)
  package_hash = "7" * 64
  kernel = {
    "ins": [{"handle": "a", "external": "A"}, {"handle": "b", "external": "B"}],
    "outs": [{"handle": "y", "external": "Y"}],
    "cu_progress": {"sha256": "6" * 64},
    "setup_policy": {
      "task_pairs": 1,
      "bindings": [
        {"name": "A", "byte_length": 3072},
        {"name": "B", "byte_length": 3072},
        {"name": "Y", "byte_length": 1536},
      ],
      "actions": [
        {"kind": "move", "binding": 0, "l2_offset": 0, "byte_length": 1024, "event": 0},
        {"kind": "chain", "event": 1},
        {"kind": "move", "binding": 0, "l2_offset": 2048, "byte_length": 1024, "event": 2},
      ],
    },
  }
  setup = SimpleNamespace(
    program_epoch=0,
    slot_address=0,
    text_bytes=len(text_bytes),
    package_hash=bytes.fromhex(package_hash),
    program_id=1,
    program_version=1,
  )
  fake_image = SimpleNamespace(
    text=text_bytes,
    package_hash=package_hash,
    view={"image": {"link_layout": {"text_base": 0x1000}}, "binding_manifest": {"kernels": [kernel]}},
    to_dict=lambda: {"binding_manifest": {"kernels": [kernel]}},
  )
  fake_program = SimpleNamespace(
    target=target,
    slot="A",
    setup=setup,
    image=fake_image,
    release=SimpleNamespace(scenario={"name": "cu_pipeline3"}),
    program=SimpleNamespace(source_hash="5" * 64),
    entry=SimpleNamespace(),
    bindings={"A": SimpleNamespace(base_iova=0x2000, size_bytes=32, permissions="r")},
  )

  monkeypatch.setattr(cu_launch, "resolve_plan", lambda _doc: (pkg_root, oracle_path))
  monkeypatch.setattr(
    cu_launch, "verify_exec_receipt", lambda lib, *, target=None: {"library_sha256": file_sha256(Path(lib))}
  )
  monkeypatch.setattr(cu_launch, "compile_cu", lambda *_a, **_kw: fake_program)
  monkeypatch.setattr(cu_launch, "check_bindings", lambda *_a, **_kw: None)
  monkeypatch.setattr(cu_launch, "task_inputs", lambda *_a, **_kw: {"A": b"\x00" * 32})
  monkeypatch.setattr(cu_launch, "report_digest", lambda _p: "6" * 64)
  monkeypatch.setattr(cu_launch, "operand_stream", lambda _p: True)
  monkeypatch.setattr(cu_launch, "operand_moves", lambda _p: [(0, {}), (2, {})])
  monkeypatch.setattr(cu_regrade, "operand_stream", lambda _p: True)
  monkeypatch.setattr(
    cu_regrade, "collect_dispatches", lambda _entry: [(0, None, SimpleNamespace(context_id=0))]
  )
  monkeypatch.setattr(cu_regrade, "check_reservation", lambda *_a, **_kw: None)
  monkeypatch.setattr(cu_regrade, "check_task_events", lambda *_a, **_kw: None)
  monkeypatch.setitem(
    sys.modules,
    "cu_scenarios",
    SimpleNamespace(
      load_task_case=lambda _p, _c, _ctx, quad=False: _FakeCase(
        inputs={"A": b"\x01" * 32}, outputs={"Y": b"\x02" * 32}
      )
    ),
  )

  retire_rows = [_retire_row(0, 0x1000, insn, edge=1, lane=0)]
  ret_sha = cu_regrade.retirement_identity(
    [(0, abi.NativeRetirement(lane=0, edge_ordinal=1, words=tuple(retire_rows[0]["words"])))]
  )

  delay_target = {"delay_read": 250}

  def fake_check_multi(_rows, _window, *, injection=None, **_kw):
    kind = (injection or {}).get("kind")
    stim = (injection or {}).get("stimulus")
    return {
      "pipeline": {
        "targets": {
          "hold_read": 8,
          "hold_consume": 10,
          "delay_read": delay_target["delay_read"] if kind == "delay_read" else 200,
        },
        "halves": [{"last_response": 90 if stim == "hold_read" else 60}],
        "groups": [
          {
            "first_pe": [40, 150 if stim == "hold_consume" else 110],
            "release": 180 if stim == "hold_consume" else 130,
          }
        ],
      }
    }

  monkeypatch.setattr(cu_regrade, "check_multi", fake_check_multi)

  out = tmp_path / "run-pipe"
  schedule = cu_launch.CuSchedule(scenario_doc, scenario_path, config_path, library, 1)
  launch = schedule.compile("ctx0")
  runs_report: dict[str, Any] = {}
  adm = [_admission(0)]
  outputs_bytes = {"ctx0_Y": b"\x02" * 32}
  outputs_sha = {k: hashlib.sha256(v).hexdigest() for k, v in outputs_bytes.items()}
  flags = [{"ctx_slot": 0, "ctx_generation": 0, "vme": 0, "rvv": 1}]
  base_witness: dict[str, Any] | None = None

  for name, inject in cu_launch.stimuli(scenario_doc, launch.kernel, "ctx0"):
    if inject.get("kind") == "overlap":
      assert base_witness is not None
      inject = cu_regrade.resolve_overlap_inject(inject, base_witness, stream=True)
    key = f"ctx0/{name}"
    dest = out / key
    identity = schedule.identity("ctx0", launch, inject)
    is_delay = inject.get("kind") == "delay_read"
    delays = [{"first": 10, "release": 74, "accepted": 74, "edge": 70, "segment": 1}] if is_delay else []
    withheld = 64 if is_delay else 0
    cap_svc = _capacity_services(
      adm,
      pairs=1,
      target_sha=target["capabilities_sha256"],
      package_hash=package_hash,
      multi=True,
      text_bytes=len(text_bytes),
    )
    services = cap_svc | {
      "requests": [],
      "delays": delays,
      "withheld": withheld,
      "faults": [],
      "retirements": len(retire_rows),
      "retirement_identity_sha256": ret_sha,
      "residual_pending": [],
      "unclosed": [],
      "cycles": 120,
    }
    window = {
      "admissions": adm,
      "first_edge": 1,
      "status": {"0": {"posedge_count": 2, "retire_records": len(retire_rows)}},
      "group_end_cycle": 120,
      "flags": flags,
      "outputs": outputs_sha,
      "closed": True,
      "incomplete": None,
    }
    for run_mode, nonce in (("normal", f"p-n-{name}"), ("passive", f"p-p-{name}")):
      run_dir = dest / run_mode
      run_dir.mkdir(parents=True, exist_ok=True)
      m_sha = _write_json(
        run_dir / "manifest.json", identity | {"mode": run_mode, "nonce": nonce, "admissions": adm}
      )
      _write_json(run_dir / "window.json", window)
      _write_json(run_dir / "services.json", services)
      _write_jsonl(run_dir / "retirements.jsonl", retire_rows)
      for out_name, payload in outputs_bytes.items():
        (run_dir / f"{out_name}.bin").write_bytes(payload)
      if run_mode == "passive":
        _write_framed_edges(run_dir, m_sha, first_edge=1, last_edge=2, instances=3)

    witness = fake_check_multi([], window, injection=inject | {"delays": delays, "withheld": withheld})
    if name == "base":
      base_witness = witness
    case_report = {
      "verdict": "PASS",
      "witnesses": witness,
      "retirements": len(retire_rows),
      "cycles": 120,
      "withheld": withheld,
      "outputs": outputs_sha,
      "flags": flags,
      "inject": inject,
      "admissions": adm,
      "retirement_identity_sha256": ret_sha,
      "edges_sha256": file_sha256(dest / "passive/edges.jsonl"),
      "evidence_sha256": evidence_digests(dest),
    }
    _write_json(dest / "report.json", case_report)
    runs_report[key] = case_report

  top_manifest = {
    "scenario_sha256": file_sha256(scenario_path),
    "library_sha256": lib_sha,
    "config_sha256": file_sha256(config_path),
    "release_sha256": file_sha256(pkg_root / "release.yaml"),
    "oracle_sha256": file_sha256(oracle_path),
  }
  top_report: dict[str, Any] = {"verdict": "PASS", "runs": runs_report}
  _reseal(out, manifest=top_manifest, report=top_report)

  res = cu_regrade.regrade_plan(scenario_path, out, library=library)
  assert res["target"] == "cu_c2_n3"
  assert res["instances"] == 3
  assert set(res["cases"]) == {
    "ctx0/base",
    "ctx0/0-delay_read",
    "ctx0/1-overlap-read",
    "ctx0/1-overlap-consume",
  }

  # Late input that did not delay delay_read relative to base must fail offline.
  delay_target["delay_read"] = 200
  bad = deepcopy(runs_report["ctx0/0-delay_read"])
  bad["witnesses"]["pipeline"]["targets"]["delay_read"] = 200
  _write_json(out / "ctx0/0-delay_read/report.json", bad)
  top_report["runs"]["ctx0/0-delay_read"] = bad
  _reseal(out, report=top_report)
  with pytest.raises(CaptureError) as exc:
    cu_regrade.regrade_plan(scenario_path, out, library=library)
  assert exc.value.verdict == "FAIL"
  assert "late input did not delay" in str(exc.value)


def test_offline_w6_terminal_regrade_plan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  """W6 terminal runs authenticate via regrade_terminals and report underlying target/instances."""
  build_dir = tmp_path / "build-w6"
  (build_dir / "work").mkdir(parents=True, exist_ok=True)
  library = build_dir / "libcn_cosim.so"
  library.write_bytes(b"fake-w6-so")
  lib_sha = file_sha256(library)
  _write_json(build_dir / "build_meta.json", {"library_sha256": lib_sha})
  _write_json(
    build_dir / "work/materialize_manifest.json",
    {"sources": {"coralnpu": {"archive_sha256": "a" * 64}}, "work_tree_digest": "b" * 64},
  )

  pkg_root = tmp_path / "pkg-w6"
  for slot in ("A", "B"):
    (pkg_root / slot).mkdir(parents=True, exist_ok=True)
    (pkg_root / slot / "image.elf").write_bytes(f"w6-elf-{slot}".encode())
  _write_json(pkg_root / "A/cu_progress.json", {"event_incarnations": {}, "effective_forms": {"op": 1}})
  (pkg_root / "release.yaml").write_text("schema: fake_release/v1\n")
  oracle_path = tmp_path / "cu_multi_oracle.yaml"
  oracle_path.write_text("schema: cn_cu_task_oracle/v1\n")

  config_path = REPO_ROOT / "hardware/coral_nexus/configs/cu_c2_n3.yaml"
  target = yaml.safe_load(config_path.read_bytes())
  plan_doc: dict[str, Any] = {
    "schema": "cn_cu_onetile/v1",
    "case": "cu_dual_chain",
    "target": "cu_c2_n3",
    "package_root": str(pkg_root),
    "oracle_scenario": str(oracle_path),
    "modes": ["ctx0"],
    "max_cycles": 8000,
    "carrier": "static_index",
    "bindings": [],
  }
  w6_doc: dict[str, Any] = {
    "case": "U4-a",
    "inject": {
      "ctx": 0,
      "mode": "ctx0",
      "trigger": "first_vtmv",
      "plan": "hardware/coral_nexus/verification/scenarios/cu_dual_chain_onetile.yaml",
      "plan_sha256": "1" * 64,
      "package_root": str(pkg_root),
      "release_sha256": file_sha256(pkg_root / "release.yaml"),
      "oracle_sha256": file_sha256(oracle_path),
    },
    "expect": {"native": {"terminals": 1}},
  }
  scenario_path = tmp_path / "u4a.yaml"
  scenario_path.write_text(yaml.safe_dump(w6_doc, sort_keys=False))

  insn = 0x00000013
  text_bytes = struct.pack("<I", insn)
  package_hash = "4" * 64
  kernel = {
    "ins": [],
    "outs": [],
    "cu_progress": {"sha256": "3" * 64},
    "setup_policy": {"task_pairs": 2, "bindings": [], "actions": []},
  }
  setup = SimpleNamespace(
    program_epoch=0,
    slot_address=0,
    text_bytes=len(text_bytes),
    package_hash=bytes.fromhex(package_hash),
    program_id=1,
    program_version=1,
  )
  fake_image = SimpleNamespace(
    text=text_bytes,
    package_hash=package_hash,
    view={"image": {"link_layout": {"text_base": 0x1000}}, "binding_manifest": {"kernels": [kernel]}},
    to_dict=lambda: {"binding_manifest": {"kernels": [kernel]}},
  )
  fake_program = SimpleNamespace(
    target=target,
    slot="A",
    setup=setup,
    image=fake_image,
    release=SimpleNamespace(scenario={"name": "cu_dual_chain"}),
    program=SimpleNamespace(source_hash="2" * 64),
    entry=SimpleNamespace(),
    bindings={"A": SimpleNamespace(base_iova=0x2000, size_bytes=32, permissions="r")},
  )

  monkeypatch.setattr(cu_launch, "resolve_case", lambda _doc: (plan_doc, pkg_root, oracle_path))
  monkeypatch.setattr(cu_regrade, "resolve_case", lambda _doc: (plan_doc, pkg_root, oracle_path))
  monkeypatch.setattr(
    cu_launch, "verify_exec_receipt", lambda lib, *, target=None: {"library_sha256": file_sha256(Path(lib))}
  )
  monkeypatch.setattr(cu_launch, "compile_cu", lambda *_a, **_kw: fake_program)
  monkeypatch.setattr(cu_launch, "check_bindings", lambda *_a, **_kw: None)
  monkeypatch.setattr(cu_launch, "task_inputs", lambda *_a, **_kw: {"A": b"\x00" * 32})
  monkeypatch.setattr(cu_launch, "report_digest", lambda _p: "3" * 64)
  monkeypatch.setattr(
    cu_regrade, "collect_dispatches", lambda _entry: [(0, None, SimpleNamespace(context_id=0))]
  )
  monkeypatch.setattr(cu_regrade, "check_reservation", lambda *_a, **_kw: None)
  monkeypatch.setitem(
    sys.modules,
    "cu_scenarios",
    SimpleNamespace(
      load_task_case=lambda _p, _c, _ctx, quad=False: _FakeCase(
        inputs={"A": b"\x01" * 32}, outputs={"Y": b"\x02" * 32}
      )
    ),
  )

  terminal_witness = {"case": "U4-a", "instances": 3, "trigger": "first_vtmv", "counts": {"terminals": 1}}
  called = {"count": 0}

  def fake_regrade_terminals(_normal: Path, _passive: Path, **_kw: Any) -> dict[str, Any]:
    called["count"] += 1
    return deepcopy(terminal_witness)

  monkeypatch.setattr(cu_regrade, "regrade_terminals", fake_regrade_terminals)

  out = tmp_path / "run-w6"
  schedule = cu_launch.CuSchedule(w6_doc, scenario_path, config_path, library, 1)
  launch = schedule.compile("ctx0")
  inject = w6_doc["inject"]
  identity = schedule.identity("ctx0", launch, inject)
  adm = [_admission(0)]
  retire_rows = [_retire_row(0, 0x1000, insn, edge=1, lane=0)]
  ret_sha = cu_regrade.retirement_identity(
    [(0, abi.NativeRetirement(lane=0, edge_ordinal=1, words=tuple(retire_rows[0]["words"])))]
  )
  cap_svc = _capacity_services(
    adm,
    pairs=2,
    target_sha=target["capabilities_sha256"],
    package_hash=package_hash,
    multi=True,
    text_bytes=len(text_bytes),
  )
  services = cap_svc | {
    "requests": [],
    "delays": [],
    "withheld": 0,
    "faults": [],
    "retirements": len(retire_rows),
    "retirement_identity_sha256": ret_sha,
    "residual_pending": [],
    "unclosed": [],
    "cycles": 88,
  }
  window = {
    "admissions": adm,
    "first_edge": 1,
    "status": {"0": {"posedge_count": 2, "retire_records": len(retire_rows)}},
    "group_end_cycle": 88,
    "flags": [],
    "outputs": {},
    "closed": True,
    "incomplete": None,
  }
  dest = out / "ctx0/U4-a"
  for run_mode, nonce in (("normal", "w6-n"), ("passive", "w6-p")):
    run_dir = dest / run_mode
    run_dir.mkdir(parents=True, exist_ok=True)
    m_sha = _write_json(
      run_dir / "manifest.json", identity | {"mode": run_mode, "nonce": nonce, "admissions": adm}
    )
    _write_json(run_dir / "window.json", window)
    _write_json(run_dir / "services.json", services)
    _write_jsonl(run_dir / "retirements.jsonl", retire_rows)
    if run_mode == "passive":
      _write_framed_edges(run_dir, m_sha, first_edge=1, last_edge=2, instances=3)

  case_report = {
    "verdict": "PASS",
    "witnesses": terminal_witness,
    "retirements": len(retire_rows),
    "cycles": 88,
    "withheld": 0,
    "outputs": {},
    "flags": [],
    "inject": inject,
    "admissions": adm,
    "retirement_identity_sha256": ret_sha,
    "edges_sha256": file_sha256(dest / "passive/edges.jsonl"),
    "evidence_sha256": evidence_digests(dest),
  }
  _write_json(dest / "report.json", case_report)
  top_manifest = {
    "scenario_sha256": file_sha256(scenario_path),
    "library_sha256": lib_sha,
    "config_sha256": file_sha256(config_path),
    "release_sha256": file_sha256(pkg_root / "release.yaml"),
    "oracle_sha256": file_sha256(oracle_path),
  }
  _reseal(out, manifest=top_manifest, report={"verdict": "PASS", "runs": {"ctx0/U4-a": case_report}})

  res = cu_regrade.regrade_plan(scenario_path, out, library=library)
  assert called["count"] == 1
  assert res["target"] == "cu_c2_n3"
  assert res["instances"] == 3
  assert set(res["cases"]) == {"ctx0/U4-a"}
  assert res["cases"]["ctx0/U4-a"]["witnesses"] == terminal_witness
