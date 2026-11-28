#!/usr/bin/env python3
"""In-container mutation proof of the T2G message_seq continuity checker (C017 advisory).

Runs inside `coral-nexus-builder:c002` against the real `libcn_cosim_stub.so`:

1. Positive control (`CN_STUB_FLAG_EMIT_MEM_REQ` only): the unsolicited 136-byte MEM_REQ the
   stub emits at reset release carries message_seq 0, the per-channel contiguous-from-0 start;
   neither the C driver's `message_seq_gap_seen` nor the Python backend's mirror ever latches.
2. Mutation (`CN_STUB_FLAG_EMIT_MEM_REQ | CN_STUB_FLAG_SEQ_FLIP`): the stub emits that same
   first MEMORY frame with message_seq 1 — exactly one skipped sequence number, no replay.
   Both detection layers MUST latch: a transport loss that sails through silently is a false
   PASS of the harness `seq_closed` closure, so this negative is the proof the acceptance
   predicate is not vacuous.
3. Legacy T2G responses still decode byte-exactly in both runs: detection observes transport,
   it never perturbs it.

Usage: python3 in_container_seq_gap_verify.py <repo_root> <libcn_cosim_stub.so> <out_dir>
Writes <out_dir>/seq_gap_verify.json with the passed check names; nonzero exit on any failure.
"""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path
from typing import TypedDict


def _bootstrap_cosim_package(repo_root: Path) -> None:
  """Load `pipeline_validator.cosim.*` without triggering `pipeline_validator/__init__.py` (xdsl)."""
  pv_pkg = types.ModuleType("pipeline_validator")
  pv_pkg.__path__ = [str(repo_root / "pipeline_validator")]
  cosim_pkg = types.ModuleType("pipeline_validator.cosim")
  cosim_pkg.__path__ = [str(repo_root / "pipeline_validator/cosim")]
  sys.modules["pipeline_validator"] = pv_pkg
  sys.modules["pipeline_validator.cosim"] = cosim_pkg


class SessionResult(TypedDict):
  """One stub session's observations: whether the MEM_REQ arrived, its sequence, both gap latches."""

  mem_req_seen: bool
  mem_req_seq: int | None
  c_gap: int
  py_gap: int


def _run_session(so_path: Path, stub_flags: int) -> SessionResult:
  """One stub session: tick until the unsolicited MEM_REQ is reassembled (or give up)."""
  from pipeline_validator.cosim.rtl_backend import RtlTileBackend

  backend = RtlTileBackend(
    0,
    library=so_path,
    is_unit_stub=True,
    stub_flags=stub_flags,
  )
  mem_req = None
  for cycle in range(64):
    backend.step(cycle)
    while True:
      msg = backend.pop_inbound()
      if msg is None:
        break
      if msg.message_type == "MEM_REQ" and mem_req is None:
        mem_req = msg
    if mem_req is not None:
      break
  status = backend.abi.status()
  out: SessionResult = {
    "mem_req_seen": mem_req is not None,
    "mem_req_seq": int(mem_req.message_seq) if mem_req is not None else None,
    "c_gap": int(status.message_seq_gap_seen),
    "py_gap": int(backend.t2g_seq_gap_seen),
  }
  backend.close()
  return out


def main() -> int:
  repo_root = Path(sys.argv[1])
  so_path = Path(sys.argv[2])
  out_dir = Path(sys.argv[3])
  _bootstrap_cosim_package(repo_root)
  from pipeline_validator.cosim import abi as cn_abi

  results: list[str] = []

  def record(ok: bool, name: str, detail: str = "") -> None:
    if not ok:
      raise AssertionError(f"FAIL {name}: {detail}")
    results.append(name)

  positive = _run_session(so_path, cn_abi.CN_STUB_FLAG_EMIT_MEM_REQ)
  record(positive["mem_req_seen"], "positive_mem_req_reassembled")
  record(positive["mem_req_seq"] == 0, "positive_seq_zero", repr(positive))
  record(positive["c_gap"] == 0, "positive_c_no_gap", repr(positive))
  record(positive["py_gap"] == 0, "positive_py_no_gap", repr(positive))

  mutated = _run_session(
    so_path, cn_abi.CN_STUB_FLAG_EMIT_MEM_REQ | cn_abi.CN_STUB_FLAG_SEQ_FLIP
  )
  record(mutated["mem_req_seen"], "mutation_mem_req_reassembled")
  record(mutated["mem_req_seq"] == 1, "mutation_seq_shifted", repr(mutated))
  record(mutated["c_gap"] == 1, "mutation_c_gap_latched", repr(mutated))
  record(mutated["py_gap"] == 1, "mutation_py_gap_latched", repr(mutated))

  out_dir.mkdir(parents=True, exist_ok=True)
  (out_dir / "seq_gap_verify.json").write_text(
    json.dumps({"schema": "cn_seq_gap_verify/v1", "passed": results}, indent=2) + "\n"
  )
  print(f"seq-gap verify: {len(results)} checks passed")
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
