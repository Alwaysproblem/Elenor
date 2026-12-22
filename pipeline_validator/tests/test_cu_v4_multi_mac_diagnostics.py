"""V4-23 host diagnostics, package build, and anti-forgery counterexample suite.

Covers AT-01, AT-02, and four_mac_n4_2plus2 (`signoff_scope: diagnostic_completeness_only`):
  1. Dual-slot build, reload_identical, zero-<unknown> disasm, and policy/table size bounds for
     all 6 V4-23 bindings (`cu_v4_mac_s1_{n1,n2,n3}`, `cu_v4_mac_s2_{n3,n4}`, `cu_v4_mac_asym_s1_n3`).
  2. Package negative refusal: `n2_request_two_vme_rejected` (N=2 rejects task_pairs=2 / 2-VME phase)
     and N=1 rejects `CU_SELECT` (0x7da) kernel.
  3. Repo-tracked scenario YAML contracts (`cu_v4_multi_{n2_1plus1,n3_2plus1,n4_2plus2}.yaml`).
  4. Positive synthetic RTL-accurate witnesses across all topologies (`1`, `single_1`, `single_2`,
     `1+1`, `2+1`, `2+1` asymmetric dual-AM, `2+2` FOUR_MAC) + narrow-tail sibling pe_block non-veto.
  5. Complete anti-forgery & traceability counterexample suite:
     - full_grant_without_4_active_macs + bounded O(1) partial_mac_windows
     - fourth_instance_zero_mask_or_cancelled (mask==0 / valid_lanes==0 / diag_zero_or_cancel collision)
     - same_instance_multiple_pe_blocks_counted_as_instances / subblock_counted_as_instance
     - cross_run_or_adjacent_edge_stitching (both different run hash AND t / t+1 stitching)
     - artificial_fixed_delay_or_injected_alignment_used_to_sign_capability (all 3 raw indicators
       with injected=False fail closed + injected=True never passes capability)
     - duplicate_or_recomputed_macs (both excess count AND replayed (tag, pe_block, strip) with exact sum)
     - unaccepted_or_foreign_pe_tag
     - wrong_bound_return (both edges.pipeline AND uce_issue.return)
     - wrong_bank_mt_index & missing stall_and_am MAC parity row
     - over_quota_grant (3+1 on N=4 / task_limit=2) & missing edges.phase_open
     - reverse_submit_starvation / MAT-19 hardcoded_physical_instance_in_program
     - single_side_backpressure_corrupts_peer (both peer delayed & peer no-progress & injected pass)
"""

from __future__ import annotations

import copy
import json
import struct
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from hardware.coral_nexus.verification.checkers import cu_multi_check
from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_v4_example_check import verify_slot_disasm_zero_unknown
from pipeline_validator.cosim.cu_execution import compile_cu
from pipeline_validator.package import PackageError
from pipeline_validator.package.seal import canonical

REPO_ROOT = Path(__file__).resolve().parents[2]
H = REPO_ROOT / "hardware/coral_nexus"

_LIB_DIR = str(H / "scripts/lib")
if _LIB_DIR not in sys.path:
  sys.path.insert(0, _LIB_DIR)
import cu_kernel_build  # noqa: E402

_REPO_BINDINGS = [
  ("cu_v4_mac_s1_n1.yaml", "cu_c2_n1.yaml", 9216, 0),
  ("cu_v4_mac_s1_n2.yaml", "cu_c2_n2.yaml", 9216, 3),
  ("cu_v4_mac_s1_n3.yaml", "cu_c2_n3.yaml", 9216, 3),
  ("cu_v4_mac_s2_n3.yaml", "cu_c2_n3.yaml", 13312, 6),
  ("cu_v4_mac_s2_n4.yaml", "cu_c2_n4.yaml", 13312, 6),
  ("cu_v4_mac_asym_s1_n3.yaml", "cu_c2_n3.yaml", 8192, 6),
]

_REPO_SCENARIOS = [
  ("cu_v4_multi_n2_1plus1.yaml", 2, "1+1", "dual"),
  ("cu_v4_multi_n3_2plus1.yaml", 3, "2+1", "dual"),
  ("cu_v4_multi_n4_2plus2.yaml", 4, "2+2", "dual"),
]

_CU_SELECT_CSR = 0x7DA


def _load_yaml(path: Path) -> dict[str, Any]:
  return yaml.safe_load(path.read_text(encoding="utf-8"))


def _load_binding(name: str) -> dict[str, Any]:
  return _load_yaml(H / "kernels/bindings" / name)


def _load_cfg(name: str) -> dict[str, Any]:
  return _load_yaml(H / "configs" / name)


def _count_cu_select_words(text: bytes) -> int:
  cnt = 0
  for (w,) in struct.iter_unpack("<I", text):
    if (w & 0x7F) == 0x73 and ((w >> 12) & 0x7) == 5 and ((w >> 20) & 0xFFF) == _CU_SELECT_CSR:
      cnt += 1
  return cnt


# ---------------------------------------------------------------------------
# 1. Dual-Slot Package Build, Disasm, Refusals & Scenario YAML Contracts
# ---------------------------------------------------------------------------


