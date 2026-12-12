"""Build and audit the T002 CU action/parameter carrier manifest.

Allocator-backed: CSR addresses come only from ``protocol/csr_allocator.py`` over the legacy
12-name prefix followed by this contract's additive CU declarations; the legacy prefix must
stay identical to the legacy-only allocation AND to ``protocol/generated/cn_layout.json``
(byte-identical legacy artifacts). The audit re-derives the whole allocation with its own
first-fit walk and re-checks upstream collisions, so the allocator is never the only witness.

Known vectors are the independently encoded, checked-in binary corpus
``protocol/cu_carriers_known_vectors_v1.json``: the audit decodes every word with its own
decoder, the module encoder must reproduce each positive word bit-exactly, and the corpus
pins the allocation it was encoded for — address drift fails closed.

``operation_address`` and ``audit_operation`` opt into the v2 one-shot selector. The
original manifest, corpus and prepare-only artifacts never include this allocation.

Not a production loader, not RTL, not a compiler: the T002 carrier-contract checker only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

import yaml

H = Path(__file__).resolve().parents[2]  # hardware/coral_nexus
PROTOCOL = H / "protocol"
CARRIERS_YAML = PROTOCOL / "cu_carriers.yaml"
VECTORS_JSON = PROTOCOL / "cu_carriers_known_vectors_v1.json"
OPERATION_YAML = PROTOCOL / "cu_operation_v2.yaml"
OPERATION_VECTORS_JSON = PROTOCOL / "cu_operation_known_vectors_v2.json"
OPERATION_CSR = "nexus.cu.chain.select"
CSR_MAP = PROTOCOL / "csr_name_map.yaml"
UPSTREAM = PROTOCOL / "upstream_csr_occupied.json"
LAYOUT = PROTOCOL / "generated/cn_layout.json"
PERF_YAML = H / "verification/contracts/cu_perf_observation_contract_v1.yaml"

sys.path.insert(0, str(PROTOCOL))
import csr_allocator  # noqa: E402

RV32_MAX = 0xFFFFFFFF
PARAM_FIELDS = ("l2_offset", "frame_offset", "length", "token")
SYSTEM_OPCODE = 0x73
CSRRW_FUNCT3 = 0b001
CSRRWI_FUNCT3 = 0b101
MANIFEST_SCHEMA = "cn_cu_carrier_manifest/v1"


class CarrierError(Exception):
  """Contract violation; carries a coded reason so tests can tell classes apart."""

  def __init__(self, code: str, detail: str) -> None:
    super().__init__(f"{code}: {detail}")
    self.code = code
    self.detail = detail


def _sha(path: Path) -> str:
  return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _encoded(obj: Any) -> bytes:
  return (json.dumps(obj, sort_keys=True, indent=2) + "\n").encode()


def load_contract() -> dict[str, Any]:
  return yaml.safe_load(CARRIERS_YAML.read_bytes())


def load_vectors() -> dict[str, Any]:
  return json.loads(VECTORS_JSON.read_text())


def load_legacy() -> dict[str, Any]:
  return yaml.safe_load(CSR_MAP.read_bytes())


def load_upstream() -> dict[str, Any]:
  return json.loads(UPSTREAM.read_text())


def combined_map(
  contract: dict[str, Any] | None = None, legacy: dict[str, Any] | None = None
) -> dict[str, Any]:
  contract = contract or load_contract()
  legacy = legacy or load_legacy()
  legacy_names = [item["name"] for item in legacy["declared"]]
  cu_names = [item["name"] for item in contract["cu_declared"]]
  overlap = sorted(set(legacy_names) & set(cu_names))
  if overlap:
    raise CarrierError("CU_NAME_COLLIDES_LEGACY", f"{overlap} already declared in csr_name_map.yaml")
  return {
    "allocation_window": legacy["allocation_window"],
    "declared": list(legacy["declared"]) + list(contract["cu_declared"]),
  }


def allocate(contract: dict[str, Any] | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
  """(combined rows, legacy-only rows), both from the existing allocator."""
  contract = contract or load_contract()
  legacy = load_legacy()
  upstream = load_upstream()
  rows = csr_allocator.allocate(combined_map(contract, legacy), upstream)
  prefix_rows = csr_allocator.allocate(legacy, upstream)
  return rows, prefix_rows


def independent_first_fit(
  contract: dict[str, Any] | None = None,
  legacy: dict[str, Any] | None = None,
  upstream: dict[str, Any] | None = None,
) -> list[tuple[str, int]]:
  """Re-derive name->address with a first-fit walk of our own; no csr_allocator involved."""
  contract = contract or load_contract()
  legacy = legacy or load_legacy()
  upstream = upstream or load_upstream()
  window = legacy["allocation_window"]
  low, high = int(window["low"]), int(window["high"])
  occupied = {int(entry["address"]) for entry in upstream["occupied"]}
  free = [addr for addr in range(low, high + 1) if addr not in occupied]
  names = [item["name"] for item in legacy["declared"]] + [item["name"] for item in contract["cu_declared"]]
  if len(names) > len(free):
    raise CarrierError("CAPACITY", f"{len(names)} names need addresses but the window has {len(free)} free")
  return list(zip(names, free))


def layout_addresses(path: Path | None = None) -> dict[str, int]:
  layout = json.loads((path or LAYOUT).read_text())
  return {row["name"]: int(row["address"]) for row in layout["csr"]}


# --------------------------------------------------------------------------------------
# Instruction encoding: the module encoder. The audit decoder below is written independently
# so corpus words are checked by two separate derivations plus the checked-in literals.
# --------------------------------------------------------------------------------------


def encode(csr: int, funct3: int, src: int, rd: int = 0) -> int:
  if not 0 <= csr <= 0xFFF or not 0 <= funct3 <= 0b111 or not 0 <= src <= 31 or not 0 <= rd <= 31:
    raise CarrierError("ENCODE_OUT_OF_DOMAIN", f"csr={csr:#x} funct3={funct3} src={src} rd={rd}")
  return (csr << 20) | (src << 15) | (funct3 << 12) | (rd << 7) | SYSTEM_OPCODE


def decode(word: int) -> dict[str, int]:
  """Field extraction only; no contract knowledge. The audit's independent leg."""
  return {
    "opcode": word & 0x7F,
    "rd": (word >> 7) & 0x1F,
    "funct3": (word >> 12) & 0x7,
    "src": (word >> 15) & 0x1F,
    "csr": (word >> 20) & 0xFFF,
  }


