"""Read-only unified audit gate for Coral Nexus CU oneTile evidence (T012 Phase B).

Evaluates a typed ``cn_cu_gates_inputs/v1`` index against independent offline regrade
(``cu_regrade.regrade_plan``) for ``cu_run`` rows and ``g2_native_gate`` seals for
``legacy_run`` (configuration A) rows. Trusts ``regrade_plan`` for E0/E1 and enforces
index binding, configuration agreement, contract policy rules, and E2 witnesses.

The independent v2 path also requires verifier-side authority, a witnessed
pre-launch population and the original measurement pairs. It never grants execution.
"""

from __future__ import annotations

import argparse
import functools
import json
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn, TypeGuard

import yaml

HERE = Path(__file__).resolve().parent
H = HERE.parent
ROOT = H.parents[1]

INDEX_SCHEMA = "cn_cu_gates_inputs/v1"
MEASUREMENT_INDEX_SCHEMA = "cn_cu_gates_inputs/v2"
OUTPUT_SCHEMA = "cn_cu_gates/v1"
REGRADE_SCHEMA = "cn_cu_regrade/v1"
E3_STATUS = "NOT_EVALUATED"
E3_REASON = "CU_NO_REGISTERED_THRESHOLD"
PERF_GATES_CONTRACT = HERE / "contracts/perf_gates_contract_v1.yaml"
OBSERVATION_CONTRACT = HERE / "contracts/cu_perf_observation_contract_v1.yaml"

LEGACY_CONFIGURATIONS = frozenset({"A"})
VALID_KINDS = frozenset({"cu_run", "legacy_run"})
INDEX_KEYS = frozenset({"schema", "required", "rows"})
CU_ROW_KEYS = frozenset({"id", "configuration", "kind", "run", "scenario", "library"})
LEGACY_ROW_KEYS = frozenset({"id", "configuration", "kind", "run", "scenario"})
REF_KEYS = frozenset({"path", "sha256"})
EXIT_CODES = {"PASS": 0, "FAIL": 1, "INCOMPLETE": 2, "input_error": 3}

_HEX64 = re.compile(r"[0-9a-f]{64}")
_RTL_CYCLE_KEYS = frozenset({"rtl_cycles", "dut_cycles", "python_cycles_reported_as_rtl_cycles"})
_CYCLE_TIMEBASE_KEYS = frozenset({"cycles_timebase", "cycles_unit", "timebase"})
_DUT_TIME_TOKENS = ("rtl", "dut", "edge")
_DESIGN_SERVICE_KEYS = frozenset(
  {"service_claim", "service_evidence", "service_verdict", "throughput_claim"}
)
_DESIGN_BASIS_TOKENS = ("target_digest", "design_doc", "design_document")


@dataclass(frozen=True)
class _Contracts:
  forbidden_claims: frozenset[str]
  threshold_keys: frozenset[str]
  cu_metrics: tuple[str, ...]
  cu_metric_keys: frozenset[str]
  design_declared_field: str


@functools.lru_cache(maxsize=1)
def _contracts() -> _Contracts:
  perf = yaml.safe_load(PERF_GATES_CONTRACT.read_bytes())
  obs = yaml.safe_load(OBSERVATION_CONTRACT.read_bytes())
  pre_reg = perf["pre_registration"]
  threshold_keys = frozenset(
    {
      *(str(k).lower() for k in pre_reg["required_fields_per_row"]),
      *(k.lower() for k in pre_reg if "threshold" in k.lower()),
      *(k.lower() for k in obs if "threshold" in k.lower()),
      "threshold",
      "perf_verdict",
      "performance_verdict",
    }
  )
  # Exclude "edge" (shared with legacy native_vme flag snapshots) and prose entries.
  raw_metrics = [
    *(str(k) for k in obs["stream"]["counters"]["applies_to"] if k != "edge"),
    *(str(k) for k in obs["intersection"]["outputs"] if " " not in str(k)),
  ]
  cu_metrics = tuple(dict.fromkeys(raw_metrics))
  return _Contracts(
    forbidden_claims=frozenset(str(x).lower() for x in perf["forbidden_claims"]),
    threshold_keys=threshold_keys,
    cu_metrics=cu_metrics,
    cu_metric_keys=frozenset(m.lower() for m in cu_metrics),
    design_declared_field=str(obs["attribution"]["design_declared"]["field"]).lower(),
  )


def _ensure_root_on_path() -> None:
  root_str = str(ROOT)
  if root_str not in sys.path:
    sys.path.insert(0, root_str)


def regrade_plan(scenario: Path, out: Path, *, library: Path) -> dict[str, Any]:
  """Lazily invoke the independent offline CU plan regrader."""
  _ensure_root_on_path()
  from hardware.coral_nexus.verification.checkers.cu_regrade import regrade_plan as _regrade_plan

  return _regrade_plan(scenario, out, library=library)


def _is_nonneg_int(value: Any) -> TypeGuard[int]:
  return type(value) is int and value >= 0


def _read_json_strict(path: Path) -> dict[str, Any]:
  def reject(token: str) -> NoReturn:
    raise ValueError(f"non-finite JSON constant: {token}")

  def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
      raise ValueError("duplicate JSON key")
    return obj

  doc = json.loads(path.read_bytes().decode("utf-8"), object_pairs_hook=unique, parse_constant=reject)
  if not isinstance(doc, dict):
    raise ValueError(f"not a JSON object: {path}")
  return doc


def _row_result(
  row_id: str,
  configuration: str,
  kind: str,
  verdict: str,
  reasons: list[str],
  *,
  e0: bool = False,
  e1: bool = False,
  e2: bool = False,
  facts: dict[str, Any] | None = None,
  report_sha256: str | None = None,
  manifest_sha256: str | None = None,
) -> dict[str, Any]:
  grade = "E2" if (e0 and e1 and e2) else "E1" if (e0 and e1) else "E0" if e0 else "N/A"
  return {
    "id": row_id,
    "configuration": configuration,
    "kind": kind,
    "verdict": verdict,
    "grade": grade,
    "levels": {"E0": e0, "E1": e1, "E2": e2, "E3": E3_STATUS},
    "facts": facts if facts is not None else {},
    "reasons": list(reasons),
    "report_sha256": report_sha256,
    "manifest_sha256": manifest_sha256,
  }


def _validate_ref_shape(ref: Any, name: str) -> str | None:
  if not isinstance(ref, dict):
    return f"{name} reference must be an object"
  if unknown := sorted(set(ref) - REF_KEYS):
    return f"{name} reference has unknown key(s): {unknown}"
  if missing := sorted(REF_KEYS - set(ref)):
    return f"{name} reference missing key(s): {missing}"
  if not isinstance(ref["path"], str) or not ref["path"]:
    return f"{name} reference path must be a non-empty string"
  if not isinstance(ref["sha256"], str) or not _HEX64.fullmatch(ref["sha256"]):
    return f"{name} reference sha256 must be a 64-char lowercase hex digest"
  return None


