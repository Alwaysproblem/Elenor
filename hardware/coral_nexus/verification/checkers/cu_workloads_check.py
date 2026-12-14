"""T013 & T011 Phase A offline oracles and graders for all five pre-registered CU workloads.

Workloads (`hardware/coral_nexus/verification/matrix/cu_prereg.yaml`):
  1. `dense_steady`    — M=16, N=16, K=256, 16 output blocks (1,048,576 MACs), cold+warm residency
  2. `short_tail`      — M=12, N=11, K=5 (660 MACs, `matmul_kblock_tail`) on A + honest B/C gap
                         record (`BLOCKED_BY_FROZEN_CU_MODE_TABLE`) + diagnostic `cu_short_k_ctrl`
  3. `rvv_steady`      — independent BF16 add, 4096 elements on C (`cu_c2_n3`) with full T011 Phase A
                         `rvv_service.jsonl` + `rvv_falu_uop.jsonl` + per-lane handshake and bound
                         retirement bottleneck attribution
  4. `fused`           — M=16, N=16, K=32, 3 full-mask blocks + ReLU on B/C vs same-final-Y non-fused
                         A (`3 x matmul_kblock + 3 x rvv_relu_256`), logging exact extra L2 bytes/tasks
  5. `dual_contention` — `lcg_ctx0` + `dyadic_ctx1` (`w5_matmul_dual.yaml`) across A, B, pool_control, C

Strict facts-only governance: `threshold_evaluated: false`, `perf_verdict: "facts_only"`,
`perf_reason: "CU_NO_REGISTERED_THRESHOLD"`. Never invents thresholds or claims E3 PASS.
"""

from __future__ import annotations

import hashlib
import struct
import sys
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from hardware.coral_nexus.verification.checkers.cu_edges_check import (
  CaptureError,
  events,
  fail,
  owner_key,
  read_pair,
  uint,
)
from hardware.coral_nexus.verification.checkers.rvv_at06_check import (
  AUTHORIZED_RVV_VARIANT,
  PURE_IDENTITY_SCHEMA,
  _bind_service_uops_to_retirements,
  _read_falu_uop_stream,
  _read_retirements_raw,
  iter_retirements_raw,
)
from hardware.coral_nexus.verification.checkers.rvv_service_check import (
  attribute as attribute_rvv_service,
  handshake_counts,
  read_service,
)
from hardware.coral_nexus.verification.contracts import cu_perf_observation_v1 as obs_contract
from pipeline_validator.cosim import rvv_store_guard as store_guard
from pipeline_validator.package import PackageError, parse_strict
from pipeline_validator.package.instruction_coverage import decode_form

REPO_ROOT = Path(__file__).resolve().parents[4]
H = REPO_ROOT / "hardware/coral_nexus"
ORACLE_DIR = H / "verification/oracle"
W5_MATMUL_SMOKE = H / "verification/scenarios/w5_matmul_smoke.yaml"
W5_MATMUL_DUAL = H / "verification/scenarios/w5_matmul_dual.yaml"

WORKLOAD_REPORT_SCHEMA = "cn_cu_workload_report/v1"
RVV_4K_REPORT_SCHEMA = "cn_cu_rvv_steady_4k/v2"
FUSED_COMPARE_SCHEMA = "cn_cu_fused_compare/v1"
DUAL_COMPARE_SCHEMA = "cn_cu_dual_contention_compare/v1"
SHORT_TAIL_SUITE_SCHEMA = "cn_cu_short_tail_suite/v1"


def _ensure_oracle_path() -> None:
  s = str(ORACLE_DIR)
  if s not in sys.path:
    sys.path.insert(0, s)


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


def enforce_facts_only(
  *,
  rvv_service_variant: str = AUTHORIZED_RVV_VARIANT,
  threshold_evaluated: bool = False,
  design_only: bool = False,
) -> None:
  """Fail closed on unauthorized D-variant claims, design-as-measured, or invented thresholds."""
  obs_contract.check_contract_has_no_threshold()
  if rvv_service_variant != AUTHORIZED_RVV_VARIANT:
    fail(
      f"unauthorized rvv_service_variant={rvv_service_variant!r}; only {AUTHORIZED_RVV_VARIANT!r} allowed"
    )
  if design_only:
    fail("CU_DESIGN_AS_MEASURED: design declarations are not measured workload evidence")
  if threshold_evaluated:
    fail("CU_THRESHOLD_INVENTED: workload evaluation is facts-only (no approved threshold)")


# ---------------------------------------------------------------------------
# Independent C047 / C049 Oracles (pure integer/Fraction math, zero DUT reads)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class WorkloadCase:
  name: str
  inputs: dict[str, bytes]
  outputs: dict[str, bytes]
  vme_flags: int
  rvv_flags: int
  useful_macs: int
  blocks: int
  per_block_c: tuple[bytes, ...] = ()
  per_block_y: tuple[bytes, ...] = ()
  per_block_vme_flags: tuple[int, ...] = ()
  per_block_rvv_flags: tuple[int, ...] = ()
  per_block_drain_rvv_flags: tuple[int, ...] = ()


def _matmul_k_steps_c047(a_vals: list[int], b_vals: list[int], *, k: int) -> tuple[bytes, int, int]:
  """Independent C047 16x16xK BF16 TK2 ROD matmul + RNE BF16 drain + exact identity check."""
  _ensure_oracle_path()
  import bitwise_rvv_fp32 as rvv
  import bitwise_vme_matmul as matrix
  import vme_kernel_scenarios as vme
  from bitwise_scalar import FRM_RNE

  assert k % 2 == 0 and len(a_vals) == k * 16 and len(b_vals) == k * 16
  acc = ((0,) * 16,) * 16
  vme_flags = 0
  for step in range(0, k, 2):
    rows = [a_vals[step * 16 + r : (step + 2) * 16 : 16] for r in range(16)]
    cols = [b_vals[step * 16 + c : (step + 2) * 16 : 16] for c in range(16)]
    res = matrix.vtfmm_tile(acc, rows, cols, tm=16, tn=16, tk=2, frm=FRM_RNE)
    acc = res.tile
    vme_flags |= res.fflags_delta
  drain = rvv.vfncvtbf16_f_f_w([word for row in acc for word in row], frm=FRM_RNE)
  # Cross-check IEEE-754 exact identity pass: widen(C) + (-0.0) -> narrow_rne == C, zero extra flags.
  ident = rvv.vfadd_vv([v << 16 for v in drain.lanes], [0x80000000] * 256, frm=FRM_RNE)
  narrow = rvv.vfncvtbf16_f_f_w(ident.lanes, frm=FRM_RNE)
  if narrow.lanes != drain.lanes or ident.fflags_delta != 0 or narrow.fflags_delta != 0:
    raise AssertionError("IEEE-754 -0.0 identity post-pass perturbed C or fflags")
  return vme.bf16_bytes(drain.lanes), vme_flags, drain.fflags_delta


