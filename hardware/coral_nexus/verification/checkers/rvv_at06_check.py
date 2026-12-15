"""AT-06 (CU-07): offline evidence grader for pure-RVV and fused VME+RVV oneTile runs.

Validates paired normal/passive RTL observation windows on authorized original RVV
(`NUM_FALU=2`, `VLEN=128`, `rvv_service_variant == "original"`):
  - Pure RVV (`cs1_c2`): paired normal/passive non-interference, `cn_probe_rvv_service/v1`
    full-trace conservation & dual-FALU parallel issue (`q == 0b11 > 0` on stream cases),
    `cn_probe_issue/v1` per-owner committed Frame-store byte-enable guard (including masked
    `v0.t` and `vl < VLMAX` tail lanes), exact C047/C049 oracle bytes & RVV `fflags`,
    anti-masquerade distinct dual-Context inputs/outputs/flags, and exact active-lane
    effective elements/edge (facts-only, `threshold_evaluated: false`).
  - Fused VME+RVV (`cu_c2_n2`): paired `cn_cu_edges/v1` + `cn_probe_rvv_service/v1`
    non-interference, full physical VME + W6 closure & independent C047 raw FP32 D-word /
    TK2-flag / post-ReLU Y verification (supporting full K=32 and short K=16 C0 prefixes),
    exact same-DUT-edge `FALU_vfmax(C0) ∩ VME_MAC(C1) != empty` witness, and independent
    witness that `ctx1` normal RVV executes inside `ctx0`'s 64-edge `drain_hold` window.

Never invents performance thresholds, never evaluates E3, and never treats design
declarations or D-variant labels as measured evidence.
"""

from __future__ import annotations

import hashlib
import struct
from collections import Counter
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from hardware.coral_nexus.verification.checkers.cu_closure import check_success
from hardware.coral_nexus.verification.checkers.cu_edges_check import (
  CaptureError,
  Counts,
  events,
  fail,
  read_pair,
  uint,
)
from hardware.coral_nexus.verification.checkers.cu_execution_check import _bind, _missing, _pair_requests
from hardware.coral_nexus.verification.checkers.cu_multi_check import (
  _chain_report,
  _drain_digest,
  _held_edges,
  _physical,
  _window,
)
from hardware.coral_nexus.verification.checkers.cu_multi_program import (
  Phase,
  bind_phase,
  replay_instructions,
)
from hardware.coral_nexus.verification.checkers.cu_n1_check import _check_services
from hardware.coral_nexus.verification.checkers.cu_pipeline_check import _LINE, _SIDE, _reference
from hardware.coral_nexus.verification.checkers.rvv_service_check import (
  attribute as attribute_rvv_service,
  read_service,
)
from hardware.coral_nexus.verification.contracts import cu_perf_observation_v1 as obs_contract
from pipeline_validator.cosim import rvv_store_guard as store_guard
from pipeline_validator.cosim.abi import CN_RETIRE_WORD_NAMES
from pipeline_validator.package import PackageError, parse_strict
from pipeline_validator.package.instruction_coverage import decode_form

PURE_IDENTITY_SCHEMA = "cn_at06_pure_identity/v1"
FALU_UOP_SCHEMA = "cn_probe_rvv_falu_uop/v1"
AUTHORIZED_RVV_VARIANT = "original"

# Exact rvv_backend_falu.sv uop_type[3:0] bit encoding:
#   {uop_tbl, uop_cvt, uop_cmp, uop_addmul}
FALU_FMA = 0x1  # vfadd.vv / vfmul.vv / vfmadd
FALU_CMP = 0x2  # vfmax.vv / vfmin.vv / compare
FALU_CVT = 0x4  # vfncvtbf16.f.f.w / convert
FALU_TBL = 0x8  # table / classify

# Retired RVV instruction form -> exact FALU uop_type bit.
FALU_FORM_TYPE: dict[str, int] = {
  "vfadd.vv": FALU_FMA,
  "vfmul.vv": FALU_FMA,
  "vfmax.vv": FALU_CMP,
  "vfncvtbf16.f.f.w": FALU_CVT,
  "vfncvtbf16.f.f.w.masked": FALU_CVT,
}

_UOP_HEADER_KEYS = frozenset(("schema", "tile", "rs_lanes", "vlenb"))
_UOP_ROW_KEYS = frozenset(
  (
    "edge",
    "event",
    "unit",
    "ctx_slot",
    "ctx_generation",
    "op_seq",
    "rob_entry",
    "uop_idx",
    "last_uop",
    "uop_type",
    "active_byte_mask",
    "sew",
  )
)
_UOP_TRAILER_KEYS = frozenset(("event", "records", "first_edge", "last_edge", "complete"))
_RETIRE_ROW_KEYS = frozenset(("tile", "lane", "edge_ordinal", "words"))
_RETIRE_LINE_LIMIT = 4096
_OBSERVATION_WINDOW_NOTE = (
  "cosim DUT observation window [first_edge..posedge_count]; not L2-visible end-to-end latency"
)


def _sha(path: Path) -> str:
  with path.open("rb") as stream:
    return hashlib.file_digest(stream, "sha256").hexdigest()


def _load_json_strict(path: Path) -> dict[str, Any]:
  try:
    obj = parse_strict(path.read_text(encoding="utf-8"))
  except (OSError, ValueError, PackageError) as exc:
    raise CaptureError("INCOMPLETE", f"missing or malformed JSON {path.name}: {exc}") from exc
  if not isinstance(obj, dict):
    raise CaptureError("INCOMPLETE", f"expected JSON object in {path.name}")
  return obj


def _enforce_governance(
  *, rvv_service_variant: str, threshold_evaluated: bool, design_only: bool, variant_keyed: bool = False
) -> None:
  """Fail closed on unauthorized D-variant claims, design-as-measured, or invented thresholds."""
  obs_contract.check_contract_has_no_threshold()
  if rvv_service_variant != AUTHORIZED_RVV_VARIANT:
    fail(
      f"unauthorized rvv_service_variant={rvv_service_variant!r}; "
      f"only {AUTHORIZED_RVV_VARIANT!r} is authorized for AT-06"
    )
  if design_only or variant_keyed:
    fail("CU_DESIGN_AS_MEASURED: design declarations or variant keys are not measured evidence")
  if threshold_evaluated:
    fail("CU_THRESHOLD_INVENTED: AT-06 performance thresholds are not approved (facts-only)")


def _issued_falu_types(row: dict[str, Any], rs_lanes: int) -> list[int]:
  """Return the exact `t[lane]` type nibbles of RS lanes popped & issued on this DUT edge."""
  p: int = row["p"]
  t: list[int] = row["t"]
  return [t[lane] for lane in range(rs_lanes) if (p >> lane) & 1]


def _falu_active_elements_for_case(case: Any) -> int:
  """Exact active-lane FALU element count from declared equation & logical active `n`."""
  family = str(case.family)
  n = int(case.n)
  if family in ("add", "relu", "pow"):
    # Active lanes for the binary/unary FP32 op + active lanes for RNE narrow to BF16.
    return 2 * n
  if family == "packing":
    # Two rows of `n` active masked elements narrowed via vfncvtbf16.f.f.w.masked.
    return 2 * n
  fail(f"unsupported pure RVV family for AT-06 active-element accounting: {family!r}")