def _design_basis_text(val: Any, design_field: str) -> bool:
  tokens = (design_field, *_DESIGN_BASIS_TOKENS)
  if isinstance(val, str):
    return any(tok in val.lower() for tok in tokens)
  if isinstance(val, dict):
    return any(str(k).lower() in tokens or _design_basis_text(v, design_field) for k, v in val.items())
  if isinstance(val, list):
    return any(_design_basis_text(item, design_field) for item in val)
  return False


def _scan_policy_violations(
  obj: Any, *, contracts: _Contracts, is_legacy: bool, prefix: str
) -> list[tuple[str, str]]:
  findings: list[tuple[str, str]] = []

  def walk(node: Any, path: str) -> None:
    if isinstance(node, list):
      for idx, item in enumerate(node):
        walk(item, f"{path}[{idx}]")
      return
    if not isinstance(node, dict):
      return
    for key, val in node.items():
      loc, lk = f"{path}.{key}", str(key).lower()
      if lk in contracts.forbidden_claims:
        findings.append(("FAIL", f"{lk}: forbidden claim at {loc}"))
      if lk in ("claim", "claims", "forbidden_claims"):
        for entry in [val] if isinstance(val, str) else val if isinstance(val, list) else []:
          if isinstance(entry, str) and entry.lower() in contracts.forbidden_claims:
            findings.append(("FAIL", f"{entry.lower()}: forbidden claim at {loc}"))
      if lk in contracts.threshold_keys:
        findings.append(("FAIL", f"unregistered_threshold: {key} at {loc}"))
      elif lk == "e3" and val != E3_STATUS:
        findings.append(("FAIL", f"unregistered_threshold: e3={val!r} at {loc}"))
      elif lk == "verdict" and isinstance(val, str) and "perf" in val.lower():
        findings.append(("FAIL", f"unregistered_threshold: {val!r} at {loc}"))
      if lk in _RTL_CYCLE_KEYS or (
        lk in _CYCLE_TIMEBASE_KEYS
        and isinstance(val, str)
        and any(t in val.lower() for t in _DUT_TIME_TOKENS)
      ):
        findings.append(("FAIL", f"python_cycles_reported_as_rtl_cycles: {key} at {loc}"))
      elif lk == "cycles" and (
        isinstance(val, dict) or (isinstance(val, str) and any(t in val.lower() for t in _DUT_TIME_TOKENS))
      ):
        findings.append(("FAIL", f"python_cycles_reported_as_rtl_cycles: cycles at {loc}"))
      if lk in _DESIGN_SERVICE_KEYS or (
        lk == "basis" and _design_basis_text(val, contracts.design_declared_field)
      ):
        findings.append(("FAIL", f"CU_DESIGN_AS_MEASURED: {key} at {loc}"))
      if lk == "gap_status" and val != "none":
        findings.append(("INCOMPLETE", f"gap_window: gap_status={val!r} at {loc}"))
      if lk == "truncated" and val is True:
        findings.append(("INCOMPLETE", f"truncated_window: truncated=True at {loc}"))
      if lk == "overflow" and val is True:
        findings.append(("INCOMPLETE", f"quota_window: overflow=True at {loc}"))
      if is_legacy:
        if lk == "cu_metrics":
          bad = (
            [f"{mk}={mv!r}" for mk, mv in val.items() if mv != "N/A"]
            if isinstance(val, dict)
            else ([f"{val!r}"] if val != "N/A" else [])
          )
          findings.extend(("FAIL", f"legacy_cu_metric: {b} at {loc}") for b in bad)
        elif lk in contracts.cu_metric_keys and val != "N/A":
          findings.append(("FAIL", f"legacy_cu_metric: {key}={val!r} at {loc}"))
        elif (
          lk in ("estimate", "estimates") or lk.startswith("estimated_") or lk.endswith("_estimate")
        ) and val != "N/A":
          findings.append(("FAIL", f"legacy_cu_estimate: {key} at {loc}"))
        if lk in ("debug_perturbation", "inject") and val:
          findings.append(("FAIL", f"debug_perturbed_run_in_normal_numbers: {key} at {loc}"))
      walk(val, loc)

  walk(obj, prefix)
  return findings


def _classify_capture_error(exc: Exception) -> tuple[str, str]:
  verdict_raw = getattr(exc, "verdict", "FAIL")
  verdict = verdict_raw if verdict_raw in ("FAIL", "INCOMPLETE", "input_error") else "FAIL"
  text, lower = str(exc), str(exc).lower()
  if verdict == "INCOMPLETE":
    for tag in ("truncated_window", "gap_window", "missing_blob", "missing_seal", "quota_window"):
      if tag in lower:
        return verdict, text
    rules = (
      ("truncated_window", ("truncated", "trailer", "incomplete physical edge window", "no closed")),
      ("gap_window", ("non-dense", "gap", "unexpected or repeated instance")),
      ("quota_window", ("overflow", "exceeds negotiated", "quota", "cu_capture_", "capture request")),
      ("missing_seal", ("run_end", "seal")),
    )
    for tag, needles in rules:
      if any(tok in lower for tok in needles):
        return verdict, f"{tag}: {text}"
    return verdict, f"missing_blob: {text}"
  if verdict == "input_error" and "run_end" in lower and "missing_seal" not in lower:
    return verdict, f"missing_seal: {text}"
  return verdict, text


def _int_key_dict(mapping: Any) -> dict[int, Any] | None:
  if not isinstance(mapping, dict):
    return None
  out: dict[int, Any] = {}
  for key, val in mapping.items():
    idx = key if type(key) is int else int(key) if isinstance(key, str) and key.isdigit() else None
    if idx is None or idx in out:
      return None
    out[idx] = val
  return out


def _is_w6_witness(witnesses: Any) -> bool:
  return (
    isinstance(witnesses, dict)
    and isinstance(witnesses.get("case"), str)
    and isinstance(witnesses.get("trigger"), str)
    and type(witnesses.get("trigger_edge")) is int
    and isinstance(witnesses.get("tasks"), dict)
    and isinstance(witnesses.get("counts"), dict)
  )


def _sanitized_counts(counts: Any, contracts: _Contracts) -> dict[str, int]:
  if not isinstance(counts, dict):
    return {}
  banned = contracts.forbidden_claims | _RTL_CYCLE_KEYS | {"cycles"}
  return {str(k): v for k, v in counts.items() if _is_nonneg_int(v) and str(k).lower() not in banned}


def _case_fact(case: dict[str, Any]) -> dict[str, Any]:
  if case.get("kind") == "missing_policy":
    return {k: case.get(k) for k in ("kind", "verdict", "drive_rc", "posedge_count")}
  return {
    "group_cycles": case["cycles"],
    "retirements": case["retirements"],
    "edges_sha256": case["edges_sha256"],
    "output_names": sorted(case["outputs"].keys()),
  }