@lru_cache(maxsize=1)
def dense_steady_pair_cases() -> tuple[WorkloadCase, ...]:
  """8 two-block WorkloadCases covering 16 distinct 16x16x256 output blocks (1,048,576 MACs)."""
  _ensure_oracle_path()
  import vme_kernel_scenarios as vme

  cases: list[WorkloadCase] = []
  for pair_idx in range(8):
    a_vals = list(vme.generate_bf16_tensor(0xD256_A000 + pair_idx, 256 * 16))
    b0_vals = list(vme.generate_bf16_tensor(0xD256_B000 + 2 * pair_idx, 256 * 16))
    b1_vals = list(vme.generate_bf16_tensor(0xD256_B000 + 2 * pair_idx + 1, 256 * 16))
    c0, vf0, rf0 = _matmul_k_steps_c047(a_vals, b0_vals, k=256)
    c1, vf1, rf1 = _matmul_k_steps_c047(a_vals, b1_vals, k=256)
    cases.append(
      WorkloadCase(
        name=f"dense_steady_pair{pair_idx}",
        inputs={"A": vme.bf16_bytes(a_vals), "B": vme.bf16_bytes(b0_vals) + vme.bf16_bytes(b1_vals)},
        outputs={"Y": c0 + c1},
        vme_flags=vf0 | vf1,
        rvv_flags=rf0 | rf1,
        useful_macs=2 * 65536,
        blocks=2,
        per_block_c=(c0, c1),
        per_block_y=(c0, c1),
        per_block_vme_flags=(vf0, vf1),
        per_block_rvv_flags=(rf0, rf1),
      )
    )
  if len({b for c in cases for b in c.per_block_y}) != 16:
    raise AssertionError("dense_steady requires 16 distinct output blocks")
  return tuple(cases)


@lru_cache(maxsize=1)
def short_k_ctrl_case() -> WorkloadCase:
  """Diagnostic-only CU short-K fixed-overhead control: M=16, N=16, K=6 (1,536 MACs)."""
  _ensure_oracle_path()
  import vme_kernel_scenarios as vme

  a_vals = list(vme.generate_bf16_tensor(0x5B07_0001, 6 * 16))
  b_vals = list(vme.generate_bf16_tensor(0x5B07_0002, 6 * 16))
  c0, vf0, rf0 = _matmul_k_steps_c047(a_vals, b_vals, k=6)
  return WorkloadCase(
    name="cu_short_k_ctrl",
    inputs={"A": vme.bf16_bytes(a_vals), "B": vme.bf16_bytes(b_vals)},
    outputs={"Y": c0},
    vme_flags=vf0,
    rvv_flags=rf0,
    useful_macs=16 * 16 * 6,
    blocks=1,
    per_block_c=(c0,),
    per_block_y=(c0,),
    per_block_vme_flags=(vf0,),
    per_block_rvv_flags=(rf0,),
  )


@lru_cache(maxsize=1)
def short_tail_legacy_case() -> Any:
  """Authoritative C048 matmul_kblock_tail case (M=12, N=11, K=5, 660 MACs)."""
  _ensure_oracle_path()
  import vme_kernel_scenarios as vme

  cases = vme.load_cases(W5_MATMUL_SMOKE)
  return next(c for c in cases if c.name == "matmul_kblock_tail")


@lru_cache(maxsize=1)
def fused3_full_case() -> WorkloadCase:
  """Pre-registered `fused` workload: 3 full-mask 16x16x32 blocks (24,576 MACs) + ReLU."""
  _ensure_oracle_path()
  import bitwise_rvv_fp32 as rvv
  import cu_scenarios as cu_sc
  import vme_kernel_scenarios as vme
  from bitwise_scalar import FRM_RNE

  blocks = (
    cu_sc._active_nan(6),
    cu_sc._overflow_operands(0xC009_0001, 16),
    cu_sc._unit_operands(0xC009_0003, 16),
  )
  a_all, b_all, y_all = bytearray(), bytearray(), bytearray()
  per_c: list[bytes] = []
  per_y: list[bytes] = []
  per_vf: list[int] = []
  per_rf: list[int] = []
  per_drain_rf: list[int] = []
  for op in blocks:
    vals, vf, drain_rf = cu_sc._matmul(op, 16)
    c_bytes = vme.bf16_bytes(vals)
    relu = rvv.vfmax_vv([v << 16 for v in vals], [0] * 256)
    out = rvv.vfncvtbf16_f_f_w(relu.lanes, frm=FRM_RNE)
    y_bytes = vme.bf16_bytes(out.lanes)
    if y_bytes == c_bytes:
      raise AssertionError("fused ReLU block must differ from pre-ReLU C")
    a_all.extend(vme.bf16_bytes(op["MAT_A"]))
    b_all.extend(vme.bf16_bytes(op["MAT_B"]))
    y_all.extend(y_bytes)
    per_c.append(c_bytes)
    per_y.append(y_bytes)
    per_vf.append(vf)
    per_rf.append(drain_rf | relu.fflags_delta | out.fflags_delta)
    per_drain_rf.append(drain_rf)
  if len(set(per_y)) != 3 or len(set(per_vf)) != 3:
    raise AssertionError("fused 3-block full-mask requires distinct per-block Y and VME flags")
  return WorkloadCase(
    name="fused3_full",
    inputs={"A": bytes(a_all), "B": bytes(b_all)},
    outputs={"Y": bytes(y_all)},
    vme_flags=per_vf[0] | per_vf[1] | per_vf[2],
    rvv_flags=per_rf[0] | per_rf[1] | per_rf[2],
    useful_macs=3 * 8192,
    blocks=3,
    per_block_c=tuple(per_c),
    per_block_y=tuple(per_y),
    per_block_vme_flags=tuple(per_vf),
    per_block_rvv_flags=tuple(per_rf),
    per_block_drain_rvv_flags=tuple(per_drain_rf),
  )