def classify(
  word: int,
  *,
  cu_addresses: dict[int, str],
  legacy_addresses: dict[int, str],
  window: tuple[int, int],
  action_table_size: int,
  chain_table_size: int,
) -> tuple[str, str | None, dict[str, int]]:
  fields = decode(word)
  if fields["opcode"] != SYSTEM_OPCODE:
    return "reject", "CU_CARRIER_FORM", fields
  csr = fields["csr"]
  if csr in cu_addresses:
    if fields["rd"] != 0:
      return "reject", "CU_CARRIER_FORM", fields
    name = cu_addresses[csr]
    if name == "nexus.cu.action.submit":
      if fields["funct3"] != CSRRWI_FUNCT3:
        return "reject", "CU_CARRIER_FORM", fields
      if fields["src"] >= action_table_size:
        return "reject", "CU_INDEX_OUT_OF_DOMAIN", fields
      return "accept", None, fields
    if name == "nexus.cu.chain.end":
      if fields["funct3"] != CSRRWI_FUNCT3:
        return "reject", "CU_CARRIER_FORM", fields
      if fields["src"] >= chain_table_size:
        return "reject", "CU_INDEX_OUT_OF_DOMAIN", fields
      return "accept", None, fields
    if fields["funct3"] != CSRRW_FUNCT3:
      return "reject", "CU_CARRIER_FORM", fields
    return "accept", None, fields
  if window[0] <= csr <= window[1] and csr not in legacy_addresses:
    return "reject", "CU_ADDRESS_UNALLOCATED", fields
  return "reject", "CU_NOT_A_CU_CSR", fields


# --------------------------------------------------------------------------------------
# Logical accept model (contract semantics; no RTL): staging, epoch, submit.
# --------------------------------------------------------------------------------------