def _is_valid_mac_edge(entry: Any, *, require_cross_task: bool) -> bool:
  if not isinstance(entry, dict) or not _is_nonneg_int(entry.get("edge")):
    return False
  insts = entry.get("instances")
  if not isinstance(insts, list) or len(insts) < 2:
    return False
  phys, ctxs = set(), set()
  for it in insts:
    if (
      not isinstance(it, dict)
      or not _is_nonneg_int(it.get("instance"))
      or not _is_nonneg_int(it.get("ctx_slot"))
      or type(it.get("valid_lanes")) is not int
      or it["valid_lanes"] <= 0
    ):
      return False
    phys.add(it["instance"])
    ctxs.add(it["ctx_slot"])
  return len(phys) >= 2 and (not require_cross_task or len(ctxs) >= 2)


def _check_pipeline_witness(
  key: str, witnesses: dict[str, Any], contracts: _Contracts
) -> tuple[bool, list[str], dict[str, Any]]:
  pipe = witnesses.get("pipeline")
  if not isinstance(pipe, dict):
    return False, [f"{key}: missing pipeline L/M/D witness"], {}
  lm, md, lmd = pipe.get("|L∩M|"), pipe.get("|M∩D|"), pipe.get("|L∩M∩D|")
  common, indexes = pipe.get("common_edges"), pipe.get("indexes")
  if (
    not (_is_nonneg_int(lm) and _is_nonneg_int(md) and _is_nonneg_int(lmd))
    or not isinstance(common, list)
    or not all(_is_nonneg_int(e) for e in common)
    or not isinstance(indexes, list)
    or not all(
      isinstance(it, dict)
      and _is_nonneg_int(it.get("edge"))
      and _is_nonneg_int(it.get("row_index"))
      and _is_nonneg_int(it.get("line"))
      for it in indexes
    )
    or len(common) != lmd
    or len(indexes) != lmd
    or [it["edge"] for it in indexes] != common
  ):
    return False, [f"{key}: malformed or inconsistent pipeline L/M/D witness"], {}
  fact: dict[str, Any] = {"|L∩M|": lm, "|M∩D|": md, "|L∩M∩D|": lmd, "common_edge_count": lmd}
  for src, dst in (("l_edges", "l_edge_count"), ("m_edges", "m_edge_count"), ("d_edges", "d_edge_count")):
    if isinstance(pipe.get(src), list):
      fact[dst] = len(pipe[src])
  if counts := _sanitized_counts(witnesses.get("counts"), contracts):
    fact["counts"] = counts
  if lmd < 1:
    return False, [f"{key}: requires at least one triple-common L/M/D DUT edge (|L∩M∩D| == 0)"], fact
  return True, [], fact


def _check_b_witness(
  cases: dict[str, dict[str, Any]], _contracts: _Contracts
) -> tuple[bool, list[str], dict[str, Any]]:
  reasons: list[str] = []
  summary: dict[str, Any] = {}
  for key, case in cases.items():
    w = case.get("witnesses")
    if not isinstance(w, dict):
      reasons.append(f"{key}: missing N1 witnesses object")
      continue
    moves, requests, blocks = w.get("moves"), w.get("requests"), w.get("blocks")
    if not (isinstance(moves, list) and moves and all(isinstance(m, dict) for m in moves)):
      reasons.append(f"{key}: B requires non-empty N1 move witnesses")
    if not (isinstance(requests, list) and requests and all(isinstance(r, dict) for r in requests)):
      reasons.append(f"{key}: B requires non-empty N1 external request witnesses")
    if not (isinstance(blocks, list) and blocks and all(isinstance(b, dict) for b in blocks)):
      reasons.append(f"{key}: B requires non-empty N1 compute block witnesses")
      continue
    mac_count = post_count = 0
    for idx, blk in enumerate(blocks):
      has_mac = False
      if "mac_edges" in blk or "chain" in blk:
        edges = blk.get("mac_edges")
        if isinstance(edges, list) and edges and all(_is_nonneg_int(e) for e in edges):
          mac_count += len(edges)
          has_mac = True
        else:
          reasons.append(f"{key}: block {idx} missing non-empty mac_edges compute witness")
      post = blk.get("postprocessing")
      has_post = isinstance(post, list) and len(post) > 0
      post_count += len(post) if has_post else 0
      if not has_mac and not has_post:
        reasons.append(f"{key}: block {idx} missing compute (mac_edges or postprocessing) witness")
    fact: dict[str, Any] = {
      "move_count": len(moves) if isinstance(moves, list) else 0,
      "request_count": len(requests) if isinstance(requests, list) else 0,
      "block_count": len(blocks),
      "mac_edge_count": mac_count,
      "postprocessing_count": post_count,
    }
    if isinstance(ov := w.get("overlap"), dict):
      for side in ("inbound", "outbound"):
        if isinstance(ov.get(side), list):
          fact[f"overlap_{side}_count"] = len(ov[side])
    summary[key] = fact
  return not reasons, reasons, summary


def _check_n3_witness(
  cases: dict[str, dict[str, Any]], contracts: _Contracts
) -> tuple[bool, list[str], dict[str, Any]]:
  """An N=3 case owes one of two real witnesses: the three-block pipeline, or the same-Task dual
  chain with a common MAC edge. Which configuration shows the pipeline is decided per index."""
  reasons: list[str] = []
  summary: dict[str, Any] = {}
  for key, case in cases.items():
    w = case.get("witnesses")
    if not isinstance(w, dict):
      reasons.append(f"{key}: missing witnesses object")
      continue
    if w.get("pipeline") is not None:
      ok, case_reasons, fact = _check_pipeline_witness(key, w, contracts)
      reasons.extend([] if ok else case_reasons)
      if fact:
        summary[key] = fact | {"witness": "pipeline"}
      continue
    cme = w.get("common_mac_edges")
    if not (isinstance(cme, list) and all(_is_valid_mac_edge(e, require_cross_task=False) for e in cme)):
      reasons.append(f"{key}: N=3 case carries neither a pipeline nor a same-Task dual-chain witness")
      continue
    if not cme:
      reasons.append(f"{key}: same-Task dual chain shows no common MAC edge")
      continue
    fact = {"witness": "dual_chain", "common_mac_edge_count": len(cme)}
    if counts := _sanitized_counts(w.get("counts"), contracts):
      fact["counts"] = counts
    summary[key] = fact
  return not reasons, reasons, summary


