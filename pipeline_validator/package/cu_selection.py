"""Single-origin uint16 selection proof for the R5 progress interpreter."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, TypeVar

from .binding_ir import PackageError
from .instruction_coverage import V4_MAX_PATHS, V4_MAX_TOTAL_STEPS

if TYPE_CHECKING:
  from .cu_progress import CuProgressInspection, Value

_StateT = TypeVar("_StateT")
_ResultT = TypeVar("_ResultT")


U16_MAX = (1 << 16) - 1


def selection_node(policy: dict) -> dict | None:
  """The policy validator has already bounded expression depth, offsets and permissions."""
  todo = [output["value"] for output in policy["outputs"]]
  result = None
  while todo:
    node = todo.pop()
    if node["op"] == "binding_select":
      if result is not None and result != node:
        raise PackageError("CU_SELECTION_SOURCE", "outputs", "cannot prove independent selections")
      result = node
    else:
      todo.extend(node.get("in", ()))
  return result


@dataclass(slots=True)
class Selection:
  node: dict
  index: int
  load_seq: int | None = None
  submit_seq: int | None = None
  move: tuple[int, int] | None = None

  def load(self, binding: int, offset: int, seq: int, pc: int) -> bool:
    if binding != self.node["selector_binding"] or offset != self.node["selector_offset"]:
      return False
    if self.load_seq is not None:
      raise PackageError("CU_SELECTION_SOURCE", f"ELF.text+{pc:#x}", "second selector load incarnation")
    self.load_seq = seq
    return True

  def submit(
    self,
    row: dict,
    owner: tuple[int, int],
    stages: dict[str, Value],
    l2: int,
    length: int,
    seq: int,
    pc: int,
  ) -> None:
    path = f"ELF.text+{pc:#x}"
    controlled = any(value.stride for value in stages.values())
    if not controlled:
      if self.move is not None:
        return
      # Before the guard, only the completed input supplying the selector is needed.
      # In particular, do not prefetch the candidates and select by a later Frame read.
      binding = row["binding"]
      if (
        binding != self.node["selector_binding"]
        or row["direction"] != "l2_to_frame"
        or not l2 <= self.node["selector_offset"] <= l2 + length - 2
        or (
          binding == self.node["binding"]
          and any(l2 < off + self.node["slice_bytes"] and off < l2 + length for off in self.node["offsets"])
        )
      ):
        raise PackageError("CU_SELECTION_SOURCE", path, "unguarded MOVE or constant instead of selector")
      return
    if (
      self.load_seq is None
      or self.move is not None
      or row["carrier"] != "dynamic_range"
      or not stages["l2_offset"].stride
      or row["direction"] != "l2_to_frame"
      or row["binding"] != self.node["binding"]
    ):
      raise PackageError("CU_SELECTION_SOURCE", path, "expected one selector-derived input MOVE")
    offsets = self.node["offsets"]
    if l2 != offsets[self.index] or length != self.node["slice_bytes"]:
      raise PackageError("CU_SELECTION_MAPPING", path, f"wrong input slice at index {self.index}")
    # Every intermediate affine value is nondecreasing and fits RV32 through 65535.
    # Length is constant. If either 33-bit end exceeds its envelope at the first
    # illegal index, that same end will reject the entire remaining suffix.
    first_bad = len(offsets)
    if first_bad <= U16_MAX and all(
      stages[field].at(first_bad) + length <= row[field] + row["byte_length"]
      for field in ("l2_offset", "frame_offset")
    ):
      raise PackageError("CU_SELECTION_DOMAIN", path, f"MOVE admits out-of-domain index {first_bad}")
    self.move = owner
    self.submit_seq = seq


# Select input bytes, not a different control or output schedule. In particular
# PE slice identities and vector store masks are common to all Contexts.
_CASE_FIELDS = frozenset(
  {
    "dynamic_sources",
    "memory_spans",
    "submissions",
    "value_nodes",
    "value_versions",
    "deliveries",
  }
)


def audit_selection(
  node: dict, replay: Callable[[Selection], CuProgressInspection]
) -> CuProgressInspection:
  """Replay all legal values, retaining only the differing fields for each case."""
  first = Selection(node, 0)
  result = replay(first)
  if first.move is None:
    raise PackageError("CU_SELECTION_SOURCE", "outputs", "no guarded input MOVE")
  common = result.report
  cases: list[dict[str, Any]] = [{}]
  for index in range(1, len(node["offsets"])):
    current = Selection(node, index)
    report = replay(current).report
    if (current.load_seq, current.submit_seq, current.move) != (
      first.load_seq,
      first.submit_seq,
      first.move,
    ):
      raise PackageError("CU_SELECTION_SOURCE", "outputs", "ambiguous selector provenance")
    # Optional proof records (notably frame_reuse) must be present on every
    # path or none. Previously demoted case fields still belong to the schema.
    if ("frame_reuse" in report) != ("frame_reuse" in common):
      raise PackageError("CU_UNPROVED_CONTROL_FLOW", "outputs", "selection changes proof fields")
    case = {}
    for key, value in report.items():
      if key in common:
        if value == common[key]:
          continue
        if key not in _CASE_FIELDS:
          raise PackageError("CU_UNPROVED_CONTROL_FLOW", key, "selection changes invariant field")
        previous = common.pop(key)
        for prior in cases:
          prior[key] = previous
      case[key] = value
    cases.append(case)
  common["selection"] = {
    "schema": "cn_cu_selection/v1",
    "selector_binding": node["selector_binding"],
    "selector_offset": node["selector_offset"],
    "load_seq": first.load_seq,
    "submit_seq": first.submit_seq,
    "cases": cases,
  }
  return result


def v4_selection_nodes(policy: dict[str, Any]) -> list[tuple[int, dict[str, Any]]]:
  """Locate all binding_select nodes in policy['values'] and enforce one shared selector origin."""
  found: list[tuple[int, dict[str, Any]]] = []
  origin: tuple[int, int, int] | None = None
  for vid, node in enumerate(policy["values"]):
    if node.get("op") != "binding_select":
      continue
    cur = (int(node["selector_binding"]), int(node["selector_offset"]), len(node["offsets"]))
    if origin is None:
      origin = cur
    elif cur != origin:
      raise PackageError(
        "CU_SELECTION_SOURCE",
        f"values[{vid}]",
        "cannot prove independent binding_select origins or domains",
      )
    if not 1 <= cur[2] <= V4_MAX_PATHS:
      raise PackageError(
        "CU_SELECTION_DOMAIN",
        f"values[{vid}].offsets",
        f"selection domain size {cur[2]} exceeds V4_MAX_PATHS ({V4_MAX_PATHS})",
      )
    found.append((vid, node))
  return found


@dataclass(slots=True)
class V4Selection:
  """Per-path uint16 binding_select proof supporting one or more nodes sharing one selector."""

  nodes: tuple[tuple[int, dict[str, Any]], ...]
  index: int
  selector_binding: int
  selector_offset: int
  domain_size: int
  load_seq: int | None = None
  moves: dict[int, tuple[tuple[int, int], int]] = field(default_factory=dict)

  @classmethod
  def create(cls, nodes: Sequence[tuple[int, dict[str, Any]]], index: int) -> V4Selection:
    first_node = nodes[0][1]
    return cls(
      nodes=tuple(nodes),
      index=index,
      selector_binding=int(first_node["selector_binding"]),
      selector_offset=int(first_node["selector_offset"]),
      domain_size=len(first_node["offsets"]),
    )

  def clone(self) -> V4Selection:
    return V4Selection(
      nodes=self.nodes,
      index=self.index,
      selector_binding=self.selector_binding,
      selector_offset=self.selector_offset,
      domain_size=self.domain_size,
      load_seq=self.load_seq,
      moves=dict(self.moves),
    )

  def has_guarded_move(self) -> bool:
    return bool(self.moves)

  def load(self, binding: int, offset: int, seq: int, pc: int) -> bool:
    if binding != self.selector_binding or offset != self.selector_offset:
      return False
    if self.load_seq is not None:
      raise PackageError("CU_SELECTION_SOURCE", f"ELF.text+{pc:#x}", "second selector load incarnation")
    self.load_seq = seq
    return True

  def submit(
    self,
    row: dict[str, Any],
    owner: tuple[int, int],
    stages: dict[str, Any],
    l2: int,
    length: int,
    seq: int,
    pc: int,
  ) -> int | None:
    path = f"ELF.text+{pc:#x}"
    controlled = any(value.stride for value in stages.values())
    if not controlled:
      if row["direction"] == "l2_to_frame":
        binding = int(row["binding"])
        for _, node in self.nodes:
          if binding == int(node["binding"]) and any(
            l2 < int(off) + int(node["slice_bytes"]) and int(off) < l2 + length
            for off in node["offsets"]
          ):
            raise PackageError(
              "CU_SELECTION_SOURCE",
              path,
              "unguarded MOVE prefetches binding_select candidate bytes",
            )
        if not self.moves and (
          binding != self.selector_binding
          or not l2 <= self.selector_offset <= l2 + length - 2
        ):
          # Allow unrelated read-only inputs only if they are not the target binding,
          # unless the selector itself has not even been loaded yet on a single-binding setup.
          if binding == self.selector_binding:
            raise PackageError(
              "CU_SELECTION_SOURCE", path, "unguarded MOVE on selector binding omits selector bytes"
            )
      return None

    if (
      self.load_seq is None
      or row["carrier"] != "dynamic_range"
      or not stages["l2_offset"].stride
      or row["direction"] != "l2_to_frame"
    ):
      raise PackageError("CU_SELECTION_SOURCE", path, "expected selector-derived dynamic inbound MOVE")

    binding = int(row["binding"])
    candidates = [
      (vid, node) for vid, node in self.nodes if int(node["binding"]) == binding and vid not in self.moves
    ]
    if not candidates:
      raise PackageError("CU_SELECTION_SOURCE", path, "no unmatched binding_select node for MOVE binding")
    matched: tuple[int, dict[str, Any]] | None = None
    for vid, node in candidates:
      if int(node["offsets"][self.index]) == l2 and int(node["slice_bytes"]) == length:
        if matched is not None:
          raise PackageError("CU_SELECTION_SOURCE", path, "ambiguous binding_select MOVE match")
        matched = (vid, node)
    if matched is None:
      raise PackageError(
        "CU_SELECTION_MAPPING",
        path,
        f"wrong input slice ({l2}, {length}) at selection index {self.index}",
      )
    vid, node = matched
    first_bad = len(node["offsets"])
    if first_bad <= U16_MAX and all(
      stages[field].at(first_bad) + length <= int(row[field]) + int(row["byte_length"])
      for field in ("l2_offset", "frame_offset")
    ):
      raise PackageError("CU_SELECTION_DOMAIN", path, f"MOVE admits out-of-domain index {first_bad}")
    self.moves[vid] = (owner, seq)
    return vid

  def finish(self, pc: int) -> None:
    if self.load_seq is None or len(self.moves) != len(self.nodes):
      raise PackageError(
        "CU_SELECTION_SOURCE",
        f"ELF.text+{pc:#x}",
        "not all declared binding_select nodes executed guarded MOVEs",
      )


@dataclass(slots=True)
class V4PathBudget:
  max_paths: int = V4_MAX_PATHS
  max_total_steps: int = V4_MAX_TOTAL_STEPS
  spawned_paths: int = 0
  total_steps: int = 0

  def reserve_path(self, pc: int) -> int:
    if self.spawned_paths >= self.max_paths:
      raise PackageError(
        "CU_UNPROVED_CONTROL_FLOW",
        f"ELF.text+{pc:#x}",
        f"path count exceeds V4_MAX_PATHS ({self.max_paths})",
      )
    pid = self.spawned_paths
    self.spawned_paths += 1
    return pid

  def step(self, pc: int) -> None:
    if self.total_steps >= self.max_total_steps:
      raise PackageError(
        "CU_UNPROVED_CONTROL_FLOW",
        f"ELF.text+{pc:#x}",
        f"total dynamic steps exceed V4_MAX_TOTAL_STEPS ({self.max_total_steps})",
      )
    self.total_steps += 1


def audit_v4_paths(  # noqa: UP047
  selection_indices: Sequence[int | None],
  make_state: Callable[[int | None, int], _StateT],
  run_until_fork_or_done: Callable[[_StateT, V4PathBudget], tuple[bool, list[_StateT] | _ResultT]],
) -> tuple[list[_ResultT], V4PathBudget]:
  """Bounded DFS exploration across selection indices and dynamic forward bne branches."""
  budget = V4PathBudget()
  stack: list[_StateT] = []
  # Reserve initial path IDs in declaration order, then push in reverse so DFS pops index 0 first.
  seeds: list[_StateT] = []
  for sel_idx in selection_indices:
    pid = budget.reserve_path(0)
    seeds.append(make_state(sel_idx, pid))
  stack.extend(reversed(seeds))
  results: list[_ResultT] = []
  while stack:
    state = stack.pop()
    done, payload = run_until_fork_or_done(state, budget)
    if done:
      results.append(payload)  # type: ignore[arg-type]
    else:
      children: list[_StateT] = payload  # type: ignore[assignment]
      stack.extend(reversed(children))
  return results, budget
