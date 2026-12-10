"""C053 passive trace-capture wiring for oneTile RTL cosim runs.

Minimal V-side verification glue: attaches the existing passive ``C041TraceObserver`` and arms
``CN041_PROBE_DIR`` around one real RTL session, then seals the ``cn_c041_trace_archive/v1``
window and runs the existing C1-C3 checkers AFTER ``port.close()`` so the simulation-side probe
flushes its trailer.

This module never mutates functional state, never synthesizes completions/faults/lease releases,
and never alters any driver's verdict or exit code.
"""

from __future__ import annotations

import os
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ..config import HardwareConfig
from ..trace import Tracer
from .c041_trace import (
  END_CAPTURE_POINT,
  END_RUN_TERMINAL,
  ArchiveResult,
  Blob,
  C041TraceObserver,
  EndBoundary,
)
from .rtl_backend import RtlTileBackend

PROBE_ENV = "CN041_PROBE_DIR"


@contextmanager
def probe_env(probe_dir: Path) -> Iterator[Path]:
  """Arm ``CN041_PROBE_DIR`` for one RTL session and restore the previous value on exit."""
  target = Path(probe_dir)
  target.mkdir(parents=True, exist_ok=True)
  previous = os.environ.get(PROBE_ENV)
  os.environ[PROBE_ENV] = str(target.resolve())
  try:
    yield target
  finally:
    if previous is None:
      os.environ.pop(PROBE_ENV, None)
    else:
      os.environ[PROBE_ENV] = previous


class _TeeTracer(Tracer):
  """Passive fan-out tracer: forwards every call verbatim to two independent tracers."""

  def __init__(self, primary: Tracer, secondary: Tracer, hw: HardwareConfig) -> None:
    super().__init__(hw)
    self._primary = primary
    self._secondary = secondary

  def instant(self, track: str, thread: str, name: str, cycle: int, args: dict | None = None) -> None:
    self._primary.instant(track, thread, name, cycle, args)
    self._secondary.instant(track, thread, name, cycle, args)

  def complete(
    self,
    track: str,
    thread: str,
    name: str,
    start_cycle: int,
    end_cycle: int,
    args: dict | None = None,
    category: str | None = None,
  ) -> None:
    self._primary.complete(track, thread, name, start_cycle, end_cycle, args, category)
    self._secondary.complete(track, thread, name, start_cycle, end_cycle, args, category)

  def counter(
    self, track: str, name: str, cycle: int, value: float, unit: str = "", thread: str | None = None
  ) -> None:
    self._primary.counter(track, name, cycle, value, unit, thread)
    self._secondary.counter(track, name, cycle, value, unit, thread)

  def counter_if_changed(
    self, track: str, name: str, cycle: int, value: float, unit: str = "", thread: str | None = None
  ) -> None:
    self._primary.counter_if_changed(track, name, cycle, value, unit, thread)
    self._secondary.counter_if_changed(track, name, cycle, value, unit, thread)

  def begin(self, track: str, thread: str, name: str, cycle: int, args: dict | None = None) -> None:
    self._primary.begin(track, thread, name, cycle, args)
    self._secondary.begin(track, thread, name, cycle, args)

  def end(self, track: str, thread: str, name: str, cycle: int) -> None:
    self._primary.end(track, thread, name, cycle)
    self._secondary.end(track, thread, name, cycle)

  def flow_start(
    self, track: str, thread: str, name: str, cycle: int, key: str, args: dict | None = None
  ) -> None:
    self._primary.flow_start(track, thread, name, cycle, key, args)
    self._secondary.flow_start(track, thread, name, cycle, key, args)

  def flow_step(
    self, track: str, thread: str, name: str, cycle: int, key: str, args: dict | None = None
  ) -> None:
    self._primary.flow_step(track, thread, name, cycle, key, args)
    self._secondary.flow_step(track, thread, name, cycle, key, args)

  def flow_end(
    self, track: str, thread: str, name: str, cycle: int, key: str, args: dict | None = None
  ) -> None:
    self._primary.flow_end(track, thread, name, cycle, key, args)
    self._secondary.flow_end(track, thread, name, cycle, key, args)


class CosimTraceSession:
  """Passive wrapper around ``C041TraceObserver`` for one RTL cosim case/mode."""

  def __init__(
    self,
    *,
    out_dir: Path,
    probe_dir: Path,
    hw: HardwareConfig,
    run_id: str,
    window_id: str,
    scenario_id: str,
    t_id: str,
    extra_tracer: Tracer | None = None,
    config_refs: Mapping[str, Any] | None = None,
    notes: str = "",
  ) -> None:
    self.out_dir = Path(out_dir)
    self.probe_dir = Path(probe_dir)
    self.hw = hw
    self.notes = notes
    self._config_refs: dict[str, Any] = {
      "seed_list": ["deterministic"],
      "backpressure_config_ref": "none",
      "inject_plan_ref": "none",
      "delay_config_ref": "none",
      **(dict(config_refs) if config_refs else {}),
    }
    self.observer = C041TraceObserver(
      out_dir=self.out_dir, hw=hw, run_id=run_id, window_id=window_id, scenario_id=scenario_id, t_id=t_id
    )
    self._extra_tracer = extra_tracer
    self._tracer: Tracer | None = None

  @property
  def tracer(self) -> Tracer:
    if self._tracer is None:
      if self._extra_tracer is None:
        self._tracer = self.observer.tracer
      else:
        self._tracer = _TeeTracer(self.observer.tracer, self._extra_tracer, self.hw)
    return self._tracer

  def bind(self, ports: Mapping[int, RtlTileBackend]) -> None:
    self.observer.bind(ports)

  def step(self, cycle: int, group: Any) -> None:
    self.observer.step(cycle, group)

  def finish(
    self,
    *,
    end_cycle: int,
    fault_segment: bool = False,
    blobs: Sequence[Blob] = (),
    final_memory: bytes | None = None,
    run_checkers: bool = True,
  ) -> ArchiveResult:
    """Seal the trace archive AFTER ``port.close()`` has flushed ``probes.txt``."""
    boundary = EndBoundary(END_CAPTURE_POINT if fault_segment else END_RUN_TERMINAL, int(end_cycle))
    window_kind = "fault_segment" if fault_segment else "full"
    probe_path = self.probe_dir / "probes.txt"
    return self.observer.finish(
      end=boundary,
      window_kind=window_kind,
      config_refs=self._config_refs,
      blobs=blobs,
      final_memory=final_memory,
      probe_file=probe_path,
      run_checkers=run_checkers,
      notes=self.notes,
    )


def trace_summary(result: ArchiveResult) -> dict[str, Any]:
  """Compact trace-archive receipt embedded in ``report.json`` / ``native_diagnosis.json``."""
  report = result.report or {}
  checker_rows = report.get("checker") or ()
  statuses = {
    str(row["name"]): row.get("status")
    for row in checker_rows
    if isinstance(row, Mapping) and "name" in row
  }
  return {
    "dir": result.dir.name,
    "window_sha256": result.window_sha256,
    "evidence_sha256": result.evidence_sha256,
    "record_count": result.record_count,
    "checker_verdict": report.get("t_verdict"),
    "g2_pass": report.get("g2_pass"),
    "probe_status": report.get("probe_status"),
    "checker_statuses": statuses,
  }
