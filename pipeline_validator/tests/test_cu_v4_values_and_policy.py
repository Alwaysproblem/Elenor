"""V4-03 tests: strict policy v4 validation, lazy coordinate DAG, overflow/cache bounds, V4OutputProof."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

from pipeline_validator.package.binding_ir import REPO, H, PackageError, canonical
from pipeline_validator.package.cu_policy_contract import (
  R5_SEAL_SHA256,
  V4_SCHEMA,
  V4_SEAL_SHA256,
  check_v4_table_capacity,
  project_v4_source_locks,
  require_r5_interface,
  require_v4_interface,
  v4_table_words,
  validate_r5_policy,
  validate_v4_policy,
)
from pipeline_validator.package.cu_values import CoordTerm, OutputProof, V4OutputProof, V4ValueGraph

KNOWN_VECTORS_PATH = H / "protocol/cu_exec_v4_known_vectors.json"


def _load_target(name: str = "cu_c2_n4") -> dict[str, Any]:
  doc: dict[str, Any] = yaml.safe_load((H / f"configs/{name}.yaml").read_bytes())
  return doc


def _digest(policy: dict[str, Any]) -> str:
  return hashlib.sha256(canonical(policy)).hexdigest()


def _validate(
  policy: dict[str, Any],
  *,
  target_name: str = "cu_c2_n4",
  text_bytes: int = 2048,
  stack_low: int = 0,
  stack_top: int = 0,
) -> bytes:
  target = _load_target(target_name)
  return validate_v4_policy(
    policy,
    target=target,
    expected_sha256=_digest(policy),
    text_bytes=text_bytes,
    stack_low=stack_low,
    stack_top=stack_top,
  )


def _known_vectors() -> list[dict[str, Any]]:
  doc = json.loads(KNOWN_VECTORS_PATH.read_bytes())
  return [v for v in doc["positive_vectors"] if v["kind"] == "positive_dual_slot"]


def _vec(vid: str) -> tuple[dict[str, Any], str, int]:
  entry = next(v for v in _known_vectors() if v["id"] == vid)
  return copy.deepcopy(entry["policy_a"]), entry["target"], int(entry["text_bytes"])


def _minimal_matrix_policy(
  *,
  target_name: str = "cu_c2_n4",
  family: str = "reference",
  m: int = 16,
  n: int = 16,
  k: int = 4,
  mac_modes: tuple[str, ...] = ("BF16-MAC-TK2",),
  source: str = "vrf",
  slice_k: int = 4,
  a_src: str = "external",
  b_src: str = "external",
) -> dict[str, Any]:
  target = _load_target(target_name)
  a_bytes = k * m * 2
  b_bytes = k * n * 2
  y_bytes = m * n * 2
  seed_mode = "FP32-TAIL" if family == "c048_tm12" else "FP32-MAC"
  actions: list[dict[str, Any]] = [
    {
      "kind": "move",
      "carrier": "static_index",
      "binding": 0,
      "direction": "l2_to_frame",
      "l2_offset": 0,
      "frame_offset": 0,
      "byte_length": a_bytes,
      "event": 0,
    },
    {
      "kind": "move",
      "carrier": "static_index",
      "binding": 1,
      "direction": "l2_to_frame",
      "l2_offset": 0,
      "frame_offset": 1024,
      "byte_length": b_bytes,
      "event": 1,
    },
    {"kind": "phase", "instances": 1, "event": 2},
    {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 3},
    {
      "kind": "move",
      "carrier": "static_index",
      "binding": 2,
      "direction": "frame_to_l2",
      "l2_offset": 0,
      "frame_offset": 2048,
      "byte_length": y_bytes,
      "event": 4,
    },
  ]
  events = [{"after": []}, {"after": []}, {"after": [0, 1]}, {"after": [2]}, {"after": [3]}]
  views = [
    {"offset": 0, "byte_length": 1024, "pc_begin": 4, "pc_end": 512, "readable": True, "writable": True},
    {"offset": 1024, "byte_length": 1024, "pc_begin": 4, "pc_end": 512, "readable": True, "writable": True},
    {"offset": 2048, "byte_length": 1024, "pc_begin": 4, "pc_end": 512, "readable": True, "writable": True},
  ]
  chain_row: dict[str, Any] = {
    "phase": 0,
    "source": source,
    "family": family,
    "m": m,
    "n": n,
    "k": k,
    "m_mask": (1 << m) - 1,
    "n_mask": (1 << n) - 1,
  }
  if source == "preload":
    chain_row.update(
      {
        "slice_k": slice_k,
        "first_group": 0,
        "a_view": 0,
        "b_view": 1,
        "a_offset": 0,
        "b_offset": 0,
        "a_stride": 2 * m,
        "b_stride": 2 * n,
        "load_a_begin": 16,
        "load_a_end": 32,
        "load_b_begin": 32,
        "load_b_end": 48,
        "a_ref": 0,
        "b_ref": 1,
      }
    )
  ops: list[dict[str, Any]] = [
    {"chain": 0, "step": "seed", "pc_begin": 64, "pc_end": 72, "mode": seed_mode}
  ]
  pc = 72
  for mm in mac_modes:
    ops.append({"chain": 0, "step": "mac", "pc_begin": pc, "pc_end": pc + 8, "mode": mm})
    pc += 8
  ops.append({"chain": 0, "step": "drain", "pc_begin": pc, "pc_end": pc + 8, "mode": seed_mode})

  values: list[dict[str, Any]] = [
    {
      "op": "binding_in",
      "binding": 0,
      "offset": 0,
      "byte_length": a_bytes,
      "dtype": "bf16",
      "layout": "k_major",
      "shape": [k, m],
    },
    {
      "op": "binding_in",
      "binding": 1,
      "offset": 0,
      "byte_length": b_bytes,
      "dtype": "bf16",
      "layout": "k_major",
      "shape": [k, n],
    },
    {"op": "chain_acc", "chain": 0, "occurrence": 0},
    {"op": "narrow_rne", "in": [2]},
  ]
  return {
    "schema": V4_SCHEMA,
    "target_sha256": target["capabilities_sha256"],
    "entry_class": "cu_frame",
    "frame_bytes": 4096,
    "bindings": [
      {"name": "A", "access": "r", "byte_length": a_bytes},
      {"name": "B", "access": "r", "byte_length": b_bytes},
      {"name": "Y", "access": "w", "byte_length": y_bytes},
    ],
    "actions": actions,
    "events": events,
    "task_pairs": 1,
    "operations": ops,
    "views": views,
    "chains": [chain_row],
    "values": values,
    "chain_inputs": [{"a": 0, "b": 1, "a_src": a_src, "b_src": b_src}],
    "outputs": [
      {
        "binding": 2,
        "l2_offset": 0,
        "byte_length": y_bytes,
        "dtype": "bf16",
        "layout": "contiguous_row_major",
        "shape": [m, n],
        "value_id": 3,
      }
    ],
    "last_use": {"mode": "final_matrix_wait", "final_phase": 0, "wait_events": [3]},
  }


def test_require_v4_interface_and_r5_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  from hardware.coral_nexus.protocol import cu_freeze

  assert require_v4_interface() == V4_SEAL_SHA256
  assert require_r5_interface() == R5_SEAL_SHA256

  monkeypatch.setattr(cu_freeze, "SEAL", tmp_path / "missing_v6.json")
  with pytest.raises(PackageError, match="CU_V4_SEAL"):
    require_v4_interface()
  # R5 stays completely isolated even if R6 seal is absent
  assert require_r5_interface() == R5_SEAL_SHA256


def test_all_v4_known_vectors_validate_and_ex5_512_tk_coordinates() -> None:
  vecs = _known_vectors()
  assert len(vecs) == 5
  for entry in vecs:
    pol = copy.deepcopy(entry["policy_a"])
    target = entry["target"]
    tb = int(entry["text_bytes"])
    raw = _validate(pol, target_name=target, text_bytes=tb)
    assert len(raw) == entry["policy_a_bytes"]
    assert hashlib.sha256(raw).hexdigest() == entry["policy_a_sha256"]
    locks = project_v4_source_locks(pol)
    assert len(locks) == entry["expected_header"]["source_lock_count"]
    if entry["id"] == "ex5_matmul_add_matmul_local_preload":
      assert locks[0]["producer_kind"] == 1
      assert locks[0]["depends_mask"] == ((1 << 5) | (1 << 6))
      assert locks[0]["consumer_chain_mask"] == 0b1100
      assert locks[0]["expected_reads"] == 64
    elif entry["id"] == "six_chain_full_pool_dyn10":
      assert len(locks) == 12
      for lk in locks:
        assert lk["producer_kind"] == 0
        assert lk["expected_reads"] == 32
        cm = lk["consumer_chain_mask"]
        assert cm != 0 and (cm & (cm - 1)) == 0

  # Exhaustively verify ALL 512 (k, m) coordinates of Ex5 TK:
  # TK[0:32, 0:16] = concat(transpose(T0), transpose(T1), axis=0)
  # where T_b = narrow_rne(fadd(widen(narrow_rne(chain_acc(b, 0))), widen(D_b))).
  ex5, _, _ = _vec("ex5_matmul_add_matmul_local_preload")
  graph = V4ValueGraph.from_policy(ex5, bindings=ex5["bindings"], chains=ex5["chains"])
  for k in range(32):
    b = 0 if k < 16 else 1
    n_col = k - 16 * b
    d_base = 512 * b
    row_terms = graph.resolve_chain_input_row(2, "a", k)
    row_terms_c3 = graph.resolve_chain_input_row(3, "a", k)
    assert row_terms == row_terms_c3  # shared TK fanout
    assert len(row_terms) == 16
    for m in range(16):
      c_elem = CoordTerm.apply("narrow_rne", (CoordTerm.chain_acc(b, 0, m, n_col),))
      d_elem = CoordTerm.binding_in("bf16", 2, d_base + (m * 16 + n_col) * 2)
      expected = CoordTerm.apply(
        "narrow_rne",
        (
          CoordTerm.apply(
            "fadd",
            (CoordTerm.apply("widen_bf16_fp32", (c_elem,)), CoordTerm.apply("widen_bf16_fp32", (d_elem,))),
          ),
        ),
      )
      assert row_terms[m] == expected, f"TK mismatch at (k={k}, m={m})"


def test_empty_values_and_readonly_bindings_task_pairs_zero() -> None:
  target = _load_target("cu_c2_n4")
  pol: dict[str, Any] = {
    "schema": V4_SCHEMA,
    "target_sha256": target["capabilities_sha256"],
    "entry_class": "cu_frame",
    "frame_bytes": 1024,
    "bindings": [{"name": "X", "access": "r", "byte_length": 16}],
    "actions": [
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 0,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 0,
        "byte_length": 16,
        "event": 0,
      }
    ],
    "events": [{"after": []}],
    "task_pairs": 0,
    "operations": [],
    "views": [
      {"offset": 0, "byte_length": 16, "pc_begin": 0, "pc_end": 64, "readable": True, "writable": True}
    ],
    "chains": [],
    "values": [],
    "chain_inputs": [],
    "outputs": [],
    "last_use": {"mode": "none"},
  }
  _validate(pol, text_bytes=64)
  proof = V4OutputProof(pol)
  proof.publish(60)
  assert proof.report()["total_effective_macs"] == 0


def test_ex5_full_v4_output_proof_lifecycle_and_shared_fanout_mac_accounting() -> None:
  ex5, _, _ = _vec("ex5_matmul_add_matmul_vrf")
  proof = V4OutputProof(ex5)
  seq = 1
  # Phase 0: chains 0 and 1
  for c in (0, 1):
    proof.seed(c, 1, 1, seq)
    seq += 1
    for k in range(0, 32, 2):
      a_rows = tuple(proof.graph.resolve_chain_input_row(c, "a", k + j) for j in range(2))
      b_rows = tuple(proof.graph.resolve_chain_input_row(c, "b", k + j) for j in range(2))
      proof.verify_mac(c, 1, k, 2, a_rows, b_rows, 100, seq)
      seq += 1
    for row in range(16):
      proof.drain(c, 1, row, seq, 120)
      seq += 1
    proof.settle_chain(c, 1, seq)
    seq += 1

  # Phase 1: chains 2 and 3 consume shared local TK (fanout from chains 0 & 1 + D)
  for c in (2, 3):
    proof.seed(c, 1, 2, seq)
    seq += 1
    for k in range(0, 32, 2):
      a_rows = tuple(proof.graph.resolve_chain_input_row(c, "a", k + j) for j in range(2))
      b_rows = tuple(proof.graph.resolve_chain_input_row(c, "b", k + j) for j in range(2))
      proof.verify_mac(c, 1, k, 2, a_rows, b_rows, 140, seq)
      seq += 1
    for row in range(16):
      proof.drain(c, 1, row, seq, 160)
      seq += 1
    proof.settle_chain(c, 1, seq)
    seq += 1

  # Outbound Y (action 10, binding 4, 1024 B = 512 BF16 elements across 2 segments)
  elems: list[tuple[int, CoordTerm, int, bool]] = []
  for seg_i, c in ((0, 2), (1, 3)):
    for r in range(16):
      for col in range(16):
        f_off = 6144 + seg_i * 512 + (r * 16 + col) * 2
        term = proof.transform_term("narrow_rne", (CoordTerm.chain_acc(c, 0, r, col),), seq, 180)
        seq += 1
        elems.append((f_off, term, seq - 1, True))
  proof.submit(10, 1, 6144, 0, 1024, elems, 200, seq)
  seq += 1
  proof.delivered(10, 1, 204, seq)
  seq += 1
  proof.publish(208)
  rep = proof.report()
  # 4 chains * (16 * 16 * 32) = 32,768 effective MACs; fanout of TK NEVER double-counts Phase 0 MACs!
  assert rep["total_effective_macs"] == 32768
  assert len(rep["output_chains"]) == 4


def test_generalization_non_square_transpose_two_axis_concat_confluence_and_binding_select() -> None:
  target = _load_target("cu_c2_n4")
  # Non-square transpose [5, 7] -> [7, 5] + uneven concat on axis=0 ([2, 5] + [5, 5] -> [7, 5])
  # + concat on axis=1 ([7, 5] + [7, 3] -> [7, 8]) + scalar broadcast fmax (ReLU) + binding_select!
  pol: dict[str, Any] = {
    "schema": V4_SCHEMA,
    "target_sha256": target["capabilities_sha256"],
    "entry_class": "cu_frame",
    "frame_bytes": 4096,
    "bindings": [
      {"name": "X", "access": "r", "byte_length": 70},  # [5, 7] bf16
      {"name": "P0", "access": "r", "byte_length": 20},  # [2, 5] bf16
      {"name": "Q", "access": "r", "byte_length": 84},  # 2 slices of [7, 3] = 42 B each
      {"name": "SEL", "access": "r", "byte_length": 2},
      {"name": "Y", "access": "w", "byte_length": 112},  # [7, 8] bf16
    ],
    "actions": [
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": i,
        "direction": "l2_to_frame" if i < 4 else "frame_to_l2",
        "l2_offset": 0,
        "frame_offset": i * 256,
        "byte_length": [70, 20, 84, 2, 112][i],
        "event": i,
      }
      for i in range(5)
    ],
    "events": [{"after": []}, {"after": []}, {"after": []}, {"after": []}, {"after": [0, 1, 2, 3]}],
    "task_pairs": 0,
    "operations": [],
    "views": [
      {"offset": 0, "byte_length": 2048, "pc_begin": 0, "pc_end": 256, "readable": True, "writable": True}
    ],
    "chains": [],
    "values": [
      {
        "op": "binding_in",
        "binding": 0,
        "offset": 0,
        "byte_length": 70,
        "dtype": "bf16",
        "layout": "contiguous_row_major",
        "shape": [5, 7],
      },
      {"op": "transpose", "in": [0]},  # [7, 5]
      {
        "op": "binding_in",
        "binding": 1,
        "offset": 0,
        "byte_length": 20,
        "dtype": "bf16",
        "layout": "contiguous_row_major",
        "shape": [2, 5],
      },
      {
        "op": "binding_in",
        "binding": 0,
        "offset": 0,
        "byte_length": 50,
        "dtype": "bf16",
        "layout": "contiguous_row_major",
        "shape": [5, 5],
      },
      {"op": "concat", "in": [2, 3], "axis": 0},  # [7, 5] (uneven 2 + 5)
      {"op": "widen_bf16_fp32", "in": [1]},
      {"op": "widen_bf16_fp32", "in": [4]},
      {"op": "fadd", "in": [5, 6]},
      {"op": "const_fp32", "bits": 0},
      {"op": "fmax", "in": [7, 8]},  # scalar broadcast
      {"op": "narrow_rne", "in": [9]},  # [7, 5] bf16
      {
        "op": "binding_select",
        "binding": 2,
        "offsets": [0, 42],
        "slice_bytes": 42,
        "dtype": "bf16",
        "shape": [7, 3],
        "layout": "contiguous_row_major",
        "selector_binding": 3,
        "selector_offset": 0,
      },
      {"op": "concat", "in": [10, 11], "axis": 1},  # [7, 8] bf16 (uneven 5 + 3)
    ],
    "chain_inputs": [],
    "outputs": [
      {
        "binding": 4,
        "l2_offset": 0,
        "byte_length": 112,
        "dtype": "bf16",
        "layout": "contiguous_row_major",
        "shape": [7, 8],
        "value_id": 12,
      }
    ],
    "last_use": {"mode": "none"},
  }
  _validate(pol, text_bytes=256)
  graph = V4ValueGraph.from_policy(pol, bindings=pol["bindings"], chains=[])

  # Check bisect_right boundary on axis=0 (row 1 -> P0[1, c], row 2 -> X_sub[0, c]) and transpose.
  t_r1_c4 = graph.resolve(12, (1, 4), selection_index=0)
  want_r1_c4 = CoordTerm.apply(
    "narrow_rne",
    (
      CoordTerm.apply(
        "fmax",
        (
          CoordTerm.apply(
            "fadd",
            (
              CoordTerm.apply("widen_bf16_fp32", (CoordTerm.binding_in("bf16", 0, (4 * 7 + 1) * 2),)),
              CoordTerm.apply("widen_bf16_fp32", (CoordTerm.binding_in("bf16", 1, (1 * 5 + 4) * 2),)),
            ),
          ),
          CoordTerm.const_fp32(0),
        ),
      ),
    ),
  )
  assert t_r1_c4 == want_r1_c4
  t_r2_c0 = graph.resolve(12, (2, 0), selection_index=0)
  want_r2_c0 = CoordTerm.apply(
    "narrow_rne",
    (
      CoordTerm.apply(
        "fmax",
        (
          CoordTerm.apply(
            "fadd",
            (
              CoordTerm.apply("widen_bf16_fp32", (CoordTerm.binding_in("bf16", 0, (0 * 7 + 2) * 2),)),
              CoordTerm.apply("widen_bf16_fp32", (CoordTerm.binding_in("bf16", 0, (0 * 5 + 0) * 2),)),
            ),
          ),
          CoordTerm.const_fp32(0),
        ),
      ),
    ),
  )
  assert t_r2_c0 == want_r2_c0

  # Check axis=1 boundary (col 5 -> binding_select col 0) and cache isolation across selection_index 0 vs 1!
  s0 = graph.resolve(12, (3, 5), selection_index=0)
  s1 = graph.resolve(12, (3, 5), selection_index=1)
  assert s0 == CoordTerm.binding_select("bf16", 2, 0 + (3 * 3 + 0) * 2, 3, 0)
  assert s1 == CoordTerm.binding_select("bf16", 2, 42 + (3 * 3 + 0) * 2, 3, 0)
  assert s0 != s1
  assert s0 != CoordTerm.binding_in("bf16", 2, (3 * 3 + 0) * 2)  # static MOVE cannot spoof binding_select
  with pytest.raises(PackageError, match="CU_SELECTION_SOURCE"):
    graph.resolve(12, (3, 5), selection_index=None)
  with pytest.raises(PackageError, match="CU_SELECTION_DOMAIN"):
    graph.resolve(12, (3, 5), selection_index=2)
  # Warm-cache bool/float aliasing must NEVER hit integer cache entry 0!
  with pytest.raises(PackageError, match="CU_SELECTION_DOMAIN"):
    graph.resolve(12, (3, 5), selection_index=False)
  with pytest.raises(PackageError, match="CU_SELECTION_DOMAIN"):
    graph.resolve(12, (3, 5), selection_index=0.0)  # type: ignore[arg-type]
  with pytest.raises(PackageError, match="CU_RANGE"):
    graph.upstream_chains(999)


def test_confluence_ab_plus_cd_and_matmul_rvv_left_right_and_ab_at_c() -> None:
  # 1. (A @ B) + (C @ D) multi-chain confluence + fanout to 2 outputs without doubling MACs
  target = _load_target("cu_c2_n4")
  pol_conf: dict[str, Any] = {
    "schema": V4_SCHEMA,
    "target_sha256": target["capabilities_sha256"],
    "entry_class": "cu_frame",
    "frame_bytes": 8192,
    "bindings": [
      {"name": "A", "access": "r", "byte_length": 128},
      {"name": "B", "access": "r", "byte_length": 128},
      {"name": "C", "access": "r", "byte_length": 128},
      {"name": "D", "access": "r", "byte_length": 128},
      {"name": "Y", "access": "w", "byte_length": 1024},  # 2 copies: sum + raw chain 0 fanout
    ],
    "actions": [
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": i,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": i * 256,
        "byte_length": 128,
        "event": i,
      }
      for i in range(4)
    ]
    + [
      {"kind": "phase", "instances": 2, "event": 4},
      {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 5},
      {"kind": "chain", "logical_slot": 1, "bank": 0, "event": 6},
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 4,
        "direction": "frame_to_l2",
        "l2_offset": 0,
        "frame_offset": 2048,
        "byte_length": 1024,
        "event": 7,
      },
    ],
    "events": [
      {"after": []},
      {"after": []},
      {"after": []},
      {"after": []},
      {"after": [0, 1, 2, 3]},
      {"after": [4]},
      {"after": [4]},
      {"after": [5, 6]},
    ],
    "task_pairs": 2,
    "operations": [
      {"chain": c, "step": st, "pc_begin": 64 + c * 32 + j * 8, "pc_end": 72 + c * 32 + j * 8, "mode": md}
      for c in (0, 1)
      for j, (st, md) in enumerate((("seed", "FP32-MAC"), ("mac", "BF16-MAC-TK2"), ("drain", "FP32-MAC")))
    ],
    "views": [
      {"offset": 0, "byte_length": 4096, "pc_begin": 4, "pc_end": 512, "readable": True, "writable": True}
    ],
    "chains": [
      {
        "phase": 0,
        "source": "vrf",
        "family": "reference",
        "m": 16,
        "n": 16,
        "k": 4,
        "m_mask": 0xFFFF,
        "n_mask": 0xFFFF,
      }
      for _ in (0, 1)
    ],
    "values": [
      {
        "op": "binding_in",
        "binding": i,
        "offset": 0,
        "byte_length": 128,
        "dtype": "bf16",
        "layout": "k_major",
        "shape": [4, 16],
      }
      for i in range(4)
    ]
    + [
      {"op": "chain_acc", "chain": 0, "occurrence": 0},  # 4
      {"op": "chain_acc", "chain": 1, "occurrence": 0},  # 5
      {"op": "narrow_rne", "in": [4]},  # 6
      {"op": "narrow_rne", "in": [5]},  # 7
      {"op": "widen_bf16_fp32", "in": [6]},  # 8
      {"op": "widen_bf16_fp32", "in": [7]},  # 9
      {"op": "fadd", "in": [8, 9]},  # 10
      {"op": "narrow_rne", "in": [10]},  # 11
    ],
    "chain_inputs": [
      {"a": 0, "b": 1, "a_src": "external", "b_src": "external"},
      {"a": 2, "b": 3, "a_src": "external", "b_src": "external"},
    ],
    "outputs": [
      {
        "binding": 4,
        "l2_offset": 0,
        "byte_length": 512,
        "dtype": "bf16",
        "layout": "contiguous_row_major",
        "shape": [16, 16],
        "value_id": 11,
      },
      {
        "binding": 4,
        "l2_offset": 512,
        "byte_length": 512,
        "dtype": "bf16",
        "layout": "contiguous_row_major",
        "shape": [16, 16],
        "value_id": 6,
      },
    ],
    "last_use": {"mode": "final_matrix_wait", "final_phase": 0, "wait_events": [5, 6]},
  }
  _validate(pol_conf, text_bytes=512)
  proof = V4OutputProof(pol_conf)
  seq = 1
  for c in (0, 1):
    proof.seed(c, 1, 1, seq)
    seq += 1
    for k in (0, 2):
      a_rows = tuple(proof.graph.resolve_chain_input_row(c, "a", k + j) for j in range(2))
      b_rows = tuple(proof.graph.resolve_chain_input_row(c, "b", k + j) for j in range(2))
      proof.verify_mac(c, 1, k, 2, a_rows, b_rows, 100, seq)
      seq += 1
    for r in range(16):
      proof.drain(c, 1, r, seq, 120)
      seq += 1
    proof.settle_chain(c, 1, seq)
    seq += 1
  elems = []
  for r in range(16):
    for col in range(16):
      c0 = CoordTerm.apply("narrow_rne", (CoordTerm.chain_acc(0, 0, r, col),))
      c1 = CoordTerm.apply("narrow_rne", (CoordTerm.chain_acc(1, 0, r, col),))
      s = CoordTerm.apply(
        "narrow_rne",
        (
          CoordTerm.apply(
            "fadd", (CoordTerm.apply("widen_bf16_fp32", (c0,)), CoordTerm.apply("widen_bf16_fp32", (c1,)))
          ),
        ),
      )
      elems.append((2048 + (r * 16 + col) * 2, s, seq - 1, True))
  for r in range(16):
    for col in range(16):
      c0 = CoordTerm.apply("narrow_rne", (CoordTerm.chain_acc(0, 0, r, col),))
      elems.append((2048 + 512 + (r * 16 + col) * 2, c0, seq - 1, True))
  proof.submit(7, 1, 2048, 0, 1024, elems, 150, seq)
  proof.delivered(7, 1, 154, seq + 1)
  proof.publish(160)
  # Each chain is 16*16*4 = 1024 MACs -> 2048 total even though chain 0 fans out to 2 outputs!
  assert proof.report()["total_effective_macs"] == 2048

  # 2. Matmul(RVV(X), B) with local A + local B (dual local)
  pol_rvv = _minimal_matrix_policy(m=16, n=16, k=4, a_src="local", b_src="local")
  pol_rvv["values"] = [
    {
      "op": "binding_in",
      "binding": 0,
      "offset": 0,
      "byte_length": 128,
      "dtype": "bf16",
      "layout": "k_major",
      "shape": [4, 16],
    },
    {
      "op": "binding_in",
      "binding": 1,
      "offset": 0,
      "byte_length": 128,
      "dtype": "bf16",
      "layout": "k_major",
      "shape": [4, 16],
    },
    {"op": "widen_bf16_fp32", "in": [0]},
    {"op": "const_fp32", "bits": 0x3F800000},
    {"op": "fadd", "in": [2, 3]},
    {"op": "narrow_rne", "in": [4]},  # local RVV(A)
    {"op": "widen_bf16_fp32", "in": [1]},
    {"op": "fmul", "in": [6, 3]},
    {"op": "narrow_rne", "in": [7]},  # local RVV(B)
    {"op": "chain_acc", "chain": 0, "occurrence": 0},
    {"op": "narrow_rne", "in": [9]},
  ]
  pol_rvv["chain_inputs"] = [{"a": 5, "b": 8, "a_src": "local", "b_src": "local"}]
  pol_rvv["outputs"][0]["value_id"] = 10
  _validate(pol_rvv, text_bytes=512)

  # 3. (A @ B) @ C direct matrix relay without intermediate L2 output
  pol_relay = copy.deepcopy(pol_conf)
  pol_relay["bindings"] = [
    {"name": "A", "access": "r", "byte_length": 128},  # [4, 16]
    {"name": "B", "access": "r", "byte_length": 128},  # [4, 16]
    {"name": "C", "access": "r", "byte_length": 512},  # [16, 16]
    {"name": "Y", "access": "w", "byte_length": 512},  # [16, 16]
  ]
  pol_relay["actions"] = [
    {
      "kind": "move",
      "carrier": "static_index",
      "binding": 0,
      "direction": "l2_to_frame",
      "l2_offset": 0,
      "frame_offset": 0,
      "byte_length": 128,
      "event": 0,
    },
    {
      "kind": "move",
      "carrier": "static_index",
      "binding": 1,
      "direction": "l2_to_frame",
      "l2_offset": 0,
      "frame_offset": 256,
      "byte_length": 128,
      "event": 1,
    },
    {
      "kind": "move",
      "carrier": "static_index",
      "binding": 2,
      "direction": "l2_to_frame",
      "l2_offset": 0,
      "frame_offset": 512,
      "byte_length": 512,
      "event": 2,
    },
    {"kind": "phase", "instances": 1, "event": 3},
    {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 4},
    {"kind": "phase", "instances": 1, "event": 5},
    {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 6},
    {
      "kind": "move",
      "carrier": "static_index",
      "binding": 3,
      "direction": "frame_to_l2",
      "l2_offset": 0,
      "frame_offset": 2048,
      "byte_length": 512,
      "event": 7,
    },
  ]
  pol_relay["events"] = [
    {"after": []},
    {"after": []},
    {"after": []},
    {"after": [0, 1]},
    {"after": [3]},
    {"after": [2, 4]},
    {"after": [5]},
    {"after": [6]},
  ]
  pol_relay["task_pairs"] = 1
  pol_relay["chains"] = [
    {
      "phase": 0,
      "source": "vrf",
      "family": "reference",
      "m": 16,
      "n": 16,
      "k": 4,
      "m_mask": 0xFFFF,
      "n_mask": 0xFFFF,
    },
    {
      "phase": 1,
      "source": "vrf",
      "family": "reference",
      "m": 16,
      "n": 16,
      "k": 16,
      "m_mask": 0xFFFF,
      "n_mask": 0xFFFF,
    },
  ]
  pol_relay["values"] = [
    {
      "op": "binding_in",
      "binding": 0,
      "offset": 0,
      "byte_length": 128,
      "dtype": "bf16",
      "layout": "k_major",
      "shape": [4, 16],
    },
    {
      "op": "binding_in",
      "binding": 1,
      "offset": 0,
      "byte_length": 128,
      "dtype": "bf16",
      "layout": "k_major",
      "shape": [4, 16],
    },
    {
      "op": "binding_in",
      "binding": 2,
      "offset": 0,
      "byte_length": 512,
      "dtype": "bf16",
      "layout": "k_major",
      "shape": [16, 16],
    },
    {"op": "chain_acc", "chain": 0, "occurrence": 0},
    {"op": "narrow_rne", "in": [3]},
    {"op": "transpose", "in": [4]},  # [16, 16] k-major for chain 1
    {"op": "chain_acc", "chain": 1, "occurrence": 0},
    {"op": "narrow_rne", "in": [6]},
  ]
  pol_relay["chain_inputs"] = [
    {"a": 0, "b": 1, "a_src": "external", "b_src": "external"},
    {"a": 5, "b": 2, "a_src": "local", "b_src": "external"},
  ]
  pol_relay["outputs"] = [
    {
      "binding": 3,
      "l2_offset": 0,
      "byte_length": 512,
      "dtype": "bf16",
      "layout": "contiguous_row_major",
      "shape": [16, 16],
      "value_id": 7,
    }
  ]
  pol_relay["last_use"] = {"mode": "final_matrix_wait", "final_phase": 1, "wait_events": [6]}
  _validate(pol_relay, text_bytes=512)


def test_tail_12x11x5_c048_tm12_vs_reference_and_tk_authorization() -> None:
  # 1. c048_tm12 only defines BF16-TAIL (tk=1): 1+1+1+1+1 -> 660 MACs; tk=2 MUST be rejected!
  pol_tail = _minimal_matrix_policy(family="c048_tm12", m=12, n=11, k=5, mac_modes=("BF16-TAIL",))
  _validate(pol_tail, text_bytes=512)
  proof_tail = V4OutputProof(pol_tail)
  proof_tail.seed(0, 1, 1, 1)
  with pytest.raises(PackageError, match="CU_OPERATION_MODE"):
    a2 = tuple(proof_tail.graph.resolve_chain_input_row(0, "a", j) for j in range(2))
    b2 = tuple(proof_tail.graph.resolve_chain_input_row(0, "b", j) for j in range(2))
    proof_tail.verify_mac(0, 1, 0, 2, a2, b2, 72, 2)
  seq = 2
  for k in range(5):
    a1 = (proof_tail.graph.resolve_chain_input_row(0, "a", k),)
    b1 = (proof_tail.graph.resolve_chain_input_row(0, "b", k),)
    assert len(a1[0]) == 12 and len(b1[0]) == 11  # inactive lanes never touched
    proof_tail.verify_mac(0, 1, k, 1, a1, b1, 72, seq)
    seq += 1
  for r in range(12):
    assert len(proof_tail.drain(0, 1, r, seq, 80)) == 11
    seq += 1
  proof_tail.settle_chain(0, 1, seq)
  assert proof_tail.chains[(0, 0)]["effective_macs"] == 660

  # 2. reference 12x11x5 with BF16-MAC-TK2 + BF16-MAC-TK1: 2+2+1 -> 660 MACs
  pol_ref = _minimal_matrix_policy(
    family="reference", m=12, n=11, k=5, mac_modes=("BF16-MAC-TK2", "BF16-MAC-TK1")
  )
  _validate(pol_ref, text_bytes=512)
  proof_ref = V4OutputProof(pol_ref)
  proof_ref.seed(0, 1, 1, 1)
  seq = 2
  for k, tk in ((0, 2), (2, 2), (4, 1)):
    ar = tuple(proof_ref.graph.resolve_chain_input_row(0, "a", k + j) for j in range(tk))
    br = tuple(proof_ref.graph.resolve_chain_input_row(0, "b", k + j) for j in range(tk))
    proof_ref.verify_mac(0, 1, k, tk, ar, br, 72, seq)
    seq += 1
  for r in range(12):
    proof_ref.drain(0, 1, r, seq, 88)
    seq += 1
  proof_ref.settle_chain(0, 1, seq)
  assert proof_ref.chains[(0, 0)]["effective_macs"] == 660

  # 3. reference 12x11x5 with BF16-MAC-TK2 ONLY -> rejected CU_CHAIN_TAIL_MODE
  pol_bad_tail = _minimal_matrix_policy(family="reference", m=12, n=11, k=5, mac_modes=("BF16-MAC-TK2",))
  with pytest.raises(PackageError, match="CU_CHAIN_TAIL_MODE"):
    _validate(pol_bad_tail, text_bytes=512)


def test_depth16_fmacc_diamond_dag_o_dag_equality_and_small_cache() -> None:
  # Depth 16, 16 distinct nodes, 3^13 = 1,594,323 virtual tree nodes!
  target = _load_target("cu_c2_n4")
  values: list[dict[str, Any]] = [
    {
      "op": "binding_in",
      "binding": 0,
      "offset": 0,
      "byte_length": 16,
      "dtype": "bf16",
      "layout": "vector_1d",
      "shape": [8],
    },
    {"op": "widen_bf16_fp32", "in": [0]},
  ]
  for i in range(2, 15):
    values.append({"op": "fmacc", "in": [i - 1, i - 1, i - 1]})
  values.append({"op": "narrow_rne", "in": [14]})  # depth = 16
  pol: dict[str, Any] = {
    "schema": V4_SCHEMA,
    "target_sha256": target["capabilities_sha256"],
    "entry_class": "cu_frame",
    "frame_bytes": 1024,
    "bindings": [
      {"name": "X", "access": "r", "byte_length": 16},
      {"name": "Y", "access": "w", "byte_length": 16},
    ],
    "actions": [
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 0,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 0,
        "byte_length": 16,
        "event": 0,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 1,
        "direction": "frame_to_l2",
        "l2_offset": 0,
        "frame_offset": 64,
        "byte_length": 16,
        "event": 1,
      },
    ],
    "events": [{"after": []}, {"after": [0]}],
    "task_pairs": 0,
    "operations": [],
    "views": [
      {"offset": 0, "byte_length": 128, "pc_begin": 0, "pc_end": 128, "readable": True, "writable": True}
    ],
    "chains": [],
    "values": values,
    "chain_inputs": [],
    "outputs": [
      {
        "binding": 1,
        "l2_offset": 0,
        "byte_length": 16,
        "dtype": "bf16",
        "layout": "vector_1d",
        "shape": [8],
        "value_id": 15,
      }
    ],
    "last_use": {"mode": "none"},
  }
  _validate(pol, text_bytes=128)
  # Even with tiny LRU cache (4 entries < 16 nodes), per-call local memo keeps resolution instant!
  graph = V4ValueGraph.from_policy(pol, bindings=pol["bindings"], chains=[], max_cache_entries=4)
  t0 = time.monotonic()
  resolved = graph.resolve(15, (3,))
  # Independently construct the same shared DAG bottom-up (distinct object identities)
  cur = CoordTerm.apply("widen_bf16_fp32", (CoordTerm.binding_in("bf16", 0, 6),))
  for _ in range(13):
    cur = CoordTerm.apply("fmacc", (cur, cur, cur))
  independent = CoordTerm.apply("narrow_rne", (cur,))
  assert resolved == independent
  assert hash(resolved) == hash(independent)
  assert resolved != graph.resolve(15, (4,))
  assert time.monotonic() - t0 < 1.0
  assert graph.cache_size <= 4


def test_negative_policy_and_dag_counterexamples() -> None:
  ex5, _, tb = _vec("ex5_matmul_add_matmul_local_preload")

  # 1. Mixed v3-as-v4 -> CU_POLICY_VERSION
  bad = copy.deepcopy(ex5)
  bad["schema"] = "cn_cu_setup_policy/v3"
  with pytest.raises(PackageError, match="CU_POLICY_VERSION"):
    _validate(bad, text_bytes=tb)

  # 2. Forged v4 missing chain_inputs -> CU_POLICY_VERSION
  bad = copy.deepcopy(ex5)
  del bad["chain_inputs"]
  with pytest.raises(PackageError, match="CU_POLICY_VERSION"):
    _validate(bad, text_bytes=tb)

  # 3. v4 sent to validate_r5_policy -> rejected
  with pytest.raises(PackageError):
    validate_r5_policy(ex5, target=_load_target("cu_c2_n4"), expected_sha256=_digest(ex5), text_bytes=tb)

  # 4. Joint events.after U chain_value_deps cycle (individually acyclic, jointly cyclic!)
  bad = copy.deepcopy(ex5)
  # Ex5 chains 2,3 depend on chains 0,1 via values; make phase 0 (ev 4) depend on chain 2 (ev 8)
  # while dropping ev 5,6 from ev 7,8,9 so events and values are individually acyclic but jointly cyclic.
  bad["events"] = [
    {"after": []},
    {"after": []},
    {"after": []},
    {"after": []},
    {"after": [8]},  # phase 0 after chain 2!
    {"after": [0, 1, 4]},
    {"after": [0, 1, 4]},
    {"after": []},  # phase 1 no dep on 5,6
    {"after": [2, 3, 7]},
    {"after": [2, 3, 7]},
    {"after": [5, 6, 8, 9]},
  ]
  with pytest.raises(PackageError, match="CU_EVENT_CYCLE"):
    _validate(bad, text_bytes=tb)

  # 4b. Intra-values forward reference, self-loop, values[0] self-ref -> CU_EVENT_CYCLE; OOB -> CU_RANGE
  bad_fwd = copy.deepcopy(ex5)
  bad_fwd["values"][9] = {"op": "narrow_rne", "in": [25]}
  with pytest.raises(PackageError, match="CU_EVENT_CYCLE"):
    _validate(bad_fwd, text_bytes=tb)

  bad_self = copy.deepcopy(ex5)
  bad_self["values"][9] = {"op": "narrow_rne", "in": [9]}
  with pytest.raises(PackageError, match="CU_EVENT_CYCLE"):
    _validate(bad_self, text_bytes=tb)

  bad_v0 = copy.deepcopy(ex5)
  bad_v0["values"][0] = {"op": "copy", "in": [0]}
  with pytest.raises(PackageError, match="CU_EVENT_CYCLE"):
    _validate(bad_v0, text_bytes=tb)

  bad_oob = copy.deepcopy(ex5)
  bad_oob["values"][9] = {"op": "narrow_rne", "in": [999]}
  with pytest.raises(PackageError, match="CU_RANGE"):
    _validate(bad_oob, text_bytes=tb)

  # 4c. Excluded target cu_c2_n3_rvv -> CU_TARGET
  rvv_target = _load_target("cu_c2_n3_rvv")
  bad_tgt = copy.deepcopy(ex5)
  bad_tgt["target_sha256"] = rvv_target["capabilities_sha256"]
  with pytest.raises(PackageError, match="CU_TARGET"):
    validate_v4_policy(bad_tgt, target=rvv_target, expected_sha256=_digest(bad_tgt), text_bytes=tb)

  # 4d. MAX_NODES_PER_SEGMENT exact boundary: 32 distinct nodes passes, 33 raises CU_OUTPUT_EXPR_NODES
  ex1_seg, _, ex1_seg_tb = _vec("ex1_pow_vector_only")
  for n_consts, expect_ok in ((14, True), (15, False)):
    # 1 binding_in + 1 widen + n_consts const_fp32 + n_consts fadds + 1 narrow_rne = 3 + 2*n_consts
    # n_consts=14 -> 31 nodes (+1 extra copy = 32), n_consts=15 -> 33 nodes!
    seg_pol = copy.deepcopy(ex1_seg)
    vals: list[dict[str, Any]] = [
      {
        "op": "binding_in",
        "binding": 0,
        "offset": 0,
        "byte_length": 16,
        "dtype": "bf16",
        "layout": "vector_1d",
        "shape": [8],
      },
      {"op": "widen_bf16_fp32", "in": [0]},
    ]
    if expect_ok:
      vals.append({"op": "copy", "in": [1]})
      leaves = [2]
    else:
      leaves = [1]
    for c_i in range(n_consts):
      vals.append({"op": "const_fp32", "bits": 0x3F800000 + c_i})
      leaves.append(len(vals) - 1)
    layer = leaves
    while len(layer) > 1:
      nxt_layer: list[int] = []
      for j in range(0, len(layer), 2):
        if j + 1 < len(layer):
          vals.append({"op": "fadd", "in": [layer[j], layer[j + 1]]})
          nxt_layer.append(len(vals) - 1)
        else:
          nxt_layer.append(layer[j])
      layer = nxt_layer
    vals.append({"op": "narrow_rne", "in": [layer[0]]})
    seg_pol["values"] = vals
    seg_pol["outputs"][0]["value_id"] = len(vals) - 1
    if expect_ok:
      assert len(vals) == 32
      _validate(seg_pol, text_bytes=ex1_seg_tb)
    else:
      assert len(vals) == 33
      with pytest.raises(PackageError, match="CU_OUTPUT_EXPR_NODES"):
        _validate(seg_pol, text_bytes=ex1_seg_tb)

  # 5. External preload a_ref/b_ref pointing to wrong binding -> CU_OPERAND_SOURCE
  bad = copy.deepcopy(ex5)
  # Cover [4096, 5120) with action 0 (binding 0) so Frame fits, but binding mismatches W (binding 3).
  bad["actions"][0]["frame_offset"] = 4096
  bad["chains"][2]["b_ref"] = 0
  with pytest.raises(PackageError, match="CU_OPERAND_SOURCE"):
    _validate(bad, text_bytes=tb)

  # 6. External preload a_ref/b_ref MOVE L2 span does not cover binding_in L2 slice -> CU_OPERAND_SOURCE
  bad = copy.deepcopy(ex5)
  # Shrink MOVE 3 to [0, 1024) while v6 L2 slice stays at [1024, 2048).
  bad["actions"][3]["byte_length"] = 1024
  bad["chains"][3]["b_offset"] = 0  # Frame fits MOVE 3, but v6 L2 offset is outside MOVE 3.
  with pytest.raises(PackageError, match="CU_OPERAND_SOURCE"):
    _validate(bad, text_bytes=tb)

  # 7. Dead unreachable extra chain_acc(0, 1) node -> CU_DEAD_CHAIN
  bad = copy.deepcopy(ex5)
  bad["values"].append({"op": "chain_acc", "chain": 0, "occurrence": 1})
  with pytest.raises(PackageError, match="CU_DEAD_CHAIN"):
    _validate(bad, text_bytes=tb)

  # 8. Direct FP32 passthrough into fadd, transpose, concat, outputs -> CU_DIRECT_FP32_PASSTHROUGH
  bad = copy.deepcopy(ex5)
  bad["values"][13] = {"op": "fadd", "in": [7, 12]}
  with pytest.raises(PackageError, match="CU_DIRECT_FP32_PASSTHROUGH"):
    _validate(bad, text_bytes=tb)

  bad = copy.deepcopy(ex5)
  bad["values"][19] = {"op": "transpose", "in": [7]}
  with pytest.raises(PackageError, match="CU_DIRECT_FP32_PASSTHROUGH"):
    _validate(bad, text_bytes=tb)

  bad = copy.deepcopy(ex5)
  bad["values"][21] = {"op": "concat", "in": [7, 8], "axis": 0}
  with pytest.raises(PackageError, match="CU_DIRECT_FP32_PASSTHROUGH"):
    _validate(bad, text_bytes=tb)

  bad = copy.deepcopy(ex5)
  bad["values"][24] = {"op": "copy", "in": [22]}
  bad["outputs"][0]["dtype"] = "fp32"
  bad["outputs"][0]["byte_length"] = 1024
  bad["outputs"][1]["l2_offset"] = 1024
  bad["bindings"][4]["byte_length"] = 1536
  bad["actions"][10]["byte_length"] = 1536
  bad["views"][4]["byte_length"] = 1536
  with pytest.raises(PackageError, match="CU_DIRECT_FP32_PASSTHROUGH"):
    _validate(bad, text_bytes=tb)

  # 8b. Non-scalar broadcast mismatch -> CU_OUTPUT_SHAPE
  bad_bc = copy.deepcopy(ex5)
  bad_bc["values"].append(
    {
      "op": "binding_in",
      "binding": 2,
      "offset": 0,
      "byte_length": 32,
      "dtype": "bf16",
      "layout": "contiguous_row_major",
      "shape": [16, 1],
    }
  )
  bad_bc["values"].append({"op": "widen_bf16_fp32", "in": [len(bad_bc["values"]) - 1]})
  bad_bc["values"].append({"op": "fadd", "in": [11, len(bad_bc["values"]) - 1]})
  with pytest.raises(PackageError, match="CU_OUTPUT_SHAPE"):
    _validate(bad_bc, text_bytes=tb)

  # 9. External chain_input pointing to compute/chain_acc -> CU_OPERAND_SOURCE
  bad = copy.deepcopy(ex5)
  bad["chain_inputs"][2]["a_src"] = "external"
  bad["chains"][2]["a_ref"] = 0
  bad["actions"][0]["frame_offset"] = 9216
  with pytest.raises(PackageError, match="CU_OPERAND_SOURCE"):
    _validate(bad, text_bytes=tb)

  # 10. Misaligned binding_in.offset & bool in last_use.wait_events / m_mask
  bad = copy.deepcopy(ex5)
  bad["values"][0]["offset"] = 1
  bad["bindings"][0]["byte_length"] = 1026
  with pytest.raises(PackageError, match="CU_OUTPUT_ALIGN"):
    _validate(bad, text_bytes=tb)

  bad = copy.deepcopy(ex5)
  bad["last_use"]["wait_events"] = [False, True]
  with pytest.raises(PackageError, match="CU_RANGE"):
    _validate(bad, text_bytes=tb)

  bad = copy.deepcopy(ex5)
  bad["chains"][0]["m"] = 1
  bad["chains"][0]["m_mask"] = True
  with pytest.raises(PackageError, match="CU_RANGE"):
    _validate(bad, text_bytes=tb)

  # 11. Scalar rank-0 in layout_map -> CU_OUTPUT_SHAPE
  ex1, _, ex1_tb = _vec("ex1_pow_vector_only")
  bad = copy.deepcopy(ex1)
  bad["values"].append({"op": "const_fp32", "bits": 0})
  bad["values"].append({"op": "layout_map", "in": [4], "layout": "vector_1d"})
  with pytest.raises(PackageError, match="CU_OUTPUT_SHAPE"):
    _validate(bad, text_bytes=ex1_tb)

  # 12. Wrong concat axis / shape mismatch / first_group=2 / intermediate last_use
  bad = copy.deepcopy(ex5)
  bad["values"][21]["axis"] = 1  # yields [16, 32] instead of [32, 16] for chain_inputs[2].a!
  with pytest.raises(PackageError, match="CU_OUTPUT_SHAPE"):
    _validate(bad, text_bytes=tb)

  bad = copy.deepcopy(ex5)
  bad["chains"][2]["first_group"] = 2
  with pytest.raises(PackageError, match="CU_OPERAND_GROUP"):
    _validate(bad, text_bytes=tb)

  bad = copy.deepcopy(ex5)
  bad["last_use"] = {"mode": "final_matrix_wait", "final_phase": 0, "wait_events": [5, 6]}
  with pytest.raises(PackageError, match="CU_PHASE_ORDER"):
    _validate(bad, text_bytes=tb)

  # 13. Capacity boundaries: 7888 vs 7889 B, values=129, helper source_locks 32 vs 33, words 1501 vs 1502
  ex1_pad = copy.deepcopy(ex1)
  delta = 7888 - len(canonical(ex1_pad))
  ex1_pad["bindings"][0]["name"] = "X" * (1 + delta)
  assert len(canonical(ex1_pad)) == 7888
  _validate(ex1_pad, text_bytes=ex1_tb)
  ex1_pad["bindings"][0]["name"] = "X" * (2 + delta)
  assert len(canonical(ex1_pad)) == 7889
  with pytest.raises(PackageError, match="CU_POLICY_CAPACITY"):
    _validate(ex1_pad, text_bytes=ex1_tb)

  assert v4_table_words(32, 32, 32, 32, 10, 32) == 1501
  assert check_v4_table_capacity(32, 32, 32, 32, 10, 32) == 1501
  with pytest.raises(PackageError, match="CU_TABLE_EXTENT"):
    check_v4_table_capacity(32, 32, 32, 32, 10, 33)
  with pytest.raises(PackageError, match="CU_TABLE_EXTENT"):
    check_v4_table_capacity(33, 32, 32, 32, 10, 32)  # 1504 > 1501

  bad_vals = copy.deepcopy(ex1)
  bad_vals["values"] = bad_vals["values"] + [{"op": "const_bf16", "bits": 0} for _ in range(125)]
  assert len(bad_vals["values"]) == 129
  with pytest.raises(PackageError, match="CU_POLICY_CAPACITY"):
    V4ValueGraph.from_policy(bad_vals, bindings=bad_vals["bindings"], chains=[])


def test_v4_output_proof_lifecycle_and_runtime_refusals() -> None:
  # Preload slice_k=2, K=4: slice_k crossing, unsettled upstream, skipped drain, raw chain_acc transform.
  pol = _minimal_matrix_policy(
    source="preload", m=16, n=16, k=4, slice_k=2, mac_modes=("BF16-MAC-TK2", "BF16-MAC-TK1")
  )
  _validate(pol, text_bytes=512)
  proof = V4OutputProof(pol)

  # Non-sequential incarnation
  with pytest.raises(PackageError, match="CU_OUTPUT_ORDER"):
    proof.seed(0, 2, 1, 1)

  proof.seed(0, 1, 1, 1)
  # Advance k=0 by tk=1, then attempt k=1, tk=2 which crosses slice_k=2!
  a0 = (proof.graph.resolve_chain_input_row(0, "a", 0),)
  b0 = (proof.graph.resolve_chain_input_row(0, "b", 0),)
  proof.verify_mac(0, 1, 0, 1, a0, b0, 72, 2)
  a12 = tuple(proof.graph.resolve_chain_input_row(0, "a", j) for j in (1, 2))
  b12 = tuple(proof.graph.resolve_chain_input_row(0, "b", j) for j in (1, 2))
  with pytest.raises(PackageError, match="CU_SLICE_CROSSING"):
    proof.verify_mac(0, 1, 1, 2, a12, b12, 72, 3)

  # Finish K=4 properly via tk=1, tk=2
  proof.verify_mac(0, 1, 1, 1, (a12[0],), (b12[0],), 72, 3)
  a23 = tuple(proof.graph.resolve_chain_input_row(0, "a", j) for j in (2, 3))
  b23 = tuple(proof.graph.resolve_chain_input_row(0, "b", j) for j in (2, 3))
  proof.verify_mac(0, 1, 2, 2, a23, b23, 72, 4)

  # Cannot settle before draining all 16 rows
  with pytest.raises(PackageError, match="CU_OUTPUT_ORDER"):
    proof.settle_chain(0, 1, 5)

  # Runtime direct_fp32_passthrough forbidden on transform_term
  row0 = proof.drain(0, 1, 0, 5, 80)
  with pytest.raises(PackageError, match="CU_DIRECT_FP32_PASSTHROUGH"):
    proof.transform_term("fadd", (row0[0], CoordTerm.const_fp32(0)), 6, 84)

  # Cannot issue verify_mac after drain started
  with pytest.raises(PackageError, match="CU_OUTPUT_ORDER"):
    proof.verify_mac(0, 1, 4, 1, a0, b0, 72, 6)

  # Unsettled upstream chain in Ex5 Phase 1 verify_mac MUST fail
  ex5, _, _ = _vec("ex5_matmul_add_matmul_vrf")
  ex5_proof = V4OutputProof(ex5)
  ex5_proof.seed(2, 1, 2, 10)
  a_r = tuple(ex5_proof.graph.resolve_chain_input_row(2, "a", j) for j in range(2))
  b_r = tuple(ex5_proof.graph.resolve_chain_input_row(2, "b", j) for j in range(2))
  with pytest.raises(PackageError, match="CU_OUTPUT_ORDER"):
    ex5_proof.verify_mac(2, 1, 0, 2, a_r, b_r, 140, 11)

  # Duplicate (action, incarnation) on disjoint L2 halves, zero-length, overlapping L2,
  # incomplete publish coverage, and inbound-MOVE submit on rw binding MUST all fail!
  ex1, _, _ = _vec("ex1_pow_vector_only")
  p_dup = V4OutputProof(ex1)
  el0 = [
    (
      1024 + i * 2,
      CoordTerm.apply(
        "narrow_rne",
        (
          CoordTerm.apply(
            "fmul",
            (
              CoordTerm.apply("widen_bf16_fp32", (CoordTerm.binding_in("bf16", 0, i * 2),)),
              CoordTerm.apply("widen_bf16_fp32", (CoordTerm.binding_in("bf16", 0, i * 2),)),
            ),
          ),
        ),
      ),
      5,
      True,
    )
    for i in range(4)
  ]
  el1 = [
    (
      1032 + i * 2,
      CoordTerm.apply(
        "narrow_rne",
        (
          CoordTerm.apply(
            "fmul",
            (
              CoordTerm.apply("widen_bf16_fp32", (CoordTerm.binding_in("bf16", 0, (4 + i) * 2),)),
              CoordTerm.apply("widen_bf16_fp32", (CoordTerm.binding_in("bf16", 0, (4 + i) * 2),)),
            ),
          ),
        ),
      ),
      5,
      True,
    )
    for i in range(4)
  ]
  with pytest.raises(PackageError, match="CU_OUTPUT_ORDER"):
    p_dup.submit(1, 1, 1024, 0, 0, (), 20, 10)  # zero-length rejected
  p_dup.submit(1, 1, 1024, 0, 8, el0, 20, 10)
  with pytest.raises(PackageError, match="CU_OUTPUT_ORDER"):
    p_dup.submit(1, 1, 1032, 8, 8, el1, 24, 11)  # duplicate (action=1, inc=1) rejected!
  with pytest.raises(PackageError, match="CU_OUTPUT_ORDER"):
    p_dup.submit(1, 2, 1024, 0, 8, el0, 24, 11)  # overlapping L2 [0, 8) rejected!
  p_dup.delivered(1, 1, 28, 12)
  with pytest.raises(PackageError, match="CU_OUTPUT_COVERAGE"):
    p_dup.publish(32)  # only [0, 8) of 16 B delivered!

  # Inbound MOVE action submitted on an rw binding MUST fail
  ex1_rw = copy.deepcopy(ex1)
  ex1_rw["bindings"] = [{"name": "XY", "access": "rw", "byte_length": 16}]
  ex1_rw["actions"][0]["binding"] = 0
  ex1_rw["actions"][1]["binding"] = 0
  ex1_rw["outputs"][0]["binding"] = 0
  p_rw = V4OutputProof(ex1_rw)
  with pytest.raises(PackageError, match="CU_OUTPUT_ORDER"):
    p_rw.submit(0, 1, 1024, 0, 8, el0, 20, 10)  # action 0 is l2_to_frame, not frame_to_l2!


def test_bounded_memory_u32_overflow_deep_concat_and_cache_cap_subprocess() -> None:
  script = """
