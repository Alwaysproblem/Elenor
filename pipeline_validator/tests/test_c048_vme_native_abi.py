"""Independent CN_VME_NATIVE extension tests (C048).

These exercise only the negotiation/validation/transport-decoding layer. They never stand in for
oneTile evidence: no DUT output, flags value or numeric result is claimed here.
"""

from __future__ import annotations

import inspect
import re
import struct
from pathlib import Path

import pytest

from pipeline_validator.cosim import abi as cn_abi
from pipeline_validator.cosim.program_service import ProgramImage, ProgramService, TrustedVmeProgramSetup
from pipeline_validator.cosim.rtl_backend import RtlTileBackend

REPO = Path(__file__).resolve().parents[2]
H = REPO / "hardware/coral_nexus"
VME_HEADER = H / "sim/cabi/cn_vme.h"
POL_HEADER = (0x01 << 56) | (1 << 55)  # is_vme
POL_COMMIT = 0x05 << 56
POLICY = (POL_HEADER, POL_COMMIT)


def _trusted_vme(**overrides):
  kwargs = {
    "program_id": 7,
    "version": 3,
    "package_hash": b"\x11" * 32,
    "program_epoch": 0,
    "slot_address": 0x1000,
    "text_base": 0x1000,
    "text_bytes": 64,
    "text_sha256": b"\x22" * 32,
    "entry_pc": 0x1000,
    "vme_policy_words": POLICY,
    "asm_ranges": ((0, 16), (32, 48)),
  }
  kwargs.update(overrides)
  return TrustedVmeProgramSetup(**kwargs)


def _result_record() -> cn_abi.CollectedRecord:
  payload = bytearray(cn_abi.CN_VME_RESULT_BYTES)

  def put64(index: int, value: int) -> None:
    struct.pack_into("<Q", payload, index * 4, value)

  def put32(index: int, value: int) -> None:
    struct.pack_into("<I", payload, index * 4, value)

  put32(0, 1)  # ctx_slot
  put32(1, 9)  # ctx_generation
  put32(2, 1)  # snapshot valid
  put32(3, 0b10100)  # VME OF|NV
  put32(4, 0b00001)  # RVV NX
  put32(5, 1)  # task_key_valid
  put64(6, 7)  # program_id
  put64(8, 0)  # program_epoch
  put64(10, 0x1000)  # slot_address
  put64(12, 3)  # version
  put64(14, 11)  # launch_generation
  put64(16, 10)  # root_launch_generation
  put64(18, 4)  # dispatch_ordinal
  put64(20, 99)  # task_id
  put64(22, 0)  # context_handle
  put64(24, 1234)  # accepting edge ordinal
  put32(26, 1)  # vme_valid
  return cn_abi.CollectedRecord(
    slot_id=1,
    kind=cn_abi.CN_REC_VME_RESULT,
    byte_len=cn_abi.CN_VME_RESULT_BYTES,
    metadata_kind=cn_abi.CN_META_VME_RESULT_EDGE,
    metadata_value=1234,
    data=bytes(payload),
  )


def test_trusted_vme_setup_keeps_legacy_default_and_rejects_native_without_ranges():
  legacy = _trusted_vme(asm_ranges=())
  with pytest.raises(ValueError, match="VME_RANGE_INVALID"):
    legacy.to_native_setup()
  native = _trusted_vme()
  carrier = native.to_native_setup()
  assert carrier.asm_ranges == ((0, 16), (32, 48))
  assert carrier.policy_words == POLICY


@pytest.mark.parametrize(
  "ranges",
  [
    ((0, 16), (8, 24)),  # overlap
    ((16, 32), (0, 16)),  # decreasing
    ((0, 16), (16, 16)),  # empty interval
    ((0, 16), (48, 80)),  # beyond text_bytes
    ((0, 16), (16, 18)),  # not 4-byte aligned
  ],
)
def test_trusted_vme_setup_rejects_invalid_ranges(ranges):
  with pytest.raises(ValueError):
    _trusted_vme(asm_ranges=ranges)


