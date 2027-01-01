"""Card V4-09 acceptance: versioned formal cn_cu_v4_onetile/v1 scenarios, custom inputs,
multi-slot & composed two-release compilation, paired normal/passive driver with boundary.json
and Group W1 events, strict O(1)-memory streaming regrader with multi-generation (ctx_slot,
ctx_generation) owners, truncated-tail INCOMPLETE rejection across all 10 streams, oracle-free
execution-facts-only contract vs external oracle PASS, and legacy regression checks."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import struct
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
import yaml

from hardware.coral_nexus.verification.checkers import cu_edges_check, cu_v4_probe_check, cu_v4_regrade
from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_regrade import CuExpected
from hardware.coral_nexus.verification.checkers.cu_v4_probe_check import (
  V4_PROBE_STREAMS,
  load_v4_probe_contract,
)
from hardware.coral_nexus.verification.checkers.cu_v4_return_check import expected_parent_tag
from hardware.coral_nexus.verification.unit.cu import run_n1_execution as n1_run
from pipeline_validator.cosim import abi as cn_abi, cu_capture, cu_plan
from pipeline_validator.cosim.cu_launch import V4Launch, prepare_v4_launch
from pipeline_validator.cosim.native_cu import BOUNDARY_SCHEMA
from pipeline_validator.cosim.run import (
  EXIT_ERROR,
  EXIT_FAIL,
  EXIT_INCOMPLETE,
  REPO_ROOT,
  CosimInputError,
  run_cosim,
)
from pipeline_validator.package.binding_ir import H
from pipeline_validator.package.cu_policy_contract import V4_SCHEMA as POLICY_V4_SCHEMA
from pipeline_validator.package.cu_progress import V4_VERSION, report_digest
from pipeline_validator.tests.test_cu_v4_exec_rtl import _build_v4_kernel_release

V4_BUILD_ROOT_ENV = os.environ.get("CN_CU_V4_BUILD_ROOT")
V4_BUILD_ROOT = Path(V4_BUILD_ROOT_ENV) if V4_BUILD_ROOT_ENV else None

requires_v4_builds = pytest.mark.skipif(
  V4_BUILD_ROOT is None or not (V4_BUILD_ROOT / "v4_n1/libcn_cosim.so").is_file(),
  reason="CN_CU_V4_BUILD_ROOT not set (build v4_n1..4 via CN_BUILD_CU_V4=1 cn build)",
)


def _v4_lib_and_receipt(n: int) -> tuple[Path, str]:
  assert V4_BUILD_ROOT is not None
  bdir = V4_BUILD_ROOT / f"v4_n{n}"
  lib = bdir / "libcn_cosim.so"
  meta = bdir / "build_meta.json"
  assert lib.is_file(), f"missing V4 library {lib}"
  assert meta.is_file(), f"missing V4 build receipt {meta}"
  return lib, hashlib.sha256(meta.read_bytes()).hexdigest()


def _repo_rel(path: Path) -> str:
  return path.resolve().relative_to(REPO_ROOT.resolve()).as_posix()


def _write_bytes(path: Path, data: bytes) -> str:
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_bytes(data)
  return hashlib.sha256(data).hexdigest()


def _write_yaml(path: Path, doc: dict[str, Any]) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")


def _sample_v4_doc(**overrides: Any) -> dict[str, Any]:
  doc: dict[str, Any] = {
    "schema": cu_plan.V4_SCHEMA,
    "target": "cu_c2_n4",
    "release": "out/coral_nexus/V4-09/sample_rel",
    "receipt_sha256": "a" * 64,
    "program_epoch": (1 << 40) + 7,
    "mode": "dual",
    "pins": [0, 1],
    "slots_by_context": {0: "A", 1: "B"},
    "inputs": {
      "A": {"path": "out/coral_nexus/V4-09/a.bin", "sha256": "b" * 64},
      "ctx1_A": {"path": "out/coral_nexus/V4-09/a1.bin", "sha256": "c" * 64},
    },
    "budget": {"max_cycles": 64000},
    "capture": cu_plan.default_v4_capture(4, include_rvv=True),
    "oracle_profile": {"id": "v4_matmul_vrf", "numeric_profile": "w3_bf16_fp32_rod_v1"},
    "witness": None,
  }
  doc.update(overrides)
  return doc


# ---------------------------------------------------------------------------
# 1. Host tests: schema validation, O(1) proof, multi-gen same-slot, truncations
# ---------------------------------------------------------------------------


def test_resolve_v4_plan_positive_and_negative_matrix() -> None:
  # Single-release dual default, swapped, reversed, same-slot, single-pin, composed, witness.
  plan = cu_plan.resolve_v4_plan(_sample_v4_doc())
  assert plan.schema == "cn_cu_v4_onetile/v1"
  assert plan.pins == (0, 1)
  assert plan.slots_by_context == {0: "A", 1: "B"}
  assert plan.composed_release is False

  swapped = cu_plan.resolve_v4_plan(
    _sample_v4_doc(pins=[1, 0], slots_by_context={"0": "B", "1": "A"}, oracle_profile=None)
  )
  assert swapped.pins == (1, 0)
  assert swapped.slots_by_context == {0: "B", 1: "A"}
  assert swapped.oracle_profile is None

  same_slot = cu_plan.resolve_v4_plan(_sample_v4_doc(slots_by_context={0: "A", 1: "A"}))
  assert same_slot.slots_by_context == {0: "A", 1: "A"}

  composed = cu_plan.resolve_v4_plan(
    _sample_v4_doc(
      release={"A": "out/coral_nexus/rel_a", "B": "out/coral_nexus/rel_b"},
      witness={"path": "out/coral_nexus/w.json", "sha256": "d" * 64},
    )
  )
  assert composed.composed_release is True
  assert composed.release_paths["A"] != composed.release_paths["B"]
  assert composed.witness is not None

  n1_ctx1 = cu_plan.resolve_v4_plan(
    _sample_v4_doc(
      target="cu_c2_n1",
      mode="ctx1",
      pins=[1],
      slots_by_context={1: "B"},
      capture=cu_plan.default_v4_capture(1, include_rvv=False),
    )
  )
  assert n1_ctx1.pins == (1,) and n1_ctx1.include_rvv is False

  # V4-13: cu_c2_n1 supports dual mode (context_count=2, W1 serializes or overlaps with RVV).
  n1_dual = cu_plan.resolve_v4_plan(
    _sample_v4_doc(
      target="cu_c2_n1",
      mode="dual",
      pins=[0, 1],
      slots_by_context={0: "A", 1: "B"},
      capture=cu_plan.default_v4_capture(1, include_rvv=False),
    )
  )
  assert n1_dual.pins == (0, 1) and n1_dual.slots_by_context == {0: "A", 1: "B"}

  # Boundary: max_edges == 2^32 accepted; 2^32 + 1 rejected.
  cap_max = cu_plan.default_v4_capture(4)
  cap_max["edges"]["max_edges"] = 1 << 32
  cap_max["probe"]["w4_payload"]["max_edges"] = 1 << 32
  assert cu_plan.resolve_v4_plan(_sample_v4_doc(capture=cap_max)).edge_limits["max_edges"] == 1 << 32

  cap_over = copy.deepcopy(cap_max)
  cap_over["edges"]["max_edges"] = (1 << 32) + 1
  with pytest.raises(CosimInputError):
    cu_plan.resolve_v4_plan(_sample_v4_doc(capture=cap_over))

  cap_probe_over = copy.deepcopy(cap_max)
  cap_probe_over["probe"]["mfe_w6"]["max_edges"] = (1 << 32) + 1
  with pytest.raises(CosimInputError):
    cu_plan.resolve_v4_plan(_sample_v4_doc(capture=cap_probe_over))

  # Negatives: forbidden targets, bool/duplicate slot keys, oracle smuggling, path traversal.
  bad_cases: list[dict[str, Any]] = [
    _sample_v4_doc(target="cu_c2_n3_rvv"),
    _sample_v4_doc(target="cs1_c2"),
    _sample_v4_doc(mode="ctx0", pins=[1], slots_by_context={1: "A"}),
    _sample_v4_doc(slots_by_context={0: "A"}),
    _sample_v4_doc(slots_by_context={False: "A", 1: "B"}),
    _sample_v4_doc(slots_by_context={0: "A", "0": "A", 1: "B"}),
    _sample_v4_doc(slots_by_context={0: "C", 1: "B"}),
    _sample_v4_doc(release="../outside"),
    _sample_v4_doc(release="/etc/passwd"),
    _sample_v4_doc(release={"A": "out/a"}),
    _sample_v4_doc(receipt_sha256="not-a-sha"),
    _sample_v4_doc(program_epoch=-1),
    _sample_v4_doc(program_epoch=True),
    _sample_v4_doc(budget={"max_cycles": 0}),
    _sample_v4_doc(oracle_profile={"id": "x", "numeric_profile": "w3_bf16_fp32_rod_v1", "expected": "00"}),
    _sample_v4_doc(oracle_profile={"id": "x", "numeric_profile": "w3_bf16_fp32_rod_v1", "outputs": {}}),
    _sample_v4_doc(witness={"path": "out/w.json"}),
    {**_sample_v4_doc(), "extra_key": 1},
  ]
  for bad in bad_cases:
    with pytest.raises(CosimInputError):
      cu_plan.resolve_v4_plan(bad)

  # Legacy cn_cu_inputs/v1 resolver remains untouched.
  legacy_doc = {
    "schema": "cn_cu_inputs/v1",
    "target": "cu_c2_n4",
    "package_root": "out/coral_nexus/legacy_pkg",
    "slot": "A",
    "program_epoch": 0,
    "pins": [0, 1],
    "max_cycles": 1000,
    "receipt_sha256": "a" * 64,
    "inputs": {"A": {"path": "out/coral_nexus/a.bin", "sha256": "b" * 64}},
  }
  root, pins, resolved = cu_plan.resolve_inputs_plan(legacy_doc)
  assert pins == (0, 1) and "A" in resolved and root.name == "legacy_pkg"


def _make_synthetic_v4_fixture(
  tmp_path: Path, *, multigen: bool = False, include_rvv: bool = True, legacy_forged_e2: bool = False
) -> tuple[V4Launch, Path, dict[tuple[int, int], str], dict[tuple[int, int], CuExpected]]:
  """Build a self-consistent synthetic v4 normal/passive pair (single-gen or 64-bit multi-gen same-slot)."""
  instances = 4
  last_edge = 5
  # Slot A at 0x0000: 2 words; Slot B at 0x1000: 2 distinct words.
  # Positive fixture executes real distinct ZVT MAC instructions (`vtfmm.alt.tvv` + `ret`) with
  # real E2 tags, `vme_rt` returns, `stall_and_am` parent tags, and MULTI `edges.jsonl` lockstep.
  # `legacy_forged_e2=True` preserves the original invalid `addi` forging `e2_accept` sample for
  # explicit negative testing.
  if legacy_forged_e2:
    word_a0, word_a1 = 0x00000013, 0x00008067
    word_b0, word_b1 = 0x00100013, 0x00008067
  else:
    word_a0, word_a1 = 0xF28810F7, 0x00008067
    word_b0, word_b1 = 0xF29810F7, 0x00008067
  text_a = struct.pack("<2I", word_a0, word_a1)
  text_b = struct.pack("<2I", word_b0, word_b1)
  pkg_hash_a = "1" * 64
  pkg_hash_b = "2" * 64
  epoch = (1 << 40) + 9

  audit_a = {"version": V4_VERSION, "slot": "A", "instruction_count": 2}
  audit_b = {"version": V4_VERSION, "slot": "B", "instruction_count": 2}
  dig_a = report_digest(audit_a)
  dig_b = report_digest(audit_b)

  def fake_pkg(slot: str, text: bytes, pkg_hash: str, p_dig: str, base: int) -> Any:
    return SimpleNamespace(
      package_hash=pkg_hash,
      text=text,
      view={
        "numeric_profile_id": "w3_bf16_fp32_rod_v1",
        "image": {"link_layout": {"text_base": base}},
        "binding_manifest": {
          "kernels": [
            {
              "kernel_version": 2,
              "cu_progress": {"version": V4_VERSION, "sha256": p_dig},
              "setup_policy": {
                "schema": POLICY_V4_SCHEMA,
                "task_pairs": 1,
                "bindings": [
                  {"name": "X", "byte_length": 32, "access": "r"},
                  {"name": "Y", "byte_length": 32, "access": "w"},
                ],
              },
            }
          ]
        },
      },
    )

  pkg_a = fake_pkg("A", text_a, pkg_hash_a, dig_a, 0x0)
  pkg_b = fake_pkg("B", text_b, pkg_hash_b, dig_b, 0x1000)

  def fake_proj(slot: str, pid: int, base: int, text: bytes, pkg_hash: str) -> Any:
    return SimpleNamespace(
      table_version=4,
      task_pairs=1,
      table_sha256=bytes.fromhex(("a" if slot == "A" else "b") * 64),
      identity=SimpleNamespace(
        program_id=pid,
        program_version=2,
        package_hash=bytes.fromhex(pkg_hash),
        program_epoch=epoch,
        slot_address=base,
        text_base=base,
        text_bytes=len(text),
        text_sha256=hashlib.sha256(text).digest(),
        entry_pc=base,
      ),
    )

  proj_a = fake_proj("A", 1, 0x0, text_a, pkg_hash_a)
  proj_b = fake_proj("B", 2, 0x1000, text_b, pkg_hash_b)
  target = yaml.safe_load((H / "configs/cu_c2_n4.yaml").read_bytes())

  cap = cu_plan.default_v4_capture(instances, include_rvv=include_rvv)
  # Use 64-bit ctx_generations > 2^32 for multigen to verify full 64-bit owner handling!
  pins: tuple[int, ...]
  if multigen:
    gen1 = (1 << 33) + 1
    gen2 = (1 << 33) + 2
    owner_specs = [(0, gen1, "A", 1, 0, b"\x11" * 32, 1, 0), (0, gen2, "B", 2, 1, b"\x22" * 32, 0, 4)]
    pins = (0,)
    slots_by_ctx = {0: "A"}
    mode = "ctx0"
  else:
    owner_specs = [(0, 1, "A", 1, 0, b"\x11" * 32, 1, 0), (1, 1, "B", 2, 1, b"\x22" * 32, 0, 4)]
    pins = (0, 1)
    slots_by_ctx = {0: "A", 1: "B"}
    mode = "dual"

  inputs = {"X": b"\x55" * 32} if multigen else {"X": b"\x55" * 32, "ctx1_X": b"\x66" * 32}
  plan = cu_plan.V4Plan(
    schema=cu_plan.V4_SCHEMA,
    target="cu_c2_n4",
    release_paths={"A": tmp_path / "rel", "B": tmp_path / "rel"},
    composed_release=False,
    receipt_sha256="f" * 64,
    program_epoch=epoch,
    mode=mode,
    pins=pins,
    slots_by_context=slots_by_ctx,
    inputs={k: (tmp_path / f"{k}.bin", hashlib.sha256(v).hexdigest()) for k, v in inputs.items()},
    max_cycles=1000,
    edge_limits=cap["edges"],
    probe_limits=cap["probe"],
    include_rvv=include_rvv,
    oracle_profile=None,
    witness=None,
  )
  fake_program = SimpleNamespace(
    target=target,
    release=SimpleNamespace(packages={"A": pkg_a, "B": pkg_b}),
    projections=(proj_a, proj_b),
    slots_by_context=slots_by_ctx,
  )
  identity = {
    "schema": "cn_cu_run_identity/v1",
    "inputs_sha256": {k: hashlib.sha256(v).hexdigest() for k, v in inputs.items()},
    "program_epoch": epoch,
    "scenario": {"schema": cu_plan.V4_SCHEMA, "mode": mode, "pins": list(pins)},
  }
  dual_slot_ver = {"composed_release": False, "slots_verified": ["A", "B"], "slots": {"A": {}, "B": {}}}
  launch = V4Launch(
    plan=plan,
    program=fake_program,  # type: ignore[arg-type]
    programs={},
    progress_by_slot={"A": audit_a, "B": audit_b},
    dual_slot_verification=dual_slot_ver,
    library=tmp_path / "lib.so",
    config=H / "configs/cu_c2_n4.yaml",
    inputs=inputs,
    identity=identity,
  )

  # Build raw normal/ and passive/ captures.
  dest = tmp_path / ("pair_multigen" if multigen else "pair_dual")
  normal, passive = dest / "normal", dest / "passive"
  probe = passive / "probe"
  normal.mkdir(parents=True)
  probe.mkdir(parents=True)

  admissions: list[dict[str, Any]] = []
  private_l2: list[dict[str, Any]] = []
  cap_admitted: list[dict[str, Any]] = []
  prog_admitted: list[dict[str, Any]] = []
  task_events: list[dict[str, Any]] = []
  flags: list[dict[str, Any]] = []
  outputs_map: dict[str, bytes] = {}
  retire_rows: list[dict[str, Any]] = []
  uce_rows: list[dict[str, Any]] = []
  w4_rows: list[dict[str, Any]] = []
  w1_rows: list[dict[str, Any]] = []
  stall_rows: list[dict[str, Any]] = []
  mfe_rows: list[dict[str, Any]] = []
  edges_frontend_e2: dict[tuple[int, int], list[dict[str, Any]]] = {}
  edges_pipeline_vmert: dict[tuple[int, int], list[dict[str, Any]]] = {}
  boundary_routes: list[dict[str, Any]] = []
  boundary_tickets: list[dict[str, Any]] = []
  expected_slots: dict[tuple[int, int], str] = {}
  oracle_map: dict[tuple[int, int], CuExpected] = {}
  ret_hash = hashlib.sha256()

  projs = {"A": proj_a, "B": proj_b}
  words_by_slot = {"A": (0x0, word_a0, word_a1), "B": (0x1000, word_b0, word_b1)}

  def hex_owner(ow: dict[str, Any]) -> dict[str, Any]:
    return {
      "tile_id": ow["tile_id"],
      "ctx_slot": ow["ctx_slot"],
      "ctx_generation": hex(ow["ctx_generation"]),
      "task_key": {k: hex(v) for k, v in ow["task_key"].items()},
    }

  for idx, (ctx, gen, slot, txn_id, dord, out_bytes, vf, rf) in enumerate(owner_specs):
    expected_slots[(ctx, gen)] = slot
    oracle_map[(ctx, gen)] = CuExpected(outputs={"Y": out_bytes}, vme_flags=vf, rvv_flags=rf)
    tk = {
      "launch_generation": 1,
      "root_launch_generation": 1,
      "dispatch_ordinal": dord,
      "task_id": idx,
      "context_handle": 1,
    }
    ow = {"tile_id": 0, "ctx_slot": ctx, "ctx_generation": gen, "task_key": tk}
    bid_in, bid_out = 10 + 2 * idx, 11 + 2 * idx
    admissions.append(
      {
        "owner": ow,
        "frame_generation": idx + 1,
        "bindings": [
          {"binding_id": bid_in, "binding_generation": 1, "binding_bytes": 32, "desc_index": 0},
          {"binding_id": bid_out, "binding_generation": 1, "binding_bytes": 32, "desc_index": 1},
        ],
      }
    )
    private_l2.extend(
      [
        {
          "binding_id": bid_in,
          "ctx_slot": ctx,
          "ctx_generation": gen,
          "allocation_id": f"alloc_in_{idx}",
          "backing_id": f"back_in_{idx}",
          "generation": 1,
        },
        {
          "binding_id": bid_out,
          "ctx_slot": ctx,
          "ctx_generation": gen,
          "allocation_id": f"alloc_out_{idx}",
          "backing_id": f"back_out_{idx}",
          "generation": 1,
        },
      ]
    )
    setup = projs[slot].identity
    holder = {
      "owner": ow,
      "txn_id": txn_id,
      "state": "accepted",
      "program_id": setup.program_id,
      "version": setup.program_version,
      "package_hash": setup.package_hash.hex(),
      "program_epoch": setup.program_epoch,
      "pairs": 1,
      "am_payload_bytes": 2048,
      "terminal_records": 6,
    }
    cap_admitted.append(
      {
        "target_sha256": target["capabilities_sha256"],
        "pair_capacity": 4,
        "task_limit": 2,
        "terminal_capacity": 16,
        "used_pairs": 1,
        "used_terminals": 6,
        "holders": [holder],
        "reserves": idx + 1,
        "releases": idx,
      }
    )
    prog_admitted.append(
      {
        "owner": ow,
        "slot": slot,
        "program_id": setup.program_id,
        "version": setup.program_version,
        "package_hash": setup.package_hash.hex(),
        "ready_seq": idx + 1,
        "refs": 1,
        "bytes_served": setup.text_bytes,
        "slot_address": setup.slot_address,
        "epoch": setup.program_epoch,
      }
    )
    boundary_routes.append(
      {"task_key": tk, "ctx_slot": ctx, "route_seq": idx, "enqueue_edge": 1, "group_cycle": 1}
    )
    boundary_tickets.append(
      {
        "txn_id": txn_id,
        "task_key": tk,
        "accepted_edge": 1 + idx,
        "ctx_slot": ctx,
        "ctx_generation": gen,
        "program_id": setup.program_id,
        "version": setup.program_version,
        "package_hash": setup.package_hash.hex(),
        "slot": setup.slot_address,
        "epoch": setup.program_epoch,
        "local_handle": idx + 1,
      }
    )
    task_events.extend(
      [
        {"type": "PHASE_SIGNAL", "cycle": 2 + idx, "fields": {**tk, "direction": "input_released"}},
        {"type": "PHASE_SIGNAL", "cycle": 3 + idx, "fields": {**tk, "direction": "output_ready"}},
        {
          "type": "RETIRE_READY",
          "cycle": 4 + idx,
          "fields": {**tk, "ctx_slot": ctx, "ctx_generation": gen},
        },
        {
          "type": "TASK_COMPLETION",
          "cycle": 5 + idx,
          "fields": {**tk, "status": "DONE", "first_fault_ref": 0},
        },
      ]
    )
    flags.append({"ctx_slot": ctx, "ctx_generation": gen, "vme": vf, "rvv": rf})
    label = f"ctx{ctx}_gen{gen}_Y" if multigen else f"ctx{ctx}_Y"
    outputs_map[label] = out_bytes

    base_pc, w0, w1 = words_by_slot[slot]
    gen32 = gen & 0xFFFFFFFF
    mac_tag = expected_parent_tag(ctx, gen, 0)
    for op_seq, (pc_off, word) in enumerate(((0, w0), (4, w1))):
      edge = 2 + idx + op_seq
      words = [0] * len(cn_abi.CN_RETIRE_WORD_NAMES)
      words[0], words[1], words[2], words[4], words[5] = ctx, gen32, op_seq, base_pc + pc_off, word
      retire_rows.append({"tile": 0, "lane": 0, "edge_ordinal": edge, "words": words})
      ret_hash.update(struct.pack("<7I", 0, ctx, gen32, op_seq, 0, base_pc + pc_off, word))
      uce_rows.append(
        {
          "edge": max(1, edge - 1),
          "owner": hex_owner(ow),
          "lane": 0,
          "stage": "issue",
          "op_seq": op_seq,
          "pc": hex(base_pc + pc_off),
          "insn_word": hex(word),
          "parent_tag": None,
          "valid_ready": "11",
        }
      )
      uce_rows.append(
        {
          "edge": edge,
          "owner": hex_owner(ow),
          "lane": 0,
          "stage": "retire",
          "op_seq": op_seq,
          "pc": hex(base_pc + pc_off),
          "insn_word": hex(word),
          "parent_tag": None,
          "valid_ready": "11",
        }
      )
    if legacy_forged_e2:
      uce_rows.append(
        {
          "edge": 2 + idx,
          "owner": hex_owner(ow),
          "lane": 0,
          "stage": "e2_accept",
          "op_seq": 0,
          "pc": hex(base_pc),
          "insn_word": hex(w0),
          "parent_tag": "0x1",
          "valid_ready": "11",
        }
      )
    else:
      uce_rows.append(
        {
          "edge": 1 + idx,
          "owner": hex_owner(ow),
          "lane": 0,
          "stage": "e2_accept",
          "op_seq": 0,
          "pc": hex(base_pc),
          "insn_word": None,
          "parent_tag": hex(mac_tag),
          "valid_ready": "11",
        }
      )
      uce_rows.append(
        {
          "edge": 2 + idx,
          "owner": hex_owner(ow),
          "lane": idx,
          "stage": "return",
          "return_source": "vme_rt",
          "op_seq": 0,
          "pc": None,
          "insn_word": None,
          "parent_tag": hex(mac_tag),
          "valid_ready": "11",
        }
      )
      edges_frontend_e2.setdefault((1 + idx, 0), []).append(
        {"stage": "e2", "lane": 0, "ctx_slot": ctx, "pc": base_pc, "tag": mac_tag}
      )
      edges_pipeline_vmert.setdefault((2 + idx, idx), []).append({"stage": "vmert", "tag": mac_tag})
    w4_rows.append(
      {
        "edge": 2 + idx,
        "owner": hex_owner(ow),
        "frame_generation": hex(idx + 1),
        "path_kind": "bank_write",
        "req_id": "0x1",
        "bank": 0,
        "addr": 0,
        "byte_mask": "0xf",
        "byte_enable": "0xf",
        "payload_hex": "deadbeef",
        "resp_status": 0,
        "visible": 1,
        "last_reader_close": 0,
      }
    )
    w1_rows.extend(
      [
        {
          "edge": None,
          "host_cycle": idx,
          "link_beat": None,
          "owner": hex_owner({**ow, "ctx_generation": 0}),
          "event_kind": "group_plan",
          "program_epoch": hex(epoch),
          "ticket_key": hex(txn_id),
          "reserved_pairs": 0,
          "free_pairs": 4,
          "reserved_terminals": 0,
          "free_terminals": 16,
          "phase_grant_mask": "0x0",
          "last_use_locked": 0,
        },
        {
          "edge": None,
          "host_cycle": idx + 1,
          "link_beat": None,
          "owner": hex_owner(ow),
          "event_kind": "group_admit",
          "program_epoch": hex(epoch),
          "ticket_key": hex(txn_id),
          "reserved_pairs": 1,
          "free_pairs": 3,
          "reserved_terminals": 6,
          "free_terminals": 10,
          "phase_grant_mask": "0x1",
          "last_use_locked": 0,
        },
        {
          "edge": None,
          "host_cycle": idx + 4,
          "link_beat": None,
          "owner": hex_owner(ow),
          "event_kind": "group_retire",
          "program_epoch": hex(epoch),
          "ticket_key": hex(txn_id),
          "reserved_pairs": 0,
          "free_pairs": 4,
          "reserved_terminals": 0,
          "free_terminals": 16,
          "phase_grant_mask": "0x0",
          "last_use_locked": 0,
        },
      ]
    )
    stall_row: dict[str, Any] = {
      "edge": 2 + idx,
      "owner": hex_owner(ow),
      "instance": idx,
      "chain": 0,
      "bank": 0,
      "operand_group": 0,
      "group_generation": "0x1",
      "k_cursor": 0,
      "active_mask": "0xffff",
      "effective_work": 8,
      "source_delivery_kind": "vrf_mac",
      "drain_row": None,
      "drain_word": "0x0",
      "stall_bits": [],
      "stall_mask": "0x0",
      "pe_block": 0,
      "diag_zero_or_cancel": 0,
    }
    if not legacy_forged_e2:
      stall_row["parent_tag"] = hex(mac_tag)
    stall_rows.append(stall_row)
    mfe_rows.append(
      {
        "edge": 3 + idx,
        "owner": hex_owner(ow),
        "selector": 0,
        "txn_id": hex(100 + idx),
        "event_kind": "remote_write_ack",
        "direction": "outbound",
        "frame_offset": 0,
        "l2_offset": 0,
        "byte_length": 32,
        "remote_ack": 1,
        "terminal_id": hex(200 + idx),
        "w6_state": 0,
        "wait_event": None,
      }
    )

  # Add required real Tile W1 global events (zero placeholder owner, verifying BLOCKER 4 fix).
  for ev_i, tk_ev in enumerate(("tile_g2t_ctrl", "tile_t2g_ctrl", "tile_prog_residency")):
    w1_rows.append(
      {
        "edge": 1 + ev_i,
        "link_beat": ev_i,
        "owner": None,
        "event_kind": tk_ev,
        "program_epoch": hex(epoch),
        "ticket_key": "0x0",
        "reserved_pairs": 0,
        "free_pairs": 4,
        "reserved_terminals": 0,
        "free_terminals": 16,
        "phase_grant_mask": "0x0",
        "last_use_locked": 0,
      }
    )
  w1_rows.append(
    {
      "edge": last_edge,
      "link_beat": 3,
      "owner": hex_owner(admissions[0]["owner"]),
      "event_kind": "tile_retire",
      "program_epoch": hex(epoch),
      "ticket_key": "0x1",
      "reserved_pairs": 0,
      "free_pairs": 4,
      "reserved_terminals": 0,
      "free_terminals": 16,
      "phase_grant_mask": "0x0",
      "last_use_locked": 0,
    }
  )

  # Sort task_events, retirements & probe rows monotonically (preserving intra-edge causal order).
  stage_order = {"issue": 0, "e2_accept": 1, "return": 2, "retire": 3}
  task_events.sort(key=lambda r: int(r["cycle"]))
  retire_rows.sort(key=lambda r: int(r["edge_ordinal"]))
  uce_rows.sort(key=lambda r: (int(r["edge"]), stage_order.get(str(r["stage"]), 9)))
  w4_rows.sort(key=lambda r: int(r["edge"]))
  stall_rows.sort(key=lambda r: int(r["edge"]))
  mfe_rows.sort(key=lambda r: int(r["edge"]))
  # Recompute retire_digest in final sorted order.
  ret_hash = hashlib.sha256()
  for rr in retire_rows:
    w = rr["words"]
    ret_hash.update(struct.pack("<7I", rr["tile"], w[0], w[1], w[2], w[3], w[4], w[5]))

  status = {
    "0": {
      "posedge_count": last_edge,
      "retire_records": len(retire_rows),
      "accepted_but_unreturned_credit": 0,
      "staged_pending": 0,
      "message_seq_gap_seen": 0,
      "proto_err": 0,
      "fatal_code": 0,
      "setup_total": 2,
      "setup_committed": 2,
    }
  }
  window_doc = {
    "admissions": admissions,
    "first_edge": 1,
    "status": status,
    "group_end_cycle": 10,
    "flags": flags,
    "outputs": {k: hashlib.sha256(v).hexdigest() for k, v in outputs_map.items()},
    "closed": True,
    "incomplete": None,
  }
  services_doc = {
    "capacity": {
      "admitted": cap_admitted,
      "closed": {
        "holders": [],
        "used_pairs": 0,
        "used_terminals": 0,
        "reserves": len(owner_specs),
        "releases": len(owner_specs),
      },
      "rolled_back": [],
    },
    "requests": [],
    "delays": [],
    "withheld": 0,
    "faults": [],
    "retirements": len(retire_rows),
    "residual_pending": [],
    "unclosed": [],
    "cycles": 10,
    "posedge_count": last_edge,
    "retirement_identity_sha256": ret_hash.hexdigest(),
    "task_events": task_events,
    "private_l2": private_l2,
    "program": {"admitted": prog_admitted, "releases": len(owner_specs)},
  }
  retire_bytes = "".join(json.dumps(r, sort_keys=True) + "\n" for r in retire_rows).encode("utf-8")

  nonces = {"normal": uuid4().hex, "passive": uuid4().hex}
  for mode_name, d in (("normal", normal), ("passive", passive)):
    man = identity | {"mode": mode_name, "nonce": nonces[mode_name], "admissions": admissions}
    man_bytes = (json.dumps(man, sort_keys=True, indent=2) + "\n").encode("utf-8")
    (d / "manifest.json").write_bytes(man_bytes)
    (d / "window.json").write_text(json.dumps(window_doc, sort_keys=True, indent=2) + "\n")
    (d / "services.json").write_text(json.dumps(services_doc, sort_keys=True, indent=2) + "\n")
    (d / "retirements.jsonl").write_bytes(retire_bytes)
    for out_k, out_b in outputs_map.items():
      (d / f"{out_k}.bin").write_bytes(out_b)
    b_doc = {
      "schema": BOUNDARY_SCHEMA,
      "session": hashlib.sha256(man_bytes).hexdigest(),
      "last_edge": last_edge,
      "beat_count": 0,
      "routes": boundary_routes,
      "tickets": boundary_tickets,
      "reply_queue": [],
      "messages": [],
    }
    (d / "boundary.json").write_text(json.dumps(b_doc, sort_keys=True) + "\n")

  passive_run = cu_capture.file_sha256(passive / "manifest.json")
  base_req = {"run": passive_run, **cap["edges"]}
  (passive / "request.json").write_text(json.dumps(base_req, sort_keys=True) + "\n")
  base_req_digest = hashlib.sha256(json.dumps(base_req, sort_keys=True).encode("ascii")).hexdigest()
  edge_lines = [
    json.dumps(
      {
        "schema": "cn_cu_edges/v1",
        "run_identity_digest": passive_run,
        "capture_request_digest": base_req_digest,
      },
      sort_keys=True,
    )
  ]
  for edge in range(1, last_edge + 1):
    for inst in range(instances):
      edge_row: dict[str, Any] = {
        "run": passive_run,
        "edge": edge,
        "tile": 0,
        "instance": inst,
        "owner": admissions[0]["owner"] if (edge == 2 and inst == 0) else None,
        "phase_generation": 0,
        "conflict": 0,
        "compute": [],
        "L": [],
        "D": [],
      }
      if (edge, inst) in edges_frontend_e2:
        edge_row["frontend"] = edges_frontend_e2[(edge, inst)]
      if (edge, inst) in edges_pipeline_vmert:
        edge_row["pipeline"] = edges_pipeline_vmert[(edge, inst)]
      edge_lines.append(json.dumps(edge_row, sort_keys=True))
  edge_lines.append(json.dumps({"complete": True, "records": last_edge * instances}, sort_keys=True))
  (passive / "edges.jsonl").write_text("\n".join(edge_lines) + "\n")

  contract = load_v4_probe_contract()
  probe_streams_req: dict[str, Any] = {}
  stream_rows_map: dict[str, list[dict[str, Any]]] = {
    "w4_payload": w4_rows,
    "w1_budget": w1_rows,
    "stall_and_am": stall_rows,
    "uce_issue": uce_rows,
    "mfe_w6": mfe_rows,
  }
  for s_name in V4_PROBE_STREAMS:
    s_bounds = cap["probe"][s_name]
    s_dig = cu_capture.v4_stream_request_digest(passive_run, s_name, s_bounds)
    probe_streams_req[s_name] = {**s_bounds, "request_sha256": s_dig}
    hdr = {
      "schema": contract["streams"][s_name]["schema"],
      "family": contract["side_stream_family"],
      "stream": s_name,
      "run_identity_digest": passive_run,
      "capture_request_digest": s_dig,
      "tile": 0,
      "contexts": 2,
      "instances": instances,
    }
    rows = stream_rows_map[s_name]
    lines = [json.dumps(hdr, separators=(",", ":"))]
    for seq_i, r in enumerate(rows):
      lines.append(json.dumps({"seq": seq_i, "run": passive_run, **r}, separators=(",", ":")))
    lines.append(
      json.dumps(
        {
          "complete": True,
          "records": len(rows),
          "first_edge": 1,
          "last_edge": last_edge,
          "overflow": False,
        },
        separators=(",", ":"),
      )
    )
    (probe / f"{s_name}.jsonl").write_text("\n".join(lines) + "\n")
  (probe / "request.json").write_text(
    json.dumps(
      {"schema": "cn_cu_v4_probe_request/v1", "run": passive_run, "streams": probe_streams_req},
      sort_keys=True,
      indent=2,
    )
    + "\n"
  )

  if include_rvv:
    # 3 preserved RVV streams
    svc_lines = [json.dumps({"schema": "cn_probe_rvv_service/v1", "tile": 0})]
    svc_lines += [json.dumps({"edge": e}) for e in range(1, last_edge + 1)]
    svc_lines.append(
      json.dumps({"event": "end", "complete": True, "records": last_edge, "last_edge": last_edge})
    )
    (probe / "rvv_service.jsonl").write_text("\n".join(svc_lines) + "\n")

    uop_lines = [json.dumps({"schema": "cn_probe_rvv_falu_uop/v1", "tile": 0})]
    uop_lines.append(json.dumps({"event": "end", "complete": True, "records": 0, "last_edge": last_edge}))
    (probe / "rvv_falu_uop.jsonl").write_text("\n".join(uop_lines) + "\n")

    sup_lines = [json.dumps({"schema": "cn_probe_rvv_supply/v1", "run": nonces["passive"], "tile": 0})]
    sup_lines += [json.dumps({"edge": e}) for e in range(1, last_edge + 1)]
    sup_lines.append(
      json.dumps({"event": "end", "complete": True, "records": last_edge, "last_edge": last_edge})
    )
    (probe / "rvv_supply.jsonl").write_text("\n".join(sup_lines) + "\n")

  return launch, dest, expected_slots, oracle_map


def test_streaming_regrader_o1_proof_and_multigen_same_slot(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  # Prove mathematically that cu_v4_regrade NEVER invokes O(N) legacy helpers.
  def _forbidden(*_a: Any, **_kw: Any) -> Any:
    raise AssertionError("O(N) materialization helper must never be called by cu_v4_regrade")

  monkeypatch.setattr(cu_edges_check, "read_pair", _forbidden)
  monkeypatch.setattr(cu_v4_probe_check, "check_normal_vs_passive_non_interference", _forbidden)
  monkeypatch.setattr(cu_v4_probe_check, "verify_v4_probe_bundle", _forbidden)

  launch, dest, exp_slots, oracle_map = _make_synthetic_v4_fixture(
    tmp_path, multigen=True, include_rvv=True
  )

  # Oracle-free returns execution facts only (NOT_EVALUATED).
  res_free = cu_v4_regrade.regrade_v4_pair(launch, dest, oracle=None, expected_slots_by_owner=exp_slots)
  assert res_free["verdict"] == "NOT_EVALUATED"
  assert res_free["execution"] == "DONE"
  assert res_free["numerics"] == "NOT_EVALUATED"
  assert res_free["performance"] == "NOT_EVALUATED"
  assert res_free["executed_slots"]["distinct_slots_executed"] is True
  assert res_free["executed_slots"]["executed_slots_set"] == ["A", "B"]
  assert res_free["executed_slots"]["unexecuted_slots"] == []
  assert res_free["streaming_edges"]["rows"] == 20

  # Multi-gen external oracle keyed by full 64-bit (ctx_slot, ctx_generation) -> PASS.
  res_pass = cu_v4_regrade.regrade_v4_pair(
    launch, dest, oracle=lambda _ins: oracle_map, expected_slots_by_owner=exp_slots
  )
  assert res_pass["verdict"] == "PASS" and res_pass["numerics"] == "PASS"

  # Multi-gen window MUST reject ambiguous int-keyed oracle with input_error.
  with pytest.raises(CaptureError) as exc_int:
    cu_v4_regrade.regrade_v4_pair(
      launch,
      dest,
      oracle=lambda _ins: {0: next(iter(oracle_map.values()))},
      expected_slots_by_owner=exp_slots,
    )
  assert exc_int.value.verdict == "input_error"

  # Swapping gen 1 (Slot A) and gen 2 (Slot B) expectation -> FAIL.
  swapped_exp = {k: ("B" if v == "A" else "A") for k, v in exp_slots.items()}
  with pytest.raises(CaptureError) as exc_swap:
    cu_v4_regrade.regrade_v4_pair(launch, dest, oracle=None, expected_slots_by_owner=swapped_exp)
  assert exc_swap.value.verdict == "FAIL"

  # Dropping gen 2 flag snapshot -> INCOMPLETE.
  bad_flag = tmp_path / "bad_flag"
  shutil.copytree(dest, bad_flag)
  for sub in ("normal", "passive"):
    w = json.loads((bad_flag / sub / "window.json").read_text())
    w["flags"] = w["flags"][:1]
    (bad_flag / sub / "window.json").write_text(json.dumps(w, sort_keys=True, indent=2) + "\n")
  with pytest.raises(CaptureError) as exc_fl:
    cu_v4_regrade.regrade_v4_pair(launch, bad_flag, oracle=None, expected_slots_by_owner=exp_slots)
  assert exc_fl.value.verdict == "INCOMPLETE"

  # Per-owner mfe_w6 byte imbalance (owner 0 gets 64 B, owner 1 gets 0 B; global sum still 64 B!) -> FAIL.
  bad_mfe = tmp_path / "bad_mfe"
  shutil.copytree(dest, bad_mfe)
  mfe_p = bad_mfe / "passive/probe/mfe_w6.jsonl"
  lines = mfe_p.read_text().splitlines()
  r0 = json.loads(lines[1])
  r1 = json.loads(lines[2])
  r0["byte_length"] = 64
  r1["byte_length"] = 0
  lines[1] = json.dumps(r0, separators=(",", ":"))
  lines[2] = json.dumps(r1, separators=(",", ":"))
  mfe_p.write_text("\n".join(lines) + "\n")
  with pytest.raises(CaptureError) as exc_mfe:
    cu_v4_regrade.regrade_v4_pair(launch, bad_mfe, oracle=None, expected_slots_by_owner=exp_slots)
  assert exc_mfe.value.verdict == "FAIL"


def test_streaming_regrader_rejects_forged_e2_on_scalar_addi_and_return_tamper(tmp_path: Path) -> None:
  """Original synthetic `addi` forging `e2_accept` and missing/mismatched returns MUST FAIL."""
  # 1. Original invalid synthetic sample (`addi` + `e2_accept` with `insn_word` and `parent_tag=0x1`).
  launch_leg, dest_leg, exp_leg, _ = _make_synthetic_v4_fixture(
    tmp_path / "legacy_forged", multigen=True, include_rvv=True, legacy_forged_e2=True
  )
  with pytest.raises(CaptureError, match=r"unexpected insn_word") as exc_leg:
    cu_v4_regrade.regrade_v4_pair(launch_leg, dest_leg, oracle=None, expected_slots_by_owner=exp_leg)
  assert exc_leg.value.verdict == "FAIL"

  # 2. Scalar `addi` forging `e2_accept` even with `insn_word=None` and valid `expected_parent_tag`.
  launch_add, dest_add, _, _ = _make_synthetic_v4_fixture(
    tmp_path / "scalar_forged", multigen=False, include_rvv=False, legacy_forged_e2=True
  )
  uce_p = dest_add / "passive/probe/uce_issue.jsonl"
  ulines = uce_p.read_text().splitlines()
  rebuilt = [ulines[0]]
  for ln in ulines[1:-1]:
    row = json.loads(ln)
    if row["stage"] == "e2_accept":
      ctx = row["owner"]["ctx_slot"]
      gen = int(row["owner"]["ctx_generation"], 16)
      row["edge"] = 1 + ctx
      row["insn_word"] = None
      row["parent_tag"] = hex(expected_parent_tag(ctx, gen, 0))
    rebuilt.append(json.dumps(row, separators=(",", ":")))
  rebuilt.append(ulines[-1])
  # Sort event rows monotonically by (edge, stage) keeping seq contiguous.
  stage_order = {"issue": 0, "e2_accept": 1, "return": 2, "retire": 3}
  ev_rows = [json.loads(ln) for ln in rebuilt[1:-1]]
  ev_rows.sort(key=lambda r: (int(r["edge"]), stage_order.get(str(r["stage"]), 9)))
  for idx, r in enumerate(ev_rows):
    r["seq"] = idx
  uce_p.write_text(
    "\n".join([rebuilt[0], *(json.dumps(r, separators=(",", ":")) for r in ev_rows), rebuilt[-1]]) + "\n"
  )
  with pytest.raises(CaptureError, match=r"unexpected e2_accept on scalar_nonmem") as exc_add:
    cu_v4_regrade.regrade_v4_pair(launch_add, dest_add)
  assert exc_add.value.verdict == "FAIL"

  # 3. Valid ZVT `vtfmm` fixture with forged `parent_tag="0x1"` on `e2_accept` -> FAIL.
  launch_ok, dest_ok, _, _ = _make_synthetic_v4_fixture(
    tmp_path / "valid_base", multigen=False, include_rvv=False
  )
  assert cu_v4_regrade.regrade_v4_pair(launch_ok, dest_ok)["verdict"] == "NOT_EVALUATED"

  bad_tag = tmp_path / "bad_e2_tag"
  shutil.copytree(dest_ok, bad_tag)
  up = bad_tag / "passive/probe/uce_issue.jsonl"
  lines = up.read_text().splitlines()
  for i in range(1, len(lines) - 1):
    r = json.loads(lines[i])
    if r["stage"] == "e2_accept":
      r["parent_tag"] = "0x1"
      lines[i] = json.dumps(r, separators=(",", ":"))
      break
  up.write_text("\n".join(lines) + "\n")
  with pytest.raises(CaptureError, match=r"parent_tag 0x1 != expected") as exc_tag:
    cu_v4_regrade.regrade_v4_pair(launch_ok, bad_tag)
  assert exc_tag.value.verdict == "FAIL"

  # 4. Valid ZVT `vtfmm` missing its `vme_rt` return before retire -> FAIL.
  no_ret = tmp_path / "missing_vmert"
  shutil.copytree(dest_ok, no_ret)
  up = no_ret / "passive/probe/uce_issue.jsonl"
  lines = up.read_text().splitlines()
  kept = [json.loads(ln) for ln in lines[1:-1] if json.loads(ln)["stage"] != "return"]
  for i, r in enumerate(kept):
    r["seq"] = i
  tr = json.loads(lines[-1])
  tr["records"] = len(kept)
  rebuilt_no_ret = [
    lines[0],
    *(json.dumps(r, separators=(",", ":")) for r in kept),
    json.dumps(tr, separators=(",", ":")),
  ]
  up.write_text("\n".join(rebuilt_no_ret) + "\n")
  with pytest.raises(CaptureError, match=r"missing vme_rt return") as exc_nr:
    cu_v4_regrade.regrade_v4_pair(launch_ok, no_ret)
  assert exc_nr.value.verdict == "FAIL"

  # 5. Valid ZVT `vtfmm` missing `stall_and_am` parent_tag cross-stream match -> FAIL.
  no_stall_tag = tmp_path / "missing_stall_tag"
  shutil.copytree(dest_ok, no_stall_tag)
  sp = no_stall_tag / "passive/probe/stall_and_am.jsonl"
  slines = sp.read_text().splitlines()
  for i in range(1, len(slines) - 1):
    sr = json.loads(slines[i])
    sr.pop("parent_tag", None)
    slines[i] = json.dumps(sr, separators=(",", ":"))
  sp.write_text("\n".join(slines) + "\n")
  with pytest.raises(CaptureError, match=r"absent from stall_and_am") as exc_st:
    cu_v4_regrade.regrade_v4_pair(launch_ok, no_stall_tag)
  assert exc_st.value.verdict == "FAIL"


@pytest.mark.parametrize(
  ("rel_target", "cut_mode"),
  [
    ("passive/edges.jsonl", "drop_last_line"),
    ("passive/edges.jsonl", "drop_penultimate_row"),
    ("passive/edges.jsonl", "trailing_byte"),
    ("passive/retirements.jsonl", "drop_last_line"),
    ("passive/retirements.jsonl", "truncate_mid_line"),
    ("passive/boundary.json", "truncate_mid_line"),
    ("passive/probe/w4_payload.jsonl", "drop_last_line"),
    ("passive/probe/w1_budget.jsonl", "drop_last_line"),
    ("passive/probe/stall_and_am.jsonl", "drop_last_line"),
    ("passive/probe/uce_issue.jsonl", "drop_last_line"),
    ("passive/probe/mfe_w6.jsonl", "drop_last_line"),
    ("passive/probe/rvv_service.jsonl", "drop_last_line"),
    ("passive/probe/rvv_falu_uop.jsonl", "drop_last_line"),
    ("passive/probe/rvv_supply.jsonl", "drop_last_line"),
  ],
)
def test_truncated_tail_negatives_across_all_ten_streams_and_boundary(
  tmp_path: Path, rel_target: str, cut_mode: str
) -> None:
  launch, dest, _, _ = _make_synthetic_v4_fixture(tmp_path, multigen=False, include_rvv=True)
  # Baseline passes cleanly.
  assert cu_v4_regrade.regrade_v4_pair(launch, dest)["verdict"] == "NOT_EVALUATED"

  target = dest / rel_target
  raw = target.read_bytes()
  if cut_mode == "drop_last_line":
    lines = raw.splitlines(keepends=True)
    mutated = b"".join(lines[:-1])
  elif cut_mode == "drop_penultimate_row":
    lines = raw.splitlines(keepends=True)
    mutated = b"".join(lines[:-2] + lines[-1:])
  elif cut_mode == "trailing_byte":
    mutated = raw + b"x"
  else:
    mutated = raw[:-5]
  target.write_bytes(mutated)
  # Mirror retirements.jsonl / boundary.json to normal/ so read_pair_window passes and the
  # streaming reader itself catches the truncation as INCOMPLETE!
  if rel_target in ("passive/retirements.jsonl", "passive/boundary.json"):
    (dest / rel_target.replace("passive/", "normal/", 1)).write_bytes(mutated)

  with pytest.raises(CaptureError) as exc:
    cu_v4_regrade.regrade_v4_pair(launch, dest)
  assert exc.value.verdict == "INCOMPLETE", f"{rel_target} ({cut_mode}) gave {exc.value}"


def test_verify_published_rejects_forged_pass_and_tamper_precedence(tmp_path: Path) -> None:
  launch, dest, _, oracle_map = _make_synthetic_v4_fixture(tmp_path, multigen=False, include_rvv=False)
  report = cu_v4_regrade.regrade_v4_pair(launch, dest)
  (dest / "report.json").write_text(json.dumps(report, sort_keys=True, indent=2) + "\n")

  # Valid published NOT_EVALUATED passes verify_published both without and with external oracle.
  assert cu_v4_regrade.regrade_v4_pair(launch, dest, verify_published=True)["verdict"] == "NOT_EVALUATED"
  assert (
    cu_v4_regrade.regrade_v4_pair(
      launch,
      dest,
      oracle=lambda _ins: {0: oracle_map[(0, 1)], 1: oracle_map[(1, 1)]},
      verify_published=True,
    )["verdict"]
    == "PASS"
  )

  # Forged verdict == PASS without oracle -> FAIL.
  forged = tmp_path / "forged_pass"
  shutil.copytree(dest, forged)
  rep_f = json.loads((forged / "report.json").read_text())
  rep_f["verdict"] = "PASS"
  (forged / "report.json").write_text(json.dumps(rep_f, sort_keys=True) + "\n")
  with pytest.raises(CaptureError) as exc_f:
    cu_v4_regrade.regrade_v4_pair(launch, forged, verify_published=True)
  assert exc_f.value.verdict == "FAIL"

  # Planted run_end.json on oracle-free capture -> FAIL.
  sealed = tmp_path / "planted_seal"
  shutil.copytree(dest, sealed)
  (sealed / "run_end.json").write_text(json.dumps({"verdict": "PASS"}) + "\n")
  with pytest.raises(CaptureError) as exc_s:
    cu_v4_regrade.regrade_v4_pair(launch, sealed, verify_published=True)
  assert exc_s.value.verdict == "FAIL"

  # Stray RVV file when include_rvv=False -> FAIL.
  stray = tmp_path / "stray_rvv"
  shutil.copytree(dest, stray)
  (stray / "passive/probe/rvv_service.jsonl").write_text("{}\n")
  with pytest.raises(CaptureError) as exc_r:
    cu_v4_regrade.regrade_v4_pair(launch, stray)
  assert exc_r.value.verdict == "FAIL"

  # Tampered passive/request.json bounds -> input_error (precedence 3 > 1 > 2 > 0).
  tamper_req = tmp_path / "tamper_req"
  shutil.copytree(dest, tamper_req)
  req = json.loads((tamper_req / "passive/request.json").read_text())
  req["max_edges"] = 12345
  (tamper_req / "passive/request.json").write_text(json.dumps(req, sort_keys=True) + "\n")
  with pytest.raises(CaptureError) as exc_t:
    cu_v4_regrade.regrade_v4_pair(launch, tamper_req)
  assert exc_t.value.verdict == "input_error"

  # V4-08 evidence_digests_v4 default 19-entry behavior stays untouched.
  _, dest_rvv, _, _ = _make_synthetic_v4_fixture(tmp_path / "rvv_chk", multigen=False, include_rvv=True)
  assert len(cu_capture.evidence_digests_v4(dest_rvv, include_rvv=True)) == 19
  assert len(cu_capture.evidence_digests_v4(dest_rvv, include_rvv=True, include_boundary=True)) == 21


# ---------------------------------------------------------------------------
# 2. Live Container RTL Tests (using synchronized V4-08 builds_sync/v4_n1..4)
# ---------------------------------------------------------------------------


def _repo_work_dir(name: str) -> Path:
  root = REPO_ROOT / "out/coral_nexus/V4-09/pytest_live" / f"{name}_{uuid4().hex[:8]}"
  root.mkdir(parents=True, exist_ok=True)
  return root


def _write_v4_scenario(
  work: Path,
  *,
  n: int,
  release: str | dict[str, str],
  receipt_sha: str,
  epoch: int,
  mode: str,
  pins: list[int],
  slots_by_context: dict[int, str],
  raw_inputs: dict[str, bytes],
  max_cycles: int = 40000,
  capture: dict[str, Any] | None = None,
  oracle_profile: dict[str, str] | None = None,
  witness_doc: dict[str, Any] | None = None,
) -> Path:
  inputs_dir = work / "inputs"
  input_entries: dict[str, dict[str, str]] = {}
  for name, blob in raw_inputs.items():
    p = inputs_dir / f"{name}.bin"
    sha = _write_bytes(p, blob)
    input_entries[name] = {"path": _repo_rel(p), "sha256": sha}

  witness_ref: dict[str, str] | None = None
  if witness_doc is not None:
    wp = work / "witness.json"
    wsha = _write_bytes(wp, (json.dumps(witness_doc, sort_keys=True, indent=2) + "\n").encode("utf-8"))
    witness_ref = {"path": _repo_rel(wp), "sha256": wsha}

  doc = {
    "schema": cu_plan.V4_SCHEMA,
    "target": f"cu_c2_n{n}",
    "release": release,
    "receipt_sha256": receipt_sha,
    "program_epoch": epoch,
    "mode": mode,
    "pins": pins,
    "slots_by_context": slots_by_context,
    "inputs": input_entries,
    "budget": {"max_cycles": max_cycles},
    "capture": capture if capture is not None else cu_plan.default_v4_capture(n, include_rvv=True),
    "oracle_profile": oracle_profile,
    "witness": witness_ref,
  }
  scen = work / "scenario.yaml"
  _write_yaml(scen, doc)
  return scen


@requires_v4_builds
@pytest.mark.parametrize(
  ("n", "kind", "mode", "pins", "slots"),
  [
    (1, "affine", "ctx0", [0], {0: "A"}),
    (1, "matmul", "ctx1", [1], {1: "B"}),
    (1, "matmul", "ctx0", [0], {0: "B"}),
    (2, "matmul", "dual", [0, 1], {0: "A", 1: "B"}),
    (3, "matmul", "dual", [0, 1], {0: "B", 1: "A"}),
    (4, "affine", "dual", [0, 1], {0: "A", 1: "B"}),
    (4, "matmul", "ctx0", [0], {0: "A"}),
    (4, "matmul", "ctx1", [1], {1: "B"}),
    (4, "matmul", "dual", [0, 1], {0: "A", 1: "B"}),
    (4, "matmul", "dual", [0, 1], {0: "B", 1: "A"}),
    (4, "matmul", "dual", [1, 0], {0: "A", 1: "B"}),
    (4, "matmul", "dual", [0, 1], {0: "A", 1: "A"}),
  ],
)
def test_live_v4_formal_scenarios_n1_to_n4_slots_and_regrade(
  n: int, kind: str, mode: str, pins: list[int], slots: dict[int, str]
) -> None:
  work = _repo_work_dir(f"n{n}_{kind}_{mode}_{''.join(slots.values())}")
  try:
    lib, receipt_sha = _v4_lib_and_receipt(n)
    rel_dir, cfg_path, _cfg = _build_v4_kernel_release(work, kind, n, shift_slot_b=True)
    if kind == "affine":
      in0, y0 = n1_run.vectors("cu_affine_frame")
      x1 = [float(i - 4) for i in range(16)]
      in1 = {"X": n1_run.bf16(x1)}
      y1 = n1_run.bf16(2.0 * v + 1.0 for v in x1)
    else:
      kname = "cu_fuse_matmul_relu" if n == 1 else "cu_pair_task"
      in0, y0 = n1_run.vectors(kname)
      a1 = [i - 5 for i in range(16)]
      b1 = [3 - j for j in range(16)]
      in1 = {"A": n1_run.bf16(a1 + [0] * 496), "B": n1_run.bf16(b1 + [0] * 496)}
      y1 = n1_run.bf16(max(0, i * j) for i in a1 for j in b1)

    raw_inputs: dict[str, bytes] = {}
    expected_by_ctx: dict[int, CuExpected] = {}
    for ctx in pins:
      src_in, exp_y = (in0, y0) if ctx == 0 else (in1, y1)
      for k, v in src_in.items():
        raw_inputs[k if ctx == 0 else f"ctx{ctx}_{k}"] = v
      expected_by_ctx[ctx] = CuExpected(outputs={"Y": exp_y}, vme_flags=0, rvv_flags=0)

    scen = _write_v4_scenario(
      work,
      n=n,
      release=_repo_rel(rel_dir),
      receipt_sha=receipt_sha,
      epoch=(1 << 44) + n * 10 + len(pins),
      mode=mode,
      pins=pins,
      slots_by_context=slots,
      raw_inputs=raw_inputs,
      oracle_profile={"id": f"v4_{kind}", "numeric_profile": "w3_bf16_fp32_rod_v1"},
      witness_doc={"card": "V4-09", "n": n, "kind": kind, "mode": mode, "slots": slots},
    )
    out = work / "run"
    rc = run_cosim(scen, "rtl", 1, cfg_path, out, lib)
    # Oracle-free execution MUST return EXIT_FAIL (1) with NOT_EVALUATED and NO run_end.json!
    assert rc == EXIT_FAIL
    assert not (out / "run_end.json").exists()
    pub = json.loads((out / "report.json").read_text())
    assert pub["schema"] == cu_v4_regrade.V4_REPORT_SCHEMA
    assert pub["verdict"] == "NOT_EVALUATED"
    assert pub["execution"] == "DONE"
    assert pub["numerics"] == "NOT_EVALUATED"
    assert pub["performance"] == "NOT_EVALUATED"
    assert pub["dual_slot_verification"]["slots_verified"] == ["A", "B"]
    assert pub["executed_slots"]["executed_slots_set"] == sorted(set(slots.values()))
    assert pub["executed_slots"]["distinct_slots_executed"] == (len(set(slots.values())) == 2)
    assert not (out / "normal/probe").exists()
    assert (out / "normal/boundary.json").is_file() and (out / "passive/boundary.json").is_file()
    for ctx in pins:
      assert pub["executed_slots"]["by_context"][f"ctx{ctx}"] == slots[ctx]
      assert (out / f"passive/ctx{ctx}_Y.bin").is_file()

    # Offline read-only streaming regrade with independent external oracle -> PASS!
    graded = cu_v4_regrade.regrade_v4_directory(
      scen, cfg_path, lib, out, oracle=lambda _ins: expected_by_ctx
    )
    assert graded["verdict"] == "PASS" and graded["numerics"] == "PASS"

    # Wrong oracle (flipped output byte) MUST fail with FAIL!
    first_ctx = pins[0]
    wrong_y = bytearray(expected_by_ctx[first_ctx].outputs["Y"])
    wrong_y[0] ^= 0xFF
    bad_oracle = {
      **expected_by_ctx,
      first_ctx: CuExpected(outputs={"Y": bytes(wrong_y)}, vme_flags=0, rvv_flags=0),
    }
    with pytest.raises(CaptureError) as exc_bad:
      cu_v4_regrade.regrade_v4_directory(scen, cfg_path, lib, out, oracle=lambda _ins: bad_oracle)
    assert exc_bad.value.verdict == "FAIL"
  finally:
    shutil.rmtree(work, ignore_errors=True)


@requires_v4_builds
def test_live_v4_n4_composed_heterogeneous_two_release_dual() -> None:
  """Compose Slot A (cu_affine_frame) + Slot B (cu_pair_task) in one dual N=4 v4 scenario."""
  work = _repo_work_dir("n4_composed_hetero")
  try:
    lib, receipt_sha = _v4_lib_and_receipt(4)
    rel_a, cfg_path, _ = _build_v4_kernel_release(work / "build_a", "affine", 4, shift_slot_b=False)
    rel_b, _, _ = _build_v4_kernel_release(work / "build_b", "matmul", 4, shift_slot_b=True)
    in_a, exp_y0 = n1_run.vectors("cu_affine_frame")
    in_b, exp_y1 = n1_run.vectors("cu_pair_task")
    raw_inputs = {"X": in_a["X"], "ctx1_A": in_b["A"], "ctx1_B": in_b["B"]}
    scen = _write_v4_scenario(
      work,
      n=4,
      release={"A": _repo_rel(rel_a), "B": _repo_rel(rel_b)},
      receipt_sha=receipt_sha,
      epoch=(1 << 45) + 3,
      mode="dual",
      pins=[0, 1],
      slots_by_context={0: "A", 1: "B"},
      raw_inputs=raw_inputs,
    )
    out = work / "run"
    assert run_cosim(scen, "rtl", 1, cfg_path, out, lib) == EXIT_FAIL
    assert not (out / "run_end.json").exists()
    graded = cu_v4_regrade.regrade_v4_directory(
      scen,
      cfg_path,
      lib,
      out,
      oracle=lambda _ins: {
        0: CuExpected(outputs={"Y": exp_y0}, vme_flags=0, rvv_flags=0),
        1: CuExpected(outputs={"Y": exp_y1}, vme_flags=0, rvv_flags=0),
      },
    )
    assert graded["verdict"] == "PASS"
    assert graded["dual_slot_verification"]["composed_release"] is True
    assert graded["executed_slots"]["distinct_slots_executed"] is True
  finally:
    shutil.rmtree(work, ignore_errors=True)


@requires_v4_builds
def test_live_v4_n4_truncated_tail_negatives_and_error_refusals() -> None:
  """Verify truncated-tail INCOMPLETE on real N=4 RTL capture + exit 3/2/include_rvv=False controls."""
  work = _repo_work_dir("n4_live_negatives")
  try:
    lib, receipt_sha = _v4_lib_and_receipt(4)
    rel_dir, cfg_path, _ = _build_v4_kernel_release(work, "matmul", 4, shift_slot_b=True)
    in0, y0 = n1_run.vectors("cu_pair_task")
    a1 = [i - 3 for i in range(16)]
    b1 = [2 - j for j in range(16)]
    raw_inputs = {
      "A": in0["A"],
      "B": in0["B"],
      "ctx1_A": n1_run.bf16(a1 + [0] * 496),
      "ctx1_B": n1_run.bf16(b1 + [0] * 496),
    }
    scen = _write_v4_scenario(
      work,
      n=4,
      release=_repo_rel(rel_dir),
      receipt_sha=receipt_sha,
      epoch=(1 << 46) + 5,
      mode="dual",
      pins=[0, 1],
      slots_by_context={0: "A", 1: "B"},
      raw_inputs=raw_inputs,
      witness_doc={"card": "V4-09", "purpose": "live_truncation"},
    )
    out = work / "base_run"
    assert run_cosim(scen, "rtl", 1, cfg_path, out, lib) == EXIT_FAIL

    # Drop the final line of EVERY captured stream on the REAL RTL capture -> INCOMPLETE!
    all_streams = [
      "passive/edges.jsonl",
      "passive/retirements.jsonl",
      "passive/probe/w4_payload.jsonl",
      "passive/probe/w1_budget.jsonl",
      "passive/probe/stall_and_am.jsonl",
      "passive/probe/uce_issue.jsonl",
      "passive/probe/mfe_w6.jsonl",
      "passive/probe/rvv_service.jsonl",
      "passive/probe/rvv_falu_uop.jsonl",
      "passive/probe/rvv_supply.jsonl",
    ]
    launch = prepare_v4_launch(yaml.safe_load(scen.read_text()), scen, cfg_path, lib, mask=1)
    for rel_s in all_streams:
      copy_dir = work / f"trunc_{rel_s.replace('/', '_')}"
      shutil.copytree(out, copy_dir)
      p = copy_dir / rel_s
      lines = p.read_bytes().splitlines(keepends=True)
      mut = b"".join(lines[:-1])
      p.write_bytes(mut)
      if rel_s == "passive/retirements.jsonl":
        (copy_dir / "normal/retirements.jsonl").write_bytes(mut)
      with pytest.raises(CaptureError) as exc:
        cu_v4_regrade.regrade_v4_pair(launch, copy_dir)
      assert exc.value.verdict == "INCOMPLETE", f"live {rel_s} truncation returned {exc.value}"

    # Error refusal (exit 3): bad receipt_sha256, tampered input, tampered witness, cu_c2_n3_rvv.
    bad_rec = _write_v4_scenario(
      work / "bad_rec",
      n=4,
      release=_repo_rel(rel_dir),
      receipt_sha="0" * 64,
      epoch=1,
      mode="ctx0",
      pins=[0],
      slots_by_context={0: "A"},
      raw_inputs=in0,
    )
    assert run_cosim(bad_rec, "rtl", 1, cfg_path, work / "out_bad_rec", lib) == EXIT_ERROR

    bad_in_scen = work / "bad_in/scenario.yaml"
    bad_in_doc = yaml.safe_load(scen.read_text())
    bad_in_doc["inputs"]["A"]["sha256"] = "0" * 64
    _write_yaml(bad_in_scen, bad_in_doc)
    assert run_cosim(bad_in_scen, "rtl", 1, cfg_path, work / "out_bad_in", lib) == EXIT_ERROR

    bad_wit_scen = work / "bad_wit/scenario.yaml"
    bad_wit_doc = yaml.safe_load(scen.read_text())
    bad_wit_doc["witness"]["sha256"] = "0" * 64
    _write_yaml(bad_wit_scen, bad_wit_doc)
    assert run_cosim(bad_wit_scen, "rtl", 1, cfg_path, work / "out_bad_wit", lib) == EXIT_ERROR

    bad_tgt_scen = work / "bad_tgt/scenario.yaml"
    bad_tgt_doc = yaml.safe_load(scen.read_text())
    bad_tgt_doc["target"] = "cu_c2_n3_rvv"
    _write_yaml(bad_tgt_scen, bad_tgt_doc)
    assert run_cosim(bad_tgt_scen, "rtl", 1, cfg_path, work / "out_bad_tgt", lib) == EXIT_ERROR

    # Tiny max_cycles -> EXIT_INCOMPLETE (2), incomplete.json written, no run_end.json!
    tiny_scen = _write_v4_scenario(
      work / "tiny",
      n=4,
      release=_repo_rel(rel_dir),
      receipt_sha=receipt_sha,
      epoch=2,
      mode="ctx0",
      pins=[0],
      slots_by_context={0: "A"},
      raw_inputs=in0,
      max_cycles=10,
    )
    out_tiny = work / "out_tiny"
    assert run_cosim(tiny_scen, "rtl", 1, cfg_path, out_tiny, lib) == EXIT_INCOMPLETE
    assert (out_tiny / "incomplete.json").is_file() and not (out_tiny / "run_end.json").exists()

    # Tight probe limit overflow -> EXIT_INCOMPLETE (2), incomplete.json written, no run_end.json!
    tight_cap = cu_plan.default_v4_capture(4, include_rvv=True)
    tight_cap["probe"]["w4_payload"]["max_edge_records"] = 2
    ov_scen = _write_v4_scenario(
      work / "ov",
      n=4,
      release=_repo_rel(rel_dir),
      receipt_sha=receipt_sha,
      epoch=3,
      mode="ctx0",
      pins=[0],
      slots_by_context={0: "A"},
      raw_inputs=in0,
      capture=tight_cap,
    )
    out_ov = work / "out_ov"
    assert run_cosim(ov_scen, "rtl", 1, cfg_path, out_ov, lib) == EXIT_INCOMPLETE
    assert (out_ov / "incomplete.json").is_file() and not (out_ov / "run_end.json").exists()

    # include_rvv=False runs cleanly with zero RVV sidecar files and passes offline oracle regrade.
    norvv_scen = _write_v4_scenario(
      work / "norvv",
      n=4,
      release=_repo_rel(rel_dir),
      receipt_sha=receipt_sha,
      epoch=4,
      mode="ctx0",
      pins=[0],
      slots_by_context={0: "A"},
      raw_inputs=in0,
      capture=cu_plan.default_v4_capture(4, include_rvv=False),
    )
    out_norvv = work / "out_norvv"
    assert run_cosim(norvv_scen, "rtl", 1, cfg_path, out_norvv, lib) == EXIT_FAIL
    for rvv_f in cu_capture.V4_PRESERVED_RVV_FILES:
      assert not (out_norvv / "passive/probe" / rvv_f).exists()
    graded = cu_v4_regrade.regrade_v4_directory(
      norvv_scen,
      cfg_path,
      lib,
      out_norvv,
      oracle=lambda _ins: {0: CuExpected(outputs={"Y": y0}, vme_flags=0, rvv_flags=0)},
    )
    assert graded["verdict"] == "PASS" and graded["probe_bundle"]["preserved_rvv"] is None
  finally:
    shutil.rmtree(work, ignore_errors=True)
