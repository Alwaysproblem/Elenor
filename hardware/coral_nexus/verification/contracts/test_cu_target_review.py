"""Review-only CU targets must not self-attest a changed resource budget or execution variant."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts/lib"))
import cu_target_review as review


@pytest.mark.parametrize(
  ("target", "field", "replacement"),
  [
    ("cu_c2_n2", "instance_count", 3),
    ("cu_c2_n2", "task_limit", 2),
    ("cu_c2_n3", "am_banks", 3),
    ("cu_c2_n3", "am_payload_bytes_per_bank", 512),
    ("cu_c2_n3", "operand_payload_bytes_per_k_step", 64),
    ("cu_c2_n3_rvv", "rvv_service", "original"),
    ("cu_c2_n1", "instance_count", True),
    ("n4_unit_only", "unit_only", False),
  ],
)
def test_recomputed_digest_is_not_a_capability_oracle(target: str, field: str, replacement: object) -> None:
  doc = review.render()
  row = doc["profiles"][target]
  row["caps"][field] = replacement
  row["review_sha256"] = review.digest(review.encoded({"name": target, "caps": row["caps"]}))
  with pytest.raises(ValueError, match=f"CAPABILITY_MISMATCH:{target}:{field}"):
    review.audit(doc)


def test_missing_variant_and_promoted_draft_are_rejected() -> None:
  doc = review.render()
  del doc["profiles"]["cu_c2_n3_rvv"]
  with pytest.raises(ValueError, match="WRONG_TARGET_SET"):
    review.audit(doc)
  doc = review.render()
  doc["kind"] = "cs1_target"
  with pytest.raises(ValueError, match="INVALID_REVIEW_HEADER"):
    review.audit(doc)


def test_logical_resource_vectors_for_legal_competition() -> None:
  family = review.render()
  review.audit(family)
  assert review.encoded(review.render()) == review.encoded(family)
  profiles = family["profiles"]
  for target, task_limit, am_banks in [
    ("cu_c2_n1", 1, 2),
    ("cu_c2_n2", 1, 4),
    ("cu_c2_n3", 2, 6),
    ("n4_unit_only", 2, 8),
  ]:
    caps = profiles[target]["caps"]
    assert (caps["task_limit"], caps["am_banks"], caps["am_payload_bytes_per_bank"]) == (
      task_limit,
      am_banks,
      1024,
    )
  assert profiles["cu_c2_n3"]["review_sha256"] != profiles["cu_c2_n3_rvv"]["review_sha256"]


@pytest.mark.parametrize(
  ("resource", "field", "old", "new"),
  [("move", "binding_generation", 41, 42), ("terminal", "logical_slot", 0, 1)],
)
def test_late_completion_cannot_settle_peer(
  resource: str, field: str, old: int, new: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  spec = yaml.safe_load(review.SPEC.read_bytes())
  fields = spec["reuse_and_backpressure"][resource]["key"]
  owner = {"task_key": (1, 0, 3, 1, 7), "tile_id": 0, "ctx_slot": 1, "ctx_generation": 3}
  common = (
    {"move_seq": 9, "frame_generation": 6}
    if resource == "move"
    else {"token_kind": "chain_done", "incarnation": 5}
  )
  first, peer = ({**owner, **common, field: value} for value in (old, new))

  def key(event: dict[str, object]) -> tuple[object, ...]:
    return tuple(event[name] for name in fields)

  # The old ACK must miss the new binding. A slot-0 completion must leave slot 1 pending.
  pending = {key(peer)}
  if resource == "terminal":
    pending.add(key(first))
    assert len(pending) == 2
  pending.discard(key(first))
  assert pending == {key(peer)}

  # Remove only the distinguishing field and re-render even the proposal digest.
  # The same ACK would now consume the peer's entry, despite a consistent digest.
  fields.remove(field)
  assert key(first) == key(peer)
  candidate = tmp_path / "proposal.yaml"
  candidate.write_text(yaml.safe_dump(spec))
  monkeypatch.setattr(review, "SPEC", candidate)
  with pytest.raises(ValueError, match=f"INCOMPLETE_COMPLETION_KEY:{resource}"):
    review.audit(review.render())
