"""C045 / W3-03 Loader-side VME mode/transition/chain policy compiler unit tests."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from pipeline_validator.package import (
  PackageError,
  compile_vme_policy,
  decode_policy_words,
  encode,
  load_text,
  seal,
  validate_mode_table_static,
)
from pipeline_validator.package.vme_policy import (
  DEFAULT_DRAIN_WHITELIST,
  SEED_VTZERO,
  STATE_CLEARED,
  STATE_MODE_BASE,
  STATE_NONE,
  mtype_value,
)
from pipeline_validator.tests.test_w5_package import EXAMPLE, IMAGE, SEMANTIC, TARGET

REPO = Path(__file__).resolve().parents[2]
H = REPO / "hardware/coral_nexus"


@pytest.fixture(scope="module")
def compiled_text() -> str:
  from pipeline_validator.compiled_program import serialize_compiled_program
  from pipeline_validator.compiler import compile_program
  from pipeline_validator.config import HardwareConfig, SimConfig
  from pipeline_validator.workloads import PowWorkload

  hw = HardwareConfig()
  return serialize_compiled_program(
    compile_program(PowWorkload(num_group_chunks=1, hw=hw).module, hw, SimConfig(fidelity="runtime"))
  )


def _base_vme_pkg(compiled_text: str) -> dict[str, Any]:
  import hashlib

  from pipeline_validator.compiled_program import parse_compiled_program

  pkg = json.loads(EXAMPLE.read_text())
  pkg["image"]["bytes_sha256"] = hashlib.sha256(IMAGE).hexdigest()
  cp = parse_compiled_program(compiled_text)
  pkg["control_plane"] = {
    "schema_version": cp.schema_version,
    "compiler_abi": cp.compiler_abi,
    "artifact_hash": cp.artifact_hash,
    "source_hash": cp.source_hash,
  }
  return seal(pkg, compiled_text=compiled_text, **SEMANTIC())


def test_loader_extracts_reference_vme_policy_and_roundtrips_words(compiled_text: str) -> None:
  pkg = _base_vme_pkg(compiled_text)
  loaded = load_text(encode(pkg), compiled_text=compiled_text, **TARGET())
  pol = loaded.vme_policy
  assert pol.is_vme is True
  assert pol.mode_table_name == "reference"
  assert pol.allow_interblock_vset is True
  assert pol.drain_whitelist_mask == DEFAULT_DRAIN_WHITELIST
  assert pol.seed_method_mask == SEED_VTZERO
  assert len(pol.modes) == 4
  by_name = {m.name: m for m in pol.modes}
  assert by_name["FP32-MAC"].mtype == 16417 and by_name["FP32-MAC"].vtype == 210
  assert by_name["BF16-MAC-TK1"].mtype == 16418 and by_name["BF16-MAC-TK1"].vtype == 457
  assert by_name["BF16-MAC-TK2"].mtype == 16450 and by_name["BF16-MAC-TK2"].vtype == 457
  assert by_name["INT8"].mtype == 16419 and by_name["INT8"].enabled is False
  assert any(t.from_state == STATE_CLEARED and t.restore for t in pol.transitions)
  assert len(pol.chains) == 1 and pol.chains[0].chain_id == 0

  words = pol.to_setup_words()
  dec = decode_policy_words(words)
  assert dec["is_vme"] is True
  assert dec["committed"] is True
  assert dec["mode_count"] == 4 and len(dec["modes"]) == 4
  assert dec["chain_count"] == 1 and len(dec["chains"]) == 1
  assert dec["modes"][0]["mtype"] == 16417 and dec["modes"][0]["vtype"] == 210
  assert dec["modes"][3]["mtwiden"] == 3 and dec["modes"][3]["enabled"] is False
  assert len(pol.policy_sha256()) == 64


def test_tail_and_custom_c048_templates_are_table_driven(compiled_text: str) -> None:
  pkg = _base_vme_pkg(compiled_text)
  # Tail table from frozen w3_vme_mode_tables_v1.json (tm=9, mtype=9250)
  tail_pkg = copy.deepcopy(pkg)
  tail_pkg["binding_manifest"]["kernels"][0]["mode_table"] = "tail"
  tail_pol = compile_vme_policy(tail_pkg, chain_dst_masks={0: 0b0011})
  assert tail_pol.is_vme is True
  assert [m.mtype for m in tail_pol.modes] == [16417, 9250]
  assert tail_pol.chains[0].dst_tile_mask == 0b0011

  # Custom separately-sealed C048 tail template (tm=12, mtype=12322)
  custom_table = {
    "modes": [
      {"name": "FP32-TAIL", "tm": 12, "tk": 1, "mtwiden": 1, "mtype": mtype_value(12, 1, 1), "vtype": 210},
      {"name": "BF16-TAIL", "tm": 12, "tk": 1, "mtwiden": 2, "mtype": mtype_value(12, 1, 2), "vtype": 457},
    ],
    "transitions": [
      {"from": "NONE", "to": "FP32-TAIL"},
      {"from": "FP32-TAIL", "to": "BF16-TAIL"},
      {"from": "BF16-TAIL", "to": "FP32-TAIL"},
      {"from": "FP32-TAIL", "to": "CLEARED"},
      {"from": "CLEARED", "to": "FP32-TAIL", "restore": True},
    ],
  }
  c048_pkg = copy.deepcopy(pkg)
  c048_pkg["binding_manifest"]["kernels"][0]["mode_table"] = "c048_tm12"
  c048_pol = compile_vme_policy(c048_pkg, custom_mode_tables={"c048_tm12": custom_table})
  assert c048_pol.modes[0].mtype == 12321
  assert c048_pol.modes[1].mtype == 12322
  assert (STATE_NONE, STATE_MODE_BASE) in {(t.from_state, t.to_state) for t in c048_pol.transitions}


def test_scalar_kernel_emits_fail_closed_non_vme_policy(compiled_text: str) -> None:
  pkg = _base_vme_pkg(compiled_text)
  pkg["binding_manifest"]["kernels"][0]["mode_table"] = "none"
  pol = compile_vme_policy(pkg)
  assert pol.is_vme is False
  dec = decode_policy_words(pol.to_setup_words())
  assert dec["is_vme"] is False and dec["committed"] is True and dec["modes"] == []


@pytest.mark.parametrize(
  ("mutator", "want_code"),
  [
    (
      lambda t: t["modes"][0].update({"mtwiden": 3, "mtype": mtype_value(16, 1, 3), "vtype": 192}),
      "DISABLED_MTWIDEN_ENABLED",
    ),
    (lambda t: t["modes"][0].update({"tm": 17, "mtype": mtype_value(17, 1, 1)}), "TM_ABOVE_CLAMP"),
    (lambda t: t["modes"][1].update({"tk": 3, "mtype": mtype_value(16, 3, 2)}), "TK_ABOVE_CLAMP"),
    (lambda t: t["modes"][0].update({"mtype": 16386}), "MTYPE_MISMATCH"),
    (lambda t: t["modes"][0].update({"vtype": 0x300}), "VTYPE_RESERVED_BITS"),
    (lambda t: t["modes"][0].update({"vtype": 211}), "VTYPE_LMUL_NOT_DERIVED"),
    (lambda t: t["transitions"][-1].update({"restore": False}), "RESTORE_PREAMBLE_NOT_REQUIRED"),
    (lambda t: t["transitions"].pop(1), "MODE_UNREACHABLE"),
  ],
)
def test_static_mode_table_rejections(mutator: Any, want_code: str) -> None:
  base = {
    "modes": [
      {"name": "FP32-MAC", "tm": 16, "tk": 1, "mtwiden": 1, "mtype": 16417, "vtype": 210, "enabled": True},
      {
        "name": "BF16-MAC-TK1",
        "tm": 16,
        "tk": 1,
        "mtwiden": 2,
        "mtype": 16418,
        "vtype": 457,
        "enabled": True,
      },
    ],
    "transitions": [
      {"from": "NONE", "to": "FP32-MAC"},
      {"from": "FP32-MAC", "to": "BF16-MAC-TK1"},
      {"from": "FP32-MAC", "to": "CLEARED"},
      {"from": "CLEARED", "to": "FP32-MAC", "restore": True},
    ],
  }
  mutator(base)
  with pytest.raises(PackageError) as ei:
    validate_mode_table_static(base)
  assert ei.value.code == want_code


@pytest.mark.parametrize(
  ("steps", "want_code"),
  [
    (["CHAIN_CONTINUE", "CHAIN_FINAL"], "CONTINUE_WITHOUT_FIRST"),
    (["CHAIN_FIRST", "CHAIN_FIRST", "CHAIN_FINAL"], "DUPLICATE_FIRST"),
    (["CHAIN_FIRST", "CHAIN_CONTINUE"], "END_WITH_OPEN_CHAIN"),
    (["CHAIN_FIRST", "CHAIN_FINAL", "CHAIN_CONTINUE"], "ACCUMULATE_AFTER_FINAL"),
    (["CHAIN_FIRST", "BOGUS_KIND"], "UNKNOWN_KIND"),
  ],
)
def test_static_chain_rejections(compiled_text: str, steps: list[str], want_code: str) -> None:
  pkg = _base_vme_pkg(compiled_text)
  pkg["binding_manifest"]["kernels"][0]["region"]["chains"] = [{"id": 0, "steps": steps}]
  with pytest.raises(PackageError) as ei:
    compile_vme_policy(pkg)
  assert ei.value.code == want_code


def test_program_service_vme_policy_transport_reader_and_fail_closed(compiled_text: str) -> None:
  import hashlib

  from pipeline_validator.cosim.program_service import (
    ProgramImage,
    ProgramService,
    ProgramServiceError,
    TrustedVmeProgramSetup,
  )
  from pipeline_validator.cosim.run import (
    CosimInputError,
    scalar_launch_setup_for,
    trusted_setup_for,
    trusted_vme_setup_for,
  )
  from pipeline_validator.cosim.tile_port import BoundaryMessage

  pkg = _base_vme_pkg(compiled_text)
  loaded = load_text(encode(pkg), compiled_text=compiled_text, **TARGET())
  words = loaded.vme_policy.to_setup_words()
  # A legal package is not permission to discard its per-kernel policy on a scalar-only backend.
  with pytest.raises(CosimInputError, match="VME_POLICY_TRANSPORT_UNAVAILABLE"):
    scalar_launch_setup_for(loaded)

  # 1. trusted_vme_setup_for fails closed without program_id on an unlinked package,
  #    and succeeds with explicit program_id or with a C038 linked_slot package.
  with pytest.raises(ValueError, match="program_id is required"):
    trusted_vme_setup_for(loaded)
  vme_setup = trusted_vme_setup_for(loaded, program_epoch=0, program_id=7)
  assert vme_setup.program_id == 7
  assert vme_setup.is_vme is True
  assert vme_setup.vme_policy_words == words
  c039_setup = vme_setup.to_c039_setup()
  assert c039_setup.program_id == 7 and c039_setup.text_bytes == len(loaded.text)
  payload = vme_setup.to_adapter_payload()
  assert payload["vme_policy_words"] == words
  assert payload["policy_sha256"] == vme_setup.policy_sha256

  # Also verify linked_slot delegation matches trusted_setup_for verbatim (for C038 linked packages)
  from types import SimpleNamespace

  linked_view = copy.deepcopy(loaded.to_dict())
  linked_view["binding_manifest"]["kernels"][0]["linked_slot"] = {
    "program_id": 11,
    "text_base": 0,
  }
  linked_loaded = SimpleNamespace(
    view=linked_view,
    text=loaded.text,
    package_hash=loaded.package_hash,
    vme_policy=loaded.vme_policy,
  )
  linked_vme = trusted_vme_setup_for(linked_loaded, program_epoch=0)
  assert linked_vme.to_c039_setup() == trusted_setup_for(linked_loaded)
  assert linked_vme.vme_policy_words == words

  svc = ProgramService()
  pkg_hash = bytes.fromhex(loaded.package_hash)
  img = ProgramImage(
    program_id=vme_setup.program_id,
    version=vme_setup.version,
    package_hash=pkg_hash,
    program_epoch=0,
    text=loaded.text,
    vme_policy_words=words,
  )
  svc.register_image(img)
  svc_setup = svc.trusted_vme_setup(
    vme_setup.program_id,
    vme_setup.version,
    pkg_hash,
    slot_address=vme_setup.slot_address,
    text_base=vme_setup.text_base,
    entry_pc=vme_setup.entry_pc,
  )
  assert svc_setup == vme_setup
  assert svc.stats["policy_setups_emitted"] == 1

  install_msg = BoundaryMessage(
    message_type="PROGRAM_INSTALL",
    channel="PROGRAM",
    direction="G2T",
    fields={
      "program_id": vme_setup.program_id,
      "version": vme_setup.version,
      "package_hash": pkg_hash,
      "program_epoch": 0,
      "slot": 0,
    },
    message_seq=0,
  )
  # Fail-closed before install is armed
  with pytest.raises(ProgramServiceError) as ei:
    svc.policy_words_for_install(install_msg)
  assert ei.value.code == "UNKNOWN_INSTALL"

  svc.handle_install(install_msg)
  assert svc.policy_words_for_install(install_msg) == words
  snap = svc.snapshot()
  inst_key = f"p{vme_setup.program_id}:v{vme_setup.version}:e0"
  assert snap["installs"][inst_key]["policy_word_count"] == len(words)

  inv_msg = BoundaryMessage(
    message_type="PROGRAM_INVALIDATE",
    channel="PROGRAM",
    direction="G2T",
    fields={
      "program_id": vme_setup.program_id,
      "version": vme_setup.version,
      "package_hash": pkg_hash,
      "program_epoch": 0,
    },
    message_seq=1,
  )
  svc.handle_invalidate(inv_msg)
  with pytest.raises(ProgramServiceError) as ei:
    svc.policy_words_for_install(install_msg)
  assert ei.value.code == "UNKNOWN_INSTALL"

  # 3. Fail-closed on missing or malformed vme_policy_words, bad epoch, unknown image, wrong msg
  bare_hash = hashlib.sha256(b"bare_image_no_policy").digest()
  bare_img = ProgramImage(91, 1, bare_hash, 0, b"\x13\x00\x00\x00" * 16)
  svc.register_image(bare_img)
  with pytest.raises(ProgramServiceError) as ei:
    svc.trusted_vme_setup(91, 1, bare_hash, slot_address=0x1000)
  assert ei.value.code == "MISSING_VME_POLICY"
  bare_inst = BoundaryMessage(
    message_type="PROGRAM_INSTALL",
    channel="PROGRAM",
    direction="G2T",
    fields={
      "program_id": 91,
      "version": 1,
      "package_hash": bare_hash,
      "program_epoch": 0,
      "slot": 1,
    },
    message_seq=2,
  )
  svc.handle_install(bare_inst)
  with pytest.raises(ProgramServiceError) as ei:
    svc.policy_words_for_install(bare_inst)
  assert ei.value.code == "MISSING_VME_POLICY"

  bad_hash = hashlib.sha256(b"bad_policy_stream").digest()
  bad_img = ProgramImage(92, 1, bad_hash, 0, b"\x13\x00\x00\x00" * 16, vme_policy_words=(0xDEADBEEF,))
  svc.register_image(bad_img)
  with pytest.raises(ProgramServiceError) as ei:
    svc.trusted_vme_setup(92, 1, bad_hash, slot_address=0x2000)
  assert ei.value.code == "MALFORMED_VME_POLICY"
  with pytest.raises(ValueError, match="malformed vme_policy_words"):
    TrustedVmeProgramSetup(
      program_id=92,
      version=1,
      package_hash=bad_hash,
      program_epoch=0,
      slot_address=0x2000,
      text_base=0x2000,
      text_bytes=64,
      text_sha256=hashlib.sha256(b"\x13\x00\x00\x00" * 16).digest(),
      entry_pc=0x2000,
      vme_policy_words=(0xDEADBEEF,),
    )

  with pytest.raises(ProgramServiceError) as ei:
    svc.trusted_vme_setup(vme_setup.program_id, vme_setup.version, pkg_hash, slot_address=0, epoch=99)
  assert ei.value.code == "EPOCH_MISMATCH"
  with pytest.raises(ProgramServiceError) as ei:
    svc.trusted_vme_setup(999, 1, bare_hash, slot_address=0)
  assert ei.value.code == "UNKNOWN_IMAGE"
  with pytest.raises(ProgramServiceError) as ei:
    svc.policy_words_for_install(inv_msg)
  assert ei.value.code == "BAD_PROGRAM_MESSAGE"


def test_semantic_import_sanity() -> None:
  assert "hw" in SEMANTIC()