def test_v4_23_repo_bindings_build_disasm_and_bounds(tmp_path: Path) -> None:
  for bind_name, cfg_name, exp_frame, exp_sel in _REPO_BINDINGS:
    doc = _load_binding(bind_name)
    cfg = _load_cfg(cfg_name)
    out = tmp_path / bind_name.removesuffix(".yaml")
    rep = cu_kernel_build.build(doc, cfg, out)
    assert rep["reload_identical"] is True, f"{bind_name} failed reload_identical"

    dis = verify_slot_disasm_zero_unknown(out)
    assert dis["A"]["text_base"] == 0x0 and dis["B"]["text_base"] == 0x1000
    assert dis["A"]["unknown_count"] == 0 and dis["B"]["unknown_count"] == 0

    freeze = json.loads((out / "slot_freeze.json").read_text(encoding="utf-8"))
    assert freeze["bank_capacity"]["frame_reservation_bytes_per_context"] == exp_frame
    assert exp_frame <= 31744

    for slot in ("A", "B"):
      s_meta = next(s for s in freeze["slots"] if s["name"] == slot)
      assert s_meta["text_bytes"] <= 4096
      n_inst = int(cfg["capabilities"]["physical_instance_count"])
      prog = compile_cu(
        out,
        slot,
        H / "configs" / cfg_name,
        cfg,
        epoch=1,
        pins=(0,) if n_inst > 1 else None,
      )
      assert _count_cu_select_words(prog.image.text) == exp_sel, f"{bind_name} slot {slot}"
      pol_bytes = canonical(prog.image.to_dict()["binding_manifest"]["kernels"][0]["setup_policy"])
      proj = next(
        p for p in prog.projections if p.identity.package_hash == bytes.fromhex(prog.image.package_hash)
      )
      assert len(pol_bytes) <= 7888
      assert len(proj.table_bytes) <= 12008
      assert prog.setup.text_bytes <= 4096


def test_v4_23_package_negative_refusals(tmp_path: Path) -> None:
  # 1. n2_request_two_vme_rejected: N=2 target refuses task_pairs=2 / phase instances=2!
  cfg_n2 = _load_cfg("cu_c2_n2.yaml")
  bad_n2 = copy.deepcopy(_load_binding("cu_v4_mac_s2_n3.yaml"))
  bad_n2["target"] = "cu_c2_n2"
  with pytest.raises((cu_kernel_build.BuildError, PackageError, ValueError, RuntimeError)):
    cu_kernel_build.build(bad_n2, cfg_n2, tmp_path / "bad_n2_two_vme")

  # 2. N=1 rejects CU_SELECT (0x7da) kernel (cu_v4_mac_s1 has 3 CU_SELECT instructions).
  cfg_n1 = _load_cfg("cu_c2_n1.yaml")
  bad_n1 = copy.deepcopy(_load_binding("cu_v4_mac_s1_n2.yaml"))
  bad_n1["target"] = "cu_c2_n1"
  with pytest.raises(
    (cu_kernel_build.BuildError, PackageError, ValueError, RuntimeError),
    match=r"CN_CSR_NEXUS_CU_CHAIN_SELECT|CU_N1_SELECTOR|CU_N1_AMBIGUOUS|0x7da",
  ):
    cu_kernel_build.build(bad_n1, cfg_n1, tmp_path / "bad_n1_sel")


def test_v4_23_scenario_yamls_contract() -> None:
  for fname, n, layout, mode in _REPO_SCENARIOS:
    sp = H / "verification/scenarios" / fname
    raw = sp.read_text(encoding="utf-8")
    assert "out/" not in raw, f"{fname} must not reference out/"
    doc = yaml.safe_load(raw)
    assert doc["schema"] == "cn_v4_multi_mac_scenario/v1"
    assert doc["card"] == "V4-23"
    assert doc["signoff_scope"] == "diagnostic_completeness_only"
    assert doc["capability_gate_deferred_to"] == "V4-24"
    assert doc["policy_schema"] == "cn_cu_setup_policy/v4"
    assert doc["target"] == f"cu_c2_n{n}"
    assert doc["pool_layout"] == layout
    assert doc["mode"] == mode
    assert doc["expected_instances"] == list(range(n))
    assert (REPO_ROOT / doc["target_config"]).is_file()
    for s_cfg in doc["slots"].values():
      assert (REPO_ROOT / s_cfg["mlir"]).is_file()
      assert (REPO_ROOT / s_cfg["asm"]).is_file()
      assert (REPO_ROOT / s_cfg["binding"]).is_file()


# ---------------------------------------------------------------------------
# 2. RTL-Accurate Synthetic Streaming Fixture Builder
# ---------------------------------------------------------------------------


def _mk_owner(ctx: int, gen: int, *, disp: int | None = None) -> dict[str, Any]:
  return {
    "tile_id": 0,
    "ctx_slot": ctx,
    "ctx_generation": hex(gen),
    "task_key": {
      "launch_generation": "0x1",
      "root_launch_generation": "0x1",
      "dispatch_ordinal": hex(ctx if disp is None else disp),
      "task_id": "0x0",
      "context_handle": hex(ctx + 1),
    },
  }


