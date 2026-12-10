"""Unit tests for C053 / W3-05 review remediation invariants (R1, R2, R4, R5, R6)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

VERIF_DIR = Path(__file__).resolve().parents[1]
H_DIR = VERIF_DIR.parent
ORACLE_DIR = VERIF_DIR / "oracle"
SCRIPTS_LIB_DIR = H_DIR / "scripts/lib"
for _p in (VERIF_DIR, ORACLE_DIR, SCRIPTS_LIB_DIR):
  if str(_p) not in sys.path:
    sys.path.insert(0, str(_p))

import region_state  # noqa: E402
from checkers import c2_partial_order, c4_numeric, g3_region_terminal as g3_chk  # noqa: E402
from checkers.runner import Finding, WireEvent  # noqa: E402


def test_r4_c4_numeric_rejects_missing_g3_runs_on_c053_manifest(tmp_path: Path) -> None:
  manifest = {
    "schema": "cn_w3_cs1_manifest/v1",
    "card": "C053",
    "workstream": "W3-05",
    "evidence": [],
    "c4_numeric": [],
  }
  mpath = tmp_path / "cs1_manifest.json"
  mpath.write_text(json.dumps(manifest), encoding="utf-8")
  rep = c4_numeric.verify_manifest(mpath, tmp_path / "out")
  assert rep["verified"] is False
  assert any(c.get("reason") == "MISSING_G3_RUNS" for c in rep["checks"])


def test_r5_region_state_loads_sealed_c048_tm12_policy() -> None:
  pol = region_state.load_sealed_mode_policy("c048_tm12")
  assert pol.name == "c048_tm12"
  assert "FP32-TAIL" in pol.modes
  assert "BF16-TAIL" in pol.modes
  assert pol.modes["FP32-TAIL"]["tm"] == 12
  assert pol.modes["BF16-TAIL"]["tk"] == 1


def test_r1_resource_reports_records_pre_final_ticket_rollback_version() -> None:
  def _we(
    seq: int,
    cycle: int,
    channel: str,
    direction: str,
    record_kind: str,
    message_type: str,
    fields: dict[str, int],
  ) -> WireEvent:
    return WireEvent(
      seq=seq,
      cycle=cycle,
      edge=cycle,
      tile=0,
      channel=channel,
      direction=direction,
      record_kind=record_kind,
      message_type=message_type,
      message_seq=seq,
      beat_index=0,
      beat_count=1,
      payload=b"",
      fields=fields,
      identity={},
    )

  headers = [
    _we(
      1,
      10,
      "CTRL",
      "G2T",
      "g2t_header",
      "TASK_COMMIT",
      {
        "txn_id": 1,
        "ctx_slot": 0,
        "ctx_generation": 0,
        "l1_reserved_bytes": 3072,
        "launch_generation": 0,
        "root_launch_generation": 0,
        "dispatch_ordinal": 0,
        "task_id": 0,
        "context_handle": 0,
      },
    ),
    _we(
      2,
      12,
      "EVENT",
      "T2G",
      "t2g_header",
      "RESOURCE_UPDATE",
      {"ctx_slot": 0, "ctx_generation": 0, "version": 1, "arena_alloc_gen": 0},
    ),
    _we(3, 20, "CTRL", "G2T", "g2t_header", "TICKET_ROLLBACK", {"txn_id": 1}),
    _we(
      4,
      22,
      "EVENT",
      "T2G",
      "t2g_header",
      "RESOURCE_UPDATE",
      {"ctx_slot": 0, "ctx_generation": 0, "version": 2, "arena_alloc_gen": 0},
    ),
  ]
  requests, _txn_task, ctx_txn = c2_partial_order.index_requests(headers)
  findings: list[Finding] = []
  reports = c2_partial_order.resource_reports(headers, requests, ctx_txn, findings)
  assert findings == []
  assert reports[(0, 0, 0)]["hold_version"] == 1
  assert reports[(0, 0, 0)]["rollback_version"] == 2


def test_r2_probe_rejects_suppressed_or_reordered_region_done(tmp_path: Path) -> None:
  rdir = tmp_path / "run"
  (rdir / "probe").mkdir(parents=True)
  # Minimal valid retirements (START, VTZERO, END, TASK_RET)
  def _ret(edge: int, seq: int, pc: int, insn: int) -> dict[str, object]:
    return {
      "edge_ordinal": edge,
      "lane": 0,
      "tile": 0,
      "words": [0, 0, seq, 0, pc, insn, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0],
    }

  rets = [
    _ret(10, 1, 0, 0x7CA05073),
    _ret(12, 2, 4, 0x43E06057),
    _ret(20, 3, 8, 0x7CB05073),
    _ret(25, 4, 12, 0x7D305073),
  ]
  (rdir / "retirements.jsonl").write_text("\n".join(json.dumps(r) for r in rets) + "\n", encoding="utf-8")

  # Reordered: state_free at edge 24 AFTER w6_region_done_ack at edge 22 -> MUST FAIL.
  probe_lines = [
    {"schema": "cn_probe_vme_region/v1", "tile": 0, "contexts": 2, "instances": 1},
    {"edge": 11, "event": "e1_grant", "ctx": 0, "region_id": 1},
    {"edge": 12, "event": "e2_accept", "ctx": 0, "region_id": 1},
    {"edge": 14, "event": "op_settle", "ctx": 0, "region_id": 1},
    {"edge": 20, "event": "end_accept", "ctx": 0, "region_id": 1},
    {"edge": 22, "event": "w6_region_done_ack", "ctx": 0, "region_id": 1},
    {"edge": 24, "event": "state_free", "ctx": 0, "region_id": 1},
    {"edge": 26, "event": "final_store_visible", "ctx": 0, "region_id": 0},
    {"event": "end", "records": 9, "complete": True},
  ]
  (rdir / "probe/vme_region_raw.jsonl").write_text(
    "\n".join(json.dumps(r) for r in probe_lines) + "\n", encoding="utf-8"
  )
  errs = g3_chk.verify_vme_region_probe_and_retirements(
    rdir, expected_contexts=(0,), mode_table="reference", expect_mode="positive"
  )
  assert errs, "expected reordered state_free after w6_region_done_ack to fail"
