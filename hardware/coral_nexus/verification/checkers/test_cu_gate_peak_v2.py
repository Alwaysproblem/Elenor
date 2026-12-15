"""Analytical P1 traces for the calibration consumer, not candidate or approval data."""

from __future__ import annotations

import hashlib
import json
import struct
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

import pytest

from hardware.coral_nexus.verification.checkers import cu_gate_peak_v2 as peak
from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.contracts import cu_perf_work_v2 as work
from hardware.coral_nexus.verification.contracts.cu_perf_observation_v1 import CaptureSession
from pipeline_validator.cosim.abi import CN_RETIRE_WORD_NAMES

_OWNER: dict[str, Any] = {
  "tile_id": 0,
  "ctx_slot": 0,
  "ctx_generation": 0,
  "task_key": {
    "launch_generation": 0,
    "root_launch_generation": 0,
    "dispatch_ordinal": 0,
    "task_id": 0,
    "context_handle": 0,
  },
}
_SELECT = 2010 << 20 | 1 << 15 | 5 << 12 | 0x73
_MAC = 0xF20010F7 | 8 << 15 | 16 << 20
_SECOND = {**_OWNER, "ctx_slot": 1, "task_key": {**_OWNER["task_key"], "dispatch_ordinal": 1, "task_id": 1}}
_SUBMIT = 0x7D4 << 20 | 5 << 12 | 0x73
_WORDS = (_SUBMIT, _SUBMIT | 1 << 15, _SELECT, _MAC, _SELECT, _MAC)


def _peer_words(demand: int) -> tuple[int, ...]:
  submits = tuple(_SUBMIT | i << 15 for i in range(demand + 1))
  return submits + tuple(word for i in range(demand) for word in (_SELECT + (i << 15), _MAC))


def _target(n: int = 2, mode: str = "BF16-MAC-TK2") -> work.Target:
  name = f"cu_c2_n{n}"
  return work.Target(name, mode, "a" * 64, n, work._targets()[name][1])


def _save(root: Path, name: str, data: bytes) -> dict[str, str]:
  (root / name).write_bytes(data)
  return {"path": name, "sha256": hashlib.sha256(data).hexdigest()}


def _line(row: dict) -> bytes:
  return json.dumps(row).encode() + b"\n"


