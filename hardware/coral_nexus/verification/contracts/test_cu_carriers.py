"""T002 CU carrier contract: allocator-backed manifest, binary corpus, W7 capture boundary.

Positive evidence and negative controls. Every guard tested here has a removal control that
must flip the outcome (epoch guard, param-completeness guard, overflow stop), so a passing
suite pins real behavior, not the absence of checks.
"""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest

H = Path(__file__).resolve().parents[2]  # hardware/coral_nexus
sys.path.insert(0, str(H / "scripts/lib"))
sys.path.insert(0, str(H / "protocol"))

import csr_lint  # noqa: E402
import cu_carriers as cu  # noqa: E402
import cu_perf_observation_v1 as w7  # noqa: E402


def _decode_in_test(word: int) -> dict[str, int]:
  """Independent decoder written in the test: pure shifts, no shared code with the module."""
  return {
    "csr": (word >> 20) & 0xFFF,
    "src": (word >> 15) & 0x1F,
    "funct3": (word >> 12) & 0x7,
    "rd": (word >> 7) & 0x1F,
    "opcode": word & 0x7F,
  }


def _cu_addresses() -> dict[int, str]:
  manifest = cu.manifest()
  return {row["address"]: row["name"] for row in manifest["allocation"]["cu_carriers"]}


def _bounds() -> dict[str, int]:
  return cu.load_vectors()["reference_bounds"]


# ---------------------------------------------------------------------------
# Allocation: legacy prefix byte-identical, CU additive, independently re-derived.
# ---------------------------------------------------------------------------


def test_legacy_prefix_is_unchanged_and_matches_generated_artifacts() -> None:
  rows, prefix_rows = cu.allocate()
  assert [(r["name"], r["address"]) for r in rows[: len(prefix_rows)]] == [
    (r["name"], r["address"]) for r in prefix_rows
  ]
  layout = cu.layout_addresses()
  prefix = {r["name"]: r["address"] for r in prefix_rows}
  assert {name: layout[name] for name in prefix} == prefix
  # The legacy lint over the real generated artifacts must stay clean: old inputs untouched.
  assert csr_lint.lint() == []


def test_manifest_carries_actual_allocator_addresses() -> None:
  manifest = cu.manifest()
  cu.audit(manifest)
  carriers = {row["name"]: row["address"] for row in manifest["allocation"]["cu_carriers"]}
  independent = dict(cu.independent_first_fit())
  assert carriers == {name: addr for name, addr in independent.items() if name.startswith("nexus.cu.")}
  assert sorted(carriers.values()) == [0x7D4, 0x7D5, 0x7D6, 0x7D7, 0x7D8, 0x7D9]
  assert len(carriers) == 6
  # The CU names take the window addresses after the legacy 12; spares stay unassigned.
  assert manifest["allocation"]["spare_addresses_unassigned"] == [0x7DA, 0x7DB]
  for row in manifest["allocation"]["cu_carriers"]:
    assert row["access"] == "write" and row["direction"] == "write_only" and row["only_form"] is True
    if row["name"].startswith("nexus.cu.param."):
      assert row["form"] == "csrrw" and row["rv32_domain"] == [0, 0xFFFFFFFF]
    else:
      assert row["form"] == "csrrwi" and row["rv32_domain"] is None


def test_audit_rejects_any_tampered_manifest_address() -> None:
  # The independent first-fit walk runs before the table checks, so ANY edited address —
  # toward an upstream CSR (0x300), out of the window (0x7ff) or onto a sibling — is caught
  # as an allocation mismatch first; the branch it would hit is exercised directly below.
  manifest = cu.manifest()
  for mutate in (
    lambda doc: doc["allocation"]["cu_carriers"][0].__setitem__("address", 0x300),
    lambda doc: doc["allocation"]["cu_carriers"][0].__setitem__("address", 0x7FF),
    lambda doc: doc["allocation"]["cu_carriers"][1].__setitem__(
      "address", doc["allocation"]["cu_carriers"][0]["address"]
    ),
    lambda doc: doc["allocation"]["legacy_prefix"][0].__setitem__(
      "address", doc["allocation"]["legacy_prefix"][0]["address"] + 1
    ),
  ):
    bad = copy.deepcopy(manifest)
    mutate(bad)
    with pytest.raises(cu.CarrierError, match="INDEPENDENT_ALLOCATION_MISMATCH"):
      cu.audit(bad)


