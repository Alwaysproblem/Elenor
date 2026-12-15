"""Independent CU workload oracles, facts-only cold/warm evaluation and RVV supply checks.

Only post-ACK real outputs count as completed work. The separate v1 gate and
the original raw RVV supply diagnostic do not confer performance authority.
"""

from __future__ import annotations

import hashlib
import re
import struct
import sys
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hardware.coral_nexus.verification.checkers.cu_edges_check import (
  CaptureError,
  events,
  fail,
  iter_pair_rows,
  owner_key,
  read_pair_window,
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

if TYPE_CHECKING:
  from hardware.coral_nexus.verification.checkers.cu_workload_plan import WorkloadRow
  from hardware.coral_nexus.verification.checkers.cu_workload_run import PreparedRow
  from pipeline_validator.package import LoadedPackage

REPO_ROOT = Path(__file__).resolve().parents[4]
H = REPO_ROOT / "hardware/coral_nexus"
ORACLE_DIR = H / "verification/oracle"
W5_MATMUL_SMOKE = H / "verification/scenarios/w5_matmul_smoke.yaml"
W5_MATMUL_DUAL = H / "verification/scenarios/w5_matmul_dual.yaml"

WORKLOAD_REPORT_SCHEMA = "cn_cu_workload_report/v2"
RVV_4K_REPORT_SCHEMA = "cn_cu_rvv_steady_4k/v2"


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
  programs: Mapping[str, LoadedPackage] | None = None,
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
  arch_only = {key for key, wid in owners.items() if expected_by_wave[wid].get("rvv_only")}
  if (
    owners.keys() != waves.keys()
    or claims.keys() != owners.keys()
    or snapshots.keys() != owners.keys() - arch_only
  ):
    fail(f"{label}: wave, VME snapshot or architectural owners differ from admissions")

  # Services are producer summaries. Derive the architectural value from
  # actual retired deltas, including owners with no flags-valid instruction.
  retired: dict[tuple[int, int], int] = {}
  count = 0
  sequences: Counter[tuple[int, int]] = Counter()
  for _, rec in iter_retirements_raw(run_dir / "retirements.jsonl", first_edge=first, last_edge=last):
    key = rec["ctx_slot"], rec["ctx_generation"]
    if key not in owners or rec["trap"] or rec["replace_fflags"]:
      fail(f"{label}: unexpected retirement or flag replacement for owner={key}")
    if programs is not None:
      image = programs[owners[key]]
      offset = rec["pc"] - image.view["image"]["link_layout"]["text_base"]
      if (
        rec["op_seq"] != sequences[key]
        or offset < 0
        or offset % 4
        or offset + 4 > len(image.text)
        or struct.unpack_from("<I", image.text, offset)[0] != rec["instruction"]
      ):
        fail(f"{label}: retirement order or ELF text mismatch for {owners[key]}")
      sequences[key] += 1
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
    if owner in arch_only:
      if exp_vme:
        fail(f"{label}/{wid}: a pure RVV program cannot have VME flags")
      continue
    obs_vme, obs_rvv = uint(snapshots[owner], "vme", 5), uint(snapshots[owner], "rvv", 5)
    if obs_vme != exp_vme or obs_rvv != exp_rvv:
      mismatches.append(
        f"{label}/{wid} owner={owner}: snapshot window.flags (vme={obs_vme}, rvv={obs_rvv}) "
        f"!= oracle (vme={exp_vme}, rvv={exp_rvv})"
      )
  if mismatches:
    fail("; ".join(mismatches))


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
    admitted=set(admitted.values()),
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


def _dma_order(prepared: PreparedRow, services: dict) -> list[dict]:
  """Match real Group submissions to recompiled operations. Group cycles stay in their own timebase."""
  from pipeline_validator.execution_ir import ExecGroupActionOp
  from pipeline_validator.runtime.relocation import relocate_task

  kinds = {ExecGroupActionOp.DMA_PREFETCH: "dma.prefetch", ExecGroupActionOp.DMA_STORE: "dma.store"}
  planned = {}
  # A fresh TileGroup.load_task uses launch 0 of device slot 0. Apply only
  # compiler-listed relocations, including the event ids on prefetch and store.
  launched = relocate_task(prepared.entry, prepared.program.relocations, "s0l0_", 0)
  for action in launched.actions:
    if action.op in kinds:
      transfer = action.args[1]
      planned[action.dst] = (kinds[action.op], transfer.src.base, transfer.dst.base, transfer.bytes)
  issued = []
  last = 0
  for event in events(services, "group_dma"):
    start = uint(event, "group_cycle")
    if not last <= start <= services["cycles"] or planned.pop(event["event"], None) != (
      event["op"],
      event["src"],
      event["dst"],
      uint(event, "bytes"),
    ):
      fail("Group DMA submission differs from the sealed schedule")
    last = start
    if event["op"] == "dma.prefetch":
      issued.append(event)
  if planned:
    raise CaptureError("INCOMPLETE", "missing Group DMA submissions")
  row = prepared.row
  if row.prefetch:
    indices = {w.wave_id: i for i, w in enumerate(row.waves)}
    expected = [f"sw{indices[wid]}v{side}" for wid in row.prefetch for side in (0, 1)]
    if [evt["dst"] for evt in issued] != expected:
      fail("measured dense prefetch order differs from the selected control")
  return issued


def _verify_snapshots(prepared: PreparedRow, window: dict, boundary: dict) -> None:
  from hardware.coral_nexus.verification.checkers.cu_regrade import same_json

  keys = {owner_key(ad["owner"])[1:3]: ad["owner"]["task_key"] for ad in events(window, "admissions")}
  rosters = _indexed_by_owner(boundary, "wave_windows")
  for pair, event in _indexed_by_owner(window, "flags").items():
    if pair not in keys or not same_json(event["task_key"], keys[pair]):
      fail("flags snapshot belongs to a different Task")
    wave = rosters[pair]
    if event["flags_valid"] is not True or event["vme_valid"] is not True:
      raise CaptureError("INCOMPLETE", "invalid native twin-ledger snapshot")
    if not wave["admission_edge"] <= uint(event, "edge_ordinal") <= window["status"]["0"]["posedge_count"]:
      fail("flags snapshot outside its workload session")
    p = wave["program"]
    if (
      uint(event, "program_id"),
      uint(event, "program_version"),
      event["package_hash"],
      uint(event, "program_epoch"),
      uint(event, "slot_address"),
    ) != (p["program_id"], p["version"], p["package_hash"], p["epoch"], p["slot"]):
      fail(f"{prepared.row.name}: flags snapshot has a foreign slot, package or epoch")


def _matrix_work(prepared: PreparedRow, passive: Path, window: dict, boundary: dict) -> dict:
  from hardware.coral_nexus.verification.checkers.cu_edges_check import read_r5_entry
  from hardware.coral_nexus.verification.checkers.cu_execution_check import _store_masks
  from hardware.coral_nexus.verification.checkers.cu_workload_pe import grade_mac_rows

  n = prepared.target["capabilities"]["physical_instance_count"]
  tail = prepared.row.workload == "short_tail"
  bases = {}

  def rows():
    for r in iter_pair_rows(passive, window, instances=n):
      if tail and r["instance"] == 0:
        for ent in events(r, "entries"):
          pair = owner_key(ent["owner"])[1:3]
          if pair in bases:
            fail("duplicate short-tail Frame entry")
          bases[pair] = uint(ent, "frame_base")
      yield r

  measured = grade_mac_rows(
    rows(),
    window,
    waves=list(prepared.row.waves),
    packages=prepared.images,
    progress=prepared.progress,
    passive=passive,
    target=prepared.target,
    boundary=boundary,
  )
  if tail:
    _, writes = read_r5_entry(
      passive / "probe/r5_entry.jsonl", instances=n, last_edge=window["status"]["0"]["posedge_count"]
    )
    grouped = _indexed_by_owner(boundary, "wave_windows")
    if bases.keys() != grouped.keys():
      fail("missing or foreign short-tail Frame placement")
    stores: dict[tuple[int, int], list[dict]] = defaultdict(list)
    for beat in writes:
      stores[beat["ctx_slot"], beat["ctx_generation"]].append(beat)
    if stores.keys() != bases.keys():
      fail("short-tail output writes do not cover exactly the admitted Tasks")
    for (c, g), base in bases.items():
      _store_masks(
        stores[c, g],
        prepared.progress["A"]["vector_stores"],
        {c: base},
        {c: g},
        prepared.images["A"].view["image"]["link_layout"]["text_base"],
      )
    measured["frame_store_bytes"] = sum(
      x["enables"].bit_count()
      for pair, beats in stores.items()
      if not grouped[pair]["warmup"]
      for x in beats
    )
  return measured


def _vector_service(prepared: PreparedRow, passive: Path, window: dict, boundary: dict) -> dict:
  """Join uops to full owners, but credit each final Y element once (not once per FALU operation)."""
  from hardware.coral_nexus.verification.checkers.rvv_widen_check import widened_add

  owners = _indexed_by_owner(boundary, "wave_windows")
  first = uint(window, "first_edge", 32)
  last = uint(window["status"]["0"], "posedge_count", 32)
  header, rows = read_service(passive / "probe/rvv_service.jsonl")
  attr = attribute_rvv_service(rows, header)
  _, uops = _read_falu_uop_stream(
    passive / "probe/rvv_falu_uop.jsonl", expected_rs_lanes=header["rs_lanes"], expected_last_edge=last
  )
  raw = _read_retirements_raw(passive / "retirements.jsonl", first_edge=first, last_edge=last)
  joined = _bind_service_uops_to_retirements(
    rows, header, attr, uops, raw, admitted=set(owners), first_edge=first, last_edge=last
  )
  totals: Counter[tuple[int, int]] = Counter()
  issued: Counter[int] = Counter()
  for uop in joined["paired_uops"]:
    pair = uop["ctx_slot"], uop["ctx_generation"]
    w = owners[pair]
    if not w["admission_edge"] <= uop["issue_edge"] < uop["return_edge"] <= w["final_l2_ack_edge"]:
      fail("FALU operation outside its owner's measured window")
    totals[pair] += uop["active_elems"]
    if not w["warmup"]:
      issued[uop["issue_edge"]] += 1
  counts = {}
  pure = prepared.row.workload == "rvv_steady"
  if pure:
    try:
      sidecar = store_guard.parse_sidecar(passive / "probe")
    except store_guard.ProbeSidecarError as exc:
      raise CaptureError("INCOMPLETE", f"rvv Frame store evidence: {exc}") from exc
    forms: dict[tuple[int, int], Counter[str]] = defaultdict(Counter)
    retired = set()
    for _, inst in raw:
      key = inst["ctx_slot"], inst["ctx_generation"]
      form = decode_form(inst["instruction"])
      if form:
        forms[key][form] += 1
      if form == "vse16.v":
        retired.add((*key, inst["op_seq"], inst["subop_id"], inst["pc"]))
    if {s.store_key for s in sidecar.writes} != retired:
      fail("Frame writes differ from the retired 4K stores")
  for pair, wave in owners.items():
    if pure:
      case = widened_add(rvv_steady_4k_case(pair[0]))
      if any(forms[pair][k] != count for k, count in case.witness.items()):
        fail(f"{pair}: incomplete 4K widening/add sequence")
      offset = case.frame["out_offset"]
      origin = prepared.images["A"].view["image"]["link_layout"]["data_base"]
      errors, _ = store_guard.verify_store_enables(
        [w for w in sidecar.writes if (w.ctx_slot, w.ctx_generation) == pair],
        owner=pair,
        out_offset=offset,
        out_extent=len(case.expected_output_bytes),
        declared_ranges=store_guard.declared_ranges_for("add", case.n, offset),
        frame_base_expected=store_guard.frame_base_origin(origin),
      )
      if errors:
        fail(f"{pair}: 4K Frame byte enables: {errors[:2]}")
      expected = 2 * case.n
    else:
      expected = 3 * 768  # matrix drain, VFMAX, final narrow
    if totals[pair] != expected:
      fail(f"{pair}: active arithmetic elements do not match workload")
    if not wave["warmup"]:
      counts[wave["wave_id"]] = totals[pair]
  return {
    "active_arithmetic_by_wave": counts,
    "issue_edges": len(issued),
    "dual_issue_edges": sum(n == 2 for n in issued.values()),
    "including_priming": attr,
  }


def grade_envelope(prepared: PreparedRow, dest: Path) -> tuple[dict, dict]:
  """Authenticate the pair, retirements, W1 boundary and outputs before workload-specific PE grading."""
  from hardware.coral_nexus.verification.checkers.cu_regrade import same_json
  from hardware.coral_nexus.verification.checkers.cu_workload_boundary_check import grade_boundary
  from pipeline_validator.cosim.cu_tasks import check_task_events

  enforce_facts_only()
  row = prepared.row
  normal, passive = dest / "normal", dest / "passive"
  window = read_pair_window(normal, passive)
  runs = {}
  for p in (normal, passive):
    manifest = _load_json_strict(p / "manifest.json")
    nonce = manifest.pop("nonce")
    if not isinstance(nonce, str) or not re.fullmatch("[0-9a-f]{32}", nonce):
      raise CaptureError("input_error", "invalid workload session nonce")
    runs[p.name] = nonce
    if not same_json(manifest, prepared.identity | {"mode": p.name, "admissions": window["admissions"]}):
      raise CaptureError(
        "input_error", f"{p.name}: session differs from authorized input or selected program"
      )
  if _sha(normal / "services.json") != _sha(passive / "services.json"):
    fail("passive run changed Group events or architectural records")
  services = _load_json_strict(passive / "services.json")
  status = window["status"]["0"]
  if (
    services["residual_pending"] != []
    or services["unclosed"] != []
    or any(
      uint(status, k)
      for k in (
        "accepted_but_unreturned_credit",
        "staged_pending",
        "message_seq_gap_seen",
        "proto_err",
        "fatal_code",
      )
    )
    or uint(status, "setup_total") != uint(status, "setup_committed")
    or not status["setup_total"]
  ):
    raise CaptureError("INCOMPLETE", "unclosed link, setup or terminal obligations")
  if services["faults"] != [] or uint(services, "cycles") != uint(window, "group_end_cycle"):
    fail("Group fault or inconsistent service duration")
  submissions = _dma_order(prepared, services)
  admissions = {}
  for record in events(window, "admissions"):
    owner = owner_key(record["owner"])
    admissions[owner[1], owner[2]] = record
  check_task_events(events(services, "task_events"), admissions)
  boundary = grade_boundary(
    normal,
    passive,
    waves=list(row.waves),
    packages=prepared.images,
    workload=row.workload,
    temperature=row.temperature,
    steady_exclusions=(4, 4) if row.workload == "dense_steady" else None,
  )
  _verify_snapshots(prepared, window, boundary)
  expected = {
    w.wave_id: {
      "dispatch_ordinal": i,
      "ctx_slot": w.ctx,
      "vme": w.case.vme_flags,
      "rvv": w.case.rvv_flags,
      "rvv_only": int(w.input_from is not None or row.workload == "rvv_steady"),
    }
    for i, w in enumerate(row.waves)
  }
  verify_wave_flags(
    label=row.name,
    expected_by_wave=expected,
    run_dir=passive,
    window=window,
    services={**services, "wave_windows": boundary["wave_windows"]},
    programs={w.wave_id: prepared.images[w.slot] for w in row.waves},
  )
  if row.cu:
    instructions = sum(sum(prepared.progress[w.slot]["effective_forms"].values()) for w in row.waves)
    if instructions != services["retirements"]:
      fail("dynamic retirement count differs from loaded programs")
  measured_outputs = {}
  y = hashlib.sha256()
  nbytes = 0
  internal = {w.input_from for w in row.waves if w.input_from is not None}
  if set(window["outputs"]) != {w.wave_id for w in row.waves} - internal:
    fail("wrong final output roster")
  for w in row.waves:
    if w.wave_id in internal:
      continue
    actual = (passive / f"{w.wave_id}.bin").read_bytes()
    if actual != w.case.outputs["Y"]:
      fail(f"{row.name}/{w.wave_id}: final Y differs from the independent oracle")
    if not w.warmup:
      measured_outputs[w.wave_id] = window["outputs"][w.wave_id]
      y.update(actual)
      nbytes += len(actual)
  work = sum(w.case.useful_macs for w in row.measured)
  return {
    "schema": WORKLOAD_REPORT_SCHEMA,
    "workload": row.workload,
    "row": row.name,
    "variant": row.variant,
    "target": row.target,
    "temperature": row.temperature,
    "threshold_evaluated": False,
    "e3": "NOT_EVALUATED",
    "perf_verdict": "facts_only",
    "runs": runs,
    "batch": prepared.identity["scenario"]["batch"],
    "group_cycles": services["cycles"],
    "observation_window_edges": status["posedge_count"] - window["first_edge"] + 1,
    "useful_macs": work,
    "useful_output_elements": nbytes // 2,
    "final_y_sha256": y.hexdigest(),
    "outputs_sha256": measured_outputs,
    "useful_elements_per_task_edge": [nbytes // 2, boundary["task_window_edges"]],
    "prefetch_submissions": submissions,
    "flags": window["flags"],
    "architectural_flags": services["arch_retire_rvv_flags"],
    **boundary,
  }, window


def grade_workload(prepared: PreparedRow, dest: Path) -> dict[str, Any]:
  """Reconstruct one complete normal/passive row. No runner result enters the calculation."""
  report, window = grade_envelope(prepared, dest)
  row = prepared.row
  passive = dest / "passive"
  if row.cu:
    report["vme_edges"] = _matrix_work(prepared, passive, window, report)
    if report["vme_edges"]["useful_macs"] != report["useful_macs"]:
      fail("PE evidence differs from registered work")
  elif row.variant == "A":
    report["vme_edges"] = {"status": "N/A", "reason": "legacy A does not export CU PE observations"}
  if row.workload == "rvv_steady" or (row.workload == "fused" and row.cu):
    report["rvv_service"] = _vector_service(prepared, passive, window, report)
  report["verdict"] = "PASS"
  return report


def _same_outputs(reports: Mapping[str, dict], name: str) -> str:
  digests = {row["final_y_sha256"] for row in reports.values()}
  if len(digests) != 1:
    fail(f"{name}: final Y comparison mixed work or output order")
  return digests.pop()


def _dense_comparison(reports: Mapping[str, dict]) -> dict:
  fingerprint = _same_outputs(reports, "dense_steady")
  for name, r in reports.items():
    steady = r["steady_window"]
    if (
      r["useful_macs"] != 1048576
      or r["useful_output_elements"] != 4096
      or not steady
      or steady["block_ids"] != list(range(4, 12))
      or steady["useful_macs"] != 524288
      or r["vme_edges"]["steady_useful_macs"] != steady["useful_macs"]
    ):
      fail(f"{name}: incomplete 16-block measurement or invalid interior")
  matched = {}
  for variant in ("B", "pool_control", "C"):
    grouped, staggered = (reports[f"{variant}_dual_{p}"] for p in ("grouped", "interleaved"))
    if [a["src"] for a in grouped["prefetch_submissions"]] == [
      a["src"] for a in staggered["prefetch_submissions"]
    ]:
      fail(f"{variant}: no actual prefetch-order difference")
    matched[variant] = {
      "grouped_edges": grouped["task_window_edges"],
      "interleaved_edges": staggered["task_window_edges"],
    }
  return {
    "shared_y_sha256": fingerprint,
    "equal_schedule_comparisons": [
      ["B_serial", "C_same_task_pair"],
      *[[f"{v}_dual_{order}" for v in ("B", "pool_control", "C")] for order in ("grouped", "interleaved")],
    ],
    "prefetch_only": matched,
  }


def _short_comparison(reports: Mapping[str, dict]) -> dict:
  facts = {}
  digests = set()
  for variant in ("A", "B", "C"):
    one, two = reports[f"{variant}_single"], reports[f"{variant}_batch"]
    digests.update([*one["outputs_sha256"].values(), *two["outputs_sha256"].values()])
    left, right = (w for w in two["wave_windows"] if not w["warmup"])
    gap = right["admission_edge"] - left["final_l2_ack_edge"] - 1
    if (
      one["useful_macs"] != 660
      or two["useful_macs"] != 1320
      or gap < 0
      or two["task_window_edges"] != left["edges"] + gap + right["edges"]
    ):
      fail(f"{variant}: mixed a 660-MAC wave with the 1320-MAC batch or omitted its gap")
    facts[variant] = {
      "single_edges": one["task_window_edges"],
      "batch_edges": two["task_window_edges"],
      "gap_edges": gap,
      "individual_edges": [left["edges"], right["edges"]],
    }
  if len(digests) != 1:
    fail("short-tail outputs differ between outcomes or variants")
  return facts


def _fused_comparison(reports: Mapping[str, dict]) -> dict:
  fingerprint = _same_outputs(reports, "fused")
  a = reports["A_nonfused"]
  if (
    len(a["intermediate_transfers"]) != 3
    or a["intermediate_l2_bytes"] != 3072
    or a["total_tasks"] != 6
    or a["total_l2_bytes"] != 10752
    or any(t["write_ack_edge"] >= t["first_read_edge"] for t in a["intermediate_transfers"])
  ):
    fail("expected three real matrix-C-to-ReLU L2 handoffs in one six-Task A session")
  changes = {}
  for variant in ("B_fused", "C_fused"):
    row = reports[variant]
    if row["intermediate_transfers"] or row["total_tasks"] != 1 or row["total_l2_bytes"] != 7680:
      fail(f"{variant}: unexpected fused transaction ledger")
    changes[variant] = {
      "extra_bytes_on_A": a["total_l2_bytes"] - row["total_l2_bytes"],
      "extra_tasks_on_A": a["total_tasks"] - row["total_tasks"],
    }
  if any(r["useful_macs"] != 24576 or r["useful_output_elements"] != 768 for r in reports.values()):
    fail("fused logical work differs across variants")
  return {
    "scope": "whole_solutions_not_single_factor",
    "shared_y_sha256": fingerprint,
    "l2_and_task_deltas": changes,
  }


def _dual_comparison(reports: Mapping[str, dict]) -> dict:
  pairs = {}
  for variant in ("A", "B", "pool_control", "C"):
    left, right, dual = (reports[f"{variant}_{mode}"] for mode in ("ctx0", "ctx1", "dual"))
    if (
      (left["useful_macs"], right["useful_macs"], dual["useful_macs"]) != (8192, 8192, 16384)
      or dual["outputs_sha256"] != left["outputs_sha256"] | right["outputs_sha256"]
    ):
      fail(f"dual_contention/{variant}: changed work or swapped private Y")
    a, b, t = (s["task_window_edges"] for s in (left, right, dual))
    pairs[variant] = {
      "solo_edges": [a, b],
      "dual_edges": t,
      "dual_over_own_solos": [t, a + b],
      "macs_per_dut_edge": [16384, t],
    }
  _same_outputs({k: v for k, v in reports.items() if k.endswith("_dual")}, "dual_contention")
  return pairs


def _rvv_comparison(reports: Mapping[str, dict]) -> dict:
  solo, dual = reports["C_single"], reports["C_dual"]
  if (
    (solo["useful_output_elements"], dual["useful_output_elements"]) != (4096, 8192)
    or solo["outputs_sha256"]["ctx0"] != dual["outputs_sha256"]["ctx0"]
    or dual["outputs_sha256"]["ctx0"] == dual["outputs_sha256"]["ctx1"]
  ):
    fail("4K output/owner identity changed")
  return {k: r["useful_elements_per_task_edge"] for k, r in reports.items()}


def grade_suite(planned: tuple[WorkloadRow, ...], reports: Mapping[str, dict]) -> dict:
  """Only compare fully reconstructed rows from the same attempt, temperature and workload."""
  if not planned or len(planned) != len(reports) or {r.name for r in planned} != reports.keys():
    raise CaptureError("INCOMPLETE", "workload population differs from declared matrix")
  first = planned[0]
  batch = reports[first.name]["batch"]
  sessions = set()
  for r in planned:
    report = reports[r.name]
    if (r.temperature, r.workload) != (first.temperature, first.workload) or (
      report["workload"],
      report["row"],
      report["variant"],
      report["target"],
      report["temperature"],
      report["batch"],
    ) != (r.workload, r.name, r.variant, r.target, r.temperature, batch):
      raise CaptureError("input_error", "mixed workload, variant, batch or residency")
    if (
      report["verdict"] != "PASS"
      or report["perf_verdict"] != "facts_only"
      or report["threshold_evaluated"] is not False
      or report["e3"] != "NOT_EVALUATED"
    ):
      fail("failed functional row or invented performance verdict")
    for mode in ("normal", "passive"):
      nonce = report["runs"][mode]
      if nonce in sessions:
        raise CaptureError("input_error", "reused observation session")
      sessions.add(nonce)
  check = {
    "dense_steady": _dense_comparison,
    "short_tail": _short_comparison,
    "fused": _fused_comparison,
    "dual_contention": _dual_comparison,
    "rvv_steady": _rvv_comparison,
  }
  return {
    "schema": "cn_cu_workload_suite/v2",
    "batch": batch,
    "workload": first.workload,
    "temperature": first.temperature,
    "verdict": "PASS",
    "perf_verdict": "facts_only",
    "threshold_evaluated": False,
    "e3": "NOT_EVALUATED",
    "comparison": check[first.workload](reports),
    "rows": list(reports),
  }
