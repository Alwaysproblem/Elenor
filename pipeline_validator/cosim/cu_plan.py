"""Resolve the frozen oneTile scenario against Loader-authorized ranges, never new authority."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from ..package.cu_operand import operand_moves, operand_stream
from ..package.cu_policy_contract import QUAD_TARGET, R5_TARGETS, quad_profile
from .run import REPO_ROOT, CosimInputError

SCHEMA = "cn_cu_onetile/v1"
CONTRACT = REPO_ROOT / "hardware/coral_nexus/verification/contracts/cu_onetile_schema_v1.json"
INPUTS_SCHEMA = "cn_cu_inputs/v1"
_PATH_RE = re.compile(r"(?!/)(?!.*(?:^|/)\.{1,2}(?:/|\Z))(?!.*//)[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*")
_HEX64_RE = re.compile(r"[0-9a-f]{64}")
_U64_MAX = (1 << 64) - 1
_INPUTS_FIELDS = frozenset(
  {
    "schema",
    "target",
    "package_root",
    "slot",
    "program_epoch",
    "pins",
    "max_cycles",
    "receipt_sha256",
    "inputs",
  }
)
_INPUT_ENTRY_FIELDS = frozenset({"path", "sha256"})
_SLOTS = frozenset({"A", "B"})
_VALID_PINS = frozenset({0, 1})

# A two-Task schedule includes both single-pin controls. N3 has two distinct
# single-Task schedules, disambiguated by the Loader-verified policy below.
MODE_PINS: dict[str, tuple[int, ...]] = {"ctx0": (0,), "ctx1": (1,), "dual": (0, 1)}
MULTI_MODES = {"cu_c2_n2": set(MODE_PINS), "cu_c2_n3": {"ctx0"}, QUAD_TARGET: set(MODE_PINS)}
# One bounded perturbation of a real child return, not a time limit on forward progress.
QUAD_DRAIN_HOLD = 64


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
  # R4 adds one identity to the frozen schema, not a new source of execution grants.
  if isinstance(doc, dict) and doc.get("target") == QUAD_TARGET:
    profile = quad_profile()
    contract["properties"]["target"]["enum"].append(profile["target"])
    if doc.get("modes") != profile["modes"] or doc.get("carrier") != "static_index":
      raise CosimInputError("quad execution requires both cold controls before dual, using static moves")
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
    injections = doc.get("inject", [])
    if injections and (
      doc["target"] != "cu_c2_n3"
      or doc["carrier"] != "static_index"
      or len(injections) != 2
      or {i["kind"] for i in injections} != {"delay_read", "overlap"}
      or any(i.get("edges", 0) >= 1 << 32 for i in injections)
    ):
      raise CosimInputError("unsupported multi-instance exercise plan")
  elif "dual" in doc["modes"]:
    raise CosimInputError("the N1 CU schedule requires a single pinned Task per launch")
  for item in doc.get("inject", []):
    if item["mode"] not in doc["modes"]:
      raise CosimInputError("injection mode is not scheduled")
  return root, oracle


def _resolve_repo_path(raw: Any, field: str) -> Path:
  if type(raw) is not str or not _PATH_RE.fullmatch(raw):
    raise CosimInputError(f"{field}: invalid repo-relative path")
  repo = REPO_ROOT.resolve()
  path = (repo / raw).resolve()
  if not path.is_relative_to(repo):
    raise CosimInputError(f"{field}: path escapes repository")
  return path


def _check_hex64(value: Any, field: str) -> str:
  if type(value) is not str or not _HEX64_RE.fullmatch(value):
    raise CosimInputError(f"{field}: expected 64-char lowercase hex sha256")
  return value


def resolve_inputs_plan(doc: dict[str, Any]) -> tuple[Path, tuple[int, ...], dict[str, tuple[Path, str]]]:
  """Validate a raw cn_cu_inputs/v1 plan without consulting any workload registry or oracle."""
  if not isinstance(doc, dict) or doc.keys() != _INPUTS_FIELDS:
    raise CosimInputError("scenario: missing or unknown fields for cn_cu_inputs/v1")
  if type(doc["schema"]) is not str or doc["schema"] != INPUTS_SCHEMA:
    raise CosimInputError("scenario.schema: expected cn_cu_inputs/v1")
  target = doc["target"]
  if type(target) is not str or target not in R5_TARGETS:
    raise CosimInputError("scenario.target: unsupported CU target")
  root = _resolve_repo_path(doc["package_root"], "scenario.package_root")
  slot = doc["slot"]
  if type(slot) is not str or slot not in _SLOTS:
    raise CosimInputError("scenario.slot: expected 'A' or 'B'")
  epoch = doc["program_epoch"]
  if type(epoch) is not int or not 0 <= epoch <= _U64_MAX:
    raise CosimInputError("scenario.program_epoch: expected uint64")
  raw_pins = doc["pins"]
  if not isinstance(raw_pins, list) or not 1 <= len(raw_pins) <= len(_VALID_PINS):
    raise CosimInputError("scenario.pins: expected nonempty list")
  if any(type(p) is not int or p not in _VALID_PINS for p in raw_pins):
    raise CosimInputError("scenario.pins: expected integers from {0, 1}")
  pins = tuple(raw_pins)
  if len(set(pins)) != len(pins):
    raise CosimInputError("scenario.pins: duplicate pin")
  if target == "cu_c2_n1" and len(pins) != 1:
    raise CosimInputError("scenario.pins: cu_c2_n1 requires exactly one pin")
  max_cycles = doc["max_cycles"]
  if type(max_cycles) is not int or not 1 <= max_cycles <= _U64_MAX:
    raise CosimInputError("scenario.max_cycles: expected positive uint64")
  _check_hex64(doc["receipt_sha256"], "scenario.receipt_sha256")
  raw_inputs = doc["inputs"]
  if not isinstance(raw_inputs, dict):
    raise CosimInputError("scenario.inputs: expected mapping")
  resolved: dict[str, tuple[Path, str]] = {}
  for name, entry in raw_inputs.items():
    if type(name) is not str or not name:
      raise CosimInputError("scenario.inputs: invalid binding name")
    if not isinstance(entry, dict) or entry.keys() != _INPUT_ENTRY_FIELDS:
      raise CosimInputError(f"scenario.inputs.{name}: expected exact keys {{path, sha256}}")
    path = _resolve_repo_path(entry["path"], f"scenario.inputs.{name}.path")
    digest = _check_hex64(entry["sha256"], f"scenario.inputs.{name}.sha256")
    resolved[name] = (path, digest)
  return root, pins, resolved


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
  if operand_stream(policy):
    if doc["target"] != "cu_c2_n3" or not doc.get("inject"):
      raise CosimInputError("the operand pipeline requires both N3 stress experiments")
    blocks = operand_moves(policy)
    if len(blocks) != 3:
      raise CosimInputError("the operand pipeline requires three independent chains")
    # The first and final A share a Frame half, never a source range. A
    # binding-only perturbation would also delay the old reader's input.
    old, other, late = (policy["actions"][a] for a, _ in blocks)
    name = policy["bindings"][old["binding"]]["name"]
    if (
      any(i["binding"] != name for i in doc["inject"])
      or not old["binding"] == other["binding"] == late["binding"]
      or old["frame_offset"] != late["frame_offset"]
      or other["frame_offset"] == old["frame_offset"]
      or any(
        m["l2_offset"] < late["l2_offset"] + late["byte_length"]
        and late["l2_offset"] < m["l2_offset"] + m["byte_length"]
        for m in (old, other)
      )
    ):
      raise CosimInputError("stress requires the reused first operand half and a unique late source")
  elif doc["target"] != "cu_c2_n1" and doc.get("inject"):
    raise CosimInputError("only a verified operand stream can use multi-instance injections")
  for item in doc.get("inject", []):
    kind = item["kind"]
    if "binding" not in item:
      continue
    moves = [row for row in expected if row["binding"] == item["binding"]]
    if not moves or (kind == "delay_write") != (moves[0]["direction"] == "frame_to_l2"):
      raise CosimInputError(f"{kind}: wrong binding or direction")
    if kind == "out_of_range" and doc["carrier"] != "dynamic_range":
      raise CosimInputError("out_of_range requires dynamic CSR operands")
