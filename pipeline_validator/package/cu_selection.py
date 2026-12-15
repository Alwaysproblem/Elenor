"""Single-origin uint16 selection proof for the R5 progress interpreter."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .binding_ir import PackageError

if TYPE_CHECKING:
  from .cu_progress import CuProgressInspection, Value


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