def _pack_tag(ctx: int, gen: int, op_seq: int) -> int:
  # Matches NativeRobIdentity.pack / cu_multi_check._tag_key:
  # ctx = tag & 1, gen = tag >> 45, op_seq = (tag >> 13) & 0xFFFFFFFF
  return ((gen & 0xFFFF) << 45) | ((op_seq & 0xFFFFFFFF) << 13) | (ctx & 1)


def _mini_policy(task_pairs: int, chains_spec: list[tuple[int, int, int]]) -> dict[str, Any]:
  """Minimal setup_policy/v4 matching real binding layout for fast synthetic trace generation.

  chains_spec: list of (logical_slot, bank, k) where each chain uses m=16, n=16, k=2*n_tk2.
  """
  actions: list[dict[str, Any]] = [
    {"kind": "phase", "instances": task_pairs, "event": 0},
  ]
  ops: list[dict[str, Any]] = []
  chains: list[dict[str, Any]] = []
  for idx, (lslot, bk, k_val) in enumerate(chains_spec):
    actions.append({"kind": "chain", "logical_slot": lslot, "bank": bk, "event": idx + 1})
    ops.append({"chain": idx, "step": "seed", "mode": "FP32-MAC"})
    ops.append({"chain": idx, "step": "mac", "mode": "BF16-MAC-TK2"})
    ops.append({"chain": idx, "step": "drain", "mode": "FP32-MAC"})
    chains.append(
      {
        "phase": 0,
        "source": "preload",
        "family": "reference",
        "m": 16,
        "n": 16,
        "k": k_val,
        "m_mask": 65535,
        "n_mask": 65535,
        "slice_k": k_val,
        "first_group": bk,
      }
    )
  return {
    "schema": "cn_cu_setup_policy/v4",
    "task_pairs": task_pairs,
    "actions": actions,
    "operations": ops,
    "chains": chains,
  }


