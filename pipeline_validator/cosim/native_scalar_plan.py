"""C041 native-loop inputs. A Context owns its register state, Frame and writable output.

The scenario names an independently sealed release. It supplies initial HBM input bytes and
expected output bytes, not DUT state: expected output is never seeded into the ByteStore.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..execution_ir import GlobalBinding
from .run import CosimInputError, _hex256, _pack_i32_le, _positive_int

SCHEMA = "cn_native_scalar_loop/v1"


def _mapping(value: Any, keys: set[str], at: str, optional: tuple[str, ...] = ()) -> dict[str, Any]:
  if not isinstance(value, dict) or not keys <= value.keys() or set(value) - keys - set(optional):
    raise CosimInputError(f"{at} requires {sorted(keys)}; optional fields: {optional}")
  return value


def _name(value: Any, at: str) -> str:
  if not isinstance(value, str) or re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]*", value) is None:
    raise CosimInputError(f"{at} must be a non-empty identifier")
  return value


def _relative(value: Any, at: str) -> str:
  if not isinstance(value, str) or not value or Path(value).is_absolute() or ".." in Path(value).parts:
    raise CosimInputError(f"{at} must be a repository-relative path")
  return value


@dataclass(frozen=True)
class MemoryImage:
  binding: str
  base_iova: int
  data: bytes
  sha256: str

  @classmethod
  def parse(cls, value: Any, at: str) -> MemoryImage:
    spec = _mapping(value, {"binding", "base_iova", "values_i32", "sha256"}, at)
    name = _name(spec["binding"], f"{at}.binding")
    base = _positive_int(spec["base_iova"], f"{at}.base_iova")
    data = _pack_i32_le(spec["values_i32"], f"{at}.values_i32")
    digest = _hex256(spec["sha256"], f"{at}.sha256")
    if base % 4 or hashlib.sha256(data).hexdigest() != digest:
      raise CosimInputError(f"{at}: unaligned i32 range or digest mismatch")
    return cls(name, base, data, digest)

  def receipt(self) -> dict[str, Any]:
    return {
      "binding": self.binding,
      "base_iova": self.base_iova,
      "length": len(self.data),
      "sha256": self.sha256,
    }


@dataclass(frozen=True)
class Owner:
  ctx_slot: int
  slot: str
  input: MemoryImage
  output: MemoryImage
  dispatch_ordinal: int | None


@dataclass(frozen=True)
class NativeCase:
  name: str
  kernel_mlir: str
  seed: int
  max_cycles: int
  owners: tuple[Owner, ...]
  package_root: str
  release_scenario: str
  expect: dict[str, Any]
  witness: dict[str, Any]
  inject: dict[str, Any]
  blocked_reason: str | None
  binding: str

  def bindings(self) -> dict[str, GlobalBinding]:
    """Reject aliases except an identical shared read-only input. Never allocate HBM here."""
    bindings: dict[str, GlobalBinding] = {}
    seeds: dict[str, bytes] = {}
    for owner in self.owners:
      for image, permission in ((owner.input, "r"), (owner.output, "w")):
        candidate = GlobalBinding(image.binding, image.base_iova, len(image.data), permission)
        if candidate.name in bindings:
          if (
            permission == "r"
            and bindings[candidate.name] == candidate
            and seeds[candidate.name] == image.data
          ):
            continue
          raise CosimInputError(f"{self.name}: incompatible or writable shared binding {candidate.name}")
        for bound in bindings.values():
          if (
            candidate.base_iova < bound.base_iova + bound.size_bytes
            and bound.base_iova < candidate.base_iova + candidate.size_bytes
          ):
            raise CosimInputError(f"{self.name}: overlapping HBM ranges {bound.name} and {candidate.name}")
        bindings[candidate.name] = candidate
        if permission == "r":
          seeds[candidate.name] = image.data
    return bindings


@dataclass(frozen=True)
class NativePlan:
  name: str
  target: str
  package_root: str
  release_scenario: str
  cases: tuple[NativeCase, ...]
  oracle: dict[str, Any]
  release_pins: dict[str, Any]


def parse_native_plan(document: Any, target: dict[str, Any]) -> NativePlan:
  root = _mapping(
    document,
    {"schema", "name", "target", "package_root", "release_scenario", "cases"},
    "plan",
    ("oracle", "release"),
  )
  if root["schema"] != SCHEMA or root["target"] != target["name"]:
    raise CosimInputError(f"native scenario must select {SCHEMA} and target {target['name']}")
  count = target["constraints"]["context_count"]
  if count not in (1, 2) or target["name"] != f"cs1_c{count}" or target["constraints"]["tile_count"] != 1:
    raise CosimInputError("C041 requires the oneTile C1 or C2 target")
  name = _name(root["name"], "plan.name")
  packages = _relative(root["package_root"], "plan.package_root")
  release = _relative(root["release_scenario"], "plan.release_scenario")
  if not isinstance(root["cases"], list) or not root["cases"]:
    raise CosimInputError("native loop requires non-empty cases")
  cases: list[NativeCase] = []
  names: set[str] = set()
  for raw in root["cases"]:
    case = _mapping(
      raw,
      {"name", "kernel_mlir", "seed", "max_cycles", "owners"},
      "case",
      (
        "package_root",
        "release_scenario",
        "status",
        "blocked_reason",
        "expect",
        "witness",
        "inject",
        "binding",
        "requires",
      ),
    )
    case_name = _name(case["name"], "case.name")
    if case_name in names:
      raise CosimInputError(f"duplicate case {case_name}")
    names.add(case_name)
    if not isinstance(case["owners"], list) or not case["owners"]:
      raise CosimInputError(f"{case_name} requires owners")
    owners = []
    for raw_owner in case["owners"]:
      o = _mapping(raw_owner, {"ctx_slot", "slot", "input", "output"}, "owner", ("role",))
      ctx = _positive_int(o["ctx_slot"], "owner.ctx_slot")
      if ctx >= count or o["slot"] not in ("A", "B"):
        raise CosimInputError(f"invalid Context or image slot in {case_name}")
      ordinal = _positive_int(o["role"], "owner.role") if "role" in o else None
      owners.append(
        Owner(
          ctx,
          o["slot"],
          MemoryImage.parse(o["input"], "input"),
          MemoryImage.parse(o["output"], "output"),
          ordinal,
        )
      )
    for ctx in {o.ctx_slot for o in owners}:
      ordinals = [o.dispatch_ordinal for o in owners if o.ctx_slot == ctx]
      if len(ordinals) > 1 and (None in ordinals or len(set(ordinals)) != len(ordinals)):
        raise CosimInputError(f"{case_name}: reused Context {ctx} requires distinct dispatch ordinals")
    status, reason = case.get("status", "ready"), case.get("blocked_reason")
    if status not in ("ready", "blocked") or (status == "blocked") != bool(reason):
      raise CosimInputError(f"{case_name}: invalid status/blocked_reason")
    for field in ("expect", "witness", "inject"):
      if field in case and not isinstance(case[field], dict):
        raise CosimInputError(f"{case_name}.{field} is not a mapping")
    parsed = NativeCase(
      case_name,
      _relative(case["kernel_mlir"], "case.kernel_mlir"),
      _positive_int(case["seed"], "case.seed"),
      _positive_int(case["max_cycles"], "case.max_cycles", minimum=1),
      tuple(owners),
      _relative(case.get("package_root", packages), "case.package_root"),
      _relative(case.get("release_scenario", release), "case.release_scenario"),
      case.get("expect", {}),
      case.get("witness", {}),
      case.get("inject", {}),
      reason,
      _relative(case.get("binding", root.get("oracle", {}).get("binding")), "oracle.binding"),
    )
    parsed.bindings()
    cases.append(parsed)
  if count == 2 and any(c.expect.get("outcome") != "refused" for c in cases):
    pairs = [c for c in cases if {o.ctx_slot for o in c.owners} == {0, 1} and c.blocked_reason is None]
    if not any(len({o.slot for o in c.owners}) == 2 for c in pairs):
      raise CosimInputError("C2 requires simultaneous owners of the two independently linked images")
    if not any(len({o.slot for o in c.owners}) == 1 for c in pairs):
      raise CosimInputError("C2 requires simultaneous owners running the same read-only text")
  return NativePlan(
    name, target["name"], packages, release, tuple(cases), root.get("oracle", {}), root.get("release", {})
  )
