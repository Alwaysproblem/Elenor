"""Canonical CU target family (T002): render, audit and refuse.

The committed configs are REQUIREMENTS, never claims about an existing library, SRAM macro
or built Tile. The T001 variants come from protocol/cu_target_v1.yaml. The T014 functional
2+2 target alone extends that geometry via protocol/cu_quad_v1.json. Independent inputs:

* the T001-registered variants and base run (verification/matrix/cu_prereg.yaml);
* the real scenario blocking (verification/scenarios/w5_matmul_smoke.yaml, case matmul_kblock);
* the frozen numeric profile (protocol/w3_numeric_profile_v1.yaml);
* the committed cs1_c2 target and the W5 package contract capacities;
* the approved full-block decision text (design/coral_nexus_compute_utilization/guides/
  T002_freeze_review.md), read back via fixed needles like every other sourced decision.

Digest rule (agreed with the provider side, byte-for-byte): capabilities_sha256 is the SHA-256 of
json.dumps(capabilities, sort_keys=True, separators=(",", ":")).encode("utf-8") -- canonical
sorted compact UTF-8 JSON of the capabilities object only.

Refusal classes: MISSING_SOURCE, STALE_BASELINE, CONFLICT (authority vs independent sources),
INCOMPLETE_COMPLETION_KEY (a completion identity lost a distinguishing field), BAD_IDENTITY_CARRIER
(the 64-bit refuse-on-overflow carrier policy drifted), INVALID_HEADER, NOT_CANONICAL (aliased or
unit-only target), CAPABILITY_FIELDS, CAPABILITY_MISMATCH, HASH_MISMATCH, BAD_MEMORY, BAD_NAME.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

import cu_carriers
import yaml
from package_contract import PackageError, parse_strict

H = Path(__file__).resolve().parents[2]
ROOT = H.parents[1]

SCHEMA = "cn_cu_target/v1"
GENERATOR = "hardware/coral_nexus/scripts/lib/gen_targets.py"
AUTHORITY = H / "protocol/cu_target_v1.yaml"
QUAD = H / "protocol/cu_quad_v1.json"
R3 = H / "protocol/CU_PROTOCOL_FREEZE.v3.json"
REG = H / "verification/matrix/cu_prereg.yaml"
SCENARIO = H / "verification/scenarios/w5_matmul_smoke.yaml"
NUMERIC = H / "protocol/w3_numeric_profile_v1.yaml"
W5 = H / "protocol/w5_package.contract.yaml"
LEGACY = H / "configs/cs1_c2.yaml"
FREEZE = H / "protocol/PROTOCOL_FREEZE.json"
DECISION_TEXT = ROOT / "design/coral_nexus_compute_utilization/guides/T002_freeze_review.md"
CN_ABI_HEADER = H / "sim/cabi/cn_abi.h"
CN_VME_HEADER = H / "sim/cabi/cn_vme.h"

REGISTERED = ("cu_c2_n1", "cu_c2_n2", "cu_c2_n3", "cu_c2_n3_rvv")
QUAD_TARGET = "cu_c2_n4"
CANONICAL = (*REGISTERED, QUAD_TARGET)
UNIT_ONLY = "n4_unit_only"
NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")

# The per-Task quota the freeze review fixed; N=1 is the compatibility exception.
TASK_LIMIT = {1: 1, 2: 1, 3: 2, 4: 2}

# Fixed carrier policy: no rate/lifetime derivation exists, so generation/sequence/frame/token/
# beat values travel in little-endian 64-bit containers and overflow is refused, never truncated.
IDENTITY_CARRIERS = {
  "container_bits": 64,
  "byte_order": "little-endian",
  "overflow": "refuse_not_truncate",
  "hardware_narrowing": "requires_quiescence_and_injectivity_derivation",
  "terminal_accounting": "reserved_plus_occupied_until_consumed",
}

# Approved full-block decision needles (T002_freeze_review.md). The budget numbers in the
# authority must read back from the decision text, exactly like every other sourced decision.
DECISION_NEEDLES = (
  "每实例两份完整 1024 B AM",
  "两组完整 A/B",
  "每组 2048 B",
  "一份 16 行 drain 缓冲",
  "每行 32 B",
  "启动一个不可暂停的完整 drain 前一次性预留 16 行",
  "每 Context 分别最多一个读 move 和一个写 move",
  "两个 Context 下最多 `2N + 8` 条终态",
  "在全部归还前不复用",
)

OWNER_FIELDS = ("task_key", "tile_id", "ctx_slot", "ctx_generation")
COMPLETION_KEYS = {
  "move_key": (*OWNER_FIELDS, "move_seq", "frame_generation", "binding_generation"),
  "terminal_key": (*OWNER_FIELDS, "token_kind", "logical_slot", "incarnation"),
  # A/B sides of the SAME block and beat are distinct completions; a physical instance, when
  # carried, is the grant-time LATCHED slot->instance mapping, never the current grant mux.
  "operand_key": (
    *OWNER_FIELDS,
    "phase_generation",
    "logical_execution_slot",
    "side",
    "block",
    "group_generation",
    "beat",
  ),
}


class CuTargetError(ValueError):
  def __init__(self, code: str, detail: str) -> None:
    super().__init__(f"{code}: {detail}")
    self.code = code
    self.detail = detail


def canonical_bytes(obj: Any) -> bytes:
  return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")


def capabilities_digest(caps: dict[str, Any]) -> str:
  return hashlib.sha256(canonical_bytes(caps)).hexdigest()


def _needles() -> None:
  if not DECISION_TEXT.is_file():
    raise CuTargetError("MISSING_SOURCE", f"{DECISION_TEXT} does not exist")
  text = DECISION_TEXT.read_text()
  for needle in DECISION_NEEDLES:
    if needle not in text:
      raise CuTargetError("MISSING_SOURCE", f"approved-budget needle not found: {needle!r}")


def independent() -> dict[str, Any]:
  """Recompute every expected capability value from sources that are NOT cu_target_v1.yaml."""
  _needles()
  prereg = yaml.safe_load(REG.read_bytes())
  base = prereg["base_run"]
  variants = prereg["variants"]
  if set(variants) != {"A", "B", "C", "D", "pool_control"} or {
    v["target"] for v in variants.values()
  } != {"cs1_c2", *REGISTERED}:
    raise CuTargetError("CONFLICT", "T001 variants cannot register a functional qualification target")
  scenario = yaml.safe_load(SCENARIO.read_bytes())
  case = next(c for c in scenario["cases"] if c["name"] == "matmul_kblock")
  m, n = int(case["shapes"]["m"]), int(case["shapes"]["n"])
  k_block = int(case["shapes"]["k"])
  k_step = int(case["blocking"]["k_step"])
  numeric = yaml.safe_load(NUMERIC.read_bytes())
  cs1 = yaml.safe_load(LEGACY.read_bytes())["constraints"]
  w5 = yaml.safe_load(W5.read_bytes())["image"]["capacities"]

  a_bytes, b_bytes = (int(x) for x in base["input_bytes_per_role"][:2])
  operand_element_bytes = a_bytes // (m * k_block)
  derived: dict[str, Any] = {
    "m": m,
    "n": n,
    "k_block": k_block,
    "mac_k_step": k_step,
    "accumulator_bytes": int(numeric["generator"]["derived"]["width"]) // 8,
    "operand_element_bytes": operand_element_bytes,
    "numeric_profile_id": str(numeric["numeric_profile_id"]),
    "am_payload_bytes_per_bank": m * n * (int(numeric["generator"]["derived"]["width"]) // 8),
    "operand_group_payload_bytes": a_bytes + b_bytes,
    "operand_payload_bytes_per_k_step": (m + n) * k_step * operand_element_bytes,
    "drain_rows": m,
    "drain_row_bytes": n * operand_element_bytes,
    "drain_total_bytes": int(base["output_bytes_per_role"]),
    "moves_per_context": {"read": 1, "write": 1},
    "context_count": int(cs1["context_count"]),
    "tile_count": int(cs1["tile_count"]),
    "memory": {
      "user_spm_per_bank": int(cs1["user_spm_per_bank"]),
      "system_reserved_spm_per_bank": int(cs1["system_reserved_spm_per_bank"]),
      "itcm_bytes": int(w5["itcm_bytes"]["value"]),
      "dtcm_bytes": int(w5["dtcm_bytes"]["value"]),
    },
  }
  if (int(w5["itcm_bytes"]["value"]), int(w5["dtcm_bytes"]["value"])) != (
    int(cs1["itcm_bytes"]),
    int(cs1["dtcm_bytes"]),
  ):
    raise CuTargetError("CONFLICT", "cs1_c2 and the W5 contract disagree on ITCM/DTCM capacity")
  if derived["operand_group_payload_bytes"] != (m * k_block + k_block * n) * operand_element_bytes:
    raise CuTargetError("CONFLICT", "registered input bytes disagree with the scenario blocking")
  if derived["drain_rows"] * derived["drain_row_bytes"] != derived["drain_total_bytes"]:
    raise CuTargetError("CONFLICT", "the drain buffer does not hold one full BF16 output block")
  # roles -> (target, vme, moves, rvv) straight from the T001 registration. pool_control
  # registers only the quota axis (per_task_limit); its target is still a CU family member, and
  # the registration's quota is cross-checked against the formula below.
  derived["variants"] = {}
  for role, entry in variants.items():
    if role == "A":
      if str(entry["target"]) != "cs1_c2" or str(entry["moves"]) != "automatic":
        raise CuTargetError("CONFLICT", "the registered legacy control A must stay cs1_c2/automatic")
      continue
    count = entry["vme"]
    if type(count) is not int or not 1 <= count <= 3:
      raise CuTargetError("CONFLICT", f"invalid T001 instance count for {role}")
    if "per_task_limit" in entry and int(entry["per_task_limit"]) != TASK_LIMIT[count]:
      raise CuTargetError(
        "CONFLICT", f"registered per_task_limit for {role} disagrees with the quota formula"
      )
    derived["variants"][role] = {
      "target": str(entry["target"]),
      "count": count,
      # pool_control shares the family entry class; B/C/D pin it in the registration.
      "entry": str(entry.get("moves", "uce")),
      "rvv": str(entry.get("rvv", "original")),
    }
  return derived


def _quad_profile(ind: dict[str, Any]) -> dict[str, Any]:
  """Check the additive record against R3 and two independently quota-limited C2 Tasks."""
  try:
    profile = parse_strict(QUAD.read_text())
    predecessor = R3.read_bytes()
  except (OSError, UnicodeError, PackageError) as exc:
    raise CuTargetError("INVALID_HEADER", f"cannot read CU extension: {exc}") from exc
  if (
    not isinstance(profile, dict)
    or not isinstance(profile.get("extension_rule"), str)
    or not profile["extension_rule"].strip()
  ):
    raise CuTargetError("INVALID_HEADER", "missing quad extension rule")
  if profile.get("extends_seal_sha256") != hashlib.sha256(predecessor).hexdigest():
    raise CuTargetError("STALE_BASELINE", "quad extension requires the revision three seal")
  extends = {
    "geometry": "protocol/cu_target_v1.yaml",
    "operations": "protocol/cu_operation_v2.yaml",
    "scenario": "verification/contracts/cu_onetile_schema_v1.json",
    "observation": "verification/contracts/cu_perf_observation_contract_v1.yaml",
  }
  members = json.loads(predecessor)["candidate"]["members"]
  for rel in extends.values():
    path = H / rel
    if hashlib.sha256(path.read_bytes()).hexdigest() != members.get(path.relative_to(ROOT).as_posix()):
      raise CuTargetError("STALE_BASELINE", f"{rel} is not the R3 member")

  # Keep the original C service and per-Task quota. This is not an extra performance role,
  # nor does the existence of the unit-only boundary case grant a target identity.
  c = ind["variants"]["C"]
  if (ind["tile_count"], ind["context_count"]) != (1, 2) or c != {
    "target": "cu_c2_n3",
    "count": 3,
    "entry": "uce",
    "rvv": "original",
  }:
    raise CuTargetError("CONFLICT", "quad requires one C2 Tile and the unchanged T001 C service")
  quota = min(2, c["count"] - 1)
  count = ind["context_count"] * quota
  if TASK_LIMIT[count] != quota:
    raise CuTargetError("CONFLICT", "the functional target must preserve the per-Task quota")
  expected = {
    "schema": "cn_cu_quad/v1",
    "extends_seal_sha256": profile["extends_seal_sha256"],
    "scope": "oneTile_functional",
    "target": QUAD_TARGET,
    "physical_instance_count": count,
    "rvv_service_variant": c["rvv"],
    "entry_class": c["entry"],
    "pairs_per_context": [quota] * ind["context_count"],
    "capacity": {
      "am_banks": 2 * count,
      "operand_groups": 2 * count,
      "drain_rows": ind["drain_rows"] * count,
      # Two chain obligations per instance, plus moves, phase and Task per Context.
      "terminal_records": 2 * count + ind["context_count"] * (sum(ind["moves_per_context"].values()) + 2),
    },
    "extends": extends,
    "policy": "cn_cu_setup_policy/v2",
    "scenario_schema": "cn_cu_onetile/v1",
    "modes": ["ctx0", "ctx1", "dual"],
    "observation_version": "cn_cu_edges/v1",
    "rows_per_edge": count,
    "extension_rule": profile["extension_rule"],
  }
  if canonical_bytes(profile) != canonical_bytes(expected):
    raise CuTargetError("CONFLICT", "quad record does not describe the functional C2 2+2 extension")
  return profile


def quad_profile() -> dict[str, Any]:
  """Return the validated, non-executing T014 extension; no R4 seal is needed for review."""
  return _quad_profile(independent())


def expected_capabilities(
  name: str, count: int, entry: str, rvv: str, ind: dict[str, Any]
) -> dict[str, Any]:
  if count not in TASK_LIMIT:
    raise CuTargetError("CAPABILITY_MISMATCH", f"N={count} has no registered quota")
  g = ind
  return {
    "target_identity": name,
    "physical_instance_count": count,
    "tile_count": g["tile_count"],
    "context_count": g["context_count"],
    "task_limit": TASK_LIMIT[count],
    "instance_index_bits_min": max(1, (count - 1).bit_length()),
    "numeric_profile_id": g["numeric_profile_id"],
    "block_geometry": {
      "logical_output_mn": [g["m"], g["n"]],
      "mac_k_step": g["mac_k_step"],
      "accumulator_bytes": g["accumulator_bytes"],
      "operand_element_bytes": g["operand_element_bytes"],
      "k_block": g["k_block"],
    },
    "am_banks_and_bytes_per_instance": {
      "banks": 2,
      "payload_bytes_per_bank": g["am_payload_bytes_per_bank"],
    },
    "operand_groups_and_bytes_per_instance": {
      "groups": 2,
      "payload_bytes_per_group": g["operand_group_payload_bytes"],
      # A SEPARATE quantity: one K-step's A/B payload, never the group capacity.
      "payload_bytes_per_k_step": g["operand_payload_bytes_per_k_step"],
    },
    "drain_buffer_per_instance": {
      "rows": g["drain_rows"],
      "row_bytes": g["drain_row_bytes"],
      "reserve_rows_before_drain": g["drain_rows"],
    },
    "action_and_event_budgets": {
      "moves_per_context": dict(g["moves_per_context"]),
      "action_table_entries": 1 << 5,
      "event_table_entries": 1 << 5,
      "terminal_capacity": 2 * count + 8,
      "terminal_accounting": IDENTITY_CARRIERS["terminal_accounting"],
    },
    "rvv_service_variant": rvv,
    "supported_entry_classes": [entry],
    "observation_version": "cn_cu_edges/v1",
  }


def _audit_completion_keys(authority: dict[str, Any]) -> None:
  ids = authority["completion_identities"]
  if list(ids["owner"]) != list(OWNER_FIELDS):
    raise CuTargetError("INCOMPLETE_COMPLETION_KEY", "owner")
  for kind, fields in COMPLETION_KEYS.items():
    key = ids[kind]
    if not isinstance(key, list) or len(key) != len(fields) or set(key) != set(fields):
      raise CuTargetError("INCOMPLETE_COMPLETION_KEY", kind.rstrip("_key"))


def _audit_identity_carriers(authority: dict[str, Any]) -> None:
  carriers = authority["identity_carriers"]
  for field, want in IDENTITY_CARRIERS.items():
    if carriers.get(field) != want:
      raise CuTargetError("BAD_IDENTITY_CARRIER", f"{field} drifted from the fixed carrier policy")


def _audit_authority(authority: dict[str, Any], ind: dict[str, Any]) -> dict[str, Any]:
  """The authority must agree with every independent source or rendering refuses."""
  legacy = authority["legacy_baseline"]
  freeze = json.loads(FREEZE.read_bytes())
  if (
    hashlib.sha256(FREEZE.read_bytes()).hexdigest() != legacy["seal_sha256"]
    or freeze["protocol_seq"] != legacy["seal_seq"]
    or hashlib.sha256(LEGACY.read_bytes()).hexdigest() != legacy["config_sha256"]
  ):
    raise CuTargetError("STALE_BASELINE", "the seal or cs1_c2 baseline pins no longer read back")
  for header, needle, field in (
    (CN_ABI_HEADER, "#define CN_ABI_VERSION 2u", "session_abi"),
    (CN_VME_HEADER, "#define CN_VME_ABI_VERSION 1u", "vme_extension_abi"),
  ):
    if needle not in header.read_text():
      raise CuTargetError("STALE_BASELINE", f"{field} no longer reads back from the C ABI header")
    if field == "session_abi" and int(authority["abi"]["session_abi"]) != 2:
      raise CuTargetError("STALE_BASELINE", "session_abi must stay 2")
  if authority["abi"]["observation_version"] != "cn_cu_edges/v1":
    raise CuTargetError("CONFLICT", "CU targets must refer to the W7 edge stream version")
  _audit_completion_keys(authority)
  _audit_identity_carriers(authority)

  topo = authority["topology"]
  if (int(topo["tile_count"]), int(topo["context_count"])) != (ind["tile_count"], ind["context_count"]):
    raise CuTargetError("CONFLICT", "authority topology disagrees with the committed cs1_c2 target")
  if int(topo["max_representable_instances"]) != 4:
    raise CuTargetError("CONFLICT", "N=4 is the quota boundary; max_representable_instances is 4")

  g = authority["geometry"]
  want_geometry = {
    "logical_output_mn": [ind["m"], ind["n"]],
    "mac_k_step": ind["mac_k_step"],
    "accumulator_bytes": ind["accumulator_bytes"],
    "operand_element_bytes": ind["operand_element_bytes"],
    "k_block": ind["k_block"],
    "am_banks_per_instance": 2,
    "am_payload_bytes_per_bank": ind["am_payload_bytes_per_bank"],
    "operand_groups_per_instance": 2,
    "operand_group_payload_bytes": ind["operand_group_payload_bytes"],
    "operand_payload_bytes_per_k_step": ind["operand_payload_bytes_per_k_step"],
    "drain_rows_per_instance": ind["drain_rows"],
    "drain_row_bytes": ind["drain_row_bytes"],
  }
  for field, want in want_geometry.items():
    if g.get(field) != want:
      raise CuTargetError("CONFLICT", f"authority geometry {field} disagrees with independent sources")
  budget = authority["budget"]
  if (
    budget["terminal_capacity_formula"] != "2*N + 8"
    or budget["task_limit_formula"] != "N == 1 ? 1 : min(2, N - 1)"
  ):
    raise CuTargetError("CONFLICT", "authority quota or reliable terminal bound differs from the decision")
  if any(
    type(budget[k]) is not int or budget[k] != 32 for k in ("action_table_entries", "event_table_entries")
  ):
    raise CuTargetError("CONFLICT", "the five-bit static selector cannot address another table entry")
  if canonical_bytes(budget["moves_per_context"]) != canonical_bytes(ind["moves_per_context"]):
    raise CuTargetError("CONFLICT", "authority move budget disagrees with the approved full block")
  if int(budget["drain_reserve_rows_per_instance"]) != ind["drain_rows"]:
    raise CuTargetError("CONFLICT", "drain reservation must cover all rows before a non-stallable drain")

  by_name = {v["target"]: v for v in ind["variants"].values()}
  for name, spec in authority["targets"].items():
    role = spec["roles"][0]
    reg = ind["variants"].get(role)
    if reg is None or reg["target"] != name:
      raise CuTargetError("CONFLICT", f"{name} claims role {role} which is not registered to it")
    if (
      int(spec["physical_instance_count"]) != reg["count"]
      or str(spec["rvv_service_variant"]) != reg["rvv"]
      or str(spec["entry_class"]) != reg["entry"]
    ):
      raise CuTargetError("CONFLICT", f"{name} disagrees with the T001-registered variant {role}")
    if name not in REGISTERED:
      raise CuTargetError("NOT_CANONICAL", f"{name} is not a canonical config name")
    if name not in by_name:
      raise CuTargetError("NOT_CANONICAL", f"{name} has no registered variant at all")
  if set(authority["targets"]) != set(REGISTERED):
    raise CuTargetError("NOT_CANONICAL", "the v1 authority must retain the four T001 variants")
  unit = authority["unit_only_targets"]
  if set(unit) != {UNIT_ONLY} or int(unit[UNIT_ONLY]["physical_instance_count"]) != 4:
    raise CuTargetError("NOT_CANONICAL", "the unit-only quota probe must remain distinct")
  return by_name


def _provenance(name: str) -> dict[str, str]:
  quad = name == QUAD_TARGET
  return {
    "authority": (QUAD if quad else AUTHORITY).relative_to(ROOT).as_posix(),
    # Only the base workload geometry, not a performance registration, applies to T014.
    "base_run" if quad else "registered_variants": REG.relative_to(ROOT).as_posix(),
    "scenario_blocking": SCENARIO.relative_to(ROOT).as_posix(),
    "numeric_profile": NUMERIC.relative_to(ROOT).as_posix(),
    "legacy_tile_baseline": LEGACY.relative_to(ROOT).as_posix(),
    "approved_budget_text": DECISION_TEXT.relative_to(ROOT).as_posix(),
  }


def _support(name: str) -> dict[str, Any]:
  card = "T014" if name == QUAD_TARGET else "T007"
  return {
    "executable": False,
    "unit_only": name == UNIT_ONLY,
    "full_build": f"rejected pending {card} (physical N-way elaboration); no Bazel variant, no .so path",
    "note": "requirements on a future provider/RTL, not claims about an existing library or Tile",
  }


def _doc(name: str, count: int, entry: str, rvv: str, ind: dict[str, Any]) -> dict[str, Any]:
  caps = expected_capabilities(name, count, entry, rvv, ind)
  provenance = _provenance(name)
  return {
    "schema": SCHEMA,
    "kind": "cu_target",
    "name": name,
    "generated_by": GENERATOR,
    "authority": provenance["authority"],
    "capabilities": caps,
    "capabilities_sha256": capabilities_digest(caps),
    "abi": {
      "session_abi": 2,
      "capability_query_symbol": "bp_cu_caps",
      "trusted_setup_symbol": "bp_cu_attach",
      "identity_carriers": {k: IDENTITY_CARRIERS[k] for k in IDENTITY_CARRIERS},
    },
    "memory": dict(ind["memory"]),
    "support": _support(name),
    "provenance": provenance,
  }


def render_family() -> dict[str, dict[str, Any]]:
  """Render the canonical targets and the separate, non-config N=4 quota probe."""
  authority = yaml.safe_load(AUTHORITY.read_bytes())
  if authority.get("schema") != "cn_cu_target_authority/v1":
    raise CuTargetError("INVALID_HEADER", "authority schema drifted")
  ind = independent()
  _audit_authority(authority, ind)
  specs = {
    **authority["targets"],
    QUAD_TARGET: _quad_profile(ind),
    UNIT_ONLY: authority["unit_only_targets"][UNIT_ONLY],
  }
  family: dict[str, dict[str, Any]] = {}
  for name, spec in specs.items():
    family[name] = _doc(
      name,
      spec["physical_instance_count"],
      spec["entry_class"],
      spec["rvv_service_variant"],
      ind,
    )
  return family


def render_texts() -> dict[str, str]:
  """YAML texts of the canonical configs (the unit-only probe is never rendered)."""
  family = render_family()
  return {name: yaml.safe_dump(family[name], sort_keys=False, width=1000) for name in CANONICAL}


def validate(doc: dict[str, Any]) -> None:
  """Independent audit of one parsed cu_target config; raises CuTargetError."""
  if not isinstance(doc, dict) or doc.get("schema") != SCHEMA or doc.get("kind") != "cu_target":
    raise CuTargetError("INVALID_HEADER", f"expected {SCHEMA}/cu_target")
  name = doc.get("name")
  if not isinstance(name, str) or not NAME_RE.match(name):
    raise CuTargetError("BAD_NAME", f"target name {name!r} is not a plain identifier")
  if name == UNIT_ONLY:
    raise CuTargetError("NOT_CANONICAL", "the N=4 probe is unit-only; it is never a config")
  ind = independent()
  if name not in CANONICAL:
    raise CuTargetError("NOT_CANONICAL", f"{name} is not a canonical CU target")
  if set(doc) != {
    "schema",
    "kind",
    "name",
    "generated_by",
    "authority",
    "capabilities",
    "capabilities_sha256",
    "abi",
    "memory",
    "support",
    "provenance",
  }:
    raise CuTargetError("INVALID_HEADER", f"{name}: unexpected top-level field set")
  provenance = _provenance(name)
  if (
    doc["generated_by"] != GENERATOR
    or doc["authority"] != provenance["authority"]
    or doc["provenance"] != provenance
  ):
    raise CuTargetError("INVALID_HEADER", f"{name}: wrong target authority or provenance")
  if name == QUAD_TARGET:
    quad = _quad_profile(ind)
    want = expected_capabilities(
      name, quad["physical_instance_count"], quad["entry_class"], quad["rvv_service_variant"], ind
    )
  else:
    r = next(v for v in ind["variants"].values() if v["target"] == name)
    want = expected_capabilities(name, r["count"], r["entry"], r["rvv"], ind)
  caps = doc["capabilities"]
  if not isinstance(caps, dict) or set(caps) != set(want):
    raise CuTargetError("CAPABILITY_FIELDS", f"{name}: capability field set drifted")

  def compare(path: str, got: Any, expected: Any) -> None:
    # Python compares True == 1, including inside nested budget dictionaries.
    if type(got) is not type(expected) or canonical_bytes(got) != canonical_bytes(expected):
      raise CuTargetError("CAPABILITY_MISMATCH", f"{name}:{path}")

  for field, value in want.items():
    if isinstance(value, dict):
      got = caps.get(field)
      if not isinstance(got, dict) or set(got) != set(value):
        raise CuTargetError("CAPABILITY_FIELDS", f"{name}:{field} field set drifted")
      for sub, subval in value.items():
        compare(f"{field}.{sub}", got[sub], subval)
    else:
      compare(field, caps.get(field), value)
  if capabilities_digest(caps) != doc.get("capabilities_sha256"):
    raise CuTargetError("HASH_MISMATCH", f"{name}: capabilities_sha256 does not cover the capabilities")
  abi = doc["abi"]
  if not isinstance(abi, dict) or set(abi) != {
    "session_abi",
    "capability_query_symbol",
    "trusted_setup_symbol",
    "identity_carriers",
  }:
    raise CuTargetError("INVALID_HEADER", f"{name}: abi field set drifted")
  if (
    type(abi["session_abi"]) is not int
    or abi["session_abi"] != 2
    or abi["capability_query_symbol"] != "bp_cu_caps"
    or abi["trusted_setup_symbol"] != "bp_cu_attach"
  ):
    raise CuTargetError("INVALID_HEADER", f"{name}: abi symbols must stay the proposed defaults")
  if canonical_bytes(abi["identity_carriers"]) != canonical_bytes(IDENTITY_CARRIERS):
    raise CuTargetError("BAD_IDENTITY_CARRIER", f"{name}: carrier policy drifted")
  if canonical_bytes(doc["memory"]) != canonical_bytes(ind["memory"]):
    raise CuTargetError("BAD_MEMORY", f"{name}: memory envelope disagrees with cs1_c2/W5")
  if canonical_bytes(doc["support"]) != canonical_bytes(_support(name)):
    raise CuTargetError("INVALID_HEADER", f"{name}: support block must refuse executability")


# ---------------------------------------------------------------------------
# Compile-time consumers (C and SV). The consumers bind the GENERATED constants against the
# FROZEN approved full-block literals, so a tampered config value fails compilation even when
# every relation inside the config is internally consistent.
#


def _occupancy_widths(doc: dict[str, Any]) -> dict[str, int]:
  """Preparation constants, not wire fields. Full occupancy includes the endpoint."""
  if doc["name"] != QUAD_TARGET:
    return {}
  caps = doc["capabilities"]
  n = caps["physical_instance_count"]
  return {
    "INSTANCE_COUNT_BITS_MIN": n.bit_length(),
    "AM_BANK_COUNT_BITS_MIN": (n * caps["am_banks_and_bytes_per_instance"]["banks"]).bit_length(),
    "OPERAND_GROUP_COUNT_BITS_MIN": (
      n * caps["operand_groups_and_bytes_per_instance"]["groups"]
    ).bit_length(),
    "DRAIN_ROW_COUNT_BITS_MIN": (n * caps["drain_buffer_per_instance"]["rows"]).bit_length(),
    "TERMINAL_COUNT_BITS_MIN": caps["action_and_event_budgets"]["terminal_capacity"].bit_length(),
  }


def c_header(doc: dict[str, Any]) -> str:
  caps = doc["capabilities"]
  macro = f"CN_{doc['name'].upper()}"
  bg = caps["block_geometry"]
  am = caps["am_banks_and_bytes_per_instance"]
  og = caps["operand_groups_and_bytes_per_instance"]
  drain = caps["drain_buffer_per_instance"]
  budgets = caps["action_and_event_budgets"]
  lines = [
    f"/* GENERATED consumer constants of the {doc['name']} target (T002); do not edit. */",
    "#ifndef CN_CU_TARGET_PARAMS_H_",
    "#define CN_CU_TARGET_PARAMS_H_",
    f'#define {macro}_TARGET_IDENTITY "{caps["target_identity"]}"',
    f"#define {macro}_PHYSICAL_INSTANCE_COUNT {caps['physical_instance_count']}",
    f"#define {macro}_TILE_COUNT {caps['tile_count']}",
    f"#define {macro}_CONTEXT_COUNT {caps['context_count']}",
    f"#define {macro}_TASK_LIMIT {caps['task_limit']}",
    f"#define {macro}_INSTANCE_INDEX_BITS_MIN {caps['instance_index_bits_min']}",
    *(f"#define {macro}_{key} {value}" for key, value in _occupancy_widths(doc).items()),
    f"#define {macro}_LOGICAL_M {bg['logical_output_mn'][0]}",
    f"#define {macro}_LOGICAL_N {bg['logical_output_mn'][1]}",
    f"#define {macro}_MAC_K_STEP {bg['mac_k_step']}",
    f"#define {macro}_ACCUMULATOR_BYTES {bg['accumulator_bytes']}",
    f"#define {macro}_OPERAND_ELEMENT_BYTES {bg['operand_element_bytes']}",
    f"#define {macro}_K_BLOCK {bg['k_block']}",
    f"#define {macro}_AM_BANKS_PER_INSTANCE {am['banks']}",
    f"#define {macro}_AM_PAYLOAD_BYTES_PER_BANK {am['payload_bytes_per_bank']}",
    f"#define {macro}_OPERAND_GROUPS_PER_INSTANCE {og['groups']}",
    f"#define {macro}_OPERAND_GROUP_PAYLOAD_BYTES {og['payload_bytes_per_group']}",
    f"#define {macro}_OPERAND_PAYLOAD_BYTES_PER_K_STEP {og['payload_bytes_per_k_step']}",
    f"#define {macro}_DRAIN_ROWS {drain['rows']}",
    f"#define {macro}_DRAIN_ROW_BYTES {drain['row_bytes']}",
    f"#define {macro}_DRAIN_RESERVE_ROWS {drain['reserve_rows_before_drain']}",
    f"#define {macro}_MOVES_READ_PER_CONTEXT {budgets['moves_per_context']['read']}",
    f"#define {macro}_MOVES_WRITE_PER_CONTEXT {budgets['moves_per_context']['write']}",
    f"#define {macro}_ACTION_TABLE_ENTRIES {budgets['action_table_entries']}",
    f"#define {macro}_EVENT_TABLE_ENTRIES {budgets['event_table_entries']}",
    f"#define {macro}_TERMINAL_CAPACITY {budgets['terminal_capacity']}",
    f'#define {macro}_RVV_SERVICE "{caps["rvv_service_variant"]}"',
    f'#define {macro}_ENTRY_CLASS "{caps["supported_entry_classes"][0]}"',
    f'#define {macro}_CAPABILITIES_SHA256 "{doc["capabilities_sha256"]}"',
    "#endif",
    "",
  ]
  return "\n".join(lines)


def c_consumer(name: str) -> str:
  m = f"CN_{name.upper()}"
  quad = ""
  if name == QUAD_TARGET:
    quad = f"""_Static_assert({m}_PHYSICAL_INSTANCE_COUNT == 4 &&
               {m}_PHYSICAL_INSTANCE_COUNT == {m}_CONTEXT_COUNT * {m}_TASK_LIMIT,
               "quad requires two atomic pairs");