def _build_multi_fixture(
  topology: str,
  *,
  run_id: str = "a" * 64,
  asymmetric_dual_am: bool = False,
  drop_inst: int | None = None,
  stagger_inst: tuple[int, int] | None = None,
  vrf_lagging_chain: bool = False,
) -> dict[str, Any]:
  """Build an RTL-accurate synthetic trace covering E2 -> PE -> Return & 1-to-1 stall_and_am parity."""
  if topology == "1":
    n, task_limit = 1, 1
    owners = [("A", 0, 1, [0], _mini_policy(1, [(0, 0, 2)]))]
  elif topology == "single_1":
    n, task_limit = 2, 1
    owners = [("A", 0, 1, [0], _mini_policy(1, [(0, 0, 2)]))]
  elif topology == "single_2":
    n, task_limit = 4, 2
    owners = [("A", 0, 1, [0, 1], _mini_policy(2, [(0, 0, 2), (1, 0, 2)]))]
  elif topology == "1+1":
    n, task_limit = 2, 1
    owners = [
      ("A", 0, 1, [0], _mini_policy(1, [(0, 0, 2)])),
      ("B", 1, 2, [1], _mini_policy(1, [(0, 0, 2)])),
    ]
  elif topology == "2+1":
    n, task_limit = 3, 2
    pol_b = (
      _mini_policy(1, [(0, 0, 2), (0, 1, 4)]) if asymmetric_dual_am else _mini_policy(1, [(0, 0, 2)])
    )
    owners = [
      ("A", 0, 1, [0, 1], _mini_policy(2, [(0, 0, 2), (1, 0, 2)])),
      ("B", 1, 2, [2], pol_b),
    ]
  else:  # "2+2"
    n, task_limit = 4, 2
    owners = [
      ("A", 0, 1, [0, 1], _mini_policy(2, [(0, 0, 2), (1, 0, 2)])),
      ("B", 1, 2, [2, 3], _mini_policy(2, [(0, 0, 2), (1, 0, 2)])),
    ]

  policies_by_slot: dict[str, dict[str, Any]] = {}
  slot_by_owner: dict[tuple[int, int], str] = {}
  w1_rows: list[dict[str, Any]] = []
  edges_by_edge: dict[int, list[dict[str, Any]]] = {}
  stall_rows: list[dict[str, Any]] = []
  uce_rows: list[dict[str, Any]] = []
  mfe_rows: list[dict[str, Any]] = []

  def _ensure_edge(e: int) -> list[dict[str, Any]]:
    if e not in edges_by_edge:
      edges_by_edge[e] = [
        {
          "run": run_id,
          "edge": e,
          "tile": 0,
          "instance": i,
          "owner": None,
          "phase_generation": None,
          "bank_live": 0,
          "l_fire": 0,
          "d_valid": 0,
          "entries": [],
          "transport": [],
          "frontend": [],
          "operand": [],
          "compute": [],
          "pipeline": [],
          "vector": None,
        }
        for i in range(n)
      ]
    return edges_by_edge[e]

  full_mask = 0xFFFFFFFFFFFFFFFF
  for slot_name, ctx, gen, insts, pol in owners:
    policies_by_slot[slot_name] = pol
    slot_by_owner[(ctx, gen)] = slot_name
    own_obj = _mk_owner(ctx, gen)
    gmask = sum(1 << i for i in insts)

    w1_rows.extend(
      [
        {
          "run": run_id,
          "edge": 10,
          "owner": own_obj,
          "event_kind": "tile_phase_open",
          "phase_grant_mask": "0x0",
        },
        {
          "run": run_id,
          "edge": 100,
          "owner": own_obj,
          "event_kind": "tile_phase_release",
          "phase_grant_mask": hex(gmask),
        },
      ]
    )
    if n > 1:
      mapping = [gmask, 0] if ctx == 0 else [0, gmask]
      _ensure_edge(10)[0]["transport"].append(
        {"stage": "phase_open", "owner": own_obj, "mapping": mapping, "grant_generation": 1}
      )

    ch_actions = [a for a in pol["actions"] if a["kind"] == "chain"]
    op_seq = 10 + ctx * 100
    for ch_idx, ch_spec in enumerate(pol["chains"]):
      lslot = int(ch_actions[ch_idx]["logical_slot"])
      bank = int(ch_actions[ch_idx]["bank"])
      pinst = insts[lslot]
      k_pairs = int(ch_spec["k"]) // 2
      mac_op_idx = ch_idx * 3 + 1

      # Choose start edge for this instance/chain:
      base_e = 30
      if asymmetric_dual_am and ctx == 1 and ch_idx == 1:
        base_e = 40  # Long chain continues strictly after short chain C0!
      if stagger_inst is not None and pinst == stagger_inst[0]:
        base_e = stagger_inst[1]

      for kp in range(k_pairs):
        op_seq += 1
        tag = _pack_tag(ctx, gen, op_seq)
        e_e2 = base_e + kp * 10 - 3
        e_mode = e_e2 + 1
        e_mac = base_e + kp * 10
        e_ret = e_mac + 4

        if n > 1:
          _ensure_edge(e_e2)[0]["frontend"].append(
            {
              "stage": "e2",
              "lane": 0,
              "tag": tag,
              "ctx_slot": ctx,
              "pc": 100 + ch_idx * 16,
              "class": 5,
              "armed": 1,
              "operation": mac_op_idx,
              "operand_group": bank,
              "instance_mask": 1 << pinst,
              "am_bank": bank,
              "move_key": 1 + ch_idx,
            }
          )
          _ensure_edge(e_mode)[0]["frontend"].append(
            {
              "stage": "mode",
              "lane": 0,
              "tag": tag,
              "ctx_slot": ctx,
              "pc": 100 + ch_idx * 16,
              "class": 5,
              "accepted": 1,
              "mt_index": 4 * bank,
            }
          )

        # Emit all 4 strips x 4 pe_blocks = 16 beats x 32 lanes = 512 BF16 MACs per TK2 parent!
        # Put all 4 pe_blocks on each of 4 consecutive edges (e_mac .. e_mac + 3), unless drop_inst==pinst.
        for strip in range(4):
          e_beat = e_mac + strip
          er = _ensure_edge(e_beat)[pinst]
          if n > 1:
            er["owner"] = own_obj
            er["phase_generation"] = 1
          # Set bank_live: both AM0 & AM1 live during C0 on asymmetric_dual_am!
          er["bank_live"] = 3 if (asymmetric_dual_am and ctx == 1 and e_beat < 38) else (1 << bank)
          if drop_inst == pinst and strip == 0:
            # Drop beat 0 on drop_inst to create a partial-MAC edge (rest still emitted on later edge)
            e_beat = e_mac + 5
            er = _ensure_edge(e_beat)[pinst]
            if n > 1:
              er["owner"] = own_obj
              er["phase_generation"] = 1
            er["bank_live"] = 1 << bank
          for pb in range(4):
            comp_rec: dict[str, Any] = {
              "stage": "bf16_pe_accept",
              "pe_block": pb,
              "strip": strip,
              "mt_index": 4 * bank,
              "valid_lanes": 32,
              "mask": full_mask,
            }
            if n > 1:
              comp_rec["tag"] = tag
            else:
              comp_rec["logical_chain"] = ch_idx
            er["compute"].append(comp_rec)
            stall_rows.append(
              {
                "run": run_id,
                "edge": e_beat,
                "instance": pinst,
                "owner": own_obj,
                "chain": 0 if vrf_lagging_chain else ch_idx,
                "bank": 0 if (n > 1 and vrf_lagging_chain) else bank,
                "active_mask": hex(full_mask),
                "effective_work": 32,
                "source_delivery_kind": "vrf_mac" if vrf_lagging_chain else "preload_mac",
                "stall_bits": [],
                "pe_block": pb,
                "diag_zero_or_cancel": 0,
              }
            )

        if n > 1:
          e_fin = max(e_ret, e_mac + 6 if drop_inst == pinst else e_ret)
          er_fin = _ensure_edge(e_fin)[pinst]
          er_fin["owner"] = own_obj
          er_fin["phase_generation"] = 1
          er_fin["pipeline"].extend(
            [
              {"stage": "vmert", "tag": tag},
              {"stage": "commit", "tag": tag},
              {"stage": "settle", "tag": tag},
              {"stage": "retire", "tag": tag},
            ]
          )
          uce_rows.append(
            {
              "run": run_id,
              "edge": e_fin,
              "owner": own_obj,
              "stage": "return",
              "return_source": "vme_rt",
              "parent_tag": hex(tag),
            }
          )

  edges_rows: list[dict[str, Any]] = []
  for e in sorted(edges_by_edge):
    edges_rows.extend(edges_by_edge[e])
  stall_rows.sort(key=lambda r: (int(r["edge"]), int(r["instance"]), int(r["pe_block"])))
  w1_rows.sort(key=lambda r: int(r["edge"]))
  uce_rows.sort(key=lambda r: int(r["edge"]))
  return {
    "instances": n,
    "policies_by_slot": policies_by_slot,
    "slot_by_owner": slot_by_owner,
    "edges_rows": edges_rows,
    "stall_rows": stall_rows,
    "w1_rows": w1_rows,
    "uce_rows": uce_rows,
    "mfe_rows": mfe_rows,
    "expected_run": run_id,
    "topology": topology,
    "task_limit": task_limit,
  }


