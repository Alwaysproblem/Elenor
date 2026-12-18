"""V4-02 contract, dual-slot Python/C++ parity, U32 space-bound, and Lean 4.29.0 proof tests."""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from hardware.coral_nexus.verification.contracts.cu_v4_codec import (
  ACTION_STRUCT,
  BINDING_STRUCT,
  CHAIN_STRUCT,
  HEADER_STRUCT,
  MAX_TABLE_BYTES,
  MAX_TABLE_WORDS,
  OPERATION_STRUCT,
  POLICY_MAX_BYTES,
  SLOT_TEXT_MAX_BYTES,
  SOURCE_LOCK_STRUCT,
  VIEW_STRUCT,
  DualSlotEntry,
  DualSlotShadowStore,
  V4ContractError,
  canonical_policy_bytes,
  decode_v4_table,
  encode_v4_table,
  validate_v4_policy,
)

REPO = Path(__file__).resolve().parents[4]
H = REPO / "hardware/coral_nexus"
PROTO = H / "protocol"
FORMAL = H / "verification/formal/cu"
CONTRACTS = H / "verification/contracts"

LEAN_V429 = Path.home() / ".elan/toolchains/leanprover--lean4---v4.29.0/bin/lean"
APPROVED_AXIOMS = frozenset({"propext", "Classical.choice", "Quot.sound"})


def _sha256(path: Path) -> str:
  return hashlib.sha256(path.read_bytes()).hexdigest()


def _load_vectors() -> dict[str, Any]:
  doc = json.loads((PROTO / "cu_exec_v4_known_vectors.json").read_bytes())
  assert isinstance(doc, dict)
  return doc


@pytest.fixture(scope="module")
def cpp_driver(tmp_path_factory: pytest.TempPathFactory) -> Path:
  out_dir = tmp_path_factory.mktemp("cu_v4_cpp")
  binary = out_dir / "cu_exec_v4_vectors"
  subprocess.run(
    [
      "g++",
      "-std=c++17",
      "-O2",
      "-Wall",
      "-Wextra",
      "-Werror",
      f"-I{CONTRACTS}",
      str(CONTRACTS / "cu_exec_v4_vectors.cc"),
      "-o",
      str(binary),
    ],
    check=True,
  )
  return binary


def test_v4_protocol_contracts_and_legacy_untouched() -> None:
  pol_v4 = yaml.safe_load((PROTO / "cu_program_policy_v4.yaml").read_bytes())
  exec_v4 = json.loads((PROTO / "cu_exec_v4.json").read_bytes())
  ctrl_v4 = yaml.safe_load((PROTO / "cu_v4_control_and_probe.yaml").read_bytes())
  vecs = _load_vectors()

  assert pol_v4["schema"] == "cn_cu_setup_policy/v4"
  assert exec_v4["schema"] == "cn_cu_exec/v4"
  assert ctrl_v4["schema"] == "cn_cu_v4_control_and_probe/v1"
  assert vecs["schema"] == "cn_cu_exec_v4_known_vectors/v1"
  assert pol_v4["review_revision"] == exec_v4["review_revision"] == ctrl_v4["review_revision"] == 6
  assert exec_v4["table"]["size_derivation"]["max_words_per_slot"] == MAX_TABLE_WORDS == 1501
  assert exec_v4["table"]["size_derivation"]["max_bytes_per_slot"] == MAX_TABLE_BYTES == 12008
  assert exec_v4["versions"]["policy_required_header_fields"] == pol_v4["header_fields"]
  assert exec_v4["versions"]["observation_native_base"] == "cn_cu_edges/v1"
  assert ctrl_v4["read_only_observation_streams_s6"]["native_base_header"] == "cn_cu_edges/v1"
  assert exec_v4["host_staging_and_atomic_refusal"]["reuses_r5_commit_or_version3"] is False

  # Verify legacy frozen seals & contracts remain byte-identical
  expected_pins = {
    "hardware/coral_nexus/protocol/PROTOCOL_FREEZE.json": (
      "9920b459fbf8847a70e59fd21a3fec5f9ed42f38da8d50075914b1ae7c3ba939"
    ),
    "hardware/coral_nexus/protocol/CU_PROTOCOL_FREEZE.v5.json": (
      "03650e0269f8d0528acb338b23627ab53048f90fa9aeeaf1fceac5a1fdbb7262"
    ),
    "hardware/coral_nexus/protocol/cu_program_policy_v3.yaml": (
      "dd11e2bffbe3ee4c561445b17da29da15be4a061a95f399aa2234da3acc3fea5"
    ),
    "hardware/coral_nexus/protocol/cu_exec_v3.json": (
      "577e81155b1998f62dc7301f050872bf4e23627d3668d2705e2ded7767e31562"
    ),
  }
  for rel, digest in expected_pins.items():
    assert _sha256(REPO / rel) == digest, f"legacy frozen file modified: {rel}"