_Static_assert(__builtin_strcmp({m}_TARGET_IDENTITY, "{name}") == 0 &&
               __builtin_strcmp({m}_RVV_SERVICE, "original") == 0, "quad identity");
_Static_assert({m}_INSTANCE_INDEX_BITS_MIN == 2 && {m}_INSTANCE_COUNT_BITS_MIN == 3 &&
               {m}_AM_BANK_COUNT_BITS_MIN == 4 && {m}_OPERAND_GROUP_COUNT_BITS_MIN == 4 &&
               {m}_DRAIN_ROW_COUNT_BITS_MIN == 7 && {m}_TERMINAL_COUNT_BITS_MIN == 5,
               "quad index and full occupancy widths");
"""
  return f"""/* GENERATED compile-time consumer of the {name} target (T002). The literals on the
 * right-hand sides are the APPROVED full-block budget, independent of the config: a tampered
 * config value fails compilation even if the config is internally consistent. */
#include "{name}_cu_params.h"

_Static_assert({m}_PHYSICAL_INSTANCE_COUNT >= 1 && {m}_PHYSICAL_INSTANCE_COUNT <= 4,
               "N stays within the registered 1..4 boundary");
_Static_assert({m}_TILE_COUNT == 1, "the CU family is one physical Tile");
_Static_assert({m}_CONTEXT_COUNT == 2, "the CU family is two-Context");
_Static_assert({m}_TASK_LIMIT == (({m}_PHYSICAL_INSTANCE_COUNT) == 1
                ? 1
                : (({m}_PHYSICAL_INSTANCE_COUNT) - 1 < 2 ? ({m}_PHYSICAL_INSTANCE_COUNT) - 1 : 2)),
               "per-Task quota is N==1 ? 1 : min(2, N-1)");