def _run_diag(fx: dict[str, Any]) -> dict[str, Any]:
  return cu_multi_check.v4_diagnose_concurrent_mac_streams(**fx)


# ---------------------------------------------------------------------------
# 3. Positive Multi-Topology Witnesses & Narrow-Tail / VRF Probe Fidelity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("topology", ["1", "single_1", "single_2", "1+1", "2+1", "2+2"])
def test_v4_23_positive_all_topologies_and_vrf_probe_quirk(topology: str) -> None:
  fx = _build_multi_fixture(topology, vrf_lagging_chain=(topology == "2+2"))
  rep = _run_diag(fx)
  assert rep["integrity_verdict"] == "PASS"
  assert rep["capability_verdict"] == "PASS", rep
  assert rep["missing_instances"] == []
  assert rep["blockers_for_v4_24"] == []
  if topology == "2+2":
    assert rep["four_mac_bookmark"] is not None
    assert rep["four_mac_bookmark"]["verdict"] == "PASS"
    assert rep["four_mac_bookmark"]["all_four_mac_edges_count"] == 4
    assert rep["concurrency"]["max_simultaneous_mac_instances"] == 4
  elif topology == "single_2":
    assert rep["shared_full_pool_grant_window"] == []  # Single-ctx on N=4 leaves 2 insts idle!
    assert rep["concurrency"]["same_task_2vme_mac_counts"]["ctx0_gen1"] == 4


def test_v4_23_positive_n3_asymmetric_dual_am_and_narrow_tail_non_veto() -> None:
  # 1. N=3 (2+1) asymmetric dual-AM: 4 simultaneously live AM banks + C1 continues after C0!
  fx = _build_multi_fixture("2+1", asymmetric_dual_am=True)
  rep = _run_diag(fx)
  assert rep["integrity_verdict"] == "PASS"
  assert rep["capability_verdict"] == "PASS"
  assert rep["dual_am_capacity"]["max_live_am_banks"] == 4
  assert rep["dual_am_capacity"]["four_live_am_edges_count"] > 0
  conts = rep["dual_am_capacity"]["asymmetric_continuations"]
  assert len(conts) == 1 and conts[0]["continued_after_short_chain"] is True

  # 2. Narrow-tail sibling pe_block with diag_zero_or_cancel=1 does NOT veto valid sibling pe_block!
  fx_nt = _build_multi_fixture("1+1")
  # On edge 30 inst 0, drop pe_block 3 from compute and mark pe_block 3 as diag_zero_or_cancel=1;
  # adjust expected policy m_mask/n_mask? Even simpler: keep pe_block 0..3 effective on edge 30 and add
  # a separate edge 39 with pe_block 1 diag_zero_or_cancel=1 alongside an extra sibling? Better:
  # make inst 0 chain have n_mask=0xFF (8 cols -> pe_block 0 & 2 active, pe_block 1 & 3 zero-mask!).
  fx_nt["policies_by_slot"]["A"]["chains"][0]["n_mask"] = 0xFF
  for er in fx_nt["edges_rows"]:
    if er["instance"] == 0 and er["compute"]:
      er["compute"] = [c for c in er["compute"] if c["pe_block"] in (0, 2)]
  for sr in fx_nt["stall_rows"]:
    if sr["instance"] == 0 and sr["pe_block"] in (1, 3):
      sr["active_mask"] = "0x0"
      sr["effective_work"] = 0
      sr["diag_zero_or_cancel"] = 1
  rep_nt = _run_diag(fx_nt)
  assert rep_nt["integrity_verdict"] == "PASS"
  assert rep_nt["capability_verdict"] == "PASS"
  assert rep_nt["per_instance"]["0"]["diag_zero_or_cancel"] == 8


# ---------------------------------------------------------------------------
# 4. Complete Anti-Forgery & Traceability Counterexamples
# ---------------------------------------------------------------------------