def test_positive_known_vectors_python_and_cpp_dual_slot_parity(cpp_driver: Path, tmp_path: Path) -> None:
  vecs = _load_vectors()["positive_vectors"]
  assert len(vecs) == 6
  for entry in vecs:
    vid = entry["id"]
    target = entry["target"]
    instances = entry["instances"]
    text_b = entry["text_bytes"]
    tbl_a = base64.b64decode(entry["table_a_b64"])
    tbl_b = base64.b64decode(entry["table_b_b64"])
    assert len(tbl_a) == entry["table_a_bytes"] <= MAX_TABLE_BYTES
    assert len(tbl_b) == entry["table_b_bytes"] <= MAX_TABLE_BYTES
    assert hashlib.sha256(tbl_a).hexdigest() == entry["table_a_sha256"]
    assert hashlib.sha256(tbl_b).hexdigest() == entry["table_b_sha256"]

    if entry["kind"] == "positive_dual_slot":
      pol_a = entry["policy_a"]
      raw_pol = validate_v4_policy(pol_a, target_name=target, text_bytes=text_b)
      assert len(raw_pol) == entry["policy_a_bytes"] <= POLICY_MAX_BYTES
      assert hashlib.sha256(raw_pol).hexdigest() == entry["policy_a_sha256"]
      re_enc = encode_v4_table(pol_a, target_name=target, text_bytes=text_b)
      assert re_enc == tbl_a, f"{vid}: Python re-encode drifted from known vector"

    dec_a = decode_v4_table(tbl_a, target_name=target, text_bytes=text_b)
    dec_b = decode_v4_table(tbl_b, target_name=target, text_bytes=text_b)
    assert dec_a["header"] == entry["expected_header"]
    assert dec_b["header"] == entry["expected_header"]

    # Python atomic dual-slot staging + bad slot B rollback check
    store = DualSlotShadowStore()
    slot_a = DualSlotEntry(0, 7, target, text_b, tbl_a, entry["table_a_sha256"])
    slot_b = DualSlotEntry(1, 7, target, text_b, tbl_b, entry["table_b_sha256"])
    store.stage_atomic(slot_a, slot_b)
    assert store.live == (slot_a, slot_b)
    bad_b = DualSlotEntry(1, 7, target, text_b, tbl_b[:-8], hashlib.sha256(tbl_b[:-8]).hexdigest())
    with pytest.raises(V4ContractError):
      store.stage_atomic(slot_a, bad_b)
    assert store.live == (slot_a, slot_b), f"{vid}: bad slot B mutated live state"

    # C++ independent single + dual-slot atomic parity
    pa = tmp_path / f"{vid}_a.bin"
    pb = tmp_path / f"{vid}_b.bin"
    pa.write_bytes(tbl_a)
    pb.write_bytes(tbl_b)
    single = subprocess.run(
      [str(cpp_driver), "single", str(instances), str(text_b), str(pa)],
      check=True,
      capture_output=True,
      text=True,
    )
    cpp_meta = json.loads(single.stdout)
    assert cpp_meta["valid"] is True
    assert cpp_meta["words"] == dec_a["words"]
    assert cpp_meta["bytes"] == dec_a["bytes"]
    assert cpp_meta["chains"] == dec_a["header"]["chain_count"]
    assert cpp_meta["source_locks"] == dec_a["header"]["source_lock_count"]
    assert cpp_meta["last_use_enable"] == dec_a["header"]["last_use_enable"]
    assert cpp_meta["last_use_phase"] == dec_a["header"]["last_use_phase"]
    assert cpp_meta["last_use_wait_mask"] == dec_a["header"]["last_use_wait_mask"]

    dual = subprocess.run(
      [str(cpp_driver), "dual", str(instances), "7", str(text_b), str(pa), "7", str(text_b), str(pb)],
      check=True,
      capture_output=True,
      text=True,
    )
    dual_meta = json.loads(dual.stdout)
    assert dual_meta == {"attached": True, "rollback_verified": True, "epoch": 7}

  # Verify temporal reuse (six_chain: 12 distinct locks, expected_reads=32 each) vs same-version
  # fanout (Ex5 shared TK: 1 merged lock, expected_reads=64, cmask=0b1100, dep_mask=(1<<5)|(1<<6)).
  def _extract_locks(raw: bytes, hdr: dict[str, int]) -> list[tuple[int, ...]]:
    off = (
      HEADER_STRUCT.size
      + hdr["binding_count"] * BINDING_STRUCT.size
      + hdr["action_count"] * ACTION_STRUCT.size
      + hdr["operation_count"] * OPERATION_STRUCT.size
      + hdr["view_count"] * VIEW_STRUCT.size
      + hdr["chain_count"] * CHAIN_STRUCT.size
    )
    return [
      SOURCE_LOCK_STRUCT.unpack_from(raw, off + i * SOURCE_LOCK_STRUCT.size)
      for i in range(hdr["source_lock_count"])
    ]

  six_e = next(v for v in vecs if v["id"] == "six_chain_full_pool_dyn10")
  six_locks = _extract_locks(base64.b64decode(six_e["table_a_b64"]), six_e["expected_header"])
  assert len(six_locks) == 12
  for lk in six_locks:
    pk, _, _, _, _, _, cmask, ereads = lk
    assert pk == 0
    assert cmask != 0 and (cmask & (cmask - 1)) == 0, "temporal reuse must not merge distinct value_ids"
    assert ereads == 32

  ex5_e = next(v for v in vecs if v["id"] == "ex5_matmul_add_matmul_local_preload")
  ex5_locks = _extract_locks(base64.b64decode(ex5_e["table_a_b64"]), ex5_e["expected_header"])
  assert len(ex5_locks) == 3
  # Lock 0 is shared local TK consumed by chains 2 & 3 (upstream chain_acc events 5 & 6)
  assert ex5_locks[0][0] == 1  # local_frame
  assert ex5_locks[0][5] == ((1 << 5) | (1 << 6))
  assert ex5_locks[0][6] == 0b1100
  assert ex5_locks[0][7] == 64


