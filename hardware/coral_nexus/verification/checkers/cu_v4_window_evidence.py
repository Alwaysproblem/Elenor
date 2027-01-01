"""R30/P1: Formal boundary-backed window evidence & wave-roster resolution for V4 derived traces.

Reuses `cu_v4_boundary_check.replay_v4_boundary_windows()` and `cu_perf_windows_v2.derive_windows()`
strictly over formal `boundary.json` (`routes`, successful `tickets`, `PROGRAM_*`, `reply_queue`,
visible `MEM_RSP` write ACKs, `TERMINAL_ACK`, `RETIRE_READY`/`RETIRE`/`TASK_COMPLETION`,
`PHASE_SIGNAL`) and the byte-pinned V4-26 preregistration wave roster:
- Never guesses warm priming from output filenames (such as `prime_p0.bin`) or hardcoded `(0, 0)`.
- Never substitutes `RETIRE` or `OUTPUT_READY` for visible boundary L2 write `MEM_RSP` ACK.
- Never trusts `report.json` or `services.json` summary window fields.
- Separates boundary visible remote ACK (`boundary_remote_ack_edge` + `boundary_remote_ack_msg_index`)
  from MFE-observed remote ACK (`mfe_remote_ack_edge`).
- Reports `steady_interval=None` whenever formal steady interior-block exclusions do not apply;
  context lifecycle overlap is reported separately as a diagnostic (`context_overlap_span`).
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from functools import cache
from pathlib import Path
from typing import Any

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_v4_boundary_check import (
  BoundaryLimits,
  WaveWindowSpec,
  replay_v4_boundary_windows,
)
from hardware.coral_nexus.verification.matrix.cu_v4_profile_prereg import load_prereg
from pipeline_validator.package import parse_strict


@dataclass(frozen=True, slots=True)
class ResolvedCaptureWindowRoster:
  """Authoritative wave-roster & window-policy metadata resolved from manifest + preregistration."""

  kind: str  # "profile" | "peak" | "onetile" | "cancel_reset"
  workload: str | None
  row_key: str | None
  temperature: str  # "cold" | "warm"
  provider_kind: str | None
  expected_program_epoch: int | None
  waves: tuple[WaveWindowSpec, ...] | None
  steady_exclusions: tuple[int, int] | None
  allow_cancel_reset: bool


@cache
def _prereg_tables() -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
  prereg, _sha = load_prereg(verify_pin=True)
  meas = prereg["measurements"]
  rows: dict[str, dict[str, Any]] = {}
  for entry in (*meas["active_rows"], *meas["scaling_rows"]):
    rows[str(entry["id"])] = dict(entry)
  peaks: dict[str, dict[str, Any]] = {}
  for entry in prereg["peak_diagnosis"]["pairs"]:
    peaks[str(entry["id"])] = dict(entry)
  return rows, peaks


def _primed_window_specs(
  base_waves: Sequence[tuple[WaveWindowSpec, str | None, tuple[str, ...]]], temperature: str
) -> tuple[WaveWindowSpec, ...]:
  """Mirror `cu_v4_profile_kernels._primed()` exactly without evaluating BF16 oracles."""
  if temperature == "cold":
    return tuple(
      replace(w, dependencies=((prev, *other) if prev is not None else other))
      for w, prev, other in base_waves
    )
  if temperature != "warm":
    raise CaptureError("input_error", f"invalid temperature {temperature!r}")

  first_by_slot: dict[str, WaveWindowSpec] = {}
  for w, _prev, _other in base_waves:
    first_by_slot.setdefault(w.slot, w)

  prefix: list[WaveWindowSpec] = []
  previous: str | None = None
  for w in first_by_slot.values():
    pname = "prime_" + w.wave_id
    p_input_from = ("prime_" + w.input_from) if w.input_from is not None else None
    prefix.append(
      replace(
        w,
        wave_id=pname,
        warmup=True,
        dependencies=((previous,) if previous is not None else ()),
        input_from=p_input_from,
      )
    )
    previous = pname

  actual: list[WaveWindowSpec] = []
  for w, prev, other in base_waves:
    eff_prev = previous if prev is None else prev
    deps = (eff_prev, *other) if eff_prev is not None else other
    actual.append(replace(w, dependencies=deps))
  return (*prefix, *actual)


def _profile_base_waves(
  workload: str, name: str, variant: str
) -> list[tuple[WaveWindowSpec, str | None, tuple[str, ...]]]:
  """Build authoritative per-row `(WaveWindowSpec, prev_wave_id, other_dependencies)` topology."""
  if workload == "dense_steady":
    if name in ("B_serial", "C_same_task_pair", "N4_same_task_pair"):
      return [
        (
          WaveWindowSpec(f"p{i}", 0, "A", blocks=2, block_sizes=(512, 512), useful_macs=131_072),
          f"p{i - 1}" if i else None,
          (),
        )
        for i in range(8)
      ]
    if name == "N4_dual_2x_scale":
      return [
        (
          WaveWindowSpec(f"p{i}", i % 2, "A", blocks=2, block_sizes=(512, 512), useful_macs=131_072),
          f"p{i - 2}" if i >= 2 else None,
          (f"p{1 - i % 2}",) if i in (2, 3) else (),
        )
        for i in range(16)
      ]
    if name.endswith(("_dual_grouped", "_dual_interleaved")):
      dual_programs = variant == "C"
      return [
        (
          WaveWindowSpec(
            f"p{i}",
            i % 2,
            "B" if (i % 2 and dual_programs) else "A",
            blocks=2,
            block_sizes=(512, 512),
            useful_macs=131_072,
          ),
          f"p{i - 2}" if i >= 2 else None,
          (f"p{1 - i % 2}",) if i in (2, 3) else (),
        )
        for i in range(8)
      ]
    raise CaptureError("input_error", f"unknown dense_steady row {name!r}")

  if workload == "short_tail":
    if name.endswith("_single"):
      return [(WaveWindowSpec("tail0", 0, "A", blocks=1, block_sizes=(264,), useful_macs=660), None, ())]
    if name.endswith("_batch"):
      return [
        (WaveWindowSpec("tail0", 0, "A", blocks=1, block_sizes=(264,), useful_macs=660), None, ()),
        (WaveWindowSpec("tail1", 0, "A", blocks=1, block_sizes=(264,), useful_macs=660), "tail0", ()),
      ]
    raise CaptureError("input_error", f"unknown short_tail row {name!r}")

  if workload == "fused":
    if name == "A_nonfused":
      waves: list[tuple[WaveWindowSpec, str | None, tuple[str, ...]]] = []
      prev_id: str | None = None
      for i in range(3):
        wid = f"matrix{i}"
        w_mat = WaveWindowSpec(wid, 0, "A", blocks=1, block_sizes=(512,), useful_macs=8192)
        waves.append((w_mat, prev_id, ()))
        prev_id = wid
      for i in range(3):
        wid = f"relu{i}"
        w_rel = WaveWindowSpec(
          wid, 0, "B", input_from=f"matrix{i}", blocks=1, block_sizes=(512,), useful_macs=0
        )
        waves.append((w_rel, prev_id, ()))
        prev_id = wid
      return waves
    if name.endswith("_fused"):
      return [
        (
          WaveWindowSpec("fused", 0, "A", blocks=3, block_sizes=(512, 512, 512), useful_macs=24_576),
          None,
          (),
        )
      ]
    raise CaptureError("input_error", f"unknown fused row {name!r}")

  if workload == "rvv_steady":
    if name.endswith("_single"):
      return [(WaveWindowSpec("ctx0", 0, "A", blocks=1, block_sizes=(8192,), useful_macs=0), None, ())]
    if name.endswith("_dual"):
      return [
        (WaveWindowSpec("ctx0", 0, "A", blocks=1, block_sizes=(8192,), useful_macs=0), None, ()),
        (WaveWindowSpec("ctx1", 1, "A", blocks=1, block_sizes=(8192,), useful_macs=0), None, ()),
      ]
    raise CaptureError("input_error", f"unknown rvv_steady row {name!r}")

  if workload == "dual_contention":
    if name.endswith("_ctx0"):
      return [(WaveWindowSpec("ctx0", 0, "A", blocks=1, block_sizes=(512,), useful_macs=8192), None, ())]
    if name.endswith("_ctx1"):
      return [(WaveWindowSpec("ctx1", 1, "A", blocks=1, block_sizes=(512,), useful_macs=8192), None, ())]
    if name.endswith("_dual"):
      return [
        (WaveWindowSpec("ctx0", 0, "A", blocks=1, block_sizes=(512,), useful_macs=8192), None, ()),
        (WaveWindowSpec("ctx1", 1, "A", blocks=1, block_sizes=(512,), useful_macs=8192), None, ()),
      ]
    raise CaptureError("input_error", f"unknown dual_contention row {name!r}")

  if workload == "ablation":
    return [
      (
        WaveWindowSpec("ablation", 0, "A", blocks=3, block_sizes=(512, 512, 512), useful_macs=24_576),
        None,
        (),
      )
    ]

  if workload == "control_mfe_prefetch":
    return [
      (
        WaveWindowSpec(f"p{i}", 0, "A", blocks=2, block_sizes=(512, 512), useful_macs=131_072),
        f"p{i - 1}" if i else None,
        (),
      )
      for i in range(8)
    ]

  if workload == "control_w1_last_use":
    return [
      (WaveWindowSpec("task_a", 0, "A", blocks=2, block_sizes=(512, 512), useful_macs=16_384), None, ()),
      (WaveWindowSpec("task_b", 1, "A", blocks=2, block_sizes=(512, 512), useful_macs=16_384), None, ()),
    ]

  raise CaptureError("input_error", f"unknown V4-26 profile workload {workload!r}")


def resolve_profile_wave_roster(row_key: str, temperature: str) -> ResolvedCaptureWindowRoster:
  """Resolve authoritative `WaveWindowSpec` tuple & `steady_exclusions` from preregistration."""
  rows_by_id, _peaks = _prereg_tables()
  rspec = rows_by_id.get(row_key)
  if rspec is None:
    raise CaptureError("input_error", f"unregistered V4-26 profile row_key {row_key!r}")
  if temperature not in ("cold", "warm"):
    raise CaptureError("input_error", f"invalid V4-26 profile temperature {temperature!r}")
  workload = str(rspec["workload"])
  if "/" not in row_key:
    raise CaptureError("input_error", f"malformed profile row_key {row_key!r}")
  wl_prefix, row_name = row_key.split("/", 1)
  if wl_prefix != workload:
    raise CaptureError("input_error", f"row_key {row_key!r} disagrees with workload {workload!r}")
  variant = str(rspec["variant"])
  raw_excl = rspec.get("steady_exclusions")
  steady_excl: tuple[int, int] | None = None
  if raw_excl is not None:
    if not isinstance(raw_excl, list) or len(raw_excl) != 2:
      raise CaptureError("input_error", f"malformed steady_exclusions in prereg for {row_key!r}")
    steady_excl = (int(raw_excl[0]), int(raw_excl[1]))
  waves = _primed_window_specs(_profile_base_waves(workload, row_name, variant), temperature)
  return ResolvedCaptureWindowRoster(
    kind="profile",
    workload=workload,
    row_key=row_key,
    temperature=temperature,
    provider_kind=str(rspec["provider_kind"]),
    expected_program_epoch=int(rspec["expected_program_epoch"]),
    waves=waves,
    steady_exclusions=steady_excl,
    allow_cancel_reset=False,
  )


def resolve_peak_wave_roster(peak_name: str) -> ResolvedCaptureWindowRoster:
  """Resolve authoritative `WaveWindowSpec` tuple for a V4-26 peak diagnosis case."""
  _rows, peaks_by_id = _prereg_tables()
  pspec = peaks_by_id.get(peak_name)
  if pspec is None:
    raise CaptureError("input_error", f"unregistered V4-26 peak case {peak_name!r}")
  inst = int(pspec["instance"])
  m = int(pspec["m"])
  tn = int(pspec["tn"])
  k = int(pspec["k"])
  block_bytes = 2 * m * tn
  macs_per_chain = m * tn * k
  waves: tuple[WaveWindowSpec, ...]
  if inst == 0:
    waves = (
      WaveWindowSpec("probe", 0, "A", blocks=1, block_sizes=(block_bytes,), useful_macs=macs_per_chain),
    )
  elif inst == 1:
    waves = (
      WaveWindowSpec("peer", 0, "A", blocks=1, block_sizes=(block_bytes,), useful_macs=macs_per_chain),
      WaveWindowSpec("probe", 1, "A", blocks=1, block_sizes=(block_bytes,), useful_macs=macs_per_chain),
    )
  elif inst == 2:
    waves = (
      WaveWindowSpec(
        "peer", 0, "A", blocks=2, block_sizes=(block_bytes, block_bytes), useful_macs=2 * macs_per_chain
      ),
      WaveWindowSpec("probe", 1, "B", blocks=1, block_sizes=(block_bytes,), useful_macs=macs_per_chain),
    )
  elif inst == 3:
    waves = (
      WaveWindowSpec(
        "peer", 0, "A", blocks=2, block_sizes=(block_bytes, block_bytes), useful_macs=2 * macs_per_chain
      ),
      WaveWindowSpec(
        "probe", 1, "B", blocks=2, block_sizes=(block_bytes, block_bytes), useful_macs=2 * macs_per_chain
      ),
    )
  else:
    raise CaptureError("input_error", f"unsupported peak instance {inst} in {peak_name!r}")
  return ResolvedCaptureWindowRoster(
    kind="peak",
    workload="peak",
    row_key=f"peak/{peak_name}",
    temperature="cold",
    provider_kind=str(pspec["provider_kind"]),
    expected_program_epoch=0,
    waves=waves,
    steady_exclusions=None,
    allow_cancel_reset=False,
  )


def resolve_capture_window_roster(capture_dir: Path) -> ResolvedCaptureWindowRoster:
  """Resolve formal window/wave roster strictly from `passive/manifest.json` + preregistration.

  Never inspects output filenames (`prime_p0.bin`) or summary JSONs (`report.json`, `services.json`).
  """
  man_p = capture_dir / "passive/manifest.json"
  if not man_p.is_file():
    raise CaptureError("INCOMPLETE", f"missing manifest.json in {capture_dir / 'passive'}")
  man = parse_strict(man_p.read_text(encoding="utf-8"))
  if not isinstance(man, Mapping):
    raise CaptureError("input_error", f"malformed manifest.json in {capture_dir / 'passive'}")

  scen = man.get("scenario")
  if isinstance(scen, Mapping) and scen.get("schema") == "cn_cu_v4_profile_run/v1":
    wl = str(scen.get("workload", ""))
    rk = str(scen.get("row_key", ""))
    row_name = str(scen.get("row", ""))
    temp = str(scen.get("temperature", ""))
    prov_kind = str(scen.get("provider_kind", ""))
    exp_epoch = scen.get("expected_program_epoch")
    if wl == "peak":
      if temp != "cold" or rk != f"peak/{row_name}":
        raise CaptureError("input_error", f"malformed peak scenario metadata: {rk!r} temp={temp!r}")
      roster = resolve_peak_wave_roster(row_name)
      _rows, peaks_by_id = _prereg_tables()
      pspec = peaks_by_id[row_name]
      if (
        scen.get("target") != pspec["target"]
        or prov_kind != roster.provider_kind
        or exp_epoch != roster.expected_program_epoch
      ):
        raise CaptureError("input_error", f"peak manifest scenario disagrees with prereg for {row_name!r}")
    else:
      roster = resolve_profile_wave_roster(rk, temp)
      rows_by_id, _peaks = _prereg_tables()
      rspec = rows_by_id[rk]
      if (
        row_name != rk.split("/", 1)[1]
        or scen.get("workload") != roster.workload
        or scen.get("variant") != rspec["variant"]
        or scen.get("target") != rspec["target"]
        or prov_kind != roster.provider_kind
        or exp_epoch != roster.expected_program_epoch
      ):
        raise CaptureError("input_error", f"profile manifest scenario disagrees with prereg for {rk!r}")
    if "residency" in man and man["residency"] != "cold":
      raise CaptureError(
        "input_error", f"manifest residency {man['residency']!r} != 'cold' (same-session priming required)"
      )
    if "program_epoch" in man and man["program_epoch"] != roster.expected_program_epoch:
      raise CaptureError(
        "input_error",
        f"manifest program_epoch {man['program_epoch']!r} != expected {roster.expected_program_epoch!r}",
      )
    return roster

  if isinstance(man.get("cancel_point"), str):
    return ResolvedCaptureWindowRoster(
      kind="cancel_reset",
      workload=None,
      row_key=None,
      temperature="cold",
      provider_kind=None,
      expected_program_epoch=None,
      waves=None,
      steady_exclusions=None,
      allow_cancel_reset=True,
    )

  return ResolvedCaptureWindowRoster(
    kind="onetile",
    workload=None,
    row_key=None,
    temperature="cold",
    provider_kind=None,
    expected_program_epoch=None,
    waves=None,
    steady_exclusions=None,
    allow_cancel_reset=False,
  )


def _compute_context_overlap_span(task_lifecycle: Sequence[Mapping[str, Any]]) -> list[int] | None:
  """Separate diagnostic: intersection of ctx0 and ctx1 measured [COMMIT, boundary_L2_ACK] spans.

  Explicitly NEVER substituted for `steady_interval`.
  """
  by_ctx: dict[int, list[tuple[int, int]]] = {0: [], 1: []}
  for lc in task_lifecycle:
    if lc.get("warmup") or lc.get("completion_status") != "DONE":
      continue
    c = int(lc["ctx_slot"])
    lo = lc.get("task_commit_edge")
    hi = lc.get("boundary_remote_ack_edge")
    if c in by_ctx and isinstance(lo, int) and isinstance(hi, int):
      by_ctx[c].append((lo, hi))
  if not by_ctx[0] or not by_ctx[1]:
    return None
  c0_lo = min(a for a, _ in by_ctx[0])
  c0_hi = max(b for _, b in by_ctx[0])
  c1_lo = min(a for a, _ in by_ctx[1])
  c1_hi = max(b for _, b in by_ctx[1])
  lo_ov = max(c0_lo, c1_lo)
  hi_ov = min(c0_hi, c1_hi)
  return [lo_ov, hi_ov] if lo_ov <= hi_ov else None


def extract_capture_window_evidence(
  capture_dir: Path,
  *,
  mfe_remote_ack_by_owner: Mapping[tuple[int, int], int] | None = None,
  limits: BoundaryLimits | None = None,
  require_normal_pair: bool | None = None,
) -> dict[str, Any]:
  """Replay formal boundary evidence into canonical lifecycle & window records.

  - When `capture_dir / "normal"` exists (or `require_normal_pair is True`), enforces full
    normal/passive boundary & window parity via `cu_v4_boundary_check._pair()`.
  - Separates boundary visible L2 write ACK (`boundary_remote_ack_edge` + `boundary_remote_ack_msg_index`)
    from MFE probe seen ACK (`mfe_remote_ack_edge`).
  - Sets `steady_interval` / `steady_window` strictly to `None` when steady interior-block
    exclusions are not applicable.
  """
  roster = resolve_capture_window_roster(capture_dir)
  passive_dir = capture_dir / "passive"
  normal_dir = capture_dir / "normal"
  use_normal = normal_dir if (require_normal_pair is True or normal_dir.is_dir()) else None
  if require_normal_pair is False:
    use_normal = None

  brep = replay_v4_boundary_windows(
    passive_dir,
    normal=use_normal,
    waves=roster.waves,
    workload=roster.workload,
    temperature=roster.temperature,
    expected_program_epoch=roster.expected_program_epoch,
    limits=limits,
    steady_exclusions=roster.steady_exclusions,
    allow_cancel_reset=roster.allow_cancel_reset,
  )

  mfe_map = dict(mfe_remote_ack_by_owner) if mfe_remote_ack_by_owner is not None else {}
  lifecycle_by_owner: dict[tuple[int, int], dict[str, Any]] = {}
  output_ready_by_owner: dict[tuple[int, int], int] = {}

  for ww in brep["wave_windows"]:
    ow = (int(ww["ctx_slot"]), int(ww["ctx_generation"]))
    bnd_ack: int | None = ww["final_l2_ack_edge"]
    mfe_ack: int | None = mfe_map.get(ow)
    if bnd_ack is not None and mfe_ack is not None and mfe_ack < bnd_ack:
      raise CaptureError(
        "FAIL",
        f"owner ctx{ow[0]}_gen{ow[1]}: MFE seen remote ACK ({mfe_ack}) predates "
        f"boundary visible MEM_RSP ACK ({bnd_ack})",
      )
    if ww["completion_status"] != "DONE" and mfe_ack is not None:
      raise CaptureError(
        "FAIL",
        f"cancelled owner ctx{ow[0]}_gen{ow[1]} unexpectedly recorded MFE remote_write_ack@{mfe_ack}",
      )
    if ww["output_ready_edge"] is not None:
      output_ready_by_owner[ow] = int(ww["output_ready_edge"])
    lifecycle_by_owner[ow] = {
      "owner": f"ctx{ow[0]}_gen{ow[1]}",
      "ctx_slot": ow[0],
      "ctx_generation": ow[1],
      "wave_id": ww["wave_id"],
      "warmup": bool(ww["warmup"]),
      "final_output": bool(ww["final_output"]),
      "completion_status": str(ww["completion_status"]),
      "task_key": list(ww["task_key"]),
      "route_seq": int(ww["route_seq"]),
      "successful_txn_id": int(ww["successful_txn_id"]),
      "enqueue_edge": int(ww["enqueue_edge"]),
      "plan_enqueue_edge": int(ww["plan_enqueue_edge"]),
      "plan_attempt_edges": list(ww["plan_attempt_edges"]),
      "plan_edge": ww["plan_edge"],
      "task_commit_edge": int(ww["admission_edge"]),
      "queue_edges": int(ww["queue_edges"]),
      "acquire_edge": int(ww["acquire_edge"]),
      "task_commit_final_edge": int(ww["final_edge"]),
      "accepted_edge": int(ww["accepted_edge"]),
      "first_read_edge": ww["first_read_edge"],
      "boundary_remote_ack_edge": bnd_ack,
      "boundary_remote_ack_msg_index": ww["final_l2_ack_msg_index"],
      "final_l2_ack_edge": bnd_ack,
      "mfe_remote_ack_edge": mfe_ack,
      "remote_ack_edge": bnd_ack,
      "output_ready_edge": ww["output_ready_edge"],
      "retire_ready_edge": ww["retire_ready_edge"],
      "retire_edge": ww["retire_edge"],
      "done_edge": ww["done_edge"],
      "late_echo_retire_edges": list(ww["late_echo_retire_edges"]),
      "task_window_edges": ww["edges"],
    }

  extra_mfe_owners = set(mfe_map) - set(lifecycle_by_owner)
  if extra_mfe_owners:
    raise CaptureError(
      "FAIL", f"MFE remote_write_ack references unadmitted owner(s): {sorted(extra_mfe_owners)}"
    )

  task_lifecycle = [lifecycle_by_owner[ow] for ow in sorted(lifecycle_by_owner)]
  steady_win = brep["steady_window"]
  steady_interval: list[int] | None = (
    [int(steady_win["first_edge"]), int(steady_win["last_edge"])] if steady_win is not None else None
  )
  steady_interval_edges: int | None = int(steady_win["edges"]) if steady_win is not None else None
  if roster.steady_exclusions is None and (steady_interval is not None or steady_win is not None):
    raise CaptureError("FAIL", "steady window unexpectedly populated when steady_exclusions is None")

  steady_window_doc: dict[str, Any] | None = None
  if steady_win is not None:
    steady_window_doc = {
      **steady_win,
      "exclusions": list(roster.steady_exclusions) if roster.steady_exclusions is not None else None,
    }

  window_summary: dict[str, Any] = {
    "source": "cu_v4_boundary_check+cu_perf_windows_v2",
    "kind": roster.kind,
    "workload": roster.workload,
    "row_key": roster.row_key,
    "temperature": roster.temperature,
    "warm_prime_excluded_range": brep["warm_prime_excluded_range"],
    "warm_prime_window": brep["warm_prime_window"],
    "measured_main_window": [int(brep["admission_edge"]), int(brep["final_l2_ack_edge"])],
    "measured_main_window_edges": int(brep["task_window_edges"]),
    "first_measured_enqueue_edge": int(brep["first_measured_enqueue_edge"]),
    "first_measured_commit_edge": int(brep["admission_edge"]),
    "first_measured_commit_final_edge": int(brep["first_measured_final_edge"]),
    "first_session_commit_final_edge": int(brep["first_session_final_edge"]),
    "enqueue_through_ack_edges": int(brep["enqueue_through_ack"]),
    "measured_queue_edges": list(brep["measured_queue_edges"]),
    "steady_interval": steady_interval,
    "steady_interval_edges": steady_interval_edges,
    "steady_window": steady_window_doc,
    "context_overlap_span": _compute_context_overlap_span(task_lifecycle),
    "intermediate_transfers": list(brep["intermediate_transfers"]),
    "cancelled_owners": list(brep["cancelled_owners"]),
  }

  return {
    "roster": {
      "kind": roster.kind,
      "workload": roster.workload,
      "row_key": roster.row_key,
      "temperature": roster.temperature,
      "provider_kind": roster.provider_kind,
      "expected_program_epoch": roster.expected_program_epoch,
      "steady_exclusions": list(roster.steady_exclusions) if roster.steady_exclusions is not None else None,
      "allow_cancel_reset": roster.allow_cancel_reset,
    },
    "boundary_report": brep,
    "task_lifecycle": task_lifecycle,
    "task_lifecycle_by_owner": lifecycle_by_owner,
    "window_summary": window_summary,
    "output_ready_by_owner": output_ready_by_owner,
    "first_admit_edge": int(brep["admission_edge"]),
    "first_session_commit_final_edge": int(brep["first_session_final_edge"]),
    "first_measured_commit_final_edge": int(brep["first_measured_final_edge"]),
  }


def format_window_summary_lines(window_summary: Mapping[str, Any]) -> list[str]:
  """Render human-readable text-timeline lines for formal boundary-backed windows."""
  compact_ws = {
    "measured_main_window": window_summary.get("measured_main_window"),
    "measured_main_window_edges": window_summary.get("measured_main_window_edges"),
    "enqueue_through_ack_edges": window_summary.get("enqueue_through_ack_edges"),
    "measured_queue_edges": window_summary.get("measured_queue_edges"),
    "warm_prime_excluded_range": window_summary.get("warm_prime_excluded_range"),
    "steady_interval": window_summary.get("steady_interval"),
    "steady_interval_edges": window_summary.get("steady_interval_edges"),
    "context_overlap_span": window_summary.get("context_overlap_span"),
  }
  lines = [
    f"  Window summary (warm/measured/steady): {json.dumps(compact_ws, sort_keys=True)}",
    (
      f"  Measured admission boundary: enqueue={window_summary.get('first_measured_enqueue_edge')} "
      f"commit={window_summary.get('first_measured_commit_edge')} "
      f"commit_final={window_summary.get('first_measured_commit_final_edge')} "
      f"(session_first_commit_final={window_summary.get('first_session_commit_final_edge')})"
    ),
  ]
  mw = window_summary.get("measured_main_window")
  if isinstance(mw, Sequence) and len(mw) == 2:
    lines.append(
      f"  Measured main window (COMMIT..visible_L2_ACK): [{mw[0]}..{mw[1]}] "
      f"edges={window_summary.get('measured_main_window_edges')} "
      f"enqueue_through_ack={window_summary.get('enqueue_through_ack_edges')} "
      f"queue_edges={window_summary.get('measured_queue_edges')}"
    )
  wp_excl = window_summary.get("warm_prime_excluded_range")
  wp_win = window_summary.get("warm_prime_window")
  if isinstance(wp_excl, Sequence) and len(wp_excl) == 2 and isinstance(wp_win, Mapping):
    lines.append(
      f"  Warm prime excluded range (enqueue..done): [{wp_excl[0]}..{wp_excl[1]}] "
      f"prime_commit_ack=[{wp_win.get('first_edge')}..{wp_win.get('last_edge')}] "
      f"edges={wp_win.get('edges')} waves={wp_win.get('wave_ids')} owners={wp_win.get('owners')}"
    )
  else:
    lines.append("  Warm prime excluded range: None")
  st_iv = window_summary.get("steady_interval")
  st_win = window_summary.get("steady_window")
  if isinstance(st_iv, Sequence) and len(st_iv) == 2 and isinstance(st_win, Mapping):
    st_blocks = st_win.get("block_ids")
    st_excl = st_win.get("exclusions")
    lines.append(
      f"  Steady window (interior blocks {st_blocks}, exclusions={st_excl}): "
      f"[{st_iv[0]}..{st_iv[1]}] edges={st_win.get('edges')} "
      f"interior_blocks={st_win.get('interior_blocks')} useful_macs={st_win.get('useful_macs')}"
    )
  else:
    lines.append("  Steady window: None (not applicable)")
  ov = window_summary.get("context_overlap_span")
  if isinstance(ov, Sequence) and len(ov) == 2:
    lines.append(f"  Context lifecycle overlap (diagnostic only, NOT steady): [{ov[0]}..{ov[1]}]")
  inter = window_summary.get("intermediate_transfers")
  if isinstance(inter, Sequence) and inter:
    lines.append(f"  Intermediate L2 transfers (excluded from final Y endpoint): {len(inter)}")
    for tr in inter:
      lines.append(
        f"    {tr.get('producer')}->{tr.get('consumer')} bytes={tr.get('bytes')} "
        f"write_ack={tr.get('write_ack_edge')} output_ready={tr.get('output_ready_edge')} "
        f"first_read={tr.get('first_read_edge')}"
      )
  canc = window_summary.get("cancelled_owners")
  if isinstance(canc, Sequence) and canc:
    lines.append(f"  Cancelled/RESET owners (excluded from completed window): {list(canc)}")
  return lines


def format_task_lifecycle_lines(task_lifecycle: Sequence[Mapping[str, Any]]) -> list[str]:
  """Render per-task lifecycle lines with explicit boundary vs MFE remote ACK columns."""
  if not task_lifecycle:
    return ["  (none)"]
  lines: list[str] = []
  for lc in task_lifecycle:
    ack = lc.get("boundary_remote_ack_edge")
    ack_idx = lc.get("boundary_remote_ack_msg_index")
    ack_str = f"{ack}(msg[{ack_idx}])" if (ack is not None and ack_idx is not None) else str(ack)
    wave_tok = f" wave={lc['wave_id']}" if lc.get("wave_id") is not None else ""
    late = lc.get("late_echo_retire_edges") or []
    late_tok = f" late_echo_retire={late}" if late else ""
    lines.append(
      f"  owner={lc['owner']}{wave_tok} warmup={lc.get('warmup')} status={lc.get('completion_status')} "
      f"task_key={lc.get('task_key')} enqueue={lc.get('enqueue_edge')} "
      f"commit={lc.get('task_commit_edge')} queue={lc.get('queue_edges')} "
      f"commit_final={lc.get('task_commit_final_edge')} "
      f"boundary_l2_ack={ack_str} mfe_seen_ack={lc.get('mfe_remote_ack_edge')} "
      f"output_ready={lc.get('output_ready_edge')} retire={lc.get('retire_edge')} "
      f"done={lc.get('done_edge')}{late_tok}"
    )
  return lines


__all__ = [
  "ResolvedCaptureWindowRoster",
  "extract_capture_window_evidence",
  "format_task_lifecycle_lines",
  "format_window_summary_lines",
  "resolve_capture_window_roster",
  "resolve_peak_wave_roster",
  "resolve_profile_wave_roster",
]