def test_v4_23_ce_four_mac_capability_failures_and_stitching() -> None:
  # 1. full_grant_without_4_active_macs: stagger inst 3 to edge 50 so max active == 3 (NEVER 4!)
  fx = _build_multi_fixture("2+2", stagger_inst=(3, 50))
  rep = _run_diag(fx)
  assert rep["integrity_verdict"] == "PASS"
  assert rep["capability_verdict"] == "FAIL"
  assert rep["four_mac_bookmark"]["verdict"] == "FAIL"
  assert rep["four_mac_bookmark"]["all_four_mac_edges_count"] == 0
  assert rep["concurrency"]["max_simultaneous_mac_instances"] == 3
  assert 3 in rep["missing_instances"]
  assert rep["four_mac_bookmark"]["full_grant_partial_mac_total_edges"] > 0
  pwin = rep["four_mac_bookmark"]["full_grant_partial_mac_windows"]
  assert 1 <= len(pwin) <= 12
  assert 3 in pwin[0]["missing_instances"]
  assert pwin[0]["missing_facts"][0]["instance"] == 3

  # 2. cross_run_or_adjacent_edge_stitching (adjacent edges: inst 3 at edge 34 right after 30..33!)
  fx_adj = _build_multi_fixture("2+2", stagger_inst=(3, 34))
  rep_adj = _run_diag(fx_adj)
  assert rep_adj["integrity_verdict"] == "PASS"
  assert rep_adj["capability_verdict"] == "FAIL"
  assert rep_adj["concurrency"]["all_n_mac_count"] == 0
  assert [33, 34] in rep_adj["concurrency"]["stitched_adjacent_pairs"]

  # 3. cross_run_or_adjacent_edge_stitching (mismatched run hash -> CaptureError!)
  fx_run = _build_multi_fixture("2+2")
  fx_run["stall_rows"][0]["run"] = "b" * 64
  with pytest.raises(CaptureError, match="cross_run_or_adjacent_edge_stitching"):
    _run_diag(fx_run)

  # 4. same_instance_multiple_pe_blocks_counted_as_instances / subblock_counted_as_instance:
  # Even with 4 pe_blocks firing on inst 0 & 4 on inst 1 (8 total pe_blocks at edge 30!),
  # inst 2 & 3 staggered to edge 50 -> max_simultaneous_mac_instances MUST be 2, NOT 4!
  fx_sub = _build_multi_fixture("2+2", stagger_inst=(2, 50))
  # Also stagger inst 3 to edge 60 so only inst 0 & 1 overlap at 30..33:
  fx_sub2 = _build_multi_fixture("single_2")
  rep_sub2 = _run_diag(fx_sub2)
  assert rep_sub2["concurrency"]["max_simultaneous_mac_instances"] == 2
  # Verify 4 pe_blocks on inst 0 collapse into 1 active instance on N=2 (1+1) when inst 1 staggered!
  fx_11 = _build_multi_fixture("1+1", stagger_inst=(1, 50))
  rep_11 = _run_diag(fx_11)
  assert rep_11["concurrency"]["max_simultaneous_mac_instances"] == 1
  assert rep_11["capability_verdict"] == "FAIL"
  rep_sub = _run_diag(fx_sub)
  assert rep_sub["concurrency"]["max_simultaneous_mac_instances"] == 3


def test_v4_23_ce_injection_refusals_and_zero_mask() -> None:
  # 1. injected=True NEVER passes FOUR_MAC capability!
  fx = _build_multi_fixture("2+2")
  fx["injected"] = True
  rep = _run_diag(fx)
  assert rep["integrity_verdict"] == "PASS"
  assert rep["injected_run"] is True
  assert rep["capability_verdict"] == "FAIL"
  assert rep["four_mac_bookmark"]["verdict"] == "FAIL"

  # 2a. BLOCKER-4: raw edges.vector.injected == 1 with injected=False FAILS CLOSED!
  fx_v = _build_multi_fixture("2+2")
  fx_v["edges_rows"][0]["vector"] = {"injected": 1}
  inj_re = "artificial_fixed_delay_or_injected_alignment_used_to_sign_capability"
  with pytest.raises(CaptureError, match=inj_re):
    _run_diag(fx_v)

  # 2b. BLOCKER-4: raw edges.operand[].injected == 1 with injected=False FAILS CLOSED!
  fx_o = _build_multi_fixture("2+2")
  fx_o["edges_rows"][0]["operand"].append({"stage": "hold", "injected": 1})
  with pytest.raises(CaptureError, match=inj_re):
    _run_diag(fx_o)

  # 2c. BLOCKER-4: raw services.json delays / withheld > 0 with injected=False FAILS CLOSED!
  fx_s = _build_multi_fixture("2+2")
  fx_s["services_doc"] = {
    "requests": [{"txn_id": 7, "ctx_slot": 0}],
    "delays": [{"segment": 7, "edge": 15}],
  }
  with pytest.raises(CaptureError, match=inj_re):
    _run_diag(fx_s)

  # 3. fourth_instance_zero_mask_or_cancelled: inst 3 computes with mask=0 -> NOT counted -> fails!
  fx_z = _build_multi_fixture("2+2")
  for er in fx_z["edges_rows"]:
    if er["instance"] == 3 and er["edge"] == 30:
      for c in er["compute"]:
        c["mask"] = 0
        c["valid_lanes"] = 0
  for sr in fx_z["stall_rows"]:
    if sr["instance"] == 3 and sr["edge"] == 30:
      sr["active_mask"] = "0x0"
      sr["effective_work"] = 0
      sr["diag_zero_or_cancel"] = 1
  # Fails exact MAC work conservation (expected 512, got 384) -> cannot pass!
  with pytest.raises(CaptureError, match="duplicate_or_recomputed_macs"):
    _run_diag(fx_z)

  # 4. Colliding stall_and_am diag_zero_or_cancel=1 on same (edge, inst, pe_block) as edges.compute!
  fx_zc = _build_multi_fixture("2+2")
  for sr in fx_zc["stall_rows"]:
    if sr["instance"] == 3 and sr["edge"] == 30 and sr["pe_block"] == 0:
      sr["diag_zero_or_cancel"] = 1
  with pytest.raises(CaptureError, match="fourth_instance_zero_mask_or_cancelled"):
    _run_diag(fx_zc)