def _raw(run: str, target: work.Target, instance: int, fault: str) -> list[dict]:
  """Coordinate-derived enables and skew, independent of work._masks and count_work."""
  rows: list[dict] = []
  measured = int(instance > 0)
  primary = _SECOND if measured else _OWNER
  for edge in range(1, 54):
    peer_live = bool(instance and 1 < edge <= 53)
    active = 2 < edge <= 29
    for index in range(target.instances):
      lower = index < instance and peer_live
      selected = index == instance and active
      slot = index if lower else 0
      chain = None
      if (lower and edge > 3 + index) or (selected and edge > 5):
        chain = {"logical_chain": slot, "am_bank": 0, "move_key": 3 + index if lower else 2}
      row: dict[str, Any] = {
        "run": run,
        "edge": edge,
        "instance": index,
        "tile": 0,
        "owner": _OWNER if lower else primary if selected else None,
        "phase_generation": 1 if lower else 2 if selected else None,
        "logical_slot": slot if lower or selected else None,
        "bank_live": int(chain is not None),
        "chains": [chain, None],
        "d_valid": 0,
        "d_ready": 0,
        "l_fire": 0,
        "L": [],
        "operand": [],
        "D": [],
        "compute": [],
        "pipeline": [],
        "conflict": 0,
      }
      if not index:
        for key in (
          "entries",
          "transport",
          "vector",
          "helper",
          "terminal",
          "phase_signal",
          "frontend",
          "closure",
        ):
          row[key] = []
        row.update(
          active_mask=int(peer_live) | int(active) << measured,
          release_mask=int(peer_live and edge == 53) | int(edge == 29) << measured,
          busy_mask=((1 << instance) - 1 if peer_live else 0) | (int(active) << instance),
          commit_mask=0,
          flag_mask=0,
        )
      rows.append(row)

  def wire(edge: int, index: int = instance) -> dict:
    return rows[(edge - 1) * target.instances + index]

  if instance:
    wire(1, 0)["transport"].append(
      {
        "stage": "phase_open",
        "owner": _OWNER,
        "mapping": [1, 2 if instance == 2 else 0],
        "move_key": 0,
        "grant_generation": 1,
        "program_epoch": 0,
        "op_seq": 0,
        "action": 0,
      }
    )
    for slot in range(instance):
      wire(3 + slot, 0)["transport"].append(
        {
          "stage": "chain_open",
          "owner": _OWNER,
          "slot_mask": 1 << slot,
          "logical_chain": slot,
          "incarnation": 1,
          "move_key": 3 + slot,
          "grant_generation": 1,
          "op_seq": slot + 1,
          "action": slot + 1,
        }
      )
  wire(2, 0)["transport"].append(
    {
      "stage": "phase_open",
      "owner": primary,
      "mapping": [1 << instance, 0],
      "move_key": 1,
      "grant_generation": 2,
      "program_epoch": 0,
      "op_seq": 0,
      "action": 0,
    }
  )
  wire(5, 0)["transport"].append(
    {
      "stage": "chain_open",
      "owner": primary,
      "slot_mask": 1,
      "logical_chain": 0,
      "incarnation": 1,
      "move_key": 2,
      "grant_generation": 2,
      "op_seq": 1,
      "action": 1,
    }
  )
  mtype = {"BF16-MAC-TK2": 16450, "BF16-MAC-TK1": 16418, "BF16-TAIL": 12322}[target.mode]
  # Context 0 is an actual competing program when measuring VME1 or VME2. It
  # obtains the lower singleton/pair first and completes one MAC on each slot.
  for i in range(2 + instance):
    peer = i >= 2
    j = i - 2 if peer else i
    inst = j if peer else instance
    move_key = 3 + j if peer else 2
    seq = (instance + 2 if peer else 3) + 2 * j
    ctx = 0 if peer else measured
    tag = seq << 13 | (j + 1) << 1 | ctx
    base = 4096 if peer else 0
    parent = {"tag": tag, "class": 5, "lane": 0, "ctx_slot": ctx, "pc": base + seq * 4}
    e2 = (30 if peer else 6) + j * 3
    wire(e2, 0)["frontend"].append(
      dict(
        parent,
        stage="e2",
        armed=1,
        operation=1 + j if peer else 1,
        operand_group=0,
        instance_mask=1 << inst,
        am_bank=0,
        move_key=move_key,
      )
    )
    wire(e2 + 1, 0)["frontend"].append(
      dict(parent, stage="mode", accepted=1, mt_index=0, mtype=mtype, vtype=457)
    )
    start = (37 if peer else 13) + (4 + int(fault == "gap")) * j
    for lane in range(4):
      child = {"tag": tag, "lane": lane, "child": lane}
      wire(e2 + 2, inst)["pipeline"].append(dict(child, stage="rs_push"))
      wire(start + 3, inst)["pipeline"].append(
        dict(child, stage="rs_pop", am_bank=0, move_key=move_key, vl=16, rob_key=4 | ctx)
      )
    for quad in range(4):
      for strip in range(4):
        if target.mode == "BF16-TAIL" and quad >= 2 and strip >= 2:
          continue
        edge = start + strip + quad // 2 + quad % 2
        mask = 0xFFFFFFFFFFFFFFFF if target.mode.endswith("TK2") else 0x3333333333333333
        wire(edge, inst)["compute"].append(
          {
            "stage": "bf16_pe_accept",
            "tag": tag,
            "pe_block": quad,
            "strip": strip,
            "mt_index": 0,
            "mask": mask,
            "valid_lanes": mask.bit_count() // 2,
          }
        )
    commit = (49 if peer else 25) + 2 * j
    wire(commit, 0)["commit_mask"] = 1 << inst
    wire(commit, inst)["pipeline"] = [
      {"stage": stage, "tag": tag} for stage in ("vmert", "commit", "settle")
    ]
    wire(commit + 1, inst)["pipeline"] = [{"stage": "retire", "tag": tag}]
  first = wire(13)["compute"][0]
  if fault == "missing_mask":
    del first["mask"]
  elif fault == "wrong_half":
    first["mask"] = 0xCCCCCCCCCCCCCCCC
  elif fault == "lanes":
    first["valid_lanes"] += 1
  elif fault == "wrong_tag":
    first["tag"] ^= 2
  elif fault == "owner":
    wire(13)["owner"] = {**primary, "ctx_generation": 1}
  elif fault == "mode":
    wire(7, 0)["frontend"][0]["mtype"] = 16418
  elif fault == "route":
    wire(6, 0)["frontend"][0]["instance_mask"] ^= 3
  elif fault == "selector":
    wire(6, 0)["frontend"][0]["operation"] = 2
  elif fault == "stale":
    wire(13)["chains"][0]["move_key"] += 1
  elif fault == "phantom_peer":
    wire(1, 0)["transport"] = []
    wire(2, 0)["active_mask"] = 0
    wire(2, 0).update(owner=None, phase_generation=None, logical_slot=None)
  elif fault == "released_peer":
    wire(2, 0)["release_mask"] = 1
  elif fault == "peer_mask":
    wire(37, 0)["compute"][0]["mask"] = 0
  elif fault == "duplicate_row":
    wire(13, 1)["instance"] = 0
  elif fault == "retire":
    wire(28)["pipeline"] = []
  return rows