def _read_falu_uop_stream(
  path: Path, *, expected_rs_lanes: int, expected_last_edge: int
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
  """Strictly read and validate cn_probe_rvv_falu_uop/v1 bound to [1..expected_last_edge]."""
  try:
    raw_lines = path.read_bytes().splitlines()
  except OSError as exc:
    raise CaptureError("INCOMPLETE", f"cannot read rvv_falu_uop.jsonl: {exc}") from exc
  if not raw_lines:
    raise CaptureError("INCOMPLETE", "empty rvv_falu_uop.jsonl: missing header")
  try:
    header = parse_strict(raw_lines[0].decode("utf-8"))
  except (ValueError, PackageError) as exc:
    raise CaptureError("INCOMPLETE", f"malformed rvv_falu_uop header: {exc}") from exc
  if (
    not isinstance(header, dict)
    or set(header) != _UOP_HEADER_KEYS
    or header["schema"] != FALU_UOP_SCHEMA
    or uint(header, "tile", 16) != 0
    or uint(header, "rs_lanes", 5) != expected_rs_lanes
    or uint(header, "vlenb", 8) not in (16, 32, 64)
  ):
    raise CaptureError("INCOMPLETE", "invalid rvv_falu_uop.jsonl header")

  rows: list[dict[str, Any]] = []
  trailer: dict[str, Any] | None = None
  prev_edge = 0
  for raw in raw_lines[1:]:
    if trailer is not None:
      raise CaptureError("INCOMPLETE", "rvv_falu_uop.jsonl has record after trailer")
    try:
      obj = parse_strict(raw.decode("utf-8"))
    except (ValueError, PackageError) as exc:
      raise CaptureError("INCOMPLETE", f"malformed rvv_falu_uop record: {exc}") from exc
    if not isinstance(obj, dict):
      raise CaptureError("INCOMPLETE", "rvv_falu_uop record is not an object")
    if obj.get("event") == "end":
      if set(obj) != _UOP_TRAILER_KEYS or obj.get("complete") is not True:
        raise CaptureError("INCOMPLETE", "invalid rvv_falu_uop.jsonl trailer")
      if uint(obj, "records", 32) != len(rows):
        raise CaptureError("INCOMPLETE", "rvv_falu_uop.jsonl trailer records count mismatch")
      if uint(obj, "first_edge", 32) != 1 or uint(obj, "last_edge", 32) != expected_last_edge:
        raise CaptureError(
          "INCOMPLETE",
          f"rvv_falu_uop.jsonl edge span [{obj.get('first_edge')}..{obj.get('last_edge')}] "
          f"!= DUT [1..{expected_last_edge}]",
        )
      trailer = obj
      continue
    if set(obj) != _UOP_ROW_KEYS:
      raise CaptureError("INCOMPLETE", f"invalid rvv_falu_uop row keys: {sorted(obj)}")
    ev = obj["event"]
    if ev not in ("issue", "return"):
      raise CaptureError("INCOMPLETE", f"unexpected rvv_falu_uop event: {ev!r}")
    edge = uint(obj, "edge", 32)
    if edge < 1 or edge > expected_last_edge or edge < prev_edge:
      raise CaptureError("INCOMPLETE", f"rvv_falu_uop edge {edge} out of order or outside DUT window")
    prev_edge = edge
    unit = uint(obj, "unit", 5)
    if unit >= expected_rs_lanes:
      raise CaptureError("INCOMPLETE", f"rvv_falu_uop unit {unit} >= rs_lanes {expected_rs_lanes}")
    uint(obj, "ctx_slot", 4)
    uint(obj, "ctx_generation", 16)
    uint(obj, "op_seq", 32)
    uint(obj, "rob_entry", 8)
    uint(obj, "uop_idx", 8)
    uint(obj, "last_uop", 1)
    utype = uint(obj, "uop_type", 4)
    if utype not in (FALU_FMA, FALU_CMP, FALU_CVT, FALU_TBL):
      raise CaptureError("INCOMPLETE", f"invalid rvv_falu_uop uop_type {utype:#x} at edge {edge}")
    uint(obj, "active_byte_mask", 16)
    sew = uint(obj, "sew", 3)
    if sew > 2:
      raise CaptureError("INCOMPLETE", f"unsupported rvv_falu_uop sew={sew} at edge {edge}")
    rows.append(obj)
  if trailer is None:
    raise CaptureError("INCOMPLETE", "rvv_falu_uop.jsonl missing trailer")
  return header, rows


def _bind_service_uops_to_retirements(
  svc_rows: list[dict[str, Any]],
  svc_header: dict[str, Any],
  svc_attr: dict[str, Any],
  uop_rows: list[dict[str, Any]],
  retire_raw: list[tuple[int, dict[str, int]]],
  *,
  admitted: set[tuple[int, int]],
  first_edge: int,
  last_edge: int,
) -> dict[str, Any]:
  """Bind rvv_service.jsonl (1..last_edge) <-> rvv_falu_uop.jsonl <-> retirements.jsonl 1-to-1.

  Enforces R1 (per-uop owner/op_seq/uop_idx/active-lane identity) and R2 (exact DUT window
  coverage and 1-to-1 instruction/uop consistency across all three streams).
  """
  rs_lanes: int = svc_header["rs_lanes"]
  if not svc_rows or svc_rows[0]["edge"] != 1 or svc_rows[-1]["edge"] != last_edge:
    got_span = f"[{svc_rows[0]['edge']}..{svc_rows[-1]['edge']}]" if svc_rows else "empty"
    raise CaptureError(
      "INCOMPLETE", f"rvv_service.jsonl edge span {got_span} does not cover DUT [1..{last_edge}]"
    )
  if svc_attr["first_edge"] < first_edge or svc_attr["last_edge"] > last_edge:
    fail(
      f"rvv_service attribution window [{svc_attr['first_edge']}..{svc_attr['last_edge']}] "
      f"outside DUT [{first_edge}..{last_edge}]"
    )
  last_grant = svc_attr["return"]["last_grant_edge"]
  if last_grant is not None and last_grant > last_edge:
    fail(f"rvv_service last_grant_edge {last_grant} exceeds DUT posedge_count {last_edge}")

  # Index rvv_falu_uop.jsonl by (edge, unit) for issue and return separately.
  issues_by_eu: dict[tuple[int, int], dict[str, Any]] = {}
  returns_by_eu: dict[tuple[int, int], dict[str, Any]] = {}
  for row in uop_rows:
    eu = (row["edge"], row["unit"])
    target = issues_by_eu if row["event"] == "issue" else returns_by_eu
    if eu in target:
      fail(f"duplicate rvv_falu_uop {row['event']} at edge {row['edge']} unit {row['unit']}")
    target[eu] = row

  # 1-to-1 check against rvv_service.jsonl q (issue) and u (return handshake) on EVERY edge.
  for srow in svc_rows:
    edge: int = srow["edge"]
    q: int = srow["q"]
    u: int = srow["u"]
    popped_types = _issued_falu_types(srow, rs_lanes)
    issued_uop_types: list[int] = []
    for unit in range(rs_lanes):
      eu = (edge, unit)
      if (q >> unit) & 1:
        if eu not in issues_by_eu:
          fail(f"rvv_service issue q on unit {unit} at edge {edge} missing from rvv_falu_uop.jsonl")
        issued_uop_types.append(issues_by_eu[eu]["uop_type"])
      elif eu in issues_by_eu:
        fail(f"orphan rvv_falu_uop issue on unit {unit} at edge {edge} without rvv_service q")
      if ((u >> (2 * unit)) & 3) == 3:
        if eu not in returns_by_eu:
          fail(f"rvv_service return u on unit {unit} at edge {edge} missing from rvv_falu_uop.jsonl")
      elif eu in returns_by_eu:
        fail(f"orphan rvv_falu_uop return on unit {unit} at edge {edge} without rvv_service u transfer")
    if Counter(issued_uop_types) != Counter(popped_types):
      fail(
        f"rvv_falu_uop issue types {sorted(issued_uop_types)} != rvv_service popped types "
        f"{sorted(popped_types)} at edge {edge}"
      )

  # Pair every issue 1-to-1 with its return on
  # (ctx_slot, ctx_generation, op_seq, rob_entry, uop_idx, uop_type).
  issue_by_key: dict[tuple[int, int, int, int, int, int], dict[str, Any]] = {}
  for row in issues_by_eu.values():
    key = (
      row["ctx_slot"],
      row["ctx_generation"],
      row["op_seq"],
      row["rob_entry"],
      row["uop_idx"],
      row["uop_type"],
    )
    if key in issue_by_key:
      fail(f"duplicate FALU issue uop identity {key}")
    issue_by_key[key] = row

  paired_uops: list[dict[str, Any]] = []
  matched_issue_keys: set[tuple[int, int, int, int, int, int]] = set()
  for ret in returns_by_eu.values():
    key = (
      ret["ctx_slot"],
      ret["ctx_generation"],
      ret["op_seq"],
      ret["rob_entry"],
      ret["uop_idx"],
      ret["uop_type"],
    )
    iss = issue_by_key.get(key)
    if iss is None or key in matched_issue_keys:
      fail(f"unmatched or duplicate FALU return uop identity {key} at edge {ret['edge']}")
    if (
      iss["unit"] != ret["unit"]
      or iss["last_uop"] != ret["last_uop"]
      or iss["active_byte_mask"] != ret["active_byte_mask"]
      or iss["sew"] != ret["sew"]
      or not (iss["edge"] < ret["edge"])
    ):
      fail(f"FALU issue/return metadata or causal edge mismatch for uop {key}")
    matched_issue_keys.add(key)
    elem_bytes = 1 << iss["sew"]
    active_bytes = int(iss["active_byte_mask"]).bit_count()
    if active_bytes % elem_bytes != 0:
      fail(f"FALU uop {key} active_byte_mask={iss['active_byte_mask']:#x} not aligned to {elem_bytes}B")
    paired_uops.append(
      {
        "ctx_slot": iss["ctx_slot"],
        "ctx_generation": iss["ctx_generation"],
        "op_seq": iss["op_seq"],
        "rob_entry": iss["rob_entry"],
        "uop_idx": iss["uop_idx"],
        "last_uop": iss["last_uop"],
        "uop_type": iss["uop_type"],
        "unit": iss["unit"],
        "issue_edge": iss["edge"],
        "return_edge": ret["edge"],
        "active_byte_mask": iss["active_byte_mask"],
        "sew": iss["sew"],
        "active_elems": active_bytes // elem_bytes,
      }
    )
  if len(matched_issue_keys) != len(issue_by_key):
    fail(f"unreturned FALU issue uops: {len(issue_by_key) - len(matched_issue_keys)}")

  # Bind every paired uop to an actual retired FALU instruction in retirements.jsonl (1-to-1).
  retired_falu: dict[tuple[int, int, int], tuple[int, str]] = {}
  for edge, r in retire_raw:
    form = decode_form(r["instruction"])
    if form in FALU_FORM_TYPE:
      ikey = (r["ctx_slot"], r["ctx_generation"], r["op_seq"])
      if ikey in retired_falu:
        fail(f"duplicate retired FALU instruction key {ikey}")
      retired_falu[ikey] = (edge, form)

  uops_by_inst: dict[tuple[int, int, int], list[dict[str, Any]]] = {k: [] for k in retired_falu}
  eff_elems_by_ctx: dict[int, int] = {ctx: 0 for ctx, _ in admitted}
  for uop in paired_uops:
    ctx = uop["ctx_slot"]
    if (ctx, uop["ctx_generation"]) not in admitted:
      fail(f"FALU uop from unadmitted owner (ctx={ctx}, gen={uop['ctx_generation']})")
    ikey = (ctx, uop["ctx_generation"], uop["op_seq"])
    if ikey not in retired_falu:
      fail(f"FALU uop identity {ikey} has no matching retired FALU instruction")
    retire_edge, form = retired_falu[ikey]
    if uop["uop_type"] != FALU_FORM_TYPE[form]:
      fail(f"FALU uop {ikey} type {uop['uop_type']:#x} != expected {FALU_FORM_TYPE[form]:#x} for {form}")
    if uop["return_edge"] > retire_edge:
      fail(f"FALU uop {ikey} return edge {uop['return_edge']} > retire edge {retire_edge}")
    uop["form"] = form
    uop["retire_edge"] = retire_edge
    uops_by_inst[ikey].append(uop)
    eff_elems_by_ctx[ctx] += uop["active_elems"]

  for ikey, items in uops_by_inst.items():
    if not items:
      fail(f"retired FALU instruction {ikey} ({retired_falu[ikey][1]}) has zero FALU uop records")
    items.sort(key=lambda item: item["uop_idx"])
    if [item["uop_idx"] for item in items] != list(range(len(items))):
      fail(f"retired FALU instruction {ikey} has non-contiguous uop_idx {[i['uop_idx'] for i in items]}")
    expected_last = [0] * (len(items) - 1) + [1]
    if [item["last_uop"] for item in items] != expected_last:
      fail(f"retired FALU instruction {ikey} last_uop flags {[i['last_uop'] for i in items]} invalid")

  return {"paired_uops": paired_uops, "uops_by_inst": uops_by_inst, "eff_elems_by_ctx": eff_elems_by_ctx}


def iter_retirements_raw(
  path: Path, *, first_edge: int, last_edge: int
) -> Iterator[tuple[int, dict[str, int]]]:
  """Stream and validate native retirements JSONL, yielding (edge_ordinal, fields) pairs."""
  previous = (first_edge - 1, -1)
  try:
    with path.open("rb") as stream:
      while raw := stream.readline(_RETIRE_LINE_LIMIT + 2):
        if not raw.endswith(b"\n") or len(raw) - 1 > _RETIRE_LINE_LIMIT:
          raise CaptureError("INCOMPLETE", "truncated or oversized retirement record")
        try:
          rec = parse_strict(raw.decode("utf-8"))
        except (ValueError, PackageError, RecursionError) as exc:
          raise CaptureError("INCOMPLETE", f"malformed retirement record: {exc}") from exc
        if not isinstance(rec, dict) or rec.keys() != _RETIRE_ROW_KEYS:
          raise CaptureError("INCOMPLETE", "invalid retirement record fields")
        edge = uint(rec, "edge_ordinal", 32)
        lane = uint(rec, "lane", 4)
        words = rec["words"]
        if (
          not isinstance(words, list)
          or len(words) != len(CN_RETIRE_WORD_NAMES)
          or any(type(w) is not int or not 0 <= w < (1 << 32) for w in words)
        ):
          raise CaptureError("INCOMPLETE", "malformed native retirement words")
        if uint(rec, "tile") != 0 or (edge, lane) <= previous or not first_edge <= edge <= last_edge:
          fail("invalid native retirement record or edge/lane ordering")
        previous = (edge, lane)
        yield edge, dict(zip(CN_RETIRE_WORD_NAMES, words, strict=True))
  except OSError as exc:
    raise CaptureError("INCOMPLETE", f"cannot read retirements.jsonl: {exc}") from exc


def _read_retirements_raw(
  path: Path, *, first_edge: int, last_edge: int
) -> list[tuple[int, dict[str, int]]]:
  """Read and validate native retirements JSONL, returning (edge_ordinal, fields) pairs."""
  return list(iter_retirements_raw(path, first_edge=first_edge, last_edge=last_edge))


def grade_pure_rvv(
  normal: Path,
  passive: Path,
  *,
  expected_cases: Mapping[int, Any],
  programs: Mapping[int, tuple[int, bytes]],
  expected_identity: Mapping[str, Any],
  slot_freezes: Mapping[int, Mapping[str, Any]],
  require_dual_falu: bool = False,
  require_distinct_dual: bool = False,
  rvv_service_variant: str = AUTHORIZED_RVV_VARIANT,
  threshold_evaluated: bool = False,
  design_only: bool = False,
) -> dict[str, Any]:
  """Grade a paired normal/passive pure-RVV oneTile run on `cs1_c2`."""
  _enforce_governance(
    rvv_service_variant=rvv_service_variant,
    threshold_evaluated=threshold_evaluated,
    design_only=design_only,
  )
  if not expected_cases or set(expected_cases) != set(programs) or set(expected_cases) != set(slot_freezes):
    raise CaptureError("input_error", "mismatched pure-RVV context maps")

  manifests: list[dict[str, Any]] = []
  windows: list[dict[str, Any]] = []
  for path, mode in ((normal, "normal"), (passive, "passive")):
    manifest = _load_json_strict(path / "manifest.json")
    window = _load_json_strict(path / "window.json")
    if manifest.pop("mode", None) != mode or manifest.get("schema") != PURE_IDENTITY_SCHEMA:
      raise CaptureError("input_error", f"wrong pure-RVV manifest identity in {mode}")
    if window.get("closed") is not True or window.get("incomplete") is not None:
      _missing(f"{mode} pure-RVV run has no closed execution window")
    if not window.get("admissions") or window["admissions"] != manifest.get("admissions"):
      fail(f"{mode} pure-RVV admissions differ from commitment")
    for ctx in expected_cases:
      label = f"ctx{ctx}_Y"
      out_path = path / f"{label}.bin"
      if not out_path.is_file():
        _missing(f"missing {mode} output {label}.bin")
      if window["outputs"].get(label) != _sha(out_path):
        fail(f"{mode} output {label}.bin digest differs from window.json")
    manifests.append(manifest)
    windows.append(window)

  n_nonce = manifests[0].pop("nonce", None)
  p_nonce = manifests[1].pop("nonce", None)
  if not n_nonce or not p_nonce or n_nonce == p_nonce or manifests[0] != manifests[1]:
    raise CaptureError("input_error", "pure-RVV normal/passive runs are not distinct identical-config runs")
  expected_stripped = dict(expected_identity)
  expected_stripped.setdefault("schema", PURE_IDENTITY_SCHEMA)
  expected_stripped["admissions"] = windows[1]["admissions"]
  if manifests[1] != expected_stripped:
    raise CaptureError("input_error", "pure-RVV manifest differs from expected run identity")

  if windows[0] != windows[1] or _sha(normal / "retirements.jsonl") != _sha(passive / "retirements.jsonl"):
    fail("passive probe perturbed pure-RVV execution window, outputs, flags, or retirements")

  window = windows[1]
  first_edge = uint(window, "first_edge", 32)
  last_edge = uint(window["status"]["0"], "posedge_count", 32)
  if first_edge > last_edge:
    _missing("invalid pure-RVV DUT edge window")

  # Authenticate admitted owners
  admitted: dict[int, tuple[int, int]] = {}
  for adm in window["admissions"]:
    owner = adm["owner"]
    ctx = uint(owner, "ctx_slot", 1)
    gen = uint(owner, "ctx_generation", 16)
    if ctx in admitted or ctx not in expected_cases:
      fail("unexpected or duplicate pure-RVV admitted Context")
    admitted[ctx] = (ctx, gen)
  if set(admitted) != set(expected_cases):
    fail("admitted pure-RVV Context set differs from scheduled cases")

  # Validate passive RVV FALU service stream (full-trace conservation)
  svc_path = passive / "probe/rvv_service.jsonl"
  svc_header, svc_rows = read_service(svc_path)
  if svc_header["tile"] != 0:
    fail("pure-RVV service stream is not Tile 0")
  svc_attr = attribute_rvv_service(svc_rows, svc_header)
  rs_lanes: int = svc_header["rs_lanes"]
  hist: list[int] = svc_attr["issue"]["issue_histogram"]
  pops: list[int] = svc_attr["issue"]["pops"]
  transfers: list[int] = svc_attr["return"]["transfers"]
  grants: list[int] = svc_attr["return"]["grants"]
  dual_falu_edges = hist[2] if len(hist) > 2 else 0
  if require_dual_falu:
    if rs_lanes < 2 or dual_falu_edges <= 0 or pops[0] <= 0 or pops[1] <= 0:
      fail(
        f"pure-RVV dual-FALU parallelism absent: rs_lanes={rs_lanes} "
        f"dual_edges={dual_falu_edges} pops={pops}"
      )
    if transfers != pops or grants != pops:
      fail(f"pure-RVV FALU unit conservation mismatch: pops={pops} tr={transfers} gr={grants}")

  # Validate native retirements per owner against sealed ELF text, witness ops, and RVV fflags
  retire_rows = _read_retirements_raw(
    passive / "retirements.jsonl", first_edge=first_edge, last_edge=last_edge
  )

  # Bind rvv_service.jsonl (1..last_edge) <-> rvv_falu_uop.jsonl <-> retirements.jsonl (R1 + R2)
  uop_path = passive / "probe/rvv_falu_uop.jsonl"
  _uop_hdr, uop_rows = _read_falu_uop_stream(
    uop_path, expected_rs_lanes=rs_lanes, expected_last_edge=last_edge
  )
  uop_binding = _bind_service_uops_to_retirements(
    svc_rows,
    svc_header,
    svc_attr,
    uop_rows,
    retire_rows,
    admitted=set(admitted.values()),
    first_edge=first_edge,
    last_edge=last_edge,
  )

  forms_by_ctx: dict[int, Counter[str]] = {ctx: Counter() for ctx in expected_cases}
  flags_by_ctx: dict[int, int] = dict.fromkeys(expected_cases, 0)
  retired_vse: dict[int, set[tuple[int, int, int, int, int]]] = {ctx: set() for ctx in expected_cases}
  for _edge, r in retire_rows:
    ctx = r["ctx_slot"]
    if ctx not in admitted or r["ctx_generation"] != admitted[ctx][1]:
      fail("pure-RVV retirement from unadmitted Context or generation")
    if r["trap"] or r["replace_fflags"]:
      fail(f"ctx{ctx}: unexpected trap or replace_fflags in pure-RVV retirement")
    text_base, text = programs[ctx]
    off = r["pc"] - text_base
    if (
      off < 0
      or off + 4 > len(text)
      or off % 4
      or struct.unpack_from("<I", text, off)[0] != r["instruction"]
    ):
      fail(f"ctx{ctx}: retirement PC/instruction differs from sealed ELF text")
    if r["flags_valid"]:
      flags_by_ctx[ctx] |= r["fflags"] & 0x1F
    form = decode_form(r["instruction"])
    if form is not None:
      forms_by_ctx[ctx][form] += 1
      if form in ("vse16.v", "vse16.v.masked"):
        retired_vse[ctx].add((ctx, r["ctx_generation"], r["op_seq"], r["subop_id"], r["pc"]))

  # Validate passive issue_raw.jsonl committed Frame-store byte enables per owner
  try:
    sidecar = store_guard.parse_sidecar(passive / "probe")
  except store_guard.ProbeSidecarError as exc:
    raise CaptureError("INCOMPLETE", f"invalid pure-RVV issue_raw sidecar: {exc}") from exc

  write_owners = {(w.ctx_slot, w.ctx_generation) for w in sidecar.writes}
  expected_owner_set = set(admitted.values())
  if write_owners != expected_owner_set:
    fail(f"pure-RVV Frame-store owners {sorted(write_owners)} != admitted {sorted(expected_owner_set)}")

  # Anti-masquerade: dual-Context cases MUST have distinct inputs, outputs, and flags
  if require_distinct_dual:
    if len(expected_cases) != 2:
      raise CaptureError("input_error", "require_distinct_dual needs exactly 2 Contexts")
    c0, c1 = expected_cases[0], expected_cases[1]
    if (
      c0.input_bytes == c1.input_bytes
      or c0.expected_output_bytes == c1.expected_output_bytes
      or c0.rvv_flags_delta == c1.rvv_flags_delta
    ):
      fail("pure-RVV dual Contexts require distinct inputs, outputs, and RVV flags")

  per_context: dict[str, Any] = {}
  total_falu_eff = 0
  total_out_eff = 0
  actual_outputs: dict[int, bytes] = {}
  window_flags = {int(f["ctx_slot"]): f for f in events(window, "flags")}
  if set(window_flags) != set(expected_cases):
    fail("pure-RVV window flags do not cover admitted Contexts")

  for ctx, case in sorted(expected_cases.items()):
    actual = (passive / f"ctx{ctx}_Y.bin").read_bytes()
    actual_outputs[ctx] = actual
    if actual != case.expected_output_bytes:
      fail(f"ctx{ctx}: pure-RVV output bytes differ from independent C047/C049 oracle")
    if flags_by_ctx[ctx] != case.rvv_flags_delta:
      fail(
        f"ctx{ctx}: observed RVV fflags {flags_by_ctx[ctx]:#04x} != expected {case.rvv_flags_delta:#04x}"
      )
    wf = window_flags[ctx]
    if wf.get("ctx_generation") != admitted[ctx][1] or wf.get("rvv") != case.rvv_flags_delta:
      fail(f"ctx{ctx}: window.json flag snapshot differs from retirement ledger/oracle")
    observed_witness = {name: forms_by_ctx[ctx].get(name, 0) for name in case.witness}
    if observed_witness != case.witness:
      fail(f"ctx{ctx}: op retire witnesses {observed_witness} != pinned {case.witness}")

    owner_writes = [w for w in sidecar.writes if (w.ctx_slot, w.ctx_generation) == admitted[ctx]]
    dtcm_origin, _ = store_guard.frame_geometry(slot_freezes[ctx])
    out_offset = int(case.frame["out_offset"])
    out_extent = len(case.expected_output_bytes)
    declared_ranges = store_guard.declared_ranges_for(case.family, case.n, out_offset)
    guard_errors, frame_base = store_guard.verify_store_enables(
      owner_writes,
      owner=admitted[ctx],
      out_offset=out_offset,
      out_extent=out_extent,
      declared_ranges=declared_ranges,
      frame_base_expected=store_guard.frame_base_origin(dtcm_origin),
    )
    if guard_errors:
      fail(f"ctx{ctx}: Frame-store byte-enable violation: {'; '.join(guard_errors)}")
    probe_keys = {w.store_key for w in owner_writes}
    if probe_keys != retired_vse[ctx]:
      fail(f"ctx{ctx}: issue_raw store identities differ from retired vse16")

    committed_bytes = sum(len(w.enables) for w in owner_writes)
    if committed_bytes != out_extent or committed_bytes % 2 != 0:
      fail(f"ctx{ctx}: committed store bytes {committed_bytes} != logical output extent {out_extent}")
    out_eff = committed_bytes // 2
    expected_falu_eff = _falu_active_elements_for_case(case)
    hw_falu_eff = uop_binding["eff_elems_by_ctx"][ctx]
    if hw_falu_eff != expected_falu_eff:
      fail(
        f"ctx{ctx}: hardware-measured FALU active elements ({hw_falu_eff}) "
        f"!= oracle workload elements ({expected_falu_eff})"
      )
    total_out_eff += out_eff
    total_falu_eff += hw_falu_eff
    per_context[str(ctx)] = {
      "case": case.name,
      "family": case.family,
      "n": int(case.n),
      "output_sha256": hashlib.sha256(actual).hexdigest(),
      "rvv_flags": flags_by_ctx[ctx],
      "witness_counts": observed_witness,
      "store_bytes": committed_bytes,
      "frame_base": frame_base,
      "output_effective_elements": out_eff,
      "falu_effective_elements": hw_falu_eff,
    }

  if require_distinct_dual and actual_outputs[0] == actual_outputs[1]:
    fail("pure-RVV dual Contexts produced identical output bytes")

  service_window_edges: int = svc_attr["window_edges"]
  falu_issue_edges: int = svc_attr["issue"]["issue_cycles"]
  falu_idle_edges: int = hist[0] if hist else 0
  observation_window_edges = last_edge - first_edge + 1
  return {
    "schema": "cn_at06_pure_report/v2",
    "verdict": "PASS",
    "rvv_service_variant": AUTHORIZED_RVV_VARIANT,
    "threshold_evaluated": False,
    "perf_verdict": "facts_only",
    "perf_reason": "CU_NO_REGISTERED_THRESHOLD",
    "first_edge": first_edge,
    "last_edge": last_edge,
    "observation_window_edges": observation_window_edges,
    "observation_window_note": _OBSERVATION_WINDOW_NOTE,
    "service_window_first_edge": svc_attr["first_edge"],
    "service_window_last_edge": svc_attr["last_edge"],
    "service_window_edges": service_window_edges,
    "falu_issue_edges": falu_issue_edges,
    "falu_idle_edges": falu_idle_edges,
    "falu_effective_elements": total_falu_eff,
    "falu_element_source": "hardware_uop_active_byte_mask_verified_against_oracle",
    "output_effective_elements": total_out_eff,
    "output_element_source": "committed_frame_store_byte_enables_verified_against_oracle",
    "falu_effective_elements_per_service_window_edge": round(total_falu_eff / service_window_edges, 6),
    "output_effective_elements_per_service_window_edge": round(total_out_eff / service_window_edges, 6),
    "falu_effective_elements_per_observation_window_edge": round(
      total_falu_eff / observation_window_edges, 6
    ),
    "output_effective_elements_per_observation_window_edge": round(
      total_out_eff / observation_window_edges, 6
    ),
    "dual_falu_issue_edges": dual_falu_edges,
    "unit_pops": pops,
    "unit_transfers": transfers,
    "unit_grants": grants,
    "rvv_service": svc_attr,
    "rvv_service_sha256": _sha(svc_path),
    "rvv_falu_uop_sha256": _sha(uop_path),
    "issue_raw_sha256": sidecar.sha256,
    "retirements_sha256": _sha(passive / "retirements.jsonl"),
    "per_context": per_context,
  }


def _verify_fused_numeric(
  common: list[dict[str, Any]],
  phase: Phase,
  case: Any,
  vectors: list[dict[str, Any]],
  moves: list[dict[str, Any]],
  base: int,
  k_rows: tuple[int, ...],
) -> list[dict[str, Any]]:
  """Independently verify C0/C1 raw FP32 D words, TK2 flags, BF16 drain, and post-ReLU Y via C047."""
  first = common[0]["edge"]
  reads = [r for r in vectors if not r["write"]]
  by_seq = {r["op_seq"]: r for r in reads}
  if len(by_seq) != len(reads):
    fail("duplicate vector read op_seq in fused RVV run")
  for read in reads:
    response = common[read["closed"] - first]["vector"]
    if read["subop"] or read["length"] != _LINE.size or uint(response, "mask", 32) != 0xFFFFFFFF:
      fail("incomplete fused vector read response")

  inbound = {m["name"]: m for m in moves if m["inbound"]}
  numeric: list[dict[str, Any]] = []
  for i, chain in sorted(phase.chains.items()):
    macs = [p for p in chain.parents if p.matrix.step == "mac"]
    if 2 * len(macs) != k_rows[i]:
      fail(f"chain {i}: TK2 parent count {len(macs)} != expected {k_rows[i] // 2}")
    payload: list[bytes] = []
    for side, name in enumerate(("A", "B")):
      start = i * _SIDE
      data = case.inputs[name][start : start + k_rows[i] * _LINE.size]
      payload.append(data)
      for row in range(k_rows[i]):
        seq = macs[row // 2].sources[2 * side + row % 2]
        if seq not in by_seq:
          fail(f"chain {i}: missing retired TK2 VLE16 producer op_seq={seq}")
        read = by_seq.pop(seq)
        offset = row * _LINE.size
        if (
          read["address"] != base + inbound[name]["frame_offset"] + start + offset
          or read["closed"] > phase.loads[seq]
        ):
          fail(f"chain {i}: VLE16 read differs from K row or producer lifetime")
        rsp_data = common[read["closed"] - first]["vector"]["data"]
        expected_words = _LINE.unpack_from(data, offset)
        if tuple(rsp_data) != expected_words:
          fail(f"chain {i}: VLE16 operand words differ from sealed input")

    tile, tk2_flags, bf16_drain, y_bytes, rvv_flags = _reference(
      payload[0], payload[1], case.chain_last_tn[i]
    )
    if tuple(p.flags for p in macs) != tk2_flags:
      fail(f"chain {i}: TK2 parent flags differ from C047 oracle")
    if any(tuple(words) != ref for words, ref in zip(chain.drain_words, tile, strict=True)):
      fail(f"chain {i}: raw FP32 D words differ from C047 ROD accumulator")
    expected_y = case.outputs["Y"][512 * i : 512 * (i + 1)]
    if expected_y != y_bytes or case.chain_rvv_flags[i] != rvv_flags:
      fail(f"chain {i}: post-ReLU Y bytes or RVV flags differ from C047 oracle")
    numeric.append(
      {
        "block": i,
        "k_rows": k_rows[i],
        "last_tn": case.chain_last_tn[i],
        "fp32_sha256": hashlib.sha256(b"".join(struct.pack("<16I", *row) for row in tile)).hexdigest(),
        "drain_sha256": hashlib.sha256(b"".join(struct.pack("<H", v) for v in bf16_drain)).hexdigest(),
        "y_sha256": hashlib.sha256(y_bytes).hexdigest(),
        "rvv_flags": rvv_flags,
        "tk2_flags": list(tk2_flags),
      }
    )
  return numeric


def grade_fused_rvv(
  normal: Path,
  passive: Path,
  *,
  expected_cases: Mapping[int, Any],
  programs: Mapping[int, Any],
  kernels: Mapping[int, dict[str, Any]],
  progress: Mapping[int, dict[str, Any]],
  expected_identity: Mapping[str, Any],
  k_rows_by_ctx: Mapping[int, tuple[int, int]],
  injection: dict[str, Any] | None = None,
  base_report: dict[str, Any] | None = None,
  rvv_service_variant: str = AUTHORIZED_RVV_VARIANT,
  threshold_evaluated: bool = False,
  design_only: bool = False,
) -> dict[str, Any]:
  """Grade a paired normal/passive fused VME+RVV oneTile run on `cu_c2_n2`."""
  _enforce_governance(
    rvv_service_variant=rvv_service_variant,
    threshold_evaluated=threshold_evaluated,
    design_only=design_only,
  )
  if not expected_cases or not (
    set(expected_cases) == set(programs) == set(kernels) == set(progress) == set(k_rows_by_ctx)
  ):
    raise CaptureError("input_error", "mismatched fused-RVV context maps")

  rows, window = read_pair(normal, passive, instances=2)
  if (normal / "services.json").read_bytes() != (passive / "services.json").read_bytes():
    fail("passive observation changed services.json on fused run")
  services = _load_json_strict(passive / "services.json")
  if services.get("unclosed") or services.get("residual_pending") or services.get("faults"):
    fail("fused run has unclosed, residual_pending, or fault records")
  for path in (normal, passive):
    manifest = _load_json_strict(path / "manifest.json")
    if manifest != (
      dict(expected_identity)
      | {"mode": path.name, "nonce": manifest["nonce"], "admissions": window["admissions"]}
    ):
      raise CaptureError("input_error", f"fused {path.name} manifest differs from expected run identity")

  # Authenticate passive RVV FALU service stream alongside cu_edges
  svc_path = passive / "probe/rvv_service.jsonl"
  svc_header, svc_rows = read_service(svc_path)
  if svc_header["tile"] != 0:
    fail("fused RVV service stream is not Tile 0")
  svc_attr = attribute_rvv_service(svc_rows, svc_header)
  rs_lanes: int = svc_header["rs_lanes"]

  first = uint(window, "first_edge", 32)
  last = uint(window["status"]["0"], "posedge_count", 32)
  common = _window(rows, first, last, 2)
  work = {ctx: case.pairs for ctx, case in expected_cases.items()}
  facts = _check_services(common, window["admissions"], work=work, outcome="done", multi=True)
  external = services["requests"]
  if any(uint(r, "ctx_slot") not in expected_cases for r in external):
    fail("foreign external memory request in fused run")

  # Verify outputs and flags against independent C047 oracle
  expected_outputs = {
    f"ctx{ctx}_{name}": hashlib.sha256(data).hexdigest()
    for ctx, case in expected_cases.items()
    for name, data in case.outputs.items()
  }
  if window["outputs"] != expected_outputs:
    fail("fused terminal output digests differ from C047 oracle")
  for ctx, case in expected_cases.items():
    for name, expected_bytes in case.outputs.items():
      if (passive / f"ctx{ctx}_{name}.bin").read_bytes() != expected_bytes:
        fail(f"ctx{ctx}_{name}.bin differs from independent C047 oracle")

  flags_list = events(window, "flags")
  if len(flags_list) != len(expected_cases):
    fail("fused flag snapshot count differs from admitted Contexts")
  if len(expected_cases) == 2:
    c0, c1 = expected_cases[0], expected_cases[1]
    if (
      c0.inputs == c1.inputs
      or c0.outputs == c1.outputs
      or (c0.vme_flags, c0.rvv_flags) == (c1.vme_flags, c1.rvv_flags)
    ):
      fail("fused dual Contexts require distinct inputs, outputs, and (VME, RVV) flags")

  phases: dict[int, Phase] = {}
  task_reports: dict[int, dict[str, Any]] = {}
  for adm in window["admissions"]:
    ctx = adm["owner"]["ctx_slot"]
    case, kernel = expected_cases[ctx], kernels[ctx]
    if {
      "ctx_slot": ctx,
      "ctx_generation": adm["owner"]["ctx_generation"],
      "vme": case.vme_flags,
      "rvv": case.rvv_flags,
    } not in flags_list:
      fail(f"ctx{ctx}: fused flag snapshot differs from admitted owner or C047 oracle")
    subset: dict[str, Any] = {
      key: [a for a in facts[key] if a["owner"]["ctx_slot"] == ctx]
      for key in ("actions", "phases", "helpers")
    }
    subset["frame_bases"] = {ctx: facts["frame_bases"][ctx]}
    audit = progress[ctx]
    moves, _ = _bind(
      subset, adm, kernel, audit["event_incarnations"], case.blocks, 1, grouped=True, stream=False
    )
    phase = bind_phase(adm, subset["actions"], kernel, programs[ctx], audit, 2, 1, stream=False)
    phases[ctx] = phase
    reqs = [r for r in external if r["ctx_slot"] == ctx]
    task_reports[ctx] = {
      "owner": adm["owner"],
      "phase": phase.entry,
      "moves": moves,
      "signals": subset["phases"],
      "requests": _pair_requests(moves, adm, case.outputs, reqs),
    }

  retire_path = passive / "retirements.jsonl"
  retire_id = replay_instructions(
    retire_path, phases, dict(programs), dict(kernels), dict(progress), first, last, asymmetric=True
  )
  counts = Counts()
  phys = _physical(rows, common, phases, 2, counts, asymmetric=None, am_rotation=False)
  closure = check_success(common, phases, window["admissions"], facts["actions"], dict(progress))

  # Parse retirements for exact per-owner vfmax/vfncvt/vse16 dynamic identity attribution
  retire_raw = _read_retirements_raw(retire_path, first_edge=first, last_edge=last)
  admitted_fused: dict[int, tuple[int, int]] = {
    adm["owner"]["ctx_slot"]: (adm["owner"]["ctx_slot"], adm["owner"]["ctx_generation"])
    for adm in window["admissions"]
  }
  uop_path = passive / "probe/rvv_falu_uop.jsonl"
  _uop_hdr, uop_rows = _read_falu_uop_stream(uop_path, expected_rs_lanes=rs_lanes, expected_last_edge=last)
  uop_binding = _bind_service_uops_to_retirements(
    svc_rows,
    svc_header,
    svc_attr,
    uop_rows,
    retire_raw,
    admitted=set(admitted_fused.values()),
    first_edge=first,
    last_edge=last,
  )
  paired_uops: list[dict[str, Any]] = uop_binding["paired_uops"]

  retire_forms_by_ctx: dict[int, list[tuple[int, int, str]]] = {ctx: [] for ctx in expected_cases}
  for edge, r in retire_raw:
    form = decode_form(r["instruction"])
    if form is not None:
      retire_forms_by_ctx[r["ctx_slot"]].append((edge, r["op_seq"], form))

  # Per-Context numeric verification + exact same-owner same-DUT-edge FALU_vfmax(C0) ∩ VME_MAC(C1) witness
  per_context: dict[str, Any] = {}
  c0_vfmax_seqs_by_ctx: dict[int, set[int]] = {}
  total_vme_pairs = 0
  total_rvv_eff_elems = 0
  total_out_eff_elems = 0
  for ctx, phase in sorted(phases.items()):
    case = expected_cases[ctx]
    t_rep = task_reports[ctx]
    t_rep["released"] = phase.released
    t_rep["stop_retired"] = phase.stop_retired
    t_rep["chains"] = [
      _chain_report(chain, case.chain_pairs[i], case.chain_vme_flags[i], case.chain_last_tn[i])
      for i, chain in sorted(phase.chains.items())
    ]
    t_rep["drain_sha256"] = _drain_digest(phase.chains)
    if t_rep["drain_sha256"] != case.drain_sha256:
      fail(f"ctx{ctx}: staged D columns differ from independent pre-ReLU C")
    vectors = [v for v in facts["vectors"] if v["ctx_slot"] == ctx]
    numeric = _verify_fused_numeric(
      common, phase, case, vectors, t_rep["moves"], facts["frame_bases"][ctx], k_rows_by_ctx[ctx]
    )
    t_rep["numeric"] = numeric

    # Join C0 WAIT (event 3) success edge and C1 active window
    c0_chain, c1_chain = phase.chains[0], phase.chains[1]
    c0_wait_edge = phase.waits[3]["retired"]
    c1_wait_edge = phase.waits[4]["retired"]
    c1_end_edge = c1_chain.ended
    inst = c1_chain.binding.instance
    grant_gen = phase.grant.phase_generation
    c1_mac_tags = {p.tag for p in c1_chain.parents if p.matrix.step == "mac" and p.tag is not None}

    # Exact DUT edges where THIS Context's VME performs effective PE MAC work on C1
    vme_c1_edges: set[int] = set()
    for row in rows:
      if (
        row["instance"] != inst
        or row["owner"] != t_rep["owner"]
        or row["phase_generation"] != grant_gen
        or not row["compute"]
      ):
        continue
      if any(
        m["stage"] == "bf16_pe_accept"
        and m["tag"] in c1_mac_tags
        and m["valid_lanes"] > 0
        and m["mask"] != 0
        for m in row["compute"]
      ):
        vme_c1_edges.add(row["edge"])
    if not vme_c1_edges:
      fail(f"ctx{ctx}: no effective VME MAC edges on C1")

    # Verify all 32 C0 vfmax.vv retirements happen strictly inside (c0_wait_edge, c1_end_edge)
    # and all 32 C1 vfmax.vv retirements happen after c1_wait_edge, capturing exact op_seq sets.
    vfmax_rets = [(e, seq) for e, seq, form in retire_forms_by_ctx[ctx] if form == "vfmax.vv"]
    c0_vfmax_ret = [(e, seq) for e, seq in vfmax_rets if c0_wait_edge < e < c1_end_edge]
    c1_vfmax_ret = [(e, seq) for e, seq in vfmax_rets if e > c1_wait_edge]
    if len(c0_vfmax_ret) != 32 or len(c1_vfmax_ret) != 32:
      fail(
        f"ctx{ctx}: expected 32 C0 vfmax.vv in ({c0_wait_edge}, {c1_end_edge}) and 32 C1 after "
        f"{c1_wait_edge}, got ({len(c0_vfmax_ret)}, {len(c1_vfmax_ret)})"
      )
    c0_vfmax_seqs = {seq for _, seq in c0_vfmax_ret}
    c1_vfmax_seqs = {seq for _, seq in c1_vfmax_ret}
    if len(c0_vfmax_seqs) != 32 or len(c1_vfmax_seqs) != 32 or (c0_vfmax_seqs & c1_vfmax_seqs):
      fail(f"ctx{ctx}: C0 and C1 vfmax.vv op_seq sets are not 32 disjoint instructions each")
    c0_vfmax_seqs_by_ctx[ctx] = c0_vfmax_seqs

    # Exact per-owner, per-uop C0 vfmax.vv issue events from rvv_falu_uop.jsonl (R1)
    admitted_gen = admitted_fused[ctx][1]
    c0_vfmax_uops = [
      u
      for u in paired_uops
      if u["ctx_slot"] == ctx
      and u["ctx_generation"] == admitted_gen
      and u["uop_type"] == FALU_CMP
      and u["op_seq"] in c0_vfmax_seqs
      and u["active_elems"] > 0
    ]
    if len(c0_vfmax_uops) != 64 or sum(u["active_elems"] for u in c0_vfmax_uops) != 256:
      fail(
        f"ctx{ctx}: expected 64 C0 vfmax.vv uops (256 active elems), "
        f"got {len(c0_vfmax_uops)} ({sum(u['active_elems'] for u in c0_vfmax_uops)} elems)"
      )
    if any(not (c0_wait_edge < u["issue_edge"] < c1_end_edge) for u in c0_vfmax_uops):
      fail(f"ctx{ctx}: C0 vfmax.vv FALU issue fell outside ({c0_wait_edge}, {c1_end_edge})")

    falu_c0_vfmax_edges = {u["issue_edge"] for u in c0_vfmax_uops}
    if len(falu_c0_vfmax_edges) > 64:
      fail(f"ctx{ctx}: C0 vfmax.vv distinct issue edges {len(falu_c0_vfmax_edges)} exceeds 64-uop ceiling")
    overlap_edges = sorted(falu_c0_vfmax_edges & vme_c1_edges)
    if not overlap_edges:
      fail(
        f"ctx{ctx}: no same-owner same-DUT-edge FALU vfmax(C0) and VME effective MAC(C1) overlap "
        f"(c0_wait={c0_wait_edge}, c1_end={c1_end_edge}, "
        f"|falu_vfmax|={len(falu_c0_vfmax_edges)}, |vme_c1|={len(vme_c1_edges)})"
      )
    overlap_set = set(overlap_edges)
    overlap_uop_witnesses = [
      {
        "edge": u["issue_edge"],
        "unit": u["unit"],
        "op_seq": u["op_seq"],
        "uop_idx": u["uop_idx"],
        "active_elems": u["active_elems"],
      }
      for u in sorted(c0_vfmax_uops, key=lambda x: (x["issue_edge"], x["unit"]))
      if u["issue_edge"] in overlap_set
    ]

    # Active RVV elements directly measured from hardware active_byte_mask (cross-checked vs 6 * 256):
    #   C0 drain narrow (256) + C0 ReLU vfmax (256) + C0 ReLU narrow (256)
    #   + C1 drain narrow (256) + C1 ReLU vfmax (256) + C1 ReLU narrow (256) = 1536 active FALU elements
    # Verified final output elements: Y0 (256 BF16) + Y1 (256 BF16) = 512 elements.
    expected_ctx_rvv_eff = 6 * 256
    hw_ctx_rvv_eff = uop_binding["eff_elems_by_ctx"][ctx]
    if hw_ctx_rvv_eff != expected_ctx_rvv_eff:
      fail(
        f"ctx{ctx}: hardware-measured fused FALU active elements ({hw_ctx_rvv_eff}) "
        f"!= expected ({expected_ctx_rvv_eff})"
      )
    ctx_out_eff = sum(len(data) // 2 for data in case.outputs.values())
    total_rvv_eff_elems += hw_ctx_rvv_eff
    total_out_eff_elems += ctx_out_eff
    total_vme_pairs += case.pairs
    per_context[str(ctx)] = {
      "instance": inst,
      "k_rows": list(k_rows_by_ctx[ctx]),
      "c0_wait_edge": c0_wait_edge,
      "c1_end_edge": c1_end_edge,
      "c1_wait_edge": c1_wait_edge,
      "c0_vfmax_retire_count": len(c0_vfmax_ret),
      "c1_vfmax_retire_count": len(c1_vfmax_ret),
      "vme_c1_effective_mac_edges": len(vme_c1_edges),
      "falu_c0_vfmax_edges": len(falu_c0_vfmax_edges),
      "overlap_edges": overlap_edges,
      "overlap_count": len(overlap_edges),
      "overlap_uop_sample": overlap_uop_witnesses[:8],
      "vme_pairs": case.pairs,
      "falu_effective_elements": hw_ctx_rvv_eff,
      "output_effective_elements": ctx_out_eff,
      "vme_flags": case.vme_flags,
      "rvv_flags": case.rvv_flags,
      "first_c0_vtmv_op_seq": next(p.matrix.op_seq for p in c0_chain.parents if p.matrix.step == "drain"),
      "first_c0_vtmv_delivered": next(p.delivered for p in c0_chain.parents if p.matrix.step == "drain"),
      "numeric": numeric,
    }

  # Optional drain-hold non-blocking witness: prove peer Context normal RVV advances
  # strictly inside held Context's 64-edge VME drain_hold window [h0 .. h0+63],
  # authenticated by per-uop (ctx_slot, ctx_generation, op_seq) in rvv_falu_uop.jsonl.
  drain_hold_report: dict[str, Any] | None = None
  if injection is not None:
    if (
      injection.get("kind") != "hold_drain"
      or set(expected_cases) != {0, 1}
      or injection.get("ctx") not in (0, 1)
    ):
      fail("AT-06 drain-hold witness requires dual-Context hold_drain targeting ctx0 or ctx1")
    held_ctx = int(injection["ctx"])
    peer_ctx = 1 - held_ctx
    peer_gen = admitted_fused[peer_ctx][1]
    held_drain_parent = next(
      (
        p
        for p in phases[held_ctx].chains[0].parents
        if p.matrix.step == "drain" and p.matrix.op_seq == injection["operand"]
      ),
      None,
    )
    if held_drain_parent is None:
      fail(f"drain-hold operand does not match ctx{held_ctx} C0 drain parent")
    held_inst = phases[held_ctx].chains[0].binding.instance
    held = _held_edges(rows, held_inst, held_drain_parent.tag)
    expected_hold = int(injection["hold"])
    if len(held) != expected_hold or held != list(range(held[0], held[0] + expected_hold)):
      fail(f"expected {expected_hold} contiguous drain_hold edges on VME{held_inst}, got {len(held)}")
    h0, h1 = held[0], held[-1]
    if per_context[str(held_ctx)]["c0_wait_edge"] <= h1:
      fail(f"ctx{held_ctx} completed C0 WAIT before its drain_hold window ended")
    if base_report is not None:
      if (
        held_drain_parent.delivered <= base_report["per_context"][str(held_ctx)]["first_c0_vtmv_delivered"]
        or window["outputs"] != base_report["outputs"]
        or sorted(window["flags"], key=lambda f: f["ctx_slot"])
        != sorted(base_report["flags"], key=lambda f: f["ctx_slot"])
        or services["retirements"] != base_report["retirements"]
      ):
        fail(f"drain_hold did not delay ctx{held_ctx} drain or altered outputs/flags/retirements vs base")

    # 1. rvv_falu_uop.jsonl peer-owned FALU issues strictly inside [h0 .. h1] (R1)
    peer_falu_uops_in_hold = [
      u
      for u in sorted(paired_uops, key=lambda x: (x["issue_edge"], x["unit"]))
      if u["ctx_slot"] == peer_ctx
      and u["ctx_generation"] == peer_gen
      and h0 <= u["issue_edge"] <= h1
      and u["active_elems"] > 0
    ]
    peer_vfmax_uops_in_hold = [
      u
      for u in peer_falu_uops_in_hold
      if u["uop_type"] == FALU_CMP and u["op_seq"] in c0_vfmax_seqs_by_ctx[peer_ctx]
    ]
    falu_issues_in_hold = sorted({u["issue_edge"] for u in peer_falu_uops_in_hold})
    vfmax_issues_in_hold = sorted({u["issue_edge"] for u in peer_vfmax_uops_in_hold})
    # 2. retirements.jsonl peer Context RVV compute/LSU retirements strictly inside [h0 .. h1]
    rvv_forms = frozenset(("vfmax.vv", "vfncvtbf16.f.f.w", "vse16.v", "vle32.v", "vle16.v"))
    peer_rvv_retires_in_hold = [
      (e, form) for e, _seq, form in retire_forms_by_ctx[peer_ctx] if h0 <= e <= h1 and form in rvv_forms
    ]
    # 3. edges.jsonl peer Context vector/compute activity strictly inside [h0 .. h1]
    peer_vectors_in_hold = [
      v["closed"] for v in facts["vectors"] if v["ctx_slot"] == peer_ctx and h0 <= v["closed"] <= h1
    ]
    peer_inst = phases[peer_ctx].chains[0].binding.instance
    peer_compute_in_hold = [
      row["edge"]
      for row in rows
      if row["instance"] == peer_inst
      and h0 <= row["edge"] <= h1
      and row["owner"] == task_reports[peer_ctx]["owner"]
      and row["compute"]
    ]
    if (
      not falu_issues_in_hold
      or not vfmax_issues_in_hold
      or not peer_rvv_retires_in_hold
      or (not peer_vectors_in_hold and not peer_compute_in_hold)
    ):
      fail(
        f"ctx{peer_ctx} normal RVV was not witnessed advancing inside "
        f"ctx{held_ctx} drain_hold [{h0}..{h1}]: "
        f"falu={len(falu_issues_in_hold)} vfmax={len(vfmax_issues_in_hold)} "
        f"retires={len(peer_rvv_retires_in_hold)} vec={len(peer_vectors_in_hold)} "
        f"compute={len(peer_compute_in_hold)}"
      )
    drain_hold_report = {
      "held_ctx": held_ctx,
      "peer_ctx": peer_ctx,
      "held_instance": held_inst,
      "operand_op_seq": injection["operand"],
      "first_edge": h0,
      "last_edge": h1,
      "hold_edges": len(held),
      "peer_falu_issue_edges_in_hold": falu_issues_in_hold,
      "peer_vfmax_issue_edges_in_hold": vfmax_issues_in_hold,
      "peer_vfmax_uops_in_hold": [
        {
          "edge": u["issue_edge"],
          "unit": u["unit"],
          "ctx_slot": u["ctx_slot"],
          "op_seq": u["op_seq"],
          "uop_idx": u["uop_idx"],
          "active_elems": u["active_elems"],
        }
        for u in peer_vfmax_uops_in_hold
      ],
      "peer_rvv_retirements_in_hold": len(peer_rvv_retires_in_hold),
      "peer_rvv_retire_sample": peer_rvv_retires_in_hold[:8],
      "peer_vector_completions_in_hold": len(peer_vectors_in_hold),
      "peer_vme_compute_edges_in_hold": len(peer_compute_in_hold),
    }

  hist = svc_attr["issue"]["issue_histogram"]
  dual_falu_edges = hist[2] if len(hist) > 2 else 0
  service_window_edges: int = svc_attr["window_edges"]
  falu_issue_edges: int = svc_attr["issue"]["issue_cycles"]
  falu_idle_edges: int = hist[0] if hist else 0
  observation_window_edges = last - first + 1
  return {
    "schema": "cn_at06_fused_report/v2",
    "verdict": "PASS",
    "rvv_service_variant": AUTHORIZED_RVV_VARIANT,
    "threshold_evaluated": False,
    "perf_verdict": "facts_only",
    "perf_reason": "CU_NO_REGISTERED_THRESHOLD",
    "first_edge": first,
    "last_edge": last,
    "observation_window_edges": observation_window_edges,
    "observation_window_note": _OBSERVATION_WINDOW_NOTE,
    "service_window_first_edge": svc_attr["first_edge"],
    "service_window_last_edge": svc_attr["last_edge"],
    "service_window_edges": service_window_edges,
    "falu_issue_edges": falu_issue_edges,
    "falu_idle_edges": falu_idle_edges,
    "falu_effective_elements": total_rvv_eff_elems,
    "falu_element_source": "hardware_uop_active_byte_mask_verified_against_oracle",
    "output_effective_elements": total_out_eff_elems,
    "output_element_source": "verified_final_y_bf16_elements",
    "vme_effective_pairs": total_vme_pairs,
    "falu_effective_elements_per_service_window_edge": round(total_rvv_eff_elems / service_window_edges, 6),
    "output_effective_elements_per_service_window_edge": round(
      total_out_eff_elems / service_window_edges, 6
    ),
    "falu_effective_elements_per_observation_window_edge": round(
      total_rvv_eff_elems / observation_window_edges, 6
    ),
    "output_effective_elements_per_observation_window_edge": round(
      total_out_eff_elems / observation_window_edges, 6
    ),
    "dual_falu_issue_edges": dual_falu_edges,
    "unit_pops": svc_attr["issue"]["pops"],
    "unit_transfers": svc_attr["return"]["transfers"],
    "unit_grants": svc_attr["return"]["grants"],
    "rvv_service": svc_attr,
    "rvv_service_sha256": _sha(svc_path),
    "rvv_falu_uop_sha256": _sha(uop_path),
    "edges_sha256": _sha(passive / "edges.jsonl"),
    "retirements_sha256": _sha(retire_path),
    "retirement_identity_sha256": retire_id,
    "retirements": services["retirements"],
    "outputs": window["outputs"],
    "flags": window["flags"],
    "counts": {**facts["counts"], **counts.values},
    "physical": phys,
    "closure": closure,
    "per_context": per_context,
    "drain_hold": drain_hold_report,
  }