def _asymmetric_routes(w: dict, owners: set[int]) -> dict[tuple[int, int], int] | None:
  """Resolve the two slot grants and the single slot grant, never a fixed partition."""
  tasks = _int_key_dict(w.get("tasks"))
  if not tasks or tasks.keys() != owners:
    return None
  routes = {}
  for ctx, task in tasks.items():
    if not isinstance(task, dict) or not isinstance(task.get("owner"), dict):
      return None
    phase = task.get("phase")
    masks = phase.get("mapping") if isinstance(phase, dict) else None
    if (
      not _is_nonneg_int(task["owner"].get("ctx_slot"))
      or task["owner"]["ctx_slot"] != ctx
      or not isinstance(masks, list)
      or len(masks) != 2
    ):
      return None
    for slot, mask in enumerate(masks):
      if not _is_nonneg_int(mask) or mask >= 8 or mask.bit_count() != int(slot < (2, 1)[ctx]):
        return None
      if mask:
        routes[ctx, slot] = mask.bit_length() - 1
  return routes if len(set(routes.values())) == len(routes) else None


def _covers_pool(rows: Any, routes: dict[tuple[int, int], int], bank_key: str | None = None) -> bool:
  """A single sampled grant or live-bank witness must cover the exact selected routes."""
  remaining = {(0, 0, 0), (0, 1, 0), (1, 0, 0)}
  if bank_key:
    remaining.add((1, 0, 1))
  if not isinstance(rows, list) or len(rows) != len(remaining):
    return False
  for row in rows:
    if not isinstance(row, dict):
      return False
    ctx, slot, p = row.get("ctx_slot"), row.get("logical_slot"), row.get("instance")
    bank = row.get(bank_key) if bank_key else 0
    if (
      not _is_nonneg_int(ctx)
      or not _is_nonneg_int(slot)
      or not _is_nonneg_int(p)
      or not _is_nonneg_int(bank)
      or (ctx, slot, bank) not in remaining
      or routes.get((ctx, slot)) != p
    ):
      return False
    remaining.remove((ctx, slot, bank))
  return True


def _selected_macs(rows: Any, edges: Any, selected: dict[int, int], *, cross: bool) -> bool:
  if (
    not isinstance(rows, list)
    or not isinstance(edges, list)
    or not all(_is_nonneg_int(e) for e in edges)
    or len(rows) != len(edges)
    or edges != sorted(set(edges))
  ):
    return False
  for row, edge in zip(rows, edges, strict=True):
    if not _is_valid_mac_edge(row, require_cross_task=cross) or row["edge"] != edge:
      return False
    participants = row["instances"]
    if len({it["instance"] for it in participants}) != len(participants) or any(
      selected.get(it["instance"]) != it["ctx_slot"] for it in participants
    ):
      return False
  return True


def _check_asymmetric_witness(
  cases: dict[str, dict[str, Any]], contracts: _Contracts
) -> tuple[bool, list[str], dict[str, Any]]:
  """AT-02 supplement. The C/D pipeline requirement is intentionally separate."""
  reasons: list[str] = []
  summary: dict[str, Any] = {}
  for key, case in cases.items():
    w = case["witnesses"]
    pool = w["asymmetric"]
    owners = {"ctx0/base": {0}, "ctx1/base": {1}, "dual/base": {0, 1}}[key]
    routes = _asymmetric_routes(w, owners)
    by_ctx = _int_key_dict(pool.get("by_context"))
    local = _int_key_dict(pool.get("by_context_witnesses"))
    if (
      not routes or not by_ctx or not local or by_ctx.keys() != owners or local.keys() != owners
      or (0 in owners and not by_ctx[0])
      or (1 in owners and by_ctx[1] != [])
      or any(
        not _selected_macs(
          local[ctx], by_ctx[ctx], {p: c for (c, _), p in routes.items() if c == ctx}, cross=False
        )
        for ctx in owners
      )
    ):
      reasons.append(f"{key}: invalid N3 grants or per-Task physical MAC intersection")
      continue
    fact = {
      "witness": "asymmetric",
      "by_context_common_mac_counts": {f"ctx{c}": len(by_ctx[c]) for c in sorted(owners)},
      "physical_instance_count": len(routes),
      "counts": _sanitized_counts(w.get("counts"), contracts),
    }
    if key == "dual/base":
      grant, live = pool.get("full_grant"), pool.get("four_live")
      if (
        not isinstance(grant, dict)
        or not _is_nonneg_int(grant.get("edge"))
        or not _covers_pool(grant.get("instances"), routes)
        or not isinstance(live, dict)
        or not _is_nonneg_int(live.get("edge"))
        or not _covers_pool(live.get("banks"), routes, "am_bank")
      ):
        reasons.append(f"{key}: N3 requires simultaneous 2+1 grants and four live AM banks")
        continue
      common, cross = w.get("common_mac_edges"), pool.get("cross_task")
      if not cross or not _selected_macs(common, cross, {p: c for (c, _), p in routes.items()}, cross=True):
        reasons.append(f"{key}: missing or misrouted cross-Task N3 MAC work")
        continue
      three = [r["edge"] for r in common if len(r["instances"]) == 3]
      if pool.get("all_three") != three:
        reasons.append(f"{key}: three-way MAC edges differ from physical participants")
        continue
      fact.update(
        full_grant_edge=grant["edge"],
        four_live_edge=live["edge"],
        live_bank_count=len(live["banks"]),
        cross_task_common_mac_edge_count=len(cross),
        three_way_edge_count=len(three),
      )
    summary[key] = fact
  return not reasons, reasons, summary


def _asymmetric_cases(cases: dict[str, dict[str, Any]]) -> bool:
  """Only these two verified interruptions may accompany the successful N3 controls."""
  cancels = {"dual/cancel0": 0, "dual/cancel1": 1}
  if cases.keys() != {"ctx0/base", "ctx1/base", "dual/base", "dual/reversed", "dual/hold", *cancels}:
    return False
  for key, case in cases.items():
    w = case.get("witnesses")
    if (
      not isinstance(w, dict)
      or w.get("instances") != 3
      or not isinstance(pool := w.get("asymmetric"), dict)
      or _is_w6_witness(w) != (key in cancels)
    ):
      return False
    if key in cancels:
      ctx = cancels[key]
      routes = _asymmetric_routes(w, {0, 1})
      if (
        w["case"] != f"cancel{ctx}"
        or w["trigger"] != "dual_mac"
        or not _is_nonneg_int(w["trigger_edge"])
        or not _is_nonneg_int(pool.get("target_ctx"))
        or pool["target_ctx"] != ctx
        or case.get("inject") != {"mode": "dual", "trigger": "dual_mac", "ctx": ctx}
        or not routes
        or not _covers_pool(pool.get("routes"), routes, "bank")
      ):
        return False
  return True


