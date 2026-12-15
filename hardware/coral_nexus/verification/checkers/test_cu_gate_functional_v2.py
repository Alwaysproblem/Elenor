"""T042: the functional ledger owns the population, not evidence authors or gate summaries."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hardware.coral_nexus.verification.checkers import cu_gate_functional_v2 as gate
from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_gate_files_v2 import digest, sha
from hardware.coral_nexus.verification.checkers.cu_workloads_check import short_tail_legacy_case
from pipeline_validator.cosim import abi

_BATCH = {
  "batch": "4" * 32,
  "subject_sha256": "b" * 64,
  "registration_sha256": "c" * 64,
  "launch_nonce": "d" * 32,
}


def _ledger(spec: dict) -> dict:
  return _BATCH | {
    "setup_sha256": digest({}),
    "runs": {name: digest([spec["id"], name])[:32] for name in spec["runs"]},
  }


def _store(base: Path, name: str, doc: dict) -> Path:
  path = base / name
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text(json.dumps(doc), encoding="utf-8")
  return path


def _ownership_tree(root: Path, spec: dict, *, refused: bool = True) -> tuple[dict, dict]:
  # Only the ownership boundary; these aren't physical windows and cannot pass a row grade.
  enrolled = _ledger(spec)
  base = root / "functional" / spec["id"]
  pins = {}
  for name, nonce in enrolled["runs"].items():
    if name == gate._POLICY:
      raw = bytes(abi.CnStatus(abi_version=abi.CN_ABI_VERSION, setup_total=2)).hex()
      doc = {
        "nonce": nonce,
        "setup_sha256": enrolled["setup_sha256"],
        "calls": [
          ["bp_cu_exec_bind_v1", abi.CN_OK],
          ["bp_status", raw],
          ["bp_cu_exec_drive_v1", [], abi.CN_ERR_STATE if refused else abi.CN_OK],
          ["bp_status", raw],
        ],
      }
      key = f"run/{name}.json"
    else:
      doc = {"nonce": nonce, "mode": Path(name).name}
      key = f"run/{name}/manifest.json"
    pins[key] = sha(_store(base, key, doc))
  return enrolled, enrolled | {"members": pins}


def test_ownership_rejects_resealed_control_switch(tmp_path: Path) -> None:
  spec = gate.requirements()["rows"]["asymmetric"]
  enrolled, submitted = _ownership_tree(tmp_path, spec)
  seen: set[str] = set()
  gate._enroll(spec, enrolled, _BATCH, seen)
  base = gate._members(tmp_path, spec, enrolled, submitted, set())
  assert len(seen) == 14  # three baseline pairs, reversed, held, and both cancellation directions
  a = "run/dual/cancel0/passive/manifest.json"
  b = "run/dual/cancel1/passive/manifest.json"
  (base / a).write_bytes((base / b).read_bytes())
  submitted["members"][a] = sha(base / a)
  with pytest.raises(CaptureError, match="input_error: dual/cancel0/passive: manifest not bound"):
    gate._members(tmp_path, spec, enrolled, submitted, set())


def test_n4_cannot_substitute_for_n3_even_after_removing_both_cancel_controls(tmp_path: Path) -> None:
  floor = gate.requirements()
  assert set(floor["at"]) == {
    "AT-01",
    "AT-02",
    "AT-02a",
    "AT-02b",
    "AT-03",
    "AT-04",
    "AT-05",
    "AT-05a",
    "AT-06",
    "AT-07",
    "AT-08",
  }
  assert {"pair", "asymmetric", "quad"} <= set(floor["at"]["AT-02"])
  enrolled = {k: _ledger(v) for k, v in floor["rows"].items() if k != "asymmetric"}
  # Omitting a row from *both* signed rosters never shrinks the verifier-owned denominator.
  result = gate.regrade(tmp_path, **_BATCH, enrollment=enrolled, submitted={})
  assert result["rows"]["asymmetric"]["verdict"] == "INCOMPLETE"
  assert result["at"]["AT-02"] == result["at"]["AT-07"] == "INCOMPLETE"
  assert result["rows"]["quad"]["target"] == "cu_c2_n4"
  assert result["rows"]["asymmetric"]["target"] == "cu_c2_n3"
  enrolled["asymmetric"] = enrolled["quad"]
  result = gate.regrade(tmp_path, **_BATCH, enrollment=enrolled, submitted={})
  assert "dual/cancel0" in result["rows"]["asymmetric"]["errors"][0]
  assert result["verdict"] == "INCOMPLETE"
  # Even after inventing additional nonce slots, the actual quad target cannot satisfy N3.
  base = tmp_path / "functional/asymmetric"
  (base / "build").mkdir(parents=True)
  lib = base / "build/libcn_cosim.so"
  lib.write_bytes(b"unloaded library bytes")
  _store(base, "build/build_meta.json", {"schema": "cn_cosim_build/v1", "target": "cu_c2_n4"})
  with pytest.raises(CaptureError, match="input_error: wrong functional provider"):
    gate._grade(base, floor["rows"]["asymmetric"], {})


@pytest.mark.parametrize("field", list(_BATCH))
def test_identity_cannot_be_resigned_under_another_session(tmp_path: Path, field: str) -> None:
  row = _ledger(gate.requirements()["rows"]["quota"])
  row[field] = "7" * len(_BATCH[field])
  result = gate.regrade(tmp_path, **_BATCH, enrollment={"quota": row}, submitted={"quota": row})
  assert result["verdict"] == result["at"]["AT-02a"] == "input_error"
  assert "subject, registration or launch mismatch" in result["rows"]["quota"]["errors"][0]


def test_sessions_cannot_alias_another_row_or_mode(tmp_path: Path) -> None:
  specs = gate.requirements()["rows"]
  rows = {k: _ledger(specs[k]) for k in ("quota", "quota_r5", "am_rotation")}
  rows["quota_r5"]["runs"]["normal"] = rows["quota"]["runs"]["passive"]
  runs = rows["am_rotation"]["runs"]
  runs["skew_hold/passive"] = runs["hold/normal"]
  result = gate.regrade(tmp_path, **_BATCH, enrollment=rows, submitted={})
  assert result["verdict"] == result["at"]["AT-02a"] == result["at"]["AT-02b"] == "input_error"
  for key in ("quota_r5", "am_rotation"):
    assert "reused functional session nonce" in result["rows"][key]["errors"][0]


def test_control_cannot_alias_raw_member_or_drop_an_indirectly_read_pin(tmp_path: Path) -> None:
  spec = gate.requirements()["rows"]["am_rotation"]
  enrolled, submitted = _ownership_tree(tmp_path, spec)
  base = tmp_path / "functional/am_rotation"
  src, dst = "run/base/passive/edges.jsonl", "run/hold/passive/edges.jsonl"
  (base / src).write_bytes(b"independent rows\n")
  with pytest.raises(CaptureError, match="INCOMPLETE: no signed member pin: run/base/passive/edges"):
    gate._members(tmp_path, spec, enrolled, submitted, set())
  (base / dst).hardlink_to(base / src)
  submitted["members"].update({src: sha(base / src), dst: sha(base / dst)})
  with pytest.raises(CaptureError, match="input_error: aliased functional raw member"):
    gate._members(tmp_path, spec, enrolled, submitted, set())


def test_member_and_setup_resealing_are_separate_boundaries(tmp_path: Path) -> None:
  spec = gate.requirements()["rows"]["quota"]
  enrolled, submitted = _ownership_tree(tmp_path, spec)
  base = tmp_path / "functional/quota"
  pin = "build/build_meta.json"
  path = _store(base, pin, {"target": "cu_c2_n3"})
  submitted["members"][pin] = sha(path)
  enrolled["setup_sha256"] = submitted["setup_sha256"] = digest({pin: sha(path)})
  _store(base, pin, {"target": "cu_c2_n4"})
  with pytest.raises(CaptureError, match="input_error: changed functional member"):
    gate._members(tmp_path, spec, enrolled, submitted, set())
  submitted["members"][pin] = sha(path)
  with pytest.raises(CaptureError, match="input_error: functional setup changed"):
    gate._members(tmp_path, spec, enrolled, submitted, set())


def test_predrive_failure_beats_missing_rows_and_is_not_a_report_claim(tmp_path: Path) -> None:
  spec = gate.requirements()["rows"]["affine"]
  enrolled, submitted = _ownership_tree(tmp_path, spec)
  base = gate._members(tmp_path, spec, enrolled, submitted, set())
  key = f"run/{gate._POLICY}.json"
  (base / key).unlink()
  del submitted["members"][key]
  result = gate.regrade(
    tmp_path, **_BATCH, enrollment={"affine": enrolled}, submitted={"affine": submitted}
  )
  assert result["verdict"] == "INCOMPLETE"
  assert "abi.json" in result["rows"]["affine"]["errors"][0]
  enrolled, submitted = _ownership_tree(tmp_path, spec, refused=False)
  result = gate.regrade(
    tmp_path, **_BATCH, enrollment={"affine": enrolled}, submitted={"affine": submitted}
  )
  assert result["verdict"] == result["at"]["AT-04"] == "FAIL"
  assert "unattached policy" in result["rows"]["affine"]["errors"][0]
  assert result["at"]["AT-06"] == "INCOMPLETE"
  result = gate.regrade(
    tmp_path, **_BATCH, enrollment={"affine": enrolled}, submitted={"affine": submitted, "AT-06": "PASS"}
  )
  assert result["verdict"] == "input_error"
  assert result["at"]["AT-04"] == "FAIL"


def test_at06_requires_integer_contexts_and_boolean_control(tmp_path: Path) -> None:
  identity = {"scenario": {"contexts": [0, 1], "require_dual_falu": True}}
  for mode in ("normal", "passive"):
    doc: dict = identity | {"mode": mode, "admissions": [], "nonce": digest(mode)[:32]}
    if mode == "passive":
      doc["scenario"] = {"contexts": [False, 1.0], "require_dual_falu": 1}
    _store(tmp_path, f"{mode}/manifest.json", doc)
  with pytest.raises(CaptureError, match="input_error: wrong AT-06"):
    gate._rvv_identity(tmp_path, identity)


def test_native_tail_has_no_obligation_to_publish_expected_count() -> None:
  tail = "matmul_kblock_tail"
  oracle = {tail: short_tail_legacy_case()}
  report = {"macs": 5, "observed_flags": {"ctx_slot": 0, "ctx_generation": 7}}
  owners = gate._native_owners(tail, report, oracle)
  assert owners[0, 7][1].vtfmm_steps == 5
  forged = report | {"macs": 16, "expected_vtfmm_steps": 16}
  assert gate._native_owners(tail, forged, oracle)[0, 7][1].vtfmm_steps == 5
