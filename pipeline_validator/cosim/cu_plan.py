"""Resolve the frozen oneTile scenario against Loader-authorized ranges, never new authority."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..package.cu_operand import operand_moves, operand_stream
from ..package.cu_policy_contract import QUAD_TARGET, R5_TARGETS, V4_TARGETS, quad_profile
from .run import REPO_ROOT, CosimInputError

SCHEMA = "cn_cu_onetile/v1"
CONTRACT = REPO_ROOT / "hardware/coral_nexus/verification/contracts/cu_onetile_schema_v1.json"
INPUTS_SCHEMA = "cn_cu_inputs/v1"
V4_SCHEMA = "cn_cu_v4_onetile/v1"
V4_PROBE_STREAMS: tuple[str, ...] = ("w4_payload", "w1_budget", "stall_and_am", "uce_issue", "mfe_w6")
_PATH_RE = re.compile(r"(?!/)(?!.*(?:^|/)\.{1,2}(?:/|\Z))(?!.*//)[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*")
_HEX64_RE = re.compile(r"[0-9a-f]{64}")
_ORACLE_ID_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,128}$")
_U64_MAX = (1 << 64) - 1
_U32_LIMIT = 1 << 32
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
_V4_FIELDS = frozenset(
  {
    "schema",
    "target",
    "release",
    "receipt_sha256",
    "program_epoch",
    "mode",
    "pins",
    "slots_by_context",
    "inputs",
    "budget",
    "capture",
    "oracle_profile",
    "witness",
  }
)
_CAPTURE_BOUND_FIELDS = frozenset({"max_edges", "max_edge_records", "max_row_bytes", "max_total_bytes"})
_INPUT_ENTRY_FIELDS = frozenset({"path", "sha256"})
_SLOTS = frozenset({"A", "B"})
_VALID_PINS = frozenset({0, 1})
_V4_BASE_LIMITS = {
  "max_edges": 1 << 20,
  "max_edge_records": 1 << 20,
  "max_row_bytes": 16 << 10,
  "max_total_bytes": 256 << 20,
}


@dataclass(frozen=True)
class V4Plan:
  """One strictly validated cn_cu_v4_onetile/v1 scenario; never carries expected outputs."""

  schema: str
  target: str
  release_paths: dict[str, Path]
  composed_release: bool
  receipt_sha256: str
  program_epoch: int
  mode: str
  pins: tuple[int, ...]
  slots_by_context: dict[int, str]
  inputs: dict[str, tuple[Path, str]]
  max_cycles: int
  edge_limits: dict[str, int]
  probe_limits: dict[str, dict[str, int]]
  include_rvv: bool
  oracle_profile: dict[str, str] | None
  witness: tuple[Path, str] | None


def default_v4_capture(instances: int, *, include_rvv: bool = True) -> dict[str, Any]:
  """Construct explicit per-stream capture limits for a cn_cu_v4_onetile/v1 scenario."""
  if type(instances) is not int or not 1 <= instances <= 4:
    raise CosimInputError(f"instances must be in [1, 4], got {instances!r}")
  if type(include_rvv) is not bool:
    raise CosimInputError("include_rvv must be a bool")
  edges = {
    "max_edges": _V4_BASE_LIMITS["max_edges"],
    "max_edge_records": instances * _V4_BASE_LIMITS["max_edge_records"],
    "max_row_bytes": instances * _V4_BASE_LIMITS["max_row_bytes"],
    "max_total_bytes": instances * _V4_BASE_LIMITS["max_total_bytes"],
  }
  return {
    "edges": edges,
    "probe": {stream: dict(_V4_BASE_LIMITS) for stream in V4_PROBE_STREAMS},
    "include_rvv": include_rvv,
  }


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


def _check_capture_bounds(raw: Any, field: str) -> dict[str, int]:
  if not isinstance(raw, dict) or raw.keys() != _CAPTURE_BOUND_FIELDS:
    raise CosimInputError(f"{field}: expected exact keys {sorted(_CAPTURE_BOUND_FIELDS)}")
  bounds: dict[str, int] = {}
  for key in sorted(_CAPTURE_BOUND_FIELDS):
    val = raw[key]
    if type(val) is not int or not 1 <= val <= _U64_MAX:
      raise CosimInputError(f"{field}.{key}: expected positive uint64")
    if key == "max_edges" and val > _U32_LIMIT:
      raise CosimInputError(f"{field}.max_edges: exceeds 32-bit saturating ceiling (2^32)")
    bounds[key] = val
  return bounds


def resolve_v4_plan(doc: dict[str, Any]) -> V4Plan:
  """Strictly validate a versioned cn_cu_v4_onetile/v1 scenario without trusting any oracle values."""
  if not isinstance(doc, dict) or doc.keys() != _V4_FIELDS:
    raise CosimInputError("scenario: missing or unknown fields for cn_cu_v4_onetile/v1")
  if type(doc["schema"]) is not str or doc["schema"] != V4_SCHEMA:
    raise CosimInputError(f"scenario.schema: expected {V4_SCHEMA}")
  target = doc["target"]
  if type(target) is not str or target not in V4_TARGETS:
    raise CosimInputError("scenario.target: unsupported v4 CU target")

  raw_release = doc["release"]
  if type(raw_release) is str:
    single = _resolve_repo_path(raw_release, "scenario.release")
    release_paths = {"A": single, "B": single}
    composed_release = False
  elif isinstance(raw_release, dict) and raw_release.keys() == _SLOTS:
    release_paths = {
      slot: _resolve_repo_path(raw_release[slot], f"scenario.release.{slot}") for slot in ("A", "B")
    }
    composed_release = True
  else:
    raise CosimInputError("scenario.release: expected repo-relative path string or exact {A, B} mapping")

  receipt_sha256 = _check_hex64(doc["receipt_sha256"], "scenario.receipt_sha256")
  epoch = doc["program_epoch"]
  if type(epoch) is not int or not 0 <= epoch <= _U64_MAX:
    raise CosimInputError("scenario.program_epoch: expected uint64")

  mode = doc["mode"]
  if type(mode) is not str or mode not in MODE_PINS:
    raise CosimInputError("scenario.mode: expected 'ctx0', 'ctx1', or 'dual'")

  raw_pins = doc["pins"]
  if not isinstance(raw_pins, list) or not 1 <= len(raw_pins) <= len(_VALID_PINS):
    raise CosimInputError("scenario.pins: expected nonempty list")
  if any(type(p) is not int or p not in _VALID_PINS for p in raw_pins):
    raise CosimInputError("scenario.pins: expected integers from {0, 1}")
  pins = tuple(raw_pins)
  if len(set(pins)) != len(pins):
    raise CosimInputError("scenario.pins: duplicate pin")
  allowed_pins = {(0, 1), (1, 0)} if mode == "dual" else {MODE_PINS[mode]}
  if pins not in allowed_pins:
    raise CosimInputError(f"scenario.pins: {list(pins)} does not match mode {mode!r}")
  if target == "cu_c2_n1" and len(pins) != 1:
    raise CosimInputError("scenario.pins: cu_c2_n1 requires a single pinned Task")

  raw_slots = doc["slots_by_context"]
  if not isinstance(raw_slots, dict):
    raise CosimInputError("scenario.slots_by_context: expected mapping")
  slots_by_context: dict[int, str] = {}
  for raw_key, slot_val in raw_slots.items():
    if type(raw_key) is int and raw_key in _VALID_PINS:
      ctx_key = raw_key
    elif type(raw_key) is str and raw_key in ("0", "1"):
      ctx_key = int(raw_key)
    else:
      raise CosimInputError(f"scenario.slots_by_context: invalid context key {raw_key!r}")
    if ctx_key in slots_by_context:
      raise CosimInputError(f"scenario.slots_by_context: duplicate context key {ctx_key}")
    if type(slot_val) is not str or slot_val not in _SLOTS:
      raise CosimInputError(f"scenario.slots_by_context.{ctx_key}: expected 'A' or 'B'")
    slots_by_context[ctx_key] = slot_val
  if set(slots_by_context) != set(pins):
    raise CosimInputError("scenario.slots_by_context: keys must match scenario.pins exactly")

  raw_inputs = doc["inputs"]
  if not isinstance(raw_inputs, dict) or not raw_inputs:
    raise CosimInputError("scenario.inputs: expected nonempty mapping")
  inputs: dict[str, tuple[Path, str]] = {}
  for name, entry in raw_inputs.items():
    if type(name) is not str or not name:
      raise CosimInputError("scenario.inputs: invalid binding name")
    if not isinstance(entry, dict) or entry.keys() != _INPUT_ENTRY_FIELDS:
      raise CosimInputError(f"scenario.inputs.{name}: expected exact keys {{path, sha256}}")
    inputs[name] = (
      _resolve_repo_path(entry["path"], f"scenario.inputs.{name}.path"),
      _check_hex64(entry["sha256"], f"scenario.inputs.{name}.sha256"),
    )

  raw_budget = doc["budget"]
  if not isinstance(raw_budget, dict) or raw_budget.keys() != {"max_cycles"}:
    raise CosimInputError("scenario.budget: expected exact key {max_cycles}")
  max_cycles = raw_budget["max_cycles"]
  if type(max_cycles) is not int or not 1 <= max_cycles <= _U64_MAX:
    raise CosimInputError("scenario.budget.max_cycles: expected positive uint64")

  raw_capture = doc["capture"]
  if not isinstance(raw_capture, dict) or raw_capture.keys() != {"edges", "probe", "include_rvv"}:
    raise CosimInputError("scenario.capture: expected exact keys {edges, probe, include_rvv}")
  edge_limits = _check_capture_bounds(raw_capture["edges"], "scenario.capture.edges")
  raw_probe = raw_capture["probe"]
  if not isinstance(raw_probe, dict) or raw_probe.keys() != set(V4_PROBE_STREAMS):
    raise CosimInputError("scenario.capture.probe: must declare bounds for all 5 V4 probe streams")
  probe_limits = {
    stream: _check_capture_bounds(raw_probe[stream], f"scenario.capture.probe.{stream}")
    for stream in V4_PROBE_STREAMS
  }
  include_rvv = raw_capture["include_rvv"]
  if type(include_rvv) is not bool:
    raise CosimInputError("scenario.capture.include_rvv: expected bool")

  raw_oracle = doc["oracle_profile"]
  oracle_profile: dict[str, str] | None = None
  if raw_oracle is not None:
    if not isinstance(raw_oracle, dict) or not {"id", "numeric_profile"} <= raw_oracle.keys() <= {
      "id",
      "numeric_profile",
      "case_ref",
    }:
      raise CosimInputError(
        "scenario.oracle_profile: expected null or bounded metadata {id, numeric_profile[, case_ref]}"
      )
    oracle_profile = {}
    for key, val in raw_oracle.items():
      if type(val) is not str or not _ORACLE_ID_RE.fullmatch(val):
        raise CosimInputError(f"scenario.oracle_profile.{key}: invalid identifier")
      oracle_profile[key] = val

  raw_witness = doc["witness"]
  witness: tuple[Path, str] | None = None
  if raw_witness is not None:
    if not isinstance(raw_witness, dict) or raw_witness.keys() != _INPUT_ENTRY_FIELDS:
      raise CosimInputError("scenario.witness: expected null or exact keys {path, sha256}")
    witness = (
      _resolve_repo_path(raw_witness["path"], "scenario.witness.path"),
      _check_hex64(raw_witness["sha256"], "scenario.witness.sha256"),
    )

  return V4Plan(
    schema=V4_SCHEMA,
    target=target,
    release_paths=release_paths,
    composed_release=composed_release,
    receipt_sha256=receipt_sha256,
    program_epoch=epoch,
    mode=mode,
    pins=pins,
    slots_by_context=slots_by_context,
    inputs=inputs,
    max_cycles=max_cycles,
    edge_limits=edge_limits,
    probe_limits=probe_limits,
    include_rvv=include_rvv,
    oracle_profile=oracle_profile,
    witness=witness,
  )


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