def test_negative_binary_vectors_and_slot_b_corrupt_python_and_cpp_parity(
  cpp_driver: Path, tmp_path: Path
) -> None:
  doc = _load_vectors()
  negs = doc["negative_binary_vectors"]
  assert len(negs) >= 16
  good = doc["positive_vectors"][2]
  good_a = base64.b64decode(good["table_a_b64"])
  pa = tmp_path / "good_a.bin"
  pa.write_bytes(good_a)

  for entry in negs:
    nid = entry["id"]
    blob = base64.b64decode(entry["table_b64"])
    with pytest.raises(V4ContractError) as exc_info:
      decode_v4_table(blob, target_name=entry["target"], text_bytes=entry["text_bytes"])
    assert exc_info.value.code == entry["expected_python_code"], nid

    pb = tmp_path / f"neg_{nid}.bin"
    pb.write_bytes(blob)
    rc = subprocess.run(
      [str(cpp_driver), "single", str(entry["instances"]), str(entry["text_bytes"]), str(pb)],
      capture_output=True,
      text=True,
    )
    assert rc.returncode == 1, f"C++ failed to reject {nid}"
    assert json.loads(rc.stdout) == {"valid": False}

    # Verify corrupt slot B leaves fresh shadow store completely empty in C++
    if entry["instances"] == good["instances"] and entry["text_bytes"] == good["text_bytes"]:
      rc_dual = subprocess.run(
        [
          str(cpp_driver),
          "dual",
          "4",
          "9",
          str(good["text_bytes"]),
          str(pa),
          "9",
          str(good["text_bytes"]),
          str(pb),
        ],
        capture_output=True,
        text=True,
      )
      assert rc_dual.returncode == 1
      assert json.loads(rc_dual.stdout) == {"attached": False, "live_untouched": True}