class CarrierModel:
  """Per-Context logical model of cu_carriers.yaml snapshot_semantics."""

  def __init__(self, epoch: int) -> None:
    self.epoch = epoch
    self.staged: dict[str, int] = {}
    self.seq = 0
    self.accepted: list[dict[str, Any]] = []

  def advance_epoch(self, epoch: int) -> None:
    self.epoch = epoch
    self.staged = {}  # cleared on epoch change: no old-epoch record can survive

  def _epoch_ok(self, epoch: int) -> bool:
    return epoch == self.epoch

  def stage(self, field: str, value: int, epoch: int) -> tuple[str, str | None]:
    if field not in PARAM_FIELDS:
      raise CarrierError("NOT_A_PARAM", field)
    if not 0 <= value <= RV32_MAX:
      return "reject", "CU_PARAM_OUT_OF_DOMAIN"  # never truncated into the register
    if not self._epoch_ok(epoch):
      return "reject", "CU_EPOCH_STALE"
    self.staged[field] = value
    return "accept", None

  def submit(
    self, index: int, entry_class: str, epoch: int, action_table_size: int
  ) -> tuple[str, str | None, dict[str, Any] | None]:
    if not self._epoch_ok(epoch):
      return "reject", "CU_EPOCH_STALE", None
    if not 0 <= index < action_table_size:
      return "reject", "CU_INDEX_OUT_OF_DOMAIN", None
    if entry_class == "dynamic" and set(self.staged) != set(PARAM_FIELDS):
      return "reject", "CU_PARAM_INCOMPLETE", None
    snapshot = {
      "index": index,
      "class": entry_class,
      "params": dict(self.staged) if entry_class == "dynamic" else None,
      "epoch": epoch,
      "seq": self.seq,
    }
    self.seq += 1
    self.accepted.append(snapshot)
    self.staged = {}  # consumed by any accepting submit (static included)
    return "accept", None, snapshot

  def chain_end(self, chain_id: int, epoch: int, chain_table_size: int) -> tuple[str, str | None]:
    if not self._epoch_ok(epoch):
      return "reject", "CU_EPOCH_STALE"
    if not 0 <= chain_id < chain_table_size:
      return "reject", "CU_INDEX_OUT_OF_DOMAIN"
    return "accept", None


def run_scenario(scenario: dict[str, Any]) -> tuple[str, str | None, dict[str, Any] | None]:
  bounds = load_vectors()["reference_bounds"]
  model = CarrierModel(scenario["start_epoch"])
  verdict, code, snapshot = "accept", None, None
  for op in scenario["ops"]:
    if op["op"] == "advance_epoch":
      model.advance_epoch(op["epoch"])
      verdict, code, snapshot = "accept", None, None
    elif op["op"] == "stage":
      verdict, code = model.stage(op["field"], op["value"], op["epoch"])
      snapshot = None
    elif op["op"] == "submit":
      verdict, code, snapshot = model.submit(
        op["index"], op["entry_class"], op["epoch"], bounds["action_table_size"]
      )
    elif op["op"] == "chain_end":
      verdict, code = model.chain_end(op["chain_id"], op["epoch"], bounds["chain_table_size"])
      snapshot = None
    else:
      raise CarrierError("UNKNOWN_OP", op["op"])
  return verdict, code, snapshot


# --------------------------------------------------------------------------------------
# Manifest and audit.
# --------------------------------------------------------------------------------------


def carrier_rows(
  contract: dict[str, Any], rows: list[dict[str, Any]], prefix_rows: list[dict[str, Any]]
) -> list[dict[str, Any]]:
  """Full ordered CU carrier rows: name, address, owner, scope, access, direction, form, epoch rule."""
  forms = contract["carrier_forms"]
  index_set = set(forms["index_csrs"]["csrs"])
  param_set = set(forms["param_csrs"]["csrs"])
  carriers = []
  for row in rows[len(prefix_rows) :]:
    name = row["name"]
    if name in index_set:
      form, reject = "csrrwi", forms["index_csrs"]["reject_code"]
    elif name in param_set:
      form, reject = "csrrw", forms["param_csrs"]["reject_code"]
    else:
      raise CarrierError("UNFORMED_CARRIER", f"{name} is in neither carrier form set")
    carriers.append(
      {
        "name": name,
        "address": row["address"],
        "address_hex": f"{row['address']:#05x}",
        "owner": row["owner"],
        "scope": row["scope"],
        "access": row["access"],
        "direction": "write_only",
        "form": form,
        "only_form": True,
        "form_reject_code": reject,
        "epoch_rule": "cu_carriers.yaml snapshot_semantics.epoch (latched, never an operand)",
        "rv32_domain": [0, RV32_MAX] if name.startswith("nexus.cu.param.") else None,
      }
    )
  return carriers