@lru_cache(maxsize=1)
def dual_contention_cases() -> dict[int, WorkloadCase]:
  """Exact `lcg_ctx0` and `dyadic_ctx1` from registered `w5_matmul_dual.yaml`."""
  _ensure_oracle_path()
  import vme_dual_context_scenarios as vme_dual

  dual = vme_dual.load_dual_case(W5_MATMUL_DUAL)
  out: dict[int, WorkloadCase] = {}
  for role in dual.roles:
    a_key = "MAT_A" if role.context == 0 else "MAT_A1"
    b_key = "MAT_B" if role.context == 0 else "MAT_B1"
    out[role.context] = WorkloadCase(
      name=f"dual_contention_ctx{role.context}",
      inputs={"A": role.input_bytes[a_key], "B": role.input_bytes[b_key]},
      outputs={"Y": role.expected_output_bytes},
      vme_flags=role.vme_flags_delta,
      rvv_flags=role.rvv_flags_delta,
      useful_macs=8192,
      blocks=1,
      per_block_c=(role.expected_output_bytes,),
      per_block_y=(role.expected_output_bytes,),
      per_block_vme_flags=(role.vme_flags_delta,),
      per_block_rvv_flags=(role.rvv_flags_delta,),
    )
  return out


@dataclass(frozen=True)
class Rvv4kCase:
  name: str
  family: str
  n: int
  input_bytes: dict[str, bytes]
  expected_output_bytes: bytes
  rvv_flags_delta: int
  witness: dict[str, int]
  frame: dict[str, int]


@lru_cache(maxsize=2)
def rvv_steady_4k_case(ctx: int) -> Rvv4kCase:
  """Independent C049 oracle for pre-registered `rvv_steady` (4096-elem BF16 add)."""
  _ensure_oracle_path()
  import bitwise_rvv_fp32 as rvv_fp32
  import vme_kernel_scenarios as vme
  from bitwise_bf16_f32 import bf16_to_fp32_bits
  from bitwise_scalar import FRM_RNE

  n = 4096
  if ctx == 0:
    x = list(vme.generate_bf16_tensor(0xC049_4001, n))
    b = list(vme.generate_bf16_tensor(0xC049_4002, n))
    x[0], b[0] = 0x3F80, 0xBF80  # exact +0.0 cancellation
    x[1], b[1] = 0x3F7F, 0x3BC0  # RNE midpoint tie -> NX=1
  elif ctx == 1:
    x = list(vme.generate_bf16_tensor(0xC049_4101, n))
    b = list(vme.generate_bf16_tensor(0xC049_4102, n))
    x[0], b[0] = 0x3F80, 0xBF80
    x[3], b[3] = 0x7F00, 0x7F00  # overflow -> +Inf, OF|NX (0x05)
  else:
    raise ValueError(f"unsupported ctx {ctx}")

  wx = [bf16_to_fp32_bits(v)[0] for v in x]
  wb = [bf16_to_fp32_bits(v)[0] for v in b]
  added = rvv_fp32.vfadd_vv(wx, wb, frm=FRM_RNE)
  narrow = rvv_fp32.vfncvtbf16_f_f_w(added.lanes, frm=FRM_RNE)
  flags = (added.fflags_delta | narrow.fflags_delta) & 0x1F
  vecs = n // 8
  return Rvv4kCase(
    name=f"rvv_steady_4096_ctx{ctx}",
    family="add",
    n=n,
    input_bytes={"X": vme.bf16_bytes(x), "B": vme.bf16_bytes(b)},
    expected_output_bytes=vme.bf16_bytes(narrow.lanes),
    rvv_flags_delta=flags,
    witness={"vfadd.vv": vecs, "vfncvtbf16.f.f.w": vecs, "vle32.v": 2 * vecs, "vse16.v": vecs},
    frame={"in0_offset": 0, "in1_offset": 8192, "out_offset": 16384, "scratch_offset": 24576},
  )


def rvv_relu_256_oracle(c_bytes: bytes) -> tuple[bytes, int]:
  """Independent C049 oracle for 256-element BF16 ReLU (`rvv_relu_256`)."""
  _ensure_oracle_path()
  import bitwise_rvv_fp32 as rvv_fp32
  import vme_kernel_scenarios as vme
  from bitwise_bf16_f32 import bf16_to_fp32_bits
  from bitwise_scalar import FRM_RNE

  if len(c_bytes) != 512:
    fail(f"rvv_relu_256 expects 512 B input, got {len(c_bytes)}")
  vals = struct.unpack("<256H", c_bytes)
  wx = [bf16_to_fp32_bits(v)[0] for v in vals]
  mx = rvv_fp32.vfmax_vv(wx, [0] * 256)
  out = rvv_fp32.vfncvtbf16_f_f_w(mx.lanes, frm=FRM_RNE)
  return vme.bf16_bytes(out.lanes), (mx.fflags_delta | out.fflags_delta) & 0x1F


# ---------------------------------------------------------------------------
# Offline Graders
# ---------------------------------------------------------------------------
def _summarize_vme_edges(rows: list[dict[str, Any]], instances: int) -> dict[str, Any]:
  """Summarize physical per-instance effective MAC fires and concurrent VME occupancy from edges.jsonl."""
  mac_edges_by_inst: dict[int, set[int]] = {i: set() for i in range(instances)}
  l_fires = 0
  m_fires = 0
  d_fires = 0
  m_valid_lanes = 0
  active_by_edge: dict[int, set[int]] = {}
  for row in rows:
    inst = uint(row, "instance", 4)
    edge = uint(row, "edge", 32)
    if row.get("l_fire"):
      l_fires += 1
    if row.get("D"):
      d_fires += 1
    for ev in row.get("compute", ()):
      if ev.get("stage") == "bf16_pe_accept" and ev.get("valid_lanes", 0) > 0 and ev.get("mask", 1) != 0:
        m_fires += 1
        m_valid_lanes += int(ev["valid_lanes"])
        mac_edges_by_inst[inst].add(edge)
        active_by_edge.setdefault(edge, set()).add(inst)
  hist = Counter(len(s) for s in active_by_edge.values())
  return {
    "l_fires": l_fires,
    "m_fires": m_fires,
    "d_fires": d_fires,
    "m_valid_lanes": m_valid_lanes,
    "mac_edges_per_instance": {str(i): len(mac_edges_by_inst[i]) for i in range(instances)},
    "concurrent_vme_mac_histogram": {str(k): hist[k] for k in sorted(hist)},
    "any_vme_mac_edges": len(active_by_edge),
    "multi_vme_concurrent_edges": sum(v for k, v in hist.items() if k >= 2),
    "triple_vme_concurrent_edges": hist.get(3, 0),
  }