def _check_n2_witness(
  cases: dict[str, dict[str, Any]], contracts: _Contracts
) -> tuple[bool, list[str], dict[str, Any]]:
  reasons: list[str] = []
  summary: dict[str, Any] = {}
  total = 0
  for key, case in cases.items():
    w = case.get("witnesses")
    if not isinstance(w, dict) or not isinstance(cme := w.get("common_mac_edges"), list):
      reasons.append(f"{key}: missing N2 common_mac_edges witness")
      continue
    if any(not _is_valid_mac_edge(e, require_cross_task=True) for e in cme):
      reasons.append(f"{key}: common_mac_edges entry is not a real cross-Task two-instance MAC edge")
      continue
    total += len(cme)
    fact: dict[str, Any] = {"cross_task_common_mac_edge_count": len(cme)}
    if counts := _sanitized_counts(w.get("counts"), contracts):
      fact["counts"] = counts
    summary[key] = fact
  if total < 1:
    reasons.append("N2 requires at least one real cross-Task common MAC edge")
  return not reasons, reasons, summary


def _check_n4_witness(
  cases: dict[str, dict[str, Any]], contracts: _Contracts
) -> tuple[bool, list[str], dict[str, Any]]:
  reasons: list[str] = []
  summary: dict[str, Any] = {}
  has_dual = False
  for key, case in cases.items():
    w = case.get("witnesses")
    if (
      not isinstance(w, dict)
      or not isinstance(quad := w.get("quad"), dict)
      or not isinstance(cme := w.get("common_mac_edges"), list)
      or not isinstance(all_four := quad.get("all_four"), list)
    ):
      reasons.append(f"{key}: missing N4 quad or common_mac_edges witness")
      continue
    if all_four or any(
      not _is_valid_mac_edge(e, require_cross_task=False) or len(e["instances"]) >= 4 for e in cme
    ):
      reasons.append(f"{key}: N4 requires valid common_mac_edges with zero four-way edges")
    by_ctx = _int_key_dict(quad.get("by_context"))
    if not by_ctx:
      reasons.append(f"{key}: missing or malformed quad.by_context")
      continue
    for ctx, edges in by_ctx.items():
      if not (isinstance(edges, list) and edges and all(_is_nonneg_int(e) for e in edges)):
        reasons.append(f"{key}: ctx{ctx} missing non-empty same-Task common MAC edges")
    fact: dict[str, Any] = {
      "by_context_common_mac_counts": {
        f"ctx{ctx}": len(edges) for ctx, edges in sorted(by_ctx.items()) if isinstance(edges, list)
      },
      "common_mac_edge_count": len(cme),
      "four_way_edge_count": len(all_four),
    }
    if set(by_ctx) == {0, 1}:
      fg = quad.get("full_grant")
      fg_insts = fg.get("instances") if isinstance(fg, dict) else None
      fg_ok = (
        isinstance(fg, dict)
        and _is_nonneg_int(fg.get("edge"))
        and isinstance(fg_insts, list)
        and len(fg_insts) == 4
        and len(
          {it["instance"] for it in fg_insts if isinstance(it, dict) and _is_nonneg_int(it.get("instance"))}
        )
        == 4
      )
      if not cme or not fg_ok:
        reasons.append(f"{key}: dual N4 requires cross-Task common_mac_edges and four-instance full_grant")
      else:
        assert isinstance(fg, dict)
        fact["full_grant_edge"] = fg["edge"]
        if len(by_ctx[0]) >= 1 and len(by_ctx[1]) >= 1 and not all_four:
          has_dual = True
    if counts := _sanitized_counts(w.get("counts"), contracts):
      fact["counts"] = counts
    summary[key] = fact
  if not has_dual:
    reasons.append(
      "N4 requires both Tasks' common MAC edges with four-instance grant and zero four-way edges"
    )
  return not reasons, reasons, summary


def _check_terminal_witness(
  cases: dict[str, dict[str, Any]], contracts: _Contracts
) -> tuple[bool, list[str], dict[str, Any]]:
  reasons: list[str] = []
  summary: dict[str, Any] = {}
  count_keys = (
    "accepted",
    "stored",
    "sf",
    "bank_releases",
    "completed_chains",
    "failed_chains",
    "late_drops",
    "terminals",
    "fault_reports",
    "requests",
    "terminal_acks",
    "waits",
    "wait_releases",
  )
  for key, case in cases.items():
    w = case.get("witnesses")
    if not _is_w6_witness(w):
      reasons.append(f"{key}: missing W6 terminal closure witness")
      continue
    assert isinstance(w, dict)
    tasks, counts = w["tasks"], w["counts"]
    if not tasks or any(not _is_nonneg_int(counts.get(k)) for k in count_keys):
      reasons.append(f"{key}: W6 terminal witness missing tasks or closure counts")
      continue
    if (
      counts["accepted"] < 1
      or counts["stored"] != counts["accepted"]
      or counts["terminals"] != len(tasks)
      or counts["late_drops"] != 0
      or counts["sf"] < 1
      or counts["bank_releases"] != counts["sf"]
      or counts["completed_chains"] + counts["failed_chains"] != counts["sf"]
      or counts["requests"] != counts["terminal_acks"]
      or counts["waits"] != counts["wait_releases"]
    ):
      reasons.append(f"{key}: incomplete W6 durable terminal closure")
    statuses: dict[str, str] = {}
    for ctx_key, task in tasks.items():
      if not isinstance(task, dict):
        reasons.append(f"{key}: malformed task closure entry {ctx_key}")
        continue
      status, tc, clear, chains = (
        task.get("status"),
        task.get("task_completion"),
        task.get("clear"),
        task.get("chains"),
      )
      if isinstance(status, str) and status and _is_nonneg_int(tc) and _is_nonneg_int(clear) and tc < clear:
        statuses[str(ctx_key)] = status
      else:
        reasons.append(f"{key}: task {ctx_key} missing durable task_completion -> clear closure")
      if not (
        isinstance(chains, list)
        and chains
        and all(
          isinstance(ch, dict) and _is_nonneg_int(ch.get("sf")) and _is_nonneg_int(ch.get("stored"))
          for ch in chains
        )
      ):
        reasons.append(f"{key}: task {ctx_key} missing durable chain sf/stored closure")
    summary[key] = {
      "case_name": w["case"],
      "trigger": w["trigger"],
      "trigger_edge": w["trigger_edge"],
      "task_statuses": statuses,
      "counts": _sanitized_counts(counts, contracts),
    }
  return not reasons, reasons, summary


WitnessCheck = Callable[[dict[str, dict[str, Any]], _Contracts], tuple[bool, list[str], dict[str, Any]]]


@dataclass(frozen=True)
class ConfigSpec:
  instances: int | None
  target: str | None
  forbidden_target: str | None
  is_terminal: bool
  check_witness: WitnessCheck
  #: The three-block pipeline must appear in at least one passing row of the configuration.
  needs_pipeline: bool = False


