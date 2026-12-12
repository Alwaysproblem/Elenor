"""Import an actual CU RTL leaf and independently check its fixed form. Run with LeanHardware/env.sh."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path


def run(hardware: Path, spec: Path, rtl: Path, out: Path) -> None:
  from refinement_checks import check
  from refinement_contract import write_contract

  def digest(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()

  top = json.loads((spec / "iface.json").read_bytes())["module"]
  out.mkdir()
  ws = out / "workspace"
  ws.mkdir()
  for name in ("FrozenSpec.lean", "iface.json", "Rewrite.lean", "proof.term"):
    shutil.copy2(spec / name, ws / name)
  (ws / "spec.txt").write_text(f"Fixed observational equivalence of {top} only; no whole-Tile claim.\n")
  shutil.copy2(rtl, ws / "candidate.v")
  shutil.copy2(hardware / "lean-toolchain", ws)
  for name, base in [("SpecIR", "method/stage1/leanspec/lean"), ("LeanRTL", "method/stage2/framework")]:
    shutil.copytree(hardware / base / name, ws / name)
    shutil.copy2(hardware / base / f"{name}.lean", ws)
  shutil.copy2(hardware / "method/stage2/refinement/lean/FrozenRefinement.lean", ws)
  (ws / "lakefile.toml").write_text(
    'name = "CuLeaf"\n'
    + "".join(
      f'\n[[lean_lib]]\nname = "{lib}"\n'
      for lib in ("SpecIR", "LeanRTL", "FrozenSpec", "FrozenContract", "FrozenRefinement", "Imported")
    )
  )
  subprocess.run(
    [
      sys.executable,
      "-m",
      "v2lean.import_refinement",
      str(ws / "candidate.v"),
      top,
      str(out / "import"),
      "--framework-root",
      str(hardware),
      "--kind",
      "symbolic",
      "--no-build",
    ],
    check=True,
  )
  shutil.copy2(out / "import/Imported.lean", ws)
  shutil.copy2(out / "import/report.json", ws / "import-report.json")
  imp = json.loads((ws / "import-report.json").read_bytes())
  write_contract(ws, top, imp)
  subprocess.run(["lake", "update"], cwd=ws, check=True)
  r = check(ws, out / "cold", cold=True)
  if not r["ok"]:
    raise SystemExit(r.get("tail", "fixed target rejected"))
  assert (
    digest(rtl) == digest(ws / "candidate.v") == imp["source_sha256"]
    and digest(ws / "FrozenSpec.lean") == digest(spec / "FrozenSpec.lean")
    and r["final_impl_sha256"] == imp["implementation_sha256"]
  )
  print(
    json.dumps(
      {
        "classification": "PROVED",
        "scope": top,
        "source_sha256": digest(rtl),
        "spec_sha256": digest(spec / "FrozenSpec.lean"),
        "imported_sha256": r["final_impl_sha256"],
      }
    )
  )


if __name__ == "__main__":
  parser = argparse.ArgumentParser(description=__doc__)
  for key in ("framework", "spec", "rtl", "out"):
    parser.add_argument(key, type=Path)
  a = parser.parse_args()
  run(a.framework.resolve(), a.spec.resolve(), a.rtl.resolve(), a.out.resolve())
