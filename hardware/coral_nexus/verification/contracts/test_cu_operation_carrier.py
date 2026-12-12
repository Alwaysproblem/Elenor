"""T002 r3 selector: allocation, literal Zicsr words and separation from v1."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

H = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(H / "scripts/lib"))

import cu_carriers as cu  # noqa: E402


def test_selector_extends_but_never_changes_v1() -> None:
  old = cu.manifest()
  cu.audit(old)
  report = cu.audit_operation()
  assert json.loads(json.dumps(report)) == report
  address = cu.operation_address()
  assert report["address"] == address
  legacy, occupied = cu.load_legacy(), cu.load_upstream()
  window = legacy["allocation_window"]
  used = {row["address"] for row in occupied["occupied"]}
  prefix = old["allocation"]["legacy_prefix"] + old["allocation"]["cu_carriers"]
  used.update(row["address"] for row in prefix)
  assert address == next(a for a in range(window["low"], window["high"] + 1) if a not in used)
  assert address in old["allocation"]["spare_addresses_unassigned"]
  assert cu.manifest() == old

  # In v1 the exact same row-zero word must still be the unallocated-address negative.
  literals = json.loads(cu.OPERATION_VECTORS_JSON.read_bytes())["vectors"]
  accepts = [v for v in literals if v["expect"] == "accept"]
  assert {v["src"] for v in accepts} >= {0, 31}
  first = next(v for v in accepts if v["src"] == 0)
  assert any(
    v["word"] == first["word"] and v.get("code") == "CU_ADDRESS_UNALLOCATED"
    for v in cu.load_vectors()["vectors"]
  )
  for v in literals:
    # Independent bit-string composition; no shared encoder, masks or shifts.
    bits = f"{int(v['csr'], 16):012b}{v['src']:05b}{v['funct3']:03b}{v['rd']:05b}{v['opcode']:07b}"
    assert int(bits, 2) == int(v["word"], 16)
    legal = (
      int(v["csr"], 16) == address
      and (v["opcode"], v["funct3"], v["rd"]) == (0x73, 5, 0)
      and v["src"] < v["operation_table_size"]
    )
    assert (v["expect"] == "accept") == legal


def test_allocator_cannot_skip_the_first_free_address(monkeypatch: pytest.MonkeyPatch) -> None:
  allocate = cu.csr_allocator.allocate

  def skip_one(csr_map: dict[str, Any], upstream: dict[str, Any]) -> list[dict[str, Any]]:
    rows = allocate(csr_map, upstream)
    if rows[-1]["name"] == cu.OPERATION_CSR:
      rows[-1]["address"] += 1  # still collision-free, but not first fit
    return rows

  monkeypatch.setattr(cu.csr_allocator, "allocate", skip_one)
  with pytest.raises(cu.CarrierError, match="INDEPENDENT_ALLOCATION_MISMATCH"):
    cu.operation_address()


def test_new_upstream_occupancy_cannot_silently_relocate_selector(
  monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
  upstream = cu.load_upstream()
  upstream["occupied"].append({"address": cu.operation_address(), "name": "new_occupant"})
  occupied = tmp_path / "occupied.json"
  occupied.write_text(json.dumps(upstream))
  monkeypatch.setattr(cu, "UPSTREAM", occupied)
  with pytest.raises(cu.CarrierError, match="UPSTREAM_COLLISION"):
    cu.audit_operation()


@pytest.mark.parametrize(
  ("field", "value", "code"),
  [
    ("address", 0, "ADDRESS_SUPPLIED"),
    ("access", "read", "OPERATION_DECLARATION"),
    ("form", "csrrw x0, nexus.cu.chain.select, rs1", "OPERATION_DECLARATION"),
  ],
)
def test_contract_cannot_assign_or_redefine_selector(
  field: str, value: object, code: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
  contract = yaml.safe_load(cu.OPERATION_YAML.read_bytes())
  contract["carrier"][field] = value
  mutated = tmp_path / "operation.yaml"
  mutated.write_text(yaml.safe_dump(contract))
  monkeypatch.setattr(cu, "OPERATION_YAML", mutated)
  with pytest.raises(cu.CarrierError, match=code):
    cu.operation_address()


@pytest.mark.parametrize(
  ("case", "code"),
  [
    ("move_address", "VECTOR_ALLOCATION_DRIFT"),
    ("drop_last", "OPERATION_COVERAGE"),
    ("wrong_word", "VECTOR_DECODE_MISMATCH"),
    ("overwide_word", "VECTOR_DECODE_MISMATCH"),
    ("bool_row", "VECTOR_DECODE_MISMATCH"),
    ("oversized_table", "OPERATION_CORPUS"),
    ("shorten_table", "VECTOR_CLASSIFY_MISMATCH"),
    ("allow_read", "VECTOR_CLASSIFY_MISMATCH"),
  ],
)
def test_selector_corpus_drift(
  case: str, code: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
  corpus = json.loads(cu.OPERATION_VECTORS_JSON.read_bytes())
  rows = {v["id"]: v for v in corpus["vectors"]}
  first = rows["first_row"]
  if case == "move_address":
    corpus["address"] += 1
  elif case == "drop_last":
    corpus["vectors"].remove(rows["full_table_last_row"])
  elif case == "wrong_word":
    first["word"] = f"0x{int(first['word'], 16) ^ (1 << 7):08x}"
  elif case == "overwide_word":
    first["word"] = hex(int(first["word"], 16) + 2**32)
  elif case == "bool_row":
    first["src"] = False
  elif case == "oversized_table":
    first["operation_table_size"] = 33
  elif case == "shorten_table":
    rows["full_table_last_row"]["operation_table_size"] = 31
  else:
    read = rows["csrrwi_read_leg"]
    read.update(kind="positive", expect="accept")
    del read["code"]
  mutated = tmp_path / "corpus.json"
  mutated.write_text(json.dumps(corpus))
  monkeypatch.setattr(cu, "OPERATION_VECTORS_JSON", mutated)
  with pytest.raises(cu.CarrierError, match=code):
    cu.audit_operation()


def test_leaking_selector_into_v1_is_detected(monkeypatch: pytest.MonkeyPatch) -> None:
  classify = cu.classify
  address = cu.operation_address()

  def leaked(word: int, **kwargs: Any) -> tuple[str, str | None, dict[str, int]]:
    verdict, code, fields = classify(word, **kwargs)
    if fields["csr"] == address and fields["src"] == 31:
      return "accept", None, fields
    return verdict, code, fields

  monkeypatch.setattr(cu, "classify", leaked)
  with pytest.raises(cu.CarrierError, match="V1_SELECTOR_LEAK"):
    cu.audit_operation()


def test_selector_must_not_be_declared_in_legacy_layout(
  monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
  layout = json.loads(cu.LAYOUT.read_bytes())
  layout["csr"].append({"name": cu.OPERATION_CSR, "address": cu.operation_address()})
  mutated = tmp_path / "layout.json"
  mutated.write_text(json.dumps(layout))
  monkeypatch.setattr(cu, "LAYOUT", mutated)
  with pytest.raises(cu.CarrierError, match="PREFIX_LAYOUT_DRIFT"):
    cu.audit_operation()


def test_missing_v1_carrier_forms_is_an_operation_input_error(
  monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
  contract = cu.load_contract()
  del contract["carrier_forms"]
  mutated = tmp_path / "carriers.yaml"
  mutated.write_text(yaml.safe_dump(contract))
  monkeypatch.setattr(cu, "CARRIERS_YAML", mutated)
  with pytest.raises(cu.CarrierError, match=r"OPERATION_INPUT.*carrier_forms"):
    cu.audit_operation()