CONFIG_SPECS: dict[str, ConfigSpec] = {
  "B": ConfigSpec(1, None, "cu_c2_n3_rvv", False, _check_b_witness),
  "N2": ConfigSpec(2, None, "cu_c2_n3_rvv", False, _check_n2_witness),
  "N3": ConfigSpec(3, "cu_c2_n3", None, False, _check_asymmetric_witness),
  "C": ConfigSpec(3, None, "cu_c2_n3_rvv", False, _check_n3_witness, needs_pipeline=True),
  "D": ConfigSpec(3, "cu_c2_n3_rvv", None, False, _check_n3_witness, needs_pipeline=True),
  "N4": ConfigSpec(4, None, "cu_c2_n3_rvv", False, _check_n4_witness),
  "terminal": ConfigSpec(None, None, None, True, _check_terminal_witness),
}
CU_CONFIGURATIONS = frozenset(CONFIG_SPECS)
VALID_CONFIGURATIONS = CU_CONFIGURATIONS | LEGACY_CONFIGURATIONS


def _check_config_match(
  cfg: str, target: str, instances: int, observed: dict[str, dict[str, Any]]
) -> str | None:
  spec = CONFIG_SPECS[cfg]
  all_w6 = all(_is_w6_witness(c.get("witnesses")) for c in observed.values())
  if cfg == "N3":
    if not _asymmetric_cases(observed):
      return "N3 requires the complete asymmetric 2+1 plan with both owner-targeted W6 cancellations"
  elif any(isinstance(w := c.get("witnesses"), dict) and "asymmetric" in w for c in observed.values()):
    return "asymmetric evidence is exclusive to configuration N3"
  elif any(_is_w6_witness(c.get("witnesses")) for c in observed.values()) != all_w6:
    return "mixed W6 terminal and normal cases in one run"
  if spec.is_terminal != all_w6:
    return (
      "configuration terminal requires W6 terminal cases"
      if spec.is_terminal
      else f"configuration {cfg} cannot be satisfied by W6 terminal cases"
    )
  if spec.instances is not None and instances != spec.instances:
    return (
      f"configuration {cfg} requires instances={spec.instances}, "
      f"got target={target!r}, instances={instances}"
    )
  if spec.target is not None and target != spec.target:
    return f"configuration {cfg} requires target={spec.target!r}, got target={target!r}"
  if spec.forbidden_target is not None and target == spec.forbidden_target:
    return f"configuration {cfg} cannot use target={target!r}"
  return None


def _resolve_row_refs(
  index_dir: Path, row: dict[str, Any], extra_refs: tuple[str, ...], fail_row: list[str]
) -> tuple[Path, Path, dict[str, Path]] | tuple[None, None, tuple[str, list[str]]]:
  _ensure_root_on_path()
  from hardware.coral_nexus.verification import g2_native_gate as g2

  for name in ("run", *extra_refs):
    if err := _validate_ref_shape(row[name], name):
      return None, None, ("input_error", [err])
  run_dir = (index_dir / row["run"]["path"]).resolve()
  seal_ref = {"path": str(Path(row["run"]["path"]) / "run_end.json"), "sha256": row["run"]["sha256"]}
  try:
    seal_path = g2.resolve_ref(index_dir, seal_ref)
  except g2.Missing:
    return (
      None,
      None,
      (
        ("FAIL", fail_row)
        if fail_row
        else ("INCOMPLETE", [f"missing_seal: missing run_end.json under {row['run']['path']}"])
      ),
    )
  except g2.Rejected as exc:
    return None, None, ("input_error", [f"missing_seal: {exc}"])
  resolved: dict[str, Path] = {}
  for name in extra_refs:
    try:
      resolved[name] = g2.resolve_ref(index_dir, row[name])
    except g2.Missing as exc:
      return None, None, ("FAIL", fail_row) if fail_row else ("INCOMPLETE", [f"missing_blob: {exc}"])
    except g2.Rejected as exc:
      return None, None, ("input_error", [f"{name} reference error: {exc}"])
  return run_dir, seal_path, resolved


def _sealed_report_violations(
  run_dir: Path, seal_path: Path, contracts: _Contracts
) -> list[tuple[str, str]]:
  _ensure_root_on_path()
  from hardware.coral_nexus.verification import g2_native_gate as g2

  report_path = run_dir / "report.json"
  if not report_path.is_file():
    return []
  try:
    seal = _read_json_strict(seal_path)
    if g2.digest(report_path) != seal.get("report_sha256"):
      return []
    report = _read_json_strict(report_path)
  except (OSError, ValueError):
    return []
  return _scan_policy_violations(report, contracts=contracts, is_legacy=False, prefix="report")


def _eval_legacy_row(
  row_id: str,
  cfg: str,
  row: dict[str, Any],
  index_dir: Path,
  contracts: _Contracts,
  row_violations: list[tuple[str, str]],
  oracle_cache: dict[Any, Any],
) -> dict[str, Any]:
  _ensure_root_on_path()
  from hardware.coral_nexus.verification import g2_native_gate as g2
  from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
  from hardware.coral_nexus.verification.checkers.cu_legacy_vme_check import verify_legacy_vme_run

  report_sha: str | None = None
  manifest_sha: str | None = None

  def done(verdict: str, reasons: list[str], **kw: Any) -> dict[str, Any]:
    return _row_result(
      row_id,
      cfg,
      "legacy_run",
      verdict,
      reasons,
      report_sha256=report_sha,
      manifest_sha256=manifest_sha,
      **kw,
    )

  if cfg not in LEGACY_CONFIGURATIONS:
    return done("input_error", [f"legacy_run requires configuration A, got {cfg!r}"])
  fail_row = [r for v, r in row_violations if v == "FAIL"]
  run_dir, seal_path, refs = _resolve_row_refs(index_dir, row, ("scenario",), fail_row)
  if run_dir is None or seal_path is None:
    assert isinstance(refs, tuple)
    return done(refs[0], refs[1])
  assert isinstance(refs, dict)

  scenario_sha = g2.digest(refs["scenario"])
  manifest_path, report_path = run_dir / "manifest.json", run_dir / "report.json"
  manifest_sha = g2.digest(manifest_path) if manifest_path.is_file() else None
  report_sha = g2.digest(report_path) if report_path.is_file() else None
  try:
    seal = _read_json_strict(seal_path)
    manifest, report = g2.sealed(manifest_path, expected_schema=g2.CASE_SEAL)
  except g2.Missing as exc:
    return done("FAIL", fail_row) if fail_row else done("INCOMPLETE", [f"missing_blob: {exc}"])
  except g2.Rejected as exc:
    msg = str(exc)
    is_fail = "mixed or incomplete attempt" in msg or "run verdict FAIL" in msg
    return done("FAIL" if is_fail else "input_error", [msg if is_fail else f"missing_seal: {msg}"])
  except (KeyError, TypeError, ValueError, OSError) as exc:
    return done("input_error", [f"missing_seal: invalid legacy seal or artifacts: {exc}"])

  manifest_scen: Any = manifest.get("scenario_sha256")
  if manifest_scen is None and isinstance(manifest.get("scenario"), dict):
    manifest_scen = manifest["scenario"].get("sha256")
  if manifest_scen != scenario_sha:
    return done("input_error", ["spliced run: scenario digest disagrees with legacy manifest"])

  violations = (
    list(row_violations)
    + _scan_policy_violations(report, contracts=contracts, is_legacy=True, prefix="report")
    + _scan_policy_violations(manifest, contracts=contracts, is_legacy=True, prefix="manifest")
  )
  facts: dict[str, Any] = {
    "seal_schema": seal["schema"],
    "cu_metrics": dict.fromkeys(contracts.cu_metrics, "N/A"),
  }
  if _is_nonneg_int(report.get("cycles")):
    facts["group_cycles"] = report["cycles"]
  fail_policy = [r for v, r in violations if v == "FAIL"]
  if fail_policy:
    return done("FAIL", fail_policy, facts=facts)

  try:
    verify_legacy_vme_run(
      run_dir, refs["scenario"], scenario_sha, manifest, report, cache=oracle_cache
    )
  except CaptureError as exc:
    verdict = exc.verdict if exc.verdict in ("input_error", "FAIL", "INCOMPLETE") else "FAIL"
    reasons = [str(exc)]
    if verdict == "INCOMPLETE" and violations:
      reasons.extend(r for _, r in violations)
    return done(verdict, reasons, facts=facts)

  if violations:
    return done("INCOMPLETE", [r for _, r in violations], facts=facts)
  return done("PASS", [], facts=facts)


