"""Replay the T001 one-factor rejection controls without changing the recorded run."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import yaml

H = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(H / "scripts"))
import cu_baseline as baseline  # noqa: E402


def check(attempt: Path) -> dict[str, str]:
  diagnoses = {}
  for key, why in (
    ("budget", "stale run budget"),
    ("oracle", "missing or substituted registered oracle"),
    ("library", "wrong native library target"),
    ("tree", "stale materialized RTL"),
    ("labels", "swapped expected labels survived"),
  ):
    with tempfile.TemporaryDirectory(dir=attempt.parent, prefix=".control-") as tmp:
      copy = Path(tmp)
      for name in ("env", "sources", "packages", "prereg.yaml", "run"):
        (copy / name).symlink_to(attempt / name)
      (copy / "build").mkdir()
      for name in ("libcn_cosim.so", "work"):
        (copy / "build" / name).symlink_to(attempt / "build" / name)
      meta = baseline.load(attempt / "build/build_meta.json")
      scenario = yaml.safe_load((attempt / "scenario.yaml").read_text())
      mat = baseline.load(attempt / "current_materialization.json")
      scenario["package_root"] = str((copy / "packages").relative_to(baseline.ROOT))
      if key == "budget":
        scenario["max_cycles"] += 1
      elif key == "oracle":
        scenario["oracle_scenario"] = "absent.yaml"
      elif key == "library":
        meta["vme_native"] = False
      elif key == "tree":
        mat["work_tree_digest"] = "0" * 64
      (copy / "build/build_meta.json").write_text(json.dumps(meta))
      (copy / "current_materialization.json").write_text(json.dumps(mat))
      (copy / "scenario.yaml").write_text(yaml.safe_dump(scenario, sort_keys=False))
      try:
        if key == "labels":
          # The production driver accepted unchanged bytes. Disable only its exact byte comparator;
          # now both crossed labels would pass. The real T001 negative control must turn red.
          with patch("pipeline_validator.cosim.native_vme.compare_bytes_exact", return_value=()):
            baseline.grade(attempt, artifacts=copy)
        else:
          baseline.preflight(copy)
      except ValueError as exc:
        if str(exc) != why:
          raise
        diagnoses[key] = str(exc)
      else:
        raise ValueError(f"control survived: {key}")
  return diagnoses


if __name__ == "__main__":
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("attempt", type=Path)
  print(json.dumps(check(parser.parse_args().attempt.resolve()), indent=2, sort_keys=True))