def _evidence(root: Path, target: work.Target, fault: str = "") -> dict:
  program = _save(root, "microkernel.text", struct.pack("<6I", *_WORDS))
  item: dict[str, Any] = {
    "target": asdict(target),
    "microkernel": program,
    "geometry": peak.geometry(target),
    "instances": [],
  }
  batch = "b" * 32
  for inst in range(target.instances):
    defect = fault if inst == 1 else ""
    manifest: dict[str, Any] = {
      "schema": "cn_cu_peak_run/v2",
      "target": item["target"],
      "geometry": item["geometry"],
      "microkernel_sha256": program["sha256"],
      "numeric_profile_sha256": peak._PROFILE,
      "instance": inst,
      "batch": "e" * 32 if defect == "campaign" else batch,
      "nonce": f"{1 if defect == 'repeated_session' else inst + 1:032x}",
      "first_edge": 1,
      "last_edge": 53,
      "text_base": 0,
    }
    extra = {}
    if inst:
      words = _peer_words(inst)
      peer = _save(root, f"peer{inst}.text", struct.pack(f"<{len(words)}I", *words))
      extra["peer"] = peer
      manifest.update(peer_microkernel_sha256=peer["sha256"], peer_text_base=4096)
    identity = _save(root, f"m{inst}.json", _line(manifest))
    run = identity["sha256"]
    request = {
      "run": run,
      "max_edges": 54,
      "max_edge_records": 53 * target.instances,
      "max_row_bytes": 8192,
      "max_total_bytes": 2**20,
    }
    header = {
      "schema": "cn_cu_edges/v1",
      "run_identity_digest": run,
      "capture_request_digest": CaptureSession(run).negotiate(request)["request_sha256"],
    }
    rows = _raw(run, target, inst, defect)
    trailer = {"records": len(rows), "complete": True}
    records = []
    for ctx in range(1 + int(inst > 0)):
      is_peer = inst > 0 and ctx == 0
      program_words = _peer_words(inst) if is_peer else _WORDS
      edges = [1, 3, 4][: inst + 1] + [30, 50, 51, 52][: 2 * inst] if is_peer else [2, 5, 6, 26, 27, 28]
      for seq, (word, edge) in enumerate(zip(program_words, edges, strict=True)):
        native: dict[str, int] = dict.fromkeys(CN_RETIRE_WORD_NAMES, 0)
        native.update(
          pc=(4096 if is_peer else 0) + seq * 4,
          ctx_slot=ctx,
          op_seq=seq,
          instruction=word ^ int(defect == ("peer_program" if is_peer else "program")),
        )
        records.append({"tile": 0, "edge_ordinal": edge, "lane": ctx, "words": list(native.values())})
    records.sort(key=lambda r: (r["edge_ordinal"], r["lane"]))
    item["instances"].append(
      {
        **extra,
        "instance": inst,
        "manifest": identity,
        "request": _save(root, f"r{inst}.json", _line(request)),
        "edges": _save(root, f"e{inst}.jsonl", b"".join(map(_line, [header, *rows, trailer]))),
        "retirements": _save(root, f"t{inst}.jsonl", b"".join(map(_line, records))),
      }
    )
  return {
    "schema": "cn_cu_peak_evidence/v2",
    "numeric_profile_sha256": peak._PROFILE,
    "batch": batch,
    "targets": [item],
  }


