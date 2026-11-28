#!/usr/bin/env python3
"""In-container driver for the W7-03 observer tests (C041).

Runs inside `coral-nexus-builder:c002` against the real `libcn_cosim_stub.so`: the stub library
is built against the image's glibc and cannot dlopen on the host, so anything that constructs
`RtlTileBackend` in-process belongs here. The host test (`test_w7_c041_checkers.py`) launches this
driver and asserts on the JSON it writes plus the sealed archive the runner grades in-container
(`run_checkers=True` exercises the observer's own checker integration end to end).

Scenarios (one process run covers all three):
  round_trip   hand-made TickObservations -> C041TraceObserver -> sealed full archive, checked
  not_before   `g2t_not_before` withholds only the first presentation of the header
  failing      an observer that raises never changes a step; a negative not_before is refused

Output: <out>/observer_report.json plus the archive tree under <out>/trace/.
"""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path

TILE = 0
TASK = {
  "launch_generation": 1,
  "root_launch_generation": 1,
  "dispatch_ordinal": 0,
  "task_id": 7,
  "context_handle": 0,
}
CTX = {"ctx_slot": 0, "ctx_generation": 3}
CONFIG_REFS = {
  "seed_list": ["golden-input-sha256"],
  "backpressure_config_ref": "ready_seed=0;no t2g ready override",
  "inject_plan_ref": "none",
  "delay_config_ref": "g2t_not_before=none",
}


def _bootstrap_packages(repo_root: Path) -> None:
  """Load `pipeline_validator[.cosim]` without triggering xdsl in `pipeline_validator/__init__.py`."""
  pv_pkg = types.ModuleType("pipeline_validator")
  pv_pkg.__path__ = [str(repo_root / "pipeline_validator")]
  cosim_pkg = types.ModuleType("pipeline_validator.cosim")
  cosim_pkg.__path__ = [str(repo_root / "pipeline_validator/cosim")]
  sys.modules["pipeline_validator"] = pv_pkg
  sys.modules["pipeline_validator.cosim"] = cosim_pkg