import copy, hashlib, json, resource
import yaml
from pipeline_validator.package.binding_ir import H, PackageError, canonical
from pipeline_validator.package.cu_policy_contract import V4_SCHEMA, validate_v4_policy
from pipeline_validator.package.cu_values import V4ValueGraph

resource.setrlimit(resource.RLIMIT_AS, (512 * 1024 * 1024, 512 * 1024 * 1024))
target = yaml.safe_load((H / "configs/cu_c2_n4.yaml").read_bytes())
vecs = json.loads((H / "protocol/cu_exec_v4_known_vectors.json").read_bytes())
ex5 = next(
  v for v in vecs["positive_vectors"] if v["id"] == "ex5_matmul_add_matmul_local_preload"
)["policy_a"]

def check_err(pol, want_code, tb=2048):
  try:
    validate_v4_policy(
      pol, target=target, expected_sha256=hashlib.sha256(canonical(pol)).hexdigest(), text_bytes=tb
    )
    raise SystemExit(f"expected {want_code}")
  except PackageError as exc:
    assert exc.code == want_code, f"got {exc.code}, expected {want_code}"

# 1. U32 huge BF16 slice byte_length=4294967294
p1 = copy.deepcopy(ex5)
p1["bindings"][0]["byte_length"] = 4294967294
p1["values"][0]["byte_length"] = 4294967294
p1["values"][0]["shape"] = [2147483647, 1]
check_err(p1, "CU_OUTPUT_SHAPE")