def _indexed_by_owner(record: dict[str, Any], field: str) -> dict[tuple[int, int], dict[str, Any]]:
  rows = events(record, field)
  indexed = {(uint(r, "ctx_slot", 1), uint(r, "ctx_generation", 16)): r for r in rows}
  if len(indexed) != len(rows):
    fail(f"duplicate owner in {field}")
  return indexed


def verify_wave_flags(
  *,
  label: str,
  expected_by_wave: Mapping[str, Mapping[str, int]],
  run_dir: Path,
  window: dict[str, Any],
  services: dict[str, Any],
) -> None:
  """Join by admission, not completion order. A matching OR cannot prove either ledger."""
  status = window.get("status")
  if not isinstance(status, dict) or not isinstance(tile := status.get("0"), dict):
    raise CaptureError("INCOMPLETE", f"{label}: missing Tile status")
  first, last = uint(window, "first_edge", 32), uint(tile, "posedge_count", 32)
  if not 1 <= first <= last:
    fail(f"{label}: invalid DUT edge window [{first}..{last}]")

  # dispatch_ordinal is assigned by the sealed schedule. Two Contexts may
  # admit out of order and a reused slot has a different generation.
  scheduled = {exp["dispatch_ordinal"]: wid for wid, exp in expected_by_wave.items()}
  if not scheduled or len(scheduled) != len(expected_by_wave):
    fail(f"{label}: empty schedule or duplicate dispatch ordinal")
  owners: dict[tuple[int, int], str] = {}
  for admission in events(window, "admissions"):
    tile_id, ctx, gen, _, _, ordinal, _, _ = owner_key(admission.get("owner"))
    owner = ctx, gen
    wid = scheduled.pop(ordinal, None)
    if tile_id or wid is None or owner in owners or expected_by_wave[wid]["ctx_slot"] != ctx:
      fail(f"{label}: unexpected or duplicate admission {ordinal} owner={owner}")
    owners[owner] = wid
  if scheduled:
    fail(f"{label}: missing admissions for {list(scheduled.values())}")

  waves = _indexed_by_owner(services, "wave_windows")
  snapshots = _indexed_by_owner(window, "flags")
  claims = _indexed_by_owner(services, "arch_retire_rvv_flags")
  if not owners.keys() == waves.keys() == snapshots.keys() == claims.keys():
    fail(f"{label}: wave, snapshot or architectural owners differ from admissions")

  # Services are producer summaries. Derive the architectural value from
  # actual retired deltas, including owners with no flags-valid instruction.
  retired: dict[tuple[int, int], int] = {}
  count = 0
  for _, rec in iter_retirements_raw(run_dir / "retirements.jsonl", first_edge=first, last_edge=last):
    key = rec["ctx_slot"], rec["ctx_generation"]
    if key not in owners or rec["trap"] or rec["replace_fflags"]:
      fail(f"{label}: unexpected retirement or flag replacement for owner={key}")
    delta = uint(rec, "fflags", 5) if uint(rec, "flags_valid", 1) else 0
    retired[key] = retired.get(key, 0) | delta
    count += 1
  if count != uint(services, "retirements", 32) or count != uint(tile, "retire_records", 32):
    fail(f"{label}: raw retirement count {count} differs from services or Tile")
  if retired.keys() != owners.keys():
    fail(f"{label}: missing retirements for {owners.keys() - retired.keys()}")

  mismatches: list[str] = []
  for owner, wid in owners.items():
    if waves[owner].get("wave_id") != wid:
      fail(f"{label}: wave differs from scheduled {wid} for owner={owner}")
    expected = expected_by_wave[wid]
    exp_vme, exp_rvv = expected["vme"], expected["rvv"]
    exp_arch = exp_vme | exp_rvv
    obs_vme, obs_rvv = uint(snapshots[owner], "vme", 5), uint(snapshots[owner], "rvv", 5)
    svc_arch = uint(claims[owner], "rvv", 5)
    raw_arch = retired[owner]
    if svc_arch != raw_arch:
      mismatches.append(
        f"{label}/{wid} owner={owner}: architectural services.arch_retire_rvv_flags {svc_arch} "
        f"!= retirements.jsonl {raw_arch}"
      )
    if raw_arch != exp_arch:
      mismatches.append(
        f"{label}/{wid} owner={owner}: architectural retirements.jsonl fflags {raw_arch} "
        f"!= oracle {exp_arch} (vme={exp_vme} | rvv={exp_rvv})"
      )
    if obs_vme != exp_vme or obs_rvv != exp_rvv:
      mismatches.append(
        f"{label}/{wid} owner={owner}: snapshot window.flags (vme={obs_vme}, rvv={obs_rvv}) "
        f"!= oracle (vme={exp_vme}, rvv={exp_rvv})"
      )
  if mismatches:
    fail("; ".join(mismatches))