_Static_assert((({m}_PHYSICAL_INSTANCE_COUNT) - 1) >> {m}_INSTANCE_INDEX_BITS_MIN == 0,
               "the instance index width must still index every instance");
_Static_assert({m}_AM_BANKS_PER_INSTANCE == 2, "approved full block: two AMs per instance");
_Static_assert({m}_AM_PAYLOAD_BYTES_PER_BANK == 1024,
               "approved full block: one complete 16x16 FP32 AM state is 1024 B");
_Static_assert({m}_AM_BANKS_PER_INSTANCE * {m}_AM_PAYLOAD_BYTES_PER_BANK == 2048,
               "per-instance AM payload is exactly the approved full block");
_Static_assert({m}_OPERAND_GROUPS_PER_INSTANCE == 2, "approved full block: two operand groups");
_Static_assert({m}_OPERAND_GROUP_PAYLOAD_BYTES == 2048,
               "approved full block: one group is the complete A/B 16x16x32 BF16 set");
_Static_assert({m}_OPERAND_PAYLOAD_BYTES_PER_K_STEP == 128,
               "one K-step's A/B payload is the SEPARATE 128 B quantity");
_Static_assert(({m}_K_BLOCK / {m}_MAC_K_STEP) * {m}_OPERAND_PAYLOAD_BYTES_PER_K_STEP
                   == {m}_OPERAND_GROUP_PAYLOAD_BYTES,
               "the group total must equal k-steps x the 128 B K-step payload");
