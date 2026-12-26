"""V4-26: Pure orchestration runner for Facts-Only Profile & Peak Diagnosis.

Strictly zero DUT oracle math and zero verdict grading (verified by AST test):
- `build-packages`: builds all 53 V4-26 dual-slot packages (`cs1_c2` + `cu_c2_n1..4`).
- `enroll`: writes Stage-1 external pre-launch `0444` enrollment outside `<E>` with 4 named
  32-hex batch/launch IDs (`batch`, `launch_nonce`, `peak_p_batch`, `peak_q_batch`), integer UTC
  `enrolled_at`, and independently computed `subject_sha256`.
- `run`: drives all 330 measurement pairs + 60 peak pairs (`780` RTL sessions) using bounded
  multiprocessing workers, `V4ProfilePort`, `V4W1ProbeHook`, `start_passive_v4`, `open_n1_pe`
  (on `v4_n1`), and `scoped_v4_probe_env` (on Row 4 & Row 9).
- `close-witness`: writes Stage-2 external post-close `0444` witness outside `<E>`.
- `smoke-probe`: executes the mandatory Pre-Lock Live RTL Smoke Gate in a scratch directory and
  reports exact boundary beats, stream sizes, and 390-pair disk extrapolation.
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import secrets
import shutil
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict
from pathlib import Path
from typing import Any

import yaml

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_n1_pe_stream import open_n1_pe
from hardware.coral_nexus.verification.checkers.cu_v4_boundary_check import (
  BoundaryLimits,
  V4ProfilePort,
  V4W1ProbeHook,
)
from hardware.coral_nexus.verification.checkers.cu_v4_profile_kernels import (
  V4PeakCase,
  V4ProfileRow,
  build_all_packages,
  peak_case_map,
  profile_row_map,
)
from hardware.coral_nexus.verification.checkers.cu_workload_schedule import (
  _build_multiwave_mlir,
  _build_wave_hbm_bindings,
)
from hardware.coral_nexus.verification.contracts import cu_perf_observation_v2 as obs_v2
from hardware.coral_nexus.verification.matrix.cu_v4_profile_prereg import PREREG_PATH, load_prereg
from pipeline_validator.compiler import compile_program
from pipeline_validator.config import HardwareConfig, SimConfig
from pipeline_validator.cosim.admission import AdmissionTicket
from pipeline_validator.cosim.cu_capture import (
  V4_PROBE_STREAMS,
  admission_record,
  capture_inputs,
  commit_passive,
  file_sha256,
  save_window,
  scoped_v4_probe_env,
  start_passive_v4,
)
from pipeline_validator.cosim.cu_exec_projection import project_exec
from pipeline_validator.cosim.cu_execution import sealed_program
from pipeline_validator.cosim.native_vme_dual import collect_dispatches
from pipeline_validator.cosim.program_prepare import (
  compose_exec_releases,
  load_program_release,
  prepare_exec_program_release,
  prepare_program_release,
)
from pipeline_validator.cosim.run import (
  _fault_records,
  _residual_pending,
  _write_json,
  drive_group,
  trusted_vme_setup_for,
)
from pipeline_validator.execution_ir import ExecTileGroupTask, ExecTransfer, launch_descriptors
from pipeline_validator.loader import load_program
from pipeline_validator.memory.byte_store import ByteStore
from pipeline_validator.package.binding_ir import H
from pipeline_validator.tile_group import TileGroup
from pipeline_validator.workload_ir import parse_workload_ir


class _ProfileGroup(TileGroup):
  """TileGroup subclass recording accepted Group DMA transfers."""

  def __init__(self, *args: Any, **kwargs: Any) -> None:
    super().__init__(*args, **kwargs)
    self.dma: list[dict[str, Any]] = []

  def submit_group_transfer(
    self, op: str, event_id: str, cycle: int, desc_id: str, transfer: ExecTransfer, sequencer: Any = None
  ) -> bool:
    accepted = super().submit_group_transfer(op, event_id, cycle, desc_id, transfer, sequencer)
    if accepted:
      self.dma.append(
        {
          "group_cycle": cycle,
          "event": event_id,
          "op": op,
          "src": transfer.src.base,
          "dst": transfer.dst.base,
          "bytes": transfer.bytes,
        }
      )
    return accepted


def _mint_hex32(avoid: set[str]) -> str:
  while True:
    val = secrets.token_hex(16)
    if val not in avoid and val.strip("0"):
      avoid.add(val)
      return val


def _drive_one_session(
  *,
  row: V4ProfileRow,
  builds_dir: Path,
  packages_dir: Path,
  dest: Path,
  normal_dir: Path | None,
  batch_id: str,
  launch_nonce: str,
  registration_sha256: str,
  session_nonce: str,
  boundary_limits: BoundaryLimits,
  edge_limits: dict[str, int],
  probe_limits: dict[str, dict[str, int]],
  peak_peer_gate: str | None = None,
) -> dict[str, Any]:
  """Drive one normal or passive RTL session for a V4-26 measurement or peak row."""
  library = builds_dir / row.provider / "libcn_cosim.so"
  cfg_path = H / f"configs/{row.target}.yaml"
  target = yaml.safe_load(cfg_path.read_bytes())
  receipt_sha = file_sha256(library.parent / "build_meta.json")
  n_inst = int(target["capabilities"]["physical_instance_count"]) if row.cu else 1

  roots = {
    slot: packages_dir / row.config / prog
    for slot, prog in zip("AB"[: len(row.programs)], row.programs, strict=True)
  }
  selected = {}
  templates = {}
  images = {}
  for slot, rdir in roots.items():
    rel = load_program_release(rdir / "release.yaml", rdir, config_path=cfg_path)
    selected[slot] = rel
    src = sealed_program(rdir, slot, rel)
    img = rel.packages[slot]
    images[slot] = img
    (kernel,) = img.to_dict()["binding_manifest"]["kernels"]
    templates[slot] = (src.source_ir, src.entry, kernel)

  waves = list(row.waves)
  source_ir, outputs_map = _build_multiwave_mlir(
    waves, templates, context_name=f"v4p_{row.workload}_{row.name}", prefetch_order=row.prefetch
  )
  bindings, seeds = _build_wave_hbm_bindings(waves, selected, templates)
  release = selected["A"] if len(selected) == 1 else compose_exec_releases(selected, bindings)
  hw = HardwareConfig().with_overrides(num_tiles=1)
  sim = SimConfig(fidelity="full_memory", context_count=2)
  program = compile_program(parse_workload_ir(source_ir), hw, sim, binding_assumptions=bindings)
  entry = load_program(program, hw, sim, actual_bindings=bindings).compiled.entry
  if not isinstance(entry, ExecTileGroupTask):
    raise CaptureError("input_error", "workload must compile to a single Group context")

  provider_args: dict[str, Any]
  if row.cu:
    projections = tuple(
      project_exec(p, target=target, program_epoch=row.expected_program_epoch)
      for p in release.packages.values()
    )
    provider_args = {
      "exec_projections": projections,
      "exec_target": target,
      "exec_receipt_sha256": receipt_sha,
    }
  else:
    provider_args = {"vme_setups": (trusted_vme_setup_for(images["A"]),)}
    if "B" in images:
      provider_args["rvv_companions"] = ((images["B"], (roots["B"] / "B/image.elf").read_bytes()),)

  budget = (
    2_400_000
    if row.name == "N4_dual_2x_scale"
    else (1_200_000 if row.workload in ("dense_steady", "control_mfe_prefetch") else 400_000)
  )
  scenario = {
    "schema": "cn_cu_v4_profile_run/v1",
    "workload": row.workload,
    "row": row.name,
    "row_key": row.row_key,
    "variant": row.variant,
    "target": row.target,
    "provider": row.provider,
    "provider_kind": row.provider_kind,
    "temperature": row.temperature,
    "batch": batch_id,
    "launch_nonce": launch_nonce,
    "registration_sha256": registration_sha256,
    "expected_program_epoch": row.expected_program_epoch,
    "budget_group_cycles": budget,
    "schedule_sha256": program.source_hash,
    "prefetch_order": list(row.prefetch),
    "peak_peer_gate": peak_peer_gate,
    "observation_v2_sha256": obs_v2.CONTRACT_SHA256,
  }
  identity = capture_inputs(
    library, cfg_path, roots["A"], row.expected_program_epoch, seeds, scenario, Path(__file__)
  )
  identity["elf_sha256"] = {s: file_sha256(roots[s] / s / "image.elf") for s in images}

  dest.mkdir(parents=True)
  passive = normal_dir is not None
  arm_probe_env = passive and row.scoped_probe_env
  env_ctx = (
    scoped_v4_probe_env(dest / "probe", session_nonce) if arm_probe_env else scoped_v4_probe_env(None)
  )
  with env_ctx:
    port = V4ProfilePort(library, dest, record_boundary=True, limits=boundary_limits, **provider_args)
    try:
      first = int(port.abi.status().posedge_count) + 1
      if normal_dir is not None and row.cu:
        scaled_edge = {
          "max_edges": int(edge_limits["max_edges"]),
          "max_edge_records": n_inst * int(edge_limits["max_edge_records"]),
          "max_row_bytes": n_inst * int(edge_limits["max_row_bytes"]),
          "max_total_bytes": n_inst * int(edge_limits["max_total_bytes"]),
        }
        start_passive_v4(
          port.abi, dest, normal_dir, identity, scaled_edge, stream_limits=probe_limits, nonce=session_nonce
        )
        if n_inst == 1:
          open_n1_pe(port.abi, dest)
      elif normal_dir is not None:
        commit_passive(dest, normal_dir, identity, nonce=session_nonce)

      store = ByteStore()
      group = _ProfileGroup(
        hw, context_count=2, backend_kind="rtl", byte_store=store, boundary_ports={0: port}
      )
      cycle = 0
      while not group.profile_controller.initialized:
        if cycle >= budget:
          raise CaptureError("INCOMPLETE", "profile initialization timeout")
        group.profile_controller.step(cycle)
        cycle += 1
      group.begin_launch(program, bindings)
      if row.cu:
        upload = prepare_exec_program_release(release, port=port, target=target, hbm=group.hbm)
      else:
        upload = prepare_program_release(release, hbm=group.hbm)
      identities = upload.attach(group.program_table, 0)
      for (_, _, role), wave in zip(collect_dispatches(entry), waves, strict=True):
        group.admission.register_launch(
          entry.binding_id,
          role_id=role.role_id,
          identity=identities[wave.slot],
          descriptors=tuple(launch_descriptors(role)),
        )

      if row.workload == "peak" and len(waves) > 1:
        ready: dict[int, AdmissionTicket] = {}
        after_peer_input = peak_peer_gate == "dual_chain_peer_input_released"

        def release_cohort(ticket: AdmissionTicket, _cycle: int) -> bool:
          ordinal = ticket.key.dispatch_ordinal
          ready[ordinal] = ticket
          if len(ready) != len(waves):
            return False
          if ordinal == 0:
            return True
          peer = ready[ordinal - 1]
          if "TASK_COMMIT_FINAL" not in peer.stage_seq:
            return False
          if not after_peer_input:
            return True
          state = group._grid_signals.get(peer.task.grid)
          return state is not None and "input_released" in state.completed_phases

        group.admission.final_issue_policy = release_cohort

      for name, data in seeds.items():
        store.seed_hbm(bindings[name].base_iova, data)
      store.validate_seed_coverage()
      group.load_task(entry, input_bindings=bindings)

      w1_hook = V4W1ProbeHook(
        port, target=target, program_epoch=row.expected_program_epoch, enabled=(passive and row.cu)
      )
      admissions: dict[tuple[int, int], dict[str, Any]] = {}
      reservations: list[Any] = []

      def observe(c: int, machine: TileGroup) -> None:
        port.after_step(c, machine)
        w1_hook.observe(c, machine)
        for ticket in machine.admission.tickets.values():
          key = (ticket.ctx_slot, ticket.ctx_generation)
          if ticket.accepted and key not in admissions and ticket.arena_alloc_gen is not None:
            admissions[key] = admission_record(ticket)
            if row.cu:
              reservations.append(machine.admission.cu_budget_snapshot(ticket.tile_id))

      window = drive_group(
        group,
        {0: port},
        cycle,
        budget,
        after_step=observe,
        closure_pending=port.closure_pending if row.cu else None,
      )
      w1_hook.finalize(window.end_cycle, group)
      if window.incomplete is not None:
        _write_json(dest / "incomplete.json", window.incomplete)
        raise CaptureError("INCOMPLETE", f"{row.row_key}: {window.incomplete}")
      if port.observer_errors:
        raise CaptureError("INCOMPLETE", f"{row.row_key}: {port.observer_errors[0]}")
      faults = _fault_records(group)
      residual = _residual_pending(group, {0: port})
      if faults or residual or len(admissions) != len(waves):
        raise CaptureError(
          "FAIL",
          f"{row.row_key}: faults={faults} residual={residual} admitted={len(admissions)}/{len(waves)}",
        )

      flags: list[dict[str, Any]] = []
      while (result := port.read_vme_result()) is not None:
        info = asdict(result)
        info["package_hash"] = result.package_hash.hex()
        info["vme"] = info.pop("vme_flags")
        info["rvv"] = info.pop("rvv_flags")
        flags.append(info)
      arch = dict.fromkeys(admissions, 0)
      for _, rec in window.retirements:
        if rec.field("flags_valid"):
          key = (rec.field("ctx_slot"), rec.field("ctx_generation"))
          if key in arch:
            arch[key] |= rec.field("fflags")
      outputs = {}
      for wid, (global_name, _label) in outputs_map.items():
        b = bindings[global_name]
        outputs[wid] = store.read_hbm(b.base_iova, b.size_bytes)

      save_window(
        dest,
        passive=passive,
        inputs=identity,
        admissions=list(admissions.values()),
        first_edge=first,
        window=window,
        flags=flags,
        outputs=outputs,
        nonce=session_nonce,
      )
      boundary_bytes = port.save_boundary(dest)
      _write_json(
        dest / "services.json",
        {
          "task_events": port.task_events,
          "reservations": reservations,
          "group_dma": group.dma,
          "faults": faults,
          "residual_pending": residual,
          "unclosed": window.unclosed,
          "cycles": window.end_cycle,
          "retirements": len(window.retirements),
          "arch_retire_rvv_flags": [
            {"ctx_slot": c, "ctx_generation": g, "rvv": f} for (c, g), f in sorted(arch.items())
          ],
        },
      )
      return {
        "posedge_count": int(port.abi.status().posedge_count),
        "boundary_beats": port.beat_count,
        "boundary_tickets": port.ticket_count,
        "boundary_bytes": boundary_bytes,
      }
    finally:
      port.close()


def _compress_file_deterministic_gz(src: Path) -> Path:
  """Losslessly compress a passive JSONL stream with deterministic gzip header (mtime=0, level=1)."""
  dst = src.with_name(src.name + ".gz")
  tmp = src.with_name(src.name + ".gz.tmp")
  try:
    with src.open("rb") as fin, tmp.open("wb") as raw_out:
      with gzip.GzipFile(filename="", mode="wb", compresslevel=1, fileobj=raw_out, mtime=0) as gz:
        while True:
          chunk = fin.read(1 << 20)
          if not chunk:
            break
          gz.write(chunk)
    tmp.replace(dst)
    src.unlink()
    return dst
  except Exception:
    tmp.unlink(missing_ok=True)
    raise


def _compress_passive_streams(pair_dir: Path) -> None:
  """Compress bulky passive JSONL streams in-place to .jsonl.gz; keep metadata/boundary/retirements raw."""
  passive = pair_dir / "passive"
  for name in ("edges.jsonl", "n1_pe.jsonl"):
    p = passive / name
    if p.is_file():
      _compress_file_deterministic_gz(p)
  probe_dir = passive / "probe"
  if probe_dir.is_dir():
    for p in sorted(probe_dir.glob("*.jsonl")):
      if p.is_file():
        _compress_file_deterministic_gz(p)


def _run_pair_job(job: dict[str, Any]) -> dict[str, Any]:
  t0 = time.monotonic()
  pair_dir = Path(job["pair_dir"])
  if (pair_dir / "passive/services.json").is_file() and (pair_dir / "normal/services.json").is_file():
    return {"label": job["label"], "status": "SKIPPED_EXISTING", "elapsed_s": 0.0}
  if pair_dir.exists():
    shutil.rmtree(pair_dir)
  if job["kind"] == "peak":
    pc: V4PeakCase = peak_case_map()[job["id"]]
    row = pc.to_profile_row()
    gate = pc.peer_gate
  else:
    row = profile_row_map(job["temperature"])[job["id"]]
    gate = None
  b_lim = BoundaryLimits(**job["boundary_limits"])
  try:
    _drive_one_session(
      row=row,
      builds_dir=Path(job["builds_dir"]),
      packages_dir=Path(job["packages_dir"]),
      dest=pair_dir / "normal",
      normal_dir=None,
      batch_id=job["batch_id"],
      launch_nonce=job["launch_nonce"],
      registration_sha256=job["registration_sha256"],
      session_nonce=job["normal_nonce"],
      boundary_limits=b_lim,
      edge_limits=job["edge_limits"],
      probe_limits=job["probe_limits"],
      peak_peer_gate=gate,
    )
    stats = _drive_one_session(
      row=row,
      builds_dir=Path(job["builds_dir"]),
      packages_dir=Path(job["packages_dir"]),
      dest=pair_dir / "passive",
      normal_dir=pair_dir / "normal",
      batch_id=job["batch_id"],
      launch_nonce=job["launch_nonce"],
      registration_sha256=job["registration_sha256"],
      session_nonce=job["passive_nonce"],
      boundary_limits=b_lim,
      edge_limits=job["edge_limits"],
      probe_limits=job["probe_limits"],
      peak_peer_gate=gate,
    )
    if job.get("compress_passive", False):
      _compress_passive_streams(pair_dir)
    return {"label": job["label"], "status": "OK", "elapsed_s": round(time.monotonic() - t0, 2), **stats}
  except Exception as exc:
    return {
      "label": job["label"],
      "status": "ERROR",
      "error": f"{type(exc).__name__}: {exc}",
      "elapsed_s": round(time.monotonic() - t0, 2),
    }


def _cmd_build_packages(args: argparse.Namespace) -> int:
  inv = build_all_packages(args.root / "packages")
  print(json.dumps({"built_packages": len(inv)}, sort_keys=True))
  return 0


def _cmd_enroll(args: argparse.Namespace) -> int:
  from hardware.coral_nexus.verification.checkers.cu_v4_profile_verifier import (
    _verify_builds,
    _verify_gates_r2,
    _verify_packages,
    compute_v4_profile_subject_sha256,
  )

  out_path: Path = args.out
  root: Path = args.root
  if out_path.exists():
    raise RuntimeError(f"refuse to overwrite existing enrollment {out_path}")
  out_abs = Path(os.path.abspath(str(out_path)))
  root_abs = Path(os.path.abspath(str(root)))
  if out_abs == root_abs or out_abs.is_relative_to(root_abs):
    raise RuntimeError("enrollment file must be strictly outside --root")

  prereg, prereg_sha = load_prereg(args.prereg, verify_pin=True)
  seen_inodes: dict[tuple[int, int], Path] = {}
  builds_info, work_tree_digest, cu_source_sha256 = _verify_builds(root, seen_inodes)
  _r2_info, gate_digests = _verify_gates_r2(
    root,
    seen_inodes,
    v4_25_receipt_path=None,
    work_tree_digest=work_tree_digest,
    cu_source_sha256=cu_source_sha256,
  )
  req_progs: set[tuple[str, str]] = set()
  for r in profile_row_map("cold").values():
    for p in r.programs:
      req_progs.add((r.config, p))
  for pc in peak_case_map().values():
    for p in pc.programs:
      req_progs.add((pc.target, p))
  pkg_digests, _ = _verify_packages(root, req_progs, seen_inodes)
  subject_sha = compute_v4_profile_subject_sha256(
    prereg_sha256=prereg_sha,
    observation_v2_sha256=obs_v2.CONTRACT_SHA256,
    work_tree_digest=work_tree_digest,
    builds=builds_info,
    packages=pkg_digests,
    gates=gate_digests,
  )
  used: set[str] = set()
  doc = {
    "schema": "cn_cu_v4_profile_enrollment/v1",
    "enrolled_at": int(time.time()),
    "prereg_sha256": prereg_sha,
    "observation_v2_sha256": obs_v2.CONTRACT_SHA256,
    "subject_sha256": subject_sha,
    "work_tree_digest": work_tree_digest,
    "cu_source_sha256": cu_source_sha256,
    "batch": _mint_hex32(used),
    "launch_nonce": _mint_hex32(used),
    "peak_p_batch": _mint_hex32(used),
    "peak_q_batch": _mint_hex32(used),
    "expected_measurement_pairs": len(prereg["measurements"]["active_rows"]) * 6
    + len(prereg["measurements"]["scaling_rows"]) * 6,
    "expected_peak_pairs": len(prereg["peak_diagnosis"]["pairs"]),
  }
  out_path.parent.mkdir(parents=True, exist_ok=True)
  out_path.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  os.chmod(out_path, 0o444)
  print(
    json.dumps(
      {"enrollment": str(out_path), "sha256": file_sha256(out_path), "subject_sha256": subject_sha}
    )
  )
  return 0


def _cmd_run(args: argparse.Namespace) -> int:
  prereg, _ = load_prereg(args.prereg, verify_pin=True)
  enrollment = json.loads(args.enrollment.read_text(encoding="utf-8"))
  enrollment_sha = file_sha256(args.enrollment)
  root: Path = args.root
  b_lim = dict(prereg["limits"]["boundary"])
  e_lim = dict(prereg["limits"]["edges"])
  p_lim = {s: dict(prereg["limits"]["v4_streams"][s]) for s in V4_PROBE_STREAMS}

  avoid = {
    enrollment["batch"],
    enrollment["launch_nonce"],
    enrollment["peak_p_batch"],
    enrollment["peak_q_batch"],
  }
  jobs: list[dict[str, Any]] = []
  only_rows = set(args.only_rows.split(",")) if args.only_rows else None
  only_peaks = set(args.only_peaks.split(",")) if args.only_peaks else None

  if not args.peaks_only:
    all_rows = [*prereg["measurements"]["active_rows"], *prereg["measurements"]["scaling_rows"]]
    for rspec in all_rows:
      rid = str(rspec["id"])
      if only_rows is not None and rid not in only_rows:
        continue
      for temp in ("cold", "warm"):
        for rep in (1, 2, 3):
          jobs.append(
            {
              "kind": "measurement",
              "id": rid,
              "temperature": temp,
              "label": f"{rid}/{temp}/rep{rep}",
              "pair_dir": str(root / "profile/runs" / rid / temp / f"rep{rep}"),
              "builds_dir": str(root / "builds_sync"),
              "packages_dir": str(root / "packages"),
              "batch_id": enrollment["batch"],
              "launch_nonce": enrollment["launch_nonce"],
              "registration_sha256": enrollment_sha,
              "normal_nonce": _mint_hex32(avoid),
              "passive_nonce": _mint_hex32(avoid),
              "boundary_limits": b_lim,
              "edge_limits": e_lim,
              "probe_limits": p_lim,
              "compress_passive": True,
            }
          )

  if not args.measurements_only:
    for pspec in prereg["peak_diagnosis"]["pairs"]:
      pid = str(pspec["id"])
      if only_peaks is not None and pid not in only_peaks:
        continue
      pbatch = (
        enrollment["peak_p_batch"] if pspec["launch_policy"] == "peak_p" else enrollment["peak_q_batch"]
      )
      jobs.append(
        {
          "kind": "peak",
          "id": pid,
          "temperature": "cold",
          "label": f"peak/{pid}",
          "pair_dir": str(root / "profile/peak" / pid),
          "builds_dir": str(root / "builds_sync"),
          "packages_dir": str(root / "packages"),
          "batch_id": pbatch,
          "launch_nonce": enrollment["launch_nonce"],
          "registration_sha256": enrollment_sha,
          "normal_nonce": _mint_hex32(avoid),
          "passive_nonce": _mint_hex32(avoid),
          "boundary_limits": b_lim,
          "edge_limits": e_lim,
          "probe_limits": p_lim,
          "compress_passive": True,
        }
      )

  def _lpt_rank(job: dict[str, Any]) -> tuple[int, str]:
    jid = str(job["id"])
    if jid == "dense_steady/N4_dual_2x_scale":
      return (0, str(job["label"]))
    if jid.startswith("dense_steady/"):
      return (1, str(job["label"]))
    if jid.startswith("control_mfe_prefetch/"):
      return (2, str(job["label"]))
    if jid.startswith("rvv_steady/"):
      return (3, str(job["label"]))
    if job["kind"] == "measurement":
      return (4, str(job["label"]))
    return (5, str(job["label"]))

  jobs.sort(key=_lpt_rank)
  # Pre-warm immutable row/peak oracle caches in parent before forking workers (COW shared).
  profile_row_map("cold")
  profile_row_map("warm")
  peak_case_map()

  log_path = root / "profile/run_log.jsonl"
  log_path.parent.mkdir(parents=True, exist_ok=True)
  failures = 0
  done = 0
  total = len(jobs)
  workers = max(1, int(args.workers))
  t_start = time.monotonic()
  with ProcessPoolExecutor(max_workers=workers) as pool, log_path.open("a", encoding="utf-8") as log_fh:
    futs = [pool.submit(_run_pair_job, j) for j in jobs]
    for fut in as_completed(futs):
      res = fut.result()
      done += 1
      if res["status"] == "ERROR":
        failures += 1
      log_fh.write(json.dumps(res, sort_keys=True) + "\n")
      log_fh.flush()
      if done % 10 == 0 or res["status"] == "ERROR" or done == total:
        elapsed = round(time.monotonic() - t_start, 1)
        print(
          f"[{done}/{total}] {res['label']} -> {res['status']} "
          f"({res.get('elapsed_s', 0)}s, total {elapsed}s, fails={failures})",
          flush=True,
        )
  return 1 if failures else 0


def _cmd_close_witness(args: argparse.Namespace) -> int:
  out_path: Path = args.out
  root: Path = args.root
  if out_path.exists():
    raise RuntimeError(f"refuse to overwrite existing witness {out_path}")
  out_abs = Path(os.path.abspath(str(out_path)))
  root_abs = Path(os.path.abspath(str(root)))
  if out_abs == root_abs or out_abs.is_relative_to(root_abs):
    raise RuntimeError("witness file must be strictly outside --root")

  enrollment = json.loads(args.enrollment.read_text(encoding="utf-8"))
  enrollment_sha = file_sha256(args.enrollment)
  meas_pairs = sorted((root / "profile/runs").glob("*/*/*/rep*/passive/manifest.json"))
  peak_pairs = sorted((root / "profile/peak").glob("*/passive/manifest.json"))
  file_digests: dict[str, str] = {}
  for sub_name in ("runs", "peak"):
    sub_dir = root / "profile" / sub_name
    if sub_dir.is_dir():
      for fp in sorted(sub_dir.rglob("*")):
        if fp.is_symlink():
          raise RuntimeError(f"symlink forbidden in evidence tree: {fp}")
        if fp.is_file():
          rel = fp.relative_to(root).as_posix()
          file_digests[rel] = file_sha256(fp)
  doc = {
    "schema": "cn_cu_v4_profile_witness/v1",
    "enrollment_sha256": enrollment_sha,
    "subject_sha256": enrollment["subject_sha256"],
    "closed_at": int(time.time()),
    "observed_measurement_pairs": len(meas_pairs),
    "observed_peak_pairs": len(peak_pairs),
    "file_digests_count": len(file_digests),
    "file_digests": file_digests,
  }
  out_path.parent.mkdir(parents=True, exist_ok=True)
  out_path.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  os.chmod(out_path, 0o444)
  print(json.dumps({"witness": str(out_path), "sha256": file_sha256(out_path), **doc}))
  return 0


def _dir_size_bytes(path: Path) -> int:
  return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def _cmd_smoke_probe(args: argparse.Namespace) -> int:
  """Mandatory Pre-Lock Live RTL Smoke Gate: measure peak_q margins, boundary beats & stream sizes."""
  smoke_dir: Path = args.smoke_dir
  builds_dir: Path = args.builds
  packages_dir = smoke_dir / "packages"
  if smoke_dir.exists() and args.clean:
    shutil.rmtree(smoke_dir)
  smoke_dir.mkdir(parents=True, exist_ok=True)

  smoke_peaks = [
    "cu_c2_n4_vme3_tk2_peak_p",
    "cu_c2_n4_vme3_tk2_peak_q",
    "cu_c2_n3_vme2_tk2_peak_q",
    "cu_c2_n4_vme2_tk2_peak_q",
  ]
  smoke_rows = [
    ("dense_steady/N4_dual_2x_scale", "warm"),
    ("dense_steady/B_serial", "warm"),
    ("rvv_steady/N4_dual", "warm"),
    ("control_mfe_prefetch/n1_serial", "warm"),
    ("control_mfe_prefetch/n1_prefetched", "warm"),
    ("control_w1_last_use/n3_last_use", "cold"),
    ("ablation/serial", "cold"),
    ("ablation/operand_double_only", "cold"),
    ("ablation/am_double_only", "cold"),
    ("ablation/both_double", "cold"),
  ]
  # Build only the needed smoke packages
  needed: set[tuple[str, str]] = set()
  for pid in smoke_peaks:
    pc = peak_case_map()[pid]
    for p in pc.programs:
      needed.add((pc.target, p))
  for rid, temp in smoke_rows:
    r = profile_row_map(temp)[rid]
    for p in r.programs:
      needed.add((r.config, p))
  build_all_packages(packages_dir, only_pairs=needed)

  generous_b = BoundaryLimits(max_beats=524_288, max_tickets=1024, max_file_bytes=512 << 20)
  generous_e = {
    "max_edges": 4 << 20,
    "max_edge_records": 4 << 20,
    "max_row_bytes": 16 << 10,
    "max_total_bytes": 1 << 30,
  }
  generous_p = {
    s: {
      "max_edges": 4 << 20,
      "max_edge_records": 8 << 20,
      "max_row_bytes": 16 << 10,
      "max_total_bytes": 1 << 30,
    }
    for s in V4_PROBE_STREAMS
  }
  avoid: set[str] = set()
  batch = _mint_hex32(avoid)
  lnonce = _mint_hex32(avoid)
  reg = "a" * 64
  report: dict[str, Any] = {"peaks": {}, "rows": {}}

  for pid in smoke_peaks:
    pc = peak_case_map()[pid]
    pdir = smoke_dir / "peak" / pid
    res = _run_pair_job(
      {
        "kind": "peak",
        "id": pid,
        "temperature": "cold",
        "label": f"smoke/peak/{pid}",
        "pair_dir": str(pdir),
        "builds_dir": str(builds_dir),
        "packages_dir": str(packages_dir),
        "batch_id": batch,
        "launch_nonce": lnonce,
        "registration_sha256": reg,
        "normal_nonce": _mint_hex32(avoid),
        "passive_nonce": _mint_hex32(avoid),
        "boundary_limits": {
          "max_beats": generous_b.max_beats,
          "max_tickets": generous_b.max_tickets,
          "max_file_bytes": generous_b.max_file_bytes,
        },
        "edge_limits": generous_e,
        "probe_limits": generous_p,
      }
    )
    res["disk_bytes"] = _dir_size_bytes(pdir) if pdir.exists() else 0
    report["peaks"][pid] = res
    print("SMOKE PEAK:", pid, res, flush=True)

  for rid, temp in smoke_rows:
    pdir = smoke_dir / "rows" / rid / temp
    res = _run_pair_job(
      {
        "kind": "measurement",
        "id": rid,
        "temperature": temp,
        "label": f"smoke/{rid}/{temp}",
        "pair_dir": str(pdir),
        "builds_dir": str(builds_dir),
        "packages_dir": str(packages_dir),
        "batch_id": batch,
        "launch_nonce": lnonce,
        "registration_sha256": reg,
        "normal_nonce": _mint_hex32(avoid),
        "passive_nonce": _mint_hex32(avoid),
        "boundary_limits": {
          "max_beats": generous_b.max_beats,
          "max_tickets": generous_b.max_tickets,
          "max_file_bytes": generous_b.max_file_bytes,
        },
        "edge_limits": generous_e,
        "probe_limits": generous_p,
      }
    )
    if pdir.exists():
      res["disk_bytes"] = _dir_size_bytes(pdir)
      streams_info: dict[str, dict[str, int]] = {}
      for f in (pdir / "passive/edges.jsonl", *(pdir / "passive/probe").glob("*.jsonl")):
        if f.is_file():
          lines = sum(1 for _ in f.open("rb"))
          streams_info[f.name] = {"bytes": f.stat().st_size, "lines": lines}
      res["streams"] = streams_info
    report["rows"][f"{rid}/{temp}"] = res
    print("SMOKE ROW:", rid, temp, {k: v for k, v in res.items() if k != "streams"}, flush=True)

  (smoke_dir / "smoke_report.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
  return 0


def main(argv: list[str] | None = None) -> int:
  ap = argparse.ArgumentParser(description="V4-26 Facts-Only Profile & Peak Orchestrator")
  sub = ap.add_subparsers(dest="cmd", required=True)

  p_bp = sub.add_parser("build-packages")
  p_bp.add_argument("--root", type=Path, required=True)

  p_en = sub.add_parser("enroll")
  p_en.add_argument("--root", type=Path, required=True)
  p_en.add_argument("--out", type=Path, required=True)
  p_en.add_argument("--prereg", type=Path, default=PREREG_PATH)

  p_run = sub.add_parser("run")
  p_run.add_argument("--root", type=Path, required=True)
  p_run.add_argument("--enrollment", type=Path, required=True)
  p_run.add_argument("--prereg", type=Path, default=PREREG_PATH)
  p_run.add_argument("--workers", type=int, default=4)
  p_run.add_argument("--only-rows", type=str, default=None)
  p_run.add_argument("--only-peaks", type=str, default=None)
  p_run.add_argument("--measurements-only", action="store_true")
  p_run.add_argument("--peaks-only", action="store_true")

  p_cw = sub.add_parser("close-witness")
  p_cw.add_argument("--root", type=Path, required=True)
  p_cw.add_argument("--enrollment", type=Path, required=True)
  p_cw.add_argument("--out", type=Path, required=True)

  p_sm = sub.add_parser("smoke-probe")
  p_sm.add_argument("--smoke-dir", type=Path, required=True)
  p_sm.add_argument("--builds", type=Path, required=True)
  p_sm.add_argument("--clean", action="store_true")

  args = ap.parse_args(argv)
  if args.cmd == "build-packages":
    return _cmd_build_packages(args)
  if args.cmd == "enroll":
    return _cmd_enroll(args)
  if args.cmd == "run":
    return _cmd_run(args)
  if args.cmd == "close-witness":
    return _cmd_close_witness(args)
  if args.cmd == "smoke-probe":
    return _cmd_smoke_probe(args)
  raise SystemExit(2)


if __name__ == "__main__":
  raise SystemExit(main())
