"""Render and audit proposed CU capabilities. Not a production loader, target or seal generator."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import yaml

H = Path(__file__).resolve().parents[2]
ROOT = H.parents[1]
SPEC = ROOT / "design/coral_nexus_compute_utilization/contracts/target-capabilities-review.yaml"
REG = H / "verification/matrix/cu_prereg.yaml"
SCHEMA = "cn_cu_review_family/v1"


def encoded(obj: Any) -> bytes:
  return (json.dumps(obj, sort_keys=True, indent=2) + "\n").encode()


def digest(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


def render() -> dict[str, Any]:
  spec = yaml.safe_load(SPEC.read_bytes())
  legacy = spec["legacy"]
  old = (H / "protocol/PROTOCOL_FREEZE.json").read_bytes()
  cfg_bytes = (ROOT / legacy["config"]).read_bytes()
  if (
    digest(old) != legacy["seal_sha256"]
    or json.loads(old)["protocol_seq"] != legacy["seal_seq"]
    or digest(cfg_bytes) != legacy["config_sha256"]
  ):
    raise ValueError("STALE_BASELINE")
  g = spec["geometry"]
  m, n = g["logical_output_mn"]
  rows = {}
  c2 = yaml.safe_load(cfg_bytes)["constraints"]
  numeric = yaml.safe_load((H / "protocol/w3_numeric_profile_v1.yaml").read_text())
  for name, p in spec["profiles"].items():
    count = p["instance_count"]
    caps = {
      **p,
      "context_count": c2["context_count"],
      "tile_count": c2["tile_count"],
      "am_banks": count * g["independent_am_banks_per_instance"],
      "am_payload_bytes_per_bank": m * n * g["accumulator_bytes"],
      "operand_groups": count * g["independent_operand_groups_per_instance"],
      "operand_payload_bytes_per_k_step": (m + n) * g["mac_k_step"] * g["operand_element_bytes"],
      "instance_index_bits_min": max(1, (count - 1).bit_length()),
      "numeric_profile_id": numeric["numeric_profile_id"],
      "unit_only": name == "n4_unit_only",
    }
    rows[name] = {"caps": caps, "review_sha256": digest(encoded({"name": name, "caps": caps}))}
  return {
    "schema": SCHEMA,
    "proposal_sha256": digest(SPEC.read_bytes()),
    "legacy_seal_sha256": digest(old),
    "kind": "cu_review_only",
    "profiles": rows,
  }


def _audit_completion_keys(spec: dict[str, Any]) -> None:
  # Logical identity, not a wire layout. No injectivity proof for a compressed key is in scope.
  owner = {"task_key", "tile_id", "ctx_slot", "ctx_generation"}
  required = {
    "move": owner | {"move_seq", "frame_generation", "binding_generation"},
    "terminal": owner | {"token_kind", "logical_slot", "incarnation"},
  }
  for kind, fields in required.items():
    key = spec["reuse_and_backpressure"][kind]["key"]
    if not isinstance(key, list) or len(key) != len(fields) or set(key) != fields:
      raise ValueError(f"INCOMPLETE_COMPLETION_KEY:{kind}")


def audit(family: dict[str, Any]) -> None:
  # Independent of the supplied capabilities and of the review generator's own formulas/inputs:
  # T001 registered target identities, actual legacy kernel blocking and numeric profile are authoritative.
  if set(family) != {"schema", "proposal_sha256", "legacy_seal_sha256", "kind", "profiles"}:
    raise ValueError("INVALID_REVIEW_HEADER")
  proposal = SPEC.read_bytes()
  if (
    family.get("kind") != "cu_review_only"
    or family.get("schema") != SCHEMA
    or family.get("proposal_sha256") != digest(proposal)
    or family.get("legacy_seal_sha256") != digest((H / "protocol/PROTOCOL_FREEZE.json").read_bytes())
  ):
    raise ValueError("INVALID_REVIEW_HEADER")
  _audit_completion_keys(yaml.safe_load(proposal))
  variants = yaml.safe_load(REG.read_bytes())["variants"]
  targets = {
    variants[k]["target"]: (variants[k]["vme"], variants[k].get("rvv", "original"))
    for k in ("B", "C", "D", "pool_control")
  }
  targets["n4_unit_only"] = (4, "original")
  if set(family["profiles"]) != set(targets):
    raise ValueError("WRONG_TARGET_SET")
  scenario = yaml.safe_load((H / "verification/scenarios/w5_matmul_smoke.yaml").read_bytes())
  k = next(case for case in scenario["cases"] if case["name"] == "matmul_kblock")
  profile = yaml.safe_load((H / "protocol/w3_numeric_profile_v1.yaml").read_bytes())
  m, n = k["shapes"]["m"], k["shapes"]["n"]
  for name, (count, rvv) in targets.items():
    row = family["profiles"][name]
    caps = row["caps"]
    want = {
      "instance_count": count,
      "context_count": 2,
      "tile_count": 1,
      "task_limit": {1: 1, 2: 1, 3: 2, 4: 2}[count],
      "rvv_service": rvv,
      "am_banks": 2 * count,
      "am_payload_bytes_per_bank": m * n * profile["generator"]["derived"]["width"] // 8,
      "operand_groups": 2 * count,
      "operand_payload_bytes_per_k_step": (m + n) * k["blocking"]["k_step"] * 2,
      "instance_index_bits_min": {1: 1, 2: 1, 3: 2, 4: 2}[count],
      "numeric_profile_id": profile["numeric_profile_id"],
      "unit_only": name == "n4_unit_only",
    }
    if set(caps) != set(want):
      raise ValueError(f"CAPABILITY_FIELDS:{name}")
    for field, value in want.items():
      if type(caps[field]) is not type(value) or caps[field] != value:
        raise ValueError(f"CAPABILITY_MISMATCH:{name}:{field}")
    if row["review_sha256"] != digest(encoded({"name": name, "caps": caps})):
      raise ValueError(f"HASH_MISMATCH:{name}")


def emit(path: Path) -> None:
  family = render()
  audit(family)
  with path.open("xb") as output:
    output.write(encoded(family))