def test_vme_setup_rejects_ninth_interval():
  eight = tuple((i * 8, i * 8 + 4) for i in range(8))
  assert _trusted_vme(asm_ranges=eight).to_native_setup().asm_ranges == eight
  nine = tuple((i * 4, i * 4 + 4) for i in range(9))
  with pytest.raises(ValueError, match="at most 8"):
    cn_abi.VmeSetup(
      program_id=7,
      version=3,
      package_hash=b"\x11" * 32,
      program_epoch=0,
      slot_address=0x1000,
      text_base=0x1000,
      text_bytes=64,
      text_sha256=b"\x22" * 32,
      entry_pc=0x1000,
      policy_words=POLICY,
      asm_ranges=nine,
    )


def test_vme_result_record_decodes_twin_ledgers_and_task_key():
  record = _result_record()
  result = cn_abi.VmeTaskResult.from_record(record)
  assert (result.ctx_slot, result.ctx_generation) == (1, 9)
  assert result.vme_flags == 0b10100
  assert result.flags_valid is True
  assert result.rvv_flags == 0b00001
  assert (result.program_id, result.program_version, result.program_epoch) == (7, 3, 0)
  assert result.slot_address == 0x1000
  assert result.edge_ordinal == 1234
  assert result.package_hash == b""
  assert result.task_key is not None
  assert result.task_key.launch_generation == 11
  assert result.task_key.root_launch_generation == 10
  assert result.task_key.dispatch_ordinal == 4
  assert result.task_key.task_id == 99
  assert result.task_key.context_handle == 0


def test_vme_result_requires_both_ledgers_valid():
  record = _result_record()
  data = bytearray(record.data)
  struct.pack_into("<I", data, 26 * 4, 0)
  result = cn_abi.VmeTaskResult.from_record(
    cn_abi.CollectedRecord(
      slot_id=record.slot_id,
      kind=record.kind,
      byte_len=record.byte_len,
      metadata_kind=record.metadata_kind,
      metadata_value=record.metadata_value,
      data=bytes(data),
    )
  )
  assert result.flags_valid is False
  assert result.vme_valid is False


def test_parse_collect_buffer_keeps_vme_record_payload():
  record = _result_record()
  raw = bytearray(8 + 24 + cn_abi.CN_VME_RESULT_BYTES)
  struct.pack_into("<II", raw, 0, 1, len(raw))
  struct.pack_into(
    "<IIIIQ",
    raw,
    8,
    record.slot_id,
    record.kind,
    record.byte_len,
    record.metadata_kind,
    record.metadata_value,
  )
  raw[32:] = record.data
  parsed = cn_abi.parse_collect_buffer(memoryview(raw))
  assert len(parsed) == 1
  assert parsed[0].kind == cn_abi.CN_REC_VME_RESULT
  assert cn_abi.VmeTaskResult.from_record(parsed[0]) == cn_abi.VmeTaskResult.from_record(record)


def test_header_constants_match_python_binding():
  text = VME_HEADER.read_text()
  wanted = {
    "CN_VME_ABI_VERSION": cn_abi.CN_VME_ABI_VERSION,
    "CN_VME_CAPABILITY": cn_abi.CN_VME_CAPABILITY,
    "CN_VME_MAX_POLICY_WORDS": cn_abi.CN_VME_MAX_POLICY_WORDS,
    "CN_VME_MAX_ASM_RANGES": cn_abi.CN_VME_MAX_ASM_RANGES,
    "CN_VME_MAX_RESULT_LANES": cn_abi.CN_VME_MAX_RESULT_LANES,
    "CN_REC_VME_RESULT": cn_abi.CN_REC_VME_RESULT,
    "CN_META_VME_RESULT_EDGE": cn_abi.CN_META_VME_RESULT_EDGE,
    "CN_VME_RESULT_WORDS": cn_abi.CN_VME_RESULT_WORDS,
    "CN_EP_VME_RESULT_RANGE": cn_abi.CN_EP_VME_RESULT_RANGE,
    "CN_EP_VME_SNAPSHOT_COLLISION": cn_abi.CN_EP_VME_SNAPSHOT_COLLISION,
  }
  for name, value in wanted.items():
    match = re.search(rf"#define\s+{name}\s+(0x[0-9A-Fa-f]+|\d+)u?", text)
    assert match, f"{name} missing from cn_vme.h"
    assert int(match.group(1), 0) == value