def manifest() -> dict[str, Any]:
  contract = load_contract()
  vectors = load_vectors()
  rows, prefix_rows = allocate(contract)
  prefix = {row["name"]: row["address"] for row in prefix_rows}
  if {row["name"]: row["address"] for row in rows[: len(prefix_rows)]} != prefix:
    raise CarrierError("PREFIX_MOVED", "appending CU names moved a legacy address")
  layout = layout_addresses()
  layout_prefix = {name: addr for name, addr in layout.items() if name in prefix}
  if layout_prefix != prefix:
    raise CarrierError(
      "PREFIX_LAYOUT_DRIFT", f"cn_layout.json disagrees on {sorted(set(layout_prefix) | set(prefix))}"
    )
  carriers = carrier_rows(contract, rows, prefix_rows)
  window = load_legacy()["allocation_window"]
  return {
    "schema": MANIFEST_SCHEMA,
    "generated_by": "hardware/coral_nexus/scripts/lib/cu_carriers.py",
    "inputs": {
      "cu_carriers_yaml_sha256": _sha(CARRIERS_YAML),
      "cu_carriers_known_vectors_sha256": _sha(VECTORS_JSON),
      "csr_name_map_sha256": _sha(CSR_MAP),
      "upstream_csr_occupied_sha256": _sha(UPSTREAM),
      "cn_layout_sha256": _sha(LAYOUT),
      "cu_perf_observation_contract_sha256": _sha(PERF_YAML),
    },
    "allocation": {
      "window": {"low": int(window["low"]), "high": int(window["high"]), "source": window["source"]},
      "rule": "csr_allocator.allocate over legacy prefix + cu_declared (appended)",
      "legacy_prefix": [{"name": row["name"], "address": row["address"]} for row in prefix_rows],
      "prefix_unchanged": {"vs_legacy_only_allocation": True, "vs_generated_cn_layout": True},
      "cu_carriers": carriers,
      "spare_addresses_unassigned": [
        addr
        for addr in range(int(window["low"]), int(window["high"]) + 1)
        if addr not in {row["address"] for row in rows}
      ],
    },
    "known_vectors": {
      "file": "protocol/cu_carriers_known_vectors_v1.json",
      "positives": sum(1 for v in vectors["vectors"] if v["kind"] == "positive"),
      "negatives": sum(1 for v in vectors["vectors"] if v["kind"] == "negative"),
      "scenarios": len(vectors["scenarios"]),
    },
  }


def check_collisions(alloc: dict[str, int], occupied: dict[int, str], low: int, high: int) -> None:
  """Independent collision audit: upstream collisions, duplicate addresses, window containment."""
  seen: dict[int, str] = {}
  for name, addr in alloc.items():
    if addr in occupied:
      raise CarrierError("UPSTREAM_COLLISION", f"{name}: {addr:#x} is upstream {occupied[addr]}")
    if addr in seen:
      raise CarrierError("DUPLICATE_ADDRESS", f"{name}: {addr:#x} already assigned to {seen[addr]}")
    if not low <= addr <= high:
      raise CarrierError("WINDOW_ESCAPE", f"{name}: {addr:#x} outside {low:#x}..{high:#x}")
    seen[addr] = name