def grade_cu_workload_run(
  normal: Path,
  passive: Path,
  *,
  workload: str,
  variant: str,
  target_name: str,
  instances: int,
  expected_outputs: Mapping[str, bytes],
  expected_flags_by_wave: Mapping[str, Mapping[str, int]],
  useful_macs: int,
  expected_retirements: int,
  expected_identity: Mapping[str, Any],
  expected_cold_misses: int | None = None,
  expected_warm_or_shared: int | None = None,
  diagnostic_only: bool = False,
  threshold_evaluated: bool = False,
  design_only: bool = False,
) -> dict[str, Any]:
  """Offline grader for a paired normal/passive CU workload run (single- or multi-wave)."""
  enforce_facts_only(threshold_evaluated=threshold_evaluated, design_only=design_only)

  rows, window = read_pair(normal, passive, instances=instances)
  if (normal / "services.json").read_bytes() != (passive / "services.json").read_bytes():
    fail(f"{workload}/{variant}: passive observation perturbed services.json")
  services = _load_json_strict(passive / "services.json")
  if services.get("unclosed") or services.get("residual_pending") or services.get("faults"):
    fail(f"{workload}/{variant}: unclosed, residual_pending, or fault records present")
  for path in (normal, passive):
    manifest = _load_json_strict(path / "manifest.json")
    expected_m = dict(expected_identity) | {
      "mode": path.name,
      "nonce": manifest.get("nonce"),
      "admissions": window["admissions"],
    }
    if manifest != expected_m:
      raise CaptureError(
        "input_error", f"{workload}/{variant}/{path.name}: manifest differs from expected run identity"
      )

  first = uint(window, "first_edge", 32)
  last = uint(window["status"]["0"], "posedge_count", 32)
  if not (1 <= first <= last):
    fail(f"{workload}/{variant}: invalid DUT edge window [{first}..{last}]")
  if uint(services, "retirements", 32) != expected_retirements:
    fail(
      f"{workload}/{variant}: retirement count {services['retirements']} != expected {expected_retirements}"
    )

  # Verify outputs byte-for-byte against independent C047 oracle
  expected_digests = {k: hashlib.sha256(v).hexdigest() for k, v in expected_outputs.items()}
  if window["outputs"] != expected_digests:
    fail(f"{workload}/{variant}: window.json output digests differ from C047 oracle")
  for label, expected_bytes in expected_outputs.items():
    out_file = passive / f"{label}.bin"
    if not out_file.is_file() or out_file.read_bytes() != expected_bytes:
      fail(f"{workload}/{variant}: {label}.bin differs from independent C047 oracle")

  # Verify per-wave task-owned VME/RVV flags across admissions, snapshots, services, and retirements.jsonl
  verify_wave_flags(
    label=f"{workload}/{variant}",
    expected_by_wave=expected_flags_by_wave,
    run_dir=passive,
    window=window,
    services=services,
  )
  wave_windows = services["wave_windows"]

  # Verify exact L2-visible task window & cold/warm residency facts
  task_win = services.get("task_window")
  if not isinstance(task_win, dict):
    raise CaptureError("INCOMPLETE", f"{workload}/{variant}: missing task_window L2-ACK edge mapping")
  adm_edge = uint(task_win, "admission_edge", 32)
  ack_edge = uint(task_win, "final_l2_ack_edge", 32)
  if not (first <= adm_edge < ack_edge <= last):
    fail(f"{workload}/{variant}: task_window [{adm_edge}..{ack_edge}] outside [{first}..{last}]")
  task_window_edges = ack_edge - adm_edge + 1

  residency = services.get("program_residency")
  if not isinstance(residency, dict):
    raise CaptureError("INCOMPLETE", f"{workload}/{variant}: missing program_residency counters")
  cold_misses = uint(residency, "cold_misses", 32)
  warm_hits = uint(residency, "warm_hits", 32)
  shared_installs = uint(residency, "shared_installs", 32)
  if expected_cold_misses is not None and cold_misses != expected_cold_misses:
    fail(f"{workload}/{variant}: cold_misses={cold_misses} != expected {expected_cold_misses}")
  if expected_warm_or_shared is not None and (warm_hits + shared_installs) != expected_warm_or_shared:
    fail(
      f"{workload}/{variant}: warm_hits({warm_hits})+shared_installs({shared_installs}) "
      f"!= expected {expected_warm_or_shared}"
    )

  vme_summary = _summarize_vme_edges(rows, instances)
  if vme_summary["m_fires"] <= 0:
    fail(f"{workload}/{variant}: zero physical VME MAC fires observed in edges.jsonl")
  obs_edges = last - first + 1

  # The interior can include a second Context's cold install. It is not a warm-only sample.
  steady_window: dict[str, Any] | None = None
  if isinstance(wave_windows, list) and len(wave_windows) >= 3:
    interior = wave_windows[1:-1]
    s_first = uint(interior[0], "admission_edge", 32)
    s_last = max(uint(w, "final_l2_ack_edge", 32) for w in interior)
    s_blocks = sum(uint(w, "blocks", 32) for w in interior)
    s_macs = sum(uint(w, "useful_macs") for w in interior)
    if not (first <= s_first <= s_last <= last):
      fail(f"{workload}/{variant}: steady_window [{s_first}..{s_last}] outside [{first}..{last}]")
    s_edges = s_last - s_first + 1
    steady_window = {
      "interior_waves": len(interior),
      "interior_blocks": s_blocks,
      "first_edge": s_first,
      "last_edge": s_last,
      "edges": s_edges,
      "useful_macs": s_macs,
      "effective_macs_per_edge": round(s_macs / s_edges, 6),
    }

  return {
    "schema": WORKLOAD_REPORT_SCHEMA,
    "verdict": "PASS",
    "workload": workload,
    "variant": variant,
    "target": target_name,
    "instances": instances,
    "diagnostic_only": diagnostic_only,
    "threshold_evaluated": False,
    "perf_verdict": "facts_only",
    "perf_reason": "CU_NO_REGISTERED_THRESHOLD",
    "first_edge": first,
    "last_edge": last,
    "observation_window_edges": obs_edges,
    "admission_edge": adm_edge,
    "final_l2_ack_edge": ack_edge,
    "task_window_edges": task_window_edges,
    "group_cycles": uint(services, "cycles", 32),
    "retirements": expected_retirements,
    "useful_macs": useful_macs,
    "effective_macs_per_task_edge": round(useful_macs / task_window_edges, 6),
    "effective_macs_per_observation_edge": round(useful_macs / obs_edges, 6),
    "program_residency": {
      "cold_misses": cold_misses,
      "warm_hits": warm_hits,
      "shared_installs": shared_installs,
    },
    "wave_windows": wave_windows,
    "steady_window": steady_window,
    "vme_edges": vme_summary,
    "outputs_sha256": expected_digests,
    "frozen_rtl_bug_witness": [],
    "edges_sha256": _sha(passive / "edges.jsonl"),
    "retirements_sha256": _sha(passive / "retirements.jsonl"),
  }


