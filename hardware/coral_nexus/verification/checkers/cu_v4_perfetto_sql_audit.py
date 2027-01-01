"""Independent Perfetto SQL semantic auditor (R22 / Plan §6.3).

Validates every emitted Perfetto volume strictly via pinned `trace_processor_shell` SQL against
an independent semantic projection constructed directly from raw capture `facts` and bookmarks
(never reusing `emit_perfetto_traces` output, never relying on counts or file hashes, and never
trusting unverified `full_ts`/`full_dur` args).

Covers per-event multiset equality of tracks, actual cycle/duration (`ts`, `dur` exact multiples
of 1000 ns), lossless 64-bit integer & string fields, and gapless/non-overlapping cross-volume
continuation reassembly across:
- UCE (`UCE.issue`, `UCE.return`, `UCE.retire`, `UCE.E2`, `UCE.stall_l0`, including R29 fields)
- Frame / W4 (`W4.vec.*`, `W4.scalar.*` addr/masks/bank/visible/deliver + per-lane non-overlap)
- RVV (`RVV.uop*` owner/op_seq/unit/abm + per-lane non-overlap)
- MFE / W6 (`MFE.*` track/owner/direction/txn_id/bytes/frame_offset)
- W1 DUT events & numeric `ph="C"` counters (process binding + exact integer values)
- Boundary (`BND.*`), `CANCEL.*`, and `RESET.*` milestones
- Physical VME `CU.L`, `CU.M`, `CU.D` (full valid mask, raw_file, raw_lines, chain/bank/group)
- Physical VME leases (owner/phase/duration + zero overlap) and waits (`wait:*`, `CU.diag_*`)
- Global instant bookmarks (all args exact, `args.edge == ts // 1000`)
- Verbatim Plan §6.3 SQL Q1 (stats), Q2 (`FOUR_MAC`), and Q3 (per-instance triple `L/M/D`).
"""

from __future__ import annotations

import csv
import io
import json
import math
import re
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeGuard

from pipeline_validator.cosim.run import REPO_ROOT

DEFAULT_TRACE_PROCESSOR_BIN = REPO_ROOT / "examples/artifacts/tools/trace_processor_shell"

# Verbatim Plan §6.3 SQL queries (Q1 stats, Q2 FOUR_MAC, Q3 triple L/M/D).
_Q1_SQL = "SELECT name, value FROM stats WHERE value != 0 AND severity IN ('error', 'data_loss');\n"
_Q2_SQL = (
  "SELECT ts / 1000 AS edge FROM slice WHERE name = 'CU.M' "
  "GROUP BY ts HAVING COUNT(DISTINCT extract_arg(arg_set_id, 'args.instance')) = 4;\n"
)
_Q3_SQL = (
  "WITH e AS (\n"
  "  SELECT ts, name, extract_arg(arg_set_id, 'args.scope_key') AS scope,\n"
  "         extract_arg(arg_set_id, 'args.block') AS block_id\n"
  "  FROM slice WHERE name IN ('CU.L', 'CU.M', 'CU.D')\n"
  ")\n"
  "SELECT scope, ts / 1000 AS edge FROM e\n"
  "WHERE (name = 'CU.L' AND block_id = 2) OR (name = 'CU.M' AND block_id = 1)\n"
  "   OR (name = 'CU.D' AND block_id = 0)\n"
  "GROUP BY scope, ts HAVING COUNT(DISTINCT name) = 3;\n"
)
_COUNTERS_SQL = (
  "SELECT json_array(\n"
  "  COALESCE(p.name, ''),\n"
  "  ct.name,\n"
  "  c.ts,\n"
  "  c.value\n"
  ") AS row_json\n"
  "FROM counter c\n"
  "JOIN counter_track ct ON c.track_id = ct.id\n"
  "LEFT JOIN process_counter_track pct ON ct.id = pct.id\n"
  "LEFT JOIN process p ON pct.upid = p.upid;\n"
)
_SLICES_SQL = (
  "SELECT json_array(\n"
  "  s.track_id,\n"
  "  COALESCE(tr.type, ''),\n"
  "  COALESCE(p.name, ''),\n"
  "  COALESCE(t.name, ''),\n"
  "  s.name,\n"
  "  s.ts,\n"
  "  s.dur,\n"
  "  json(COALESCE(ag.jargs, '{}'))\n"
  ") AS row_json\n"
  "FROM slice s\n"
  "LEFT JOIN track tr ON s.track_id = tr.id\n"
  "LEFT JOIN thread_track tt ON s.track_id = tt.id\n"
  "LEFT JOIN thread t ON tt.utid = t.utid\n"
  "LEFT JOIN process p ON t.upid = p.upid\n"
  "LEFT JOIN (\n"
  "  SELECT arg_set_id, json_group_object(key,\n"
  "    CASE value_type\n"
  "      WHEN 'int' THEN int_value\n"
  "      WHEN 'uint' THEN CASE WHEN int_value < 0 THEN display_value ELSE int_value END\n"
  "      WHEN 'bool' THEN CASE WHEN int_value = 0 THEN json('false') ELSE json('true') END\n"
  "      WHEN 'string' THEN string_value\n"
  "      WHEN 'real' THEN real_value\n"
  "      WHEN 'null' THEN NULL\n"
  "      ELSE display_value\n"
  "    END) AS jargs\n"
  "  FROM args\n"
  "  GROUP BY arg_set_id\n"
  ") ag ON ag.arg_set_id = s.arg_set_id\n"
  "ORDER BY s.track_id, s.ts, s.dur;\n"
)
_BATCH_SQL = (
  "SELECT '__SEC_Q1__' AS _sec_marker;\n"
  + _Q1_SQL
  + "SELECT '__SEC_Q2__' AS _sec_marker;\n"
  + _Q2_SQL
  + "SELECT '__SEC_Q3__' AS _sec_marker;\n"
  + _Q3_SQL
  + "SELECT '__SEC_COUNTERS__' AS _sec_marker;\n"
  + _COUNTERS_SQL
  + "SELECT '__SEC_SLICES__' AS _sec_marker;\n"
  + _SLICES_SQL
)

_CLIP_META_KEYS = frozenset({"args.clipped_end", "args.continuation", "args.full_ts", "args.full_dur"})
_RE_W4_LANE = re.compile(r"^W4 (vec|scalar) lane (\d+)$")
_RE_RVV_LANE = re.compile(r"^RVV ctx([01]) lane (\d+)$")
_RE_SCOPE_INST = re.compile(r"\|inst=(\d+)$")
_W6_WAIT_TERM_SLICES = frozenset(
  {"MFE.wait_park", "MFE.wait_release", "MFE.terminal_alloc", "MFE.terminal_store"}
)

_EXPECTED_CATEGORY_ORDER = (
  "Bookmarks",
  "W1",
  "BND",
  "CANCEL_RESET",
  "UCE",
  "VME_LMD",
  "VME_lease_wait",
  "W4",
  "RVV",
  "MFE",
)


class PerfettoSqlAuditError(RuntimeError):
  """Structured failure with verdict classification (`FAIL`, `INCOMPLETE`)."""

  def __init__(self, verdict: str, message: str) -> None:
    super().__init__(message)
    self.verdict = verdict


def _is_int(v: Any) -> TypeGuard[int]:
  return type(v) is int


def _intern(s: str) -> str:
  return sys.intern(s)


def _parse_int_str(val: str) -> int | None:
  s = val.strip()
  if not s:
    return None
  try:
    return int(s, 16) if s.startswith(("0x", "0X")) else int(s, 10)
  except ValueError:
    return None


def _exact_counter_int(val: Any) -> int | None:
  if type(val) is int:
    return val
  if type(val) is float:
    if not math.isfinite(val):
      return None
    iv = int(val)
    if float(iv) != val:
      return None
    return iv
  return None


def _stream_tp_volume(tp_bin: Path, trace_path: Path) -> Iterator[tuple[str, Any]]:
  """Stream Q1, Q2, Q3, COUNTERS, SLICES from ONE `trace_processor_shell` load with O(1) I/O buffer."""
  with tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as err_fh:
    proc = subprocess.Popen(
      [str(tp_bin), "-q", "/dev/stdin", str(trace_path)],
      stdin=subprocess.PIPE,
      stdout=subprocess.PIPE,
      stderr=err_fh,
      text=True,
    )
    assert proc.stdin is not None and proc.stdout is not None
    try:
      proc.stdin.write(_BATCH_SQL)
      proc.stdin.close()

      cur_sec: str | None = None
      cur_hdr: list[str] | None = None
      stdout_it = iter(proc.stdout)
      for raw_line in stdout_it:
        s = raw_line.rstrip("\r\n")
        if not s:
          continue
        if s == '"_sec_marker"':
          nxt = next(stdout_it, "").strip().strip('"')
          if nxt.startswith("__SEC_") and nxt.endswith("__"):
            cur_sec = nxt[len("__SEC_") : -2]
            cur_hdr = None
            continue
        if cur_sec is None:
          continue
        if cur_hdr is None:
          if cur_sec in ("COUNTERS", "SLICES"):
            cur_hdr = ["row_json"]
          else:
            cur_hdr = next(csv.reader([s]))
          continue
        if cur_sec in ("COUNTERS", "SLICES"):
          if len(s) < 2 or s[0] != '"' or s[-1] != '"':
            raise PerfettoSqlAuditError(
              "FAIL", f"malformed SQL JSON row in {trace_path.name} ({cur_sec}): {s[:120]!r}"
            )
          yield cur_sec, json.loads(s[1:-1])
        else:
          vals = next(csv.reader(io.StringIO(s)))
          yield cur_sec, dict(zip(cur_hdr, vals))
    finally:
      if proc.stdout is not None:
        proc.stdout.close()
      rc = proc.wait()
    if rc != 0:
      err_fh.seek(0)
      err_txt = err_fh.read().strip()
      raise PerfettoSqlAuditError(
        "FAIL", f"trace_processor_shell failed (rc={rc}) on {trace_path}: {err_txt}"
      )


