"""R06/P1 strict refusal evidence tests (AT-02a, AT-04, AT-01, P1-02).

Tests real production functions (`_check_refusal_evidence`, `_check_at04_raw`, `_check_at02a_raw`,
`_replay_w1_refusal`, `_verify_live_rtl_refusal_artifact`, `_check_zero_side_effects_strict`)
against:
- Newly collected AT-04 + paired `selector=0/1` and uninjected `hold_write` baseline raw controls
  (`out/coral_nexus/V4-fix/r06_p1_attempt_001`).
- Read-only `out/coral_nexus/n4-examples/attempt-v4-25-r3` AT-02a / AT-01 / P1-02 positive bundles
  and old AT-04 `INCOMPLETE` classification when newly required raw artifacts are absent.
- Every R06 negative mutation from `review/V4_01_25_acceptance_review.md` & `refusal_contract.json`
  plus independent oracle, visible-before-submit ordering, direction layer separation, and Plan §9.3
  compound verdict precedence.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import shutil
from pathlib import Path
from typing import Any

import pytest

from hardware.coral_nexus.verification.checkers.cu_v4_examples_verifier import (
  VerifierError,
  _check_at02a_raw,
  _check_at04_raw,
  _check_refusal_evidence,
  _replay_w1_refusal,
  _verify_live_rtl_refusal_artifact,
)
from hardware.coral_nexus.verification.checkers.cu_v4_r07_r08_check import (
  HISTORICAL_PUBLISHED_R3_WITNESS_SHA256,
  attach_historical_regrade_marker,
)
from pipeline_validator.cosim.run import REPO_ROOT

R3_ROOT = REPO_ROOT / "out/coral_nexus/n4-examples/attempt-v4-25-r3"
NEW_AT04_ROOT = REPO_ROOT / "out/coral_nexus/V4-fix/r06_p1_attempt_001"
_HIST_R3_ARCH: dict[str, Any] = {}
attach_historical_regrade_marker(_HIST_R3_ARCH, HISTORICAL_PUBLISHED_R3_WITNESS_SHA256)

_AT02A_ROW = {
  "id": "at02a_v4_quota_and_deadlock_controls",
  "raw_relpath": "architecture/at02a_v4_quota_and_deadlock_controls",
}
_AT04_ROW = {
  "id": "at04_v4_entry_and_move_ownership",
  "raw_relpath": "architecture/at04_v4_entry_and_move_ownership",
}
_P102_ROW = {
  "id": "repair_p1_02_general_value_dag_and_widen",
  "raw_relpath": "architecture/repair_p1_02_general_value_dag_and_widen",
}
_AT01_REF_ROW = {
  "id": "at01_n2_refusal",
  "raw_relpath": "architecture/at01_v4_single_ctx_multi_vme/refusals",
}


def _sha256_bytes(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


def _load_json(path: Path) -> dict[str, Any]:
  return json.loads(path.read_text(encoding="utf-8"))


def _save_json(path: Path, obj: Any) -> None:
  path.write_text(json.dumps(obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _stage_at02a(tmp_path: Path, name: str = "at02a") -> Path:
  root = tmp_path / name
  shutil.copytree(R3_ROOT / "configs", root / "configs")
  shutil.copytree(
    R3_ROOT / "architecture/at02a_v4_quota_and_deadlock_controls",
    root / "architecture/at02a_v4_quota_and_deadlock_controls",
  )
  return root


def _stage_at04(tmp_path: Path, name: str = "at04", *, include_v4_entry: bool = False) -> Path:
  root = tmp_path / name
  shutil.copytree(NEW_AT04_ROOT / "configs", root / "configs")
  shutil.copytree(
    NEW_AT04_ROOT / "architecture/at04_v4_entry_and_move_ownership",
    root / "architecture/at04_v4_entry_and_move_ownership",
  )
  if include_v4_entry:
    for n in (1, 2, 3, 4):
      src_n = R3_ROOT / f"architecture/at01_v4_single_ctx_multi_vme/n{n}/passive"
      dst_n = root / f"architecture/at01_v4_single_ctx_multi_vme/n{n}/passive"
      (dst_n / "probe").mkdir(parents=True, exist_ok=True)
      shutil.copy2(src_n / "window.json", dst_n / "window.json")
      shutil.copy2(src_n / "probe/v4_entry.jsonl", dst_n / "probe/v4_entry.jsonl")
  return root


def test_collect_v4_refusals_is_pytest_free() -> None:
  """Incremental collector must remain pytest-free for locked coral-nexus-builder:c002 offline runs."""
  src = (REPO_ROOT / "hardware/coral_nexus/verification/unit/cu/collect_v4_refusals.py").read_text(
    encoding="utf-8"
  )
  tree = ast.parse(src)
  imported: set[str] = set()
  for node in ast.walk(tree):
    if isinstance(node, ast.Import):
      imported.update(alias.name for alias in node.names)
    elif isinstance(node, ast.ImportFrom) and node.module:
      imported.add(node.module)
  assert not any(m == "pytest" or m.startswith("pipeline_validator.tests") for m in imported)


@pytest.mark.skipif(not NEW_AT04_ROOT.is_dir(), reason="R06 incremental AT-04 capture not present")
def test_r06_positive_new_at04_and_r3_at02a_pass(tmp_path: Path) -> None:
  """Production positive checks: new AT-04 (+ raw controls) and r3 AT-02a / AT-01 / P1-02 PASS."""
  res_at04 = _check_refusal_evidence(NEW_AT04_ROOT, _AT04_ROW, {}, {}, {}, set())
  assert res_at04["verdict"] == "PASS"
  assert res_at04["refusal_count"] == 8
  refs = res_at04["refusals"]
  assert refs["bad_move_direction_zero_transfer"]["layer"] == "package_contract"
  assert refs["bad_move_direction_zero_transfer"]["enforcement_scope"] == "package_policy_contract"
  assert refs["runtime_write_readonly_zero_transfer"]["layer"] == "live_rtl_runtime_fault"
  assert refs["runtime_write_readonly_zero_transfer"]["enforcement_scope"] == "rtl_runtime_mover_gate"
  assert refs["runtime_binding_select_oob_zero_transfer"]["live_rtl_summary"]["valid_controls_verified"]
  hold_sum = refs["runtime_hold_write_stall_release_single_submit"]["live_rtl_summary"]
  assert hold_sum["base_out_edge"] > 100
  assert hold_sum["held_out_edge"] - hold_sum["base_out_edge"] >= 30
  assert hold_sum["store_visible_shift_edges"] >= 30

  # Full _check_at04_raw: passing `{}` outside historical r3 fails closed (E3), while historical r3 passes!
  staged = _stage_at04(tmp_path, "at04_full", include_v4_entry=True)
  with pytest.raises(VerifierError, match="strict registration required for AT-04") as exc_e3:
    _check_at04_raw(staged, _AT04_ROW, {}, {}, {}, set())
  assert exc_e3.value.exit_code == 3
  full_at04 = _check_at04_raw(staged, _AT04_ROW, _HIST_R3_ARCH, {}, {}, set())
  assert full_at04["verdict"] == "PASS"
  assert set(full_at04["positive_uce_before_move_n1_to_n4"].keys()) == {
    "cu_c2_n1",
    "cu_c2_n2",
    "cu_c2_n3",
    "cu_c2_n4",
  }

  # Unregistered `{}` on AT-02a / P1-02 fails closed (BLOCKER-3); certified historical r3 passes R06!
  for row_unreg in (_AT02A_ROW, _P102_ROW):
    with pytest.raises(VerifierError, match="strict registration required") as exc_ru:
      _check_refusal_evidence(R3_ROOT, row_unreg, {}, {}, {}, set())
    assert exc_ru.value.exit_code == 3
  assert _check_refusal_evidence(R3_ROOT, _AT02A_ROW, _HIST_R3_ARCH, {}, {}, set())["verdict"] == "PASS"
  assert _check_at02a_raw(R3_ROOT, _AT02A_ROW, _HIST_R3_ARCH, {}, {}, set())["verdict"] == "PASS"
  assert _check_refusal_evidence(R3_ROOT, _P102_ROW, _HIST_R3_ARCH, {}, {}, set())["verdict"] == "PASS"
  assert _check_refusal_evidence(R3_ROOT, _AT01_REF_ROW, _HIST_R3_ARCH, {}, {}, set())["verdict"] == "PASS"


@pytest.mark.skipif(not NEW_AT04_ROOT.is_dir(), reason="R06 incremental AT-04 capture not present")
def test_r06_old_sample_missing_new_raw_artifacts_is_incomplete(tmp_path: Path) -> None:
  """Old r3 samples or bundles missing newly required raw controls/baseline MUST return INCOMPLETE."""
  r3_at04 = R3_ROOT / "architecture/at04_v4_entry_and_move_ownership"
  for fname, kind in (
    ("runtime_binding_select_oob_zero_transfer.json", "binding_select_oob"),
    ("runtime_hold_write_stall_release_single_submit.json", "hold_write_stall_release"),
  ):
    w = _load_json(r3_at04 / fname)
    with pytest.raises(VerifierError) as exc:
      _verify_live_rtl_refusal_artifact(r3_at04, w, kind, f"r3/{kind}", {})
    assert exc.value.verdict == "INCOMPLETE"
    assert exc.value.exit_code == 2

  # Removing any newly required raw artifact from a valid AT-04 copy returns INCOMPLETE (exit 2)
  for case_name, mutator in (
    ("drop_sel0_dir", lambda d: shutil.rmtree(d / "live_rtl/binding_select_ctrl_sel0")),
    ("drop_sel1_y", lambda d: (d / "live_rtl/binding_select_ctrl_sel1/output_Y.bin").unlink()),
    ("drop_oob_inputs", lambda d: shutil.rmtree(d / "live_rtl/binding_select_oob/inputs")),
    ("drop_hold_baseline_dir", lambda d: shutil.rmtree(d / "live_rtl/hold_write_baseline")),
    (
      "drop_hold_baseline_meta",
      lambda d: _save_json(
        d / "runtime_hold_write_stall_release_single_submit.json",
        {
          **_load_json(d / "runtime_hold_write_stall_release_single_submit.json"),
          "live_observed": {
            k: v
            for k, v in _load_json(d / "runtime_hold_write_stall_release_single_submit.json")[
              "live_observed"
            ].items()
            if k != "baseline_control"
          },
        },
      ),
    ),
    (
      "drop_enforcement_scope",
      lambda d: _save_json(
        d / "runtime_bad_token_zero_transfer.json",
        {
          k: v
          for k, v in _load_json(d / "runtime_bad_token_zero_transfer.json").items()
          if k != "enforcement_scope"
        },
      ),
    ),
  ):
    root = _stage_at04(tmp_path, case_name)
    mutator(root / "architecture/at04_v4_entry_and_move_ownership")
    with pytest.raises(VerifierError) as exc:
      _check_refusal_evidence(root, _AT04_ROW, {}, {}, {}, set())
    assert exc.value.verdict == "INCOMPLETE", f"{case_name} expected INCOMPLETE, got {exc.value.verdict}"
    assert exc.value.exit_code == 2

  # Unmodified old r3 AT-04 MUST NOT pass: compound precedence yields FAIL (conflated layer) + INCOMPLETE
  with pytest.raises(VerifierError) as exc_r3:
    _check_refusal_evidence(R3_ROOT, _AT04_ROW, {}, {}, {}, set())
  assert exc_r3.value.verdict == "FAIL"
  assert "package_and_mover_gate" in str(exc_r3.value)
  assert "INCOMPLETE" in str(exc_r3.value)


def test_r06_at02a_negative_mutations_all_fail(tmp_path: Path) -> None:
  """All R06 AT-02a quota, config/N substitution, hold weakening, and side-effect mutations FAIL."""
  # 1. replace_n2_over_quota_with_n4 (N4 + 3 pairs substituting for N2 + 2 pairs)
  r1 = _stage_at02a(tmp_path, "replace_n2_with_n4")
  p1 = r1 / "architecture/at02a_v4_quota_and_deadlock_controls/over_quota_grant.json"
  w1 = _load_json(p1)
  w1["config_relpath"] = "configs/cu_c2_n4.yaml"
  w1["requested_pairs"] = 3
  w1["expected_limit"] = 2
  _save_json(p1, w1)
  with pytest.raises(VerifierError) as e1:
    _check_refusal_evidence(r1, _AT02A_ROW, _HIST_R3_ARCH, {}, {}, set())
  assert e1.value.verdict == "FAIL"
  # Also fails when calling _replay_w1_refusal directly
  with pytest.raises(VerifierError) as e1_direct:
    _replay_w1_refusal(r1, w1, "at02a/over_quota_grant")
  assert e1_direct.value.verdict == "FAIL"

  # 2. valid_one_pair (pairs=1 on N2)
  r2 = _stage_at02a(tmp_path, "valid_one_pair")
  p2 = r2 / "architecture/at02a_v4_quota_and_deadlock_controls/over_quota_grant.json"
  w2 = _load_json(p2)
  w2["requested_pairs"] = 1
  _save_json(p2, w2)
  with pytest.raises(VerifierError) as e2:
    _check_refusal_evidence(r2, _AT02A_ROW, _HIST_R3_ARCH, {}, {}, set())
  assert e2.value.verdict == "FAIL"

  # 3. remove_effects (shrink zero_illegal_side_effects to bare {"verified": true})
  r3 = _stage_at02a(tmp_path, "remove_effects")
  p3 = r3 / "architecture/at02a_v4_quota_and_deadlock_controls/over_quota_grant.json"
  w3 = _load_json(p3)
  w3["zero_illegal_side_effects"] = {"verified": True}
  _save_json(p3, w3)
  with pytest.raises(VerifierError) as e3:
    _check_refusal_evidence(r3, _AT02A_ROW, _HIST_R3_ARCH, {}, {}, set())
  assert e3.value.verdict == "FAIL"

  # 4. missing_credits (delete w1_credits_leaked)
  r4 = _stage_at02a(tmp_path, "missing_credits")
  p4 = r4 / "architecture/at02a_v4_quota_and_deadlock_controls/hold_one_wait_two.json"
  w4 = _load_json(p4)
  w4["zero_illegal_side_effects"].pop("w1_credits_leaked")
  _save_json(p4, w4)
  with pytest.raises(VerifierError) as e4:
    _check_refusal_evidence(r4, _AT02A_ROW, _HIST_R3_ARCH, {}, {}, set())
  assert e4.value.verdict == "FAIL"
  assert "w1_credits_leaked" in str(e4.value)

  # 5. wait_for_future_release hold_cycles weakened (0 or missing) or N4 config swap
  for tag, mut in (
    ("hold_zero", lambda d: d.__setitem__("hold_cycles", 0)),
    ("hold_missing", lambda d: d.pop("hold_cycles")),
    ("hold_n4_cfg", lambda d: d.__setitem__("config_relpath", "configs/cu_c2_n4.yaml")),
  ):
    rt = _stage_at02a(tmp_path, tag)
    pt = rt / "architecture/at02a_v4_quota_and_deadlock_controls/wait_for_future_release.json"
    wt = _load_json(pt)
    mut(wt)
    _save_json(pt, wt)
    with pytest.raises(VerifierError) as et:
      _check_refusal_evidence(rt, _AT02A_ROW, _HIST_R3_ARCH, {}, {}, set())
    assert et.value.verdict == "FAIL", f"{tag} expected FAIL"

  # 6. arch_spec cannot weaken built-in REQUIRED_REFUSAL_CONTRACTS
  r6 = _stage_at02a(tmp_path, "arch_spec_override_blocked")
  p6 = r6 / "architecture/at02a_v4_quota_and_deadlock_controls/over_quota_grant.json"
  w6 = _load_json(p6)
  w6["config_relpath"] = "configs/cu_c2_n4.yaml"
  w6["requested_pairs"] = 3
  w6["expected_limit"] = 2
  _save_json(p6, w6)
  weak_arch_spec = {
    **_HIST_R3_ARCH,
    "refusal_contracts": {
      "at02a_v4_quota_and_deadlock_controls": {
        "over_quota_grant": {
          "layer": "w1_admission",
          "category": "QUOTA_EXCEEDED",
          "reason_code": "CU_TASK_LIMIT",
        }
      }
    },
  }
  with pytest.raises(VerifierError) as e6:
    _check_refusal_evidence(r6, _AT02A_ROW, weak_arch_spec, {}, {}, set())
  assert e6.value.verdict == "FAIL"


@pytest.mark.skipif(not NEW_AT04_ROOT.is_dir(), reason="R06 incremental AT-04 capture not present")
def test_r06_at04_negative_mutations_all_fail(tmp_path: Path) -> None:
  """All R06 AT-04 negative mutations from refusal_contract.json + oracle/ordering/layer checks FAIL."""
  # 1. rc=4 on missing_trusted_table_zero_entry (top-level and per-target)
  r_rc = _stage_at04(tmp_path, "rc4")
  p_rc = r_rc / "architecture/at04_v4_entry_and_move_ownership/missing_trusted_table_zero_entry.json"
  w_rc = _load_json(p_rc)
  w_rc["live_observed"]["bp_cu_exec_drive_v1_rc"] = 4
  _save_json(p_rc, w_rc)
  with pytest.raises(VerifierError) as e_rc:
    _check_refusal_evidence(r_rc, _AT04_ROW, {}, {}, {}, set())
  assert e_rc.value.verdict == "FAIL"

  # 2. target_n1_instead_of_N4 on live RTL AND on C-ABI top-level target
  for tag, fname in (
    ("target_n1_bsel", "runtime_binding_select_oob_zero_transfer.json"),
    ("target_n1_cabi", "missing_trusted_table_zero_entry.json"),
  ):
    rt = _stage_at04(tmp_path, tag)
    pt = rt / "architecture/at04_v4_entry_and_move_ownership" / fname
    wt = _load_json(pt)
    wt["live_observed"]["target"] = "cu_c2_n1"
    _save_json(pt, wt)
    with pytest.raises(VerifierError) as et:
      _check_refusal_evidence(rt, _AT04_ROW, {}, {}, {}, set())
    assert et.value.verdict == "FAIL"

  # 3. remove_effects & illegal_writes=1 on AT-04
  for tag, fname, zse_val in (
    ("at04_bare_zse", "runtime_bad_token_zero_transfer.json", {"verified": True}),
    (
      "at04_illegal_writes",
      "runtime_binding_select_oob_zero_transfer.json",
      {
        "verified": True,
        "illegal_write_count": 1,
        "unauthorized_move_submits": 0,
        "hbm_sentinel_intact": True,
        "slot_state_untouched": True,
      },
    ),
    (
      "at04_missing_sentinel_flag",
      "runtime_write_readonly_zero_transfer.json",
      {
        "verified": True,
        "illegal_write_count": 0,
        "unauthorized_move_submits": 0,
        "slot_state_untouched": True,
      },
    ),
  ):
    rt = _stage_at04(tmp_path, tag)
    pt = rt / "architecture/at04_v4_entry_and_move_ownership" / fname
    wt = _load_json(pt)
    wt["zero_illegal_side_effects"] = zse_val
    _save_json(pt, wt)
    with pytest.raises(VerifierError) as et:
      _check_refusal_evidence(rt, _AT04_ROW, {}, {}, {}, set())
    assert et.value.verdict == "FAIL"

  # 4. Direction package-layer vs RTL-runtime conflation MUST fail
  for tag, fname, field, bad_val in (
    ("dir_conflated_layer", "bad_move_direction_zero_transfer.json", "layer", "package_and_mover_gate"),
    ("dir_claim_rtl_layer", "bad_move_direction_zero_transfer.json", "layer", "live_rtl_runtime_fault"),
    (
      "dir_wrong_scope",
      "bad_move_direction_zero_transfer.json",
      "enforcement_scope",
      "rtl_runtime_mover_gate",
    ),
    (
      "rtl_wrong_scope",
      "runtime_write_readonly_zero_transfer.json",
      "enforcement_scope",
      "package_policy_contract",
    ),
  ):
    rt = _stage_at04(tmp_path, tag)
    pt = rt / "architecture/at04_v4_entry_and_move_ownership" / fname
    wt = _load_json(pt)
    wt[field] = bad_val
    _save_json(pt, wt)
    with pytest.raises(VerifierError) as et:
      _check_refusal_evidence(rt, _AT04_ROW, {}, {}, {}, set())
    assert et.value.verdict == "FAIL", f"{tag} expected FAIL"

  # 5. invalid_control_digests: arbitrary distinct digests AND arbitrary distinct Y bytes fail oracle!
  r_dig = _stage_at04(tmp_path, "invalid_control_digests")
  p_dig = (
    r_dig / "architecture/at04_v4_entry_and_move_ownership/runtime_binding_select_oob_zero_transfer.json"
  )
  w_dig = _load_json(p_dig)
  w_dig["live_observed"]["valid_controls"]["sel0"]["output_sha256"] = "1" * 64
  w_dig["live_observed"]["valid_controls"]["sel1"]["output_sha256"] = "2" * 64
  _save_json(p_dig, w_dig)
  with pytest.raises(VerifierError) as e_dig:
    _check_refusal_evidence(r_dig, _AT04_ROW, {}, {}, {}, set())
  assert e_dig.value.verdict == "FAIL"

  r_arb = _stage_at04(tmp_path, "arbitrary_resigned_control_y")
  d_arb = r_arb / "architecture/at04_v4_entry_and_move_ownership"
  fake_y0 = bytes([0x11]) * 32
  fake_y1 = bytes([0x22]) * 32
  (d_arb / "live_rtl/binding_select_ctrl_sel0/output_Y.bin").write_bytes(fake_y0)
  (d_arb / "live_rtl/binding_select_ctrl_sel1/output_Y.bin").write_bytes(fake_y1)
  w_arb = _load_json(d_arb / "runtime_binding_select_oob_zero_transfer.json")
  w_arb["live_observed"]["valid_controls"]["sel0"]["output_sha256"] = _sha256_bytes(fake_y0)
  w_arb["live_observed"]["valid_controls"]["sel1"]["output_sha256"] = _sha256_bytes(fake_y1)
  _save_json(d_arb / "runtime_binding_select_oob_zero_transfer.json", w_arb)
  with pytest.raises(VerifierError) as e_arb:
    _check_refusal_evidence(r_arb, _AT04_ROW, {}, {}, {}, set())
  assert e_arb.value.verdict == "FAIL"
  assert "oracle" in str(e_arb.value)

  # 6. base_edge_1: tampering base_outbound_submit_edge=1 MUST fail against raw baseline stream!
  r_be = _stage_at04(tmp_path, "base_edge_1")
  p_be = (
    r_be
    / "architecture/at04_v4_entry_and_move_ownership/runtime_hold_write_stall_release_single_submit.json"
  )
  w_be = _load_json(p_be)
  w_be["live_observed"]["base_outbound_submit_edge"] = 1
  _save_json(p_be, w_be)
  with pytest.raises(VerifierError) as e_be:
    _check_refusal_evidence(r_be, _AT04_ROW, {}, {}, {}, set())
  assert e_be.value.verdict == "FAIL"
  assert "recomputed raw baseline outbound submit edge" in str(e_be.value)

  # 7. Reversed visible/submit order in held mfe_w6.jsonl MUST fail!
  r_ord = _stage_at04(tmp_path, "reversed_visible_submit_order")
  d_ord = r_ord / "architecture/at04_v4_entry_and_move_ownership"
  mfe_p = d_ord / "live_rtl/hold_write_stall_release/probe/mfe_w6.jsonl"
  lines = mfe_p.read_text(encoding="utf-8").splitlines()
  patched_lines: list[str] = []
  for idx, ln in enumerate(lines):
    obj = json.loads(ln)
    if (
      0 < idx < len(lines) - 1 and obj.get("event_kind") == "submit" and obj.get("direction") == "outbound"
    ):
      obj["edge"] = 808  # earlier than store_visible(810) and vec_rsp(812)!
    patched_lines.append(json.dumps(obj, separators=(",", ":")))
  mfe_p.write_text("\n".join(patched_lines) + "\n", encoding="utf-8")
  with pytest.raises(VerifierError) as e_ord:
    _check_refusal_evidence(r_ord, _AT04_ROW, {}, {}, {}, set())
  assert e_ord.value.verdict == "FAIL"
  assert "visible-before-submit" in str(e_ord.value)

  # 8. Hardlink alias between sel0 and sel1 output_Y.bin MUST fail with input_error (exit 3)
  r_lnk = _stage_at04(tmp_path, "hardlink_alias")
  d_lnk = r_lnk / "architecture/at04_v4_entry_and_move_ownership"
  p_y0 = d_lnk / "live_rtl/binding_select_ctrl_sel0/output_Y.bin"
  p_y1 = d_lnk / "live_rtl/binding_select_ctrl_sel1/output_Y.bin"
  p_y1.unlink()
  os.link(p_y0, p_y1)
  with pytest.raises(VerifierError) as e_lnk:
    _check_refusal_evidence(r_lnk, _AT04_ROW, {}, {}, {}, set())
  assert e_lnk.value.verdict == "input_error"
  assert e_lnk.value.exit_code == 3

  # 9. Compound precedence: INCOMPLETE (missing sel0 dir) + FAIL (rc=4) => FAIL (exit 1) wins!
  r_cmp = _stage_at04(tmp_path, "compound_fail_over_incomplete")
  d_cmp = r_cmp / "architecture/at04_v4_entry_and_move_ownership"
  shutil.rmtree(d_cmp / "live_rtl/binding_select_ctrl_sel0")
  w_cmp = _load_json(d_cmp / "missing_trusted_table_zero_entry.json")
  w_cmp["live_observed"]["bp_cu_exec_drive_v1_rc"] = 4
  _save_json(d_cmp / "missing_trusted_table_zero_entry.json", w_cmp)
  with pytest.raises(VerifierError) as e_cmp:
    _check_refusal_evidence(r_cmp, _AT04_ROW, {}, {}, {}, set())
  assert e_cmp.value.verdict == "FAIL"
  assert e_cmp.value.exit_code == 1

  # 10. Swapping sel0 and sel1 control directories (with matching digests) MUST fail!
  r_swp = _stage_at04(tmp_path, "swap_sel0_sel1")
  d_swp = r_swp / "architecture/at04_v4_entry_and_move_ownership"
  w_swp = _load_json(d_swp / "runtime_binding_select_oob_zero_transfer.json")
  vc = w_swp["live_observed"]["valid_controls"]
  vc["sel0"], vc["sel1"] = ({**vc["sel1"], "selector": 0}, {**vc["sel0"], "selector": 1})
  _save_json(d_swp / "runtime_binding_select_oob_zero_transfer.json", w_swp)
  with pytest.raises(VerifierError) as e_swp:
    _check_refusal_evidence(r_swp, _AT04_ROW, {}, {}, {}, set())
  assert e_swp.value.verdict == "FAIL"

  # 11. Copying held capture as hold_write_baseline (duplicate run digest / zero shift) MUST fail!
  r_dup = _stage_at04(tmp_path, "dup_held_as_baseline")
  d_dup = r_dup / "architecture/at04_v4_entry_and_move_ownership"
  shutil.rmtree(d_dup / "live_rtl/hold_write_baseline")
  shutil.copytree(d_dup / "live_rtl/hold_write_stall_release", d_dup / "live_rtl/hold_write_baseline")
  w_dup = _load_json(d_dup / "runtime_hold_write_stall_release_single_submit.json")
  w_dup["live_observed"]["baseline_control"]["last_edge"] = w_dup["live_observed"]["last_edge"]
  w_dup["live_observed"]["base_outbound_submit_edge"] = 819
  _save_json(d_dup / "runtime_hold_write_stall_release_single_submit.json", w_dup)
  with pytest.raises(VerifierError) as e_dup:
    _check_refusal_evidence(r_dup, _AT04_ROW, {}, {}, {}, set())
  assert e_dup.value.verdict == "FAIL"

  # 12. 1-bit flip in sentinel_Y.bin on binding_select_oob MUST fail!
  r_snt = _stage_at04(tmp_path, "sentinel_flip")
  snt_p = r_snt / "architecture/at04_v4_entry_and_move_ownership/live_rtl/binding_select_oob/sentinel_Y.bin"
  raw_snt = bytearray(snt_p.read_bytes())
  raw_snt[0] ^= 0x01
  snt_p.write_bytes(bytes(raw_snt))
  with pytest.raises(VerifierError) as e_snt:
    _check_refusal_evidence(r_snt, _AT04_ROW, {}, {}, {}, set())
  assert e_snt.value.verdict == "FAIL"

  # 13. Non-direction CU_PERMISSION mutation in bad_move_direction policy MUST fail!
  r_nd = _stage_at04(tmp_path, "non_direction_cu_permission")
  d_nd = r_nd / "architecture/at04_v4_entry_and_move_ownership"
  pol_nd = _load_json(d_nd / "bad_move_direction_zero_transfer_policy.json")
  pol_nd["actions"][0]["direction"] = "l2_to_frame"
  pol_nd["bindings"][0]["access"] = "invalid_access"
  _save_json(d_nd / "bad_move_direction_zero_transfer_policy.json", pol_nd)
  with pytest.raises(VerifierError) as e_nd:
    _check_refusal_evidence(r_nd, _AT04_ROW, {}, {}, {}, set())
  assert e_nd.value.verdict == "FAIL"
  assert "move direction" in str(e_nd.value)


def test_r06_at02a_disguised_config_and_replay_kind_swap_fail(tmp_path: Path) -> None:
  """Disguising cu_c2_n4 inside configs/cu_c2_n2.yaml or swapping python_replay_kind MUST fail."""
  r_cfg = _stage_at02a(tmp_path, "disguised_n2_yaml")
  shutil.copy2(R3_ROOT / "configs/cu_c2_n4.yaml", r_cfg / "configs/cu_c2_n2.yaml")
  with pytest.raises(VerifierError) as e_cfg:
    _check_refusal_evidence(r_cfg, _AT02A_ROW, _HIST_R3_ARCH, {}, {}, set())
  assert e_cfg.value.verdict == "FAIL"

  r_rk = _stage_at02a(tmp_path, "replay_kind_swap")
  p_rk = r_rk / "architecture/at02a_v4_quota_and_deadlock_controls/over_quota_grant.json"
  w_rk = _load_json(p_rk)
  w_rk["python_replay_kind"] = "w1_no_partial_reservation"
  _save_json(p_rk, w_rk)
  with pytest.raises(VerifierError) as e_rk:
    _check_refusal_evidence(r_rk, _AT02A_ROW, _HIST_R3_ARCH, {}, {}, set())
  assert e_rk.value.verdict == "FAIL"