def test_independent_collision_audit_rejects_injected_tables() -> None:
  manifest = cu.manifest()
  alloc = {
    row["name"]: row["address"]
    for section in ("legacy_prefix", "cu_carriers")
    for row in manifest["allocation"][section]
  }
  cu.check_collisions(alloc, {}, 0x7C8, 0x7DB)  # clean table passes
  with pytest.raises(cu.CarrierError, match="UPSTREAM_COLLISION"):
    cu.check_collisions({**alloc, "nexus.cu.action.submit": 0x300}, {0x300: "MSTATUS"}, 0x7C8, 0x7DB)
  with pytest.raises(cu.CarrierError, match="DUPLICATE_ADDRESS"):
    cu.check_collisions({"nexus.cu.action.submit": 0x7D4, "nexus.cu.chain.end": 0x7D4}, {}, 0x7C8, 0x7DB)
  with pytest.raises(cu.CarrierError, match="WINDOW_ESCAPE"):
    cu.check_collisions({**alloc, "nexus.cu.chain.end": 0x7DC}, {}, 0x7C8, 0x7DB)


@pytest.mark.parametrize(
  ("row_index", "field", "value"),
  [
    (0, "form", "csr rs"),
    (0, "access", "read"),
    (0, "direction", "read_write"),
    (1, "only_form", False),
    (2, "epoch_rule", "no epoch check"),
    (3, "rv32_domain", [0, 63]),
    (4, "owner", "T009"),
    (5, "form_reject_code", "CU_SOMETHING_ELSE"),
    (5, "address_hex", "0x7f0"),
  ],
)
def test_one_field_tamper_in_a_carrier_row_is_rejected(row_index: int, field: str, value: object) -> None:
  # audit() must check the FULL ordered carrier rows, not just name/address: flipping one
  # semantic field (form/access/direction/epoch/...) with the source digests untouched fails.
  manifest = cu.manifest()
  manifest["allocation"]["cu_carriers"][row_index][field] = value
  with pytest.raises(cu.CarrierError, match="CARRIER_ROW_MISMATCH"):
    cu.audit(manifest)


@pytest.mark.parametrize(
  ("section", "key", "value"),
  [
    ("allocation", "spare_addresses_unassigned", [0x7DA]),
    ("allocation", "prefix_unchanged", {"vs_legacy_only_allocation": True}),
    ("known_vectors", "positives", 99),
    ("__top__", "schema", "cn_cu_carrier_manifest/v2"),
  ],
)
def test_manifest_envelope_tamper_is_rejected(section: str, key: str, value: object) -> None:
  manifest = cu.manifest()
  if section == "__top__":
    manifest[key] = value
  else:
    manifest[section][key] = value
  with pytest.raises(cu.CarrierError, match="MISMATCH"):
    cu.audit(manifest)