def audit(manifest_doc: dict[str, Any]) -> None:
  """Independent verification: recompute from the sources, never trust the manifest."""
  contract = load_contract()
  vectors = load_vectors()
  legacy = load_legacy()
  upstream = load_upstream()
  window = legacy["allocation_window"]
  low, high = int(window["low"]), int(window["high"])

  # 1. input digests
  expected_inputs = {
    "cu_carriers_yaml_sha256": _sha(CARRIERS_YAML),
    "cu_carriers_known_vectors_sha256": _sha(VECTORS_JSON),
    "csr_name_map_sha256": _sha(CSR_MAP),
    "upstream_csr_occupied_sha256": _sha(UPSTREAM),
    "cn_layout_sha256": _sha(LAYOUT),
    "cu_perf_observation_contract_sha256": _sha(PERF_YAML),
  }
  for key, digest in expected_inputs.items():
    if manifest_doc.get("inputs", {}).get(key) != digest:
      raise CarrierError("INPUT_DIGEST_MISMATCH", key)

  # 2. independent first-fit walk vs the manifest
  independent = independent_first_fit(contract, legacy, upstream)
  manifest_alloc = {row["name"]: row["address"] for row in manifest_doc["allocation"]["legacy_prefix"]} | {
    row["name"]: row["address"] for row in manifest_doc["allocation"]["cu_carriers"]
  }
  if dict(independent) != manifest_alloc:
    raise CarrierError("INDEPENDENT_ALLOCATION_MISMATCH", "own first-fit walk disagrees with the manifest")

  # 3. the existing allocator must agree with the independent walk
  rows, prefix_rows = allocate(contract)
  allocator_alloc = {row["name"]: row["address"] for row in rows}
  if allocator_alloc != manifest_alloc:
    raise CarrierError("ALLOCATOR_MISMATCH", "csr_allocator output disagrees with the manifest")

  # 4. legacy prefix unchanged: legacy-only allocation and the generated artifact
  prefix = {row["name"]: row["address"] for row in prefix_rows}
  if [(row["name"], row["address"]) for row in rows[: len(prefix_rows)]] != [
    (row["name"], row["address"]) for row in prefix_rows
  ]:
    raise CarrierError("PREFIX_MOVED", "combined allocation shifted the legacy prefix")
  layout = layout_addresses()
  if {name: addr for name, addr in layout.items() if name in prefix} != prefix:
    raise CarrierError("PREFIX_LAYOUT_DRIFT", "cn_layout.json csr addresses differ from the legacy prefix")

  # 4b. FULL ordered carrier rows and the manifest envelope: an audit that only compared
  # name/address would stay green over an edited form/access/direction/epoch field.
  if manifest_doc.get("schema") != MANIFEST_SCHEMA or manifest_doc.get("generated_by") != (
    "hardware/coral_nexus/scripts/lib/cu_carriers.py"
  ):
    raise CarrierError("MANIFEST_HEADER_MISMATCH", "schema/generated_by")
  if manifest_doc["allocation"]["cu_carriers"] != carrier_rows(contract, rows, prefix_rows):
    raise CarrierError("CARRIER_ROW_MISMATCH", "carrier rows differ from the contract-derived rows")
  if manifest_doc["allocation"]["legacy_prefix"] != [
    {"name": row["name"], "address": row["address"]} for row in prefix_rows
  ]:
    raise CarrierError("PREFIX_ROW_MISMATCH", "legacy prefix rows differ from the allocation")
  if manifest_doc["allocation"]["window"] != {"low": low, "high": high, "source": window["source"]}:
    raise CarrierError("WINDOW_MISMATCH", "window block differs from csr_name_map.yaml")
  if manifest_doc["allocation"]["prefix_unchanged"] != {
    "vs_legacy_only_allocation": True,
    "vs_generated_cn_layout": True,
  }:
    raise CarrierError("PREFIX_FLAG_MISMATCH", "prefix_unchanged flags")
  if manifest_doc["allocation"]["spare_addresses_unassigned"] != [
    addr for addr in range(low, high + 1) if addr not in allocator_alloc.values()
  ]:
    raise CarrierError("SPARE_MISMATCH", "spare window addresses differ")
  if manifest_doc["known_vectors"] != {
    "file": "protocol/cu_carriers_known_vectors_v1.json",
    "positives": sum(1 for v in vectors["vectors"] if v["kind"] == "positive"),
    "negatives": sum(1 for v in vectors["vectors"] if v["kind"] == "negative"),
    "scenarios": len(vectors["scenarios"]),
  }:
    raise CarrierError("VECTOR_SUMMARY_MISMATCH", "known_vectors summary differs from the corpus")

  # 5. collisions, duplicates, window containment — checked against the upstream table directly
  occupied = {int(entry["address"]): str(entry["name"]) for entry in upstream["occupied"]}
  check_collisions(manifest_alloc, occupied, low, high)
  cu_names = {item["name"] for item in contract["cu_declared"]}
  legacy_names = {item["name"] for item in legacy["declared"]}
  if cu_names & legacy_names:
    raise CarrierError("CU_NAME_COLLIDES_LEGACY", str(sorted(cu_names & legacy_names)))

  # 6. carrier forms partition the CU names
  forms = contract["carrier_forms"]
  if set(forms["index_csrs"]["csrs"]) | set(forms["param_csrs"]["csrs"]) != cu_names:
    raise CarrierError("UNFORMED_CARRIER", "carrier_forms do not partition cu_declared")

  # 7. known vectors: decode independently, classify, re-encode positives, pin addresses
  bounds = vectors["reference_bounds"]
  cu_addresses = {addr: name for name, addr in manifest_alloc.items() if name in cu_names}
  legacy_addresses = {addr: name for name, addr in manifest_alloc.items() if name in legacy_names}
  pinned = {name: int(value, 16) for name, value in vectors["expected_addresses"].items()}
  if pinned != {name: manifest_alloc[name] for name in pinned}:
    raise CarrierError(
      "VECTOR_ALLOCATION_DRIFT",
      f"corpus pins {pinned} but the live allocation is "
      f"{ {name: manifest_alloc[name] for name in pinned} }",
    )
  for vector in vectors["vectors"]:
    word = int(vector["word"], 16)
    fields = decode(word)
    expect = {**vector, "csr": int(vector["csr"], 16) if isinstance(vector["csr"], str) else vector["csr"]}
    for key in ("csr", "funct3", "src", "rd"):
      if fields[key] != expect[key]:
        raise CarrierError("VECTOR_DECODE_MISMATCH", f"{vector['id']}: {key}")
    if fields["opcode"] != SYSTEM_OPCODE:
      raise CarrierError("VECTOR_DECODE_MISMATCH", f"{vector['id']}: opcode")
    verdict, code, _ = classify(
      word,
      cu_addresses=cu_addresses,
      legacy_addresses=legacy_addresses,
      window=(low, high),
      action_table_size=bounds["action_table_size"],
      chain_table_size=bounds["chain_table_size"],
    )
    if vector["kind"] == "positive":
      if verdict != "accept":
        raise CarrierError("VECTOR_NEGATIVE_LEAKED", f"{vector['id']} classified {code}")
      if encode(expect["csr"], vector["funct3"], vector["src"], vector["rd"]) != word:
        raise CarrierError("VECTOR_ENCODE_MISMATCH", vector["id"])
    elif (verdict, code) != ("reject", vector["code"]):
      raise CarrierError("VECTOR_CLASSIFY_MISMATCH", f"{vector['id']} -> {verdict}/{code}")

  # 8. scenarios: the logical accept model must match every annotated expectation
  for scenario in vectors["scenarios"]:
    verdict, code, snapshot = run_scenario(scenario)
    expect = scenario["expect"]
    if expect["verdict"] == "accept":
      if verdict != "accept" or snapshot is None:
        raise CarrierError("SCENARIO_MISMATCH", f"{scenario['id']} rejected {code}")
      if "snapshot_epoch" in expect and snapshot["epoch"] != expect["snapshot_epoch"]:
        raise CarrierError("SCENARIO_MISMATCH", f"{scenario['id']}: snapshot epoch")
      if (
        "snapshot_params_complete" in expect
        and (snapshot["params"] is not None) != expect["snapshot_params_complete"]
      ):
        raise CarrierError("SCENARIO_MISMATCH", f"{scenario['id']}: snapshot params")
    elif (verdict, code) != ("reject", expect["code"]):
      raise CarrierError("SCENARIO_MISMATCH", f"{scenario['id']} -> {verdict}/{code}")

  # 9. the W7 observation contract must exist with its versioned schema, pinned by digest
  perf = yaml.safe_load(PERF_YAML.read_bytes())
  if perf.get("schema") != "cn_cu_observation/v1":
    raise CarrierError("PERF_CONTRACT_SCHEMA", str(perf.get("schema")))
  if perf.get("stream", {}).get("schema") != "cn_cu_edges/v1":
    raise CarrierError("PERF_STREAM_SCHEMA", str(perf.get("stream", {}).get("schema")))