def _inflight_spans(paired_uops: list[dict[str, Any]]) -> list[tuple[int, int]]:
  """Union of the closed, identity-matched issue/return intervals, not a compute-time estimate."""
  intervals = sorted((uop["issue_edge"], uop["return_edge"]) for uop in paired_uops)
  spans: list[tuple[int, int]] = []
  for lo, hi in intervals:
    if not spans or lo > spans[-1][1] + 1:
      spans.append((lo, hi))
    elif hi > spans[-1][1]:
      spans[-1] = (spans[-1][0], hi)
  return spans


def grade_rvv_steady_4k(
  normal: Path,
  passive: Path,
  *,
  expected_cases: Mapping[int, Rvv4kCase],
  programs: Mapping[int, tuple[int, bytes]],
  expected_identity: Mapping[str, Any],
  slot_freezes: Mapping[int, Mapping[str, Any]],
  target_name: str = "cu_c2_n3",
  require_distinct_dual: bool = False,
  rvv_service_variant: str = AUTHORIZED_RVV_VARIANT,
  threshold_evaluated: bool = False,
  design_only: bool = False,
) -> dict[str, Any]:
  """Grade paired normal/passive 4096-elem `rvv_steady` on C (`cu_c2_n3`) + T011 Phase A attribution."""
  enforce_facts_only(
    rvv_service_variant=rvv_service_variant,
    threshold_evaluated=threshold_evaluated,
    design_only=design_only,
  )
  manifests: list[dict[str, Any]] = []
  windows: list[dict[str, Any]] = []
  for path, mode in ((normal, "normal"), (passive, "passive")):
    manifest = _load_json_strict(path / "manifest.json")
    window = _load_json_strict(path / "window.json")
    if manifest.pop("mode", None) != mode or manifest.get("schema") != PURE_IDENTITY_SCHEMA:
      raise CaptureError("input_error", f"wrong rvv_steady manifest identity in {mode}")
    if window.get("closed") is not True or window.get("incomplete") is not None:
      raise CaptureError("INCOMPLETE", f"{mode} rvv_steady run has no closed window")
    for ctx in expected_cases:
      label = f"ctx{ctx}_Y"
      out_path = path / f"{label}.bin"
      if not out_path.is_file() or window["outputs"].get(label) != _sha(out_path):
        fail(f"{mode}: missing or mismatched {label}.bin")
    manifests.append(manifest)
    windows.append(window)

  n_nonce, p_nonce = manifests[0].pop("nonce", None), manifests[1].pop("nonce", None)
  if not n_nonce or not p_nonce or n_nonce == p_nonce or manifests[0] != manifests[1]:
    raise CaptureError(
      "input_error", "rvv_steady normal/passive runs are not distinct identical-config runs"
    )
  expected_stripped = dict(expected_identity)
  expected_stripped.setdefault("schema", PURE_IDENTITY_SCHEMA)
  expected_stripped["admissions"] = windows[1]["admissions"]
  if manifests[1] != expected_stripped:
    raise CaptureError("input_error", "rvv_steady manifest differs from expected run identity")
  if windows[0] != windows[1] or _sha(normal / "retirements.jsonl") != _sha(passive / "retirements.jsonl"):
    fail("passive probe perturbed rvv_steady execution window, outputs, flags, or retirements")
  if (normal / "services.json").read_bytes() != (passive / "services.json").read_bytes():
    fail("passive probe perturbed rvv_steady services.json")

  window = windows[1]
  services = _load_json_strict(passive / "services.json")
  first_edge = uint(window, "first_edge", 32)
  last_edge = uint(window["status"]["0"], "posedge_count", 32)
  task_win = services.get("task_window")
  if not isinstance(task_win, dict):
    raise CaptureError("INCOMPLETE", "rvv_steady missing task_window L2-ACK edge mapping")
  adm_edge = uint(task_win, "admission_edge", 32)
  ack_edge = uint(task_win, "final_l2_ack_edge", 32)
  if not (1 <= first_edge <= adm_edge <= ack_edge <= last_edge):
    fail(
      f"rvv_steady task window [{adm_edge}..{ack_edge}] outside observation window "
      f"[{first_edge}..{last_edge}]"
    )
  task_window_edges = ack_edge - adm_edge + 1
  if uint(task_win, "task_window_edges", 32) != task_window_edges:
    fail("rvv_steady task window length disagrees with admission and L2 ACK")

  admitted: dict[int, tuple[int, int]] = {}
  for adm in window["admissions"]:
    owner = adm["owner"]
    ctx, gen = uint(owner, "ctx_slot", 1), uint(owner, "ctx_generation", 16)
    if ctx in admitted or ctx not in expected_cases:
      fail("unexpected or duplicate rvv_steady admitted Context")
    admitted[ctx] = (ctx, gen)
  if set(admitted) != set(expected_cases):
    fail("admitted rvv_steady Contexts differ from scheduled cases")

  # Full-trace passive rvv_service.jsonl + rvv_falu_uop.jsonl + retirements.jsonl 1-to-1 binding
  svc_path = passive / "probe/rvv_service.jsonl"
  svc_header, svc_rows = read_service(svc_path)
  svc_attr = attribute_rvv_service(svc_rows, svc_header)
  last_grant = svc_attr["return"]["last_grant_edge"]
  if svc_attr["first_edge"] < adm_edge or svc_attr["last_edge"] > ack_edge or last_grant > ack_edge:
    fail("rvv_steady Task window truncates FALU dispatch, return or final ROB grant")
  rs_lanes: int = svc_header["rs_lanes"]
  retire_rows = _read_retirements_raw(
    passive / "retirements.jsonl", first_edge=first_edge, last_edge=last_edge
  )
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
    admitted=admitted,
    first_edge=first_edge,
    last_edge=last_edge,
  )

  # Different forms can retire together. Counting them does not partition elapsed time.
  forms_by_ctx: dict[int, Counter[str]] = {ctx: Counter() for ctx in expected_cases}
  flags_by_ctx: dict[int, int] = dict.fromkeys(expected_cases, 0)
  retired_vse: dict[int, set[tuple[int, int, int, int, int]]] = {ctx: set() for ctx in expected_cases}
  retire_pcs: dict[str, Counter[int]] = defaultdict(Counter)
  retire_edges: Counter[str] = Counter()
  last_retire_edge: dict[str, int] = {}
  for edge, r in retire_rows:
    ctx = r["ctx_slot"]
    if ctx not in admitted or r["ctx_generation"] != admitted[ctx][1]:
      fail(f"rvv_steady retirement from unadmitted owner (ctx={ctx}, gen={r['ctx_generation']})")
    text_base, text = programs[ctx]
    pc = r["pc"]
    off = pc - text_base
    if off < 0 or off + 4 > len(text) or struct.unpack_from("<I", text, off)[0] != r["instruction"]:
      fail(f"ctx{ctx}: rvv_steady retirement PC/instruction differs from sealed ELF text")
    if r["flags_valid"]:
      flags_by_ctx[ctx] |= r["fflags"] & 0x1F
    form = decode_form(r["instruction"])
    if form is not None:
      forms_by_ctx[ctx][form] += 1
      if form in ("vse16.v", "vse16.v.masked"):
        retired_vse[ctx].add((ctx, r["ctx_generation"], r["op_seq"], r["subop_id"], pc))
    key = form or "other"
    retire_pcs[key][pc] += 1
    if last_retire_edge.get(key) != edge:
      retire_edges[key] += 1
      last_retire_edge[key] = edge

  # Frame-store byte-enable guard
  try:
    sidecar = store_guard.parse_sidecar(passive / "probe")
  except store_guard.ProbeSidecarError as exc:
    raise CaptureError("INCOMPLETE", f"invalid rvv_steady issue_raw sidecar: {exc}") from exc

  if require_distinct_dual:
    c0, c1 = expected_cases[0], expected_cases[1]
    if (
      c0.input_bytes == c1.input_bytes
      or c0.expected_output_bytes == c1.expected_output_bytes
      or c0.rvv_flags_delta == c1.rvv_flags_delta
    ):
      fail("rvv_steady dual Contexts require distinct inputs, outputs, and RVV flags")

  per_context: dict[str, Any] = {}
  total_out_elems = 0
  total_falu_elems = 0
  window_flags = {int(f["ctx_slot"]): f for f in events(window, "flags")}
  for ctx, case in sorted(expected_cases.items()):
    actual = (passive / f"ctx{ctx}_Y.bin").read_bytes()
    if actual != case.expected_output_bytes:
      fail(f"ctx{ctx}: rvv_steady 4K output bytes differ from independent C049 oracle")
    if flags_by_ctx[ctx] != case.rvv_flags_delta or window_flags[ctx]["rvv"] != case.rvv_flags_delta:
      fail(f"ctx{ctx}: rvv_steady 4K RVV flags differ from C049 oracle")
    obs_w = {k: forms_by_ctx[ctx].get(k, 0) for k in case.witness}
    if obs_w != case.witness:
      fail(f"ctx{ctx}: rvv_steady witness counts {obs_w} != {case.witness}")
    owner_writes = [w for w in sidecar.writes if (w.ctx_slot, w.ctx_generation) == admitted[ctx]]
    dtcm_origin, _ = store_guard.frame_geometry(slot_freezes[ctx])
    out_off = case.frame["out_offset"]
    out_ext = len(case.expected_output_bytes)
    guard_errs, _ = store_guard.verify_store_enables(
      owner_writes,
      owner=admitted[ctx],
      out_offset=out_off,
      out_extent=out_ext,
      declared_ranges=store_guard.declared_ranges_for("add", case.n, out_off),
      frame_base_expected=store_guard.frame_base_origin(dtcm_origin),
    )
    if guard_errs:
      fail(f"ctx{ctx}: rvv_steady Frame-store guard failed: {guard_errs[:3]}")
    if {w.store_key for w in owner_writes} != retired_vse[ctx]:
      fail(f"ctx{ctx}: rvv_steady issue_raw stores != retired vse16")
    hw_falu = uop_binding["eff_elems_by_ctx"][ctx]
    if hw_falu != 2 * case.n:
      fail(f"ctx{ctx}: hardware FALU active elements {hw_falu} != {2 * case.n}")
    total_out_elems += case.n
    total_falu_elems += hw_falu
    per_context[str(ctx)] = {
      "case": case.name,
      "n": case.n,
      "output_sha256": hashlib.sha256(actual).hexdigest(),
      "rvv_flags": flags_by_ctx[ctx],
      "witness_counts": obs_w,
      "falu_effective_elements": hw_falu,
    }

  # The full stream is contiguous from edge 1 and _bind_service_uops_to_retirements
  # matched both endpoints to q/u. Include stalled offers even when no uop is in flight.
  inflight_spans = _inflight_spans(uop_binding["paired_uops"])
  inflight_rows = (svc_rows[i] for lo, hi in inflight_spans for i in range(lo - 1, hi))
  task_rows = (svc_rows[i] for i in range(adm_edge - 1, ack_edge))
  obs_edges = last_edge - first_edge + 1
  svc_edges = svc_attr["window_edges"]
  full_hist = svc_attr["issue"]["issue_histogram"]
  full_dual = full_hist[2] if len(full_hist) > 2 else 0
  return {
    "schema": RVV_4K_REPORT_SCHEMA,
    "verdict": "PASS",
    "workload": "rvv_steady",
    "target": target_name,
    "contexts": len(expected_cases),
    "rvv_service_variant": AUTHORIZED_RVV_VARIANT,
    "threshold_evaluated": False,
    "perf_verdict": "facts_only",
    "perf_reason": "CU_NO_REGISTERED_THRESHOLD",
    "first_edge": first_edge,
    "last_edge": last_edge,
    "observation_window_edges": obs_edges,
    "admission_edge": adm_edge,
    "final_l2_ack_edge": ack_edge,
    "task_window_edges": task_window_edges,
    "service_window_edges": svc_edges,
    "useful_output_elements": total_out_elems,
    "falu_effective_elements": total_falu_elems,
    "useful_elements_per_task_edge": round(total_out_elems / task_window_edges, 6),
    "useful_elements_per_observation_edge": round(total_out_elems / obs_edges, 6),
    "useful_elements_per_service_edge": round(total_out_elems / svc_edges, 6),
    "falu_effective_elements_per_service_edge": round(total_falu_elems / svc_edges, 6),
    "full_window_dual_falu_issue_edges": full_dual,
    "full_window_rvv_service": svc_attr,
    "t011_bottleneck_attribution": {
      "inflight_spans": [[lo, hi] for lo, hi in inflight_spans],
      "inflight_handshakes": handshake_counts(inflight_rows, svc_header),
      "task_handshakes": handshake_counts(task_rows, svc_header),
      "wait_causes_additive": False,
      "retired_by_form": {
        name: {
          "retired_insns": counts.total(),
          "distinct_retire_edges": retire_edges[name],
          "by_pc": {str(pc): count for pc, count in counts.items()},
        }
        for name, counts in retire_pcs.items()
      },
      "unmeasured_costs": {
        "scalar_widen_cycles": None,
        "lsu_and_bridge_wait_cycles": None,
        "control_and_mfe_wait_cycles": None,
        "reason": "Retirement PCs and FALU intervals do not distinguish LSU, scalar and control waits.",
      },
    },
    "per_context": per_context,
    "rvv_service_sha256": _sha(svc_path),
    "rvv_falu_uop_sha256": _sha(uop_path),
    "issue_raw_sha256": sidecar.sha256,
    "retirements_sha256": _sha(passive / "retirements.jsonl"),
  }