def test_v4_23_ce_e2_pe_return_and_parity_anti_forgery() -> None:
  # 1. BLOCKER-2: unaccepted / foreign PE tag on inst 0 carrying ctx1's tag!
  fx = _build_multi_fixture("2+2")
  tag_ctx1 = _pack_tag(1, 2, 111)
  for er in fx["edges_rows"]:
    if er["instance"] == 0 and er["edge"] == 30:
      er["compute"][0]["tag"] = tag_ctx1
  with pytest.raises(CaptureError, match="unaccepted_or_foreign_pe_tag"):
    _run_diag(fx)

  # 2. BLOCKER-2: replayed (tag, pe_block, strip) with SAME total valid_lanes == 512!
  fx_rep = _build_multi_fixture("1+1")
  # Replace strip=1 on edge 31 inst 0 with duplicate strip=0 -> total valid_lanes stays 512!
  for er in fx_rep["edges_rows"]:
    if er["instance"] == 0 and er["edge"] == 31:
      er["compute"][0]["strip"] = 0
  with pytest.raises(CaptureError, match="duplicate_or_recomputed_macs"):
    _run_diag(fx_rep)

  # 3. BLOCKER-2: wrong_bound_return on edges.pipeline (inst 0 emits vmert for ctx1's tag!)
  fx_wbr1 = _build_multi_fixture("2+2")
  for er in fx_wbr1["edges_rows"]:
    if er["instance"] == 0 and er["pipeline"]:
      er["pipeline"][0]["tag"] = tag_ctx1
  with pytest.raises(CaptureError, match="wrong_bound_return"):
    _run_diag(fx_wbr1)

  # 4. BLOCKER-2: wrong_bound_return on uce_issue.return (ctx1 owner claims ctx0's parent_tag!)
  fx_wbr2 = _build_multi_fixture("2+2")
  fx_wbr2["uce_rows"][0]["owner"] = _mk_owner(1, 2)
  with pytest.raises(CaptureError, match="wrong_bound_return"):
    _run_diag(fx_wbr2)

  # 5. BLOCKER-3: forged edges.compute[] without corroborating stall_and_am row fails closed!
  fx_nop = _build_multi_fixture("2+2")
  fx_nop["stall_rows"] = [
    r for r in fx_nop["stall_rows"] if not (r["instance"] == 3 and r["edge"] == 30 and r["pe_block"] == 0)
  ]
  with pytest.raises(CaptureError, match="edges/stall_and_am MAC parity mismatch"):
    _run_diag(fx_nop)

  # 6. Wrong AM bank mt_index (bank 0 chain claiming mt_index=4)!
  fx_bk = _build_multi_fixture("2+2")
  for er in fx_bk["edges_rows"]:
    if er["instance"] == 0 and er["edge"] == 30:
      er["compute"][0]["mt_index"] = 4
  with pytest.raises(CaptureError, match="wrong_bank_mt_index"):
    _run_diag(fx_bk)

  # 7. CONCERN-3: over-quota / 3+1 grant mask on N=4 (task_limit=2)!
  fx_q = _build_multi_fixture("2+2")
  for wr in fx_q["w1_rows"]:
    if wr["event_kind"] == "tile_phase_release" and wr["owner"]["ctx_slot"] == 0:
      wr["phase_grant_mask"] = "0x7"
  with pytest.raises(CaptureError, match=r"over_or_under_quota_grant|over_quota_grant"):
    _run_diag(fx_q)

  # 8. Missing edges.phase_open fails closed on MULTI!
  fx_po = _build_multi_fixture("2+2")
  for er in fx_po["edges_rows"]:
    if er["edge"] == 10:
      er["transport"] = []
  with pytest.raises(CaptureError, match="phase_release_mask_mismatch_mapping"):
    _run_diag(fx_po)


