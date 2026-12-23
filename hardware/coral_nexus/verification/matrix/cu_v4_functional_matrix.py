"""V4-25 validator for `cu_v4_functional_matrix.yaml` against immutable V4-01 `cu_v4_traceability.yaml`.

Enforces:
- Exact 54 v4 non-profile rows + 4 segregated legacy rows = 58 non-profile rows (+ 9 deferred V4-26
  profile rows == 67 total rows in V4-01 `cu_v4_traceability.yaml`).
- Strict separation between `five_examples_15_pairs` (15) and `five_examples_slot_swap_controls` (5).
- Explicit binding of every non-profile row to raw artifact path, checker ID, target/provider/build key.
- All 7 §6 bookmark families (`FOUR_MAC`, `LMD/0..3`, `EX5/TK`, `END_SCOPE`, `LAST_USE`, `CANCEL_REUSE`,
  `Y_VISIBLE`) grounded.
- R7 `.prettierignore` byte-pin protection, forbidden targets (`cu_c2_n3_rvv`, `n4_unit_only`), and
  strict legacy segregation (`segregated_legacy: true, satisfies_v4_row: false`).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

import yaml

REPO = Path(__file__).resolve().parents[4]
DEFAULT_MATRIX = Path(__file__).resolve().with_name("cu_v4_functional_matrix.yaml")
TRACEABILITY_PATH = Path(__file__).resolve().with_name("cu_v4_traceability.yaml")
SCHEMA = "cn_cu_v4_functional_matrix/v1"

V4_GROUPS: tuple[str, ...] = (
  "five_examples_15_pairs",
  "five_examples_slot_swap_controls",
  "four_mac_gate",
  "per_instance_triple_lmd",
  "continuous_cancel_reset_reuse",
  "r5_repair_rows",
  "generalization_rows",
  "same_version_at_rows",
)
ALL_GROUPS: tuple[str, ...] = (*V4_GROUPS, "legacy_regression_rows")

REQUIRED_BOOKMARKS = frozenset(
  {
    "FOUR_MAC",
    "LMD/0",
    "LMD/1",
    "LMD/2",
    "LMD/3",
    "EX5/TK",
    "END_SCOPE",
    "LAST_USE",
    "CANCEL_REUSE",
    "Y_VISIBLE",
  }
)
FORBIDDEN_TARGETS = frozenset({"cu_c2_n3_rvv", "n4_unit_only"})
FORBIDDEN_PADDING = frozenset({"PASS", "ALL_PASS", "SUMMARY_PASS", "OVERALL_PASS"})


class FunctionalMatrixError(ValueError):
  """Raised when `cu_v4_functional_matrix.yaml` violates V4-25 or V4-01 traceability invariants."""


def _req(cond: bool, msg: str) -> None:
  if not cond:
    raise FunctionalMatrixError(msg)


def _sha256(path: Path) -> str:
  return hashlib.sha256(path.read_bytes()).hexdigest()


def _extract_v4_01_row_sets(trace_doc: dict[str, Any]) -> tuple[set[str], set[str], set[str]]:
  """Return `(v4_non_profile_ids, legacy_ids, profile_ids)` from V4-01 traceability YAML."""
  mand = trace_doc["mandatory_independent_groups"]
  add = trace_doc["additional_verification_rows"]
  v4_ids: set[str] = set()
  for g in (
    "five_examples_15_pairs",
    "five_examples_slot_swap_controls",
    "four_mac_gate",
    "per_instance_triple_lmd",
    "continuous_cancel_reset_reuse",
  ):
    for row in mand[g]:
      v4_ids.add(str(row["id"]))
  for g in ("r5_repair_rows", "generalization_rows", "same_version_at_rows"):
    for row in add[g]:
      v4_ids.add(str(row["id"]))
  legacy_ids = {str(row["id"]) for row in add["legacy_regression_rows"]}
  prof = add["facts_only_profile_experiments"]
  profile_ids = (
    {str(row["id"]) for row in prof["workloads"]}
    | {str(row["id"]) for row in prof["ablations_and_controls"]}
    | {str(row["id"]) for row in prof["peak_diagnosis"]}
  )
  return v4_ids, legacy_ids, profile_ids


def validate_functional_matrix(doc: dict[str, Any], *, repo: Path = REPO) -> dict[str, Any]:
  """Validate `cu_v4_functional_matrix.yaml` against V4-01 traceability and R7 `.prettierignore`."""
  _req(isinstance(doc, dict), "functional matrix must be a mapping")
  _req(doc.get("schema") == SCHEMA, f"expected schema {SCHEMA!r}, got {doc.get('schema')!r}")
  _req(doc.get("card") == "V4-25", f"expected card V4-25, got {doc.get('card')!r}")
  _req(doc.get("scope") == "v4_25_examples_and_at_functional", "unexpected scope")
  _req(
    doc.get("review_state_cap") == "MACHINE_VERIFIED_AWAITING_DOWNSTREAM_CARDS",
    "review_state_cap must not exceed MACHINE_VERIFIED_AWAITING_DOWNSTREAM_CARDS",
  )

  # 1. Verify pinned V4-01 traceability YAML
  pin = doc.get("traceability_pin")
  if not isinstance(pin, dict):
    raise FunctionalMatrixError("missing traceability_pin")
  trace_path = repo / str(pin["path"])
  _req(trace_path.is_file(), f"missing traceability YAML: {trace_path}")
  _req(_sha256(trace_path) == pin["sha256"], "traceability_pin sha256 mismatch")
  trace_doc = yaml.safe_load(trace_path.read_bytes())
  t_v4_ids, t_legacy_ids, t_profile_ids = _extract_v4_01_row_sets(trace_doc)

  # 2. Verify R7 .prettierignore byte-pin protection
  pi_path = repo / ".prettierignore"
  _req(pi_path.is_file(), "missing .prettierignore")
  pi_lines = {ln.strip() for ln in pi_path.read_text(encoding="utf-8").splitlines() if ln.strip()}
  _req(
    "/hardware/coral_nexus/verification/matrix/cu_v4_functional_matrix.yaml" in pi_lines,
    "R7 violation: cu_v4_functional_matrix.yaml must be listed in .prettierignore",
  )

  # 3. Verify governance & deferred scope honesty
  gov = doc.get("governance")
  if not isinstance(gov, dict):
    raise FunctionalMatrixError("missing governance")
  _req(FORBIDDEN_TARGETS <= set(gov.get("forbid_targets", ())), "missing forbidden targets")
  _req(gov.get("forbid_aggregate_pass_padding") is True, "must forbid aggregate PASS padding")
  _req(gov.get("forbid_legacy_filling_v4_row") is True, "must forbid legacy filling v4 rows")
  _req(gov.get("d_variant_scope") == "suspended_original_rvv_only", "D-variant must stay suspended")
  vp = [(r["verdict"], r["exit_code"], r["priority"]) for r in gov.get("verdict_precedence", ())]
  _req(
    vp == [("input_error", 3, 1), ("FAIL", 1, 2), ("INCOMPLETE", 2, 3), ("PASS", 0, 4)],
    f"bad verdict_precedence: {vp!r}",
  )
  ra = gov.get("route_a_controls", {})
  _req(ra.get("active_in_v4_25") == ["R1", "R2", "R3", "R4", "R5", "R6", "R7"], "R1..R7 must be active")
  _req(ra.get("deferred_to_v4_26") == ["R8", "R9"], "R8..R9 must be honestly deferred to V4-26")

  deferred = gov.get("deferred_scope", {})
  deferred_prof = set(deferred.get("v4_26_profile_rows", ()))
  _req(
    deferred_prof == t_profile_ids,
    f"deferred V4-26 profile rows mismatch: missing={sorted(t_profile_ids - deferred_prof)} "
    f"extra={sorted(deferred_prof - t_profile_ids)}",
  )

  # 4. Collect and validate every row across all 9 groups (54 v4 + 4 legacy = 58)
  seen_ids: set[str] = set()
  v4_seen: set[str] = set()
  legacy_seen: set[str] = set()
  bookmarks_seen: set[str] = set()
  lmd_instances_total = 0

  for group in ALL_GROUPS:
    rows = doc.get(group)
    if not isinstance(rows, list) or len(rows) == 0:
      raise FunctionalMatrixError(f"group {group} must be a non-empty list")
    is_legacy = group == "legacy_regression_rows"
    for row in rows:
      _req(isinstance(row, dict), f"{group}: row must be mapping")
      rid = str(row.get("id", ""))
      _req(bool(rid) and rid.upper() not in FORBIDDEN_PADDING, f"bad row id {rid!r}")
      _req(rid not in seen_ids, f"duplicate row id {rid!r}")
      _req(row.get("group") == group, f"{rid}: row.group mismatch")
      for req_field in ("targets", "providers", "build_keys", "evidence_kind", "raw_relpath", "checker_id"):
        _req(req_field in row, f"{rid}: missing {req_field}")
      targets = row["targets"]
      _req(isinstance(targets, list) and len(targets) > 0, f"{rid}: empty targets")
      _req(not (FORBIDDEN_TARGETS & set(targets)), f"{rid}: forbidden target in {targets}")
      _req(
        bool(row["raw_relpath"]) and not str(row["raw_relpath"]).startswith("/"), f"{rid}: bad raw_relpath"
      )
      _req(bool(row["checker_id"]), f"{rid}: empty checker_id")
      if is_legacy:
        _req(row.get("segregated_legacy") is True, f"{rid}: legacy row must set segregated_legacy=true")
        _req(row.get("satisfies_v4_row") is False, f"{rid}: legacy row must set satisfies_v4_row=false")
        legacy_seen.add(rid)
      else:
        _req(row.get("segregated_legacy") is False, f"{rid}: v4 row must set segregated_legacy=false")
        _req(row.get("policy_schema") == "cn_cu_setup_policy/v4", f"{rid}: v4 row must use policy v4")
        if row.get("at") != "AT-08":
          _req("cs1_c2" not in targets, f"{rid}: cs1_c2 forbidden in non-AT-08 v4 row")
        else:
          _req(
            row.get("facts_only_profile_scope") == "DEFERRED_TO_V4_26", "AT-08 must defer profile to V4-26"
          )
        v4_seen.add(rid)
      if group == "per_instance_triple_lmd":
        req_insts = row.get("required_instances", [])
        _req(isinstance(req_insts, list) and len(req_insts) > 0, f"{rid}: missing required_instances")
        lmd_instances_total += len(req_insts)
      for bm in row.get("bookmark_tags", ()):
        bookmarks_seen.add(str(bm))
      seen_ids.add(rid)

  # Strict 15-vs-5 separation
  pairs_15 = doc["five_examples_15_pairs"]
  swaps_5 = doc["five_examples_slot_swap_controls"]
  _req(len(pairs_15) == 15, f"expected exact 15 formal pairs, got {len(pairs_15)}")
  _req(len(swaps_5) == 5, f"expected exact 5 slot-swap controls, got {len(swaps_5)}")
  _req(
    not ({r["id"] for r in pairs_15} & {r["id"] for r in swaps_5}), "15 pairs and 5 swaps must be disjoint"
  )

  # Exact parity with V4-01 traceability (54 v4 + 4 legacy = 58 non-profile; + 9 profile = 67)
  _req(
    v4_seen == t_v4_ids,
    f"v4 non-profile row mismatch vs V4-01: missing={sorted(t_v4_ids - v4_seen)} "
    f"extra={sorted(v4_seen - t_v4_ids)}",
  )
  _req(
    legacy_seen == t_legacy_ids,
    f"legacy row mismatch vs V4-01: missing={sorted(t_legacy_ids - legacy_seen)} "
    f"extra={sorted(legacy_seen - t_legacy_ids)}",
  )
  _req(len(v4_seen) == 54, f"expected 54 v4 non-profile rows, got {len(v4_seen)}")
  _req(len(legacy_seen) == 4, f"expected 4 segregated legacy rows, got {len(legacy_seen)}")
  _req(len(seen_ids) == 58, f"expected 58 total non-profile rows, got {len(seen_ids)}")
  _req(len(seen_ids) + len(deferred_prof) == 67, "58 non-profile + 9 profile must equal 67 V4-01 rows")
  _req(lmd_instances_total == 10, f"expected 10 physical LMD witnesses, got {lmd_instances_total}")

  missing_bm = sorted(REQUIRED_BOOKMARKS - bookmarks_seen)
  _req(not missing_bm, f"missing required §6 bookmark tags in matrix: {missing_bm}")

  return {
    "schema": "cn_cu_v4_functional_matrix_check/v1",
    "pass": True,
    "card": "V4-25",
    "counts": {
      "v4_non_profile_rows": len(v4_seen),
      "legacy_regression_rows": len(legacy_seen),
      "total_non_profile_rows": len(seen_ids),
      "deferred_profile_rows": len(deferred_prof),
      "traceability_total_rows": len(seen_ids) + len(deferred_prof),
      "five_examples_15_pairs": len(pairs_15),
      "five_examples_slot_swap_controls": len(swaps_5),
      "per_instance_lmd_witnesses": lmd_instances_total,
      "bookmarks_covered": len(bookmarks_seen),
    },
  }


def load_functional_matrix(path: Path = DEFAULT_MATRIX) -> dict[str, Any]:
  doc = yaml.safe_load(path.read_bytes())
  if not isinstance(doc, dict):
    raise FunctionalMatrixError(f"invalid YAML mapping in {path}")
  return doc


def all_matrix_rows(doc: dict[str, Any]) -> dict[str, dict[str, Any]]:
  out: dict[str, dict[str, Any]] = {}
  for group in ALL_GROUPS:
    for row in doc.get(group, ()):
      out[str(row["id"])] = dict(row)
  return out


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--matrix", type=Path, default=DEFAULT_MATRIX)
  parser.add_argument("--check", action="store_true", required=True)
  parser.add_argument("--out", type=Path, default=None)
  args = parser.parse_args(argv)
  raw = args.matrix.read_bytes()
  doc = yaml.safe_load(raw)
  summary = validate_functional_matrix(doc, repo=REPO)
  summary["matrix_path"] = args.matrix.resolve().relative_to(REPO).as_posix()
  summary["matrix_sha256"] = hashlib.sha256(raw).hexdigest()
  text = json.dumps(summary, indent=2, sort_keys=True) + "\n"
  if args.out is not None:
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(text, encoding="utf-8")
  sys.stdout.write(text)
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