@dataclass
class _ExpectedProjection:
  buckets: dict[str, Counter[tuple[Any, ...]]]
  counters: Counter[tuple[str, str, int, int]]
  q2_edges: set[int]
  q3_pairs: set[tuple[str, int]]
  expected_counts: dict[str, int]


def _build_independent_projection(
  facts: Mapping[str, Any],
  bookmarks_for_run: Sequence[Mapping[str, Any]],
  *,
  include_vme: bool,
) -> _ExpectedProjection:
  """Independently project raw capture `facts` & bookmarks into per-category semantic multisets."""
  last_edge = max(1, int(facts["last_edge"]))
  instances = int(facts["instances"])
  buckets: dict[str, Counter[tuple[Any, ...]]] = {cat: Counter() for cat in _EXPECTED_CATEGORY_ORDER}
  counters: Counter[tuple[str, str, int, int]] = Counter()

  # 1. Bookmarks (global instants)
  bm_bucket = buckets["Bookmarks"]
  for bm in bookmarks_for_run:
    be = bm.get("edge")
    if _is_int(be) and 1 <= be <= last_edge:
      bm_bucket[
        (
          str(bm["bookmark"]),
          be,
          _intern(str(bm.get("family", ""))),
          _intern(str(bm.get("kind", "positive"))),
          be,
          str(bm.get("summary", "")),
          _intern(str(bm.get("raw_file", ""))),
          int(bm.get("raw_line", 0) or 0),
        )
      ] += 1

  # 2. W1 DUT events & numeric counters
  w1_bucket = buckets["W1"]
  for w in facts.get("w1_dut_events") or ():
    ow = w["owner"]
    t_lbl = "Task ctx0 (W1/phase/retire)" if (ow is None or ow[0] == 0) else "Task ctx1 (W1/phase/retire)"
    tname = _intern(t_lbl)
    ow_s = _intern(f"ctx{ow[0]}_gen{ow[1]}" if ow else "tile")
    w1_bucket[
      (
        tname,
        _intern(f"W1.{w['event_kind']}"),
        int(w["edge"]),
        ow_s,
        _intern(hex(int(w["phase_grant_mask"]))),
        int(w["phase_generation"]),
        int(w["last_use_locked"]),
      )
    ] += 1
  p_task = _intern("Task / ctx0,ctx1")
  for c in facts.get("w1_counters") or ():
    ce = int(c["edge"])
    counters[(p_task, _intern("W1.pairs reserved_pairs"), ce, int(c["reserved_pairs"]))] += 1
    counters[(p_task, _intern("W1.pairs free_pairs"), ce, int(c["free_pairs"]))] += 1
    counters[(p_task, _intern("W1.terminals reserved_terminals"), ce, int(c["reserved_terminals"]))] += 1
    counters[(p_task, _intern("W1.terminals free_terminals"), ce, int(c["free_terminals"]))] += 1

  # 3. Boundary events
  bnd_bucket = buckets["BND"]
  for b in facts.get("boundary_events") or ():
    ow_opt = _intern(str(b["owner"])) if b.get("owner") else None
    disp_raw = b.get("dispatch_ordinal")
    disp_opt = int(disp_raw) if (_is_int(disp_raw) and disp_raw >= 0) else None
    dir_opt: str | None = None
    if b.get("type") == "PHASE_SIGNAL" and isinstance(b.get("fields"), Mapping):
      b_dir = b["fields"].get("direction")
      if b_dir is not None:
        dir_opt = _intern(str(b_dir))
    bnd_bucket[
      (_intern(f"BND.{b['type']}"), int(b["edge"]), int(b["msg_index"]), ow_opt, disp_opt, dir_opt)
    ] += 1

  # 4. CANCEL / RESET milestones
  cr_bucket = buckets["CANCEL_RESET"]
  ca = facts.get("cancel_anchors")
  if isinstance(ca, Mapping):
    for ak, av in ca.items():
      if _is_int(av) and 1 <= av <= last_edge:
        cr_bucket[(_intern(f"CANCEL.{ak}"), av, av)] += 1
      elif ak == "reset_phases" and isinstance(av, Mapping):
        for pk, pv in av.items():
          if _is_int(pv) and 1 <= pv <= last_edge:
            cr_bucket[(_intern(f"RESET.{pk}"), pv, pv)] += 1

  # 5. UCE: issue, return, stall_l0, retire (R29 provenance), E2 (R29 N1 + multi)
  uce_bucket = buckets["UCE"]
  for ctx in (0, 1):
    itn = _intern(f"UCE ctx{ctx} issue/E2")
    rtn = _intern(f"UCE ctx{ctx} retire")
    stn = _intern(f"UCE ctx{ctx} stall (lane0)")
    for u in (facts.get("uce_issues_by_ctx") or {}).get(ctx, ()):
      uce_bucket[
        (
          itn,
          _intern("UCE.issue"),
          int(u["edge"]),
          0,
          _intern(f"ctx{ctx}_gen{int(u['gen'])}"),
          int(u["op_seq"]),
          _intern(str(u["pc_hex"])),
          _intern(str(u["word_hex"])),
        )
      ] += 1
    for ur in (facts.get("uce_returns_by_ctx") or {}).get(ctx, ()):
      uce_bucket[
        (
          itn,
          _intern("UCE.return"),
          int(ur["edge"]),
          0,
          _intern(f"ctx{ctx}_gen{int(ur['gen'])}"),
          int(ur["op_seq"]),
          _intern(str(ur.get("parent_tag", ""))),
          _intern(str(ur.get("return_source", ""))),
        )
      ] += 1
    for us in (facts.get("uce_stall_spans_by_ctx") or {}).get(ctx, ()):
      s0 = int(us["start"])
      dur = max(1, int(us["end"]) - s0 + 1)
      uce_bucket[
        (
          stn,
          _intern("UCE.stall_l0"),
          s0,
          dur,
          _intern(f"ctx{ctx}_gen{int(us['gen'])}"),
          int(us["op_seq"]),
          _intern(str(us["pc_hex"])),
        )
      ] += 1
    for r in (facts.get("retires_by_ctx") or {}).get(ctx, ()):
      uce_bucket[
        (
          rtn,
          _intern("UCE.retire"),
          int(r["edge"]),
          0,
          _intern(f"ctx{ctx}_gen{int(r['gen'])}"),
          int(r["op_seq"]),
          _intern(str(r["pc_hex"])),
          _intern(str(r["word_hex"])),
          _intern(str(r.get("source", "retirements.jsonl"))),
          _intern(str(r["generation_phase"])) if r.get("generation_phase") else None,
          int(r["raw_line"]) if r.get("raw_line") is not None else None,
          int(r["uce_raw_line"]) if r.get("uce_raw_line") is not None else None,
        )
      ] += 1
  for e2 in facts.get("e2_events") or ():
    ctx_i = 0 if int(e2["ctx_slot"]) == 0 else 1
    e2_ow = e2.get("owner")
    ow_s = _intern(f"ctx{e2_ow[0]}_gen{e2_ow[1]}" if e2_ow else f"ctx{int(e2['ctx_slot'])}_gen0")
    uce_bucket[
      (
        _intern(f"UCE ctx{ctx_i} issue/E2"),
        _intern("UCE.E2"),
        int(e2["edge"]),
        0,
        ow_s,
        _intern(str(e2["tag"])),
        _intern(hex(int(e2["pc"]))),
        _intern(str(e2.get("source", "edges.frontend.e2"))),
        int(e2["op_seq"]) if e2.get("op_seq") is not None else None,
        _intern(str(e2["word_hex"])) if e2.get("word_hex") else None,
        int(e2["operation"]) if e2.get("operation") is not None else None,
        _intern(hex(int(e2["instance_mask"]))) if e2.get("instance_mask") is not None else None,
        int(e2["am_bank"]) if e2.get("am_bank") is not None else None,
        int(e2["uce_raw_line"]) if e2.get("uce_raw_line") is not None else None,
        int(e2["edges_raw_line"]) if e2.get("edges_raw_line") is not None else None,
      )
    ] += 1

  # 6. Physical VME tracks + W4 + RVV + MFE (when include_vme=True)
  m_insts_by_edge: dict[int, set[int]] = defaultdict(set)
  lmd_by_scope_edge: dict[tuple[str, int], set[tuple[str, int]]] = defaultdict(set)
  if include_vme:
    # 6a. CU.L / CU.M / CU.D full semantic projections (including raw_file, raw_lines, 64-bit masks)
    lmd_bucket = buckets["VME_LMD"]
    for rec in (facts.get("agg_lmd") or {}).values():
      name = _intern(str(rec["name"]))
      edge = int(rec["edge"])
      inst = int(rec["instance"])
      scope = _intern(str(rec["scope_key"]))
      blk = int(rec["block"])
      ch = int(rec["chain"])
      owner = _intern(str(rec["owner"]))
      pgen = int(rec["phase_generation"])
      rfile = _intern(str(rec.get("raw_file") or ""))
      rlines = ",".join(str(x) for x in rec.get("raw_lines", ()))
      pname = _intern(f"VME {inst} (Physical Instance {inst})")
      tname = _intern(f"VME {inst} / {name.split('.')[1]}")
      if name == "CU.L":
        lmd_bucket[
          (
            pname,
            tname,
            name,
            edge,
            inst,
            scope,
            blk,
            ch,
            owner,
            pgen,
            rfile,
            rlines,
            int(rec["operand_group"]),
            _intern(str(rec["group_generation"])),
            int(rec["word_count"]),
          )
        ] += 1
      elif name == "CU.M":
        m_insts_by_edge[edge].add(inst)
        lmd_bucket[
          (
            pname,
            tname,
            name,
            edge,
            inst,
            scope,
            blk,
            ch,
            owner,
            pgen,
            rfile,
            rlines,
            int(rec["am_bank"]),
            _intern(str(rec["source_kind"])),
            int(rec["effective_work"]),
            int(rec["pe_beats"]),
            _intern(str(rec["active_mask_hex"])),
          )
        ] += 1
      else:
        lmd_bucket[
          (
            pname,
            tname,
            name,
            edge,
            inst,
            scope,
            blk,
            ch,
            owner,
            pgen,
            rfile,
            rlines,
            int(rec["am_bank"]),
            int(rec["drain_words"]),
          )
        ] += 1
      lmd_by_scope_edge[(scope, edge)].add((name, blk))

    # 6b. VME leases (independently derived from raw grants with per-instance boundary trimming)
    lw_bucket = buckets["VME_lease_wait"]
    leases_by_inst: dict[int, list[tuple[int, int, tuple[int, int], int]]] = defaultdict(list)
    for g in facts.get("grants") or ():
      gm = int(g["grant_mask"])
      t0 = max(1, int(g["t_open"]))
      t1 = min(last_edge, int(g["t_rel"]))
      if t1 < t0:
        continue
      ow_g = g["owner"]
      pg_g = int(g["phase_generation"])
      for i in range(instances):
        if (gm >> i) & 1:
          leases_by_inst[i].append((t0, t1, (int(ow_g[0]), int(ow_g[1])), pg_g))
    for i, ivs in leases_by_inst.items():
      ivs.sort(key=lambda x: (x[0], x[1]))
      pname = _intern(f"VME {i} (Physical Instance {i})")
      tname = _intern(f"VME {i} / lease")
      for j, (s0, s1, ow_g, pg_g) in enumerate(ivs):
        if j + 1 < len(ivs) and s1 >= ivs[j + 1][0]:
          s1 = ivs[j + 1][0] - 1
        dur = 0 if s1 < s0 else (s1 - s0 + 1)
        ow_s = _intern(f"ctx{ow_g[0]}_gen{ow_g[1]}")
        lname = _intern(f"lease {ow_s} p{pg_g}")
        lw_bucket[(pname, tname, "lease", lname, s0, dur, i, ow_s, pg_g)] += 1

    # 6c. VME diagnostic zero-mask/cancelled instants & coalesced wait spans
    for dz in facts.get("diag_zero_events") or ():
      inst = int(dz["instance"])
      pname = _intern(f"VME {inst} (Physical Instance {inst})")
      tname = _intern(f"VME {inst} / wait")
      lw_bucket[
        (
          pname,
          tname,
          "diag",
          _intern("CU.diag_zero_or_cancel"),
          int(dz["edge"]),
          0,
          inst,
          _intern(str(dz["sdk"])),
          int(dz["raw_line"]),
        )
      ] += 1
    for inst_k, spans in (facts.get("stall_spans_by_inst") or {}).items():
      inst = int(inst_k)
      pname = _intern(f"VME {inst} (Physical Instance {inst})")
      tname = _intern(f"VME {inst} / wait")
      for s0_raw, s1_raw, slabel_raw in spans:
        s0 = int(s0_raw)
        dur = max(1, int(s1_raw) - s0 + 1)
        slabel = _intern(str(slabel_raw))
        lw_bucket[(pname, tname, "wait", _intern(f"wait:{slabel}"), s0, dur, inst, slabel)] += 1

    # 6d. Frame / W4 spans (full address, masks, bank, bank_addr, write/visible/deliver edges)
    w4_bucket = buckets["W4"]
    for sp in facts.get("w4_spans") or ():
      s0 = int(sp["start"])
      dur = max(1, int(sp["end"]) - s0 + 1)
      ch_s = str(sp["channel"])
      op_lbl = "W" if sp["is_write"] else "R"
      ow = sp["owner"]
      w4_bucket[
        (
          _intern(f"W4.{ch_s}.{op_lbl}"),
          s0,
          dur,
          _intern(f"ctx{ow[0]}_gen{ow[1]}"),
          _intern(str(sp["addr_hex"])),
          _intern(str(sp["byte_enable_hex"])),
          _intern(str(sp["byte_mask_hex"])),
          _intern(str(sp["producer_kind"])),
          int(sp["bank"]) if sp.get("bank") is not None else None,
          _intern(str(sp["bank_addr_hex"])) if sp.get("bank_addr_hex") is not None else None,
          int(sp["bank_write_edge"]) if sp.get("bank_write_edge") is not None else None,
          int(sp["store_visible_edge"]) if sp.get("store_visible_edge") is not None else None,
          int(sp["bank_read_deliver_edge"]) if sp.get("bank_read_deliver_edge") is not None else None,
        )
      ] += 1

    # 6e. RVV spans
    rvv_bucket = buckets["RVV"]
    for rv in facts.get("rvv_spans") or ():
      s0 = int(rv["start"])
      dur = max(1, int(rv["end"]) - s0 + 1)
      ctx_i = 0 if int(rv["ctx_slot"]) == 0 else 1
      rvv_bucket[
        (
          _intern(f"RVV.uop{rv['uop_type']}"),
          s0,
          dur,
          _intern(f"ctx{ctx_i}_gen{int(rv['ctx_generation'])}"),
          int(rv["op_seq"]),
          int(rv["unit"]),
          _intern(str(rv["abm_hex"])),
        )
      ] += 1

    # 6f. MFE / W6 events
    mfe_bucket = buckets["MFE"]
    for m in facts.get("mfe_events") or ():
      ow = m["owner"]
      ek = str(m["event_kind"])
      d = _intern(str(m["direction"]))
      sname = _intern(f"MFE.{ek}")
      if sname in _W6_WAIT_TERM_SLICES:
        tname = _intern("W6 WAIT/terminal")
      else:
        ctx_tag = "ctx0" if ow[0] == 0 else "ctx1"
        tname = _intern(f"MFE {ctx_tag} {'outbound' if d == 'outbound' else 'inbound'}")
      mfe_bucket[
        (
          tname,
          sname,
          int(m["edge"]),
          _intern(f"ctx{ow[0]}_gen{ow[1]}"),
          d,
          _intern(str(m["txn_id"])),
          int(m["byte_length"]),
          _intern(hex(int(m["frame_offset"]))),
        )
      ] += 1

  q2_edges = {e for e, insts in m_insts_by_edge.items() if len(insts) == 4}
  q3_pairs = {
    (sc, e)
    for (sc, e), pairs in lmd_by_scope_edge.items()
    if ("CU.L", 2) in pairs and ("CU.M", 1) in pairs and ("CU.D", 0) in pairs
  }
  expected_counts = {cat: sum(cnt.values()) for cat, cnt in buckets.items()}
  return _ExpectedProjection(
    buckets=buckets,
    counters=counters,
    q2_edges=q2_edges,
    q3_pairs=q3_pairs,
    expected_counts=expected_counts,
  )