def test_audit_detects_generated_layout_drift(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  layout = json.loads(cu.LAYOUT.read_text())
  for row in layout["csr"]:
    if row["name"] == "nexus.mctx.dispatch_snapshot":
      row["address"] += 1
  tampered = tmp_path / "cn_layout.json"
  tampered.write_text(json.dumps(layout))
  monkeypatch.setattr(cu, "LAYOUT", tampered)
  with pytest.raises(cu.CarrierError, match="PREFIX_LAYOUT_DRIFT"):
    cu.manifest()


def test_corpus_pins_the_allocation_it_was_encoded_for(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  vectors = cu.load_vectors()
  vectors["expected_addresses"]["nexus.cu.action.submit"] = "0x7f0"
  tampered = tmp_path / "vectors.json"
  tampered.write_text(json.dumps(vectors))
  monkeypatch.setattr(cu, "VECTORS_JSON", tampered)
  with pytest.raises(cu.CarrierError, match="VECTOR_ALLOCATION_DRIFT"):
    cu.audit(cu.manifest())


def test_manifest_pins_the_w7_contract_digest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  manifest = cu.manifest()  # pinned against the real contract bytes
  other = tmp_path / "cu_perf.yaml"
  other.write_text("schema: cn_cu_observation/v2\n")
  monkeypatch.setattr(cu, "PERF_YAML", other)
  with pytest.raises(cu.CarrierError, match="INPUT_DIGEST_MISMATCH"):
    cu.audit(manifest)


# ---------------------------------------------------------------------------
# Binary corpus: three-way agreement (literals, module encoder, test decoder) + negatives.
# ---------------------------------------------------------------------------


def test_corpus_words_agree_with_encoder_and_independent_decoder() -> None:
  cu_addresses = _cu_addresses()
  legacy_map = {row["name"]: row["address"] for row in cu.allocate()[1]}
  legacy_addresses = {address: name for name, address in legacy_map.items()}
  window = (0x7C8, 0x7DB)
  for vector in cu.load_vectors()["vectors"]:
    word = int(vector["word"], 16)
    fields = _decode_in_test(word)
    assert fields["opcode"] == 0x73
    assert (fields["csr"], fields["funct3"], fields["src"], fields["rd"]) == (
      int(vector["csr"], 16),
      vector["funct3"],
      vector["src"],
      vector["rd"],
    )
    verdict, code, _ = cu.classify(
      word,
      cu_addresses=cu_addresses,
      legacy_addresses=legacy_addresses,
      window=window,
      action_table_size=_bounds()["action_table_size"],
      chain_table_size=_bounds()["chain_table_size"],
    )
    if vector["kind"] == "positive":
      assert verdict == "accept"
      assert cu.encode(int(vector["csr"], 16), vector["funct3"], vector["src"], vector["rd"]) == word
    else:
      assert (verdict, code) == ("reject", vector["code"]), vector["id"]


def test_negative_words_are_the_annotated_reject_classes() -> None:
  by_id = {v["id"]: v for v in cu.load_vectors()["vectors"]}
  assert by_id["n01_rd_not_x0"]["code"] == "CU_CARRIER_FORM"
  assert by_id["n04_param_via_imm"]["code"] == "CU_CARRIER_FORM"
  assert by_id["n05_index_out_of_domain"]["code"] == "CU_INDEX_OUT_OF_DOMAIN"
  assert by_id["n07_legacy_mfe_submit"]["code"] == "CU_NOT_A_CU_CSR"
  assert by_id["n09_unallocated_free_addr"]["code"] == "CU_ADDRESS_UNALLOCATED"
  assert by_id["n10_upstream_occupied"]["word"] == "0x3000d073"  # MSTATUS @0x300


# ---------------------------------------------------------------------------
# Logical accept model: epoch, staging, no truncation — with guard-removal controls.
# ---------------------------------------------------------------------------


def test_staging_rejects_out_of_domain_without_truncation() -> None:
  model = cu.CarrierModel(epoch=6)
  assert model.stage("length", 0xFFFFFFFF, 6) == ("accept", None)
  assert model.stage("length", 0x100000000, 6) == ("reject", "CU_PARAM_OUT_OF_DOMAIN")
  assert model.stage("l2_offset", -1, 6) == ("reject", "CU_PARAM_OUT_OF_DOMAIN")


def test_epoch_guard_removal_flips_corpus_scenarios(monkeypatch: pytest.MonkeyPatch) -> None:
  # Remove only the epoch guard; the stale-epoch scenarios must stop matching their
  # annotated expectation, so the corpus check (and audit) fails loudly.
  monkeypatch.setattr(cu.CarrierModel, "_epoch_ok", lambda self, epoch: True)
  with pytest.raises(cu.CarrierError, match="SCENARIO_MISMATCH"):
    cu.audit(cu.manifest())


def test_param_completeness_guard_removal_flips_corpus_scenarios(monkeypatch: pytest.MonkeyPatch) -> None:
  original = cu.CarrierModel.submit

  def submit_without_completeness(self, index, entry_class, epoch, action_table_size):
    if not self._epoch_ok(epoch):
      return "reject", "CU_EPOCH_STALE", None
    if not 0 <= index < action_table_size:
      return "reject", "CU_INDEX_OUT_OF_DOMAIN", None
    return (
      original(self, index, entry_class, epoch, action_table_size)
      if False
      else (
        "accept",
        None,
        {"index": index, "class": entry_class, "params": dict(self.staged), "epoch": epoch, "seq": 0},
      )
    )

  monkeypatch.setattr(cu.CarrierModel, "submit", submit_without_completeness)
  with pytest.raises(cu.CarrierError, match="SCENARIO_MISMATCH"):
    cu.audit(cu.manifest())


def test_scenarios_pin_epoch_and_consumption_semantics() -> None:
  cu.audit(cu.manifest())  # every scenario matches its annotation
  verdict, code, _ = cu.run_scenario(
    next(s for s in cu.load_vectors()["scenarios"] if s["id"] == "s05_record_consumed_by_accept")
  )
  assert (verdict, code) == ("reject", "CU_PARAM_INCOMPLETE")


# ---------------------------------------------------------------------------
# W7 contract: structure, bounded capture, counters, attribution, thresholds.
# ---------------------------------------------------------------------------


def test_w7_contract_structure_matches_t012_expectations() -> None:
  contract = w7.load()
  assert contract["schema"] == "cn_cu_observation/v1"
  assert contract["stream"]["schema"] == "cn_cu_edges/v1"
  assert contract["scenario_schema"]["defined_here"] is False
  assert (
    "hardware/coral_nexus/verification/contracts/perf_gates_contract_v1.yaml"
    in contract["does_not_supersede"]
  )
  assert "cn_probe_issue/v1" in contract["leaves_unchanged"]
  stream = contract["stream"]
  assert stream["format"]["dense"].startswith("exactly one record per probe tick")
  assert stream["format"]["header"]["fields"] == ["schema", "run_identity_digest", "capture_request_digest"]
  assert contract["capture"]["negotiated_before_run"]["required_fields"] == [
    "run",
    "max_edges",
    "max_edge_records",
    "max_row_bytes",
    "max_total_bytes",
  ]
  assert stream["group_key"] == ["run", "tile", "instance", "owner", "phase_generation"]
  per_kind = stream["row_fields"]["per_kind"]
  assert per_kind["L"] == ["operand_group", "block", "valid_bytes"]
  assert per_kind["M"][0] == "logical_chain" and "valid_lanes" in per_kind["M"]
  assert per_kind["D"] == ["am_bank", "row_beat", "logical_chain"]
  counters = stream["counters"]
  assert counters["width_bits"] == 32 and counters["signedness"] == "unsigned"
  assert "NOT an upper bound" in counters["bound_justification"]
  assert "max_edges" in counters["bound_justification"]
  assert "2^32-1" in counters["at_max"] and "must not wrap" in counters["overflow"]
  assert "INCOMPLETE" in counters["overflow"]
  w7.check_contract_has_no_threshold(contract)


def test_capture_requires_bounded_request_before_run() -> None:
  session = w7.CaptureSession("run-A")
  row = {"schema": w7.STREAM_SCHEMA, "run": "run-A", "kind": "M", "edge": 1}
  with pytest.raises(w7.ObservationError, match="CU_CAPTURE_NO_REQUEST"):
    session.add_row(row)
  for bad in (
    {
      "run": "run-A",
      "max_edges": 1000,
      "max_edge_records": 0,
      "max_row_bytes": 64,
      "max_total_bytes": 4096,
    },
    {"run": "run-A", "max_edges": 0, "max_edge_records": 4, "max_row_bytes": 64, "max_total_bytes": 4096},
    {"run": "run-A", "max_row_bytes": 64, "max_total_bytes": 4096},
    {
      "run": "run-B",
      "max_edges": 1000,
      "max_edge_records": 4,
      "max_row_bytes": 64,
      "max_total_bytes": 4096,
    },
  ):
    with pytest.raises(w7.ObservationError, match=r"CU_CAPTURE_REQUEST_UNBOUNDED|CU_CAPTURE_RUN_MISMATCH"):
      session.negotiate(bad)
  accepted = session.negotiate(
    {"run": "run-A", "max_edges": 1000, "max_edge_records": 4, "max_row_bytes": 64, "max_total_bytes": 4096}
  )
  assert accepted["request_sha256"]
  with pytest.raises(w7.ObservationError, match="CU_CAPTURE_REQUEST_LATE"):
    session.negotiate(
      {
        "run": "run-A",
        "max_edges": 1000,
        "max_edge_records": 8,
        "max_row_bytes": 64,
        "max_total_bytes": 4096,
      }
    )


def test_overflow_is_fail_closed_and_incomplete() -> None:
  session = w7.CaptureSession("run-A")
  session.negotiate(
    {
      "run": "run-A",
      "max_edges": 1000,
      "max_edge_records": 3,
      "max_row_bytes": 256,
      "max_total_bytes": 4096,
    }
  )
  for edge in range(3):
    session.add_row({"schema": w7.STREAM_SCHEMA, "run": "run-A", "kind": "L", "edge": edge})
  with pytest.raises(w7.ObservationError, match="CU_CAPTURE_OVERFLOW"):
    session.add_row({"schema": w7.STREAM_SCHEMA, "run": "run-A", "kind": "L", "edge": 3})
  assert len(session.rows) == 3  # refused, not appended, not truncated
  sealed = session.seal()
  assert sealed["overflow"] is True and sealed["complete"] is False and sealed["records"] == 3
  assert w7.observation_verdict(sealed)[0] == "INCOMPLETE"
  assert w7.perf_verdict(sealed, None) == (
    "INCOMPLETE",
    "capture overflow (fail closed; retained rows are diagnostic only)",
  )


def test_negotiated_edge_cap_is_fail_closed_not_a_cycle_budget() -> None:
  # max_cycles is NOT an edge/counter bound; the negotiated max_edges is (parent ruling).
  session = w7.CaptureSession("run-A")
  session.negotiate(
    {"run": "run-A", "max_edges": 2, "max_edge_records": 100, "max_row_bytes": 256, "max_total_bytes": 4096}
  )
  session.add_row({"schema": w7.STREAM_SCHEMA, "run": "run-A", "kind": "M", "edge": 0, "valid_lanes": 8})
  session.add_row({"schema": w7.STREAM_SCHEMA, "run": "run-A", "kind": "M", "edge": 1, "valid_lanes": 8})
  with pytest.raises(w7.ObservationError, match="CU_CAPTURE_OVERFLOW"):
    session.add_row({"schema": w7.STREAM_SCHEMA, "run": "run-A", "kind": "M", "edge": 2, "valid_lanes": 8})
  sealed = session.seal()
  assert w7.observation_verdict(sealed) == (
    "INCOMPLETE",
    "capture overflow (fail closed; retained rows are diagnostic only)",
  )
  other = w7.CaptureSession("run-A")
  other.negotiate(
    {"run": "run-A", "max_edges": 4, "max_edge_records": 4, "max_row_bytes": 256, "max_total_bytes": 4096}
  )
  with pytest.raises(w7.ObservationError, match="CU_CAPTURE_BAD_EDGE"):
    other.add_row({"schema": w7.STREAM_SCHEMA, "run": "run-A", "kind": "M"})


def test_cross_run_stitching_and_seal_release_rules() -> None:
  session = w7.CaptureSession("run-A")
  session.negotiate(
    {
      "run": "run-A",
      "max_edges": 1000,
      "max_edge_records": 4,
      "max_row_bytes": 256,
      "max_total_bytes": 4096,
    }
  )
  with pytest.raises(w7.ObservationError, match="CU_CAPTURE_RUN_MISMATCH"):
    session.add_row({"schema": w7.STREAM_SCHEMA, "run": "run-B", "kind": "D", "edge": 9})
  with pytest.raises(w7.ObservationError, match="CU_CAPTURE_NOT_SEALED"):
    session.release()
  session.add_row({"schema": w7.STREAM_SCHEMA, "run": "run-A", "kind": "D", "edge": 9})
  sealed = session.seal()
  assert w7.observation_verdict(sealed) == ("facts_only", None)
  assert session.release() == sealed["records_sha256"]
  with pytest.raises(w7.ObservationError, match="CU_CAPTURE_SEALED"):
    session.add_row({"schema": w7.STREAM_SCHEMA, "run": "run-A", "kind": "D", "edge": 10})


def test_counter_at_max_is_legal_and_wrapping_is_overflow() -> None:
  counter = w7.Counter(4)
  counter.fire(15)
  assert counter.value == 15 and counter.overflow is False  # at-max accepted
  counter.fire(1)
  assert counter.value == 15 and counter.overflow is True  # 2^W-th fire, no wrap
  session = w7.CaptureSession("run-A")
  session.negotiate(
    {
      "run": "run-A",
      "max_edges": 1000,
      "max_edge_records": 4,
      "max_row_bytes": 256,
      "max_total_bytes": 4096,
    }
  )
  session.add_row({"schema": w7.STREAM_SCHEMA, "run": "run-A", "kind": "M", "edge": 1})
  session.counters["|M|"].overflow = True
  sealed = session.seal()
  assert sealed["counter_overflow"] == {"|M|": True}
  assert w7.observation_verdict(sealed) == (
    "INCOMPLETE",
    "capture overflow (fail closed; retained rows are diagnostic only)",
  )


def test_design_declarations_are_not_measured_service() -> None:
  measured = [
    {"schema": w7.STREAM_SCHEMA, "run": "r", "edge": 10, "instance": 0, "kind": "M", "valid_lanes": 8}
  ]
  w7.claim_service({"measured_rows": measured, "tap_source": "falu_issue_block"})
  for bad in (
    {"variant_keyed": True, "measured_rows": measured, "tap_source": "falu_issue_block"},
    {"design_only": True, "measured_rows": measured, "tap_source": "dispatch_accept"},
    {"measured_rows": [], "tap_source": "dispatch_accept"},
    {"measured_rows": measured, "tap_source": "retire_trace"},
  ):
    with pytest.raises(w7.ObservationError, match="CU_DESIGN_AS_MEASURED"):
      w7.claim_service(bad)


def test_perf_stays_facts_only_until_a_threshold_is_registered() -> None:
  session = w7.CaptureSession("run-A")
  session.negotiate(
    {
      "run": "run-A",
      "max_edges": 1000,
      "max_edge_records": 4,
      "max_row_bytes": 256,
      "max_total_bytes": 4096,
    }
  )
  session.add_row({"schema": w7.STREAM_SCHEMA, "run": "run-A", "kind": "M", "edge": 1})
  sealed = session.seal()
  assert w7.perf_verdict(sealed, None) == ("facts_only", "CU_NO_REGISTERED_THRESHOLD")
  assert w7.perf_verdict(
    sealed, {"pre_registered_threshold": 1.25, "threshold_source": "T013 registered before measurement"}
  ) == ("measured", None)
  with pytest.raises(w7.ObservationError, match="CU_ZERO_PLACEHOLDER"):
    w7.perf_verdict(sealed, {"pre_registered_threshold": 0, "threshold_source": "placeholder"})
  with pytest.raises(w7.ObservationError, match="CU_THRESHOLD_NO_REASON"):
    w7.perf_verdict(sealed, {"pre_registered_threshold": 1.25, "threshold_source": ""})


def test_w7_contract_cannot_be_amended_with_a_threshold(monkeypatch: pytest.MonkeyPatch) -> None:
  contract = w7.load()
  contract["threshold_policy"]["value"] = 1.5
  with pytest.raises(w7.ObservationError, match="CU_THRESHOLD_INVENTED"):
    w7.check_contract_has_no_threshold(contract)