def run_all(repo_root: Path, so_path: Path, out_dir: Path) -> None:
  _bootstrap_packages(repo_root)
  lib = repo_root / "hardware" / "coral_nexus" / "scripts" / "lib"
  for path in (str(lib),):
    if path not in sys.path:
      sys.path.insert(0, path)
  from pipeline_validator.config import HardwareConfig
  from pipeline_validator.cosim import abi as cn_abi, c041_trace as fmt, rtl_backend, wire
  from pipeline_validator.cosim.tile_port import BoundaryMessage

  report: dict[str, object] = {"schema": "cn_w7_observer_in_container/v1"}
  hw = HardwareConfig()

  # ---- round trip: hand-made observations -> sealed archive -> run_checkers ---------------------
  port = rtl_backend.RtlTileBackend(TILE, library=so_path, is_unit_stub=True)
  try:
    obs = fmt.C041TraceObserver(
      out_dir=out_dir / "trace", hw=hw, run_id="r", window_id="w", scenario_id="s", t_id="T-01"
    )
    t_id_refused = False
    try:
      fmt.C041TraceObserver(
        out_dir=out_dir / "x", hw=hw, run_id="r", window_id="w", scenario_id="s", t_id="C041"
      )
    except fmt.TraceObserverError:
      t_id_refused = True
    report["t_id_refused"] = t_id_refused
    obs.tracer.instant("TileGroup", "Boundary:Retirement", "retire_ready", 2, {"tile_id": TILE, **TASK})
    obs.bind(ports={TILE: port})
    frame = wire.pack("RETIRE_READY", {**TASK, **CTX, "drain_evidence_seq": 31}, message_seq=0)
    ctrl_slot = next(
      int(s["slot_id"]) for s in port.slot_specs if s["channel"] == "CTRL" and s["dir"] == "T2G"
    )
    record = cn_abi.CollectedRecord(
      slot_id=ctrl_slot,
      kind=cn_abi.CN_REC_T2G_BEAT,
      byte_len=len(frame),
      metadata_kind=cn_abi.CN_META_NONE,
      metadata_value=0,
      data=frame,
    )

    def tick(cycle: int, posedge: int, records: tuple = ()) -> rtl_backend.TickObservation:
      return rtl_backend.TickObservation(
        cycle=cycle,
        posedge=posedge,
        program_input_gated=False,
        presented=(),
        g2t_accepted=(),
        records=records,
        withheld=(),
        t2g_body=(),
      )

    obs.observe_tick(TILE, tick(1, 1))
    obs.observe_tick(TILE, tick(2, 2, (record,)))
    obs.step(2)
    result = obs.finish(
      end=fmt.EndBoundary("run_terminal", 3),
      window_kind="full",
      config_refs=CONFIG_REFS,
      blobs=[fmt.Blob("initial_memory", "input", b"\x01")],
      run_checkers=True,
    )
    report["round_trip"] = {"record_count": result.record_count, "report": result.report}
  finally:
    port.close()

  # ---- g2t_not_before: only the first presentation of the header is withheld --------------------
  seen: list[tuple[int, tuple, tuple]] = []
  port = rtl_backend.RtlTileBackend(
    TILE,
    library=so_path,
    is_unit_stub=True,
    g2t_not_before=lambda msg: 4 if msg.message_type == "RETIRE" else 0,
  )
  control = rtl_backend.RtlTileBackend(TILE, library=so_path, is_unit_stub=True)
  try:
    port.attach_observer(
      lambda observation: seen.append((observation.cycle, observation.presented, observation.withheld))
    )
    control.attach_observer(
      lambda observation: (
        seen.append((observation.cycle, observation.presented, observation.withheld))
        if observation.cycle == 1
        else None
      )
    )
    fields = {**TASK, "tile_id": TILE, **CTX, "arena_alloc_gen": 5}
    frame = port.send(
      BoundaryMessage(message_type="RETIRE", channel="CTRL", direction="G2T", fields=fields)
    )
    control.send(BoundaryMessage(message_type="RETIRE", channel="CTRL", direction="G2T", fields=fields))
    for cycle in range(1, 6):
      port.step(cycle)
    control.step(1)
    decoded = wire.unpack(frame, port=(wire.CHANNELS.index("CTRL"), wire.DIRS.index("G2T")))
    report["not_before"] = {
      "message_seq": decoded.message_seq,
      "seen": [(cycle, bool(presented), bool(withheld)) for cycle, presented, withheld in seen],
      "observer_errors": {"port": list(port.observer_errors), "control": list(control.observer_errors)},
      "credit_invariant": {
        "port": port.credit_invariant_holds(),
        "control": control.credit_invariant_holds(),
      },
    }
  finally:
    port.close()
    control.close()

  # ---- failing observer: the step is unchanged; a negative not_before is refused ----------------
  errors_before: list[str] = []

  def explode(_observation: rtl_backend.TickObservation) -> None:
    raise RuntimeError("observer bug")

  port = rtl_backend.RtlTileBackend(TILE, library=so_path, is_unit_stub=True)
  try:
    port.attach_observer(explode)
    port.send(
      BoundaryMessage(
        message_type="RETIRE",
        channel="CTRL",
        direction="G2T",
        fields={**TASK, "tile_id": TILE, **CTX, "arena_alloc_gen": 5},
      )
    )
    port.step(1)
    port.step(2)
    errors_before = list(port.observer_errors)
  finally:
    port.close()
  negative_refused = False
  negative_port = rtl_backend.RtlTileBackend(
    TILE, library=so_path, is_unit_stub=True, g2t_not_before=lambda msg: -1
  )
  try:
    # `g2t_not_before` is validated when its verdict is first used, at send time.
    negative_port.send(
      BoundaryMessage(
        message_type="RETIRE",
        channel="CTRL",
        direction="G2T",
        fields={**TASK, "tile_id": TILE, **CTX, "arena_alloc_gen": 5},
      )
    )
  except cn_abi.CnAbiError:
    negative_refused = True
  finally:
    negative_port.close()
  report["failing"] = {"observer_errors": errors_before, "negative_not_before_refused": negative_refused}

  out_dir.mkdir(parents=True, exist_ok=True)
  (out_dir / "observer_report.json").write_text(json.dumps(report, sort_keys=True, indent=2) + "\n")


def main(argv: list[str]) -> int:
  if len(argv) != 3:
    print("usage: in_container_observer.py <repo_root> <stub.so> <out_dir>", file=sys.stderr)
    return 2
  repo_root, so_path, out_dir = Path(argv[0]), Path(argv[1]), Path(argv[2])
  try:
    run_all(repo_root, so_path, out_dir)
  except Exception as exc:  # the host side must see the failure, not a missing file
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "observer_error.txt").write_text(f"{type(exc).__name__}: {exc}\n")
    raise
  return 0


if __name__ == "__main__":
  sys.exit(main(sys.argv[1:]))
