"""C054 (W7-02, W7-03, W7-06) permanent tests for C4 numeric aggregation & CN-G3 stage gate.

Exercises:
  - `G3.yaml` spec-vs-evaluator drift rejection (exit 1)
  - Missing `inputs.json` fail-closed refusal (exit 3; never scans `out/` by mtime)
  - All W7 §8 C4 negative classes: bit flip, precision widening / ULP relaxation / KD-01 Spike Inf,
    FP16 substitution (both byte-level BF16->binary16 and metadata), RVV impersonating VME
  - C052 family completeness gate (dropping `softmax_online`, `scan`, or `scalar`, or marking
    a family `BLOCKED` -> FAIL explicitly naming the missing/unpassed family)
  - Exit code 2 (`BLOCKED`) when a required C4 oracle class returns `BLOCKED`
  - Exit code 3 (`MISSING_OR_TAMPERED`) for hash mismatch, dangling reference, `incomplete.json`,
    and C6 `NOT_FULLY_REPLAYABLE` truncated windows (quota drop, missing trailer, missing blob)
  - Explicit C069 honesty (`behavioral_replay_claimed is False`, `c6_scope`)
  - Real `cn gate --stage G3` subprocess execution against `out/coral_nexus/C053/attempt-002`
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
H = REPO / "hardware/coral_nexus"
CN = H / "scripts/cn.sh"
G3_DIR = H / "verification/gates"
C053_ATTEMPT = REPO / "out/coral_nexus/C053/attempt-002"

if str(G3_DIR) not in sys.path:
  sys.path.insert(0, str(G3_DIR))

import g3_gate  # noqa: E402


def _sha(p: Path) -> str:
  return hashlib.sha256(p.read_bytes()).hexdigest()


def _make_clean_trace_dir(run_dir: Path) -> Path:
  tdir = run_dir / "trace"
  bdir = tdir / "blobs"
  bdir.mkdir(parents=True, exist_ok=True)
  blob_bytes = b"\x01\x02\x03\x04"
  blob_sha = hashlib.sha256(blob_bytes).hexdigest()
  (bdir / f"{blob_sha}.bin").write_bytes(blob_bytes)
  probes_lines = [
    json.dumps({"schema": "cn_probe/v1", "tile": 0}),
    json.dumps({"event": "end", "records": 2, "complete": True}),
  ]
  probes_p = tdir / "probes.txt"
  probes_p.write_text("\n".join(probes_lines) + "\n", encoding="utf-8")
  win_p = tdir / "window.json"
  win_p.write_text(json.dumps({"window_id": "w0", "gap_status": "none"}) + "\n", encoding="utf-8")
  ev = {
    "schema": "cn_c041_trace_archive/v1",
    "counts": {"dropped_by_quota": 0, "records": 10},
    "observer": {
      "non_json_values": 0,
      "unserializable_lines": 0,
      "withheld_open_at_end": [],
      "sample_errors": [],
      "errors": {"0": []},
    },
    "probe": {"status": "present", "sha256": _sha(probes_p)},
    "files": {
      "probes.txt": {"kind": "probe", "len": probes_p.stat().st_size, "sha256": _sha(probes_p)},
      "window.json": {"kind": "cs1_log", "len": win_p.stat().st_size, "sha256": _sha(win_p)},
    },
    "blob_manifest": [{"blob_kind": "payload", "len": len(blob_bytes), "sha256": blob_sha}],
  }
  (tdir / "evidence.json").write_text(json.dumps(ev, indent=2) + "\n", encoding="utf-8")
  return run_dir


def test_g3_spec_consistency_and_drift_refusal(tmp_path: Path) -> None:
  ok, errs = g3_gate._check_spec(g3_gate.G3_SPEC_PATH)
  assert ok and not errs

  drifted = tmp_path / "G3_drifted.yaml"
  spec = yaml.safe_load(g3_gate.G3_SPEC_PATH.read_text(encoding="utf-8"))
  spec["required_checks"] = spec["required_checks"][:-1]
  drifted.write_text(yaml.safe_dump(spec, sort_keys=False), encoding="utf-8")
  ok2, errs2 = g3_gate._check_spec(drifted)
  assert not ok2
  assert any("GATE_SPEC_DRIFT" in e for e in errs2)


def test_g3_missing_inputs_exits_3_and_never_guesses_out(tmp_path: Path) -> None:
  out_dir = tmp_path / "empty_gate"
  proc = subprocess.run(
    ["bash", str(CN), "gate", "--stage", "G3", "--out", str(out_dir)],
    cwd=REPO,
    capture_output=True,
    text=True,
    check=False,
  )
  assert proc.returncode == 3, proc.stdout + proc.stderr
  report = json.loads((out_dir / "cs1_g3.json").read_text(encoding="utf-8"))
  assert report["verdict"] == "MISSING_OR_TAMPERED"
  assert report["exit_code"] == 3
  assert report["behavioral_replay_claimed"] is False
  assert report["c6_scope"] == "window_integrity_only_c069_deferred"
  assert any("MISSING_INPUTS_MANIFEST" in e for e in report["integrity_errors"])


def test_g3_precision_ulp_and_fp16_substitution_guards() -> None:
  # Policy & precision widening keys must be caught recursively.
  hits = g3_gate._scan_forbidden_precision(
    {
      "allow_kd01_relaxation": True,
      "nested": {"ulp_tolerance": 1, "dtype": "fp16", "output_dtype": "binary16"},
    }
  )
  assert any("POLICY_VIOLATION" in h and "allow_kd01_relaxation" in h for h in hits)
  assert any("POLICY_VIOLATION" in h and "ulp_tolerance" in h for h in hits)
  assert any("FP16_SUBSTITUTION_FORBIDDEN" in h and "fp16" in h for h in hits)
  assert any("FP16_SUBSTITUTION_FORBIDDEN" in h and "binary16" in h for h in hits)

  # BF16 one and a finite BF16 value that overflows FP16.
  assert g3_gate._bf16_u16_to_fp16_u16(0x3F80) == 0x3C00
  assert g3_gate._bf16_u16_to_fp16_u16(0x7B80) == 0x7C00


def test_g3_c6_window_integrity_rejects_truncation_quota_and_missing_blob(tmp_path: Path) -> None:
  clean = _make_clean_trace_dir(tmp_path / "clean")
  assert g3_gate._check_c6_window_integrity(clean, "clean", is_vme=False) == []

  # 1. Quota drop -> NOT_FULLY_REPLAYABLE
  qdir = tmp_path / "quota"
  shutil.copytree(clean, qdir)
  ev = json.loads((qdir / "trace/evidence.json").read_text(encoding="utf-8"))
  ev["counts"]["dropped_by_quota"] = 1
  (qdir / "trace/evidence.json").write_text(json.dumps(ev), encoding="utf-8")
  errs = g3_gate._check_c6_window_integrity(qdir, "quota", is_vme=False)
  assert any("NOT_FULLY_REPLAYABLE" in e and "dropped_by_quota" in e for e in errs)

  # 2. Missing probes.txt completion trailer -> NOT_FULLY_REPLAYABLE
  tdir = tmp_path / "no_trailer"
  shutil.copytree(clean, tdir)
  (tdir / "trace/probes.txt").write_text(
    json.dumps({"schema": "cn_probe/v1", "tile": 0}) + "\n", encoding="utf-8"
  )
  errs2 = g3_gate._check_c6_window_integrity(tdir, "no_trailer", is_vme=False)
  assert any("NOT_FULLY_REPLAYABLE" in e for e in errs2)

  # 3. Missing blob -> NOT_FULLY_REPLAYABLE
  bdir = tmp_path / "no_blob"
  shutil.copytree(clean, bdir)
  for f in (bdir / "trace/blobs").iterdir():
    f.unlink()
  errs3 = g3_gate._check_c6_window_integrity(bdir, "no_blob", is_vme=False)
  assert any("NOT_FULLY_REPLAYABLE" in e and "missing blob" in e for e in errs3)

  # 4. incomplete.json present -> NOT_FULLY_REPLAYABLE
  idir = tmp_path / "incomplete"
  shutil.copytree(clean, idir)
  (idir / "incomplete.json").write_text('{"reason":"timeout"}\n', encoding="utf-8")
  errs4 = g3_gate._check_c6_window_integrity(idir, "incomplete", is_vme=False)
  assert any("incomplete.json" in e for e in errs4)


def test_g3_inputs_tamper_and_dangling_run_manifest_exit_3(tmp_path: Path) -> None:
  # Tampered SHA-256 in inputs.json must fail closed with exit 3.
  fake_file = tmp_path / "dummy.json"
  fake_file.write_text('{"ok": true}\n', encoding="utf-8")
  inputs = {
    "schema": g3_gate.INPUTS_SCHEMA,
    "stage": "G3",
    "inputs": {
      k: {"path": str(fake_file), "sha256": "0" * 64, "check_type": ct}
      for k, ct in g3_gate.EXPECTED_INPUT_CHECK_TYPES.items()
    },
    "run_manifests": [
      {
        "scenario": "w3_vme_families",
        "subcase": "matmul_kblock",
        "path": str(tmp_path / "does_not_exist.json"),
        "sha256": "1" * 64,
        "check_type": "run_manifest_seal_and_trace",
      }
    ],
  }
  idx = tmp_path / "inputs.json"
  idx.write_text(json.dumps(inputs, indent=2) + "\n", encoding="utf-8")
  gate_doc, rc = g3_gate.evaluate_g3_gate(idx, tmp_path / "out")
  assert rc == 3
  assert gate_doc["verdict"] == "MISSING_OR_TAMPERED"
  assert any("HASH_MISMATCH" in e for e in gate_doc["integrity_errors"])
  assert any("MISSING_EVIDENCE" in e for e in gate_doc["integrity_errors"])


def test_g3_blocked_oracle_exits_2_never_promoted_to_pass(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch, real_c053_inputs: Path
) -> None:
  if not (C053_ATTEMPT / "acceptance/receipt.json").is_file():
    pytest.skip("C053 attempt-002 evidence absent in this checkout")

  gate_dir = tmp_path / "gate_blocked"
  idx = real_c053_inputs
  orig_verify = g3_gate.c4_numeric.verify_manifest

  def fake_verify_blocked(mpath: Path | str, vout: Path | str) -> dict[str, Any]:
    rep = orig_verify(mpath, vout)
    # Simulate an unimplemented C4 oracle class returning BLOCKED on T-29 while everything else is clean.
    for v in rep.get("c4_numeric") or []:
      if v.get("t_id") == "T-29":
        v["t_verdict"] = "BLOCKED"
        v["notes"] = "BLOCKED(oracle 证据不足)"
        v["checker"][0]["status"] = "BLOCKED"
    rep["verified"] = False
    return rep

  monkeypatch.setattr(g3_gate.c4_numeric, "verify_manifest", fake_verify_blocked)
  gate_doc, rc = g3_gate.evaluate_g3_gate(idx, gate_dir)
  assert rc == 2, gate_doc
  assert gate_doc["verdict"] == "BLOCKED"
  assert not gate_doc["failures"]
  assert not gate_doc["integrity_errors"]
  assert any("T-29" in b for b in gate_doc["blocked"])


@pytest.fixture(scope="module")
def real_c053_inputs(tmp_path_factory: pytest.TempPathFactory) -> Path:
  if not (C053_ATTEMPT / "acceptance/receipt.json").is_file():
    pytest.skip("C053 attempt-002 evidence absent in this checkout")
  base = tmp_path_factory.mktemp("c054_real")
  idx = g3_gate.build_inputs_manifest(C053_ATTEMPT, base / "preparation")
  proof_dir = base / "mutations"
  g3_gate.run_g3_gate_mutations(idx, proof_dir)
  return g3_gate.build_inputs_manifest(
    C053_ATTEMPT, base / "gate", g3_mutation_proof=proof_dir / "mutation_proof.json"
  )


def test_g3_real_c053_subprocess_pass_and_cn_verdict_schema(real_c053_inputs: Path) -> None:
  gate_dir = real_c053_inputs.parent
  proc = subprocess.run(
    ["bash", str(CN), "gate", "--stage", "G3", "--out", str(gate_dir)],
    cwd=REPO,
    capture_output=True,
    text=True,
    check=False,
  )
  assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-2000:]
  gate_doc = json.loads((gate_dir / "cs1_g3.json").read_text(encoding="utf-8"))
  assert gate_doc["schema"] == g3_gate.GATE_SCHEMA
  assert gate_doc["verdict"] == "PASS"
  assert gate_doc["exit_code"] == 0
  assert gate_doc["behavioral_replay_claimed"] is False
  assert gate_doc["c6_scope"] == "window_integrity_only_c069_deferred"
  for cname in g3_gate.REQUIRED_G3_CHECKS:
    assert gate_doc["checks"][cname]["pass"] is True, f"check {cname} failed: {gate_doc['checks'][cname]}"

  # Verify family completeness: all 31 C052 bindings (15 compute x [full, tail] + scalar_ctl_v1).
  fam = json.loads((gate_dir / "family_completeness.json").read_text(encoding="utf-8"))
  assert fam["complete"] is True
  assert fam["passed_bindings"] == 31 and fam["total_bindings"] == 31
  assert fam["missing_families"] == [] and fam["unpassed_families"] == []
  assert fam["deferred_families_g4"] == ["gather", "scatter"]

  # Verify strict cn_verdict/1 schema & non-empty CS1_LOG/BIT_ORACLE evidence on every G3 T-row.
  trows = json.loads((gate_dir / "t_row_verdicts.json").read_text(encoding="utf-8"))
  covered = trows["covered_verdicts"]
  assert len(covered) == 8
  required_fields = {
    "schema",
    "run_id",
    "scenario_id",
    "t_id",
    "t_verdict",
    "phase",
    "checker",
    "evidence",
    "t_scope",
    "notes",
  }
  for row in covered:
    assert required_fields.issubset(row.keys())
    assert row["schema"] == "cn_verdict/1"
    assert row["t_verdict"] == "PASS"
    assert any(e["kind"] == "CS1_LOG" and e["t_id"] == row["t_id"] for e in row["evidence"])
  matrix = {r["t_id"]: r for r in yaml.safe_load(g3_gate.TMATRIX_PATH.read_text())["rows"]}
  t28 = next(r for r in covered if r["sub_id"] == "T-28/n1")
  assert not g3_gate._missing_evidence(matrix, "T-28/n1", t28["evidence"])
  assert g3_gate._missing_evidence(
    matrix, "T-28/n1", [e for e in t28["evidence"] if e["kind"] != "BIT_ORACLE"]
  ) == {"BIT_ORACLE"}
  dual = json.loads((gate_dir / "dual_witness.json").read_text())
  switch = dual["switch"]
  a, b = switch["a"], switch["b"]
  assert a["ctx"] == 0 and b["ctx"] == 1
  assert (
    switch["a_lease_start"] <= a["issue"] < b["issue"] < b["retire"] < a["retire"] <= switch["a_lease_end"]
  )
  assert dual["issue_sha256"] == json.loads(real_c053_inputs.read_text())["inputs"]["dual_issue"]["sha256"]
  assert len({r["expected_sha256"] for r in dual["roles"]}) == 2
  assert all(r["actual_sha256"] == r["expected_sha256"] and r["bytes"] == 512 for r in dual["roles"])
  assert [d["t_id"] for d in trows["deferred_cs2"]] == ["T-28/n2", "T-31/cs2_completion", "T-68/n2"]

  # Verify KD-01..KD-04 registry & real KD-01 diagnostics.
  kd = gate_doc["kd_registry"]
  assert kd["adjudicated_ids"] == ["KD-01", "KD-02", "KD-03", "KD-04"]
  assert kd["silent_deviations"] == 0
  assert len(kd["kd01_diagnostics"]) >= 6


@pytest.mark.parametrize(
  "mutant_id,expected_substr",
  [
    ("G3M3_fp16_substitution", "bitwise mismatch"),
    ("G3M4_rvv_impersonating_vme", "VME_ENGINE_IMPERSONATION"),
    ("G3M6_missing_family", "softmax_online"),
    ("G3M7_dangling_manifest_ref", "MISSING_EVIDENCE"),
    ("G3M9_truncated_window_c6", "NOT_FULLY_REPLAYABLE"),
    ("G3M5_expected_tamper", "DUAL_EXPECTED_MISMATCH:ctx0"),
    ("G3M11_observed_flags", "malignant flags mismatch"),
  ],
)
def test_g3_real_targeted_negative_mutations(
  real_c053_inputs: Path, mutant_id: str, expected_substr: str
) -> None:
  proof = json.loads((real_c053_inputs.parent.parent / "mutations/mutation_proof.json").read_text())
  res = next(row for row in proof["mutants"] if row["id"] == mutant_id)
  assert res["killed"] is True, res
  assert any(expected_substr in r for r in res["reasons"]), res


@pytest.mark.parametrize("key", (*g3_gate.REQUIRED_INPUT_KEYS, "g3_mutation_proof"))
@pytest.mark.parametrize("damage", ("omit", "missing_file", "wrong_hash"))
def test_incomplete_input_is_structured_integrity_error(
  real_c053_inputs: Path, tmp_path: Path, key: str, damage: str
) -> None:
  doc = json.loads(real_c053_inputs.read_text())
  # The proof lives outside the checkout when pytest runs from a temporary directory.
  for entry in doc["inputs"].values():
    entry["path"] = str(g3_gate._resolve_ref_path(entry["path"], real_c053_inputs.parent))
  if damage == "omit":
    del doc["inputs"][key]
  elif damage == "missing_file":
    doc["inputs"][key]["path"] = str(tmp_path / "absent")
  else:
    doc["inputs"][key]["sha256"] = "0" * 64
  (tmp_path / "inputs.json").write_text(json.dumps(doc))
  assert g3_gate.main(["--out", str(tmp_path)]) == 3
  result = json.loads((tmp_path / "cs1_g3.json").read_text())
  assert result["verdict"] == "MISSING_OR_TAMPERED"
  assert any(key in err for err in result["integrity_errors"])


@pytest.mark.parametrize("wrong_type", (True, False))
def test_receipt_identity_is_not_just_a_digest(
  real_c053_inputs: Path, tmp_path: Path, wrong_type: bool
) -> None:
  doc = json.loads(real_c053_inputs.read_text())
  for entry in doc["inputs"].values():
    entry["path"] = str(g3_gate._resolve_ref_path(entry["path"], real_c053_inputs.parent))
  rp = tmp_path / "other_attempt/acceptance/receipt.json"
  rp.parent.mkdir(parents=True)
  shutil.copyfile(doc["inputs"]["c053_loader_rejections" if wrong_type else "c053_receipt"]["path"], rp)
  doc["inputs"]["c053_receipt"].update(path=str(rp), sha256=_sha(rp))
  (tmp_path / "inputs.json").write_text(json.dumps(doc))
  assert g3_gate.main(["--out", str(tmp_path)]) == 3
  errs = json.loads((tmp_path / "cs1_g3.json").read_text())["integrity_errors"]
  assert ("INVALID_C053_RECEIPT" if wrong_type else "C053_ATTEMPT_MISMATCH:c053_receipt") in errs


@pytest.mark.parametrize("damage", ("baseline", "empty", "duplicate", "wrong_reason", "wrong_exit"))
def test_proof_requires_paired_semantic_evidence(real_c053_inputs: Path, damage: str) -> None:
  p = json.loads((real_c053_inputs.parent.parent / "mutations/mutation_proof.json").read_text())
  baseline = g3_gate._baseline_digest(json.loads(real_c053_inputs.read_text()))
  if damage == "baseline":
    p["baseline_sha256"] = "0" * 64
  elif damage == "empty":
    p["mutants"].clear()
  elif damage == "duplicate":
    p["mutants"][0] = p["mutants"][1]
  elif damage == "wrong_reason":
    p["mutants"][0]["reasons"] = ["unrelated failure"]
  else:
    p["mutants"][0]["exit_code"] = 3
  assert g3_gate._proof_errors(p, baseline)


@pytest.mark.parametrize("ctx1_offset", (None, 10000))
def test_no_single_or_serial_switch_witness(tmp_path: Path, ctx1_offset: int | None) -> None:
  src = C053_ATTEMPT / "cosim/w3_vme_dual_contention/dual"
  if not src.is_dir():
    pytest.skip("C053 dual RTL archive absent")
  for name in ("probe", "report.json", "manifest.json", "output_ctx0.bin", "output_ctx1.bin"):
    (tmp_path / name).symlink_to(src / name)
  with (tmp_path / "retirements.jsonl").open("w") as dest:
    for line in (src / "retirements.jsonl").read_text().splitlines():
      rec = json.loads(line)
      if rec["words"][0] == 1:
        if ctx1_offset is None:
          continue
        rec["edge_ordinal"] += ctx1_offset
      print(json.dumps(rec), file=dest)
  _, numeric, switch = g3_gate._dual_witness(tmp_path, tmp_path)
  assert not numeric and "NO_DUAL_INFLIGHT_SWITCH" in switch


def test_same_retire_order_with_no_outstanding_op(tmp_path: Path) -> None:
  src = C053_ATTEMPT / "cosim/w3_vme_dual_contention/dual"
  if not src.is_dir():
    pytest.skip("C053 dual RTL archive absent")
  (tmp_path / "probe").mkdir()
  issue = Path("probe/issue_raw.jsonl")
  shutil.copyfile(src / issue, tmp_path / issue)
  for name in ("retirements.jsonl", "probe/vme_region_raw.jsonl"):
    (tmp_path / name).symlink_to(src / name)
  probe, errs = g3_gate.g3_chk.parse_vme_region_probe(tmp_path / "probe/vme_region_raw.jsonl")
  assert probe is not None and not errs
  tasks = json.loads((src / "report.json").read_text())["accepted_tasks"]
  assert g3_gate._inflight_switch(tmp_path, probe["inst_states"], tasks) is not None
  g3_gate._delay_outstanding_a(tmp_path)

  def accepts(path: Path) -> dict[tuple[int, int], tuple[int, int, int]]:
    result = {}
    for line in path.open():
      row = json.loads(line)
      if row.get("event") == "issue_edge":
        for lane in row["lanes"]:
          if lane["valid"] and lane["ready"]:
            key = (row["issue_ctx"], lane["op_seq"])
            assert key not in result
            result[key] = (row["edge"], lane["pc"], lane["inst"])
    return result

  before, after = accepts(src / issue), accepts(tmp_path / issue)
  assert before.keys() == after.keys() and before != after
  for line in (src / "retirements.jsonl").read_text().splitlines():
    r = json.loads(line)
    w = r["words"]
    key = (w[0], w[2])
    assert before[key][1:] == after[key][1:] == (w[4], w[5])
    assert after[key][0] < r["edge_ordinal"]
  assert g3_gate._inflight_switch(tmp_path, probe["inst_states"], tasks) is None


def test_c4_read_only_input_two_outputs(tmp_path: Path) -> None:
  src = C053_ATTEMPT / "cosim/c4_numeric_runs/t29_vme_malignant"
  if not src.is_dir():
    pytest.skip("C053 T-29 RTL archive absent")
  rdir = tmp_path / "source"
  rdir.mkdir()
  for name in ("oracle_input.json", "dut_output.json"):
    shutil.copyfile(src / name, rdir / name)
  manifest = tmp_path / "manifest.json"
  manifest.write_text(json.dumps({"c4_numeric": [{"t_id": "T-29", "run_dir": str(rdir)}]}))
  rdir.chmod(0o555)
  try:
    with ThreadPoolExecutor(max_workers=2) as pool:
      outputs = [tmp_path / "a", tmp_path / "b"]
      results = list(pool.map(lambda out: g3_gate.c4_numeric.verify_manifest(manifest, out), outputs))
    pins = []
    for out, res in zip(outputs, results, strict=True):
      assert res["verified"]
      ref = res["c4_numeric"][0]["evidence"][0]
      assert Path(ref["path"]).is_relative_to(out) and _sha(Path(ref["path"])) == ref["sha256"]
      pins.append(ref["sha256"])
    assert pins[0] == pins[1] and not (rdir / "oracle_reference.json").exists()
  finally:
    rdir.chmod(0o755)
