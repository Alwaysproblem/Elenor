"""C048 VME build CLI: the view check has ONE authority (W5-03).

``cn package`` for a vme_frame binding must reject a view whose dims disagree with the compiled
control plane even when the element count (and therefore the byte size) is identical: the CLI
reuses the production Loader's launch check instead of a shape-product shortcut.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from pipeline_validator.package import binding_ir  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
H = REPO / "hardware/coral_nexus"
CN = H / "scripts/cn.sh"
C2 = H / "configs/cs1_c2.yaml"


def _vme_bindings() -> list[str]:
  """The collection's vme_frame rows: the C049 rvv_frame rows are a different class contract."""
  return [
    row["binding"]
    for row in yaml.safe_load((H / "kernels/bindings/cs1_reference.yaml").read_text())["bindings"]
    if (binding_ir.kernel_registration(row["kernel_id"]) or {}).get("launch_rule") == "vme_frame"
  ]


def _package(binding: Path, out: Path) -> subprocess.CompletedProcess[str]:
  return subprocess.run(
    ["bash", str(CN), "package", "--binding", str(binding), "--config", str(C2), "--out", str(out)],
    capture_output=True,
    text=True,
  )


def test_equal_bytes_different_shape_is_refused_by_the_loader_check(tmp_path: Path) -> None:
  spec = yaml.safe_load((H / "kernels/bindings/matmul_kblock.yaml").read_text())
  view = spec["manifest_kernel"]["ins"][0]
  assert view["shape"] == [32, 16]
  assert view["shape"][0] * view["shape"][1] * 2 == 1024  # the same bytes as [16, 32]
  view["shape"] = [16, 32]
  mutant = tmp_path / "matmul_kblock_reshaped.yaml"
  mutant.write_text(yaml.safe_dump(spec, sort_keys=False))

  proc = _package(mutant, tmp_path / "pkg")
  assert proc.returncode == 1, proc.stderr
  assert "VME_VIEWS_MISMATCH" in proc.stderr
  assert not (tmp_path / "pkg" / "host_only").exists()  # refused before any measurement
  assert not (tmp_path / "pkg" / "A").exists()


@pytest.mark.parametrize("binding", _vme_bindings())
def test_the_unmodified_binding_publishes_a_native_release(tmp_path: Path, binding: str) -> None:
  out = tmp_path / "pkg"
  proc = _package(H / "kernels/bindings" / binding, out)
  assert proc.returncode == 0, proc.stderr
  for member in ("release.yaml", "slot_freeze.json", "A/package.json", "B/package.json"):
    assert (out / member).is_file(), member
  # the leaf proof is retained beside the native image: zero CSR instructions, last instruction ret
  leaf = json.loads((out / "host_only/host_resource_report.json").read_text())
  assert leaf["native_publish"] == "refused"
  assert all(image["csr_instructions"] == 0 for image in leaf["measured"])
  package = json.loads((out / "A/package.json").read_text())
  entry = package["binding_manifest"]["kernels"][0]
  assert entry["slot_pin"]["slot"] == "A" and entry["slot_pin"]["program_id"] == 1
  assert entry["native_entry"]["asm_ranges"]
  release = yaml.safe_load((out / "release.yaml").read_text())
  assert release["schema"] == "cn_program_scenario/v1"
  assert release["slot_freeze"] == "slot_freeze.json"
  assert set(release["slots"]) == {"A", "B"}
  assert release["slots"]["A"]["hbm_iova"] == 0x300000
  assert release["slots"]["B"]["hbm_iova"] == 0x301000
  spec = yaml.safe_load((H / "kernels/bindings" / binding).read_text())["manifest_kernel"]
  assert set(release["launch_bindings"]) == {v["external"] for v in (*spec["ins"], *spec["outs"])}
  assert "policy" not in release and "native_entry" not in release["slots"]["A"]
  assert release["release"]["freeze_sha256"] == entry["slot_pin"]["freeze_sha256"]
  # the production consumer, not a private reader, accepts this release
  from pipeline_validator.cosim.program_prepare import load_program_release

  verified = load_program_release(out / "release.yaml", out, config_path=C2)
  assert set(verified.packages) == {"A", "B"}
  assert {slot: pkg.package_hash for slot, pkg in verified.packages.items()} == {
    "A": json.loads((out / "A/package.json").read_text())["package_hash"],
    "B": json.loads((out / "B/package.json").read_text())["package_hash"],
  }


def test_the_loader_rereads_asm_symbols_from_the_shipped_image(tmp_path: Path) -> None:
  from pipeline_validator.package import PackageError
  from pipeline_validator.package.seal import verify_native_entry

  out = tmp_path / "pkg"
  proc = _package(H / "kernels/bindings/matmul_kblock.yaml", out)
  assert proc.returncode == 0, proc.stderr
  package = json.loads((out / "A/package.json").read_text())
  image = (out / "A/image.elf").read_bytes()
  verify_native_entry(package, image)  # the sealed ranges are the ELF's own symbols
  entry = package["binding_manifest"]["kernels"][0]
  entry["native_entry"]["asm_ranges"][0][1] += 4  # a range the symbols do not support
  with pytest.raises(PackageError) as caught:
    verify_native_entry(package, image)
  assert caught.value.code == "NATIVE_ENTRY_MISMATCH"
  entry["native_entry"]["asm_ranges"] = [[0, 4]]
  with pytest.raises(PackageError) as caught:
    verify_native_entry(package, image)
  assert caught.value.code == "NATIVE_ENTRY_MISMATCH"


def _set_symbol_shndx(elf: bytes, name: str, shndx: int) -> bytes:
  """Change ONLY one symbol's st_shndx field in the real ELF's SHT_SYMTAB."""
  import struct

  buf = bytearray(elf)
  shoff = struct.unpack_from("<I", buf, 32)[0]
  shentsize, shnum = struct.unpack_from("<HH", buf, 46)
  sections = []
  for index in range(shnum):
    base = shoff + index * shentsize
    fields = struct.unpack_from("<IIIIIIIIII", buf, base)
    sections.append(
      {"type": fields[1], "offset": fields[4], "size": fields[5], "link": fields[6], "entsize": fields[9]}
    )
  (symtab,) = [s for s in sections if s["type"] == 2]
  strtab = sections[symtab["link"]]
  entsize = symtab["entsize"] or 16
  for offset in range(symtab["offset"], symtab["offset"] + symtab["size"], entsize):
    st_name = struct.unpack_from("<I", buf, offset)[0]
    start = strtab["offset"] + st_name
    end = buf.index(b"\x00", start)
    if bytes(buf[start:end]).decode("ascii") == name:
      struct.pack_into("<H", buf, offset + 14, shndx)
      return bytes(buf)
  raise AssertionError(f"{name} not in the symtab")


def test_a_marker_outside_the_executable_segment_is_rejected(tmp_path: Path) -> None:
  from pipeline_validator.package import PackageError
  from pipeline_validator.package.seal import verify_native_entry

  out = tmp_path / "pkg"
  proc = _package(H / "kernels/bindings/matmul_kblock.yaml", out)
  assert proc.returncode == 0, proc.stderr
  package = json.loads((out / "A/package.json").read_text())
  image = (out / "A/image.elf").read_bytes()
  verify_native_entry(package, image)
  # SHN_ABS: the same value, no longer defined by the executable PT_LOAD
  mutant = _set_symbol_shndx(image, "__cn_asm_begin_0", 0xFFF1)
  assert mutant != image
  with pytest.raises(PackageError) as caught:
    verify_native_entry(package, mutant)
  assert caught.value.code == "NATIVE_ENTRY_MISMATCH"