def _operation_allocation() -> tuple[int, dict[str, Any]]:
  """Allocate one additional CSR, never reinterpreting a v1 spare in the v1 map."""
  try:
    contract = yaml.safe_load(OPERATION_YAML.read_bytes())
    carrier = contract["carrier"]
    if (
      contract["schema"] != "cn_cu_operation/v2"
      or carrier["name"] != OPERATION_CSR
      or carrier["owner"] != "T002"
      or carrier["scope"] != "per_context"
      or carrier["access"] != "write"
      or carrier["form"] != f"csrrwi x0, {OPERATION_CSR}, uimm5"
      or carrier["vectors"] != "protocol/cu_operation_known_vectors_v2.json"
    ):
      raise CarrierError("OPERATION_DECLARATION", "expected the per-Context write-only selector")
    vectors = json.loads(OPERATION_VECTORS_JSON.read_bytes())
    if (
      vectors["schema"] != "cn_cu_operation_vectors/v2"
      or vectors["csr"] != OPERATION_CSR
      or type(vectors["address"]) is not int
    ):
      raise CarrierError("OPERATION_CORPUS", "invalid selector corpus header")

    legacy, v1, upstream = load_legacy(), load_contract(), load_upstream()
    extended = {"cu_declared": [*v1["cu_declared"], carrier]}
    rows = csr_allocator.allocate(combined_map(extended, legacy), upstream)
    low, high = csr_allocator.window_of(legacy)
    occupied = {int(entry["address"]): entry["name"] for entry in upstream["occupied"]}
    allocated = {row["name"]: row["address"] for row in rows}
    check_collisions(allocated, occupied, low, high)
    if [(row["name"], row["address"]) for row in rows] != independent_first_fit(extended, legacy, upstream):
      raise CarrierError("INDEPENDENT_ALLOCATION_MISMATCH", "selector allocation differs from first fit")

    # Check both pre-existing maps, not just the last address. A changed upstream
    # occupancy may move a pinned address even when the allocator is perfectly correct.
    prefix = csr_allocator.allocate(combined_map(v1, legacy), upstream)
    original = csr_allocator.allocate(legacy, upstream)
    if rows[:-1] != prefix or prefix[: len(original)] != original:
      raise CarrierError("PREFIX_MOVED", "selector moved a v1 or legacy row")
    if layout_addresses() != {row["name"]: row["address"] for row in original}:
      raise CarrierError("PREFIX_LAYOUT_DRIFT", "generated layout is not exactly the legacy prefix")
    expected = load_vectors()["expected_addresses"]
    if not isinstance(expected, dict) or {name: int(addr, 16) for name, addr in expected.items()} != {
      row["name"]: row["address"] for row in prefix[len(original) :]
    }:
      raise CarrierError("VECTOR_ALLOCATION_DRIFT", "v1 carrier prefix changed")
    check_collisions({OPERATION_CSR: vectors["address"]}, occupied, low, high)
    if vectors["address"] != allocated[OPERATION_CSR]:
      raise CarrierError("VECTOR_ALLOCATION_DRIFT", "selector address changed")
    return allocated[OPERATION_CSR], vectors
  except csr_allocator.CsrAllocError as exc:
    raise CarrierError(exc.code, exc.detail) from exc
  except (OSError, yaml.YAMLError, KeyError, TypeError, ValueError) as exc:
    raise CarrierError("OPERATION_INPUT", str(exc)) from exc