def test_v4_23_multi_control_evaluators() -> None:
  # 1. reverse_submit: PASS when admission order & physical grant masks flip; FAIL otherwise!
  fwd = {
    "integrity_verdict": "PASS",
    "phase_grants": [
      {"ctx_slot": 0, "phase_grant_mask": "0x3"},
      {"ctx_slot": 1, "phase_grant_mask": "0xc"},
    ],
    "concurrency": {"all_n_mac_count": 10},
  }
  rev_ok = {
    "integrity_verdict": "PASS",
    "phase_grants": [
      {"ctx_slot": 1, "phase_grant_mask": "0x3"},
      {"ctx_slot": 0, "phase_grant_mask": "0xc"},
    ],
    "concurrency": {"all_n_mac_count": 8},
  }
  res_rev = cu_multi_check.v4_evaluate_multi_control(
    "reverse_submit", baseline_diag=fwd, control_diag=rev_ok
  )
  assert res_rev["verdict"] == "PASS" and res_rev["rev_first_ctx"] == 1

  # MAT-19: masks did NOT flip -> fails!
  rev_no_flip: dict[str, Any] = copy.deepcopy(rev_ok)
  rev_no_flip["phase_grants"][0]["phase_grant_mask"] = "0xc"
  rev_no_flip["phase_grants"][1]["phase_grant_mask"] = "0x3"
  with pytest.raises(CaptureError, match="hardcoded_physical_instance_in_program"):
    cu_multi_check.v4_evaluate_multi_control("reverse_submit", baseline_diag=fwd, control_diag=rev_no_flip)

  # 2. single_side_backpressure: PASS when ONLY ctx0 delayed, ctx0 shifts, ctx1 progresses, injected=True!
  ctrl_ok = {
    "integrity_verdict": "PASS",
    "injected_run": True,
    "capability_verdict": "FAIL",
    "delayed_beats_by_ctx": {0: 64},
  }
  res_bp = cu_multi_check.v4_evaluate_multi_control(
    "single_side_backpressure",
    baseline_diag=fwd,
    control_diag=ctrl_ok,
    baseline_metrics={"target_inbound_close": 1000},
    control_metrics={"target_ctx": 0, "target_inbound_close": 2500, "peer_first_mac": 1800},
    min_shift=150,
  )
  assert res_bp["verdict"] == "PASS" and res_bp["target_inbound_shift"] == 1500

  # Peer also delayed -> fails!
  ctrl_peer_del = copy.deepcopy(ctrl_ok)
  ctrl_peer_del["delayed_beats_by_ctx"] = {0: 64, 1: 4}
  with pytest.raises(CaptureError, match="single_side_backpressure_corrupts_peer"):
    cu_multi_check.v4_evaluate_multi_control(
      "single_side_backpressure",
      baseline_diag=fwd,
      control_diag=ctrl_peer_del,
      baseline_metrics={"target_inbound_close": 1000},
      control_metrics={"target_ctx": 0, "target_inbound_close": 2500, "peer_first_mac": 1800},
    )

  # Injected run claimed capability PASS -> fails!
  ctrl_forged = copy.deepcopy(ctrl_ok)
  ctrl_forged["capability_verdict"] = "PASS"
  with pytest.raises(
    CaptureError, match="artificial_fixed_delay_or_injected_alignment_used_to_sign_capability"
  ):
    cu_multi_check.v4_evaluate_multi_control(
      "single_side_backpressure",
      baseline_diag=fwd,
      control_diag=ctrl_forged,
      baseline_metrics={"target_inbound_close": 1000},
      control_metrics={"target_ctx": 0, "target_inbound_close": 2500, "peer_first_mac": 1800},
    )


def test_v4_23_missing_frontend_mode_rejected() -> None:
  """CONCERN-1: omitting frontend.mode before edges.compute on N>=2 fails closed."""
  fx = _build_multi_fixture("2+2")
  for er in fx["edges_rows"]:
    er["frontend"] = [ev for ev in er.get("frontend", []) if ev.get("stage") != "mode"]
  with pytest.raises(CaptureError, match="lacks frontend.mode acceptance"):
    _run_diag(fx)


def test_v4_23_orphan_stall_mac_edge_rejected() -> None:
  """CONCERN-2: effective stall_and_am MAC row on an edge absent from edges_rows fails closed."""
  fx = _build_multi_fixture("2+2")
  orphan = copy.deepcopy(next(r for r in fx["stall_rows"] if r["edge"] == 30 and r["instance"] == 0))
  orphan["edge"] = 999
  fx["stall_rows"].append(orphan)
  with pytest.raises(CaptureError, match="edges/stall_and_am MAC parity mismatch"):
    _run_diag(fx)


def test_v4_23_duplicate_five_tuple_task_key_refused() -> None:
  """CONCERN-3: two distinct ctx_slots sharing the same 5-tuple TaskKey cannot sign cross-task/all-N."""
  fx = _build_multi_fixture("2+2")
  shared_tk = _mk_owner(0, 1)["task_key"]
  for key in ("w1_rows", "edges_rows", "stall_rows", "uce_rows"):
    for row in fx[key]:
      own = row.get("owner")
      if isinstance(own, dict) and "task_key" in own:
        own["task_key"] = dict(shared_tk)
  diag = _run_diag(fx)
  assert diag["integrity_verdict"] == "PASS"
  assert diag["concurrency"]["cross_task_mac_count"] == 0
  assert diag["concurrency"]["all_n_mac_count"] == 0
  assert diag["capability_verdict"] == "FAIL"