@pytest.mark.parametrize(
  ("n", "mode", "rate"), [(2, "BF16-MAC-TK2", 128), (3, "BF16-MAC-TK1", 64), (3, "BF16-TAIL", 48)]
)
def test_calibration_accounts_for_every_physical_vme(tmp_path: Path, n: int, mode: str, rate: int) -> None:
  target = _target(n, mode)
  document = _evidence(tmp_path, target)
  witnesses = peak.calibrations(tmp_path, document, {target})[target]
  assert [work.count_work(w) for w in witnesses] == [
    tuple(8 * rate if i == j else 0 for i in range(n)) for j in range(n)
  ]
  assert peak.calibration_nonces(tmp_path, document) == {f"{i + 1:032x}" for i in range(n)}
  # The theoretical denominator still charges idle instances and complete fill/drain gaps.
  sample = replace(
    witnesses[0],
    run="observed",
    first=5,
    last=24,
    fires=tuple(replace(f, run="observed") for f in witnesses[0].fires),
  )
  assert peak._facts(sample, witnesses, 8 * rate) == (8 * rate, 20, n * rate)


def test_prebuild_recipe_pins_program_and_instances_but_not_later_library(tmp_path: Path) -> None:
  document = _evidence(tmp_path, _target())
  item = document["targets"][0]
  plan = peak.recipe(document)
  item["target"]["library_sha256"] = "c" * 64
  document["batch"] = "2" * 32
  assert peak.recipe(document) == plan
  assert plan["targets"][0]["required_instances"] == [0, 1]
  item["microkernel"]["sha256"] = "d" * 64
  assert peak.recipe(document) != plan


@pytest.mark.parametrize(
  ("fault", "code", "reason"),
  [
    ("campaign", "input_error", "foreign calibration campaign"),
    ("repeated_session", "input_error", "repeated calibration session"),
    ("program", "FAIL", "foreign calibration program"),
    ("missing_mask", "INCOMPLETE", "malformed mask"),
    ("wrong_half", "FAIL", "wrong BF16 mask"),
    ("lanes", "FAIL", "lane count"),
    ("wrong_tag", "FAIL", "outside its live MAC parent"),
    ("owner", "FAIL", "without its live owner"),
    ("mode", "FAIL", "mismatched calibration mode"),
    ("route", "FAIL", "ungranted parent"),
    ("phantom_peer", "FAIL", "lowest-free"),
    ("released_peer", "FAIL", "lowest-free"),
    ("peer_program", "FAIL", "foreign calibration program"),
    ("peer_mask", "FAIL", "wrong BF16 mask"),
    ("selector", "FAIL", "wrongly routed"),
    ("stale", "FAIL", "without its live owner"),
    ("duplicate_row", "INCOMPLETE", "repeated instance"),
    ("retire", "INCOMPLETE", "MAC commits"),
    ("gap", "FAIL", "steady PE rate"),
  ],
)
def test_resealed_raw_calibration_defects(tmp_path: Path, fault: str, code: str, reason: str) -> None:
  target = _target(mode="BF16-TAIL" if fault == "wrong_half" else "BF16-MAC-TK2")
  document = _evidence(tmp_path, target, fault)
  with pytest.raises(CaptureError, match=reason) as error:
    peak.calibrations(tmp_path, document, {target})
  assert error.value.verdict == code


@pytest.mark.parametrize(
  ("fault", "code", "reason"),
  [
    ("missing", "INCOMPLETE", "configured physical instance"),
    ("duplicate", "input_error", "repeated calibration instance"),
    ("library", "input_error", "target, mode or library"),
    ("mode", "input_error", "target, mode or library"),
    ("geometry", "input_error", "foreign calibration geometry"),
    ("guess", "input_error", "calibration target fields"),
    ("sidecar", "input_error", "calibration run fields"),
    ("legacy", "INCOMPLETE", "legacy N1"),
  ],
)
def test_calibration_identity_and_population(tmp_path: Path, fault: str, code: str, reason: str) -> None:
  target = _target(1 if fault == "legacy" else 2)
  document = _evidence(tmp_path, target)
  item = document["targets"][0]
  if fault == "missing":
    item["instances"].pop()
  elif fault == "duplicate":
    item["instances"][1]["instance"] = 0
  elif fault == "library":
    target = replace(target, library_sha256="d" * 64)
  elif fault == "mode":
    target = replace(target, mode="BF16-TAIL")
  elif fault == "geometry":
    item["geometry"]["initiation_interval"] = 2
  elif fault == "guess":
    item["peak_macs_per_edge"] = 128
  elif fault == "sidecar":
    item["instances"][0]["masks"] = "inferred"
  with pytest.raises(CaptureError, match=reason) as error:
    peak.calibrations(tmp_path, document, {target})
  assert error.value.verdict == code