def operation_address() -> int:
  """Return the allocator-issued selector address for the v2 contract only."""
  return _operation_allocation()[0]


def _operation_reject(fields: dict[str, int], address: int, size: int, v1_code: str | None) -> str | None:
  if fields["opcode"] != SYSTEM_OPCODE:
    return "CU_CARRIER_FORM"
  if fields["csr"] != address:
    # A valid v1 action/parameter is still not a selector.
    return v1_code or "CU_NOT_OPERATION_CSR"
  if fields["rd"] != 0 or fields["funct3"] != CSRRWI_FUNCT3:
    return "CU_CARRIER_FORM"
  if fields["src"] >= size:
    return "CU_INDEX_OUT_OF_DOMAIN"
  return None


def audit_operation() -> dict[str, Any]:
  """Check literal application words against the v2 and unextended v1 decoders."""
  address, corpus = _operation_allocation()
  try:
    old = manifest()["allocation"]
    if address not in old["spare_addresses_unassigned"]:
      raise CarrierError("V1_SELECTOR_LEAK", "selector is not a spare in the v1 manifest")
    bounds = load_vectors()["reference_bounds"]
    cu_addresses = {r["address"]: r["name"] for r in old["cu_carriers"]}
    legacy_addresses = {r["address"]: r["name"] for r in old["legacy_prefix"]}
    window = (old["window"]["low"], old["window"]["high"])
  except (OSError, yaml.YAMLError, KeyError, TypeError, ValueError) as exc:
    raise CarrierError("OPERATION_INPUT", f"v1 manifest or bounds: {exc}") from exc
  positives = 0
  covered: set[str] = set()
  ids: set[str] = set()
  try:
    for vector in corpus["vectors"]:
      key = vector["id"]
      size = vector["operation_table_size"]
      word = int(vector["word"], 16)
      if not isinstance(key, str) or not key or key in ids or type(size) is not int or not 1 <= size <= 32:
        raise CarrierError("OPERATION_CORPUS", f"invalid id or operations length: {key!r}/{size!r}")
      ids.add(key)
      if not 0 <= word <= RV32_MAX or vector["word"] != f"0x{word:08x}":
        raise CarrierError("VECTOR_DECODE_MISMATCH", f"{key}: not an RV32 word")
      verdict, old_code, fields = classify(
        word,
        cu_addresses=cu_addresses,
        legacy_addresses=legacy_addresses,
        window=window,
        action_table_size=bounds["action_table_size"],
        chain_table_size=bounds["chain_table_size"],
      )
      if vector["csr"] != f"0x{fields['csr']:03x}" or any(
        type(vector[k]) is not int or vector[k] != fields[k] for k in ("opcode", "funct3", "src", "rd")
      ):
        raise CarrierError("VECTOR_DECODE_MISMATCH", key)
      if fields["csr"] == address and fields["opcode"] == SYSTEM_OPCODE:
        if (verdict, old_code) != ("reject", "CU_ADDRESS_UNALLOCATED"):
          raise CarrierError("V1_SELECTOR_LEAK", key)
      code = _operation_reject(fields, address, size, old_code)
      if code is None:
        positives += 1
        covered.add(f"row:{fields['src']}")
        if encode(address, CSRRWI_FUNCT3, vector["src"]) != word:
          raise CarrierError("VECTOR_ENCODE_MISMATCH", key)
        expected: tuple[str, str, str | None] = ("positive", "accept", None)
      else:
        expected = ("negative", "reject", code)
        if code == "CU_CARRIER_FORM" and fields["csr"] == address:
          if fields["opcode"] != SYSTEM_OPCODE:
            covered.add("opcode")
          elif fields["funct3"] != CSRRWI_FUNCT3:
            covered.add("form")
          elif fields["rd"] != 0:
            covered.add("read")
        else:
          covered.add(code)
      if (vector["kind"], vector["expect"], vector.get("code")) != expected:
        raise CarrierError("VECTOR_CLASSIFY_MISMATCH", f"{key}: {expected}")
  except (KeyError, TypeError, ValueError) as exc:
    raise CarrierError("OPERATION_CORPUS", str(exc)) from exc
  required = {
    "row:0",
    "row:31",
    "opcode",
    "form",
    "read",
    "CU_INDEX_OUT_OF_DOMAIN",
    "CU_ADDRESS_UNALLOCATED",
    "CU_NOT_OPERATION_CSR",
    "CU_NOT_A_CU_CSR",
  }
  if missing := required - covered:
    raise CarrierError("OPERATION_COVERAGE", str(sorted(missing)))
  return {
    "schema": "cn_cu_operation_audit/v2",
    "result": "ok",
    "csr": OPERATION_CSR,
    "address": address,
    "corpus_sha256": _sha(OPERATION_VECTORS_JSON),
    "positives": positives,
    "negatives": len(ids) - positives,
    "v1_reject": "CU_ADDRESS_UNALLOCATED",
  }


