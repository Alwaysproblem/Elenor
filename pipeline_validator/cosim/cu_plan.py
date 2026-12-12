"""Resolve the frozen oneTile scenario against Loader-authorized ranges, never new authority."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .run import REPO_ROOT, CosimInputError

SCHEMA = "cn_cu_onetile/v1"
CONTRACT = REPO_ROOT / "hardware/coral_nexus/verification/contracts/cu_onetile_schema_v1.json"

# Multi-instance evidence includes the two single-pin controls for a two-Task
# run. A single Task using both of its logical slots is a different schedule.
MODE_PINS: dict[str, tuple[int, ...]] = {"ctx0": (0,), "ctx1": (1,), "dual": (0, 1)}
MULTI_MODES = {"cu_c2_n2": {"ctx0", "ctx1", "dual"}, "cu_c2_n3": {"ctx0"}}


def _validate(value: Any, rule: dict, defs: dict, field: str) -> None:
  # The locked offline runtime has no jsonschema distribution. Resolve this sealed
  # contract's vocabulary only; no external references or user-supplied schemas.
  if "$ref" in rule:
    rule = defs[rule["$ref"].removeprefix("#/$defs/")]
  kind = rule.get("type")
  if kind == "object":
    if (
      not isinstance(value, dict) or not set(rule["required"]) <= value.keys() <= rule["properties"].keys()
    ):
      raise CosimInputError(f"{field}: missing or unknown fields")
    for name, item in value.items():
      _validate(item, rule["properties"][name], defs, f"{field}.{name}")
    for condition in rule.get("allOf", ()):
      if value["kind"] in condition["if"]["properties"]["kind"]["enum"]:
        if not set(condition["then"]["required"]) <= value.keys():
          raise CosimInputError(f"{field}: missing injection parameters")
      elif "else" in condition and set(condition["else"]["not"]["required"]) <= value.keys():
        raise CosimInputError(f"{field}: forbidden injection parameters")
    return
  if kind == "array":
    if not isinstance(value, list) or len(value) < rule["minItems"]:
      raise CosimInputError(f"{field}: expected nonempty list")
    for i, item in enumerate(value):
      _validate(item, rule["items"], defs, f"{field}[{i}]")
    if rule.get("uniqueItems") and len({json.dumps(v, sort_keys=True) for v in value}) != len(value):
      raise CosimInputError(f"{field}: duplicate entry")
    return
  if kind == "integer":
    if type(value) is not int or not rule["minimum"] <= value <= rule.get("maximum", value):
      raise CosimInputError(f"{field}: invalid integer")
    return
  if (
    not isinstance(value, str)
    or len(value) < rule.get("minLength", 0)
    or ("pattern" in rule and not re.fullmatch(rule["pattern"], value))
    or ("enum" in rule and value not in rule["enum"])
    or ("const" in rule and value != rule["const"])
  ):
    raise CosimInputError(f"{field}: invalid string")


def resolve_plan(doc: dict) -> tuple[Path, Path]:
  contract = json.loads(CONTRACT.read_bytes())
  _validate(doc, contract, contract["$defs"], "scenario")
  root = (REPO_ROOT / doc["package_root"] / doc["case"]).resolve()
  oracle = (REPO_ROOT / doc["oracle_scenario"]).resolve()
  if not root.is_relative_to(REPO_ROOT) or not oracle.is_relative_to(REPO_ROOT):
    raise CosimInputError("CU input outside repository")
  if doc["target"] != "cu_c2_n1":
    if doc["target"] not in MULTI_MODES:
      raise CosimInputError("no CU execution provider for this target")
    required = MULTI_MODES[doc["target"]]
    if set(doc["modes"]) != required:
      raise CosimInputError(f"{doc['target']} requires modes {sorted(required)}")
    if doc.get("inject"):
      raise CosimInputError("multi-instance plans do not support N1 exercise injections")
  elif "dual" in doc["modes"]:
    raise CosimInputError("the N1 CU schedule requires a single pinned Task per launch")
  for item in doc.get("inject", []):
    if item["mode"] not in doc["modes"]:
      raise CosimInputError("injection mode is not scheduled")
  return root, oracle


def check_bindings(doc: dict, kernel: dict) -> None:
  policy = kernel["setup_policy"]
  views = [*kernel["ins"], *kernel["outs"]]
  expected = []
  for row in policy["actions"]:
    if row["kind"] != "move":
      continue
    if row["carrier"] != doc["carrier"]:
      raise CosimInputError("move carrier differs from sealed policy")
    i = row["binding"]
    ref = {k: row[k] for k in ("direction", "l2_offset", "frame_offset", "byte_length")}
    ref.update(binding=policy["bindings"][i]["name"], frame_view=views[i]["actual_view"])
    if ref not in expected:
      expected.append(ref)
  if len(doc["bindings"]) != len(expected) or any(row not in expected for row in doc["bindings"]):
    raise CosimInputError("scenario does not match sealed binding and Frame intervals")
  for item in doc.get("inject", []):
    kind = item["kind"]
    if "binding" not in item:
      continue
    moves = [row for row in expected if row["binding"] == item["binding"]]
    if not moves or (kind == "delay_write") != (moves[0]["direction"] == "frame_to_l2"):
      raise CosimInputError(f"{kind}: wrong binding or direction")
    if kind == "out_of_range" and doc["carrier"] != "dynamic_range":
      raise CosimInputError("out_of_range requires dynamic CSR operands")
