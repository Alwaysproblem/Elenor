"""G2 must distinguish missing upstream proof from a contradictory or altered receipt."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hardware.coral_nexus.verification import g2_native_gate as gate


def test_uncontrolled_or_inconsistent_run_cannot_be_promoted(tmp_path: Path) -> None:
  manifest = tmp_path / "manifest.json"
  report = tmp_path / "report.json"
  end = tmp_path / "run_end.json"
  manifest.write_text("{}")
  report.write_text('{"verdict":"PASS"}')
  seal = {
    "schema": "cn_cosim_run_end/v1",
    "controlled_completion": False,
    "verdict": "PASS",
    "manifest_sha256": gate.digest(manifest),
    "report_sha256": gate.digest(report),
  }
  end.write_text(json.dumps(seal))
  with pytest.raises(gate.Rejected, match="uncontrolled completion"):
    gate.sealed(manifest)
  report.write_text('{"verdict":"BLOCKED"}')
  end.write_text(json.dumps({**seal, "controlled_completion": True, "report_sha256": gate.digest(report)}))
  with pytest.raises(gate.Rejected, match="conflicting verdicts"):
    gate.sealed(manifest)


def test_missing_and_retampered_inputs_have_distinct_verdicts(tmp_path: Path) -> None:
  index = tmp_path / "inputs.json"
  artifact = tmp_path / "receipt.json"
  artifact.write_text("{}")
  index.write_text(
    json.dumps(
      {
        "schema": "cn_g2_inputs/v1",
        "inputs": [{"kind": "c038_release", "path": artifact.name, "sha256": gate.digest(artifact)}],
      }
    )
  )
  artifact.unlink()
  result = gate.evaluate(index)
  assert result["verdict"] == "BLOCKED" and not result["errors"]
  artifact.write_text('{"verdict":"PASS"}')
  result = gate.evaluate(index)
  assert result["verdict"] == "FAIL" and "wrong digest" in result["errors"][0]