def test_backend_has_independent_vme_parameter_and_conflict_fails_closed():
  params = inspect.signature(RtlTileBackend.__init__).parameters
  assert "vme_setups" in params and "setups" in params
  with pytest.raises(cn_abi.CnAbiError) as ei:
    RtlTileBackend(0, vme_setups=(_trusted_vme(),), setups=(_trusted_vme().to_c039_setup(),))
  assert ei.value.code == "VME_SETUP_CONFLICT"


def test_rvv_companions_cannot_bypass_native_setup_authority():
  vme = _trusted_vme()
  raw = vme.to_c039_setup()
  non_vme = _trusted_vme(vme_policy_words=(0x01 << 56, POL_COMMIT))
  for kwargs, code in (
    ({}, "VME_SETUP_CONFLICT"),
    ({"setups": (raw,), "vme_setups": (vme,)}, "VME_SETUP_CONFLICT"),
    ({"vme_setups": (vme, vme)}, "VME_SETUP_CONFLICT"),
    ({"vme_setups": (non_vme,)}, "VME_SETUP_INVALID"),
    ({"vme_setups": (_trusted_vme(asm_ranges=()),)}, "VME_SETUP_INVALID"),
    ({"vme_setups": (_trusted_vme(vme_policy_words=(POL_HEADER,)),)}, "VME_SETUP_INVALID"),
    ({"vme_setups": (vme,)}, "RVV_COMPANION_INVALID"),
  ):
    with pytest.raises(cn_abi.CnAbiError) as caught:
      RtlTileBackend(0, is_unit_stub=False, rvv_companions=(raw,), **kwargs)
    assert caught.value.code == code


def test_v2_only_stub_library_reports_missing_capability():
  if not cn_abi.DEFAULT_STUB.is_file():
    pytest.skip("stub library not built")
  try:
    abi = cn_abi.load(cn_abi.DEFAULT_STUB, verify_hash=False)
  except cn_abi.CnAbiError as exc:
    if exc.code == "HOST_GLIBC_TOO_OLD":
      pytest.skip("container-built library cannot be dlopened on this host")
    raise
  with pytest.raises(cn_abi.CnAbiError) as ei:
    abi.vme_abi_info()
  assert ei.value.code == "VME_EXTENSION_UNAVAILABLE"


def test_program_service_projects_registered_image_ranges_only():
  text = b"\x00\x00\x00\x00" * 16
  image = ProgramImage(7, 3, b"\x11" * 32, 0, text, vme_policy_words=POLICY, asm_ranges=((0, 16), (32, 48)))
  legacy_image = ProgramImage(8, 3, b"\x12" * 32, 0, text, vme_policy_words=POLICY)
  service = ProgramService()
  service.register_image(image)
  service.register_image(legacy_image)
  native = service.trusted_vme_setup(7, 3, image.package_hash, slot_address=0x1000)
  assert native.to_native_setup().asm_ranges == ((0, 16), (32, 48))
  # No function argument can substitute ranges, and an unsealed image never becomes native.
  with pytest.raises(TypeError):
    service.trusted_vme_setup(7, 3, image.package_hash, slot_address=0x1000, asm_ranges=((0, 8),))
  legacy = service.trusted_vme_setup(8, 3, legacy_image.package_hash, slot_address=0x1000)
  with pytest.raises(ValueError, match="VME_RANGE_INVALID"):
    legacy.to_native_setup()


@pytest.mark.parametrize("ranges", [((0, 6),), ((2, 8),)])
def test_program_image_rejects_misaligned_ranges(ranges):
  with pytest.raises(ValueError, match="4-byte aligned"):
    ProgramImage(7, 3, b"\x11" * 32, 0, b"\x00" * 64, vme_policy_words=POLICY, asm_ranges=ranges)


def test_backend_rejects_ambiguous_snapshot_identity():
  a = _trusted_vme(package_hash=b"\x11" * 32)
  b = _trusted_vme(package_hash=b"\x33" * 32)
  with pytest.raises(cn_abi.CnAbiError) as ei:
    RtlTileBackend(0, vme_setups=(a, b))
  assert ei.value.code == "VME_SETUP_AMBIGUOUS"