# 2. U32 huge K=4294967295 on preload
p2 = copy.deepcopy(ex5)
p2["chains"][2]["k"] = 4294967295
check_err(p2, "CU_PRELOAD_OVERFLOW")

# 3. Overflowing stride on preload
p3 = copy.deepcopy(ex5)
p3["chains"][2]["a_stride"] = 4294967294
check_err(p3, "CU_PRELOAD_OVERFLOW")

# 4. Deep shared concat: depth 15 VALID (262144 x 16 = 8 MiB virtual) resolves in O(1) memory,
#    and resolving 12,000 distinct coords keeps cache_size <= 4096 with evictions > 0!
values = [
  {
    "op": "binding_in", "binding": 0, "offset": 0, "byte_length": 512,
    "dtype": "bf16", "layout": "contiguous_row_major", "shape": [16, 16],
  }
]
for i in range(1, 15):
  values.append({"op": "concat", "in": [i - 1, i - 1], "axis": 0})
p_deep = {
  "schema": V4_SCHEMA,
  "target_sha256": target["capabilities_sha256"],
  "entry_class": "cu_frame",
  "frame_bytes": 1024,
  "bindings": [
    {"name": "X", "access": "r", "byte_length": 512},
    {"name": "Y", "access": "w", "byte_length": 8388608},
  ],
  "actions": [
    {
      "kind": "move", "carrier": "static_index", "binding": 0, "direction": "l2_to_frame",
      "l2_offset": 0, "frame_offset": 0, "byte_length": 512, "event": 0,
    },
    {
      "kind": "move", "carrier": "dynamic_range", "binding": 1, "direction": "frame_to_l2",
      "l2_offset": 0, "frame_offset": 512, "byte_length": 512, "event": 1,
    },
  ],
  "events": [{"after": []}, {"after": [0]}],
  "task_pairs": 0,
  "operations": [],
  "views": [
    {"offset": 0, "byte_length": 1024, "pc_begin": 0, "pc_end": 128, "readable": True, "writable": True}
  ],
  "chains": [],
  "values": values,
  "chain_inputs": [],
  "outputs": [
    {
      "binding": 1, "l2_offset": 0, "byte_length": 8388608, "dtype": "bf16",
      "layout": "contiguous_row_major", "shape": [262144, 16], "value_id": 14,
    }
  ],
  "last_use": {"mode": "none"},
}
validate_v4_policy(
  p_deep, target=target, expected_sha256=hashlib.sha256(canonical(p_deep)).hexdigest(), text_bytes=128
)
g = V4ValueGraph.from_policy(p_deep, bindings=p_deep["bindings"], chains=[])
assert g.resolve(14, (262143, 15)).params == (0, (15 * 16 + 15) * 2)
for r in range(12000):
  g.resolve(14, (r, 0))
