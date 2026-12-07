"""C049: a published RVV release must load from its actual two independent slot images."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
import yaml

from pipeline_validator.cosim.program_prepare import load_program_release
from pipeline_validator.package.instruction_coverage import (
  InstructionCoverageError,
  audit_text,
  decode_form,
)

H = Path(__file__).resolve().parents[2] / "hardware/coral_nexus"
BINDINGS = H / "kernels/bindings"
CONFIG = H / "configs/cs1_c2.yaml"
ROWS = yaml.safe_load((BINDINGS / "cs1_reference.yaml").read_text())["bindings"]


def package(binding: Path, out: Path) -> subprocess.CompletedProcess[str]:
  return subprocess.run(
    [
      "bash",
      str(H / "scripts/cn.sh"),
      "package",
      "--binding",
      str(binding),
      "--config",
      str(CONFIG),
      "--out",
      str(out),
    ],
    capture_output=True,
    text=True,
    check=False,
  )


@pytest.mark.parametrize("row", [r for r in ROWS if r["mode_table"] == "none"], ids=lambda r: r["kernel"])
def test_actual_rvv_images_reload_with_their_own_operands(row: dict, tmp_path: Path) -> None:
  binding = BINDINGS / row["binding"]
  source = yaml.safe_load(binding.read_text())["manifest_kernel"]
  out = tmp_path / "slots"
  built = package(binding, out)
  assert built.returncode == 0, built.stderr
  release = load_program_release(out / "release.yaml", out, config_path=CONFIG)
  assert set(release.packages) == {"A", "B"}
  assert set(release.bindings) == {v["external"] for v in (*source["ins"], *source["outs"])}
  for slot, loaded in release.packages.items():
    pkg = json.loads((out / slot / "package.json").read_text())
    (entry,) = pkg["binding_manifest"]["kernels"]
    assert loaded.package_hash == pkg["package_hash"]
    assert entry["linked_slot"]["slot"] == slot
    assert entry["kernel_id"] == row["kernel_id"] and entry["equation"] == source["equation"]
    assert "policy_pin" not in entry and entry["region"]["chains"] == []
    assert [v["handle"] for v in entry["launch_descriptors"]] == [
      v["handle"] for v in (*source["ins"], *source["outs"])
    ]
    if row["family"] == "rope":
      assert entry["table_source"] == source["table_source"]


@pytest.mark.parametrize(("stem", "field"), [("rvv_add", "equation"), ("rope", "table_source")])
def test_rvv_build_refuses_missing_semantics(stem: str, field: str, tmp_path: Path) -> None:
  binding = yaml.safe_load((BINDINGS / f"{stem}.yaml").read_text())
  del binding["manifest_kernel"][field]
  mutant = tmp_path / f"{stem}.yaml"
  mutant.write_text(yaml.safe_dump(binding))
  out = tmp_path / "refused"
  built = package(mutant, out)
  assert built.returncode == 1 and field in built.stderr.lower(), built.stderr
  assert not list(out.rglob("package.json")) and not (out / "release.yaml").exists()


@pytest.mark.parametrize(
  ("accepted", "rejected"),
  [
    (0xCC847057, 0x80C5F557),  # vsetivli vs register-supplied vsetvl
    (0xCD12F057, 0xCD32F057),  # e32,m2 vs unmeasured LMUL
    (0x02005007, 0x03005007),  # vle16 vs fault-only-first
    (0x00005027, 0x00805027),  # masked vse16 vs nonzero sumop
    (0x4A0E9057, 0x4A0E1057),  # adjacent vs1 conversion opcode
    (0x480E9057, 0x48001057),  # masked narrowing vs a different arithmetic form
    (0x02001057, 0x2A431257),  # positively covered vfadd vs vfsgnjx
    (0x82431257, 0x86431257),  # positively covered vfdiv.vv vs unmodelled adjacent funct6
  ],
)
def test_neighbor_encodings_do_not_inherit_coverage(accepted: int, rejected: int) -> None:
  table = json.loads((H / "verification/oracle/oracle_capability.json").read_text())
  assert audit_text(accepted.to_bytes(4, "little"), table) == 1
  assert decode_form(rejected) is None
  with pytest.raises(InstructionCoverageError, match="INSTRUCTION_NOT_COVERED"):
    audit_text(rejected.to_bytes(4, "little"), table)


def test_recognised_form_requires_a_ready_independent_oracle() -> None:
  table = json.loads((H / "verification/oracle/oracle_capability.json").read_text())
  table["classes"] = [row for row in table["classes"] if row["class_id"] != "rvv.unit_stride_memory"]
  with pytest.raises(InstructionCoverageError, match=r"vle16\.v has no ready oracle"):
    audit_text((0x02005007).to_bytes(4, "little"), table)