def emit(directory: Path) -> dict[str, Path]:
  manifest_doc = manifest()
  audit(manifest_doc)
  directory.mkdir(parents=True, exist_ok=True)
  outputs = {
    "carrier_manifest.json": _encoded(manifest_doc),
    "audit.json": _encoded(
      {
        "schema": "cn_cu_carrier_audit/v1",
        "result": "ok",
        "manifest_sha256": hashlib.sha256(_encoded(manifest_doc)).hexdigest(),
      }
    ),
    "known_vectors_report.json": _encoded(_vector_report()),
  }
  written = {}
  for name, blob in outputs.items():
    path = directory / name
    path.write_bytes(blob)
    written[name] = path
  return written


def _vector_report() -> dict[str, Any]:
  vectors = load_vectors()
  allocate()
  report: dict[str, Any] = {
    "schema": "cn_cu_carrier_vector_report/v1",
    "corpus_sha256": _sha(VECTORS_JSON),
    "vectors": [],
    "scenarios": [],
  }
  for vector in vectors["vectors"]:
    word = int(vector["word"], 16)
    fields = decode(word)
    report["vectors"].append(
      {
        "id": vector["id"],
        "kind": vector["kind"],
        "word": vector["word"],
        "decoded": {k: fields[k] for k in ("csr", "funct3", "src", "rd")},
        "expect": vector["expect"],
        "code": vector.get("code"),
      }
    )
  for scenario in vectors["scenarios"]:
    verdict, code, _ = run_scenario(scenario)
    report["scenarios"].append({"id": scenario["id"], "verdict": verdict, "code": code})
  return report


def main() -> None:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--emit", type=Path, help="write manifest/audit/vector report into this directory")
  args = parser.parse_args()
  manifest_doc = manifest()
  audit(manifest_doc)
  print("cu_carriers: ok")
  for row in manifest_doc["allocation"]["cu_carriers"]:
    print(f"  {row['name']:28s} {row['address_hex']}  form={row['form']}")
  if args.emit:
    for path in emit(args.emit).values():
      print(f"  wrote {path}")


if __name__ == "__main__":
  main()