def _eval_cu_row(
  row_id: str,
  cfg: str,
  row: dict[str, Any],
  index_dir: Path,
  contracts: _Contracts,
  row_violations: list[tuple[str, str]],
) -> dict[str, Any]:
  _ensure_root_on_path()
  from hardware.coral_nexus.verification import g2_native_gate as g2
  from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError

  report_sha: str | None = None
  manifest_sha: str | None = None

  def done(verdict: str, reasons: list[str], **kw: Any) -> dict[str, Any]:
    return _row_result(
      row_id, cfg, "cu_run", verdict, reasons, report_sha256=report_sha, manifest_sha256=manifest_sha, **kw
    )

  if cfg not in CU_CONFIGURATIONS:
    return done("input_error", [f"cu_run does not accept configuration {cfg!r}"])
  fail_row = [r for v, r in row_violations if v == "FAIL"]
  run_dir, seal_path, refs = _resolve_row_refs(index_dir, row, ("scenario", "library"), fail_row)
  if run_dir is None or seal_path is None:
    assert isinstance(refs, tuple)
    return done(refs[0], refs[1])
  assert isinstance(refs, dict)

  manifest_path, report_path = run_dir / "manifest.json", run_dir / "report.json"
  manifest_sha = g2.digest(manifest_path) if manifest_path.is_file() else None
  report_sha = g2.digest(report_path) if report_path.is_file() else None
  sealed_policy = _sealed_report_violations(run_dir, seal_path, contracts)
  pre_fail = [*fail_row, *(r for v, r in sealed_policy if v == "FAIL")]

  try:
    regrade = regrade_plan(refs["scenario"], run_dir, library=refs["library"])
    if cfg == "N3":
      from hardware.coral_nexus.verification.checkers.cu_regrade import ASYMMETRIC_SCHEMA, _read_scenario

      if _read_scenario(refs["scenario"]).get("schema") != ASYMMETRIC_SCHEMA:
        return done("input_error", ["N3 requires the registered asymmetric oneTile plan"])
  except CaptureError as exc:
    verdict, reason = _classify_capture_error(exc)
    if verdict == "INCOMPLETE" and pre_fail:
      return done("FAIL", pre_fail)
    if verdict == "FAIL" and pre_fail:
      return done("FAIL", [*pre_fail, reason])
    return done(verdict, [reason])

  if not isinstance(regrade, dict) or regrade.get("schema") != REGRADE_SCHEMA:
    return done("FAIL", ["regrade_plan returned wrong schema"])
  if (rv := regrade.get("verdict")) != "PASS":
    mapped = rv if rv in ("FAIL", "INCOMPLETE", "input_error") else "FAIL"
    if mapped == "INCOMPLETE" and pre_fail:
      return done("FAIL", pre_fail)
    return done(mapped, [f"regrade verdict: {rv!r}"])

  report_sha, manifest_sha = regrade.get("report_sha256"), regrade.get("manifest_sha256")
  target, instances, cases = regrade.get("target"), regrade.get("instances"), regrade.get("cases")
  if not (
    isinstance(target, str)
    and target
    and type(instances) is int
    and 1 <= instances <= 4
    and isinstance(cases, dict)
    and cases
    and all(isinstance(c, dict) for c in cases.values())
  ):
    return done("FAIL", ["regrade_plan returned malformed target, instances or cases"])

  observed = cases if cfg == "N3" else {
    k: v for k, v in cases.items() if not (isinstance(v, dict) and v.get("kind") == "missing_policy")
  }
  if not observed:
    return done("INCOMPLETE", ["missing_blob: run contains no observed CU cases"])
  if label_error := _check_config_match(cfg, target, instances, observed):
    return done("input_error", [label_error])

  policy = (
    list(row_violations)
    + sealed_policy
    + _scan_policy_violations(regrade, contracts=contracts, is_legacy=False, prefix="regrade")
  )
  if policy:
    verdict = "FAIL" if any(v == "FAIL" for v, _ in policy) else "INCOMPLETE"
    return done(verdict, [r for _, r in policy], facts={"target": target, "instances": instances})

  spec = CONFIG_SPECS[cfg]
  baseline: dict[str, dict[str, Any]] = {}
  perturbed: dict[str, dict[str, Any]] = {}
  pert_reasons: list[str] = []
  for key, case in cases.items():
    if isinstance(case, dict) and case.get("kind") == "missing_policy":
      perturbed[key] = case
      continue
    variant = key.split("/", 1)[1] if "/" in key else ""
    if spec.is_terminal:
      baseline[key] = case
    elif variant == "base":
      if case.get("inject"):
        pert_reasons.append(f"debug_perturbed_run_in_normal_numbers: baseline case {key} carries stimulus")
      baseline[key] = case
    else:
      perturbed[key] = case
  if not spec.is_terminal and not baseline:
    pert_reasons.append("debug_perturbed_run_in_normal_numbers: run has no unperturbed baseline case")
  if pert_reasons:
    return done("FAIL", pert_reasons, facts={"target": target, "instances": instances})

  # E0 and E1 are established by regrade_plan returning PASS.
  e2_ok, e2_reasons, witness_summary = spec.check_witness(baseline, contracts)
  facts: dict[str, Any] = {
    "target": target,
    "instances": instances,
    "baseline_cases": {k: _case_fact(v) for k, v in sorted(baseline.items())},
    "perturbed_cases": {k: _case_fact(v) for k, v in sorted(perturbed.items())},
    "witnesses": witness_summary,
  }
  return done("PASS" if e2_ok else "FAIL", e2_reasons, e0=True, e1=True, e2=e2_ok, facts=facts)


