"""Prepare a self-contained fixed-target workspace from the real C053 native C2 build."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
from pathlib import Path

HERE = Path(__file__).resolve().parent
TOP = "Arbiter6_OwnedRegfileWriteDataIO"


def sha(path: Path) -> str:
  with path.open("rb") as stream:
    return hashlib.file_digest(stream, "sha256").hexdigest()


def prepare(build: Path, out: Path, framework: Path) -> None:
  ws = out / "writeback"
  ws.mkdir()
  meta = json.loads((build / "build_meta.json").read_text())
  work = build / "work"
  if (meta["bazel_target"], meta["context_count"], meta["vme_native"]) != (
    "//sim/cabi:libcn_cosim_vme_c2.so",
    2,
    True,
  ):
    raise ValueError("not the native oneTile C2 build")
  if (
    sha(build / "libcn_cosim.so") != meta["library_sha256"]
    or sha(work / "materialize_manifest.json") != meta["materialize_manifest_sha256"]
  ):
    raise ValueError("build receipt digest mismatch")
  (core,) = (work / "bazel-root").glob(
    "*/execroot/_main/bazel-out/k8-opt/bin/nexus/core_store_tap_c2_native/NexusScalarCoreC2.sv"
  )
  text = core.read_bytes()
  (block,) = re.finditer(rb"^module " + TOP.encode() + rb"\(.*?^endmodule\b[^\n]*\n", text, re.M | re.S)
  if b"`" in block[0] or b"  " + TOP.encode() + b" arb (" not in text:
    raise ValueError("cannot extract the instantiated, self-contained leaf verbatim")
  (ws / "candidate.v").write_bytes(block[0])
  for name in ("FrozenSpec.lean", "iface.json", "Rewrite.lean", "proof.term"):
    shutil.copyfile(HERE / name, ws / name)
  shutil.copyfile(HERE / "writeback-contract.txt", ws / "spec.txt")
  for name, source in [
    ("SpecIR", framework / "method/stage1/leanspec/lean"),
    ("LeanRTL", framework / "method/stage2/framework"),
  ]:
    shutil.copytree(source / name, ws / name)
    shutil.copyfile(source / f"{name}.lean", ws / f"{name}.lean")
  shutil.copyfile(
    framework / "method/stage2/refinement/lean/FrozenRefinement.lean", ws / "FrozenRefinement.lean"
  )
  shutil.copyfile(framework / "lean-toolchain", ws / "lean-toolchain")
  libs = ("SpecIR", "LeanRTL", "FrozenSpec", "FrozenContract", "FrozenRefinement", "Imported")
  (ws / "lakefile.toml").write_text(
    'name = "T05Writeback"\n' + "".join(f'\n[[lean_lib]]\nname = "{name}"\n' for name in libs)
  )
  pins = {
    "build": str(build),
    "library_sha256": meta["library_sha256"],
    "materialize_manifest_sha256": meta["materialize_manifest_sha256"],
    "core": str(core),
    "core_sha256": sha(core),
    "module_range_bytes": list(block.span()),
    "module_sha256": sha(ws / "candidate.v"),
    "spec_sha256": sha(ws / "FrozenSpec.lean"),
    "interface_sha256": sha(ws / "iface.json"),
  }
  (out / "provenance.json").write_text(json.dumps(pins, indent=2) + "\n")


if __name__ == "__main__":
  parser = argparse.ArgumentParser(description=__doc__)
  for arg in ("build", "out", "framework"):
    parser.add_argument(arg, type=Path)
  args = parser.parse_args()
  prepare(args.build.resolve(), args.out.resolve(), args.framework.resolve())