_Static_assert({m}_DRAIN_ROWS == 16 && {m}_DRAIN_ROW_BYTES == 32,
               "approved full block: 16 drain rows x 32 B");
_Static_assert({m}_DRAIN_ROWS * {m}_DRAIN_ROW_BYTES == 512,
               "the drain buffer holds one complete 16x16 BF16 output block");
_Static_assert({m}_DRAIN_RESERVE_ROWS == {m}_DRAIN_ROWS,
               "a non-stallable full drain reserves all rows up front");
_Static_assert({m}_MOVES_READ_PER_CONTEXT == 1 && {m}_MOVES_WRITE_PER_CONTEXT == 1,
               "per Context: one read move and one write move");
_Static_assert({m}_ACTION_TABLE_ENTRIES == (1u << 5) && {m}_EVENT_TABLE_ENTRIES == (1u << 5),
               "static actions and one event per producer must fit the uimm5 selector");
_Static_assert({m}_TERMINAL_CAPACITY == 2 * {m}_PHYSICAL_INSTANCE_COUNT + 8,
               "physical terminal capacity is 2N + 8 (reserved + occupied until consumed)");

{quad}int cn_cu_target_consumer(void) {{ return {m}_TERMINAL_CAPACITY; }}
"""


def sv_package(doc: dict[str, Any]) -> str:
  caps = doc["capabilities"]
  bg = caps["block_geometry"]
  am = caps["am_banks_and_bytes_per_instance"]
  og = caps["operand_groups_and_bytes_per_instance"]
  drain = caps["drain_buffer_per_instance"]
  budgets = caps["action_and_event_budgets"]
  quad = ""
  if doc["name"] == QUAD_TARGET:
    quad = (
      f'  localparam string TARGET_IDENTITY = "{caps["target_identity"]}";\n'
      f'  localparam string RVV_SERVICE = "{caps["rvv_service_variant"]}";\n'
    )
    quad += "".join(f"  localparam int {k} = {v};\n" for k, v in _occupancy_widths(doc).items())
  return f"""// GENERATED consumer constants of the {doc["name"]} target (T002); do not edit.