def evaluate(index_path: Path) -> dict[str, Any]:
  """Dispatch by the index version before interpreting any version-specific field."""
  legacy_cache: dict[Any, Any] = {}
  rows_out: list[dict[str, Any]] = []
  errors: list[str] = []
  index_input_error = False

  def finish(verdict: str, missing: list[str]) -> dict[str, Any]:
    return {
      "schema": OUTPUT_SCHEMA,
      "verdict": verdict,
      "rows": rows_out,
      "missing": missing,
      "e3": E3_STATUS,
      "e3_reason": E3_REASON,
      "errors": errors,
    }

  if not index_path.is_file():
    errors.append(f"missing_blob: index file not found: {index_path}")
    return finish("INCOMPLETE", [])
  try:
    index = _read_json_strict(index_path)
  except (OSError, ValueError, RecursionError) as exc:
    errors.append(f"invalid index JSON: {exc}")
    return finish("input_error", [])

  if index.get("schema") == MEASUREMENT_INDEX_SCHEMA:
    _ensure_root_on_path()
    from hardware.coral_nexus.verification.checkers.cu_gate_v2 import evaluate_measurement

    return evaluate_measurement(index_path, index)

  contracts = _contracts()
  if unknown_top := sorted(set(index) - INDEX_KEYS):
    index_input_error = True
    errors.append(f"unknown index key(s): {unknown_top}")
  if missing_top := sorted(INDEX_KEYS - set(index)):
    index_input_error = True
    errors.append(f"missing index key(s): {missing_top}")
  if index.get("schema") != INDEX_SCHEMA:
    index_input_error = True
    errors.append(f"wrong index schema: {index.get('schema')!r}")

  req_raw = index.get("required")
  required: list[str] = []
  if (
    not isinstance(req_raw, list)
    or any(not isinstance(c, str) or c not in VALID_CONFIGURATIONS for c in req_raw)
    or len(set(req_raw)) != len(req_raw)
  ):
    index_input_error = True
    errors.append("invalid required configuration list")
  else:
    required = list(req_raw)

  raw_rows = index.get("rows")
  if not isinstance(raw_rows, list):
    index_input_error = True
    errors.append("index rows must be a list")
    raw_rows = []

  index_dir = index_path.resolve().parent
  seen_ids: set[str] = set()
  present_configs: set[str] = set()

  for idx, raw_row in enumerate(raw_rows):
    if not isinstance(raw_row, dict):
      index_input_error = True
      msg = f"row[{idx}] must be an object"
      errors.append(msg)
      rows_out.append(_row_result(f"row[{idx}]", "", "", "input_error", [msg]))
      continue

    row_id_raw, cfg_raw, kind_raw = raw_row.get("id"), raw_row.get("configuration"), raw_row.get("kind")
    row_id = row_id_raw if isinstance(row_id_raw, str) and row_id_raw else f"row[{idx}]"
    cfg = cfg_raw if isinstance(cfg_raw, str) else ""
    kind = kind_raw if isinstance(kind_raw, str) else ""

    row_errors: list[str] = []
    row_policy: list[tuple[str, str]] = []
    if not isinstance(row_id_raw, str) or not row_id_raw:
      row_errors.append("row id must be a non-empty string")
    elif row_id_raw in seen_ids:
      row_errors.append(f"duplicate row id: {row_id_raw}")
    else:
      seen_ids.add(row_id_raw)

    if cfg not in VALID_CONFIGURATIONS:
      row_errors.append(f"unknown configuration: {cfg_raw!r}")
    else:
      present_configs.add(cfg)

    if kind not in VALID_KINDS:
      row_errors.append(f"unknown row kind: {kind_raw!r}")
    else:
      expected_keys = CU_ROW_KEYS if kind == "cu_run" else LEGACY_ROW_KEYS
      unknown_keys = set(raw_row) - expected_keys
      if kind == "legacy_run" and "library" in unknown_keys:
        row_errors.append("library is forbidden for legacy_run")
        unknown_keys.remove("library")
      ordinary_unknown: list[str] = []
      for extra in sorted(unknown_keys):
        hits = _scan_policy_violations(
          {extra: raw_row[extra]}, contracts=contracts, is_legacy=(kind == "legacy_run"), prefix="row"
        )
        (row_policy.extend(hits) if hits else ordinary_unknown.append(extra))
      if ordinary_unknown:
        row_errors.append(f"unknown row key(s): {ordinary_unknown}")
      if missing_row_keys := sorted(expected_keys - set(raw_row)):
        row_errors.append(f"missing row key(s): {missing_row_keys}")

    if row_errors:
      result = _row_result(row_id, cfg, kind, "input_error", row_errors)
    elif kind == "legacy_run":
      result = _eval_legacy_row(row_id, cfg, raw_row, index_dir, contracts, row_policy, legacy_cache)
    else:
      result = _eval_cu_row(row_id, cfg, raw_row, index_dir, contracts, row_policy)

    rows_out.append(result)
    if result["verdict"] in ("input_error", "FAIL"):
      errors.extend(f"{row_id}: {reason}" for reason in result["reasons"])

  missing = [cfg for cfg in required if cfg not in present_configs]
  # The three-block pipeline is owed by a configuration, not by every one of its rows: a
  # same-Task dual chain is a valid N=3 row, but C and D must show the pipeline somewhere.
  for cfg, spec in CONFIG_SPECS.items():
    if not spec.needs_pipeline or cfg not in present_configs:
      continue
    shown = any(
      fact.get("common_edge_count", 0) >= 1
      for row in rows_out
      if row["configuration"] == cfg and row["verdict"] == "PASS"
      for fact in row["facts"].get("witnesses", {}).values()
    )
    if not shown:
      errors.append(f"{cfg}: no passing row shows the three-block L/M/D pipeline")
  if index_input_error or any(r["verdict"] == "input_error" for r in rows_out):
    overall = "input_error"
  elif any(r["verdict"] == "FAIL" for r in rows_out):
    overall = "FAIL"
  elif any(r["verdict"] == "INCOMPLETE" for r in rows_out) or missing or errors:
    overall = "INCOMPLETE"
  else:
    overall = "PASS"
  return finish(overall, missing)


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--index", required=True, type=Path, help="cn_cu_gates_inputs/v1 or v2 JSON index")
  parser.add_argument("--out", type=Path, help="Optional path for the corresponding JSON gate report")
  args = parser.parse_args(argv)
  result = evaluate(args.index)
  rendered = json.dumps(result, indent=2, sort_keys=True) + "\n"
  if args.out is not None:
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(rendered, encoding="utf-8")
  print(rendered, end="")
  return EXIT_CODES[result["verdict"]]


if __name__ == "__main__":
  sys.exit(main())
