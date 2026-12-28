"""Card V4-22 host-always acceptance: reusable N=1..4 3-block rotating PRELOAD packages,
scenario contracts, RTL-accurate full-pool streaming diagnostics, all 20+ anti-forgery
counterexamples, and Controls A-H causality checks.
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

from hardware.coral_nexus.verification.checkers import cu_pipeline_check
from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_v4_example_check import verify_slot_disasm_zero_unknown
from pipeline_validator.cosim.cu_execution import compile_cu
from pipeline_validator.cosim.run import REPO_ROOT
from pipeline_validator.package.binding_ir import H, PackageError, canonical

_LIB_DIR = str(H / "scripts/lib")
if _LIB_DIR not in sys.path:
  sys.path.insert(0, _LIB_DIR)
import cu_kernel_build  # noqa: E402

_SCRIPTS_ROOT = str(REPO_ROOT / "scripts")
if _SCRIPTS_ROOT not in sys.path:
  sys.path.insert(0, _SCRIPTS_ROOT)
import format_mlir  # noqa: E402

_CU_SELECT_MASK = 0xFFF07FFF
_CU_SELECT_MATCH = 0x7DA05073  # csrrwi x0, 0x7da, imm5

_REPO_BINDINGS: tuple[tuple[str, str, int, int], ...] = (
  ("cu_v4_pipe3_s1_n1.yaml", "cu_c2_n1.yaml", 0, 8192),
  ("cu_v4_pipe3_s1_n2.yaml", "cu_c2_n2.yaml", 9, 8192),
  ("cu_v4_pipe3_s1_n3.yaml", "cu_c2_n3.yaml", 9, 8192),
  ("cu_v4_pipe3_s2_n3.yaml", "cu_c2_n3.yaml", 18, 16384),
  ("cu_v4_pipe3_s2_n4.yaml", "cu_c2_n4.yaml", 18, 16384),
)

_REPO_SCENARIOS: tuple[tuple[str, int, str, str], ...] = (
  ("cu_v4_pipe3_n1.yaml", 1, "1", "ctx0"),
  ("cu_v4_pipe3_n2_1plus1.yaml", 2, "1+1", "dual"),
  ("cu_v4_pipe3_n3_2plus1.yaml", 3, "2+1", "dual"),
  ("cu_v4_pipe3_n4_2plus2.yaml", 4, "2+2", "dual"),
)


def _count_cu_select_words(text_bin: bytes) -> int:
  n = len(text_bin) // 4
  words = struct.unpack(f"<{n}I", text_bin[: n * 4])
  return sum(1 for w in words if (w & _CU_SELECT_MASK) == _CU_SELECT_MATCH)


def _load_binding(name: str) -> dict[str, Any]:
  return yaml.safe_load((H / "kernels/bindings" / name).read_bytes())


def _load_cfg(name: str) -> dict[str, Any]:
  return yaml.safe_load((H / "configs" / name).read_bytes())


# ---------------------------------------------------------------------------
# 1. Repo Bindings, 3-Domain Size Budgets, 0-<unknown> Disasm, & Refusals
# ---------------------------------------------------------------------------


def test_v4_22_repo_bindings_dual_slot_budgets_disasm_and_mlir(tmp_path: Path) -> None:
  for mlir_name in ("cu_v4_pipe3_s1.mlir", "cu_v4_pipe3_s2.mlir"):
    txt = (H / "kernels/library/cu" / mlir_name).read_text(encoding="utf-8")
    assert format_mlir.format_text(txt) == txt, f"{mlir_name} is not formatted cleanly"

  for bind_name, cfg_name, exp_sel, exp_frame in _REPO_BINDINGS:
    doc = _load_binding(bind_name)
    cfg = _load_cfg(cfg_name)
    out = tmp_path / bind_name.removesuffix(".yaml")
    rep = cu_kernel_build.build(doc, cfg, out)
    assert rep["reload_identical"] is True

    dis = verify_slot_disasm_zero_unknown(out)
    assert dis["A"]["text_base"] == 0x0 and dis["B"]["text_base"] == 0x1000
    assert dis["A"]["unknown_count"] == 0 and dis["B"]["unknown_count"] == 0

    freeze = json.loads((out / "slot_freeze.json").read_text(encoding="utf-8"))
    assert freeze["bank_capacity"]["frame_reservation_bytes_per_context"] == exp_frame
    assert exp_frame <= 31744

    for slot in ("A", "B"):
      s_meta = next(s for s in freeze["slots"] if s["name"] == slot)
      assert s_meta["text_bytes"] <= 4096
      elf_bytes = (out / slot / "image.elf").read_bytes()
      assert len(elf_bytes) > 0
      n_inst = int(cfg["capabilities"]["physical_instance_count"])
      prog = compile_cu(
        out,
        slot,
        H / "configs" / cfg_name,
        cfg,
        epoch=1,
        pins=(0,) if n_inst > 1 else None,
      )
      assert _count_cu_select_words(prog.image.text) == exp_sel
      pol_bytes = canonical(prog.image.to_dict()["binding_manifest"]["kernels"][0]["setup_policy"])
      proj = next(
        p for p in prog.projections if p.identity.package_hash == bytes.fromhex(prog.image.package_hash)
      )
      assert len(pol_bytes) <= 7888
      assert len(proj.table_bytes) <= 12008
      assert prog.setup.text_bytes <= 4096

  # Inverted first_groups = (1, 0, 1) control on N=2 builds cleanly too.
  inv_doc = copy.deepcopy(_load_binding("cu_v4_pipe3_s1_n2.yaml"))
  inv_doc["manifest_kernel"]["setup_policy"]["chains"][0]["first_group"] = 1
  inv_doc["manifest_kernel"]["setup_policy"]["chains"][1]["first_group"] = 0
  inv_doc["manifest_kernel"]["setup_policy"]["chains"][2]["first_group"] = 1
  inv_out = tmp_path / "inv_101_n2"
  inv_rep = cu_kernel_build.build(inv_doc, _load_cfg("cu_c2_n2.yaml"), inv_out)
  assert inv_rep["reload_identical"] is True


def test_v4_22_package_negative_refusals(tmp_path: Path) -> None:
  cfg_n1 = _load_cfg("cu_c2_n1.yaml")
  # 1. N=1 rejects CU_SELECT (0x7da) kernel (cu_v4_pipe3_s1 has 9 CU_SELECT instructions).
  bad_sel = copy.deepcopy(_load_binding("cu_v4_pipe3_s1_n2.yaml"))
  bad_sel["target"] = "cu_c2_n1"
  with pytest.raises(
    (cu_kernel_build.BuildError, PackageError, ValueError, RuntimeError),
    match=r"CN_CSR_NEXUS_CU_CHAIN_SELECT|CU_N1_SELECTOR|CU_N1_AMBIGUOUS|0x7da",
  ):
    cu_kernel_build.build(bad_sel, cfg_n1, tmp_path / "bad_n1_sel")

  # 2. N=1 rejects task_pairs=2.
  bad_tp = copy.deepcopy(_load_binding("cu_v4_pipe3_s2_n3.yaml"))
  bad_tp["target"] = "cu_c2_n1"
  with pytest.raises((cu_kernel_build.BuildError, PackageError, ValueError, RuntimeError)):
    cu_kernel_build.build(bad_tp, cfg_n1, tmp_path / "bad_n1_tp2")

  # 3. 25-action unrolled static-move variant of s2 exceeds frozen policy capacity / action limit.
  cfg_n4 = _load_cfg("cu_c2_n4.yaml")
  unrolled = copy.deepcopy(_load_binding("cu_v4_pipe3_s2_n4.yaml"))
  pol = unrolled["manifest_kernel"]["setup_policy"]
  # Replace the 3 dynamic_range moves with 18 static moves (total 7 + 18 = 25 actions > 24).
  base_actions = [a for a in pol["actions"] if a["kind"] != "move"]
  base_events = pol["events"][: len(base_actions)]
  ev = len(base_actions)
  for i in range(18):
    base_actions.append(
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 0 if i < 6 else (1 if i < 12 else 2),
        "direction": "l2_to_frame" if i < 12 else "frame_to_l2",
        "l2_offset": (i % 6) * 512,
        "frame_offset": (i % 6) * 512,
        "byte_length": 512,
        "event": ev,
      }
    )
    base_events.append({"after": []})
    ev += 1
  pol["actions"] = base_actions
  pol["events"] = base_events
  with pytest.raises((cu_kernel_build.BuildError, PackageError, ValueError, RuntimeError)):
    cu_kernel_build.build(unrolled, cfg_n4, tmp_path / "bad_unrolled_25")

  # 4. ambiguous_n1_parent_window_accepted: overlapping same-phase same-step PC windows on cu_v4_pipe3_s1_n1
  import hashlib

  from pipeline_validator.package import cu_policy_contract

  n1_out = tmp_path / "good_n1_for_overlap"
  cu_kernel_build.build(_load_binding("cu_v4_pipe3_s1_n1.yaml"), cfg_n1, n1_out)
  prog_n1 = compile_cu(n1_out, "A", H / "configs/cu_c2_n1.yaml", cfg_n1, epoch=1)
  k0 = prog_n1.image.to_dict()["binding_manifest"]["kernels"][0]
  pol_n1 = copy.deepcopy(k0["setup_policy"])
  # Make C1 MAC (op 4) overlap C0 MAC (op 1) PC window on the same phase & step!
  pol_n1["operations"][4]["pc_begin"] = pol_n1["operations"][1]["pc_begin"]
  pol_n1["operations"][4]["pc_end"] = pol_n1["operations"][1]["pc_end"]
  with pytest.raises(PackageError, match="CU_N1_AMBIGUOUS_PARENT"):
    cu_policy_contract.validate_v4_policy(
      pol_n1,
      target=cfg_n1,
      expected_sha256=hashlib.sha256(canonical(pol_n1)).hexdigest(),
      text_bytes=prog_n1.setup.text_bytes,
    )


def test_v4_22_scenario_yamls_contract() -> None:
  for fname, n, layout, mode in _REPO_SCENARIOS:
    sp = H / "verification/scenarios" / fname
    raw = sp.read_text(encoding="utf-8")
    assert "out/" not in raw, f"{fname} must not reference out/"
    doc = yaml.safe_load(raw)
    assert doc["schema"] == "cn_v4_pipe3_scenario/v1"
    assert doc["card"] == "V4-22"
    assert doc["signoff_scope"] == "diagnostic_completeness_only"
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
# 2. RTL-Accurate Synthetic Streaming Fixture Builder for N=1..4
# ---------------------------------------------------------------------------


def _mk_owner(ctx: int, gen: int) -> dict[str, Any]:
  return {
    "tile_id": 0,
    "ctx_slot": ctx,
    "ctx_generation": hex(gen),
    "task_key": {
      "launch_generation": "0x1",
      "root_launch_generation": "0x1",
      "dispatch_ordinal": hex(ctx),
      "task_id": "0x0",
      "context_handle": hex(ctx + 1),
    },
  }


def _pack_ev(ev_id: int, inc: int) -> str:
  return hex(((ev_id & 0xFFFFFFFF) << 32) | (inc & 0xFFFFFFFF))


def _build_full_pool_fixture(
  n: int,
  *,
  run_id: str = "a" * 64,
  early_a2_submit_before_lrc: bool = False,
  multi_rs_head_lag: bool = False,
  word0_pre_edge_ggen: bool = True,
  n1_null_edges_owner: bool = True,
) -> dict[str, Any]:
  """Build an RTL-accurate streaming trace for N in {1, 2, 3, 4} using real repo bindings.

  Mirrors every P1 probe quirk:
    - w1_budget.tile_phase_open has phase_grant_mask == "0x0"; tile_phase_release has real mask.
    - edges.jsonl frame_write/frame_read omit frame_offset/length (resolved via local_req).
    - MULTI stall_and_am.preload_mac.bank logs RS-head 0 during C1 (bank 1); edges.compute has mt_index=4.
    - MULTI stall_and_am.am_drain.chain is None (joined via edges.D.logical_chain).
    - P1 word 0 on recycled fg0 logs pre-edge group_generation=1 then word 1 logs 2.
    - mfe_w6 submit logs pre-edge inc=0 while terminal_alloc & wait_release log inc=1.
  """
  if n == 1:
    slot_specs = [("A", 0, 1, "cu_v4_pipe3_s1_n1.yaml", [0])]
    layout = "1"
  elif n == 2:
    slot_specs = [("A", 0, 1, "cu_v4_pipe3_s1_n2.yaml", [0]), ("B", 1, 2, "cu_v4_pipe3_s1_n2.yaml", [1])]
    layout = "1+1"
  elif n == 3:
    slot_specs = [("A", 0, 1, "cu_v4_pipe3_s2_n3.yaml", [0, 1]), ("B", 1, 2, "cu_v4_pipe3_s1_n3.yaml", [2])]
    layout = "2+1"
  else:
    slot_specs = [
      ("A", 0, 1, "cu_v4_pipe3_s2_n4.yaml", [0, 1]),
      ("B", 1, 2, "cu_v4_pipe3_s2_n4.yaml", [2, 3]),
    ]
    layout = "2+2"

  policies_by_slot: dict[str, dict[str, Any]] = {}
  slot_by_owner: dict[tuple[int, int], str] = {}
  output_ready_by_owner: dict[tuple[int, int], int] = {}

  w1_rows: list[dict[str, Any]] = []
  mfe_rows: list[dict[str, Any]] = []
  uce_rows: list[dict[str, Any]] = []
  w4_rows: list[dict[str, Any]] = []
  edges_by_edge: dict[int, list[dict[str, Any]]] = {}
  stall_rows: list[dict[str, Any]] = []

  def _ensure_edge_rows(edge: int) -> list[dict[str, Any]]:
    if edge not in edges_by_edge:
      rows_e: list[dict[str, Any]] = []
      for inst in range(n):
        rows_e.append(
          {
            "run": run_id,
            "edge": edge,
            "instance": inst,
            "owner": None,
            "phase_generation": None,
            "entries": [],
            "transport": [],
            "L": [],
            "operand": [],
            "compute": [],
            "D": [],
          }
        )
      edges_by_edge[edge] = rows_e
    return edges_by_edge[edge]

  def _add_transport(edge: int, item: dict[str, Any]) -> None:
    _ensure_edge_rows(edge)[0]["transport"].append(item)

  for slot_name, ctx, gen, bfile, insts in slot_specs:
    pol = _load_binding(bfile)["manifest_kernel"]["setup_policy"]
    policies_by_slot[slot_name] = pol
    own_key = (ctx, gen)
    slot_by_owner[own_key] = slot_name
    own_obj = _mk_owner(ctx, gen)
    mask = sum(1 << i for i in insts)
    is_s2 = len(insts) == 2

    # Phase grant (t_open=10, t_rel=120) -> shared window across all owners is [11, 120].
    w1_rows.append(
      {
        "run": run_id,
        "edge": 10,
        "event_kind": "tile_phase_open",
        "owner": own_obj,
        "ticket_key": "0x1",
        "phase_grant_mask": "0x0",  # P1 pre-edge quirk!
      }
    )
    w1_rows.append(
      {
        "run": run_id,
        "edge": 120,
        "event_kind": "tile_phase_release",
        "owner": own_obj,
        "ticket_key": "0x1",
        "phase_grant_mask": hex(mask),
      }
    )
    if n > 1:
      mapping = [0, 0]
      for lslot, pinst in enumerate(insts):
        mapping[lslot] = 1 << pinst
      _ensure_edge_rows(10)[insts[0]]["entries"].append(
        {"stage": "phase_open", "owner": own_obj, "mapping": mapping, "grant_generation": 1}
      )

    # Frame offsets for A0/A1/A2 and Y0/Y1/Y2 (slot 0 of this owner).
    y0_foff = 12288 if is_s2 else 6144
    a0_txn = 0x10 + ctx * 0x10
    a1_txn = a0_txn + 1
    a2_txn = a0_txn + 2
    y0_txn = a0_txn + 3
    y2_txn = a0_txn + 4
    a0_ev = 7 if is_s2 else 0
    a1_ev = 7 if is_s2 else 4
    a2_ev = 7
    y0_ev = 9 if is_s2 else 10
    y2_ev = 9 if is_s2 else 12

    # Inbound A0 @ 0:1024 (edges 5..8)
    mfe_rows.extend(
      [
        {
          "run": run_id,
          "edge": 5,
          "owner": own_obj,
          "event_kind": "submit",
          "direction": "inbound",
          "txn_id": hex(a0_txn),
          "frame_offset": 0,
          "l2_offset": 0,
          "byte_length": 1024,
          "terminal_id": _pack_ev(a0_ev, 0),
        },
        {
          "run": run_id,
          "edge": 5,
          "owner": own_obj,
          "event_kind": "terminal_alloc",
          "direction": "control",
          "txn_id": hex(a0_txn),
          "terminal_id": _pack_ev(a0_ev, 1),
        },
        {
          "run": run_id,
          "edge": 8,
          "owner": own_obj,
          "event_kind": "local_close",
          "direction": "inbound",
          "txn_id": hex(a0_txn),
        },
      ]
    )

    # Inbound A1 @ 1024:1024 (edges 20..26): overlaps A0 preload read at edge 22 AND C0 MAC at edge 22!
    mfe_rows.extend(
      [
        {
          "run": run_id,
          "edge": 20,
          "owner": own_obj,
          "event_kind": "submit",
          "direction": "inbound",
          "txn_id": hex(a1_txn),
          "frame_offset": 1024,
          "l2_offset": 1024,
          "byte_length": 1024,
          "terminal_id": _pack_ev(a1_ev, 1 if is_s2 else 0),
        },
        {
          "run": run_id,
          "edge": 26,
          "owner": own_obj,
          "event_kind": "local_close",
          "direction": "inbound",
          "txn_id": hex(a1_txn),
        },
      ]
    )
    _add_transport(
      21,
      {
        "stage": "local_req",
        "ctx_slot": ctx,
        "ctx_generation": gen,
        "move_key": a1_txn,
        "segment": 0,
        "inbound": 1,
        "frame_offset": 1024,
        "length": 1024,
      },
    )
    _add_transport(
      22,
      {
        "stage": "frame_write",
        "ctx_slot": ctx,
        "ctx_generation": gen,
        "move_key": a1_txn,
        "segment": 0,
        "inbound": 1,
      },
    )
    _add_transport(
      25,
      {
        "stage": "local_rsp",
        "ctx_slot": ctx,
        "ctx_generation": gen,
        "move_key": a1_txn,
        "segment": 0,
        "inbound": 1,
      },
    )

    # A0 preload read at edge 22 (disjoint span 0..32) + last_reader_close at edge 28.
    w4_rows.append(
      {
        "run": run_id,
        "edge": 22,
        "owner": own_obj,
        "path_kind": "vec_rsp",
        "req_id": "0x100",
        "addr": 0x10000,
        "byte_mask": "0xffffffff",
        "byte_enable": "0x0",
        "visible": 0,
        "producer_kind": "external_move",
        "source_lock_id": 0,
        "move_txn": hex(a0_txn),
        "last_reader_close": 0,
      }
    )
    w4_rows.append(
      {
        "run": run_id,
        "edge": 28,
        "owner": own_obj,
        "path_kind": "vec_rsp",
        "req_id": "0x200",
        "addr": 0x103E0,
        "byte_mask": "0xffffffff",
        "byte_enable": "0x0",
        "visible": 0,
        "producer_kind": "external_move",
        "source_lock_id": 0,
        "move_txn": hex(a0_txn),
        "last_reader_close": 1,
      }
    )

    # A2 refill reusing A0 @ 0:1024 (WAR guarded after lrc=28; optionally submitted early at 27!).
    a2_sub = 27 if early_a2_submit_before_lrc else 30
    mfe_rows.extend(
      [
        {
          "run": run_id,
          "edge": a2_sub,
          "owner": own_obj,
          "event_kind": "submit",
          "direction": "inbound",
          "txn_id": hex(a2_txn),
          "frame_offset": 0,
          "l2_offset": 2048,
          "byte_length": 1024,
          "terminal_id": _pack_ev(a2_ev, 2 if is_s2 else 0),
        },
        {
          "run": run_id,
          "edge": 34,
          "owner": own_obj,
          "event_kind": "local_close",
          "direction": "inbound",
          "txn_id": hex(a2_txn),
        },
      ]
    )
    _add_transport(
      31,
      {
        "stage": "local_req",
        "ctx_slot": ctx,
        "ctx_generation": gen,
        "move_key": a2_txn,
        "segment": 0,
        "inbound": 1,
        "frame_offset": 0,
        "length": 1024,
      },
    )
    _add_transport(
      32,
      {
        "stage": "frame_write",
        "ctx_slot": ctx,
        "ctx_generation": gen,
        "move_key": a2_txn,
        "segment": 0,
        "inbound": 1,
      },
    )
    _add_transport(
      33,
      {
        "stage": "local_rsp",
        "ctx_slot": ctx,
        "ctx_generation": gen,
        "move_key": a2_txn,
        "segment": 0,
        "inbound": 1,
      },
    )

    # Per-slot chains: C0/C1/C2 on insts[0] (and C3/C4/C5 on insts[1] if s2).
    chain_actions = [a for a in pol["actions"] if a["kind"] == "chain"]
    for lslot, pinst in enumerate(insts):
      c0 = lslot * 3 + 0
      c1 = lslot * 3 + 1
      c2 = lslot * 3 + 2
      c0_ev = int(chain_actions[c0]["event"])
      c1_ev = int(chain_actions[c1]["event"])
      c2_ev = int(chain_actions[c2]["event"])
      fg0 = int(pol["chains"][c0]["first_group"])
      fg1 = int(pol["chains"][c1]["first_group"])
      fg2 = int(pol["chains"][c2]["first_group"])

      # Open C0 (edge 15), C1 (edge 16), C2 (edge 65 > C0 wait_release=62!).
      for ch_o, eo in ((c0, 15), (c1, 16), (c2, 65)):
        er = _ensure_edge_rows(eo)[pinst]
        if n > 1 or not n1_null_edges_owner:
          er["owner"] = own_obj
          er["phase_generation"] = 1
        er["entries"].append({"stage": "chain_open", "owner": own_obj, "logical_chain": ch_o})

      # Edge 22: C0 L (fg0, gen 1) + C0 MAC (overlaps A1 inbound MFE at edge 22!).
      er22 = _ensure_edge_rows(22)[pinst]
      if n > 1:
        er22["owner"] = own_obj
        er22["phase_generation"] = 1
        er22["L"].append(
          {
            "ctx_slot": ctx,
            "ctx_generation": gen,
            "block": c0,
            "operand_group": fg0,
            "phase_generation": 1,
            "fragment": {"slice_index": 0},
          }
        )
        er22["compute"].append({"valid_lanes": 16, "mt_index": 0})
      else:
        er22["compute"].append({"valid_lanes": 16, "mt_index": 0})
      stall_rows.extend(
        [
          {
            "run": run_id,
            "edge": 22,
            "instance": pinst,
            "owner": own_obj,
            "source_delivery_kind": "preload_l_write",
            "stall_bits": "0x0",
            "chain": c0,
            "operand_group": fg0,
            "group_generation": 1,
            "row_index": 0,
          },
          {
            "run": run_id,
            "edge": 22,
            "instance": pinst,
            "owner": own_obj,
            "source_delivery_kind": "preload_mac",
            "stall_bits": "0x0",
            "chain": c0,
            "operand_group": fg0,
            "group_generation": "0x1",
            "bank": 0,
            "active_mask": "0xffff",
            "effective_work": 16,
          },
        ]
      )
      # Edge 35: C0 operand release (so fg0 is free before C2 L at edge 45!).
      if n > 1:
        er35 = _ensure_edge_rows(35)[pinst]
        er35["owner"] = own_obj
        er35["phase_generation"] = 1
        er35["operand"].append(
          {
            "stage": "release",
            "ctx_slot": ctx,
            "ctx_generation": gen,
            "block": c0,
            "operand_group": fg0,
            "fragment": {"slice_index": 0},
            "tag": 1,
          }
        )

      # Edge 40: C1 L (fg1, gen 1).
      er40 = _ensure_edge_rows(40)[pinst]
      if n > 1:
        er40["owner"] = own_obj
        er40["phase_generation"] = 1
        er40["L"].append(
          {
            "ctx_slot": ctx,
            "ctx_generation": gen,
            "block": c1,
            "operand_group": fg1,
            "phase_generation": 1,
            "fragment": {"slice_index": 0},
          }
        )
      stall_rows.append(
        {
          "run": run_id,
          "edge": 40,
          "instance": pinst,
          "owner": own_obj,
          "source_delivery_kind": "preload_l_write",
          "stall_bits": "0x0",
          "chain": c1,
          "operand_group": fg1,
          "group_generation": 1,
          "row_index": 0,
        }
      )

      # Edge 45 (word 0) & Edge 46 (word 1): TRIPLE L(C2, fg2) ∩ M(C1, AM1, fg1) ∩ D(C0, AM0)!
      # Word 0 exercises BLOCKER-3c pre-edge group_generation=1; word 1 reaches generation=2!
      for e_tr, w_idx, ggen_val in ((45, 0, 1 if word0_pre_edge_ggen else 2), (46, 1, 2)):
        er_tr = _ensure_edge_rows(e_tr)[pinst]
        if n > 1:
          er_tr["owner"] = own_obj
          er_tr["phase_generation"] = 1
          er_tr["L"].append(
            {
              "ctx_slot": ctx,
              "ctx_generation": gen,
              "block": c2,
              "operand_group": fg2,
              "phase_generation": 1,
              "fragment": {"slice_index": 0},
            }
          )
          er_tr["compute"].append({"valid_lanes": 16, "mt_index": 4})  # bank 1!
          er_tr["D"].append({"logical_chain": c0, "am_bank": 0})
        else:
          er_tr["compute"].append({"valid_lanes": 16, "mt_index": 4})  # bank 1!
        stall_rows.extend(
          [
            {
              "run": run_id,
              "edge": e_tr,
              "instance": pinst,
              "owner": own_obj,
              "source_delivery_kind": "preload_l_write",
              "stall_bits": "0x0",
              "chain": c2,
              "operand_group": fg2,
              "group_generation": ggen_val,
              "row_index": w_idx,
            },
            {
              "run": run_id,
              "edge": e_tr,
              "instance": pinst,
              "owner": own_obj,
              "source_delivery_kind": "preload_mac",
              "stall_bits": "0x0",
              "chain": c1,
              "operand_group": fg1,
              "group_generation": "0x1",
              "bank": 0 if (n > 1 and multi_rs_head_lag) else 1,  # BLOCKER-3a RS-head lag!
              "active_mask": "0xffff",
              "effective_work": 16,
            },
            {
              "run": run_id,
              "edge": e_tr,
              "instance": pinst,
              "owner": own_obj,
              "source_delivery_kind": "am_drain",
              "stall_bits": "0x0",
              "chain": c0,
              "bank": 0,
            },
          ]
        )

      # Edge 60/62: C0 END/wait; Edge 90/92: C1 END/wait; Edge 105/107: C2 END/wait.
      for ch_e, ev_e, e_ret, e_w in ((c0, c0_ev, 60, 62), (c1, c1_ev, 90, 92), (c2, c2_ev, 105, 107)):
        insn_end = 0x7D905073 | ((ch_e & 0x1F) << 15)
        uce_rows.append(
          {"run": run_id, "edge": e_ret, "owner": own_obj, "stage": "retire", "insn_word": hex(insn_end)}
        )
        mfe_rows.append(
          {
            "run": run_id,
            "edge": e_w,
            "owner": own_obj,
            "event_kind": "wait_release",
            "direction": "control",
            "w6_state": 1,
            "wait_event": _pack_ev(ev_e, 1),
          }
        )

      # Edge 75: C2 MAC on AM0 (overlaps outbound Y0 frame_read at edge 75!).
      er75 = _ensure_edge_rows(75)[pinst]
      if n > 1:
        er75["owner"] = own_obj
        er75["phase_generation"] = 1
        er75["compute"].append({"valid_lanes": 16, "mt_index": 0})
      else:
        er75["compute"].append({"valid_lanes": 16, "mt_index": 0})
      stall_rows.append(
        {
          "run": run_id,
          "edge": 75,
          "instance": pinst,
          "owner": own_obj,
          "source_delivery_kind": "preload_mac",
          "stall_bits": "0x0",
          "chain": c2,
          "operand_group": fg2,
          "group_generation": "0x2",
          "bank": 0,
          "active_mask": "0xffff",
          "effective_work": 16,
        }
      )

    # Y0 visible store @ edge 55 (< Y0 submit=64), Y0 outbound frame_read @ 75 (overlaps C2 MAC!),
    # Y0 local_close @ 78, Y0 remote_write_ack @ 82, Y0 wait_release @ 94 (inc=1 via terminal_alloc!).
    w4_rows.extend(
      [
        {
          "run": run_id,
          "edge": 54,
          "owner": own_obj,
          "path_kind": "vec_req",
          "req_id": "0x500",
          "addr": 0x10000 + y0_foff,
          "byte_mask": "0xffffffff",
          "byte_enable": "0xffffffff",
        },
        {
          "run": run_id,
          "edge": 55,
          "owner": own_obj,
          "path_kind": "vec_rsp",
          "req_id": "0x500",
          "addr": 0x10000 + y0_foff,
          "byte_mask": "0xffffffff",
          "byte_enable": "0x0",
          "visible": 1,
        },
      ]
    )
    mfe_rows.extend(
      [
        {
          "run": run_id,
          "edge": 64,
          "owner": own_obj,
          "event_kind": "submit",
          "direction": "outbound",
          "txn_id": hex(y0_txn),
          "frame_offset": y0_foff,
          "l2_offset": 0,
          "byte_length": 512,
          "terminal_id": _pack_ev(y0_ev, 0),  # Pre-edge inc=0 on submit!
        },
        {
          "run": run_id,
          "edge": 64,
          "owner": own_obj,
          "event_kind": "terminal_alloc",
          "direction": "control",
          "txn_id": hex(y0_txn),
          "terminal_id": _pack_ev(y0_ev, 1),  # Post-alloc inc=1!
        },
        {
          "run": run_id,
          "edge": 78,
          "owner": own_obj,
          "event_kind": "local_close",
          "direction": "outbound",
          "txn_id": hex(y0_txn),
        },
        {
          "run": run_id,
          "edge": 82,
          "owner": own_obj,
          "event_kind": "remote_write_ack",
          "direction": "outbound",
          "txn_id": hex(y0_txn),
          "remote_ack": 1,
        },
        {
          "run": run_id,
          "edge": 94,
          "owner": own_obj,
          "event_kind": "wait_release",
          "direction": "control",
          "w6_state": 1,
          "wait_event": _pack_ev(y0_ev, 1),
        },
      ]
    )
    _add_transport(
      70,
      {
        "stage": "local_req",
        "ctx_slot": ctx,
        "ctx_generation": gen,
        "move_key": y0_txn,
        "segment": 0,
        "inbound": 0,
        "frame_offset": y0_foff,
        "length": 512,
      },
    )
    _add_transport(
      75,
      {
        "stage": "frame_read",
        "ctx_slot": ctx,
        "ctx_generation": gen,
        "move_key": y0_txn,
        "segment": 0,
        "inbound": 0,
      },
    )
    _add_transport(
      77,
      {
        "stage": "local_rsp",
        "ctx_slot": ctx,
        "ctx_generation": gen,
        "move_key": y0_txn,
        "segment": 0,
        "inbound": 0,
      },
    )

    # Y2 reuses Y0 L1 buffer at edge 98 (> Y0 wait_release=94!), submits 108, acks 112,
    # waits 114, OUTPUT_READY at 118.
    w4_rows.extend(
      [
        {
          "run": run_id,
          "edge": 97,
          "owner": own_obj,
          "path_kind": "vec_req",
          "req_id": "0x600",
          "addr": 0x10000 + y0_foff,
          "byte_mask": "0xffffffff",
          "byte_enable": "0xffffffff",
        },
        {
          "run": run_id,
          "edge": 98,
          "owner": own_obj,
          "path_kind": "vec_rsp",
          "req_id": "0x600",
          "addr": 0x10000 + y0_foff,
          "byte_mask": "0xffffffff",
          "byte_enable": "0x0",
          "visible": 1,
        },
      ]
    )
    mfe_rows.extend(
      [
        {
          "run": run_id,
          "edge": 108,
          "owner": own_obj,
          "event_kind": "submit",
          "direction": "outbound",
          "txn_id": hex(y2_txn),
          "frame_offset": y0_foff,
          "l2_offset": 1024,
          "byte_length": 512,
          "terminal_id": _pack_ev(y2_ev, 1 if is_s2 else 0),
        },
        {
          "run": run_id,
          "edge": 108,
          "owner": own_obj,
          "event_kind": "terminal_alloc",
          "direction": "control",
          "txn_id": hex(y2_txn),
          "terminal_id": _pack_ev(y2_ev, 2 if is_s2 else 1),
        },
        {
          "run": run_id,
          "edge": 110,
          "owner": own_obj,
          "event_kind": "local_close",
          "direction": "outbound",
          "txn_id": hex(y2_txn),
        },
        {
          "run": run_id,
          "edge": 112,
          "owner": own_obj,
          "event_kind": "remote_write_ack",
          "direction": "outbound",
          "txn_id": hex(y2_txn),
          "remote_ack": 1,
        },
        {
          "run": run_id,
          "edge": 114,
          "owner": own_obj,
          "event_kind": "wait_release",
          "direction": "control",
          "w6_state": 1,
          "wait_event": _pack_ev(y2_ev, 2 if is_s2 else 1),
        },
      ]
    )
    output_ready_by_owner[own_key] = 118

  edges_rows: list[dict[str, Any]] = []
  for e in sorted(edges_by_edge):
    edges_rows.extend(edges_by_edge[e])
  stall_rows.sort(key=lambda r: (int(r["edge"]), int(r["instance"])))
  w1_rows.sort(key=lambda r: int(r["edge"]))
  mfe_rows.sort(key=lambda r: int(r["edge"]))
  w4_rows.sort(key=lambda r: int(r["edge"]))
  uce_rows.sort(key=lambda r: int(r["edge"]))

  return {
    "instances": n,
    "policies_by_slot": policies_by_slot,
    "slot_by_owner": slot_by_owner,
    "edges_rows": edges_rows,
    "stall_rows": stall_rows,
    "w4_rows": w4_rows,
    "mfe_rows": mfe_rows,
    "w1_rows": w1_rows,
    "uce_rows": uce_rows,
    "expected_run": run_id,
    "output_ready_by_owner": output_ready_by_owner,
    "pool_layout": layout,
  }


def _run_diag(fx: dict[str, Any]) -> dict[str, Any]:
  return cu_pipeline_check.v4_diagnose_full_pool_streams(**fx)


# ---------------------------------------------------------------------------
# 3. Positive Full-Pool & P1 Probe Fidelity Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("n", [1, 2, 3, 4])
def test_v4_22_positive_full_pool_and_probe_fidelity(n: int) -> None:
  fx = _build_full_pool_fixture(
    n,
    early_a2_submit_before_lrc=True,  # Hardware source-lock WAR allows submit <= lrc < frame_write!
    multi_rs_head_lag=False,
    word0_pre_edge_ggen=True,
    n1_null_edges_owner=True,
  )
  rep = _run_diag(fx)
  assert rep["integrity_verdict"] == "PASS"
  assert rep["capability_verdict"] == "PASS", rep
  assert rep["missing_instances"] == []
  assert rep["blockers_for_v4_24"] == []
  assert rep["shared_full_pool_grant_window"] == [[11, 120]]
  assert rep["level1_input_double_buffer"]["verdict"] == "PASS"
  assert rep["bidirectional_mfe"]["verdict"] == "PASS"
  assert rep["per_instance_md"]["verdict"] == "PASS"
  assert rep["per_instance_triple_lmd"]["verdict"] == "PASS"
  assert len(rep["level1_input_double_buffer"]["half_reuse_war_checks"]) >= 1
  assert len(rep["bidirectional_mfe"]["y_reuse_checks"]) >= 1
  for inst in range(n):
    ir = rep["per_instance_triple_lmd"]["by_instance"][str(inst)]
    assert ir["per_instance_verdict"] == "PASS"
    assert ir["observed_banks"] == [0, 1]
    assert ir["early_preload_before_open"] is True
    assert ir["am0_reopen_safe"] is True
    assert ir["triple_lmd_in_shared_window_edges"] == [45, 46]
    assert ir["max_group_generation"]["g0"] == 2


# ---------------------------------------------------------------------------
# 4. All 20+ Traceability Counterexamples & Anti-Forgery Controls
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("n", [1, 3])
def test_v4_22_ce_adjacent_edges_lm_then_md_stitched(n: int) -> None:
  fx = _build_full_pool_fixture(n)
  # Remove D on edge 45 and L on edge 46 -> edge 45 has L∩M only, edge 46 has M∩D only!
  fx["stall_rows"] = [
    r
    for r in fx["stall_rows"]
    if not (
      (r["edge"] == 45 and r["source_delivery_kind"] == "am_drain")
      or (r["edge"] == 46 and r["source_delivery_kind"] == "preload_l_write")
    )
  ]
  for r in fx["edges_rows"]:
    if r["edge"] == 45:
      r["D"] = []
    elif r["edge"] == 46:
      r["L"] = []
  rep = _run_diag(fx)
  assert rep["integrity_verdict"] == "PASS"
  assert rep["capability_verdict"] == "FAIL"
  assert rep["missing_instances"] == list(range(n))
  ir0 = rep["per_instance_triple_lmd"]["by_instance"]["0"]
  assert ir0["triple_lmd_edges"] == []
  assert (45, 46) in ir0["stitched_adjacent_pairs"]
  assert "adjacent_edges_LM_then_MD_stitched_only" in ir0["gap_diagnosis"]["reasons"]


def test_v4_22_ce_cross_instance_lmd_and_md_stitching() -> None:
  # N=2: strip L from inst 1 and M+D from inst 0 on edges 45..46 -> cross-instance L/M/D never merges!
  fx = _build_full_pool_fixture(2)
  fx["stall_rows"] = [
    r
    for r in fx["stall_rows"]
    if not (
      r["edge"] in (45, 46)
      and (
        (r["instance"] == 0 and r["source_delivery_kind"] in ("preload_mac", "am_drain"))
        or (r["instance"] == 1 and r["source_delivery_kind"] == "preload_l_write")
      )
    )
  ]
  for r in fx["edges_rows"]:
    if r["edge"] in (45, 46) and r["instance"] == 1:
      r["L"] = []
    if r["edge"] in (45, 46) and r["instance"] == 0:
      r["compute"] = []
      r["D"] = []
  rep = _run_diag(fx)
  assert rep["capability_verdict"] == "FAIL"
  assert rep["missing_instances"] == [0, 1]
  assert rep["per_instance_triple_lmd"]["by_instance"]["0"]["triple_lmd_edges"] == []
  assert rep["per_instance_triple_lmd"]["by_instance"]["1"]["triple_lmd_edges"] == []

  # Cross-instance M∩D substituted: M only on inst 0, D only on inst 1 -> md_edges empty on both!
  fx2 = _build_full_pool_fixture(2)
  fx2["stall_rows"] = [
    r
    for r in fx2["stall_rows"]
    if not (
      r["edge"] in (45, 46)
      and (
        (r["instance"] == 0 and r["source_delivery_kind"] == "am_drain")
        or (r["instance"] == 1 and r["source_delivery_kind"] == "preload_mac")
      )
    )
  ]
  for r in fx2["edges_rows"]:
    if r["edge"] in (45, 46) and r["instance"] == 0:
      r["D"] = []
    if r["edge"] in (45, 46) and r["instance"] == 1:
      r["compute"] = []
  rep2 = _run_diag(fx2)
  assert rep2["per_instance_md"]["verdict"] == "FAIL"
  assert rep2["per_instance_md"]["by_instance"]["0"]["md_edges"] == []
  assert rep2["per_instance_md"]["by_instance"]["1"]["md_edges"] == []


def test_v4_22_ce_only_two_of_three_instances_hit_triple() -> None:
  fx = _build_full_pool_fixture(3)
  # Drop C2 L on instance 2 at edges 45..46 -> inst 0 & 1 pass, inst 2 misses!
  fx["stall_rows"] = [
    r
    for r in fx["stall_rows"]
    if not (r["edge"] in (45, 46) and r["instance"] == 2 and r["source_delivery_kind"] == "preload_l_write")
  ]
  for r in fx["edges_rows"]:
    if r["edge"] in (45, 46) and r["instance"] == 2:
      r["L"] = []
  rep = _run_diag(fx)
  assert rep["integrity_verdict"] == "PASS"
  assert rep["capability_verdict"] == "FAIL"
  assert rep["missing_instances"] == [2]
  assert rep["per_instance_triple_lmd"]["by_instance"]["0"]["per_instance_verdict"] == "PASS"
  assert rep["per_instance_triple_lmd"]["by_instance"]["1"]["per_instance_verdict"] == "PASS"
  assert rep["per_instance_triple_lmd"]["by_instance"]["2"]["per_instance_verdict"] == "FAIL"
  assert any(b.get("instance") == 2 for b in rep["blockers_for_v4_24"])


def test_v4_22_ce_integrity_and_forgery_rejections() -> None:
  # 1. inverted_first_group_misroute / group_forced_to_slice_mod_2
  fx = _build_full_pool_fixture(2)
  for r in fx["stall_rows"]:
    if r["edge"] == 40 and r["instance"] == 0:
      r["operand_group"] = 0  # C1 requires first_group=1!
  for r in fx["edges_rows"]:
    if r["edge"] == 40 and r["instance"] == 0:
      r["L"][0]["operand_group"] = 0
  with pytest.raises(CaptureError, match="operand_group"):
    _run_diag(fx)

  # 2a. delayed_last_consume_early_group_overwrite: C0 operand.release strictly AFTER C2 L (edge 50 > 45)!
  fx = _build_full_pool_fixture(2)
  for r in fx["edges_rows"]:
    if r["edge"] == 35 and r["instance"] == 0:
      r["operand"] = []
  fx["edges_rows"].extend(
    [
      {
        "run": fx["expected_run"],
        "edge": 50,
        "instance": 0,
        "owner": _mk_owner(0, 1),
        "phase_generation": 1,
        "entries": [],
        "transport": [],
        "L": [],
        "operand": [
          {
            "stage": "release",
            "ctx_slot": 0,
            "ctx_generation": 1,
            "block": 0,
            "operand_group": 0,
            "fragment": {"slice_index": 0},
            "tag": 1,
          }
        ],
        "compute": [],
        "D": [],
      },
      {
        "run": fx["expected_run"],
        "edge": 50,
        "instance": 1,
        "owner": None,
        "phase_generation": None,
        "entries": [],
        "transport": [],
        "L": [],
        "operand": [],
        "compute": [],
        "D": [],
      },
    ]
  )
  fx["edges_rows"].sort(key=lambda r: (int(r["edge"]), int(r["instance"])))
  with pytest.raises(CaptureError, match="delayed_last_consume_early_group_overwrite"):
    _run_diag(fx)

  # 2b. delayed_last_consume_early_group_overwrite: C0 operand.release completely omitted on MULTI!
  fx = _build_full_pool_fixture(2)
  for r in fx["edges_rows"]:
    if r["edge"] == 35 and r["instance"] == 0:
      r["operand"] = []
  with pytest.raises(CaptureError, match="delayed_last_consume_early_group_overwrite"):
    _run_diag(fx)

  # 2c. delayed_last_consume_early_group_overwrite on N=1: C0 last MAC occurs at/after C2 L overwrite!
  fx = _build_full_pool_fixture(1)
  fx["edges_rows"].append(
    {
      "run": fx["expected_run"],
      "edge": 50,
      "instance": 0,
      "owner": None,
      "phase_generation": None,
      "entries": [],
      "transport": [],
      "L": [],
      "operand": [],
      "compute": [{"valid_lanes": 16, "mt_index": 0}],
      "D": [],
    }
  )
  fx["edges_rows"].sort(key=lambda r: (int(r["edge"]), int(r["instance"])))
  fx["stall_rows"].append(
    {
      "run": fx["expected_run"],
      "edge": 50,
      "instance": 0,
      "owner": _mk_owner(0, 1),
      "source_delivery_kind": "preload_mac",
      "stall_bits": "0x0",
      "chain": 0,
      "operand_group": 0,
      "group_generation": "0x1",
      "bank": 0,
      "active_mask": "0xffff",
      "effective_work": 16,
    }
  )
  fx["stall_rows"].sort(key=lambda r: (int(r["edge"]), int(r["instance"])))
  with pytest.raises(CaptureError, match="delayed_last_consume_early_group_overwrite"):
    _run_diag(fx)

  # 3. wrong_generation_or_stale_row_counted_as_L (row_index=32 out of bounds)
  fx = _build_full_pool_fixture(2)
  for r in fx["stall_rows"]:
    if r["edge"] == 45 and r["instance"] == 0 and r["source_delivery_kind"] == "preload_l_write":
      r["row_index"] = 32
  with pytest.raises(CaptureError, match="wrong_generation_or_stale_row_counted_as_L"):
    _run_diag(fx)

  # 4. wrong_generation_or_stale_row_counted_as_L (word 1 ggen regresses to 1 instead of 2)
  fx = _build_full_pool_fixture(2)
  for r in fx["stall_rows"]:
    if r["edge"] == 46 and r["instance"] == 0 and r["source_delivery_kind"] == "preload_l_write":
      r["group_generation"] = 1
  with pytest.raises(CaptureError, match="wrong_generation_or_stale_row_counted_as_L"):
    _run_diag(fx)

  # 5. repeated_slice_advances_cursor (>16 words on same row_index)
  fx = _build_full_pool_fixture(1)
  base_l = next(
    r for r in fx["stall_rows"] if r["edge"] == 46 and r["source_delivery_kind"] == "preload_l_write"
  )
  for extra in range(17):
    dup = copy.deepcopy(base_l)
    dup["edge"] = 47 + extra
    dup["row_index"] = 1
    fx["stall_rows"].append(dup)
  fx["stall_rows"].sort(key=lambda r: int(r["edge"]))
  with pytest.raises(CaptureError, match="repeated_slice_advances_cursor"):
    _run_diag(fx)

  # 6. cross_task_or_cross_instance_triple_stitching (ctx1 row stamped on inst 0 owned by ctx0)
  fx = _build_full_pool_fixture(2)
  for r in fx["stall_rows"]:
    if r["edge"] == 45 and r["instance"] == 0 and r["source_delivery_kind"] == "preload_l_write":
      r["owner"] = _mk_owner(1, 2)
  with pytest.raises(CaptureError, match="cross_instance_or_cross_owner_stitching"):
    _run_diag(fx)

  # 7. separate_runs_stitched_into_full_pool
  fx = _build_full_pool_fixture(2)
  fx["stall_rows"][0]["run"] = "b" * 64
  with pytest.raises(CaptureError, match="separate_runs_stitched_into_full_pool"):
    _run_diag(fx)

  # 8. phase_release_mask_mismatch_mapping (edges phase_open mapping disagrees with release mask)
  fx = _build_full_pool_fixture(2)
  for r in fx["edges_rows"]:
    if r["edge"] == 10 and r["instance"] == 0:
      for ent in r["entries"]:
        if ent.get("stage") == "phase_open":
          ent["mapping"] = [3, 0]  # tile_phase_release logged 0x1, mapping claims 0x3!
  with pytest.raises(CaptureError, match="phase_release_mask_mismatch_mapping"):
    _run_diag(fx)

  # 9. half_reuse_before_last_read / alias_fails_to_wait (A2 frame_write at edge 27 <= lrc=28)
  fx = _build_full_pool_fixture(1)
  for r in fx["edges_rows"]:
    r["transport"] = [
      t for t in r["transport"] if not (t.get("stage") == "frame_write" and t.get("move_key") == 0x12)
    ]
  fx["edges_rows"].append(
    {
      "run": fx["expected_run"],
      "edge": 27,
      "instance": 0,
      "owner": None,
      "phase_generation": None,
      "entries": [],
      "transport": [
        {
          "stage": "local_req",
          "ctx_slot": 0,
          "ctx_generation": 1,
          "move_key": 0x12,
          "segment": 0,
          "inbound": 1,
          "frame_offset": 0,
          "length": 1024,
        },
        {
          "stage": "frame_write",
          "ctx_slot": 0,
          "ctx_generation": 1,
          "move_key": 0x12,
          "segment": 0,
          "inbound": 1,
        },
      ],
      "L": [],
      "operand": [],
      "compute": [],
      "D": [],
    }
  )
  fx["edges_rows"].sort(key=lambda r: int(r["edge"]))
  with pytest.raises(CaptureError, match="half_reuse_before_last_read"):
    _run_diag(fx)

  # 10. delayed_drain_c2_preempts_am0 (C2 chain_open at edge 46 <= C0 wait_release=62)
  fx = _build_full_pool_fixture(2)
  for r in fx["edges_rows"]:
    if r["edge"] == 65 and r["instance"] == 0:
      r["entries"] = [e for e in r["entries"] if e.get("stage") != "chain_open"]
  for r in fx["edges_rows"]:
    if r["edge"] == 46 and r["instance"] == 0:
      r["entries"].append({"stage": "chain_open", "owner": _mk_owner(0, 1), "logical_chain": 2})
  with pytest.raises(CaptureError, match="delayed_drain_c2_preempts_am0"):
    _run_diag(fx)

  # 11. delayed_final_ack_publishes_early (OUTPUT_READY=111 <= Y2 remote_write_ack=112)
  fx = _build_full_pool_fixture(1)
  fx["output_ready_by_owner"][(0, 1)] = 111
  with pytest.raises(CaptureError, match="delayed_final_ack_publishes_early"):
    _run_diag(fx)

  # 12. y_reuse_before_wait_release (Y2 store at edge 93 <= Y0 wait_release=94)
  fx = _build_full_pool_fixture(1)
  for r in fx["w4_rows"]:
    if r["req_id"] == "0x600" and r["path_kind"] == "vec_rsp":
      r["edge"] = 93
  fx["w4_rows"].sort(key=lambda r: int(r["edge"]))
  with pytest.raises(CaptureError, match="y_reuse_before_wait_release"):
    _run_diag(fx)

  # 13. n1_wrong_bank_return (N=1 preload_mac bank=0 for C1 policy bank=1)
  fx = _build_full_pool_fixture(1)
  for r in fx["stall_rows"]:
    if r["edge"] == 45 and r["source_delivery_kind"] == "preload_mac":
      r["bank"] = 0
  with pytest.raises(CaptureError, match="return_routed_to_wrong_bank"):
    _run_diag(fx)

  # 14. MULTI edges.D am_bank mismatch against stall_and_am.bank (CONCERN-1)
  fx = _build_full_pool_fixture(2)
  for r in fx["edges_rows"]:
    if r["edge"] == 45 and r["instance"] == 0:
      r["D"][0]["am_bank"] = 1
  with pytest.raises(CaptureError, match="MULTI am_drain bank mismatch"):
    _run_diag(fx)

  # 15. Missing edges.phase_open fails closed on MULTI (CONCERN-2.1)
  fx = _build_full_pool_fixture(2)
  for r in fx["edges_rows"]:
    if r["edge"] == 10 and r["instance"] == 0:
      r["entries"] = [e for e in r["entries"] if e.get("stage") != "phase_open"]
  with pytest.raises(CaptureError, match="phase_release_mask_mismatch_mapping"):
    _run_diag(fx)

  # 16. Missing edges.L on MULTI preload_l_write fails closed (CONCERN-2.2)
  fx = _build_full_pool_fixture(2)
  for r in fx["edges_rows"]:
    if r["edge"] == 45 and r["instance"] == 0:
      r["L"] = []
  with pytest.raises(CaptureError, match="stall_and_am/edges L parity mismatch"):
    _run_diag(fx)

  # 17. Forged initial group_generation=2 on first preload_l_write rejected (CONCERN-2.3)
  fx = _build_full_pool_fixture(2)
  for r in fx["stall_rows"]:
    if r["edge"] == 22 and r["instance"] == 0 and r["source_delivery_kind"] == "preload_l_write":
      r["group_generation"] = 2
  with pytest.raises(CaptureError, match="wrong_generation_or_stale_row_counted_as_L"):
    _run_diag(fx)

  # 18. Wrong operand_group on preload_mac with group_generation > 0 rejected (CONCERN-2.4)
  fx = _build_full_pool_fixture(2)
  for r in fx["stall_rows"]:
    if r["edge"] == 45 and r["instance"] == 0 and r["source_delivery_kind"] == "preload_mac":
      r["operand_group"] = 0  # C1 requires first_group=1!
  with pytest.raises(CaptureError, match="operand_group"):
    _run_diag(fx)

  # 19. Missing remote_write_ack on outbound Y fails closed (CONCERN-2.5)
  fx = _build_full_pool_fixture(1)
  fx["mfe_rows"] = [r for r in fx["mfe_rows"] if r.get("event_kind") != "remote_write_ack"]
  with pytest.raises(CaptureError, match="y_visible_violation"):
    _run_diag(fx)

  # 20. end_scope_violation: last related Y store visible at/after chain END retire (CONCERN-2.5)
  fx = _build_full_pool_fixture(1)
  for r in fx["uce_rows"]:
    if r["edge"] == 60:
      r["edge"] = 55  # <= Y0 last_visible_store=55!
  fx["uce_rows"].sort(key=lambda r: int(r["edge"]))
  with pytest.raises(CaptureError, match="end_scope_violation"):
    _run_diag(fx)


def test_v4_22_ce_shared_window_outbound_forgery_and_zero_cancel() -> None:
  # 1. triple_outside_shared_full_pool_grant_window (disjoint grant windows on N=2 -> shared=[])
  fx = _build_full_pool_fixture(2)
  # Shift ctx1 grant to (130, 200] so ctx0 (10, 120] and ctx1 (130, 200] never overlap.
  for r in fx["w1_rows"]:
    if r["owner"]["ctx_slot"] == 1:
      r["edge"] = 130 if r["event_kind"] == "tile_phase_open" else 200
  # Shift all ctx1 stall_and_am / edges activity inside (130, 200] so integrity holds!
  for r in fx["stall_rows"]:
    if r["instance"] == 1:
      r["edge"] += 120
  for r in fx["edges_rows"]:
    if r["instance"] == 1 and r["edge"] >= 10:
      r["owner"] = None
      r["phase_generation"] = None
      r["entries"] = []
      r["L"] = []
      r["operand"] = []
      r["compute"] = []
      r["D"] = []
  # Re-create paired inst 0/1 edge rows for shifted ctx1 phase_open (130), release (155), and activity.
  by_e = {r["edge"] for r in fx["edges_rows"]}

  def _add_shifted_pair(edge_i: int, *, owned: bool = True) -> dict[str, Any]:
    by_e.add(edge_i)
    fx["edges_rows"].append(
      {
        "run": fx["expected_run"],
        "edge": edge_i,
        "instance": 0,
        "owner": None,
        "phase_generation": None,
        "entries": [],
        "transport": [],
        "L": [],
        "operand": [],
        "compute": [],
        "D": [],
      }
    )
    er1_new: dict[str, Any] = {
      "run": fx["expected_run"],
      "edge": edge_i,
      "instance": 1,
      "owner": _mk_owner(1, 2) if owned else None,
      "phase_generation": 1 if owned else None,
      "entries": [],
      "transport": [],
      "L": [],
      "operand": [],
      "compute": [],
      "D": [],
    }
    fx["edges_rows"].append(er1_new)
    return er1_new

  _add_shifted_pair(130, owned=False)["entries"].append(
    {"stage": "phase_open", "owner": _mk_owner(1, 2), "mapping": [0, 2], "grant_generation": 1}
  )
  _add_shifted_pair(155)["operand"].append(
    {
      "stage": "release",
      "ctx_slot": 1,
      "ctx_generation": 2,
      "block": 0,
      "operand_group": 0,
      "fragment": {"slice_index": 0},
      "tag": 1,
    }
  )
  for r in list(fx["stall_rows"]):
    if r["instance"] == 1 and r["edge"] not in by_e:
      er1 = _add_shifted_pair(r["edge"])
      if r["edge"] == 142:
        er1["L"].append(
          {
            "ctx_slot": 1,
            "ctx_generation": 2,
            "block": 0,
            "operand_group": 0,
            "phase_generation": 1,
            "fragment": {"slice_index": 0},
          }
        )
        er1["compute"].append({"valid_lanes": 16, "mt_index": 0})
      elif r["edge"] == 160:
        er1["L"].append(
          {
            "ctx_slot": 1,
            "ctx_generation": 2,
            "block": 1,
            "operand_group": 1,
            "phase_generation": 1,
            "fragment": {"slice_index": 0},
          }
        )
      elif r["edge"] in (165, 166):
        er1["L"].append(
          {
            "ctx_slot": 1,
            "ctx_generation": 2,
            "block": 2,
            "operand_group": 0,
            "phase_generation": 1,
            "fragment": {"slice_index": 0},
          }
        )
        er1["compute"].append({"valid_lanes": 16, "mt_index": 4})
        er1["D"].append({"logical_chain": 0, "am_bank": 0})
      elif r["edge"] == 195:
        er1["compute"].append({"valid_lanes": 16, "mt_index": 0})
  fx["edges_rows"].sort(key=lambda r: (int(r["edge"]), int(r["instance"])))
  fx["stall_rows"].sort(key=lambda r: (int(r["edge"]), int(r["instance"])))
  fx["w1_rows"].sort(key=lambda r: int(r["edge"]))
  rep = _run_diag(fx)
  assert rep["shared_full_pool_grant_window"] == []
  assert rep["capability_verdict"] == "FAIL"
  assert (
    "empty_shared_full_pool_grant_window"
    in (rep["per_instance_triple_lmd"]["by_instance"]["0"]["gap_diagnosis"]["reasons"])
  )

  # 2. outbound_active_window_without_frame_read (CONCERN-1: auxiliary active window NEVER passes AT-05!)
  fx = _build_full_pool_fixture(1)
  for r in fx["edges_rows"]:
    r["transport"] = [t for t in r["transport"] if t.get("stage") != "frame_read"]
  rep = _run_diag(fx)
  assert rep["integrity_verdict"] == "PASS"
  assert rep["bidirectional_mfe"]["outbound_frame_read_vs_mac_edges"] == {}
  assert len(rep["bidirectional_mfe"]["outbound_active_vs_mac_edges_auxiliary"]) > 0
  assert rep["bidirectional_mfe"]["verdict"] == "FAIL"
  assert rep["capability_verdict"] == "FAIL"

  # 3. zero_mask_or_cancelled_mac_counted (active_mask=0 / effective_work=0 MUST NOT count as M)
  fx = _build_full_pool_fixture(1)
  for r in fx["stall_rows"]:
    if r["edge"] in (45, 46) and r["source_delivery_kind"] == "preload_mac":
      r["active_mask"] = "0x0"
      r["effective_work"] = 0
  for r in fx["edges_rows"]:
    if r["edge"] in (45, 46):
      r["compute"] = []
  rep = _run_diag(fx)
  assert rep["integrity_verdict"] == "PASS"
  assert rep["capability_verdict"] == "FAIL"
  ir0 = rep["per_instance_triple_lmd"]["by_instance"]["0"]
  assert ir0["diag_zero_or_cancel"] == 2
  assert ir0["triple_lmd_edges"] == []


# ---------------------------------------------------------------------------
# 5. Controls A-H Causality Evaluator Positive & Negative Checks
# ---------------------------------------------------------------------------


def test_v4_22_delay_controls_a_to_h_checker() -> None:
  # Control A (both early hardware source-lock submit <= lrc < ffw AND post-lrc submit work!)
  res_a = cu_pipeline_check.v4_evaluate_delay_control(
    "hold_read_a0",
    baseline_metrics={"a0_last_reader_close": 100, "a2_first_frame_write": 110},
    delayed_metrics={"a0_last_reader_close": 350, "a2_submit": 120, "a2_first_frame_write": 360},
  )
  assert res_a["verdict"] == "PASS" and res_a["lrc_shift"] == 250 and res_a["ffw_shift"] == 250
  with pytest.raises(CaptureError, match="Control A"):
    cu_pipeline_check.v4_evaluate_delay_control(
      "hold_read_a0",
      baseline_metrics={"a0_last_reader_close": 100, "a2_first_frame_write": 110},
      delayed_metrics={"a0_last_reader_close": 350, "a2_submit": 120, "a2_first_frame_write": 340},
    )

  # Control B (requires BOTH c0_operand_release shift AND c2_first_l shift >= min_shift!)
  res_b = cu_pipeline_check.v4_evaluate_delay_control(
    "hold_consume_c0_mac",
    baseline_metrics={"c0_operand_release": 200, "c2_first_l": 260},
    delayed_metrics={"c0_operand_release": 450, "c2_first_l": 460},
  )
  assert res_b["verdict"] == "PASS" and res_b["c2_first_l_shift"] == 200
  with pytest.raises(CaptureError, match="Control B"):
    cu_pipeline_check.v4_evaluate_delay_control(
      "hold_consume_c0_mac",
      baseline_metrics={"c0_operand_release": 200, "c2_first_l": 260},
      delayed_metrics={"c0_operand_release": 450, "c2_first_l": 440},
    )
  # Vacuous slack where c2_first_l does not shift MUST fail Control B!
  with pytest.raises(CaptureError, match="c2_first_l shift"):
    cu_pipeline_check.v4_evaluate_delay_control(
      "hold_consume_c0_mac",
      baseline_metrics={"c0_operand_release": 200, "c2_first_l": 900},
      delayed_metrics={"c0_operand_release": 450, "c2_first_l": 900},
    )

  # Control C
  assert (
    cu_pipeline_check.v4_evaluate_delay_control(
      "hold_consume_c0_drain",
      baseline_metrics={"c0_drain_duration": 100},
      delayed_metrics={
        "c0_drain_duration": 350,
        "md_edges_count": 12,
        "c0_wait_release": 600,
        "c2_chain_open": 605,
      },
    )["verdict"]
    == "PASS"
  )
  with pytest.raises(CaptureError, match="Control C"):
    cu_pipeline_check.v4_evaluate_delay_control(
      "hold_consume_c0_drain",
      baseline_metrics={"c0_drain_duration": 100},
      delayed_metrics={
        "c0_drain_duration": 350,
        "md_edges_count": 12,
        "c0_wait_release": 600,
        "c2_chain_open": 599,
      },
    )

  # Control D
  assert (
    cu_pipeline_check.v4_evaluate_delay_control(
      "hold_write_y0",
      baseline_metrics={"y0_last_visible_store": 300},
      delayed_metrics={
        "y0_last_visible_store": 550,
        "c0_end_retire": 560,
        "c0_wait_release": 570,
        "c2_chain_open": 580,
      },
    )["verdict"]
    == "PASS"
  )
  with pytest.raises(CaptureError, match="Control D"):
    cu_pipeline_check.v4_evaluate_delay_control(
      "hold_write_y0",
      baseline_metrics={"y0_last_visible_store": 300},
      delayed_metrics={
        "y0_last_visible_store": 550,
        "c0_end_retire": 540,
        "c0_wait_release": 570,
        "c2_chain_open": 580,
      },
    )

  # Control E (two-sided non-vacuous bound)
  assert (
    cu_pipeline_check.v4_evaluate_delay_control(
      "delay_write_y0",
      baseline_metrics={},
      delayed_metrics={
        "y0_submit": 400,
        "c1_end_retire": 450,
        "c1_wait_release": 460,
        "y0_remote_ack": 750,
        "y0_wait_release": 760,
        "y2_first_store": 780,
        "last_y_remote_ack": 900,
        "last_y_wait_release": 910,
        "output_ready": 920,
      },
    )["verdict"]
    == "PASS"
  )
  with pytest.raises(CaptureError, match="Control E"):
    cu_pipeline_check.v4_evaluate_delay_control(
      "delay_write_y0",
      baseline_metrics={},
      delayed_metrics={
        "y0_submit": 400,
        "c1_end_retire": 760,
        "c1_wait_release": 770,
        "y0_remote_ack": 750,
        "y0_wait_release": 780,
        "y2_first_store": 790,
        "last_y_remote_ack": 900,
        "last_y_wait_release": 910,
        "output_ready": 920,
      },
    )

  # Control F
  assert (
    cu_pipeline_check.v4_evaluate_delay_control(
      "delay_write_final_y",
      baseline_metrics={"last_y_remote_ack": 500},
      delayed_metrics={"last_y_remote_ack": 850, "last_y_wait_release": 860, "output_ready": 870},
    )["verdict"]
    == "PASS"
  )
  with pytest.raises(CaptureError, match="Control F"):
    cu_pipeline_check.v4_evaluate_delay_control(
      "delay_write_final_y",
      baseline_metrics={"last_y_remote_ack": 500},
      delayed_metrics={"last_y_remote_ack": 850, "last_y_wait_release": 860, "output_ready": 855},
    )

  # Control G (disjoint_prefetch_blocks_old_chain_end)
  assert (
    cu_pipeline_check.v4_evaluate_delay_control(
      "delay_read_own_disjoint_a2",
      baseline_metrics={},
      delayed_metrics={
        "a2_submit": 200,
        "c0_end_retire": 300,
        "c0_wait_release": 310,
        "a2_local_close": 650,
      },
    )["verdict"]
    == "PASS"
  )
  with pytest.raises(CaptureError, match="Control G"):
    cu_pipeline_check.v4_evaluate_delay_control(
      "delay_read_own_disjoint_a2",
      baseline_metrics={},
      delayed_metrics={
        "a2_submit": 200,
        "c0_end_retire": 660,
        "c0_wait_release": 670,
        "a2_local_close": 650,
      },
    )

  # Control H (peer_move_blocks_old_chain_end)
  assert (
    cu_pipeline_check.v4_evaluate_delay_control(
      "delay_read_peer_move",
      baseline_metrics={},
      delayed_metrics={
        "peer_move_submit": 150,
        "own_c0_end_retire": 320,
        "own_c0_wait_release": 330,
        "peer_move_local_close": 700,
      },
    )["verdict"]
    == "PASS"
  )
  with pytest.raises(CaptureError, match="Control H"):
    cu_pipeline_check.v4_evaluate_delay_control(
      "delay_read_peer_move",
      baseline_metrics={},
      delayed_metrics={
        "peer_move_submit": 150,
        "own_c0_end_retire": 710,
        "own_c0_wait_release": 720,
        "peer_move_local_close": 700,
      },
    )