def grade_fused_comparison(
  *,
  nonfused_a: dict[str, Any],
  fused_b: dict[str, Any],
  fused_c: dict[str, Any],
  expected_y_sha256: str,
  threshold_evaluated: bool = False,
  design_only: bool = False,
) -> dict[str, Any]:
  """Cross-verify bit-identical Y and exact extra L2 bytes/tasks across A (non-fused), B, and C."""
  enforce_facts_only(threshold_evaluated=threshold_evaluated, design_only=design_only)
  if nonfused_a["y_sha256"] != expected_y_sha256:
    fail("fused/A: non-fused combined Y digest differs from independent C047 oracle")
  if fused_b["outputs_sha256"]["Y"] != expected_y_sha256:
    fail("fused/B: fused Y digest differs from independent C047 oracle")
  if fused_c["outputs_sha256"]["ctx0_Y"] != expected_y_sha256:
    fail("fused/C: fused Y digest differs from independent C047 oracle")
  a_tasks = int(nonfused_a["total_tasks"])
  a_l2_bytes = int(nonfused_a["total_l2_bytes"])
  fused_l2_bytes = 3072 + 3072 + 1536  # A + B + Y = 7,680 B
  if a_tasks != 6 or a_l2_bytes != fused_l2_bytes + 3072:
    fail(f"fused/A accounting mismatch: tasks={a_tasks} (expected 6), l2_bytes={a_l2_bytes}")
  a_edges = int(nonfused_a["combined_task_window_edges"])
  b_edges = int(fused_b["task_window_edges"])
  c_edges = int(fused_c["task_window_edges"])
  return {
    "schema": FUSED_COMPARE_SCHEMA,
    "verdict": "PASS",
    "workload": "fused",
    "threshold_evaluated": False,
    "perf_verdict": "facts_only",
    "perf_reason": "CU_NO_REGISTERED_THRESHOLD",
    "shared_y_sha256": expected_y_sha256,
    "useful_macs": 24576,
    "l2_traffic_accounting": {
      "fused_l2_bytes": fused_l2_bytes,
      "nonfused_a_l2_bytes": a_l2_bytes,
      "extra_l2_bytes_on_a": a_l2_bytes - fused_l2_bytes,
      "extra_l2_traffic_pct": round(100.0 * (a_l2_bytes - fused_l2_bytes) / fused_l2_bytes, 2),
      "fused_tasks": 1,
      "nonfused_a_tasks": a_tasks,
      "extra_tasks_on_a": a_tasks - 1,
    },
    "variants": {"A_nonfused": nonfused_a, "B_fused": fused_b, "C_fused": fused_c},
    "speedup_vs_nonfused_a_task_window": {
      "B_vs_A": round(a_edges / b_edges, 6),
      "C_vs_A": round(a_edges / c_edges, 6),
      "C_vs_B": round(b_edges / c_edges, 6),
    },
  }


