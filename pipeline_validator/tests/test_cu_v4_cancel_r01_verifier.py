"""R01 (P0) boundary tests for cancel/reset/reuse independent derivation & oracle verification.

Verifies that cancel/reset/reuse verification:
1. Derives exact output filenames, lengths, input sets, and independent oracle evaluation strictly
   from external registration, compiled program bindings (`compile_cu_v4` + `output_bindings`), and
   real Gen-2 owners reconstructed from `boundary.json` (never from capture `services.json`/
   `window.json`/`manifest.json`).
2. Works generically on unseen valid cancel programs (e.g. `ctx1`-only pin with 16B `ctx1_Y` output
   and multi-output `ctx0_Y0`/`ctx0_Y1` programs), not just the 11 V4-25 cancel points.
3. Strictly distinguishes Plan §9.3 verdicts:
   - `FAIL` (1): wrong value/length/digest/oracle, cross-side divergence, empty boundary, wrong
     Gen-2 owner/flags (`prior_gen_flags`), `report.json` divergence, renamed output keys.
   - `INCOMPLETE` (2): missing `ctx{c}_*.bin`, missing `gen2_inputs/` or input file, missing
     `boundary.json`, missing release package.
   - `input_error` (3): `alias-input` / unwitnessed extra `Y.bin`, `alias_omit_official`,
     `downgrade_resigned_Y`, empty `pins`, wrong `library_sha256` on normal or passive, wrong
     `elf_sha256`, wrong boundary `session`/`package_hash`, symlink, unregistered cancel point.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from hardware.coral_nexus.verification.checkers.cu_v4_cancel_check import (
  BOUNDARY_SCHEMA,
  CancelCheckError,
  resolve_cancel_row_contracts,
  verify_cancel_point_r01,
  verify_cancel_point_r02,
)
from hardware.coral_nexus.verification.checkers.cu_v4_examples_verifier import (
  VerifierError,
  _check_cancel_reset_raw,
  _eval_arch_oracle_spec,
)
from hardware.coral_nexus.verification.checkers.cu_v4_r07_r08_check import (
  HISTORICAL_PUBLISHED_R3_WITNESS_SHA256,
  attach_historical_regrade_marker,
)
from hardware.coral_nexus.verification.oracle.cu_v4_example_inputs import (
  build_example_inputs,
  evaluate_example_oracle,
)
from pipeline_validator.cosim.cu_execution import compile_cu_v4
from pipeline_validator.cosim.run import REPO_ROOT

H = REPO_ROOT / "hardware/coral_nexus"
R3_ROOT = REPO_ROOT / "out/coral_nexus/n4-examples/attempt-v4-25-r3"
ALIAS_INPUT = REPO_ROOT / "out/coral_nexus/V4-review-a445c91-7n9h2p_v/alias-input"
_HIST_R3_ARCH: dict[str, Any] = {}
attach_historical_regrade_marker(_HIST_R3_ARCH, HISTORICAL_PUBLISHED_R3_WITNESS_SHA256)


def _sha256_bytes(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
  return _sha256_bytes(path.read_bytes())


def _write_json(path: Path, obj: Any) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text(json.dumps(obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _seed_synthetic_ctx1_pow_cancel(tmp_path: Path) -> tuple[Path, Path, dict[str, Any]]:
  """Build a self-contained unseen valid cancel capture for `ctx1`-only `cu_n4_pow` (16B `ctx1_Y`)."""
  sys.path.insert(0, str(H / "scripts/lib"))
  cu_kernel_build: Any = importlib.import_module("cu_kernel_build")

  root = tmp_path / "unseen_ctx1_pow"
  root.mkdir(parents=True)
  cfg_src = H / "configs/cu_c2_n4.yaml"
  cfg_p = root / "configs/cu_c2_n4.yaml"
  cfg_p.parent.mkdir(parents=True)
  shutil.copyfile(cfg_src, cfg_p)
  cfg_dict = yaml.safe_load(cfg_p.read_bytes())

  # Build metadata & library satisfying offline `verify_exec_receipt` (zero dlopen).
  from hardware.coral_nexus.scripts.lib.cu_exec_multi_sources import source_receipt
  from hardware.coral_nexus.scripts.lib.sources_tool import MANIFEST_SCHEMA, load_yaml_limited, parse_series
  from pipeline_validator.cosim import cu_exec_abi as cu_exec
  from pipeline_validator.cosim.cu_abi import expected_library_identity
  from pipeline_validator.package.cu_policy_contract import V4_SEAL_SHA256

  lock = json.loads((H / "env/sources.lock").read_bytes())
  archive = next(r["archive_sha256"] for r in lock["sources"] if r["name"] == "coralnpu")
  overlay_entries = load_yaml_limited(REPO_ROOT / lock["overlay"])["entries"]
  patches = parse_series(REPO_ROOT / lock["patches"]["series"])
  manifest_obj = {
    "schema": MANIFEST_SCHEMA,
    "lock": "hardware/coral_nexus/env/sources.lock",
    "sources": {"coralnpu": {"archive_sha256": archive}},
    "overlay_applied": sorted(f"{e['source']}:{e['dst']}" for e in overlay_entries),
    "patches_applied": sorted(f"{s}:{p}" for s, p in patches),
    "work_tree_digest": "ab" * 32,
  }
  bdir = root / "builds_sync/v4_n4"
  (bdir / "work").mkdir(parents=True)
  lib_bytes = b"\x7fELF_SYNTH_V4_N4_CANCEL_TEST"
  lib_sha = _sha256_bytes(lib_bytes)
  (bdir / "libcn_cosim.so").write_bytes(lib_bytes)
  mat_bytes = (json.dumps(manifest_obj, sort_keys=True) + "\n").encode("utf-8")
  (bdir / "work/materialize_manifest.json").write_bytes(mat_bytes)
  expect = cu_exec.expected_exec_digests(target=cfg_dict, table_version=4)
  v4_pins = cu_exec.expected_v4_session_pins()
  meta_doc = {
    "schema": "cn_cosim_build/v1",
    "target": "cu_c2_n4",
    "context_count": 2,
    "constraints_sha256": expect["target"].hex(),
    "bazel_target": "//sim/cabi:libcn_cosim_cu_exec_v4_n4.so",
    "library_sha256": lib_sha,
    "materialize_manifest_sha256": _sha256_bytes(mat_bytes),
    "cu_source_sha256": source_receipt(REPO_ROOT, manifest_obj),
    "vme_native": False,
    "cu_transport": False,
    "cu_exec_n1": False,
    "cu_exec_v4_n4": True,
    "provider_readback": {
      "schema": "cn_provider_readback/v1",
      "dlopen": "ok",
      "symbols": {
        "bp_abi_info": {
          "exported": True,
          "session_abi": 2,
          "layout_identity": expected_library_identity().hex(),
        },
        "bp_cu_caps": {"exported": True, "rc": 0, "cu_transport_abi": 1},
      },
    },
    "cu_exec_v4_n4_readback": {
      "schema": "cn_cu_exec_v4_n4_readback/v4",
      "interface_seal_sha256": V4_SEAL_SHA256,
      "session_pins": v4_pins,
      "caps": {
        "version": 4,
        "tile_count": 1,
        "context_count": 2,
        "physical_instance_count": 4,
        "contract_sha256": expect["contract"].hex(),
        "target_caps_sha256": expect["target"].hex(),
        "t002_candidate_sha256": expect["t002"].hex(),
      },
    },
  }
  _write_json(bdir / "build_meta.json", meta_doc)
  rcpt_sha = _sha256_file(bdir / "build_meta.json")

  # Real compiled `cu_n4_pow` release package (`X` 16B r -> `Y` 16B w).
  pow_bind = yaml.safe_load((H / "kernels/bindings/cu_n4_pow.yaml").read_bytes())
  pkg_rel = "architecture/_cancel_pkgs/unseen_pow/rel_unseen_pow_n4"
  pkg_dir = root / pkg_rel
  cu_kernel_build.build(pow_bind, cfg_dict, pkg_dir)

  epoch = (1 << 44) + 901
  prog, _, _ = compile_cu_v4({"A": pkg_dir, "B": pkg_dir}, {1: "B"}, (1,), cfg_p, cfg_dict, epoch)
  ident_b = prog.projections[1].identity
  pkg_hash_b = ident_b.package_hash.hex()
  elf_sha_b = _sha256_file(pkg_dir / "B/image.elf")

  bundle = build_example_inputs("cu_n4_pow", "default_v4_25")
  ora = evaluate_example_oracle("cu_n4_pow", {1: bundle.logical_by_ctx[1]})
  x_bytes = bundle.packed_by_ctx[1]["X"]
  y_bytes = ora.expected_by_ctx[1].outputs["Y"]
  vme_f = int(ora.expected_by_ctx[1].vme_flags)
  rvv_f = int(ora.expected_by_ctx[1].rvv_flags)
  x_sha = _sha256_bytes(x_bytes)
  y_sha = _sha256_bytes(y_bytes)

  cdir = root / "architecture/custom_cancel_pow_n4/mid_pow_cancel"
  (cdir / "gen2_inputs").mkdir(parents=True)
  (cdir / "gen2_inputs/ctx1_X.bin").write_bytes(x_bytes)

  tk1 = {
    "context_handle": 0,
    "dispatch_ordinal": 0,
    "launch_generation": 0,
    "root_launch_generation": 0,
    "task_id": 0,
  }
  tk2 = {
    "context_handle": 0,
    "dispatch_ordinal": 0,
    "launch_generation": 1,
    "root_launch_generation": 1,
    "task_id": 0,
  }
  descs_g1 = [
    {
      "binding_bytes": 16,
      "binding_generation": 1,
      "binding_id": 1,
      "binding_offset": 0,
      "bytes": 16,
      "desc_index": 0,
      "dir_in": 1,
      "frame_offset": 0,
      "readable": 1,
      "writable": 0,
    },
    {
      "binding_bytes": 16,
      "binding_generation": 1,
      "binding_id": 2,
      "binding_offset": 0,
      "bytes": 16,
      "desc_index": 1,
      "dir_in": 0,
      "frame_offset": 64,
      "readable": 0,
      "writable": 1,
    },
  ]
  descs_g2 = [dict(d, binding_generation=2) for d in descs_g1]
  admissions = [
    {
      "bindings": descs_g1,
      "frame_generation": 1,
      "owner": {"ctx_generation": 0, "ctx_slot": 1, "task_key": tk1, "tile_id": 0},
    },
    {
      "bindings": descs_g2,
      "frame_generation": 2,
      "owner": {"ctx_generation": 1, "ctx_slot": 1, "task_key": tk2, "tile_id": 0},
    },
  ]

  reset_phases = [
    {
      "ack_edge": 210,
      "evidence_mask": 0,
      "pending_to_reset": 0,
      "phase": "FREEZE_ISSUE",
      "run_generation": 1,
    },
    {
      "ack_edge": 215,
      "evidence_mask": 0,
      "pending_to_reset": 0,
      "phase": "CANCEL_UNISSUED",
      "run_generation": 1,
    },
    {
      "ack_edge": 220,
      "evidence_mask": 63,
      "outstanding_at_drain": 0,
      "pending_to_reset": 0,
      "phase": "DRAIN",
      "run_generation": 1,
    },
    {
      "ack_edge": 225,
      "evidence_mask": 0,
      "pending_to_reset": 0,
      "phase": "MARK_EVENTS",
      "run_generation": 1,
    },
    {
      "ack_edge": 230,
      "evidence_mask": 0,
      "pending_to_reset": 0,
      "phase": "INVALIDATE_RESIDENCY",
      "py_inv_mask": 2,
      "rtl_inv_mask": 2,
      "run_generation": 1,
    },
    {
      "ack_edge": 235,
      "evidence_mask": 0,
      "pending_to_reset": 0,
      "phase": "REBUILD_CREDIT",
      "run_generation": 1,
    },
    {
      "ack_edge": 240,
      "evidence_mask": 0,
      "pending_to_reset": 0,
      "phase": "RESUME_DONE",
      "run_generation": 1,
    },
  ]
  bnd_messages: list[dict[str, Any]] = (
    [
      {
        "edge": 10,
        "fields": {"txn_id": 1, "ctx_slot": 1, "ctx_generation": 0, **d},
        "seq": i,
        "type": "TASK_BIND_DESC",
      }
      for i, d in enumerate(descs_g1)
    ]
    + [
      {
        "edge": 12,
        "fields": {
          "ctx_generation": 0,
          "ctx_slot": 1,
          "desc_count": 2,
          "package_hash": pkg_hash_b,
          "program_epoch": epoch,
          "program_id": ident_b.program_id,
          "txn_id": 1,
          "version": ident_b.program_version,
        },
        "seq": 2,
        "type": "TASK_BIND",
      },
      {
        "edge": 200,
        "fields": {**tk1, "status": "RESET", "first_fault_ref": 0},
        "seq": 3,
        "type": "TASK_COMPLETION",
      },
    ]
    + [
      {
        "edge": rp["ack_edge"],
        "fields": {"phase": rp["phase"], "run_generation": rp["run_generation"]},
        "seq": 10 + i,
        "type": "RESET_PHASE_ACK",
      }
      for i, rp in enumerate(reset_phases)
    ]
    + [
      {
        "edge": 310,
        "fields": {"txn_id": 2, "ctx_slot": 1, "ctx_generation": 1, **d},
        "seq": 20 + i,
        "type": "TASK_BIND_DESC",
      }
      for i, d in enumerate(descs_g2)
    ]
    + [
      {
        "edge": 312,
        "fields": {
          "ctx_generation": 1,
          "ctx_slot": 1,
          "desc_count": 2,
          "package_hash": pkg_hash_b,
          "program_epoch": epoch + 1,
          "program_id": ident_b.program_id,
          "txn_id": 2,
          "version": ident_b.program_version,
        },
        "seq": 22,
        "type": "TASK_BIND",
      },
      {
        "edge": 500,
        "fields": {**tk2, "status": "DONE", "first_fault_ref": 0},
        "seq": 23,
        "type": "TASK_COMPLETION",
      },
    ]
  )
  bnd_tickets = [
    {
      "accepted_edge": 50,
      "bindings": [
        {"binding_id": 1, "bytes": 16, "generation": 1},
        {"binding_id": 2, "bytes": 16, "generation": 1},
      ],
      "ctx_generation": 0,
      "ctx_slot": 1,
      "epoch": epoch,
      "package_hash": pkg_hash_b,
      "program_id": ident_b.program_id,
      "slot": ident_b.slot_address,
      "task_key": tk1,
      "txn_id": 1,
      "version": ident_b.program_version,
    },
    {
      "accepted_edge": 350,
      "bindings": [
        {"binding_id": 1, "bytes": 16, "generation": 2},
        {"binding_id": 2, "bytes": 16, "generation": 2},
      ],
      "ctx_generation": 1,
      "ctx_slot": 1,
      "epoch": epoch + 1,
      "package_hash": pkg_hash_b,
      "program_id": ident_b.program_id,
      "slot": ident_b.slot_address,
      "task_key": tk2,
      "txn_id": 2,
      "version": ident_b.program_version,
    },
  ]

  flags_doc = [{"ctx_generation": 1, "ctx_slot": 1, "rvv": rvv_f, "vme": vme_f}]
  svc_doc: dict[str, Any] = {
    "cancel_point": "mid_pow_cancel",
    "cancel_reuse_anchors": {"reset_phases": {rp["phase"]: rp["ack_edge"] for rp in reset_phases}},
    "full_tile_rtl": True,
    "gen1_owners": [{"ctx_generation": 0, "ctx_slot": 1, "first_edge": 50, "last_edge": 200}],
    "gen2_owners": [{"ctx_generation": 1, "ctx_slot": 1, "first_edge": 350, "last_edge": 505}],
    "gen2_result": {
      "bitwise_exact": True,
      "fatal_code": 0,
      "faults": [],
      "flags": flags_doc,
      "output_sha256": {"ctx1_Y": y_sha},
      "proto_err": 0,
    },
    "immutability": {"ev_done_overwritten": 0, "gen1_y_sentinel_intact": True},
    "instances": 4,
    "late_echoes": {"any_echo_accepted": False},
    "port_reset_called": False,
    "provider": "cu_exec_v4_n4",
    "reset_phases": reset_phases,
    "same_dut_continuous": True,
    "seq_continuity": {"credits_conserved": True, "t2g_seq_gap_seen": 0},
    "slot_reuse": [],
    "timeout_seen": False,
    "verdict": "PASS",
    "w1_conservation": {"reserves": 2, "releases": 2, "used_pairs_end": 0, "used_terminals_end": 0},
    "window_edges": {
      "gen1_start": 1,
      "gen1_end": 200,
      "reset_start": 205,
      "reset_end": 240,
      "gen2_start": 241,
      "gen2_end": 505,
      "total_posedges": 505,
    },
  }
  win_doc = {
    "admissions": admissions,
    "closed": True,
    "first_edge": 1,
    "flags": flags_doc,
    "group_end_cycle": 520,
    "incomplete": None,
    "outputs": {"ctx1_Y": y_sha},
    "status": {"0": {"posedge_count": 505}},
  }
  oracle_spec = {
    "kind": "formal_example",
    "example": "cu_n4_pow",
    "input_spec_id": "default_v4_25",
    "pins": [1],
  }
  for side, nonce in (("normal", "11" * 16), ("passive", "22" * 16)):
    sdir = cdir / side
    sdir.mkdir(parents=True)
    man_doc = {
      "admissions": admissions,
      "build_receipt_sha256": rcpt_sha,
      "cancel_point": "mid_pow_cancel",
      "card": "V4-16",
      "case": "custom_cancel_pow_n4_mid_pow_cancel",
      "elf_sha256": {"B": elf_sha_b},
      "epoch": epoch,
      "g1_slots": {"1": "B"},
      "g2_slots": {"1": "B"},
      "gen1_inputs_sha256": {"ctx1_X": x_sha},
      "gen2_inputs_sha256": {"ctx1_X": x_sha},
      "inputs_sha256": {"ctx1_X": x_sha},
      "instances": 4,
      "library_sha256": lib_sha,
      "mode": side,
      "nonce": nonce,
      "oracle_spec": oracle_spec,
    }
    _write_json(sdir / "manifest.json", man_doc)
    _write_json(sdir / "window.json", win_doc)
    _write_json(sdir / "services.json", svc_doc)
    (sdir / "retirements.jsonl").write_text('{"edge":500}\n', encoding="utf-8")
    (sdir / "ctx1_Y.bin").write_bytes(y_bytes)
    bnd_doc = {
      "schema": BOUNDARY_SCHEMA,
      "session": _sha256_file(sdir / "manifest.json"),
      "last_edge": 505,
      "beat_count": 40,
      "routes": [{"ctx_slot": 1, "enqueue_edge": 1, "route_seq": 0, "task_key": tk1}],
      "tickets": bnd_tickets,
      "reply_queue": [],
      "messages": bnd_messages,
    }
    _write_json(sdir / "boundary.json", bnd_doc)

  _write_json(cdir / "passive/request.json", {"run": "33" * 32})
  (cdir / "passive/edges.jsonl").write_text('{"schema":"cn_cu_edges/v1"}\n', encoding="utf-8")
  _write_json(cdir / "report.json", svc_doc)

  arch_spec = {
    "cancel_contracts": {
      "custom_cancel_pow_n4": {
        "mid_pow_cancel": {
          "instances": 4,
          "g1_pins": [1],
          "g1_slots": {"1": "B"},
          "g2_pins": [1],
          "g2_slots": {"1": "B"},
          "oracle_kind": "formal_example",
          "oracle_params": {"example": "cu_n4_pow", "input_spec_id": "default_v4_25"},
          "pkg_relpath": pkg_rel,
        }
      }
    }
  }
  return root, cdir, arch_spec


def _run_unseen(root: Path, cdir: Path, arch_spec: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
  row_spec = {
    "id": "custom_cancel_pow_n4",
    "raw_relpath": "architecture/custom_cancel_pow_n4",
    "cancel_points": ["mid_pow_cancel"],
  }
  _, contracts = resolve_cancel_row_contracts(row_spec, arch_spec)
  return verify_cancel_point_r01(
    root,
    cdir,
    row_id="custom_cancel_pow_n4",
    cp="mid_pow_cancel",
    row_contracts=contracts,
    seen_inodes={},
    seen_nonces={},
    forbidden_nonces=set(),
    eval_oracle_fn=_eval_arch_oracle_spec,
  )


def test_r01_unseen_ctx1_only_program_pristine_and_verdict_boundaries(tmp_path: Path) -> None:
  """Unseen valid `ctx1`-only program derives `ctx1_Y.bin` (16B) and separates 1 vs 2 vs 3."""
  base_root, base_cdir, arch_spec = _seed_synthetic_ctx1_pow_cancel(tmp_path)

  # 0. Pristine unseen program passes!
  p_svc, _ = _run_unseen(base_root, base_cdir, arch_spec)
  assert p_svc["verdict"] == "PASS"

  def _clone(name: str) -> tuple[Path, Path]:
    dst = tmp_path / f"mut_{name}"
    shutil.copytree(base_root, dst)
    return dst, dst / "architecture/custom_cancel_pow_n4/mid_pow_cancel"

  # --- Wrong value -> FAIL (1) ---
  # 1a. Single-side 1-bit flip on passive/ctx1_Y.bin
  r, c = _clone("flip_passive")
  raw = bytearray((c / "passive/ctx1_Y.bin").read_bytes())
  raw[0] ^= 0x01
  (c / "passive/ctx1_Y.bin").write_bytes(bytes(raw))
  with pytest.raises(CancelCheckError, match="first_diff_byte=0") as exc:
    _run_unseen(r, c, arch_spec)
  assert exc.value.verdict == "FAIL"

  # 1b. Both sides flipped + re-signed in window/services/report -> independent oracle catches!
  r, c = _clone("resign_both_bad_y")
  bad = bytearray((c / "passive/ctx1_Y.bin").read_bytes())
  bad[0] ^= 0x01
  bad_b = bytes(bad)
  bad_sha = _sha256_bytes(bad_b)
  for side in ("normal", "passive"):
    (c / side / "ctx1_Y.bin").write_bytes(bad_b)
    w = json.loads((c / side / "window.json").read_text())
    w["outputs"]["ctx1_Y"] = bad_sha
    _write_json(c / side / "window.json", w)
    s = json.loads((c / side / "services.json").read_text())
    s["gen2_result"]["output_sha256"]["ctx1_Y"] = bad_sha
    _write_json(c / side / "services.json", s)
  rep = json.loads((c / "report.json").read_text())
  rep["gen2_result"]["output_sha256"]["ctx1_Y"] = bad_sha
  _write_json(c / "report.json", rep)
  with pytest.raises(CancelCheckError, match=r"independent oracle mismatch.*ctx1_Y") as exc:
    _run_unseen(r, c, arch_spec)
  assert exc.value.verdict == "FAIL"

  # 1c. Truncated output (16B -> 8B) + re-signed -> length mismatch against compiled binding!
  r, c = _clone("truncated_y")
  short_b = (c / "passive/ctx1_Y.bin").read_bytes()[:8]
  short_sha = _sha256_bytes(short_b)
  for side in ("normal", "passive"):
    (c / side / "ctx1_Y.bin").write_bytes(short_b)
    w = json.loads((c / side / "window.json").read_text())
    w["outputs"]["ctx1_Y"] = short_sha
    _write_json(c / side / "window.json", w)
    s = json.loads((c / side / "services.json").read_text())
    s["gen2_result"]["output_sha256"]["ctx1_Y"] = short_sha
    _write_json(c / side / "services.json", s)
  rep = json.loads((c / "report.json").read_text())
  rep["gen2_result"]["output_sha256"]["ctx1_Y"] = short_sha
  _write_json(c / "report.json", rep)
  with pytest.raises(CancelCheckError, match="length 8 != compiled binding 16") as exc:
    _run_unseen(r, c, arch_spec)
  assert exc.value.verdict == "FAIL"

  # 1d. Prior-gen flags (ctx_generation=0 instead of Gen-2 ctx_generation=1) -> FAIL!
  r, c = _clone("prior_gen_flags")
  for p in (
    c / "normal/window.json",
    c / "passive/window.json",
    c / "normal/services.json",
    c / "passive/services.json",
    c / "report.json",
  ):
    doc = json.loads(p.read_text())
    if "flags" in doc:
      doc["flags"][0]["ctx_generation"] = 0
    if "gen2_result" in doc:
      doc["gen2_result"]["flags"][0]["ctx_generation"] = 0
    _write_json(p, doc)
  with pytest.raises(CancelCheckError, match="Gen-2 flags mismatch") as exc:
    _run_unseen(r, c, arch_spec)
  assert exc.value.verdict == "FAIL"

  # 1e. Empty boundary.json with valid schema & session digest -> FAIL!
  r, c = _clone("empty_boundary")
  for side in ("normal", "passive"):
    _write_json(
      c / side / "boundary.json",
      {
        "schema": BOUNDARY_SCHEMA,
        "session": _sha256_file(c / side / "manifest.json"),
        "last_edge": 505,
        "beat_count": 0,
        "routes": [],
        "tickets": [],
        "reply_queue": [],
        "messages": [],
      },
    )
  with pytest.raises(CancelCheckError, match=r"boundary\.json is empty") as exc:
    _run_unseen(r, c, arch_spec)
  assert exc.value.verdict == "FAIL"

  # 1f. Output key renamed to "Y" without extra file -> FAIL!
  r, c = _clone("renamed_key_y_no_extra")
  for p in (
    c / "normal/window.json",
    c / "passive/window.json",
    c / "normal/services.json",
    c / "passive/services.json",
    c / "report.json",
  ):
    doc = json.loads(p.read_text())
    if "outputs" in doc:
      doc["outputs"] = {"Y": doc["outputs"]["ctx1_Y"]}
    if "gen2_result" in doc:
      doc["gen2_result"]["output_sha256"] = {"Y": doc["gen2_result"]["output_sha256"]["ctx1_Y"]}
    _write_json(p, doc)
  with pytest.raises(CancelCheckError, match="!= derived") as exc:
    _run_unseen(r, c, arch_spec)
  assert exc.value.verdict == "FAIL"

  # --- Missing artifact -> INCOMPLETE (2) ---
  # 2a. Missing passive/ctx1_Y.bin
  r, c = _clone("missing_y")
  (c / "passive/ctx1_Y.bin").unlink()
  with pytest.raises(CancelCheckError, match=r"missing required Gen-2 output passive/ctx1_Y\.bin") as exc:
    _run_unseen(r, c, arch_spec)
  assert exc.value.verdict == "INCOMPLETE"

  # 2b. Missing gen2_inputs/ directory
  r, c = _clone("missing_gen2_dir")
  shutil.rmtree(c / "gen2_inputs")
  with pytest.raises(CancelCheckError, match="missing gen2_inputs/") as exc:
    _run_unseen(r, c, arch_spec)
  assert exc.value.verdict == "INCOMPLETE"

  # 2c. Missing normal/boundary.json
  r, c = _clone("missing_boundary")
  (c / "normal/boundary.json").unlink()
  with pytest.raises(CancelCheckError, match=r"boundary\.json") as exc:
    _run_unseen(r, c, arch_spec)
  assert exc.value.verdict == "INCOMPLETE"

  # --- Wrong identity / alias / downgrade / empty pins -> input_error (3) ---
  # 3a. R01 alias attack (add Y.bin on both sides, rename keys, flip passive/ctx1_Y.bin)
  r, c = _clone("alias_attack")
  for side in ("normal", "passive"):
    shutil.copyfile(c / side / "ctx1_Y.bin", c / side / "Y.bin")
    w = json.loads((c / side / "window.json").read_text())
    w["outputs"] = {"Y": w["outputs"]["ctx1_Y"]}
    _write_json(c / side / "window.json", w)
    s = json.loads((c / side / "services.json").read_text())
    s["gen2_result"]["output_sha256"] = {"Y": s["gen2_result"]["output_sha256"]["ctx1_Y"]}
    _write_json(c / side / "services.json", s)
  bad = bytearray((c / "passive/ctx1_Y.bin").read_bytes())
  bad[0] ^= 0x01
  (c / "passive/ctx1_Y.bin").write_bytes(bytes(bad))
  with pytest.raises(CancelCheckError, match=r"unwitnessed extra file.*Y\.bin") as exc:
    _run_unseen(r, c, arch_spec)
  assert exc.value.verdict == "input_error"

  # 3b. Identity downgrade (`downgrade_resigned_Y`: delete gen2_inputs + strip oracle_spec/library_sha256)
  r, c = _clone("downgrade")
  shutil.rmtree(c / "gen2_inputs")
  for side in ("normal", "passive"):
    m = json.loads((c / side / "manifest.json").read_text())
    m.pop("oracle_spec", None)
    m.pop("library_sha256", None)
    _write_json(c / side / "manifest.json", m)
  with pytest.raises(CancelCheckError, match="library_sha256") as exc:
    _run_unseen(r, c, arch_spec)
  assert exc.value.verdict == "input_error"

  # 3c. Empty oracle_spec.pins -> input_error (3)
  r, c = _clone("empty_pins")
  for side in ("normal", "passive"):
    m = json.loads((c / side / "manifest.json").read_text())
    m["oracle_spec"]["pins"] = []
    _write_json(c / side / "manifest.json", m)
  with pytest.raises(CancelCheckError, match="non-empty list") as exc:
    _run_unseen(r, c, arch_spec)
  assert exc.value.verdict == "input_error"

  # 3d. Wrong library_sha256 on normal or passive side -> input_error (3)
  for bad_side in ("normal", "passive"):
    r, c = _clone(f"wrong_lib_{bad_side}")
    m = json.loads((c / bad_side / "manifest.json").read_text())
    m["library_sha256"] = "00" * 32
    _write_json(c / bad_side / "manifest.json", m)
    with pytest.raises(CancelCheckError, match=f"{bad_side}/manifest.json library_sha256") as exc:
      _run_unseen(r, c, arch_spec)
    assert exc.value.verdict == "input_error"

  # 3e. Symlink output file -> input_error (3)
  r, c = _clone("symlink_y")
  (c / "passive/ctx1_Y.bin").unlink()
  (c / "passive/ctx1_Y.bin").symlink_to(c / "normal/ctx1_Y.bin")
  with pytest.raises(CancelCheckError, match="symlink") as exc:
    _run_unseen(r, c, arch_spec)
  assert exc.value.verdict == "input_error"


def test_r01_eval_arch_oracle_spec_and_registration_reject_empty_pins_and_unknown_rows(
  tmp_path: Path,
) -> None:
  """`_eval_arch_oracle_spec` rejects empty/invalid pins; cancel registration fails closed."""
  for bad_spec in (
    {"kind": "end_scope_2chain", "pins": []},
    {"kind": "end_scope_2chain"},
    {"kind": "end_scope_2chain", "pins": [0, 0]},
    {"kind": "end_scope_2chain", "pins": [True]},
    {"kind": "end_scope_2chain", "pins": [-1]},
  ):
    with pytest.raises(VerifierError, match="non-empty unique integer pins") as exc:
      _eval_arch_oracle_spec(bad_spec, {}, tmp_path)
    assert exc.value.verdict == "input_error"
    assert exc.value.exit_code == 3

  # Official row without external cancel_contracts fails closed outside certified historical r3 mode!
  with pytest.raises(CancelCheckError, match="strict registration required") as e0:
    resolve_cancel_row_contracts(
      {"id": "cancel_reset_reuse_n1", "cancel_points": ["mid_dma_load", "active_mac"]}, {}
    )
  assert e0.value.verdict == "input_error"

  # Official row cannot drop a registered cancel point or alter target/provider/build_key.
  with pytest.raises(CancelCheckError, match="cancel_points") as e1:
    resolve_cancel_row_contracts(
      {"id": "cancel_reset_reuse_n1", "cancel_points": ["active_mac"]}, _HIST_R3_ARCH
    )
  assert e1.value.verdict == "input_error"

  with pytest.raises(CancelCheckError, match="targets") as e2:
    resolve_cancel_row_contracts(
      {
        "id": "cancel_reset_reuse_n1",
        "cancel_points": ["mid_dma_load", "active_mac"],
        "targets": ["cu_c2_n4"],
      },
      _HIST_R3_ARCH,
    )
  assert e2.value.verdict == "input_error"

  # Unregistered custom row with non-empty manifests still fails closed as input_error (3).
  cdir = tmp_path / "unreg_row/fake_cp"
  for side, nonce in (("normal", "a1" * 16), ("passive", "b2" * 16)):
    (cdir / side).mkdir(parents=True)
    _write_json(cdir / side / "manifest.json", {"nonce": nonce})
  with pytest.raises(VerifierError, match="unregistered cancel point contract") as e3:
    _check_cancel_reset_raw(
      tmp_path,
      {"id": "unreg_row", "raw_relpath": "unreg_row", "cancel_points": ["fake_cp"]},
      {},
      {},
      {},
      set(),
    )
  assert e3.value.verdict == "input_error"
  assert e3.value.exit_code == 3


@pytest.mark.skipif(
  not (R3_ROOT.is_dir() and ALIAS_INPUT.is_dir()),
  reason="r3 baseline or alias-input review counterexample not present in workspace",
)
def test_r01_real_r3_active_mac_pristine_alias_input_and_review_mutants(tmp_path: Path) -> None:
  """Isolated copies of real r3 `cancel_reset_reuse_n1` + review `alias-input` & all R01 mutants."""
  # Build a minimal read-only-source isolated tree for `cancel_reset_reuse_n1` inside tmp_path.
  base = tmp_path / "r3_n1_base"
  shutil.copytree(R3_ROOT / "configs", base / "configs")
  shutil.copytree(R3_ROOT / "builds_sync/v4_n1", base / "builds_sync/v4_n1")
  for pkg in ("v4_25_n1_mid_dma_load", "v4_25_n1_active_mac"):
    shutil.copytree(R3_ROOT / "architecture/_cancel_pkgs" / pkg, base / "architecture/_cancel_pkgs" / pkg)
  shutil.copytree(
    R3_ROOT / "architecture/cancel_reset_reuse_n1", base / "architecture/cancel_reset_reuse_n1"
  )

  row_spec = {
    "id": "cancel_reset_reuse_n1",
    "raw_relpath": "architecture/cancel_reset_reuse_n1",
    "cancel_points": ["mid_dma_load", "active_mac"],
    "targets": ["cu_c2_n1"],
    "providers": ["cu_exec_v4_n1"],
    "build_keys": ["v4_n1"],
  }

  def _run(r: Path) -> dict[str, Any]:
    return _check_cancel_reset_raw(r, row_spec, _HIST_R3_ARCH, {}, {}, set())

  # 0. Passing `{}` without historical r3 marker fails closed (BLOCKER-3)!
  with pytest.raises(VerifierError, match="strict registration required") as exc_unreg:
    _check_cancel_reset_raw(base, row_spec, {}, {}, {}, set())
  assert exc_unreg.value.exit_code == 3

  # 1. Pristine passes cleanly under certified historical r3 mode.
  ok_res = _run(base)
  assert ok_res["verdict"] == "PASS"
  assert set(ok_res["cancel_points"]) == {"mid_dma_load", "active_mac"}

  def _clone_n1(tag: str) -> tuple[Path, Path]:
    dst = tmp_path / f"r3_n1_{tag}"
    shutil.copytree(base, dst)
    return dst, dst / "architecture/cancel_reset_reuse_n1/active_mac"

  # 2. Exact review `alias-input` counterexample -> input_error (3)!
  r, c = _clone_n1("alias_input")
  shutil.rmtree(c)
  shutil.copytree(ALIAS_INPUT, c)
  with pytest.raises(VerifierError, match=r"unwitnessed extra file.*Y\.bin") as exc:
    _run(r)
  assert exc.value.exit_code == 3

  # 3. `alias-input` with extra Y.bin removed (renamed keys + flipped passive ctx0_Y.bin) -> FAIL (1)!
  (c / "normal/Y.bin").unlink()
  (c / "passive/Y.bin").unlink()
  with pytest.raises(VerifierError) as exc:
    _run(r)
  assert exc.value.exit_code == 1

  # 4. `alias_omit_official` (delete ctx0_Y.bin, keep Y.bin & renamed keys) -> input_error (3)!
  r, c = _clone_n1("alias_omit_official")
  shutil.rmtree(c)
  shutil.copytree(ALIAS_INPUT, c)
  (c / "normal/ctx0_Y.bin").unlink()
  (c / "passive/ctx0_Y.bin").unlink()
  with pytest.raises(VerifierError, match=r"unwitnessed extra file.*Y\.bin") as exc:
    _run(r)
  assert exc.value.exit_code == 3

  # 5. Missing official `passive/ctx0_Y.bin` only -> INCOMPLETE (2)!
  r, c = _clone_n1("missing_official")
  (c / "passive/ctx0_Y.bin").unlink()
  with pytest.raises(VerifierError, match=r"missing required Gen-2 output passive/ctx0_Y\.bin") as exc:
    _run(r)
  assert exc.value.exit_code == 2

  # 6. `downgrade_resigned_Y` (delete gen2_inputs + strip oracle_spec/library_sha256 + flip & resign) -> 3!
  r, c = _clone_n1("downgrade_resigned_y")
  shutil.rmtree(c / "gen2_inputs")
  bad = bytearray((c / "passive/ctx0_Y.bin").read_bytes())
  bad[0] ^= 0x01
  bad_b = bytes(bad)
  bad_sha = _sha256_bytes(bad_b)
  for side in ("normal", "passive"):
    (c / side / "ctx0_Y.bin").write_bytes(bad_b)
    m = json.loads((c / side / "manifest.json").read_text())
    m.pop("oracle_spec", None)
    m.pop("library_sha256", None)
    _write_json(c / side / "manifest.json", m)
    w = json.loads((c / side / "window.json").read_text())
    w["outputs"]["ctx0_Y"] = bad_sha
    _write_json(c / side / "window.json", w)
    s = json.loads((c / side / "services.json").read_text())
    s["gen2_result"]["output_sha256"]["ctx0_Y"] = bad_sha
    _write_json(c / side / "services.json", s)
  rep = json.loads((c / "report.json").read_text())
  rep["gen2_result"]["output_sha256"]["ctx0_Y"] = bad_sha
  _write_json(c / "report.json", rep)
  with pytest.raises(VerifierError, match="library_sha256") as exc:
    _run(r)
  assert exc.value.exit_code == 3

  # 7. `missing_gen2` only (manifest intact) -> INCOMPLETE (2)!
  r, c = _clone_n1("missing_gen2")
  shutil.rmtree(c / "gen2_inputs")
  with pytest.raises(VerifierError, match="missing gen2_inputs/") as exc:
    _run(r)
  assert exc.value.exit_code == 2

  # 8. `empty_boundary` -> FAIL (1)!
  r, c = _clone_n1("empty_boundary")
  for side in ("normal", "passive"):
    _write_json(
      c / side / "boundary.json",
      {
        "schema": BOUNDARY_SCHEMA,
        "session": _sha256_file(c / side / "manifest.json"),
        "last_edge": 12943,
        "beat_count": 0,
        "routes": [],
        "tickets": [],
        "reply_queue": [],
        "messages": [],
      },
    )
  with pytest.raises(VerifierError, match=r"boundary\.json is empty") as exc:
    _run(r)
  assert exc.value.exit_code == 1

  # 9. `prior_gen_flags` (ctx_generation 1 -> 0) -> FAIL (1)!
  r, c = _clone_n1("prior_gen_flags")
  for p in (
    c / "normal/window.json",
    c / "passive/window.json",
    c / "normal/services.json",
    c / "passive/services.json",
    c / "report.json",
  ):
    doc = json.loads(p.read_text())
    if "flags" in doc:
      doc["flags"][0]["ctx_generation"] = 0
    if "gen2_result" in doc:
      doc["gen2_result"]["flags"][0]["ctx_generation"] = 0
    _write_json(p, doc)
  with pytest.raises(VerifierError, match="Gen-2 flags mismatch") as exc:
    _run(r)
  assert exc.value.exit_code == 1

  # 10. `wrong_normal_library` & `wrong_passive_library` -> input_error (3)!
  for bad_side in ("normal", "passive"):
    r, c = _clone_n1(f"wrong_lib_{bad_side}")
    m = json.loads((c / bad_side / "manifest.json").read_text())
    m["library_sha256"] = "ff" * 32
    _write_json(c / bad_side / "manifest.json", m)
    with pytest.raises(VerifierError, match=f"{bad_side}/manifest.json library_sha256") as exc:
      _run(r)
    assert exc.value.exit_code == 3

  # 11. Restoring active_mac back to pristine passes again!
  shutil.rmtree(c)
  shutil.copytree(R3_ROOT / "architecture/cancel_reset_reuse_n1/active_mac", c)
  assert _run(r)["verdict"] == "PASS"

  # 12. R01 authenticated scope cannot be replayed against a different cancel-point dir -> input_error (3).
  _, contracts = resolve_cancel_row_contracts(row_spec, _HIST_R3_ARCH)
  p_svc_auth, _ = verify_cancel_point_r01(
    r,
    c,
    row_id="cancel_reset_reuse_n1",
    cp="active_mac",
    row_contracts=contracts,
    seen_inodes={},
    seen_nonces={},
    forbidden_nonces=set(),
    eval_oracle_fn=_eval_arch_oracle_spec,
  )
  other_cdir = r / "architecture/cancel_reset_reuse_n1/mid_dma_load"
  with pytest.raises(CancelCheckError, match="R01 authenticated scope dir") as exc_sc:
    verify_cancel_point_r02(other_cdir, p_svc=p_svc_auth, label="mismatch_scope")
  assert exc_sc.value.verdict == "input_error"


@pytest.mark.skipif(not R3_ROOT.is_dir(), reason="r3 baseline not present in workspace")
def test_r01_real_r3_n3_partial_slot_and_264b_tail_binding_boundaries(tmp_path: Path) -> None:
  """Verify partial-slot dual owners `(0,1)+(1,0)` and non-1024B (264B) tail writable binding."""
  base = tmp_path / "r3_n3_base"
  shutil.copytree(R3_ROOT / "configs", base / "configs")
  shutil.copytree(R3_ROOT / "builds_sync/v4_n3", base / "builds_sync/v4_n3")
  for pkg in (
    "v4_25_n3_lu_hold",
    "v4_25_n3_cross_line_split_preload",
    "v4_25_n3_preload_partial_write",
    "v4_25_n3_w6_bp",
  ):
    shutil.copytree(R3_ROOT / "architecture/_cancel_pkgs" / pkg, base / "architecture/_cancel_pkgs" / pkg)
  shutil.copytree(
    R3_ROOT / "architecture/cancel_reset_reuse_n3", base / "architecture/cancel_reset_reuse_n3"
  )

  row_spec = {
    "id": "cancel_reset_reuse_n3",
    "raw_relpath": "architecture/cancel_reset_reuse_n3",
    "cancel_points": [
      "during_matrix_last_use_hold",
      "cross_line_split_preload",
      "preload_partial_write",
      "w6_backpressure",
    ],
  }
  assert _check_cancel_reset_raw(base, row_spec, _HIST_R3_ARCH, {}, {}, set())["verdict"] == "PASS"

  # Partial-slot ctx1 has real Gen-2 ctx_generation=0; forging ctx_generation=1 MUST fail!
  mut_lu = tmp_path / "r3_n3_mut_lu"
  shutil.copytree(base, mut_lu)
  lu_dir = mut_lu / "architecture/cancel_reset_reuse_n3/during_matrix_last_use_hold"
  for p in (
    lu_dir / "normal/window.json",
    lu_dir / "passive/window.json",
    lu_dir / "normal/services.json",
    lu_dir / "passive/services.json",
    lu_dir / "report.json",
  ):
    doc = json.loads(p.read_text())
    for flist in (doc.get("flags"), (doc.get("gen2_result") or {}).get("flags")):
      if isinstance(flist, list):
        for row in flist:
          if row["ctx_slot"] == 1:
            row["ctx_generation"] = 1
    _write_json(p, doc)
  with pytest.raises(VerifierError, match="Gen-2 flags mismatch") as exc:
    _check_cancel_reset_raw(mut_lu, row_spec, _HIST_R3_ARCH, {}, {}, set())
  assert exc.value.exit_code == 1

  # Non-1024B tail binding (264B): padding to 1024B and re-signing MUST fail length check!
  mut_tail = tmp_path / "r3_n3_mut_tail"
  shutil.copytree(base, mut_tail)
  tdir = mut_tail / "architecture/cancel_reset_reuse_n3/cross_line_split_preload"
  padded = (tdir / "passive/ctx0_Y.bin").read_bytes() + b"\x00" * (1024 - 264)
  pad_sha = _sha256_bytes(padded)
  for side in ("normal", "passive"):
    (tdir / side / "ctx0_Y.bin").write_bytes(padded)
    w = json.loads((tdir / side / "window.json").read_text())
    w["outputs"]["ctx0_Y"] = pad_sha
    _write_json(tdir / side / "window.json", w)
    s = json.loads((tdir / side / "services.json").read_text())
    s["gen2_result"]["output_sha256"]["ctx0_Y"] = pad_sha
    _write_json(tdir / side / "services.json", s)
  rep = json.loads((tdir / "report.json").read_text())
  rep["gen2_result"]["output_sha256"]["ctx0_Y"] = pad_sha
  _write_json(tdir / "report.json", rep)
  with pytest.raises(VerifierError, match="length 1024 != compiled binding 264") as exc2:
    _check_cancel_reset_raw(mut_tail, row_spec, _HIST_R3_ARCH, {}, {}, set())
  assert exc2.value.exit_code == 1
