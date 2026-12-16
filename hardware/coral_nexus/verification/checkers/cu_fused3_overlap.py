"""T043: exact vfmax issue / next-chain BF16 PE intersections in a regraded C_fused pair."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from hardware.coral_nexus.verification.checkers.cu_closure import _event_key
from hardware.coral_nexus.verification.checkers.cu_edges_check import (
  CaptureError,
  events,
  fail,
  iter_pair_rows,
  owner_key,
  uint,
)
from hardware.coral_nexus.verification.checkers.cu_multi_check import _tag_key
from hardware.coral_nexus.verification.checkers.cu_workload_pe import _Capture, _Task
from hardware.coral_nexus.verification.checkers.cu_workloads_check import (
  _indexed_by_owner,
  _load_json_strict,
)
from hardware.coral_nexus.verification.checkers.rvv_at06_check import (
  FALU_FORM_TYPE,
  _bind_service_uops_to_retirements,
  _read_falu_uop_stream,
  iter_retirements_raw,
)
from hardware.coral_nexus.verification.checkers.rvv_service_check import read_service
from hardware.coral_nexus.verification.contracts.cu_perf_observation_v1 import ObservationError
from hardware.coral_nexus.verification.contracts.cu_perf_work_v2 import Route, Target
from pipeline_validator.package.instruction_coverage import decode_form

if TYPE_CHECKING:
  from hardware.coral_nexus.verification.checkers.cu_workload_run import PreparedRow

_Parent = tuple[int, int, int]
_WAITS = (3, 6, 9)


@dataclass(slots=True)
class _Timing:
  generation: int
  chain: int
  wait: dict = field(default_factory=dict)
  mac: dict[int, dict] = field(default_factory=dict)
  relu: dict[int, dict] = field(default_factory=dict)
  stripes: int = 0
  accepts: int = 0

  def add_relu(
    self, key: _Parent, items: list[dict], retired: dict, lines: dict[tuple[str, int, int], int]
  ) -> None:
    # AT-06 already matched every issue and transfer to q/u, parent, ROB, type and uop index.
    if len(items) != 2:
      fail("expected two e32m2 vfmax uops per stripe")
    for uop in items:
      if (
        key != (0, self.generation, uop["op_seq"])
        or uop["ctx_slot"] != 0
        or uop["ctx_generation"] != self.generation
        or uop["form"] != "vfmax.vv"
        or uop["sew"] != 2
        or uop["active_byte_mask"] != 0xFFFF
        or uop["active_elems"] != 4
      ):
        fail("foreign, non-ReLU or padded vfmax stripe")
      issue, returned, unit = uop["issue_edge"], uop["return_edge"], uop["unit"]
      if key[2] <= self.wait["op_seq"] or issue <= self.wait["retire_edge"]:
        fail("vfmax before its own chain WAIT")
      # One physical witness is sufficient per distinct edge, even on dual issue.
      if issue not in self.relu:
        self.relu[issue] = {
          **uop,
          **retired,
          "block_id": self.chain,
          "issue_line": lines["issue", issue, unit],
          "return_line": lines["return", returned, unit],
          "service_issue_line": issue + 1,
          "service_return_line": returned + 1,
        }
    self.stripes += 1

  def add_mac(self, route: Route, pe: dict, edge: int, line: int, parent: dict) -> None:
    # Keep the full tag: its ROB bits are not part of the architectural retirement key.
    ctx, gen, seq = _tag_key(pe["tag"])
    if (
      (ctx, gen) != (0, self.generation)
      or route.owner[1:3] != (ctx, gen)
      or route.chain != self.chain
      or pe["tag"] != parent["tag"]
      or not parent["e2_edge"] < edge <= parent["retire_edge"]
      or pe["stage"] != "bf16_pe_accept"
      or pe["mask"] != (1 << 64) - 1
      or pe["valid_lanes"] != 32
    ):
      fail("foreign, misrouted or padded BF16 PE accept")
    self.accepts += 1
    if edge not in self.mac:
      self.mac[edge] = {
        **parent,
        "edge": edge,
        "line": line,
        "ctx_slot": ctx,
        "ctx_generation": gen,
        "op_seq": seq,
        "phase_generation": route.phase,
        "logical_chain": route.chain,
        "incarnation": route.incarnation,
        "instance": route.instance,
        "am_bank": route.bank,
        "pe_block": pe["pe_block"],
        "strip": pe["strip"],
        "mask": pe["mask"],
        "valid_lanes": pe["valid_lanes"],
      }

  def intersect(self, following: _Timing) -> dict:
    if self.generation != following.generation or following.chain != self.chain + 1:
      raise CaptureError("input_error", "expected adjacent chains in one generation")
    edges = sorted(self.relu.keys() & following.mac.keys())
    return {
      "edges": edges,
      "count": len(edges),
      "witnesses": [{"edge": e, "relu": self.relu[e], "mac": following.mac[e]} for e in edges],
    }


@dataclass(slots=True)
class _Wave:
  task: _Task
  times: list[_Timing]
  retired: dict[int, dict] = field(default_factory=dict)

  def summary(self, measured: list[dict] | None) -> dict:
    facts: list[dict] = []
    for t in self.times:
      if t.stripes != 32 or t.accepts != 256 or "success_edge" not in t.wait or "w6_edge" not in t.wait:
        raise CaptureError("INCOMPLETE", f"C{t.chain}: missing vfmax, PE, WAIT or publication evidence")
      first, last = min(t.mac), max(t.mac)
      if not last < t.wait["w6_edge"] <= t.wait["success_edge"] < min(t.relu):
        fail("MAC, publication, successful WAIT and ReLU out of order")
      route = t.mac[first]
      if not t.wait["incarnation"] == t.wait["w6_incarnation"] == route["incarnation"]:
        fail("WAIT, W6 and PE route incarnations differ")
      block = {
        "block_id": t.chain,
        "wave_id": self.task.wave.wave_id,
        "dispatch_ordinal": self.task.owner[5],
        "first_mac_edge": first,
        "last_mac_edge": last,
        "useful_macs": t.accepts * 32,
        "ctx_slot": route["ctx_slot"],
        "ctx_generation": route["ctx_generation"],
        "phase_generation": route["phase_generation"],
        "logical_chain": route["logical_chain"],
        "incarnation": route["incarnation"],
        "instance": route["instance"],
        "am_bank": route["am_bank"],
      }
      if measured is not None and block != measured[t.chain]:
        fail("regraded VME block differs from physical route or MAC edges")
      facts.append(
        {
          **block,
          "wait": t.wait,
          "mac_edges": len(t.mac),
          "last_mac": t.mac[last],
          "first_relu": t.relu[min(t.relu)],
          "relu_issue_edges": len(t.relu),
          "relu_stripes": t.stripes,
          "relu_uops": 2 * t.stripes,
          "relu_elements": 8 * t.stripes,
        }
      )
    return {
      "generation": self.task.owner[2],
      "blocks": facts,
      "pairs": {f"C{i}_C{i + 1}": self.times[i].intersect(self.times[i + 1]) for i in (0, 1)},
      "wait_edges": [t.wait["retire_edge"] for t in self.times],
      "last_mac_edge": max(b["last_mac_edge"] for b in facts),
      "first_relu_issue": min(b["first_relu"]["issue_edge"] for b in facts),
      "mac_edges": len({edge for t in self.times for edge in t.mac}),
      "relu_issue_edges": len({edge for t in self.times for edge in t.relu}),
      "relu_uops": sum(b["relu_uops"] for b in facts),
      "relu_elements": sum(b["relu_elements"] for b in facts),
    }


def _waves(item: PreparedRow, window: dict, report: dict) -> dict[tuple[int, int], _Wave]:
  row = item.row
  bounds = _indexed_by_owner(report, "wave_windows")
  target = Target(
    item.target["name"],
    "BF16-MAC-TK2",
    item.identity["library_sha256"],
    item.target["capabilities"]["physical_instance_count"],
    item.target["capabilities_sha256"],
  )
  if (
    (row.name, row.workload, target.name, target.instances) != ("C_fused", "fused", "cu_c2_n3", 3)
    or len(bounds) != len(row.waves)
    or tuple(w.warmup for w in row.waves) != ((True, False) if row.temperature == "warm" else (False,))
  ):
    raise CaptureError("input_error", "expected the original three-block C_fused schedule")
  waves = {}
  scheduled = dict(enumerate(row.waves))
  for admission in events(window, "admissions"):
    owner = owner_key(admission["owner"])
    key = owner[1], owner[2]
    bound = bounds.pop(key, None)
    spec = scheduled.pop(owner[5], None)
    if owner[:2] != (0, 0) or bound is None or spec is None:
      raise CaptureError("input_error", "foreign or repeated C_fused admission")
    if spec.slot != "A" or spec.wave_id != bound["wave_id"] or spec.warmup is not bound["warmup"]:
      raise CaptureError("input_error", "wrong C_fused slot, generation or priming assignment")
    task = _Task(spec, admission, bound, item.images["A"], item.progress["A"], target)
    waves[key] = _Wave(task, [_Timing(key[1], i) for i in range(3)])
  if bounds:
    raise CaptureError("INCOMPLETE", "missing C_fused admission")
  return waves


def _falu(
  item: PreparedRow,
  passive: Path,
  waves: dict[tuple[int, int], _Wave],
  report: dict,
  blocks: dict[_Parent, int],
) -> None:
  last = report["observation_window_edges"]
  sites = {
    s["pc"]: s["operand"]
    for s in item.progress["A"]["helper_sites"]
    if s["csr"] == "nexus.event.wait" and s["operand"] in _WAITS
  }
  raw = []
  parents = set()
  stream = iter_retirements_raw(passive / "retirements.jsonl", first_edge=1, last_edge=last)
  for line, (edge, r) in enumerate(stream, 1):
    key = r["ctx_slot"], r["ctx_generation"], r["op_seq"]
    wave = waves.get((key[0], key[1]))
    if wave is None:
      raise CaptureError("input_error", "retirement from a foreign generation")
    wave.task.retire(edge, r)  # Includes the sealed ELF, loop PC, op_seq and dynamic CU_SELECT checks.
    seq, pc = key[2], r["pc"]
    form = decode_form(r["instruction"])
    if form in FALU_FORM_TYPE:
      raw.append((edge, r))
      if form == "vfmax.vv":
        parents.add(key)
    if pc in sites:
      slot = sites[pc]
      wait = wave.times[_WAITS.index(slot)].wait
      if wait:
        fail("duplicate retired chain WAIT")
      wait.update(slot=slot, pc=pc, op_seq=seq, retire_edge=edge, retire_line=line)
    if form == "vfmax.vv" or seq in wave.task.ops:
      wave.retired[seq] = {"pc": pc, "retire_edge": edge, "retire_line": line}
  for wave in waves.values():
    task = wave.task
    if (
      next(task.pcs, None) is not None or +task.audit or task.current or any(not t.wait for t in wave.times)
    ):
      raise CaptureError("INCOMPLETE", "missing linked path, matrix parent or retired WAIT")
  if parents != blocks.keys() or any(type(i) is not int or i not in range(3) for i in blocks.values()):
    raise CaptureError("input_error", "C-address map differs from retired vfmax identities")
  probe = passive / "probe"
  header, uops = _read_falu_uop_stream(
    probe / "rvv_falu_uop.jsonl", expected_rs_lanes=2, expected_last_edge=last
  )
  if any((u["ctx_slot"], u["ctx_generation"]) not in waves for u in uops):
    raise CaptureError("input_error", "foreign FALU owner or generation")
  service, rows = read_service(probe / "rvv_service.jsonl")
  if header["vlenb"] != 16 or service["rs_lanes"] != 2:
    raise CaptureError("input_error", "not an original C2 FALU capture")
  joined = _bind_service_uops_to_retirements(
    rows,
    service,
    report["rvv_service"]["including_priming"],
    uops,
    raw,
    admitted=set(waves),
    first_edge=1,
    last_edge=last,
  )
  lines = {(r["event"], r["edge"], r["unit"]): line for line, r in enumerate(uops, 2)}
  for key, items in joined["uops_by_inst"].items():
    wave = waves[key[0], key[1]]
    for uop in items:
      if not wave.task.first <= uop["issue_edge"] < uop["return_edge"] <= wave.task.last:
        fail("FALU uop outside its own admission-to-ACK window")
    if key in blocks:
      wave.times[blocks[key]].add_relu(key, items, wave.retired[key[2]], lines)


def _require_release(tile: dict, success: dict) -> None:
  """A frontend indication is not itself a W6 release; both must occupy this DUT edge."""
  expected = _event_key({**success, "tile_id": 0, "scope": 0})
  found = False
  for event in events(tile, "closure"):
    if event["stage"] != "wait_release" or event["logical_slot"] != success["logical_slot"]:
      continue
    if found or _event_key(event) != expected or not uint(event, "ok", 1):
      fail("duplicate, canceled or misattributed WAIT release")
    found = True
  if not found:
    raise CaptureError("INCOMPLETE", "missing same-edge W6 WAIT release")


def _physical(
  passive: Path, window: dict, waves: dict[tuple[int, int], _Wave], run: str, epoch: int
) -> None:
  # Replay T040 in one pass. Its sample validates the live grant, full tag, selector,
  # operand group, phase, bank, move key and strip. Never assume instance zero won.
  capture = _Capture({w.task.owner: w.task for w in waves.values()}, 3, epoch)
  group: list[dict] = [{} for _ in range(3)]
  lines = [0] * 3
  parents: dict[int, dict] = {}
  for line, row in enumerate(iter_pair_rows(passive, window, instances=3), 2):
    if row["run"] != run:
      raise CaptureError("input_error", "PE stream belongs to a different regraded run")
    inst = row["instance"]
    group[inst], lines[inst] = row, line
    if (line - 1) % len(group):  # header, then one row per physical instance in arbitrary order
      continue
    edge = row["edge"]
    capture.sample(group, lines, edge)
    for event in group[0]["frontend"]:
      if event["stage"] == "e2":
        tag = event["tag"]
        ctx, gen, seq = _tag_key(tag)
        wave = waves[ctx, gen]
        if wave.task.ops[seq].step == "mac":
          parents[tag] = {
            **wave.retired[seq],
            "tag": tag,
            "operation": event["operation"],
            "move_key": event["move_key"],
            "operand_group": event["operand_group"],
            "e2_edge": edge,
            "e2_line": lines[0],
          }
      elif event["stage"] == "wait_success" and event["logical_slot"] in _WAITS:
        _require_release(group[0], event)
        pair = uint(event, "ctx_slot"), uint(event, "ctx_generation")
        if pair not in waves:
          raise CaptureError("input_error", "foreign WAIT success owner or generation")
        wave = waves[pair]
        wait = wave.times[_WAITS.index(event["logical_slot"])].wait
        if "success_edge" in wait or uint(event, "frame_generation") != wave.task.frame:
          fail("duplicate or foreign WAIT success")
        wait.update(success_edge=edge, success_line=lines[0], incarnation=uint(event, "incarnation"))
    for event in group[0]["terminal"]:
      if event["logical_slot"] in _WAITS:
        owner = owner_key(event["owner"])
        wave = waves[owner[1], owner[2]]
        wait = wave.times[_WAITS.index(event["logical_slot"])].wait
        wait.update(w6_edge=edge, w6_line=lines[0], w6_incarnation=event["incarnation"])
    for inst, physical in enumerate(group):
      for pe in physical["compute"]:
        ctx, gen, seq = _tag_key(pe["tag"])
        wave = waves[ctx, gen]
        route = wave.task.ops[seq].block.route
        if route is None:
          fail("PE accept without a physical route")
        wave.times[route.chain].add_mac(route, pe, edge, lines[inst], parents[pe["tag"]])
  for wave in waves.values():
    if sum(wave.task.finish(run)) != 24576:
      fail("incomplete three-block MAC volume")


def check_overlap(item: PreparedRow, passive: Path, report: dict, blocks: dict[_Parent, int]) -> dict:
  """Join a fresh regrade and check_values' per-parent C provenance, including all priming work."""
  try:
    window = _load_json_strict(passive / "window.json")
    last = uint(window["status"]["0"], "posedge_count", 32)
    if uint(window, "first_edge") != 1 or last != report["observation_window_edges"]:
      raise CaptureError("input_error", "mismatched DUT observation window")
    waves = _waves(item, window, report)
    _falu(item, passive, waves, report, blocks)
    vme = report["vme_edges"]
    _physical(passive, window, waves, vme["run"], item.identity["program_epoch"])
    (measured,) = (w for w in waves.values() if not w.task.wave.warmup)
    result = measured.summary(vme["blocks"])
    if len(vme["blocks"]) != 3 or result["mac_edges"] != vme["any_vme_mac_edges"]:
      fail("measured PE population differs from regrade")
    result["run"] = vme["run"]
    result["priming"] = [w.summary(None) for w in waves.values() if w.task.wave.warmup]
    return result
  except CaptureError:
    raise
  except ObservationError as exc:
    raise CaptureError(exc.code, exc.detail) from exc
  except (KeyError, ValueError, TypeError, IndexError, AttributeError) as exc:
    raise CaptureError("INCOMPLETE", f"missing or malformed fused timing evidence: {exc}") from exc