def _extract_typed_args(
  raw_args: Mapping[str, Any],
  req_spec: Sequence[tuple[str, type]],
  opt_spec: Sequence[tuple[str, type]] = (),
  *,
  ignored_keys: frozenset[str] = frozenset(),
) -> tuple[tuple[Any, ...] | None, str | None]:
  """Strictly validate exact arg key set and exact Python types (rejecting bool-as-int / float-as-int)."""
  allowed: set[str] = set(ignored_keys)
  out: list[Any] = []
  for k, typ in req_spec:
    allowed.add(k)
    if k not in raw_args:
      return None, f"missing required arg {k}"
    v = raw_args[k]
    if type(v) is not typ:
      return None, f"arg {k} expected {typ.__name__}, got {type(v).__name__} ({v!r})"
    out.append(_intern(v) if isinstance(v, str) else v)
  for k, typ in opt_spec:
    allowed.add(k)
    if k in raw_args:
      v = raw_args[k]
      if type(v) is not typ:
        return None, f"arg {k} expected {typ.__name__}, got {type(v).__name__} ({v!r})"
      out.append(_intern(v) if isinstance(v, str) else v)
    else:
      out.append(None)
  extra_keys = [k for k in raw_args if k not in allowed]
  if extra_keys:
    return None, f"unexpected extra arg(s) {sorted(extra_keys)[:4]}"
  return tuple(out), None