def test_independent_size_domains_7888_boundary_and_unrolled_25_action_refusal() -> None:
  vecs = _load_vectors()["positive_vectors"]
  ex1 = copy.deepcopy(vecs[0]["policy_a"])
  # Pad binding name to hit EXACT 7888 B, then +1 byte to hit 7889 B
  base_len = len(canonical_policy_bytes(ex1))
  delta = POLICY_MAX_BYTES - base_len
  assert delta > 0
  ex1_exact = copy.deepcopy(ex1)
  ex1_exact["bindings"][0]["name"] = "X" * (1 + delta)
  assert len(canonical_policy_bytes(ex1_exact)) == POLICY_MAX_BYTES
  validate_v4_policy(ex1_exact, target_name="cu_c2_n4", text_bytes=SLOT_TEXT_MAX_BYTES)

  ex1_over = copy.deepcopy(ex1)
  ex1_over["bindings"][0]["name"] = "X" * (2 + delta)
  assert len(canonical_policy_bytes(ex1_over)) == POLICY_MAX_BYTES + 1
  with pytest.raises(V4ContractError) as exc_pol:
    validate_v4_policy(ex1_over, target_name="cu_c2_n4", text_bytes=256)
  assert exc_pol.value.code == "CU_POLICY_CAPACITY"

  # Text boundary: 4096 passes, 4100 fails
  with pytest.raises(V4ContractError) as exc_txt:
    validate_v4_policy(ex1, target_name="cu_c2_n4", text_bytes=SLOT_TEXT_MAX_BYTES + 4)
  assert exc_txt.value.code == "CU_SLOT_LAYOUT"

  # Naive unrolled 25-static-move 6-chain JSON exceeds 7888 B and MUST be rejected fail-closed
  six_25 = copy.deepcopy(vecs[3]["policy_a"])
  six_25["actions"] = (
    [{"kind": "phase", "instances": 2, "event": 0}]
    + [{"kind": "chain", "logical_slot": c // 3, "bank": (c % 3) % 2, "event": 1 + c} for c in range(6)]
    + [
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 0,
        "direction": "l2_to_frame",
        "l2_offset": c * 1024,
        "frame_offset": (c // 3) * 4096 + ((c % 3) % 2) * 1024,
        "byte_length": 1024,
        "event": 7 + c,
      }
      for c in range(6)
    ]
    + [
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 1,
        "direction": "l2_to_frame",
        "l2_offset": c * 1024,
        "frame_offset": (c // 3) * 4096 + 2048 + ((c % 3) % 2) * 1024,
        "byte_length": 1024,
        "event": 13 + c,
      }
      for c in range(6)
    ]
    + [
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 2,
        "direction": "frame_to_l2",
        "l2_offset": c * 512,
        "frame_offset": 8192 + (c // 3) * 1024 + ((c % 3) % 2) * 512,
        "byte_length": 512,
        "event": 19 + c,
      }
      for c in range(6)
    ]
  )
  six_25["events"] = (
    [{"after": []}]
    + [{"after": [0, 7 + c, 13 + c]} for c in range(6)]
    + [{"after": []} for _ in range(12)]
    + [{"after": [1 + c]} for c in range(6)]
  )
  assert len(canonical_policy_bytes(six_25)) > POLICY_MAX_BYTES
  with pytest.raises(V4ContractError) as exc_25:
    validate_v4_policy(six_25, target_name="cu_c2_n4", text_bytes=2048)
  assert exc_25.value.code == "CU_POLICY_CAPACITY"


def test_policy_semantic_refusals_and_u32_bounded_memory_subprocess() -> None:
  vecs = _load_vectors()["positive_vectors"]
  ex5_pre = copy.deepcopy(vecs[2]["policy_a"])

  # Mixed v3 schema sent to v4 validator -> CU_POLICY_VERSION
  v3_mix = copy.deepcopy(ex5_pre)
  v3_mix["schema"] = "cn_cu_setup_policy/v3"
  with pytest.raises(V4ContractError) as exc:
    validate_v4_policy(v3_mix, target_name="cu_c2_n4", text_bytes=2048)
  assert exc.value.code == "CU_POLICY_VERSION"

  # Ex5 Phase 0 falsely set as last_use -> CU_PHASE_ORDER
  bad_lu = copy.deepcopy(ex5_pre)
  bad_lu["last_use"] = {"mode": "final_matrix_wait", "final_phase": 0, "wait_events": [5, 6]}
  with pytest.raises(V4ContractError) as exc2:
    validate_v4_policy(bad_lu, target_name="cu_c2_n4", text_bytes=2048)
  assert exc2.value.code == "CU_PHASE_ORDER"

  # Local producer pointing to read-only view -> CU_OPERAND_SOURCE
  bad_loc = copy.deepcopy(ex5_pre)
  bad_loc["views"][7]["writable"] = False
  with pytest.raises(V4ContractError) as exc3:
    validate_v4_policy(bad_loc, target_name="cu_c2_n4", text_bytes=2048)
  assert exc3.value.code == "CU_OPERAND_SOURCE"

  # Value DAG cycle / forward reference -> CU_EVENT_CYCLE
  bad_dag = copy.deepcopy(ex5_pre)
  bad_dag["values"][9] = {"op": "narrow_rne", "in": [25]}
  with pytest.raises(V4ContractError) as exc4:
    validate_v4_policy(bad_dag, target_name="cu_c2_n4", text_bytes=2048)
  assert exc4.value.code == "CU_EVENT_CYCLE"

  # Direct FP32 passthrough from chain_acc into fadd without narrow_rne -> CU_DIRECT_FP32_PASSTHROUGH
  bad_pass = copy.deepcopy(ex5_pre)
  bad_pass["values"][13] = {"op": "fadd", "in": [7, 12]}
  with pytest.raises(V4ContractError) as exc_pass:
    validate_v4_policy(bad_pass, target_name="cu_c2_n4", text_bytes=2048)
  assert exc_pass.value.code == "CU_DIRECT_FP32_PASSTHROUGH"

  # Joint values + chain_inputs + chain_acc self-cycle -> CU_EVENT_CYCLE
  bad_joint_cyc = copy.deepcopy(ex5_pre)
  # Make chain 0's input b depend on chain 0's own output via v21 (shape [32, 16], bf16)
  bad_joint_cyc["chain_inputs"][0]["b"] = 21
  with pytest.raises(V4ContractError) as exc_cyc:
    validate_v4_policy(bad_joint_cyc, target_name="cu_c2_n4", text_bytes=2048)
  assert exc_cyc.value.code == "CU_EVENT_CYCLE"

  # Dead/unclaimed chain unreachable from outputs -> CU_DEAD_CHAIN
  bad_dead = copy.deepcopy(ex5_pre)
  bad_dead["outputs"][1]["value_id"] = 24  # both outputs read chain 2; chain 3 is unclaimed
  with pytest.raises(V4ContractError) as exc_dead:
    validate_v4_policy(bad_dead, target_name="cu_c2_n4", text_bytes=2048)
  assert exc_dead.value.code == "CU_DEAD_CHAIN"

  # Extra field on values[i] -> CU_TABLE
  bad_extra = copy.deepcopy(ex5_pre)
  bad_extra["values"][0]["unexpected"] = 1
  with pytest.raises(V4ContractError) as exc_extra:
    validate_v4_policy(bad_extra, target_name="cu_c2_n4", text_bytes=2048)
  assert exc_extra.value.code == "CU_TABLE"

  # Invalid binding_select.layout -> CU_OUTPUT_LAYOUT
  ex1_bs = copy.deepcopy(vecs[0]["policy_a"])
  ex1_bs["values"][0] = {
    "op": "binding_select",
    "binding": 0,
    "offsets": [0],
    "slice_bytes": 16,
    "dtype": "bf16",
    "shape": [8],
    "layout": "invalid_layout",
    "selector_binding": 0,
    "selector_offset": 0,
  }
  with pytest.raises(V4ContractError) as exc_bs:
    validate_v4_policy(ex1_bs, target_name="cu_c2_n4", text_bytes=256)
  assert exc_bs.value.code == "CU_OUTPUT_LAYOUT"

  # Segment exceeding MAX_NODES_PER_SEGMENT (32) -> CU_POLICY_CAPACITY
  ex1_big = copy.deepcopy(vecs[0]["policy_a"])
  # Build a 33-node balanced/wide fadd DAG with depth <= 16 rooted at a single output
  ex1_big["values"] = [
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
  # Add 16 const_fp32 leaves + tree fadd reductions (>32 reachable nodes, depth <= 16)
  for k in range(16):
    ex1_big["values"].append({"op": "const_fp32", "bits": 0x3F800000 + k})
  layer = [1, *range(2, 18)]
  while len(layer) > 1:
    nxt_layer: list[int] = []
    for j in range(0, len(layer), 2):
      if j + 1 < len(layer):
        ex1_big["values"].append({"op": "fadd", "in": [layer[j], layer[j + 1]]})
        nxt_layer.append(len(ex1_big["values"]) - 1)
      else:
        nxt_layer.append(layer[j])
    layer = nxt_layer
  ex1_big["values"].append({"op": "narrow_rne", "in": [layer[0]]})
  ex1_big["outputs"][0]["value_id"] = len(ex1_big["values"]) - 1
  with pytest.raises(V4ContractError) as exc_seg:
    validate_v4_policy(ex1_big, target_name="cu_c2_n4", text_bytes=256)
  assert exc_seg.value.code == "CU_POLICY_CAPACITY"

  # Preload external ref whose MOVE frame span does not cover chain operand -> CU_OPERAND_SOURCE
  bad_span = copy.deepcopy(ex5_pre)
  bad_span["chains"][2]["b_ref"] = 0  # MOVE 0 covers [0, 1024), while chain 2 b span is [4096, 5120)
  with pytest.raises(V4ContractError) as exc_span:
    validate_v4_policy(bad_span, target_name="cu_c2_n4", text_bytes=2048)
  assert exc_span.value.code == "CU_OPERAND_SOURCE"

  # Chain event missing causal dependency on owning phase event -> CU_EVENT_PRODUCER
  bad_ph_dep = copy.deepcopy(ex5_pre)
  bad_ph_dep["events"][5]["after"] = [0, 1]  # drops owning phase 0 event 4
  with pytest.raises(V4ContractError) as exc_ph_dep:
    validate_v4_policy(bad_ph_dep, target_name="cu_c2_n4", text_bytes=2048)
  assert exc_ph_dep.value.code == "CU_EVENT_PRODUCER"

  # Bounded-memory subprocess check: huge encodable U32 byte_length=4294967294 & K=4294967295
  script = """
import copy, json, resource
from pathlib import Path
from hardware.coral_nexus.verification.contracts.cu_v4_codec import V4ContractError, validate_v4_policy

resource.setrlimit(resource.RLIMIT_AS, (512 * 1024 * 1024, 512 * 1024 * 1024))
vecs = json.loads(Path("hardware/coral_nexus/protocol/cu_exec_v4_known_vectors.json").read_bytes())
base = vecs["positive_vectors"][2]["policy_a"]

huge_slice = copy.deepcopy(base)
huge_slice["bindings"][0]["byte_length"] = 4294967294
huge_slice["values"][0]["byte_length"] = 4294967294
huge_slice["values"][0]["shape"] = [2147483647, 1]
try:
  validate_v4_policy(huge_slice, target_name="cu_c2_n4", text_bytes=2048)
  raise SystemExit(2)
except V4ContractError:
  pass

huge_k = copy.deepcopy(base)
huge_k["chains"][2]["k"] = 4294967295
try:
  validate_v4_policy(huge_k, target_name="cu_c2_n4", text_bytes=2048)
  raise SystemExit(3)
except V4ContractError as exc:
  assert exc.code == "CU_PRELOAD_OVERFLOW", exc.code
print("U32_BOUNDED_OK")
"""
  res = subprocess.run(
    [sys.executable, "-c", script],
    cwd=REPO,
    env={**os.environ, "PYTHONPATH": str(REPO)},
    check=True,
    capture_output=True,
    text=True,
  )
  assert "U32_BOUNDED_OK" in res.stdout


def test_lean_v4_cold_replay_axioms_and_negative_mutants(tmp_path: Path) -> None:
  assert LEAN_V429.is_file(), f"Lean 4.29.0 toolchain missing at {LEAN_V429}"

  def run_lean(work: Path) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "LEAN_PATH": str(work)}
    subprocess.run(
      [str(LEAN_V429), "-o", "CapacityReview.olean", "CapacityReview.lean"], cwd=work, check=True
    )
    subprocess.run([str(LEAN_V429), "-o", "V4Spec.olean", "V4Spec.lean"], cwd=work, env=env, check=True)
    return subprocess.run(
      [str(LEAN_V429), "V4Capacity.lean"], cwd=work, env=env, capture_output=True, text=True
    )

  clean = tmp_path / "clean"
  clean.mkdir()
  for fn in ("CapacityReview.lean", "V4Spec.lean", "V4Capacity.lean"):
    shutil.copy2(FORMAL / fn, clean / fn)
  res = run_lean(clean)
  assert res.returncode == 0, res.stderr
  assert "sorryAx" not in res.stdout and "sorryAx" not in res.stderr
  axiom_lines = re.findall(r"depends on axioms: \[([^\]]+)\]", res.stdout)
  assert len(axiom_lines) >= 4
  for line in axiom_lines:
    used = {a.strip() for a in line.split(",")}
    assert used <= APPROVED_AXIOMS, f"unapproved Lean axioms: {used - APPROVED_AXIOMS}"

  # Three compiling negative-control mutants must each FAIL Lean checking on the targeted theorem
  mutants = [
    ("weaken_table_bound_1500", "V4Spec.lean", "words c ≤ 1501", "words c ≤ 1500"),
    (
      "drop_producer_kind_from_source_key",
      "V4Spec.lean",
      "(k.owner, k.producerKind,",
      "(k.owner, ProducerKind.externalMove,",
    ),
    ("remove_final_phase_guard_last_use", "V4Spec.lean", "(phase == s.finalPhase)", "true"),
  ]
  for name, target_file, old, new in mutants:
    mdir = tmp_path / f"mut_{name}"
    mdir.mkdir()
    for fn in ("CapacityReview.lean", "V4Spec.lean", "V4Capacity.lean"):
      shutil.copy2(FORMAL / fn, mdir / fn)
    src = (mdir / target_file).read_text(encoding="utf-8")
    assert old in src, f"mutant anchor missing for {name}"
    (mdir / target_file).write_text(src.replace(old, new, 1), encoding="utf-8")
    mres = run_lean(mdir)
    assert mres.returncode != 0, f"Lean mutant {name} unexpectedly passed!"