def grade_dual_contention_comparison(
  *,
  variants: Mapping[str, dict[str, Any]],
  expected_ctx0_sha: str,
  expected_ctx1_sha: str,
  threshold_evaluated: bool = False,
  design_only: bool = False,
) -> dict[str, Any]:
  """Cross-verify bit-identical ctx0 & ctx1 outputs/flags across A, B, pool_control, and C."""
  enforce_facts_only(threshold_evaluated=threshold_evaluated, design_only=design_only)
  required = ("A", "B", "pool_control", "C")
  if set(variants) != set(required):
    fail(f"dual_contention missing variants: expected {required}, got {sorted(variants)}")
  summary: dict[str, Any] = {}
  for name in required:
    v = variants[name]
    if v["ctx0_y_sha256"] != expected_ctx0_sha or v["ctx1_y_sha256"] != expected_ctx1_sha:
      fail(f"dual_contention/{name}: ctx0 or ctx1 output digest differs from w5_matmul_dual.yaml oracle")
    summary[name] = {
      "target": v["target"],
      "ctx0_task_window_edges": v["ctx0_task_window_edges"],
      "ctx1_task_window_edges": v["ctx1_task_window_edges"],
      "dual_task_window_edges": v["dual_task_window_edges"],
      "dual_vs_sum_single_ratio": round(
        v["dual_task_window_edges"] / (v["ctx0_task_window_edges"] + v["ctx1_task_window_edges"]), 6
      ),
      "effective_macs_per_dual_edge": round(16384 / v["dual_task_window_edges"], 6),
      "multi_vme_concurrent_edges": v.get("multi_vme_concurrent_edges", 0),
    }
  a_dual = summary["A"]["dual_task_window_edges"]
  for name in required:
    summary[name]["dual_speedup_vs_A"] = round(a_dual / summary[name]["dual_task_window_edges"], 6)
  return {
    "schema": DUAL_COMPARE_SCHEMA,
    "verdict": "PASS",
    "workload": "dual_contention",
    "threshold_evaluated": False,
    "perf_verdict": "facts_only",
    "perf_reason": "CU_NO_REGISTERED_THRESHOLD",
    "shared_ctx0_y_sha256": expected_ctx0_sha,
    "shared_ctx1_y_sha256": expected_ctx1_sha,
    "useful_macs_total": 16384,
    "summary": summary,
    "variants": dict(variants),
  }