def _consume_key(
  expected: Counter[tuple[Any, ...]],
  extra: Counter[tuple[Any, ...]],
  key: tuple[Any, ...],
) -> None:
  rem = expected.get(key)
  if rem is not None and rem > 0:
    if rem == 1:
      del expected[key]
    else:
      expected[key] = rem - 1
  else:
    extra[key] += 1


@dataclass(frozen=True)
class _SplitSegment:
  vol_idx: int
  edge: int
  dur: int
  is_clipped: bool
  is_cont: bool


def _format_mismatch_sample(
  cat: str,
  missing: Counter[tuple[Any, ...]],
  extra: Counter[tuple[Any, ...]],
  *,
  sql_total: int,
  exp_total: int,
) -> str:
  m_cnt = sum(missing.values())
  e_cnt = sum(extra.values())
  parts = [
    f"R22 {cat} semantic multiset mismatch: sql={sql_total} vs raw={exp_total} "
    f"(missing={m_cnt}, extra={e_cnt})"
  ]
  if missing:
    parts.append(f"sample_missing={next(iter(missing.keys()))!r}")
  if extra:
    parts.append(f"sample_extra={next(iter(extra.keys()))!r}")
  return "; ".join(parts)


def run_perfetto_sql_audit(
  trace_paths: Sequence[Path],
  facts: Mapping[str, Any],
  bookmarks_for_run: Sequence[Mapping[str, Any]],
  *,
  trace_processor_bin: Path | None = None,
  require_four_mac: bool = False,
  require_triple_instances: Sequence[int] | None = None,
  require_empty_triple: bool = False,
  include_vme: bool = True,
) -> dict[str, Any]:
  """Run verbatim Plan §6.3 SQL Q1/Q2/Q3 + full independent per-event semantic multiset audit."""
  tp_bin = DEFAULT_TRACE_PROCESSOR_BIN if trace_processor_bin is None else trace_processor_bin
  if not tp_bin.is_file():
    raise PerfettoSqlAuditError("INCOMPLETE", f"pinned trace_processor_shell not found: {tp_bin}")
  if not trace_paths:
    raise PerfettoSqlAuditError("INCOMPLETE", "no Perfetto trace volume paths provided for SQL audit")

  last_edge = max(1, int(facts["last_edge"]))
  num_vols = len(trace_paths)
  proj = _build_independent_projection(facts, bookmarks_for_run, include_vme=include_vme)
  expected_buckets = proj.buckets
  extra_buckets: dict[str, Counter[tuple[Any, ...]]] = {cat: Counter() for cat in _EXPECTED_CATEGORY_ORDER}
  expected_counters = proj.counters
  extra_counters: Counter[tuple[Any, ...]] = Counter()

  q1_errors: list[dict[str, Any]] = []
  q2_edges: set[int] = set()
  q3_pairs: set[tuple[str, int]] = set()
  sql_category_counts: Counter[str] = Counter()
  wrong_lmd_tracks: list[dict[str, Any]] = []
  wrong_aux_tracks: list[dict[str, Any]] = []
  wrong_other_tracks: list[dict[str, Any]] = []
  lease_overlaps: list[dict[str, Any]] = []
  span_overlaps: list[dict[str, Any]] = []
  arg_schema_errors: list[str] = []
  ts_errors: list[str] = []
  clip_errors: list[str] = []
  counter_errors: list[str] = []

  # Cross-volume segment table keyed by (cat, proc_name, thread_name, name, semantic_key, full_ts, full_dur)
  split_segments: dict[tuple[Any, ...], list[_SplitSegment]] = defaultdict(list)
  # Per-volume observed edge bounds (from actual SQL counters + slices, NOT trusting otherData)
  vol_orig_min: list[int | None] = [None] * num_vols
  vol_orig_max: list[int | None] = [None] * num_vols
  vol_min_any: list[int | None] = [None] * num_vols
  vol_max_end: list[int | None] = [None] * num_vols

  min_edge_all: int | None = None
  max_edge_all: int | None = None
  max_end_edge_all: int | None = None
  total_slices = 0
  lmd_slice_count = 0
  counter_slice_count = 0

  def _rec_arg_err(msg: str) -> None:
    if len(arg_schema_errors) < 8:
      arg_schema_errors.append(msg)

  def _rec_ts_err(msg: str) -> None:
    if len(ts_errors) < 8:
      ts_errors.append(msg)

  def _rec_clip_err(msg: str) -> None:
    if len(clip_errors) < 8:
      clip_errors.append(msg)

  def _record_vol_orig_edge(v_i: int, e_val: int) -> None:
    mn = vol_orig_min[v_i]
    mx = vol_orig_max[v_i]
    vol_orig_min[v_i] = e_val if mn is None else min(mn, e_val)
    vol_orig_max[v_i] = e_val if mx is None else max(mx, e_val)
    ma = vol_min_any[v_i]
    vol_min_any[v_i] = e_val if ma is None else min(ma, e_val)

  def _record_vol_span_bounds(v_i: int, e_start: int, e_end_incl: int) -> None:
    ma = vol_min_any[v_i]
    me = vol_max_end[v_i]
    vol_min_any[v_i] = e_start if ma is None else min(ma, e_start)
    vol_max_end[v_i] = e_end_incl if me is None else max(me, e_end_incl)

  def _check_track_overlap(
    vol_name: str,
    prev_map: dict[tuple[str, str], int],
    track_proc: str,
    track_thread: str,
    edge_v: int,
    dur_v: int,
    *,
    is_lease: bool = False,
  ) -> None:
    tk = (track_proc, track_thread)
    prev_e = prev_map.get(tk)
    if prev_e is not None and edge_v < prev_e:
      rec = {"volume": vol_name, "track": track_thread, "prev_end": prev_e, "cur_start": edge_v}
      if is_lease:
        if len(lease_overlaps) < 8:
          lease_overlaps.append(rec)
      elif len(span_overlaps) < 8:
        span_overlaps.append(rec)
    cur_end_excl = edge_v + dur_v
    prev_map[tk] = cur_end_excl if prev_e is None else max(prev_e, cur_end_excl)

  for vol_idx, tp in enumerate(trace_paths):
    if not tp.is_file():
      raise PerfettoSqlAuditError("INCOMPLETE", f"missing Perfetto trace volume: {tp.name}")

    # Within-volume track non-overlap & unique track_id per named track (sorted by track_id, ts, dur)
    prev_end_by_track: dict[tuple[str, str], int] = {}
    track_id_by_name: dict[tuple[str, str, str], int] = {}

    for sec, row in _stream_tp_volume(tp_bin, tp):
      if sec == "Q1":
        q1_errors.append({"volume": tp.name, "name": row.get("name"), "value": row.get("value")})
        continue
      if sec == "Q2":
        e_raw = row.get("edge")
        if e_raw not in (None, "", "[NULL]"):
          e_parsed = _parse_int_str(str(e_raw))
          if e_parsed is not None:
            q2_edges.add(e_parsed)
        continue
      if sec == "Q3":
        sc_raw = row.get("scope")
        e_raw = row.get("edge")
        if sc_raw and e_raw not in (None, "", "[NULL]"):
          e_parsed = _parse_int_str(str(e_raw))
          if e_parsed is not None:
            q3_pairs.add((str(sc_raw), e_parsed))
        continue
      if sec == "COUNTERS":
        c_proc, c_name, c_ts_ns, c_val = row
        counter_slice_count += 1
        if not _is_int(c_ts_ns) or c_ts_ns % 1000 != 0:
          if len(counter_errors) < 8:
            counter_errors.append(f"non-integer-cycle counter ts {c_ts_ns!r} on {c_name!r}")
          continue
        c_edge = c_ts_ns // 1000
        if c_edge < 1 or c_edge > last_edge:
          if len(counter_errors) < 8:
            counter_errors.append(f"counter edge {c_edge} outside [1..{last_edge}] on {c_name!r}")
        _record_vol_orig_edge(vol_idx, c_edge)
        _record_vol_span_bounds(vol_idx, c_edge, c_edge)
        c_ival = _exact_counter_int(c_val)
        if c_ival is None:
          if len(counter_errors) < 8:
            counter_errors.append(f"non-integer counter value {c_val!r} on {c_name!r}@{c_edge}")
          continue
        ckey = (_intern(str(c_proc)), _intern(str(c_name)), c_edge, c_ival)
        _consume_key(expected_counters, extra_counters, ckey)
        continue

      # sec == "SLICES"
      track_id, tr_type, pname, tname, sname, ts_ns, dur_ns, raw_args = row
      total_slices += 1
      t_key_id = (tr_type, pname, tname)
      prev_tid = track_id_by_name.get(t_key_id)
      if prev_tid is None:
        track_id_by_name[t_key_id] = int(track_id)
      elif prev_tid != int(track_id) and len(wrong_other_tracks) < 8:
        wrong_other_tracks.append(
          {
            "volume": tp.name,
            "error": "duplicate_track_id_for_name",
            "tr_type": tr_type,
            "proc": pname,
            "thread": tname,
            "track_ids": [prev_tid, int(track_id)],
          }
        )
      if not _is_int(ts_ns) or ts_ns % 1000 != 0 or not _is_int(dur_ns) or dur_ns % 1000 != 0 or dur_ns < 0:
        _rec_ts_err(f"{tp.name}: non-cycle-aligned slice {sname!r} ts_ns={ts_ns!r} dur_ns={dur_ns!r}")
        continue
      edge = ts_ns // 1000
      dur = dur_ns // 1000
      end_incl = edge if dur == 0 else (edge + dur - 1)
      min_edge_all = edge if min_edge_all is None else min(min_edge_all, edge)
      max_edge_all = edge if max_edge_all is None else max(max_edge_all, edge)
      max_end_edge_all = end_incl if max_end_edge_all is None else max(max_end_edge_all, end_incl)
      _record_vol_span_bounds(vol_idx, edge, end_incl)

      if not isinstance(raw_args, Mapping):
        _rec_arg_err(f"{sname}@{edge}: malformed args object")
        continue

      # Strictly parse cross-volume clip/continuation metadata (NEVER trust forged full_ts/full_dur!)
      present_clip = _CLIP_META_KEYS.intersection(raw_args.keys())
      is_clipped = False
      is_cont = False
      full_ts: int | None = None
      full_dur: int | None = None
      if present_clip:
        if num_vols == 1:
          _rec_clip_err(
            f"forged cross-volume metadata {sorted(present_clip)} on single-volume trace {sname}@{edge}"
          )
        else:
          ce_v = raw_args.get("args.clipped_end")
          co_v = raw_args.get("args.continuation")
          ft_v = raw_args.get("args.full_ts")
          fd_v = raw_args.get("args.full_dur")
          is_clipped = ce_v == 1 and _is_int(ce_v)
          is_cont = co_v == 1 and _is_int(co_v)
          bad_meta = (
            (ce_v is not None and not is_clipped)
            or (co_v is not None and not is_cont)
            or (not is_clipped and not is_cont)
            or (not _is_int(ft_v))
            or (not _is_int(fd_v))
            or fd_v <= dur
            or dur < 1
          )
          if bad_meta:
            _rec_clip_err(
              f"{tp.name}: invalid cross-volume metadata on {sname}@{edge}+{dur}: "
              f"clipped={ce_v!r} cont={co_v!r} full_ts={ft_v!r} full_dur={fd_v!r}"
            )
          else:
            full_ts = ft_v
            full_dur = fd_v

      if not is_cont:
        _record_vol_orig_edge(vol_idx, edge)

      # Classify slice by exact track + event name
      if tr_type == "legacy_chrome_global_instants" and pname == "" and tname == "":
        sql_category_counts["Bookmarks"] += 1
        if dur != 0 or present_clip:
          _rec_clip_err(f"Bookmark {sname}@{edge} must be unclipped instant (dur={dur})")
          continue
        vals, err = _extract_typed_args(
          raw_args,
          (
            ("args.family", str),
            ("args.kind", str),
            ("args.edge", int),
            ("args.summary", str),
            ("args.raw_file", str),
            ("args.raw_line", int),
          ),
        )
        if err or vals is None:
          _rec_arg_err(f"Bookmark {sname}@{edge}: {err}")
          continue
        if vals[2] != edge:
          _rec_arg_err(f"Bookmark {sname}@{edge}: args.edge={vals[2]} != ts={edge}")
        _consume_key(expected_buckets["Bookmarks"], extra_buckets["Bookmarks"], (sname, edge, *vals))
        continue

      if tr_type != "thread_execution":
        sql_category_counts["other"] += 1
        if len(wrong_other_tracks) < 8:
          wrong_other_tracks.append({"name": sname, "edge": edge, "tr_type": tr_type, "proc": pname})
        continue

      if sname in ("CU.L", "CU.M", "CU.D"):
        sql_category_counts["VME_LMD"] += 1
        lmd_slice_count += 1
        if dur != 0 or present_clip:
          _rec_clip_err(f"{sname}@{edge} must be unclipped instant (dur={dur})")
          continue
        base_req: tuple[tuple[str, type], ...] = (
          ("args.instance", int),
          ("args.scope_key", str),
          ("args.block", int),
          ("args.chain", int),
          ("args.owner", str),
          ("args.phase_generation", int),
          ("args.raw_file", str),
          ("args.raw_lines", str),
        )
        if sname == "CU.L":
          spec_req: tuple[tuple[str, type], ...] = (
            *base_req,
            ("args.operand_group", int),
            ("args.group_generation", str),
            ("args.word_count", int),
          )
        elif sname == "CU.M":
          spec_req = (
            *base_req,
            ("args.am_bank", int),
            ("args.source_kind", str),
            ("args.effective_work", int),
            ("args.pe_beats", int),
            ("args.active_mask_hex", str),
          )
        else:
          spec_req = (*base_req, ("args.am_bank", int), ("args.drain_words", int))
        vals, err = _extract_typed_args(raw_args, spec_req)
        if err or vals is None:
          _rec_arg_err(f"{sname}@{edge}: {err}")
          continue
        inst_v = vals[0]
        want_proc = f"VME {inst_v} (Physical Instance {inst_v})"
        want_thread = f"VME {inst_v} / {sname.split('.')[1]}"
        if pname != want_proc or tname != want_thread:
          if len(wrong_lmd_tracks) < 8:
            wrong_lmd_tracks.append(
              {
                "name": sname,
                "edge": edge,
                "inst": inst_v,
                "got": f"{pname} | {tname}",
                "want": f"{want_proc} | {want_thread}",
              }
            )
        if sname == "CU.M":
          eff_v = vals[10]
          mask_int = _parse_int_str(vals[12])
          if eff_v <= 0 or mask_int is None or mask_int == 0:
            _rec_arg_err(f"CU.M@{edge} inst={inst_v}: invalid effective_work={eff_v} mask={vals[12]!r}")
        lmd_key = (_intern(pname), _intern(tname), _intern(sname), edge, *vals)
        _consume_key(expected_buckets["VME_LMD"], extra_buckets["VME_LMD"], lmd_key)
        continue

      if sname in ("UCE.issue", "UCE.return", "UCE.retire", "UCE.E2", "UCE.stall_l0"):
        if is_cont:
          sql_category_counts["continuations"] += 1
        else:
          sql_category_counts["UCE"] += 1
        if pname != "UCE / ctx0,ctx1":
          if len(wrong_other_tracks) < 8:
            wrong_other_tracks.append(
              {"name": sname, "edge": edge, "got": pname, "want": "UCE / ctx0,ctx1"}
            )
        if sname == "UCE.issue":
          if dur != 0 or present_clip:
            _rec_clip_err(f"UCE.issue@{edge} must be unclipped instant (dur={dur})")
            continue
          vals, err = _extract_typed_args(
            raw_args,
            (("args.owner", str), ("args.op_seq", int), ("args.pc", str), ("args.word", str)),
          )
          if err or vals is None:
            _rec_arg_err(f"UCE.issue@{edge}: {err}")
            continue
          _consume_key(
            expected_buckets["UCE"],
            extra_buckets["UCE"],
            (_intern(tname), _intern(sname), edge, 0, *vals),
          )
        elif sname == "UCE.return":
          if dur != 0 or present_clip:
            _rec_clip_err(f"UCE.return@{edge} must be unclipped instant (dur={dur})")
            continue
          vals, err = _extract_typed_args(
            raw_args,
            (("args.owner", str), ("args.op_seq", int), ("args.tag", str), ("args.return_source", str)),
          )
          if err or vals is None:
            _rec_arg_err(f"UCE.return@{edge}: {err}")
            continue
          _consume_key(
            expected_buckets["UCE"],
            extra_buckets["UCE"],
            (_intern(tname), _intern(sname), edge, 0, *vals),
          )
        elif sname == "UCE.retire":
          if dur != 0 or present_clip:
            _rec_clip_err(f"UCE.retire@{edge} must be unclipped instant (dur={dur})")
            continue
          vals, err = _extract_typed_args(
            raw_args,
            (
              ("args.owner", str),
              ("args.op_seq", int),
              ("args.pc", str),
              ("args.word", str),
              ("args.source", str),
            ),
            (("args.generation_phase", str), ("args.raw_line", int), ("args.uce_raw_line", int)),
          )
          if err or vals is None:
            _rec_arg_err(f"UCE.retire@{edge}: {err}")
            continue
          _consume_key(
            expected_buckets["UCE"],
            extra_buckets["UCE"],
            (_intern(tname), _intern(sname), edge, 0, *vals),
          )
        elif sname == "UCE.E2":
          if dur != 0 or present_clip:
            _rec_clip_err(f"UCE.E2@{edge} must be unclipped instant (dur={dur})")
            continue
          vals, err = _extract_typed_args(
            raw_args,
            (("args.owner", str), ("args.tag", str), ("args.pc", str), ("args.source", str)),
            (
              ("args.op_seq", int),
              ("args.word", str),
              ("args.operation", int),
              ("args.instance_mask", str),
              ("args.am_bank", int),
              ("args.uce_raw_line", int),
              ("args.edges_raw_line", int),
            ),
          )
          if err or vals is None:
            _rec_arg_err(f"UCE.E2@{edge}: {err}")
            continue
          _consume_key(
            expected_buckets["UCE"],
            extra_buckets["UCE"],
            (_intern(tname), _intern(sname), edge, 0, *vals),
          )
        elif sname == "UCE.stall_l0":
          if dur < 1:
            _rec_ts_err(f"UCE.stall_l0@{edge} must have dur>=1, got {dur}")
            continue
          _check_track_overlap(tp.name, prev_end_by_track, pname, tname, edge, dur)
          vals, err = _extract_typed_args(
            raw_args,
            (("args.owner", str), ("args.op_seq", int), ("args.pc", str)),
            ignored_keys=_CLIP_META_KEYS if present_clip else frozenset(),
          )
          if err or vals is None:
            _rec_arg_err(f"UCE.stall_l0@{edge}: {err}")
            continue
          if present_clip:
            if full_ts is not None and full_dur is not None:
              skey = ("UCE", _intern(pname), _intern(tname), _intern(sname), vals, full_ts, full_dur)
              split_segments[skey].append(_SplitSegment(vol_idx, edge, dur, is_clipped, is_cont))
          else:
            _consume_key(
              expected_buckets["UCE"],
              extra_buckets["UCE"],
              (_intern(tname), _intern(sname), edge, dur, *vals),
            )
        continue

      if sname.startswith("W4."):
        if is_cont:
          sql_category_counts["continuations"] += 1
        else:
          sql_category_counts["W4"] += 1
        if dur < 1:
          _rec_ts_err(f"{sname}@{edge} must have dur>=1, got {dur}")
          continue
        _check_track_overlap(tp.name, prev_end_by_track, pname, tname, edge, dur)
        m_lane = _RE_W4_LANE.match(tname)
        bad_w4_track = (
          pname != "Frame / W4"
          or m_lane is None
          or int(m_lane.group(2)) >= 100
          or (sname.startswith("W4.vec.") and m_lane.group(1) != "vec")
          or (sname.startswith("W4.scalar.") and m_lane.group(1) != "scalar")
          or sname not in ("W4.vec.R", "W4.vec.W", "W4.scalar.R", "W4.scalar.W")
        )
        if bad_w4_track and len(wrong_aux_tracks) < 8:
          wrong_aux_tracks.append({"proc": pname, "thread": tname, "slice": sname, "edge": edge})
        vals, err = _extract_typed_args(
          raw_args,
          (
            ("args.owner", str),
            ("args.addr", str),
            ("args.byte_enable", str),
            ("args.byte_mask", str),
            ("args.producer_kind", str),
          ),
          (
            ("args.bank", int),
            ("args.bank_addr_hex", str),
            ("args.bank_write_edge", int),
            ("args.store_visible_edge", int),
            ("args.bank_read_deliver_edge", int),
          ),
          ignored_keys=_CLIP_META_KEYS if present_clip else frozenset(),
        )
        if err or vals is None:
          _rec_arg_err(f"{sname}@{edge}: {err}")
          continue
        if present_clip:
          if full_ts is not None and full_dur is not None:
            skey = ("W4", _intern(pname), _intern(tname), _intern(sname), vals, full_ts, full_dur)
            split_segments[skey].append(_SplitSegment(vol_idx, edge, dur, is_clipped, is_cont))
        else:
          _consume_key(expected_buckets["W4"], extra_buckets["W4"], (_intern(sname), edge, dur, *vals))
        continue

      if sname.startswith("RVV."):
        if is_cont:
          sql_category_counts["continuations"] += 1
        else:
          sql_category_counts["RVV"] += 1
        if dur < 1:
          _rec_ts_err(f"{sname}@{edge} must have dur>=1, got {dur}")
          continue
        _check_track_overlap(tp.name, prev_end_by_track, pname, tname, edge, dur)
        vals, err = _extract_typed_args(
          raw_args,
          (("args.owner", str), ("args.op_seq", int), ("args.unit", int), ("args.abm", str)),
          ignored_keys=_CLIP_META_KEYS if present_clip else frozenset(),
        )
        if err or vals is None:
          _rec_arg_err(f"{sname}@{edge}: {err}")
          continue
        ow_v = vals[0]
        m_rvv = _RE_RVV_LANE.match(tname)
        want_ctx = "0" if ow_v.startswith("ctx0_") else ("1" if ow_v.startswith("ctx1_") else "")
        if (
          pname != "RVV / ctx0,ctx1"
          or m_rvv is None
          or int(m_rvv.group(2)) >= 100
          or not want_ctx
          or m_rvv.group(1) != want_ctx
        ):
          if len(wrong_aux_tracks) < 8:
            wrong_aux_tracks.append({"proc": pname, "thread": tname, "slice": sname, "owner": ow_v})
        if present_clip:
          if full_ts is not None and full_dur is not None:
            skey = ("RVV", _intern(pname), _intern(tname), _intern(sname), vals, full_ts, full_dur)
            split_segments[skey].append(_SplitSegment(vol_idx, edge, dur, is_clipped, is_cont))
        else:
          _consume_key(expected_buckets["RVV"], extra_buckets["RVV"], (_intern(sname), edge, dur, *vals))
        continue

      if sname.startswith("MFE."):
        sql_category_counts["MFE"] += 1
        if dur != 0 or present_clip:
          _rec_clip_err(f"{sname}@{edge} must be unclipped instant (dur={dur})")
          continue
        vals, err = _extract_typed_args(
          raw_args,
          (
            ("args.owner", str),
            ("args.direction", str),
            ("args.txn_id", str),
            ("args.bytes", int),
            ("args.frame_offset", str),
          ),
        )
        if err or vals is None:
          _rec_arg_err(f"{sname}@{edge}: {err}")
          continue
        ow_v, dir_v = vals[0], vals[1]
        if sname in _W6_WAIT_TERM_SLICES:
          want_mfe_t = "W6 WAIT/terminal"
        else:
          ctx_tag = "ctx0" if ow_v.startswith("ctx0_") else ("ctx1" if ow_v.startswith("ctx1_") else "")
          dir_lbl = "outbound" if dir_v == "outbound" else "inbound"
          want_mfe_t = f"MFE {ctx_tag} {dir_lbl}" if ctx_tag else ""
        if pname != "MFE / W6" or not want_mfe_t or tname != want_mfe_t:
          if len(wrong_aux_tracks) < 8:
            wrong_aux_tracks.append(
              {"proc": pname, "thread": tname, "slice": sname, "owner": ow_v, "dir": dir_v}
            )
        _consume_key(
          expected_buckets["MFE"],
          extra_buckets["MFE"],
          (_intern(tname), _intern(sname), edge, *vals),
        )
        continue

      if sname.startswith("W1."):
        sql_category_counts["W1"] += 1
        if dur != 0 or present_clip:
          _rec_clip_err(f"{sname}@{edge} must be unclipped instant (dur={dur})")
          continue
        if pname != "Task / ctx0,ctx1" or tname not in (
          "Task ctx0 (W1/phase/retire)",
          "Task ctx1 (W1/phase/retire)",
        ):
          if len(wrong_other_tracks) < 8:
            wrong_other_tracks.append({"name": sname, "edge": edge, "proc": pname, "thread": tname})
        vals, err = _extract_typed_args(
          raw_args,
          (
            ("args.owner", str),
            ("args.phase_grant_mask", str),
            ("args.phase_generation", int),
            ("args.last_use_locked", int),
          ),
        )
        if err or vals is None:
          _rec_arg_err(f"{sname}@{edge}: {err}")
          continue
        _consume_key(
          expected_buckets["W1"],
          extra_buckets["W1"],
          (_intern(tname), _intern(sname), edge, *vals),
        )
        continue

      if sname.startswith("BND."):
        sql_category_counts["BND"] += 1
        if dur != 0 or present_clip:
          _rec_clip_err(f"{sname}@{edge} must be unclipped instant (dur={dur})")
          continue
        if pname != "Task / ctx0,ctx1" or tname != "Boundary / Reset":
          if len(wrong_other_tracks) < 8:
            wrong_other_tracks.append({"name": sname, "edge": edge, "proc": pname, "thread": tname})
        vals, err = _extract_typed_args(
          raw_args,
          (("args.msg_index", int),),
          (("args.owner", str), ("args.dispatch_ordinal", int), ("args.direction", str)),
        )
        if err or vals is None:
          _rec_arg_err(f"{sname}@{edge}: {err}")
          continue
        _consume_key(expected_buckets["BND"], extra_buckets["BND"], (_intern(sname), edge, *vals))
        continue

      if sname.startswith(("CANCEL.", "RESET.")):
        sql_category_counts["CANCEL_RESET"] += 1
        if dur != 0 or present_clip:
          _rec_clip_err(f"{sname}@{edge} must be unclipped instant (dur={dur})")
          continue
        if pname != "Task / ctx0,ctx1" or tname != "Boundary / Reset":
          if len(wrong_other_tracks) < 8:
            wrong_other_tracks.append({"name": sname, "edge": edge, "proc": pname, "thread": tname})
        vals, err = _extract_typed_args(raw_args, (("args.edge", int),))
        if err or vals is None:
          _rec_arg_err(f"{sname}@{edge}: {err}")
          continue
        if vals[0] != edge:
          _rec_arg_err(f"{sname}@{edge}: args.edge={vals[0]} != ts={edge}")
        _consume_key(
          expected_buckets["CANCEL_RESET"],
          extra_buckets["CANCEL_RESET"],
          (_intern(sname), edge, vals[0]),
        )
        continue

      if sname.startswith("lease "):
        if is_cont:
          sql_category_counts["continuations"] += 1
        else:
          sql_category_counts["VME_lease_wait"] += 1
        _check_track_overlap(tp.name, prev_end_by_track, pname, tname, edge, dur, is_lease=True)
        vals, err = _extract_typed_args(
          raw_args,
          (("args.instance", int), ("args.owner", str), ("args.phase", int)),
          ignored_keys=_CLIP_META_KEYS if present_clip else frozenset(),
        )
        if err or vals is None:
          _rec_arg_err(f"{sname}@{edge}: {err}")
          continue
        inst_v = vals[0]
        if pname != f"VME {inst_v} (Physical Instance {inst_v})" or tname != f"VME {inst_v} / lease":
          if len(wrong_other_tracks) < 8:
            wrong_other_tracks.append({"name": sname, "edge": edge, "proc": pname, "thread": tname})
        want_lease_name = f"lease {vals[1]} p{vals[2]}"
        if sname != want_lease_name:
          _rec_arg_err(f"lease slice name {sname!r} != args {want_lease_name!r}@{edge}")
        if present_clip:
          if full_ts is not None and full_dur is not None:
            skey = ("VME_lease", _intern(pname), _intern(tname), _intern(sname), vals, full_ts, full_dur)
            split_segments[skey].append(_SplitSegment(vol_idx, edge, dur, is_clipped, is_cont))
        else:
          _consume_key(
            expected_buckets["VME_lease_wait"],
            extra_buckets["VME_lease_wait"],
            (_intern(pname), _intern(tname), "lease", _intern(sname), edge, dur, *vals),
          )
        continue

      if sname.startswith("wait:"):
        if is_cont:
          sql_category_counts["continuations"] += 1
        else:
          sql_category_counts["VME_lease_wait"] += 1
        if dur < 1:
          _rec_ts_err(f"{sname}@{edge} must have dur>=1, got {dur}")
          continue
        _check_track_overlap(tp.name, prev_end_by_track, pname, tname, edge, dur)
        vals, err = _extract_typed_args(
          raw_args,
          (("args.instance", int), ("args.stall_bits", str)),
          ignored_keys=_CLIP_META_KEYS if present_clip else frozenset(),
        )
        if err or vals is None:
          _rec_arg_err(f"{sname}@{edge}: {err}")
          continue
        inst_v = vals[0]
        if pname != f"VME {inst_v} (Physical Instance {inst_v})" or tname != f"VME {inst_v} / wait":
          if len(wrong_other_tracks) < 8:
            wrong_other_tracks.append({"name": sname, "edge": edge, "proc": pname, "thread": tname})
        if sname != f"wait:{vals[1]}":
          _rec_arg_err(f"wait slice name {sname!r} != args.stall_bits {vals[1]!r}@{edge}")
        if present_clip:
          if full_ts is not None and full_dur is not None:
            skey = ("VME_wait", _intern(pname), _intern(tname), _intern(sname), vals, full_ts, full_dur)
            split_segments[skey].append(_SplitSegment(vol_idx, edge, dur, is_clipped, is_cont))
        else:
          _consume_key(
            expected_buckets["VME_lease_wait"],
            extra_buckets["VME_lease_wait"],
            (_intern(pname), _intern(tname), "wait", _intern(sname), edge, dur, *vals),
          )
        continue

      if sname == "CU.diag_zero_or_cancel":
        sql_category_counts["VME_lease_wait"] += 1
        if dur != 0 or present_clip:
          _rec_clip_err(f"{sname}@{edge} must be unclipped instant (dur={dur})")
          continue
        vals, err = _extract_typed_args(
          raw_args,
          (("args.instance", int), ("args.sdk", str), ("args.raw_line", int)),
        )
        if err or vals is None:
          _rec_arg_err(f"{sname}@{edge}: {err}")
          continue
        inst_v = vals[0]
        if pname != f"VME {inst_v} (Physical Instance {inst_v})" or tname != f"VME {inst_v} / wait":
          if len(wrong_other_tracks) < 8:
            wrong_other_tracks.append({"name": sname, "edge": edge, "proc": pname, "thread": tname})
        _consume_key(
          expected_buckets["VME_lease_wait"],
          extra_buckets["VME_lease_wait"],
          (_intern(pname), _intern(tname), "diag", _intern(sname), edge, 0, *vals),
        )
        continue

      sql_category_counts["other"] += 1
      if len(wrong_other_tracks) < 8:
        wrong_other_tracks.append({"name": sname, "edge": edge, "proc": pname, "thread": tname})

  # Cross-volume ordering, boundary disjointness & gapless/non-overlapping continuation reassembly
  if num_vols > 1:
    for v_i in range(num_vols):
      if vol_orig_min[v_i] is None or vol_orig_max[v_i] is None:
        _rec_clip_err(f"volume {v_i} ({trace_paths[v_i].name}) contains no non-continuation events")
    for v_i in range(num_vols - 1):
      v_omax = vol_orig_max[v_i]
      v_mend = vol_max_end[v_i]
      nxt_omin = vol_orig_min[v_i + 1]
      nxt_amin = vol_min_any[v_i + 1]
      if v_omax is not None and nxt_omin is not None and v_omax >= nxt_omin:
        _rec_clip_err(
          f"edge-atomic split violated between vol {v_i} (max_orig={v_omax}) "
          f"and vol {v_i + 1} (min_orig={nxt_omin})"
        )
      if v_mend is not None and nxt_omin is not None and v_mend >= nxt_omin:
        _rec_clip_err(
          f"slice overflow past volume {v_i} boundary: max_end={v_mend} >= vol {v_i + 1} start={nxt_omin}"
        )
      if nxt_amin is not None and nxt_omin is not None and nxt_amin < nxt_omin:
        _rec_clip_err(
          f"continuation slice starts before vol {v_i + 1} origin: min_any={nxt_amin} < min_orig={nxt_omin}"
        )

    for skey, segs in split_segments.items():
      s_kind, pname_s, tname_s, sname_s, vals_s, f_ts, f_dur = skey
      by_vol: dict[int, list[_SplitSegment]] = defaultdict(list)
      for seg in segs:
        by_vol[seg.vol_idx].append(seg)
      origins = [seg for seg in segs if seg.is_clipped and not seg.is_cont]
      if not origins:
        _rec_clip_err(
          f"orphan continuation without clipped origin for {sname_s} "
          f"(full={f_ts}+{f_dur}, segs={len(segs)})"
        )
        continue
      used_by_vol: dict[int, int] = defaultdict(int)
      for orig in origins:
        v0 = orig.vol_idx
        if v0 >= num_vols - 1:
          _rec_clip_err(f"clipped origin in last volume {v0} for {sname_s}@{orig.edge}")
          continue
        nxt_start = vol_orig_min[v0 + 1]
        if orig.edge != f_ts:
          _rec_clip_err(f"clipped origin {sname_s} ts={orig.edge} != full_ts={f_ts}")
          continue
        if nxt_start is None or orig.edge + orig.dur != nxt_start:
          _rec_clip_err(
            f"clipped origin {sname_s}@{orig.edge}+{orig.dur} does not reach vol {v0 + 1} start {nxt_start}"
          )
          continue
        chain: list[_SplitSegment] = [orig]
        used_by_vol[v0] += 1
        cur_v = v0
        cur_end = orig.edge + orig.dur
        chain_ok = True
        while cur_end < f_ts + f_dur:
          cur_v += 1
          if cur_v >= num_vols:
            _rec_clip_err(
              f"incomplete cross-volume chain for {sname_s} (full={f_ts}+{f_dur}, stopped at {cur_end})"
            )
            chain_ok = False
            break
          cands = [
            c
            for c in by_vol.get(cur_v, ())
            if c.is_cont and c.edge == cur_end and (c.is_clipped == (cur_end + c.dur < f_ts + f_dur))
          ]
          if not cands:
            _rec_clip_err(
              f"cross-volume gap/overlap/missing continuation for {sname_s} at vol {cur_v} "
              f"expected_start={cur_end} (full={f_ts}+{f_dur})"
            )
            chain_ok = False
            break
          chosen = cands[0]
          by_vol[cur_v].remove(chosen)
          used_by_vol[cur_v] += 1
          if chosen.is_clipped:
            nxt_b = vol_orig_min[cur_v + 1] if cur_v + 1 < num_vols else None
            if nxt_b is None or chosen.edge + chosen.dur != nxt_b:
              _rec_clip_err(
                f"middle continuation {sname_s} in vol {cur_v} ends at {chosen.edge + chosen.dur} "
                f"!= vol {cur_v + 1} start {nxt_b}"
              )
              chain_ok = False
              break
          cur_end = chosen.edge + chosen.dur
          chain.append(chosen)
        if not chain_ok:
          continue
        total_dur = sum(c.dur for c in chain)
        if cur_end != f_ts + f_dur or total_dur != f_dur or chain[-1].is_clipped:
          _rec_clip_err(
            f"cross-volume duration mismatch for {sname_s}: sum_dur={total_dur} end={cur_end} "
            f"vs full={f_ts}+{f_dur}"
          )
          continue
        if s_kind == "UCE":
          _consume_key(
            expected_buckets["UCE"],
            extra_buckets["UCE"],
            (tname_s, sname_s, f_ts, f_dur, *vals_s),
          )
        elif s_kind == "W4":
          _consume_key(expected_buckets["W4"], extra_buckets["W4"], (sname_s, f_ts, f_dur, *vals_s))
        elif s_kind == "RVV":
          _consume_key(expected_buckets["RVV"], extra_buckets["RVV"], (sname_s, f_ts, f_dur, *vals_s))
        elif s_kind == "VME_lease":
          _consume_key(
            expected_buckets["VME_lease_wait"],
            extra_buckets["VME_lease_wait"],
            (pname_s, tname_s, "lease", sname_s, f_ts, f_dur, *vals_s),
          )
        elif s_kind == "VME_wait":
          _consume_key(
            expected_buckets["VME_lease_wait"],
            extra_buckets["VME_lease_wait"],
            (pname_s, tname_s, "wait", sname_s, f_ts, f_dur, *vals_s),
          )
      # Any leftover unmatched continuation segment is an orphan / duplicate!
      leftover = sum(1 for rem in by_vol.values() for r in rem if r.is_cont)
      if leftover > 0:
        _rec_clip_err(
          f"unmatched/duplicate continuation segments ({leftover}) for {sname_s} (full={f_ts}+{f_dur})"
        )

  # Assemble final diagnostics
  errors: list[str] = []

  if q1_errors:
    errors.append(f"SQL Q1 stats error/data_loss non-empty: {q1_errors[:5]}")

  if q2_edges != proj.q2_edges:
    errors.append(
      f"SQL Q2 FOUR_MAC mismatch: sql={len(q2_edges)} vs raw={len(proj.q2_edges)} "
      f"(sql_only={sorted(q2_edges - proj.q2_edges)[:5]}, raw_only={sorted(proj.q2_edges - q2_edges)[:5]})"
    )
  if require_four_mac and not q2_edges:
    errors.append("SQL Q2 FOUR_MAC expected non-empty on designated positive, got empty")

  if q3_pairs != proj.q3_pairs:
    errors.append(f"SQL Q3 triple LMD mismatch: sql={len(q3_pairs)} vs raw={len(proj.q3_pairs)}")
  if require_empty_triple and q3_pairs:
    errors.append(f"SQL Q3 triple LMD expected empty on negative ablation, got {len(q3_pairs)}")
  q3_insts_seen: set[int] = set()
  for sc, _e in q3_pairs:
    m_inst = _RE_SCOPE_INST.search(sc)
    if m_inst:
      q3_insts_seen.add(int(m_inst.group(1)))
  if require_triple_instances is not None:
    missing_insts = sorted(set(require_triple_instances) - q3_insts_seen)
    if missing_insts:
      errors.append(
        f"SQL Q3 triple LMD missing required physical instances "
        f"{missing_insts} (saw {sorted(q3_insts_seen)})"
      )

  if wrong_lmd_tracks:
    errors.append(f"CU.L/M/D track binding errors: {wrong_lmd_tracks[:5]}")
  if wrong_aux_tracks:
    errors.append(f"W4/RVV/MFE thread track binding errors: {wrong_aux_tracks[:5]}")
  if wrong_other_tracks:
    errors.append(f"R22 track binding errors: {wrong_other_tracks[:5]}")
  if lease_overlaps:
    errors.append(f"invalid overlapping lease slices: {lease_overlaps[:5]}")
  if span_overlaps:
    errors.append(f"R22 invalid overlapping span slices on non-overlapping lane: {span_overlaps[:5]}")
  if ts_errors:
    errors.append(f"R22 timestamp/duration alignment errors: {ts_errors[:5]}")
  if clip_errors:
    errors.append(f"R22 cross-volume continuation/clipping errors: {clip_errors[:5]}")
  if arg_schema_errors:
    errors.append(f"R22 slice arg schema/type errors: {arg_schema_errors[:5]}")
  if counter_errors:
    errors.append(f"R22 counter alignment/value errors: {counter_errors[:5]}")

  if expected_counters or extra_counters:
    exp_c_total = len(facts.get("w1_counters") or ()) * 4
    errors.append(
      f"W1 counter multiset mismatch: sql={counter_slice_count} vs raw={exp_c_total} "
      f"(missing={sum(expected_counters.values())}, extra={sum(extra_counters.values())})"
    )

  if min_edge_all is not None and (
    min_edge_all < 1
    or (max_edge_all is not None and max_edge_all > last_edge)
    or (max_end_edge_all is not None and max_end_edge_all > last_edge)
  ):
    errors.append(
      f"timestamp drift outside [1..{last_edge}]: "
      f"start=[{min_edge_all}..{max_edge_all}] max_end={max_end_edge_all}"
    )

  for cat in _EXPECTED_CATEGORY_ORDER:
    if expected_buckets[cat] or extra_buckets[cat]:
      errors.append(
        _format_mismatch_sample(
          cat,
          expected_buckets[cat],
          extra_buckets[cat],
          sql_total=sql_category_counts.get(cat, 0),
          exp_total=proj.expected_counts[cat],
        )
      )

  if sql_category_counts.get("other", 0) > 0:
    errors.append(f"R22 unexpected unclassified slices in Perfetto: {sql_category_counts['other']}")
  if total_slices != sum(sql_category_counts.values()):
    errors.append(
      f"R22 total_slices mismatch: sql={total_slices} vs category_sum={sum(sql_category_counts.values())}"
    )

  wrong_track_total = len(wrong_lmd_tracks) + len(wrong_aux_tracks) + len(wrong_other_tracks)
  verdict = "PASS" if not errors else "FAIL"
  return {
    "schema": "cn_cu_v4_sql_audit/v1",
    "verdict": verdict,
    "volumes": [tp.name for tp in trace_paths],
    "q1_stats_errors": q1_errors,
    "q2_four_mac_edges_count": len(q2_edges),
    "q2_four_mac_sample_edges": sorted(q2_edges)[:8],
    "q3_triple_lmd_count": len(q3_pairs),
    "q3_triple_lmd_instances": sorted(q3_insts_seen),
    "q3_triple_lmd_samples": [{"scope": sc, "edge": e} for sc, e in sorted(q3_pairs)[:8]],
    "lmd_multiset_count": lmd_slice_count,
    "wrong_track_count": wrong_track_total,
    "w1_counter_samples": counter_slice_count,
    "total_slices": total_slices,
    "category_counts": dict(sorted(sql_category_counts.items())),
    "slice_edge_bounds": [min_edge_all, max_edge_all],
    "last_edge": last_edge,
    "bookmarks_checked": len(
      [b for b in bookmarks_for_run if _is_int(b.get("edge")) and 1 <= b["edge"] <= last_edge]
    ),
    "lease_overlap_count": len(lease_overlaps),
    "errors": errors,
  }


__all__ = [
  "DEFAULT_TRACE_PROCESSOR_BIN",
  "PerfettoSqlAuditError",
  "run_perfetto_sql_audit",
]