// Carried identity values (generation/sequence/frame/token/beat) use fixed little-endian
// 64-bit containers and REFUSE overflow; narrower hardware widths need a quiescence and
// injectivity derivation that does not exist yet.
package {doc["name"]}_target_pkg;
  localparam int PHYSICAL_INSTANCE_COUNT = {caps["physical_instance_count"]};
  localparam int TILE_COUNT = {caps["tile_count"]};
  localparam int CONTEXT_COUNT = {caps["context_count"]};
  localparam int TASK_LIMIT = {caps["task_limit"]};
  localparam int INSTANCE_INDEX_BITS_MIN = {caps["instance_index_bits_min"]};
{quad}  localparam int LOGICAL_M = {bg["logical_output_mn"][0]};
  localparam int LOGICAL_N = {bg["logical_output_mn"][1]};
  localparam int MAC_K_STEP = {bg["mac_k_step"]};
  localparam int ACCUMULATOR_BYTES = {bg["accumulator_bytes"]};
  localparam int OPERAND_ELEMENT_BYTES = {bg["operand_element_bytes"]};
  localparam int K_BLOCK = {bg["k_block"]};
  localparam int AM_BANKS_PER_INSTANCE = {am["banks"]};
  localparam int AM_PAYLOAD_BYTES_PER_BANK = {am["payload_bytes_per_bank"]};
  localparam int OPERAND_GROUPS_PER_INSTANCE = {og["groups"]};
  localparam int OPERAND_GROUP_PAYLOAD_BYTES = {og["payload_bytes_per_group"]};
  localparam int OPERAND_PAYLOAD_BYTES_PER_K_STEP = {og["payload_bytes_per_k_step"]};
  localparam int DRAIN_ROWS = {drain["rows"]};
  localparam int DRAIN_ROW_BYTES = {drain["row_bytes"]};
  localparam int MOVES_READ_PER_CONTEXT = {budgets["moves_per_context"]["read"]};
  localparam int MOVES_WRITE_PER_CONTEXT = {budgets["moves_per_context"]["write"]};
  localparam int ACTION_TABLE_ENTRIES = {budgets["action_table_entries"]};
  localparam int EVENT_TABLE_ENTRIES = {budgets["event_table_entries"]};
  localparam int TERMINAL_CAPACITY = {budgets["terminal_capacity"]};