assert g.cache_size <= 4096 and g.cache_evictions > 0, (g.cache_size, g.cache_evictions)

# 5. Depth-17 shared concat -> CU_OUTPUT_EXPR_DEPTH
p_too_deep = copy.deepcopy(p_deep)
p_too_deep["values"].append({"op": "concat", "in": [14, 14], "axis": 0})  # depth 16
p_too_deep["values"].append({"op": "concat", "in": [15, 15], "axis": 0})  # depth 17
check_err(p_too_deep, "CU_OUTPUT_EXPR_DEPTH", tb=128)
print("V4_03_BOUNDED_SUBPROCESS_OK")
"""
  res = subprocess.run(
    [sys.executable, "-c", script],
    cwd=REPO,
    env={**os.environ, "PYTHONPATH": str(REPO)},
    check=True,
    capture_output=True,
    text=True,
  )
  assert "V4_03_BOUNDED_SUBPROCESS_OK" in res.stdout


def test_v3_output_proof_report_unchanged() -> None:
  pol = {
    "actions": [{"kind": "move", "binding": 0}, {"kind": "move", "binding": 1}],
    "chains": [],
    "outputs": [
      {
        "binding": 1,
        "l2_offset": 0,
        "byte_length": 16,
        "value": {"op": "binding_in", "binding": 0, "offset": 0, "byte_length": 16, "dtype": "bf16"},
      }
    ],
  }
  proof = OutputProof(pol)
  rep = proof.report()
  assert set(rep) == {"output_chains", "submissions", "value_nodes", "value_versions", "deliveries"}