endpackage
"""


def sv_consumer(name: str) -> str:
  quad = ""
  if name == QUAD_TARGET:
    quad = f"""  if (PHYSICAL_INSTANCE_COUNT != 4 || PHYSICAL_INSTANCE_COUNT != CONTEXT_COUNT * TASK_LIMIT)
    $error("quad requires two atomic pairs");
  if (TARGET_IDENTITY != "{name}" || RVV_SERVICE != "original") $error("quad identity");
  if (INSTANCE_INDEX_BITS_MIN != 2 || INSTANCE_COUNT_BITS_MIN != 3 ||
      AM_BANK_COUNT_BITS_MIN != 4 || OPERAND_GROUP_COUNT_BITS_MIN != 4 ||
      DRAIN_ROW_COUNT_BITS_MIN != 7 || TERMINAL_COUNT_BITS_MIN != 5)
    $error("quad index and full occupancy widths");
"""
  return f"""// GENERATED compile-time consumer of the {name} target (T002). Every $error compares a
// generated localparam against an APPROVED full-block literal: a tampered value fails
// elaboration even if the config is internally consistent.
module {name}_target_consumer;
  import {name}_target_pkg::*;
  if (PHYSICAL_INSTANCE_COUNT < 1 || PHYSICAL_INSTANCE_COUNT > 4)
    $error("N stays within the registered 1..4 boundary");
  if (TILE_COUNT != 1) $error("the CU family is one physical Tile");
  if (CONTEXT_COUNT != 2) $error("the CU family is two-Context");
  if (ACTION_TABLE_ENTRIES != 32 || EVENT_TABLE_ENTRIES != 32) $error("invalid static selector bounds");
  if (TASK_LIMIT > PHYSICAL_INSTANCE_COUNT) $error("the per-Task quota cannot exceed N");
  if (TASK_LIMIT != (PHYSICAL_INSTANCE_COUNT == 1 ? 1 :
                     (PHYSICAL_INSTANCE_COUNT - 1 < 2 ? PHYSICAL_INSTANCE_COUNT - 1 : 2)))
    $error("per-Task quota is N==1 ? 1 : min(2, N-1)");
  if (((PHYSICAL_INSTANCE_COUNT - 1) >> INSTANCE_INDEX_BITS_MIN) != 0)
    $error("the instance index width must still index every instance");
  if (AM_BANKS_PER_INSTANCE != 2 || AM_PAYLOAD_BYTES_PER_BANK != 1024)
    $error("approved full block: two complete 1024 B AMs per instance");
  if (AM_BANKS_PER_INSTANCE * AM_PAYLOAD_BYTES_PER_BANK != 2048)
    $error("per-instance AM payload is exactly the approved full block");
  if (OPERAND_GROUPS_PER_INSTANCE != 2 || OPERAND_GROUP_PAYLOAD_BYTES != 2048)
    $error("approved full block: two complete 2048 B operand groups per instance");
  if (OPERAND_PAYLOAD_BYTES_PER_K_STEP != 128)
    $error("one K-step's A/B payload is the SEPARATE 128 B quantity");
  if ((K_BLOCK / MAC_K_STEP) * OPERAND_PAYLOAD_BYTES_PER_K_STEP != OPERAND_GROUP_PAYLOAD_BYTES)
    $error("the group total must equal k-steps x the 128 B K-step payload");
  if (DRAIN_ROWS != 16 || DRAIN_ROW_BYTES != 32)
    $error("approved full block: 16 drain rows x 32 B");
  if (DRAIN_ROWS * DRAIN_ROW_BYTES != 512)
    $error("the drain buffer holds one complete 16x16 BF16 output block");
  if (MOVES_READ_PER_CONTEXT != 1 || MOVES_WRITE_PER_CONTEXT != 1)
    $error("per Context: one read move and one write move");
  if (TERMINAL_CAPACITY != 2 * PHYSICAL_INSTANCE_COUNT + 8)
    $error("physical terminal capacity is 2N + 8 (reserved + occupied until consumed)");
{quad}endmodule
"""


# ---------------------------------------------------------------------------
# T002 revision 5 preseal candidate: producer, independent validator, and host
# capacity predicate. Preseal only; never grants execution or allocates CSRs.
#

R5_SCHEMA = "cn_cu_r5_candidate/v1"
R5_STATUS = "PRESEAL_NO_EXECUTION_AUTHORITY"
R5_POLICY_SCHEMA = "cn_cu_setup_policy/v3"
R5_TABLE_SCHEMA = "cn_cu_exec/v3"
R5_OBS_SCHEMA = "cn_cu_edges/v2"
R5_TARGETS = ("cu_c2_n1", "cu_c2_n2", "cu_c2_n3", "cu_c2_n4")
R4 = H / "protocol/CU_PROTOCOL_FREEZE.v4.json"
R5_POLICY = H / "protocol/cu_program_policy_v3.yaml"
R5_EXEC = H / "protocol/cu_exec_v3.json"
CU_SETUP = H / "protocol/cu_setup_v1.json"
R5_CONTRACT_SHA256 = "dcba5938ff5a0f05cd9a0cda09dc98b4c4844323c1d45a4b669294c0591dce64"
R4_SEAL_SHA256 = "e784cfbcaf20f369b2d307b82df6fc911f4907ce69c6389ee4b47dca4b26b705"
_R5_FITS_KEYS = (
  "POLICY_BYTES",
  "TEXT_BYTES",
  "SELECTORS",
  "MAX_VIEWS",
  "MAX_CHAINS",
  "TASK_LIMIT",
  "TABLE_WORDS",
  "TERMINAL_RECORDS",
)


def _r5_check_name(name: Any) -> str:
  if type(name) is not str or not NAME_RE.match(name):
    raise CuTargetError("BAD_NAME", f"target name {name!r} is not a plain identifier")
  if name not in R5_TARGETS:
    raise CuTargetError("NOT_CANONICAL", f"{name} is not an approved T002 R5 target")
  return name


def _sha_bytes(path: Path) -> tuple[bytes, str]:
  try:
    raw = path.read_bytes()
  except OSError as exc:
    raise CuTargetError("MISSING_SOURCE", f"cannot read {path}: {exc}") from exc
  return raw, hashlib.sha256(raw).hexdigest()


def _r5_sources(name: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
  """Pin exact source bytes before parsing; a self-consistent rehash is not authority."""
  _r5_check_name(name)
  r4_raw, pin = _sha_bytes(R4)
  if pin != R4_SEAL_SHA256:
    raise CuTargetError("STALE_BASELINE", "R4 seal changed")
  policy_raw, policy_sha = _sha_bytes(R5_POLICY)
  exec_raw, exec_sha = _sha_bytes(R5_EXEC)
  sources = {
    "hardware/coral_nexus/protocol/cu_program_policy_v3.yaml": policy_sha,
    "hardware/coral_nexus/protocol/cu_exec_v3.json": exec_sha,
  }
  if hashlib.sha256(canonical_bytes(sources)).hexdigest() != R5_CONTRACT_SHA256:
    raise CuTargetError("STALE_BASELINE", "T019 policy or projection changed")
  r4 = json.loads(r4_raw)
  if _sha_bytes(FREEZE)[1] != r4["candidate"]["legacy_seal_sha256"]:
    raise CuTargetError("STALE_BASELINE", "legacy protocol seal changed")
  for rel, digest in r4["candidate"]["members"].items():
    if _sha_bytes(ROOT / rel)[1] != digest:
      raise CuTargetError("STALE_BASELINE", f"changed R4 member: {rel}")
  projection = json.loads(exec_raw)
  families = projection["mode_families"]
  for record in (families["numeric_profile"], *families["families"].values()):
    if _sha_bytes(ROOT / record["source"])[1] != record["sha256"]:
      raise CuTargetError("STALE_BASELINE", f"changed numeric source: {record['source']}")
  target = projection["targets"]["supported"][name]
  cfg = yaml.safe_load((ROOT / target["config"]).read_bytes())
  validate(cfg)
  if cfg["name"] != name or target["capabilities_sha256"] != cfg["capabilities_sha256"]:
    raise CuTargetError("HASH_MISMATCH", f"{name}: T019 and R4 disagree")
  return cfg, yaml.safe_load(policy_raw), projection


def r5_candidate(name: str) -> dict[str, Any]:
  """Project the T019 limits. This record cannot be supplied as an executable config."""
  cfg, policy, projection = _r5_sources(name)
  cu_carriers.audit(cu_carriers.manifest())
  selector = cu_carriers.audit_operation()
  carrier = projection["selection"]["frozen_carriers"]
  if selector["csr"] != carrier["selector_csr"]:
    raise CuTargetError("CONFLICT", "selector is not the audited R3 operation carrier")
  target = projection["targets"]["supported"][name]
  n = target["physical_instance_count"]
  row = projection["capacity_and_inflight_bounds"]["per_n"][str(n)]
  sections = projection["table"]["sections"]
  size = projection["table"]["size_derivation"]
  return {
    "schema": R5_SCHEMA,
    "target": name,
    "status": projection["status"],
    "policy_schema": policy["schema"],
    "table_schema": projection["schema"],
    "observation_schema": policy["related_versions"]["observation"],
    "target_sha256": cfg["capabilities_sha256"],
    "predecessor_sha256": projection["predecessor"]["t002_r4_seal_sha256"],
    "contract_sha256": R5_CONTRACT_SHA256,
    "limits": {
      "INSTANCES": n,
      "TASK_LIMIT": target["task_limit"],
      "INSTANCE_INDEX_BITS": row["instance_index_bits"],
      "INSTANCE_COUNT_BITS": row["instance_count_bits"],
      "TERMINAL_RECORDS": row["terminal_capacity"],
      "TERMINAL_COUNT_BITS": row["terminal_count_bits"],
      "AM_BANKS": row["am_banks_total"],
      "OPERAND_GROUPS": row["operand_groups_total"],
      "DRAIN_ROWS": row["drain_rows_total"],
      "SELECTORS": carrier["selector_max_entries"],
      "MAX_VIEWS": sections["views"]["max_rows"],
      "MAX_CHAINS": sections["chains"]["max_rows"],
      "POLICY_BYTES": policy["policy_byte_acceptance"]["max_policy_bytes"],
      "TEXT_BYTES": policy["policy_byte_acceptance"]["dual_slot_text_max_bytes"],
      "TABLE_WORDS": size["max_words_per_slot"],
      "TABLE_COUNT_BITS": size["per_slot_word_count_bits_min"],
      "TABLE_BYTES": size["max_bytes_per_slot"],
    },
  }


def validate_r5_candidate(doc: dict[str, Any]) -> None:
  """Recompute sizes independently from W5, the R4 target and the logical row grammar."""
  if not isinstance(doc, dict):
    raise CuTargetError("INVALID_HEADER", "expected an R5 candidate")
  name = _r5_check_name(doc.get("target"))
  cfg, policy, projection = _r5_sources(name)
  expected = {
    "schema": R5_SCHEMA,
    "target": name,
    "status": R5_STATUS,
    "policy_schema": R5_POLICY_SCHEMA,
    "table_schema": R5_TABLE_SCHEMA,
    "observation_schema": R5_OBS_SCHEMA,
    "target_sha256": capabilities_digest(cfg["capabilities"]),
    "predecessor_sha256": R4_SEAL_SHA256,
    "contract_sha256": R5_CONTRACT_SHA256,
  }
  if doc.keys() != expected.keys() | {"limits"} or any(doc[k] != v for k, v in expected.items()):
    raise CuTargetError("INVALID_HEADER", f"{name}: untrusted candidate identity or scope")
  caps = cfg["capabilities"]
  n = caps["physical_instance_count"]
  moves = sum(caps["action_and_event_budgets"]["moves_per_context"].values())
  terminals = 2 * n + caps["context_count"] * (moves + 2)
  slots = yaml.safe_load(W5.read_bytes())["binding_manifest"]["scalar"]["linked_slot"]["slot_names"]
  if slots != ["A", "B"]:
    raise CuTargetError("CONFLICT", "W5 dual-slot residency changed")
  envelope = json.loads(CU_SETUP.read_bytes())["envelope"]
  selectors = 1 << 5  # existing uimm5; each chain needs distinct seed, MAC and drain rows
  views = policy["capacity_bounds"]["static_selector_domain"]["views_max"]
  chains = selectors // len(policy["sections"]["operations"]["steps"])
  maxima = (1, selectors, selectors, selectors, views, chains)
  table = projection["table"]
  words = sum(
    len(table["sections"][k]["fields"]) * count
    for k, count in zip(table["section_order"], maxima, strict=True)
  )
  want = {
    "INSTANCES": n,
    "TASK_LIMIT": caps["task_limit"],
    "INSTANCE_INDEX_BITS": max(1, (n - 1).bit_length()),
    "INSTANCE_COUNT_BITS": n.bit_length(),
    "TERMINAL_RECORDS": terminals,
    "TERMINAL_COUNT_BITS": terminals.bit_length(),
    "AM_BANKS": n * caps["am_banks_and_bytes_per_instance"]["banks"],
    "OPERAND_GROUPS": n * caps["operand_groups_and_bytes_per_instance"]["groups"],
    "DRAIN_ROWS": n * caps["drain_buffer_per_instance"]["rows"],
    "SELECTORS": selectors,
    "MAX_VIEWS": views,
    "MAX_CHAINS": chains,
    "POLICY_BYTES": envelope["max_bytes"] - envelope["header_bytes"],
    "TEXT_BYTES": cfg["memory"]["itcm_bytes"] // len(slots),
    "TABLE_WORDS": words,
    "TABLE_COUNT_BITS": words.bit_length(),
    "TABLE_BYTES": words * 8,
  }
  limits = doc["limits"]
  if not isinstance(limits, dict) or limits.keys() != want.keys():
    raise CuTargetError("CAPABILITY_FIELDS", f"{name}: missing or unknown R5 limits")
  for key, value in want.items():
    if type(limits[key]) is not int or limits[key] != value:
      raise CuTargetError("CAPABILITY_MISMATCH", f"{name}:limits.{key}")


def r5_fits(
  limits: dict[str, int],
  policy_bytes: int,
  text_bytes: int,
  bindings: int,
  actions: int,
  operations: int,
  views: int,
  chains: int,
  pairs: int,
  reserved: int,
  occupied: int,
) -> bool:
  """Host capacity predicate (not authorization) for unsigned R5 dimensions."""
  if type(limits) is not dict or any(
    k not in limits or type(limits[k]) is not int or limits[k] <= 0 for k in _R5_FITS_KEYS
  ):
    return False
  vals = (policy_bytes, text_bytes, bindings, actions, operations, views, chains, pairs, reserved, occupied)
  if any(type(v) is not int or v < 0 for v in vals):
    return False
  if not (1 <= policy_bytes <= limits["POLICY_BYTES"]):
    return False
  if not (1 <= text_bytes <= limits["TEXT_BYTES"] and text_bytes % 4 == 0):
    return False
  if not (1 <= bindings <= actions <= limits["SELECTORS"]):
    return False
  if not (1 <= views <= limits["MAX_VIEWS"]):
    return False
  if not (0 <= pairs <= limits["TASK_LIMIT"]):
    return False
  if operations > limits["SELECTORS"] or chains > limits["MAX_CHAINS"]:
    return False
  if pairs == 0:
    if chains != 0 or operations != 0:
      return False
  elif chains < 1 or 3 * chains > operations or bindings + 1 + chains > actions:
    return False
  words = 9 + 3 * bindings + 14 * actions + 8 * operations + 6 * views + 19 * chains
  if words > limits["TABLE_WORDS"]:
    return False
  return reserved <= limits["TERMINAL_RECORDS"] and occupied <= limits["TERMINAL_RECORDS"] - reserved
