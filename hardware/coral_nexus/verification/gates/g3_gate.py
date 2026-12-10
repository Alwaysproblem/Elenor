#!/usr/bin/env python3
"""CN-G3 stage gate: C4 numeric evidence aggregation, family closure, and window integrity (C054).

Consumes an explicit typed SHA-256 `inputs.json` (`cn_g3_inputs/v1`) generated from C053
receipts — NEVER scans `out/` by mtime to guess latest runs. Re-hashes every declared input
and all 40 run-level `manifest.json` seals, re-runs `c4_numeric.verify_manifest` live (C1-C4
and G3 region/lease checks), verifies real RTL VME/RVV execution (rejecting FP16 substitution,
ULP/precision widening, and RVV-impersonating-VME), checks C052 31-binding / 16-family closure
with ELF/package hash cross-checks, verifies C6 trace-window integrity without claiming C069
behavioral replay, adjudicates KD-01..KD-04 against `known_oracle_deviation.md`, and checks
paired mutation proofs.

Exit codes (aligned with C054 / execution_guide.md):
  0 = PASS (CN-G3 satisfied)
  1 = FAIL (semantic, numeric, precision/FP16, engine-impersonation, family, policy, spec, mutation)
  2 = BLOCKED (required capability/oracle/run explicitly BLOCKED; never promoted to PASS)
  3 = MISSING_OR_TAMPERED (missing inputs.json, missing/dangling ref, hash mismatch, incomplete.json,
      or C6 NOT_FULLY_REPLAYABLE truncated window)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import struct
import sys
import tempfile
from collections.abc import Mapping
from concurrent.futures import ProcessPoolExecutor
from itertools import pairwise
from pathlib import Path
from typing import Any

import yaml

HERE = Path(__file__).resolve().parent
VERIF_DIR = HERE.parent
H = VERIF_DIR.parent
REPO = H.parents[1]

for _p in (REPO, VERIF_DIR, VERIF_DIR / "oracle", H / "scripts/lib"):
  if str(_p) not in sys.path:
    sys.path.insert(0, str(_p))

import oracle_main as om  # noqa: E402
from checkers import c4_numeric, g3_region_terminal as g3_chk  # noqa: E402
from vme_dual_context_scenarios import load_dual_case  # noqa: E402

G3_SPEC_PATH = HERE / "G3.yaml"
CS1_C2_CONFIG = H / "configs/cs1_c2.yaml"
C052_COLLECTION_PATH = H / "kernels/bindings/cs1_reference.yaml"
NUMERIC_PROFILE_PATH = H / "protocol/w3_numeric_profile_v1.yaml"
KNOWN_DEVIATIONS_PATH = VERIF_DIR / "oracle/known_oracle_deviation.md"
TMATRIX_PATH = VERIF_DIR / "matrix/t_matrix.yaml"
W3_MATRIX_PATH = VERIF_DIR / "matrix/w3_scenarios.yaml"

INPUTS_SCHEMA = "cn_g3_inputs/v1"
GATE_SCHEMA = "cn_g3_gate/v1"
FAMILY_SCHEMA = "cn_g3_family_completeness/v1"
TROWS_SCHEMA = "cn_g3_t_row_verdicts/v1"
MUTATION_PROOF_SCHEMA = "cn_g3_mutation_proof/v2"

EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_BLOCKED = 2
EXIT_INTEGRITY = 3

REQUIRED_G3_CHECKS: tuple[str, ...] = (
  "gate.spec",
  "inputs.manifest",
  "c4.verify_rerun",
  "engine.authenticity_and_precision",
  "family.completeness",
  "t_rows.mandatory_and_not_empty",
  "window.c6_integrity",
  "kd.adjudication",
  "mutations.paired_proof",
)

C053_PATHS = {
  "cs1_manifest": "cosim/cs1_manifest.json",
  "c053_build_freshness": "build_freshness.json",
  "c053_resource_report": "packages/resource_verification_report.json",
  "c053_source_node_map": "packages/source_node_mapping_report.json",
  "c053_loader_rejections": "negatives/loader_rejections.json",
  "c053_runtime_faults": "negatives/runtime_faults.json",
  "c053_checker_mutations": "negatives/checker_mutations.json",
  "c053_malignant_report": "w3_malignant_report.md",
  "c053_receipt": "acceptance/receipt.json",
  "dual_issue": "cosim/w3_vme_dual_contention/dual/probe/issue_raw.jsonl",
}
REQUIRED_INPUT_KEYS = (*C053_PATHS, "c052_collection")

EXPECTED_INPUT_CHECK_TYPES: dict[str, str] = {
  "cs1_manifest": "cs1_manifest_verify",
  "c052_collection": "family_ledger",
  "c053_build_freshness": "build_freshness",
  "c053_resource_report": "resource_ledger",
  "c053_source_node_map": "source_node_mapping",
  "c053_loader_rejections": "loader_negatives",
  "c053_runtime_faults": "runtime_negatives",
  "c053_checker_mutations": "checker_mutations",
  "c053_malignant_report": "kd_registry",
  "c053_receipt": "upstream_receipt",
  "dual_issue": "rtl_issue_handshakes",
  "g3_mutation_proof": "g3_gate_mutations",
}

FORBIDDEN_PRECISION_KEYS: frozenset[str] = frozenset(om.FORBIDDEN_RELAXATION_KEYS) | frozenset(
  {"ulp_tolerance", "tolerance", "rtol", "atol", "allow_precision_widening", "allow_fp16", "fp16_override"}
)

FP16_TOKENS: frozenset[str] = frozenset({"fp16", "f16", "binary16", "ieee_fp16", "float16"})

G3_VME_FAMILIES: tuple[str, ...] = ("matmul_kblock", "conv_im2col", "qk_transpose", "av_product")
G3_RVV_FAMILIES: tuple[str, ...] = (
  "add",
  "relu",
  "pow",
  "reduce_sum",
  "rope",
  "packing",
  "softmax",
  "softmax_online",
  "norm",
  "recurrence",
  "scan",
)
G3_COMPUTE_FAMILIES: tuple[str, ...] = (*G3_VME_FAMILIES, *G3_RVV_FAMILIES)
DEFERRED_MFE_FAMILIES: frozenset[str] = frozenset({"gather", "scatter"})

# Authoritative 1-to-1 map from C052 (family, variant) to executed C053 (scenario, subcase).
FAMILY_VARIANT_TO_RUN: dict[tuple[str, str], tuple[str, str]] = {
  ("matmul_kblock", "full"): ("w3_vme_families", "matmul_kblock"),
  ("matmul_kblock", "tail"): ("w3_vme_families", "matmul_kblock_tail"),
  ("conv_im2col", "full"): ("w3_vme_families", "conv_im2col"),
  ("conv_im2col", "tail"): ("w3_vme_families", "conv_im2col_tail"),
  ("qk_transpose", "full"): ("w3_vme_families", "qk_transpose"),
  ("qk_transpose", "tail"): ("w3_vme_families", "qk_transpose_tail"),
  ("av_product", "full"): ("w3_vme_families", "av_product"),
  ("av_product", "tail"): ("w3_vme_families", "av_product_tail"),
  ("add", "full"): ("w3_rvv_families", "add"),
  ("add", "tail"): ("w3_rvv_families", "add_tail"),
  ("relu", "full"): ("w3_rvv_families", "relu"),
  ("relu", "tail"): ("w3_rvv_families", "relu_tail"),
  ("pow", "full"): ("w3_rvv_families", "pow"),
  ("pow", "tail"): ("w3_rvv_families", "pow_tail"),
  ("reduce_sum", "full"): ("w3_rvv_families", "reduce_sum"),
  ("reduce_sum", "tail"): ("w3_rvv_families", "reduce_sum_tail"),
  ("rope", "full"): ("w3_rvv_families", "rope"),
  ("rope", "tail"): ("w3_rvv_families", "rope_tail"),
  ("packing", "full"): ("w3_rvv_families", "packing"),
  ("packing", "tail"): ("w3_rvv_families", "packing_tail"),
  ("softmax", "full"): ("w3_softmax_norm_families", "softmax"),
  ("softmax", "tail"): ("w3_softmax_norm_families", "softmax_tail"),
  ("softmax_online", "full"): ("w3_softmax_norm_families", "softmax_online"),
  ("softmax_online", "tail"): ("w3_softmax_norm_families", "softmax_online_tail"),
  ("norm", "full"): ("w3_softmax_norm_families", "norm"),
  ("norm", "tail"): ("w3_softmax_norm_families", "norm_tail"),
  ("recurrence", "full"): ("w3_recurrence_families", "recurrence_kv"),
  ("recurrence", "tail"): ("w3_recurrence_families", "recurrence_kv_tail"),
  ("scan", "full"): ("w3_recurrence_families", "scan_prefix"),
  ("scan", "tail"): ("w3_recurrence_families", "scan_prefix_tail"),
  ("scalar", "base"): ("w3_scalar_foundation", "."),
}

POSITIVE_VME_SCENARIOS: frozenset[str] = frozenset(
  {"w3_vme_families", "w3_vme_dual_contention", "w3_vme_malignant_numeric"}
)
POSITIVE_RVV_SCENARIOS: frozenset[str] = frozenset(
  {"w3_rvv_families", "w3_softmax_norm_families", "w3_recurrence_families"}
)

# Covered G3 T-rows and their required evidence sources & scopes.
G3_COVERED_T_ROWS: tuple[dict[str, Any], ...] = (
  {
    "t_id": "T-05",
    "t_scope": "mandatory",
    "phase": "G3",
    "scenarios": ("w3_vme_dual_contention",),
    "subcase": "dual",
  },
  {
    "t_id": "T-06",
    "t_scope": "mandatory",
    "phase": "G3",
    "scenarios": ("w3_scalar_foundation", "w3_vme_dual_contention", "w3_vme_malignant_numeric"),
  },
  {
    "t_id": "T-28",
    "sub_id": "T-28/n1",
    "t_scope": "cs1_subset",
    "phase": "G3",
    "scenarios": ("w3_vme_dual_contention",),
    "subcase": "dual",
  },
  {
    "t_id": "T-29",
    "t_scope": "mandatory",
    "phase": "G3",
    "scenarios": ("w3_vme_malignant_numeric", "w3_vme_families"),
    "c4_t_id": "T-29",
  },
  {
    "t_id": "T-31",
    "sub_id": "T-31/cs1_subset",
    "t_scope": "cs1_subset",
    "phase": "G3",
    "scenarios": ("w3_rvv_families", "w3_softmax_norm_families", "w3_recurrence_families"),
  },
  {
    "t_id": "T-32",
    "t_scope": "mandatory",
    "phase": "G3",
    "scenarios": ("w3_recurrence_families",),
    "include_build_ledger": True,
  },
  {
    "t_id": "T-62",
    "t_scope": "mandatory",
    "phase": "G3",
    "scenarios": (
      "w3_vme_families",
      "w3_vme_dual_contention",
      "w3_vme_malignant_numeric",
      "w3_vme_cancel",
      "w3_vme_bad_digest_fault",
      "w3_vme_missing_mset_fault",
    ),
    "c4_t_id": "T-62",
  },
  {
    "t_id": "T-68",
    "sub_id": "T-68/n1",
    "t_scope": "cs1_subset",
    "phase": "G3",
    "scenarios": ("w3_vme_dual_contention", "w3_vme_cancel", "w3_vme_missing_mset_fault"),
  },
)

G3_DEFERRED_CS2_ROWS: tuple[dict[str, str], ...] = (
  {
    "t_id": "T-28/n2",
    "parent_t_id": "T-28",
    "t_verdict": "DEFERRED_NOT_APPLICABLE",
    "t_scope": "deferred",
    "start_condition": "CS2 / N>=2 multi-instance VME fairness",
  },
  {
    "t_id": "T-31/cs2_completion",
    "parent_t_id": "T-31",
    "t_verdict": "DEFERRED_NOT_APPLICABLE",
    "t_scope": "deferred",
    "start_condition": "CS2 multi-tile concurrent runtime completion",
  },
  {
    "t_id": "T-68/n2",
    "parent_t_id": "T-68",
    "t_verdict": "DEFERRED_NOT_APPLICABLE",
    "t_scope": "deferred",
    "start_condition": "CS2 / N>=2 multi-instance VME routing",
  },
)

INTEGRITY_REASONS = (
  "MISSING_EVIDENCE",
  "MISSING_RUN_DIR",
  "MISSING_ORACLE_INPUT",
  "MISSING_DUT_OUTPUT",
  "HASH_MISMATCH",
  "MATRIX_HASH_MISMATCH",
  "SCENARIO_HASH_MISMATCH",
  "MISSING_MATRIX",
  "DANGLING_REF",
  "NOT_FULLY_REPLAYABLE",
  "incomplete.json",
  "missing declared file",
  "missing manifest.json",
  "missing report.json",
  "missing run_end.json",
  "missing retirements.jsonl",
  "missing trace/evidence.json",
  "manifest_sha256 mismatch",
  "report_sha256 mismatch",
)


def _sha256_file(path: Path) -> str:
  return hashlib.sha256(path.read_bytes()).hexdigest()


def _portable_path(path: Path, base_dir: Path) -> str:
  resolved = path.resolve()
  repo_abs = REPO.resolve()
  if resolved.is_relative_to(repo_abs):
    return str(resolved.relative_to(repo_abs))
  return os.path.relpath(resolved, base_dir.resolve())


def _resolve_ref_path(raw: str, base_dir: Path) -> Path:
  p = Path(raw)
  if p.is_absolute():
    return p
  cand = base_dir / p
  if cand.exists():
    return cand
  return REPO / p


def _load_json(path: Path) -> dict[str, Any]:
  doc = json.loads(path.read_text(encoding="utf-8"))
  if not isinstance(doc, dict):
    raise ValueError(f"expected JSON object in {path}")
  return doc


def _extract_run_machine_fields(run_manifest: Mapping[str, Any]) -> dict[str, Any]:
  """Normalize flat (VME/RVV) and nested (scalar) run manifest metadata."""
  if isinstance(run_manifest.get("machine"), Mapping):
    mach = run_manifest["machine"]
    cfg = run_manifest.get("config") or {}
    lib = run_manifest.get("library") or {}
    return {
      "backend": mach.get("backend"),
      "rtl_tile_mask": mach.get("rtl_tile_mask"),
      "target": cfg.get("target") if isinstance(cfg, Mapping) else None,
      "config_sha256": cfg.get("sha256") if isinstance(cfg, Mapping) else None,
      "library_sha256": lib.get("sha256") if isinstance(lib, Mapping) else None,
      "evidence_tier": mach.get("evidence_tier"),
    }
  return {
    "backend": run_manifest.get("backend"),
    "rtl_tile_mask": run_manifest.get("rtl_tile_mask"),
    "target": run_manifest.get("target"),
    "config_sha256": run_manifest.get("config_sha256"),
    "library_sha256": run_manifest.get("library_sha256"),
    "evidence_tier": "one_tile_rtl"
    if run_manifest.get("backend") == "rtl" and run_manifest.get("rtl_tile_mask") == 1
    else None,
  }


def _scan_forbidden_precision(obj: Any, *, prefix: str = "") -> list[str]:
  """Recursively reject relaxation switches and FP16 datatype substitutions."""
  hits: list[str] = []
  if isinstance(obj, Mapping):
    for k, v in obj.items():
      ks = str(k)
      path = f"{prefix}.{ks}" if prefix else ks
      if ks in FORBIDDEN_PRECISION_KEYS and v:
        hits.append(f"POLICY_VIOLATION:{path}={v!r}")
      if ks in ("dtype", "output_dtype", "input_dtype", "accum_dtype", "numeric_format", "format"):
        if isinstance(v, str) and v.strip().lower() in FP16_TOKENS:
          hits.append(f"FP16_SUBSTITUTION_FORBIDDEN:{path}={v!r}")
      hits.extend(_scan_forbidden_precision(v, prefix=path))
  elif isinstance(obj, list):
    for idx, item in enumerate(obj):
      hits.extend(_scan_forbidden_precision(item, prefix=f"{prefix}[{idx}]"))
  return hits


def build_inputs_manifest(
  c053_attempt_dir: Path,
  out_dir: Path,
  *,
  c053_receipt: Path | None = None,
  g3_mutation_proof: Path | None = None,
) -> Path:
  """Generate explicit `$EVIDENCE/gate/inputs.json` from C053 receipts & cs1_manifest.json."""
  attempt = c053_attempt_dir.resolve()
  out = out_dir.resolve()
  out.mkdir(parents=True, exist_ok=True)

  receipt_path = (c053_receipt or (attempt / "acceptance/receipt.json")).resolve()
  cs1_manifest_path = (attempt / "cosim/cs1_manifest.json").resolve()

  named_paths: dict[str, Path] = {
    **{key: attempt / relative for key, relative in C053_PATHS.items()},
    "c052_collection": C052_COLLECTION_PATH,
    "c053_receipt": receipt_path,
  }
  inputs_map: dict[str, dict[str, str]] = {}
  for key, fp in named_paths.items():
    if not fp.is_file():
      raise FileNotFoundError(f"required C053/C052 input missing for {key}: {fp}")
    inputs_map[key] = {
      "path": _portable_path(fp, out),
      "sha256": _sha256_file(fp),
      "check_type": EXPECTED_INPUT_CHECK_TYPES[key],
    }

  if g3_mutation_proof is not None:
    mp = g3_mutation_proof.resolve()
    if not mp.is_file():
      raise FileNotFoundError(f"g3_mutation_proof missing: {mp}")
    inputs_map["g3_mutation_proof"] = {
      "path": _portable_path(mp, out),
      "sha256": _sha256_file(mp),
      "check_type": "g3_gate_mutations",
    }

  cs1_manifest = _load_json(cs1_manifest_path)
  mdir = cs1_manifest_path.parent
  run_manifests: list[dict[str, str]] = []
  for row in cs1_manifest.get("g3_runs") or []:
    rdir = _resolve_ref_path(str(row["run_dir"]), mdir).resolve()
    mpath = rdir / "manifest.json"
    if not mpath.is_file():
      raise FileNotFoundError(
        f"run manifest.json missing for {row.get('scenario')}/{row.get('subcase')}: {mpath}"
      )
    run_manifests.append(
      {
        "scenario": str(row["scenario"]),
        "subcase": str(row["subcase"]),
        "path": _portable_path(mpath, out),
        "sha256": _sha256_file(mpath),
        "check_type": "run_manifest_seal_and_trace",
      }
    )

  doc: dict[str, Any] = {
    "schema": INPUTS_SCHEMA,
    "stage": "G3",
    "card": "C054",
    "upstream_card": "C053",
    "inputs": inputs_map,
    "run_manifests": run_manifests,
  }
  inputs_out = out / "inputs.json"
  inputs_out.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  return inputs_out


def _check_spec(spec_path: Path) -> tuple[bool, list[str]]:
  errs: list[str] = []
  if not spec_path.is_file():
    return False, [f"MISSING_GATE_SPEC:{spec_path}"]
  try:
    spec = yaml.safe_load(spec_path.read_text(encoding="utf-8"))
  except Exception as exc:
    return False, [f"MALFORMED_GATE_SPEC:{exc}"]
  if not isinstance(spec, Mapping):
    return False, ["GATE_SPEC_NOT_MAPPING"]
  if spec.get("schema") != "cn_gate_config/v1" or spec.get("stage") != "G3":
    errs.append(f"GATE_SPEC_HEADER_MISMATCH: schema={spec.get('schema')!r} stage={spec.get('stage')!r}")
  req = tuple(str(x) for x in (spec.get("required_checks") or ()))
  if req != REQUIRED_G3_CHECKS:
    errs.append(f"GATE_SPEC_DRIFT: required_checks={req!r} != {REQUIRED_G3_CHECKS!r}")
  ec = spec.get("exit_codes")
  if not isinstance(ec, Mapping) or {int(k) for k in ec.keys()} != {0, 1, 2, 3}:
    errs.append(f"GATE_SPEC_EXIT_CODES_MISMATCH: {ec!r}")
  return not errs, errs


def _check_c6_window_integrity(run_dir: Path, label: str, *, is_vme: bool) -> list[str]:
  """C6 trace window completeness check (window integrity only; behavioral replay is C069)."""
  errs: list[str] = []
  if (run_dir / "incomplete.json").exists():
    return [f"{label}: NOT_FULLY_REPLAYABLE: incomplete.json present"]
  trace_dir = run_dir / "trace"
  ev_path = trace_dir / "evidence.json"
  if not ev_path.is_file():
    return [f"{label}: NOT_FULLY_REPLAYABLE: missing trace/evidence.json"]
  try:
    ev = _load_json(ev_path)
  except Exception as exc:
    return [f"{label}: NOT_FULLY_REPLAYABLE: malformed trace/evidence.json: {exc}"]

  counts = ev.get("counts") or {}
  if int(counts.get("dropped_by_quota", -1)) != 0:
    errs.append(f"{label}: NOT_FULLY_REPLAYABLE: dropped_by_quota={counts.get('dropped_by_quota')}")
  if int(counts.get("records", 0)) <= 0:
    errs.append(f"{label}: NOT_FULLY_REPLAYABLE: empty trace records")

  obs = ev.get("observer") or {}
  if int(obs.get("non_json_values", -1)) != 0:
    errs.append(f"{label}: NOT_FULLY_REPLAYABLE: non_json_values={obs.get('non_json_values')}")
  if int(obs.get("unserializable_lines", -1)) != 0:
    errs.append(f"{label}: NOT_FULLY_REPLAYABLE: unserializable_lines={obs.get('unserializable_lines')}")
  if obs.get("withheld_open_at_end"):
    errs.append(f"{label}: NOT_FULLY_REPLAYABLE: withheld_open_at_end non-empty")
  if obs.get("sample_errors"):
    errs.append(f"{label}: NOT_FULLY_REPLAYABLE: sample_errors non-empty")
  obs_errs = obs.get("errors") or {}
  if isinstance(obs_errs, Mapping):
    for port_id, elist in obs_errs.items():
      if elist:
        errs.append(f"{label}: NOT_FULLY_REPLAYABLE: observer errors on port {port_id}")

  files_map = ev.get("files")
  if not isinstance(files_map, Mapping) or "window.json" not in files_map or "probes.txt" not in files_map:
    errs.append(f"{label}: NOT_FULLY_REPLAYABLE: trace/evidence.json missing required files map")
  else:
    for rel, info in files_map.items():
      fp = trace_dir / rel
      if not fp.is_file():
        errs.append(f"{label}: NOT_FULLY_REPLAYABLE: missing trace file {rel}")
        continue
      if isinstance(info, Mapping):
        want_sha = info.get("sha256")
        want_len = info.get("len", info.get("bytes"))
        if want_sha and _sha256_file(fp) != str(want_sha):
          errs.append(f"{label}: NOT_FULLY_REPLAYABLE: trace file HASH_MISMATCH on {rel}")
        if want_len is not None and fp.stat().st_size != int(want_len):
          errs.append(f"{label}: NOT_FULLY_REPLAYABLE: trace file truncated len on {rel}")

  # Verify blob_manifest integrity (C6 blob completeness).
  blobs_dir = trace_dir / "blobs"
  blob_manifest = ev.get("blob_manifest")
  if isinstance(blob_manifest, list):
    for bentry in blob_manifest:
      if not isinstance(bentry, Mapping):
        continue
      bsha = str(bentry.get("sha256") or "")
      blen = bentry.get("len")
      if not bsha:
        errs.append(f"{label}: NOT_FULLY_REPLAYABLE: blob entry missing sha256")
        continue
      # Check standard blobs/<sha>.bin or blobs/<sha> layout.
      cand_bin = blobs_dir / f"{bsha}.bin"
      cand_raw = blobs_dir / bsha
      bpath = cand_bin if cand_bin.is_file() else (cand_raw if cand_raw.is_file() else None)
      if bpath is None:
        errs.append(f"{label}: NOT_FULLY_REPLAYABLE: missing blob {bsha}")
      else:
        if _sha256_file(bpath) != bsha:
          errs.append(f"{label}: NOT_FULLY_REPLAYABLE: blob HASH_MISMATCH {bsha}")
        if blen is not None and bpath.stat().st_size != int(blen):
          errs.append(f"{label}: NOT_FULLY_REPLAYABLE: blob truncated {bsha}")

  # Verify probes.txt completion trailer.
  probe_info = ev.get("probe") or {}
  if probe_info.get("status") != "present":
    errs.append(f"{label}: NOT_FULLY_REPLAYABLE: probe.status={probe_info.get('status')!r} != 'present'")
  probes_path = trace_dir / "probes.txt"
  if probes_path.is_file():
    plines = [ln for ln in probes_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    if len(plines) < 2:
      errs.append(f"{label}: NOT_FULLY_REPLAYABLE: truncated probes.txt")
    else:
      try:
        trailer = json.loads(plines[-1])
        if trailer.get("event") != "end" or trailer.get("complete") is not True:
          errs.append(f"{label}: NOT_FULLY_REPLAYABLE: probes.txt missing complete=true trailer")
        if int(trailer.get("records", -1)) != len(plines):
          rec_cnt = trailer.get("records")
          errs.append(
            f"{label}: NOT_FULLY_REPLAYABLE: probes.txt trailer records={rec_cnt} != {len(plines)}"
          )
      except json.JSONDecodeError:
        errs.append(f"{label}: NOT_FULLY_REPLAYABLE: malformed probes.txt trailer")

  # Verify window.json integrity (gap_status / truncation).
  win_path = trace_dir / "window.json"
  if win_path.is_file():
    try:
      win = _load_json(win_path)
      gap_status = win.get("gap_status")
      if gap_status not in (None, "none", "ok", "clean", "COMPLETE"):
        errs.append(f"{label}: NOT_FULLY_REPLAYABLE: window gap_status={gap_status!r}")
    except Exception as exc:
      errs.append(f"{label}: NOT_FULLY_REPLAYABLE: malformed window.json: {exc}")

  if is_vme:
    vprobe = run_dir / "probe/vme_region_raw.jsonl"
    _, vperrs = g3_chk.parse_vme_region_probe(vprobe)
    for ve in vperrs:
      errs.append(f"{label}: NOT_FULLY_REPLAYABLE: {ve}")

  return errs


def _count_rvv_opv_instructions(retirements_path: Path) -> tuple[int, int]:
  """Return (total_retired, op_v_count) from raw 32-bit instruction words in retirements.jsonl."""
  total = 0
  op_v = 0
  for raw in retirements_path.read_text(encoding="utf-8").splitlines():
    if not raw.strip():
      continue
    row = json.loads(raw)
    words = row.get("words")
    if not isinstance(words, list) or len(words) <= g3_chk.W_INSN:
      continue
    total += 1
    if (int(words[g3_chk.W_INSN]) & 0x7F) == 0x57:
      op_v += 1
  return total, op_v


def _parse_kd_registry(kd_md_path: Path) -> list[str]:
  text = kd_md_path.read_text(encoding="utf-8")
  found = sorted(set(re.findall(r"\bKD-0[1-9]\b", text)))
  return found


def _receipt_errors(paths: dict[str, Path]) -> list[str]:
  receipt = _load_json(paths["c053_receipt"])
  attempt = paths["cs1_manifest"].parent.parent
  errors = [
    f"C053_ATTEMPT_MISMATCH:{key}"
    for key, rel in C053_PATHS.items()
    if paths[key] != (attempt / rel).resolve()
  ]
  if paths["c052_collection"] != C052_COLLECTION_PATH.resolve():
    errors.append("C052_COLLECTION_PATH_MISMATCH")
  if (
    receipt.get("schema") != "cn_c053_acceptance_receipt/v1"
    or receipt.get("card") != "C053"
    or receipt.get("attempt") != attempt.name
    or receipt.get("status") not in {"VERIFIED_NOT_COMMITTED", "COMMITTED"}
    or (receipt.get("verify") or {}).get("verified") is not True
  ):
    return [*errors, "INVALID_C053_RECEIPT"]
  manifest = _load_json(paths["cs1_manifest"])
  cosim = receipt["cosim"]
  fresh = _load_json(paths["c053_build_freshness"])
  if (
    cosim["cs1_manifest_sha256"] != _sha256_file(paths["cs1_manifest"])
    or cosim["matrix_sha256"] != manifest.get("matrix_sha256")
    or manifest.get("schema") != "cn_w3_cs1_manifest/v1"
    or manifest.get("card") != "C053"
  ):
    errors.append("C053_MANIFEST_RECEIPT_MISMATCH")
  if (
    receipt["build_freshness"] != fresh
    or receipt["verify"]["g3_invariants"]["library_sha256"] != fresh["library_sha256"]
  ):
    errors.append("C053_LIBRARY_RECEIPT_MISMATCH")
  for key, pin in (
    ("c053_loader_rejections", "loader_rejections_sha256"),
    ("c053_runtime_faults", "runtime_faults_sha256"),
    ("c053_checker_mutations", "checker_mutations_sha256"),
    ("c053_malignant_report", "w3_malignant_report_sha256"),
  ):
    if receipt["negatives_and_mutations"].get(pin) != _sha256_file(paths[key]):
      errors.append(f"C053_RECEIPT_HASH_MISMATCH:{key}")
  return errors


def _inflight_switch(
  rdir: Path, states: list[dict[str, Any]], tasks: list[dict[str, Any]]
) -> dict[str, Any] | None:
  """Join actual handshakes to non-trapping retirements within the single-generation dual run."""
  generations = {t["ctx_slot"]: t["ctx_generation"] for t in tasks}
  if len(tasks) != 2 or set(generations) != {0, 1}:
    return None  # issue records have no generation; slot reuse would make the join ambiguous
  issued: dict[tuple[int, int], tuple[int, int, int]] = {}
  issue_path = rdir / "probe/issue_raw.jsonl"
  with issue_path.open() as stream:
    header = json.loads(next(stream, "{}"))
    if header.get("schema") != "cn_probe_issue/v1" or header.get("tile") != 0:
      return None
    trailer = None
    last_edge = -1
    for count, line in enumerate(stream, 2):
      row = json.loads(line)
      if trailer is not None:
        return None
      if row.get("event") == "end":
        trailer = row
        if row.get("complete") is not True or row.get("records") != count:
          return None
      if row.get("event") != "issue_edge":
        continue
      edge = row["edge"]
      if edge <= last_edge:
        return None
      last_edge = edge
      for lane in row["lanes"]:
        if lane["valid"] == 1 and lane["ready"] == 1:
          key = (row["issue_ctx"], lane["op_seq"])
          if key in issued:
            return None
          issued[key] = (edge, lane["pc"], lane["inst"])
    if trailer is None:
      return None
  retired: set[tuple[int, int]] = set()
  ops: dict[int, list[dict[str, int]]] = {0: [], 1: []}
  with (rdir / "retirements.jsonl").open() as stream:
    for line in stream:
      row = json.loads(line)
      w = row["words"]
      ctx, gen, seq = w[g3_chk.W_CTX_SLOT], w[g3_chk.W_CTX_GEN], w[g3_chk.W_OP_SEQ]
      identity = (ctx, seq)
      issue = issued.get(identity)
      if (
        identity in retired
        or ctx not in generations
        or gen != generations[ctx]
        or row["tile"] != 0
        or issue is None
        or issue[1:] != (w[g3_chk.W_PC], w[g3_chk.W_INSN])
        or issue[0] >= row["edge_ordinal"]
      ):
        return None
      retired.add(identity)
      if not w[g3_chk.W_TRAP]:
        ops[ctx].append(
          {
            "ctx": ctx,
            "generation": gen,
            "op_seq": seq,
            "pc": issue[1],
            "insn": issue[2],
            "issue": issue[0],
            "retire": row["edge_ordinal"],
          }
        )
  for start, end in pairwise(states):
    lo, hi = start["edge"], end["edge"]
    if not start["inst_busy"] or start["inst_owner"] != 0:
      continue
    for b in ops[1]:
      if lo <= b["issue"] < b["retire"] < hi:
        for a in ops[0]:
          if lo <= a["issue"] < b["issue"] and b["retire"] < a["retire"] <= hi:
            return {"a_lease_start": lo, "a": a, "b": b, "a_lease_end": hi}
  return None


def _dual_witness(rdir: Path, out: Path) -> tuple[Path, list[str], list[str]]:
  """Use independent C047 role vectors and physical lease/retire edges, not reported overlap."""
  oracle_path = VERIF_DIR / "scenarios/w5_matmul_dual.yaml"
  case = load_dual_case(oracle_path)
  manifest = _load_json(rdir / "manifest.json")
  report = _load_json(rdir / "report.json")
  numeric: list[str] = []
  switches: list[str] = []
  roles = {r["context"]: r for r in manifest["roles"]}
  samples = []
  if manifest.get("oracle_sha256") != _sha256_file(oracle_path) or set(roles) != {0, 1}:
    numeric.append("DUAL_ORACLE_IDENTITY")
  for role in case.roles:
    c = role.context
    output = rdir / f"output_ctx{c}.bin"
    actual = output.read_bytes() if output.is_file() else b""
    expected_sha = hashlib.sha256(role.expected_output_bytes).hexdigest()
    flags = {"vme": role.vme_flags_delta, "rvv": role.rvv_flags_delta}
    declared = roles.get(c, {})
    if declared.get("expected_output_sha256") != expected_sha:
      numeric.append(f"DUAL_EXPECTED_MISMATCH:ctx{c}")
    if declared.get("inputs") != {k: hashlib.sha256(v).hexdigest() for k, v in role.input_bytes.items()}:
      numeric.append(f"DUAL_INPUT_MISMATCH:ctx{c}")
    observed_flags = report.get("roles", {}).get(f"ctx{c}", {}).get("observed_flags")
    if actual != role.expected_output_bytes or observed_flags != flags:
      numeric.append(f"DUAL_OUTPUT_OR_FLAGS_MISMATCH:ctx{c}")
    samples.append(
      {
        "context": c,
        "path": str(output),
        "actual_sha256": hashlib.sha256(actual).hexdigest(),
        "expected_sha256": expected_sha,
        "expected_flags": flags,
        "bytes": len(actual),
      }
    )
  issue_path = rdir / "probe/issue_raw.jsonl"
  probe, errors = g3_chk.parse_vme_region_probe(rdir / "probe/vme_region_raw.jsonl")
  switches.extend(errors)
  try:
    witness = _inflight_switch(rdir, (probe or {}).get("inst_states", []), report.get("accepted_tasks", []))
  except (ValueError, KeyError, TypeError, IndexError, OSError) as exc:
    witness = None
    switches.append(f"INVALID_DUAL_ISSUE_TRACE: {exc}")
  if witness is None:
    switches.append("NO_DUAL_INFLIGHT_SWITCH")
  path = out / "dual_witness.json"
  path.write_text(
    json.dumps(
      {
        "oracle": str(oracle_path),
        "oracle_sha256": _sha256_file(oracle_path),
        "roles": samples,
        "switch": witness,
        "issue_sha256": _sha256_file(issue_path) if issue_path.is_file() else None,
        "numeric_errors": numeric,
        "switch_errors": switches,
      },
      indent=2,
      sort_keys=True,
    )
    + "\n"
  )
  return path, numeric, switches


def _missing_evidence(matrix: Mapping[str, Any], sub_id: str, entries: list[dict[str, str]]) -> set[str]:
  tid, _, sub = sub_id.partition("/")
  row = matrix[tid]
  if sub:
    row = next(item for item in row["subitems"] if item["id"] == sub)
  return set(row["evidence_kinds"]) - {entry["kind"] for entry in entries}


def _baseline_digest(doc: Mapping[str, Any]) -> str:
  # Only content identities enter the pairing, not temporary output directory names or the proof itself.
  pins = {k: doc["inputs"][k]["sha256"] for k in REQUIRED_INPUT_KEYS}
  runs = sorted((r["scenario"], r["subcase"], r["sha256"]) for r in doc["run_manifests"])
  key = [pins, runs, _sha256_file(Path(__file__)), _sha256_file(TMATRIX_PATH)]
  return hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()


def evaluate_g3_gate(
  inputs_path: Path, out_dir: Path, *, spec_path: Path = G3_SPEC_PATH, preflight: bool = False
) -> tuple[dict[str, Any], int]:
  """Evaluate the CN-G3 stage gate from an explicit `inputs.json` manifest."""
  out = out_dir.resolve()
  out.mkdir(parents=True, exist_ok=True)

  checks: dict[str, dict[str, Any]] = {}
  failures: list[str] = []
  blocked: list[str] = []
  integrity_errors: list[str] = []

  # 1. Spec consistency check (G3.yaml vs REQUIRED_G3_CHECKS).
  spec_ok, spec_errs = _check_spec(spec_path)
  checks["gate.spec"] = {"pass": spec_ok, "errors": spec_errs}
  if not spec_ok:
    failures.extend(spec_errs)

  # 2. Explicit inputs.json validation (NEVER scan out/ by mtime).
  in_path = inputs_path.resolve()
  if not in_path.is_file():
    integrity_errors.append(f"MISSING_INPUTS_MANIFEST: {in_path}")
    checks["inputs.manifest"] = {"pass": False, "errors": list(integrity_errors)}
    gate = {
      "schema": GATE_SCHEMA,
      "stage": "G3",
      "verdict": "MISSING_OR_TAMPERED",
      "exit_code": EXIT_INTEGRITY,
      "inputs_manifest": str(in_path),
      "behavioral_replay_claimed": False,
      "c6_scope": "window_integrity_only_c069_deferred",
      "checks": checks,
      "failures": failures,
      "blocked": blocked,
      "integrity_errors": integrity_errors,
    }
    (out / "cs1_g3.json").write_text(json.dumps(gate, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return gate, EXIT_INTEGRITY

  try:
    inputs_doc = _load_json(in_path)
  except Exception as exc:
    integrity_errors.append(f"MALFORMED_INPUTS_MANIFEST: {exc}")
    inputs_doc = {}

  base_dir = in_path.parent
  resolved_inputs: dict[str, Path] = {}
  run_manifest_pins: dict[tuple[str, str], tuple[Path, str]] = {}
  input_errs: list[str] = []

  if inputs_doc:
    if inputs_doc.get("schema") != INPUTS_SCHEMA or inputs_doc.get("stage") != "G3":
      input_errs.append(
        f"BAD_INPUTS_SCHEMA: schema={inputs_doc.get('schema')!r} stage={inputs_doc.get('stage')!r}"
      )
    raw_inputs = inputs_doc.get("inputs")
    if not isinstance(raw_inputs, Mapping):
      input_errs.append("MISSING_INPUTS_TABLE")
    else:
      required = REQUIRED_INPUT_KEYS if preflight else (*REQUIRED_INPUT_KEYS, "g3_mutation_proof")
      for req_key in required:
        if req_key not in raw_inputs:
          input_errs.append(f"MISSING_REQUIRED_INPUT:{req_key}")
      for key, entry in raw_inputs.items():
        if not isinstance(entry, Mapping) or "path" not in entry or "sha256" not in entry:
          input_errs.append(f"MALFORMED_INPUT_ENTRY:{key}")
          continue
        if key in EXPECTED_INPUT_CHECK_TYPES and entry.get("check_type") != EXPECTED_INPUT_CHECK_TYPES[key]:
          input_errs.append(
            f"WRONG_CHECK_TYPE:{key}: got {entry.get('check_type')!r}, "
            f"expected {EXPECTED_INPUT_CHECK_TYPES[key]!r}"
          )
        fp = _resolve_ref_path(str(entry["path"]), base_dir)
        if not fp.is_file():
          input_errs.append(f"MISSING_EVIDENCE:{key}:{fp}")
        elif _sha256_file(fp) != str(entry["sha256"]):
          input_errs.append(f"HASH_MISMATCH:{key}:{fp}")
        else:
          resolved_inputs[key] = fp.resolve()

    raw_runs = inputs_doc.get("run_manifests")
    if not isinstance(raw_runs, list) or not raw_runs:
      input_errs.append("MISSING_RUN_MANIFESTS_LIST")
    else:
      for rrow in raw_runs:
        if not isinstance(rrow, Mapping):
          input_errs.append("MALFORMED_RUN_MANIFEST_ROW")
          continue
        rkey = (str(rrow.get("scenario", "")), str(rrow.get("subcase", "")))
        if rrow.get("check_type") != "run_manifest_seal_and_trace":
          input_errs.append(f"WRONG_CHECK_TYPE:run_manifest:{rkey}")
        if rkey in run_manifest_pins:
          input_errs.append(f"DUPLICATE_RUN_MANIFEST:{rkey[0]}/{rkey[1]}")
          continue
        fp = _resolve_ref_path(str(rrow.get("path", "")), base_dir)
        want_sha = str(rrow.get("sha256", ""))
        if not fp.is_file():
          input_errs.append(f"MISSING_EVIDENCE:run_manifest:{rkey[0]}/{rkey[1]}:{fp}")
        elif _sha256_file(fp) != want_sha:
          input_errs.append(f"HASH_MISMATCH:run_manifest:{rkey[0]}/{rkey[1]}:{fp}")
        else:
          run_manifest_pins[rkey] = (fp.resolve(), want_sha)

  if not inputs_doc:
    input_errs.append("EMPTY_OR_INVALID_INPUTS")
  if not input_errs:
    try:
      input_errs.extend(_receipt_errors(resolved_inputs))
    except (ValueError, OSError, TypeError, KeyError, AttributeError) as exc:
      input_errs.append(f"MALFORMED_C053_RECEIPT_OR_INPUT:{exc}")
  if input_errs:
    integrity_errors.extend(input_errs)
  checks["inputs.manifest"] = {
    "pass": not input_errs,
    "named_inputs_verified": len(resolved_inputs),
    "run_manifests_verified": len(run_manifest_pins),
    "errors": input_errs,
  }

  if integrity_errors:
    for cname in REQUIRED_G3_CHECKS:
      checks.setdefault(cname, {"pass": False, "errors": ["SKIPPED_DUE_TO_INVALID_INPUTS"]})
    gate = {
      "schema": GATE_SCHEMA,
      "stage": "G3",
      "verdict": "MISSING_OR_TAMPERED",
      "exit_code": EXIT_INTEGRITY,
      "inputs_manifest": str(in_path),
      "behavioral_replay_claimed": False,
      "c6_scope": "window_integrity_only_c069_deferred",
      "checks": checks,
      "failures": failures,
      "blocked": blocked,
      "integrity_errors": integrity_errors,
    }
    (out / "cs1_g3.json").write_text(json.dumps(gate, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return gate, EXIT_INTEGRITY

  cs1_manifest_path = resolved_inputs["cs1_manifest"]
  cs1_manifest = _load_json(cs1_manifest_path)
  mdir = cs1_manifest_path.parent

  # Cross-check inputs.json run_manifests 1-to-1 against cs1_manifest.json g3_runs.
  g3_runs = list(cs1_manifest.get("g3_runs") or [])
  runs_by_key: dict[tuple[str, str], dict[str, Any]] = {}
  run_dir_by_key: dict[tuple[str, str], Path] = {}
  manifest_sync_errs: list[str] = []
  for row in g3_runs:
    rkey = (str(row.get("scenario")), str(row.get("subcase")))
    runs_by_key[rkey] = row
    rdir = _resolve_ref_path(str(row["run_dir"]), mdir).resolve()
    run_dir_by_key[rkey] = rdir
    if rkey not in run_manifest_pins:
      manifest_sync_errs.append(f"DANGLING_REF:inputs.json missing run_manifest for {rkey[0]}/{rkey[1]}")
    else:
      pin_path, pin_sha = run_manifest_pins[rkey]
      want_mpath = (rdir / "manifest.json").resolve()
      if pin_path != want_mpath:
        manifest_sync_errs.append(
          f"DANGLING_REF:run_manifest path mismatch for {rkey[0]}/{rkey[1]}: {pin_path} != {want_mpath}"
        )
      elif str((row.get("files_sha256") or {}).get("manifest.json", "")) != pin_sha:
        manifest_sync_errs.append(f"HASH_MISMATCH:run_manifest digest drift for {rkey[0]}/{rkey[1]}")
  for rkey in sorted(set(run_manifest_pins) - set(runs_by_key)):
    manifest_sync_errs.append(f"DANGLING_REF:extra run_manifest not in cs1_manifest: {rkey[0]}/{rkey[1]}")
  if manifest_sync_errs:
    integrity_errors.extend(manifest_sync_errs)
    checks["inputs.manifest"]["pass"] = False
    checks["inputs.manifest"]["errors"].extend(manifest_sync_errs)

  # 3. Live re-hash + re-run of c4_numeric.verify_manifest (NEVER trust cached verify_report.json).
  verify_dir = out / "verify"
  verify_report = c4_numeric.verify_manifest(cs1_manifest_path, verify_dir)
  c4_verify_errs: list[str] = []
  c4_verify_integrity: list[str] = []
  c4_verify_blocked: list[str] = []

  for c4_v in verify_report.get("c4_numeric") or []:
    tv = str(c4_v.get("t_verdict", ""))
    if tv == "BLOCKED":
      c4_verify_blocked.append(f"c4:{c4_v.get('t_id')}: {c4_v.get('notes', 'BLOCKED')}")
    elif tv != "PASS":
      reason = str(c4_v.get("reason") or (c4_v.get("checker") or [{}])[0].get("reason") or tv)
      if any(tok in reason for tok in INTEGRITY_REASONS):
        c4_verify_integrity.append(f"c4:{c4_v.get('t_id')}: {reason}")
      else:
        c4_verify_errs.append(f"c4:{c4_v.get('t_id')}: {reason}")

  for chk in verify_report.get("checks") or []:
    if chk.get("pass"):
      continue
    ev_name = str(chk.get("evidence", ""))
    reason = str(chk.get("reason", "FAIL"))
    if chk.get("t_verdict") == "BLOCKED":
      c4_verify_blocked.append(f"{ev_name}: {reason}")
    elif any(tok in reason for tok in INTEGRITY_REASONS):
      c4_verify_integrity.append(f"{ev_name}: {reason}")
    else:
      c4_verify_errs.append(f"{ev_name}: {reason}")

  g3_summary = verify_report.get("g3_summary") or {}
  if not g3_summary:
    c4_verify_errs.append("MISSING_G3_SUMMARY")

  if c4_verify_integrity:
    integrity_errors.extend(c4_verify_integrity)
  if c4_verify_blocked:
    blocked.extend(c4_verify_blocked)
  if c4_verify_errs:
    failures.extend(c4_verify_errs)
  checks["c4.verify_rerun"] = {
    "pass": (
      bool(verify_report.get("verified"))
      and not c4_verify_errs
      and not c4_verify_integrity
      and not c4_verify_blocked
    ),
    "total_checks": len(verify_report.get("checks") or []),
    "passed_checks": sum(1 for c in (verify_report.get("checks") or []) if c.get("pass")),
    "c4_numeric_count": len(verify_report.get("c4_numeric") or []),
    "g3_passed_runs": int(g3_summary.get("passed_runs", 0)),
    "g3_total_runs": int(g3_summary.get("total_runs", 0)),
    "errors": c4_verify_errs + c4_verify_integrity + c4_verify_blocked,
  }

  # 4. Engine authenticity, precision/FP16 guard, and real RTL tier verification.
  eng_errs: list[str] = []
  eng_blocked: list[str] = []
  if not NUMERIC_PROFILE_PATH.is_file():
    integrity_errors.append(f"MISSING_EVIDENCE:numeric_profile:{NUMERIC_PROFILE_PATH}")
  eng_errs.extend(_scan_forbidden_precision(cs1_manifest, prefix="cs1_manifest"))

  want_cfg_sha = _sha256_file(CS1_C2_CONFIG)
  build_fresh = (
    _load_json(resolved_inputs["c053_build_freshness"]) if "c053_build_freshness" in resolved_inputs else {}
  )
  if not build_fresh.get("verified") or not build_fresh.get("vme_native"):
    eng_errs.append(f"BUILD_FRESHNESS_UNVERIFIED: {build_fresh}")
  expected_lib_sha = str(build_fresh.get("library_sha256") or "")

  vme_vtfmm_counts: dict[str, dict[str, int]] = {}
  rvv_opv_counts: dict[str, int] = {}
  observed_lib_shas: set[str] = set()
  loaded_run_manifests: dict[tuple[str, str], dict[str, Any]] = {}
  loaded_run_reports: dict[tuple[str, str], dict[str, Any]] = {}

  for rkey, rdir in sorted(run_dir_by_key.items()):
    sname, sub_name = rkey
    label = f"{sname}/{sub_name}" if sub_name != "." else sname
    mp = rdir / "manifest.json"
    rp = rdir / "report.json"
    retp = rdir / "retirements.jsonl"
    if not mp.is_file() or not rp.is_file() or not retp.is_file():
      continue  # Already captured by integrity_errors / c4.verify_rerun.
    rm = _load_json(mp)
    rr = _load_json(rp)
    loaded_run_manifests[rkey] = rm
    loaded_run_reports[rkey] = rr

    if str(rr.get("verdict")) == "BLOCKED":
      eng_blocked.append(f"{label}: run verdict is BLOCKED")

    eng_errs.extend(_scan_forbidden_precision(rm, prefix=f"{label}.manifest"))
    eng_errs.extend(_scan_forbidden_precision(rr, prefix=f"{label}.report"))

    mach = _extract_run_machine_fields(rm)
    if mach["backend"] != "rtl" or mach["rtl_tile_mask"] != 1 or mach["target"] != "cs1_c2":
      eng_errs.append(f"{label}: NON_RTL_OR_WRONG_TARGET: {mach}")
    if mach["config_sha256"] != want_cfg_sha:
      eng_errs.append(f"{label}: CONFIG_SHA_MISMATCH: {mach['config_sha256']} != {want_cfg_sha}")
    lsha = str(mach["library_sha256"] or "")
    if lsha:
      observed_lib_shas.add(lsha)
    if expected_lib_sha and lsha != expected_lib_sha:
      eng_errs.append(f"{label}: LIBRARY_SHA_MISMATCH: {lsha} != {expected_lib_sha}")

    if sname in POSITIVE_VME_SCENARIOS:
      ctxs = (
        (0, 1)
        if (sname == "w3_vme_dual_contention" and sub_name == "dual")
        else ((1,) if (sname == "w3_vme_dual_contention" and sub_name == "ctx1") else (0,))
      )
      dec = g3_chk.decode_vme_retirements(retp)
      ctx_vtfmm: dict[str, int] = {}
      for c in ctxs:
        vcount = sum(1 for op in dec["per_ctx_ops"].get(c, []) if op.get("kind") == "VTFMM_ALT")
        ctx_vtfmm[f"ctx{c}"] = vcount
        if vcount < 1:
          eng_errs.append(
            f"{label}: VME_ENGINE_IMPERSONATION: ctx{c} retired 0 VTFMM_ALT in retirements.jsonl"
          )
      vme_vtfmm_counts[label] = ctx_vtfmm

      vme_inst = rr.get("vme_install") or {}
      if (
        int(vme_inst.get("policy_active", 0)) <= 0
        or int(vme_inst.get("ranges_active", 0)) <= 0
        or int(vme_inst.get("policy_streams_complete", 0)) != 1
        or int(vme_inst.get("range_streams_complete", 0)) != 1
        or int(vme_inst.get("results_observed", 0)) < len(ctxs)
      ):
        eng_errs.append(f"{label}: VME_ENGINE_ACTIVATION_INCOMPLETE: {vme_inst}")

      probe, perrs = g3_chk.parse_vme_region_probe(rdir / "probe/vme_region_raw.jsonl")
      if perrs or probe is None:
        eng_errs.append(f"{label}: VME_HARDWARE_PROBE_INVALID: {perrs}")
      else:
        for c in ctxs:
          has_busy = any(
            int(ev.get("inst_busy", 0)) == 1 and int(ev.get("inst_owner", -1)) == c
            for ev in probe.get("inst_states") or []
          )
          if not has_busy:
            eng_errs.append(f"{label}: VME_ENGINE_IMPERSONATION: ctx{c} never owned hardware VME instance")

    elif sname in POSITIVE_RVV_SCENARIOS:
      tot_ret, opv_cnt = _count_rvv_opv_instructions(retp)
      rvv_opv_counts[label] = opv_cnt
      if tot_ret <= 0 or opv_cnt < 1:
        eng_errs.append(
          f"{label}: RVV_EXECUTION_MISSING: total_retires={tot_ret}, op_v_instructions={opv_cnt}"
        )

    elif sname == "w3_scalar_foundation":
      golden = rr.get("golden") or {}
      if (
        golden.get("bytes_equal") is not True
        or not golden.get("output_sha256_actual")
        or golden.get("output_sha256_actual") != golden.get("output_sha256_expected")
      ):
        eng_errs.append(f"{label}: SCALAR_GOLDEN_MISMATCH: {golden}")
      if int((rr.get("retire_records") or {}).get("count", 0)) <= 0:
        eng_errs.append(f"{label}: SCALAR_RETIRE_STREAM_EMPTY")

  if len(observed_lib_shas) != 1:
    eng_errs.append(f"INCONSISTENT_LIBRARY_SHAS: {sorted(observed_lib_shas)}")

  if eng_errs:
    failures.extend(eng_errs)
  if eng_blocked:
    blocked.extend(eng_blocked)
  checks["engine.authenticity_and_precision"] = {
    "pass": not eng_errs and not eng_blocked,
    "library_sha256": expected_lib_sha,
    "vme_positive_runs_checked": len(vme_vtfmm_counts),
    "rvv_positive_runs_checked": len(rvv_opv_counts),
    "vme_vtfmm_counts": vme_vtfmm_counts,
    "errors": eng_errs + eng_blocked,
  }

  # 5. Family completeness gate (C052 15 compute families x [full, tail] + scalar_ctl_v1 = 31 bindings).
  fam_errs: list[str] = []
  missing_families: list[str] = []
  unpassed_families: list[str] = []
  family_rows: list[dict[str, Any]] = []

  coll = yaml.safe_load(resolved_inputs["c052_collection"].read_text(encoding="utf-8"))
  res_rep = _load_json(resolved_inputs["c053_resource_report"])
  map_rep = _load_json(resolved_inputs["c053_source_node_map"])

  req_fams = list(coll.get("required_families") or [])
  if set(req_fams) != set(G3_COMPUTE_FAMILIES) or len(req_fams) != len(G3_COMPUTE_FAMILIES):
    fam_errs.append(f"C052_COLLECTION_DRIFT: required_families={req_fams} != {list(G3_COMPUTE_FAMILIES)}")
  deferred_fams = {
    str(r.get("family", "")) for r in (coll.get("deferred_families") or []) if isinstance(r, Mapping)
  }
  if deferred_fams != DEFERRED_MFE_FAMILIES:
    fam_errs.append(
      f"DEFERRED_MFE_BOUNDARY_DRIFT: {sorted(deferred_fams)} != {sorted(DEFERRED_MFE_FAMILIES)}"
    )

  res_by_fv: dict[tuple[str, str], dict[str, Any]] = {}
  for krow in res_rep.get("kernels") or []:
    res_by_fv[(str(krow["family"]), str(krow["variant"]))] = krow
  map_by_fv: dict[tuple[str, str], dict[str, Any]] = {}
  for mrow in map_rep.get("mappings") or []:
    map_by_fv[(str(mrow["family"]), str(mrow["variant"]))] = mrow

  g3_run_pass: dict[tuple[str, str], dict[str, Any]] = {
    (str(r["scenario"]), str(r["subcase"])): r for r in (g3_summary.get("runs") or [])
  }

  expected_fv_list: list[tuple[str, str]] = [
    *((fam, var) for fam in G3_COMPUTE_FAMILIES for var in ("full", "tail")),
    ("scalar", "base"),
  ]
  for fam, var in expected_fv_list:
    rkey = FAMILY_VARIANT_TO_RUN[(fam, var)]
    sname, sub_name = rkey
    run_info = g3_run_pass.get(rkey)
    fam_rm = loaded_run_manifests.get(rkey)
    fam_rr = loaded_run_reports.get(rkey)
    res_k = res_by_fv.get((fam, var))
    map_k = map_by_fv.get((fam, var))
    row_errs: list[str] = []

    if res_k is None or map_k is None:
      row_errs.append(f"MISSING_C052_PACKAGE_LEDGER:{fam}:{var}")
    if run_info is None or fam_rm is None or fam_rr is None:
      missing_families.append(f"{fam}:{var}")
      row_errs.append(f"MISSING_FAMILY:{fam}:{var} (expected executed run {sname}/{sub_name})")
    else:
      verdict = str(fam_rr.get("verdict"))
      if verdict != "PASS" or not run_info.get("pass"):
        unpassed_families.append(f"{fam}:{var}")
        row_errs.append(
          f"UNPASSED_FAMILY:{fam}:{var}: verdict={verdict!r} g3_pass={run_info.get('pass')} "
          "(BLOCKED/FAIL never promoted to PASS)"
        )
      ts = run_info.get("trace_statuses") or {}
      if ts.get("C1") != "PASS" or ts.get("C2") != "PASS" or ts.get("C3") != "PASS":
        row_errs.append(f"FAMILY_TRACE_FAIL:{fam}:{var}: {ts}")
      # Cross-check executed ELF & package_hash against sealed C052 slot record.
      if res_k is not None and map_k is not None:
        if fam == "scalar":
          slot = str((fam_rm.get("launch") or {}).get("slot", "A"))
          pkg_slot = (fam_rm.get("packages") or {}).get(slot) or {}
          got_img = pkg_slot.get("image_sha256")
          got_pkg = pkg_slot.get("package_hash")
        else:
          slot = str(fam_rm.get("slot", "A"))
          got_img = fam_rm.get("image_sha256")
          got_pkg = fam_rm.get("package_hash")
        want_res_slot = (res_k.get("slots") or {}).get(slot) or {}
        want_map_slot = (map_k.get("slots") or {}).get(slot) or {}
        if got_img != want_res_slot.get("elf_sha256") or got_img != want_map_slot.get("image_sha256"):
          row_errs.append(
            f"FAMILY_ELF_HASH_MISMATCH:{fam}:{var}: run={got_img} "
            f"res={want_res_slot.get('elf_sha256')} map={want_map_slot.get('image_sha256')}"
          )
        if got_pkg != want_res_slot.get("package_hash") or got_pkg != want_map_slot.get("package_hash"):
          row_errs.append(f"FAMILY_PACKAGE_HASH_MISMATCH:{fam}:{var}")

    if row_errs:
      fam_errs.extend(row_errs)
    family_rows.append(
      {
        "family": fam,
        "variant": var,
        "kernel": (res_k or {}).get("kernel"),
        "scenario": sname,
        "subcase": sub_name,
        "pass": not row_errs,
        "errors": row_errs,
      }
    )

  if fam_errs:
    failures.extend(fam_errs)
  fam_doc = {
    "schema": FAMILY_SCHEMA,
    "total_bindings": len(expected_fv_list),
    "passed_bindings": sum(1 for r in family_rows if r["pass"]),
    "required_families": [*list(G3_COMPUTE_FAMILIES), "scalar"],
    "deferred_families_g4": sorted(DEFERRED_MFE_FAMILIES),
    "missing_families": sorted(set(missing_families)),
    "unpassed_families": sorted(set(unpassed_families)),
    "complete": not fam_errs,
    "bindings": family_rows,
  }
  (out / "family_completeness.json").write_text(
    json.dumps(fam_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8"
  )
  checks["family.completeness"] = {
    "pass": not fam_errs,
    "passed_bindings": fam_doc["passed_bindings"],
    "total_bindings": fam_doc["total_bindings"],
    "missing_families": fam_doc["missing_families"],
    "unpassed_families": fam_doc["unpassed_families"],
    "deferred_families_g4": fam_doc["deferred_families_g4"],
    "errors": fam_errs,
  }

  # 6. Mandatory G3 T-rows aggregation (`cn_verdict/1`, W7 §5 non-empty PASS).
  trow_errs: list[str] = []
  t_verdicts: list[dict[str, Any]] = []
  c4_by_tid = {str(v.get("t_id")): v for v in (verify_report.get("c4_numeric") or [])}
  run_id = f"cn-g3-{str(cs1_manifest.get('matrix_sha256') or '')[:8]}"
  matrix = {row["t_id"]: row for row in yaml.safe_load(TMATRIX_PATH.read_text())["rows"]}
  dual_dir = run_dir_by_key.get(("w3_vme_dual_contention", "dual"))
  dual_result = (
    _dual_witness(dual_dir, out)
    if dual_dir
    and all((dual_dir / f).is_file() for f in ("report.json", "manifest.json", "retirements.jsonl"))
    and (dual_dir / "probe/issue_raw.jsonl").resolve() == resolved_inputs["dual_issue"]
    else None
  )

  for spec_row in G3_COVERED_T_ROWS:
    tid = str(spec_row["t_id"])
    sub_id = str(spec_row.get("sub_id", tid))
    scens = tuple(spec_row["scenarios"])
    matching_keys = [
      k
      for k in sorted(run_dir_by_key)
      if k[0] in scens and ("subcase" not in spec_row or k[1] == spec_row["subcase"])
    ]

    evidence_entries: list[dict[str, str]] = []
    checker_entries: list[dict[str, str]] = []
    row_ok = True
    row_blocked = False
    row_notes: list[str] = []

    if not matching_keys:
      row_ok = False
      row_notes.append(f"INSUFFICIENT_EVIDENCE: no executed runs for {sub_id}")
    for rk in matching_keys:
      rdir = run_dir_by_key[rk]
      g3_r = g3_run_pass.get(rk)
      ev_p = rdir / "trace/evidence.json"
      if ev_p.is_file():
        evidence_entries.append(
          {"kind": "CS1_LOG", "path": _portable_path(ev_p, out), "sha256": _sha256_file(ev_p), "t_id": tid}
        )
      if g3_r is None or not g3_r.get("pass"):
        row_ok = False
        row_notes.append(f"run {rk[0]}/{rk[1]} failed")
      ts = (g3_r or {}).get("trace_statuses") or {}
      for cname in ("C1", "C2", "C3"):
        st = str(ts.get(cname, "FAIL"))
        if st != "PASS":
          row_ok = False

    checker_entries.append(
      {
        "name": "C1-C3+G3",
        "status": "PASS" if row_ok else "FAIL",
        "reason": "ALL_RUNS_PASS" if row_ok else "; ".join(row_notes),
        "evidence": _portable_path(verify_dir / "g3_verdict_summary.json", out),
      }
    )

    if tid in {"T-05", "T-28"}:
      if dual_result is None:
        row_notes.append("MISSING_DUAL_WITNESS")
      else:
        wp, numeric_errors, switch_errors = dual_result
        row_notes.extend(numeric_errors)
        if tid == "T-05":
          row_notes.extend(switch_errors)
        if not row_notes:
          evidence_entries.append(
            {"kind": "BIT_ORACLE", "path": _portable_path(wp, out), "sha256": _sha256_file(wp), "t_id": tid}
          )
      checker_entries.append(
        {
          "name": "dual_switch_and_writeback" if tid == "T-05" else "dual_bit_oracle",
          "status": "FAIL" if row_notes else "PASS",
          "reason": "; ".join(row_notes) or "MATCH",
          "evidence": _portable_path(out / "dual_witness.json", out),
        }
      )
      row_ok = row_ok and not row_notes
    if "c4_t_id" in spec_row:
      c4_v = c4_by_tid.get(str(spec_row["c4_t_id"]))
      if c4_v is None:
        row_ok = False
        row_notes.append(f"MISSING_BIT_ORACLE:{spec_row['c4_t_id']}")
      else:
        if c4_v.get("t_verdict") == "BLOCKED":
          row_blocked = True
        elif c4_v.get("t_verdict") != "PASS":
          row_ok = False
          row_notes.append(f"C4_FAIL:{c4_v.get('notes')}")
        for ev_item in c4_v.get("evidence") or []:
          ep = Path(str(ev_item["path"]))
          if ep.is_file():
            evidence_entries.append(
              {
                "kind": "BIT_ORACLE",
                "path": _portable_path(ep, out),
                "sha256": _sha256_file(ep),
                "t_id": tid,
              }
            )
        checker_entries.append(
          {
            "name": "C4",
            "status": str((c4_v.get("checker") or [{}])[0].get("status", c4_v.get("t_verdict"))),
            "reason": str((c4_v.get("checker") or [{}])[0].get("reason", "")),
            "evidence": str((c4_v.get("checker") or [{}])[0].get("evidence", "")),
          }
        )

    if spec_row.get("include_build_ledger"):
      for lkey in ("c053_resource_report", "c053_source_node_map"):
        if lkey in resolved_inputs:
          lp = resolved_inputs[lkey]
          evidence_entries.append(
            {"kind": "BUILD", "path": _portable_path(lp, out), "sha256": _sha256_file(lp), "t_id": tid}
          )

    missing = _missing_evidence(matrix, sub_id, evidence_entries)
    if missing:
      row_ok = False
      row_notes.append(f"NOT_EMPTY_PASS_VIOLATION:{sorted(missing)}")

    t_verdict = "BLOCKED" if (row_blocked and row_ok) else ("PASS" if row_ok else "FAIL")
    if t_verdict == "FAIL":
      trow_errs.append(f"{sub_id}: {'; '.join(row_notes) or 'FAIL'}")
    elif t_verdict == "BLOCKED":
      blocked.append(f"{sub_id}: BLOCKED")

    t_verdicts.append(
      {
        "schema": "cn_verdict/1",
        "run_id": run_id,
        "scenario_id": ",".join(scens),
        "t_id": tid,
        "sub_id": sub_id,
        "t_verdict": t_verdict,
        "phase": str(spec_row["phase"]),
        "checker": checker_entries,
        "evidence": evidence_entries,
        "t_scope": str(spec_row["t_scope"]),
        "notes": "" if t_verdict == "PASS" else "; ".join(row_notes),
      }
    )

  if trow_errs:
    failures.extend(trow_errs)
  trows_doc = {
    "schema": TROWS_SCHEMA,
    "covered_verdicts": t_verdicts,
    "deferred_cs2": list(G3_DEFERRED_CS2_ROWS),
  }
  (out / "t_row_verdicts.json").write_text(
    json.dumps(trows_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8"
  )
  checks["t_rows.mandatory_and_not_empty"] = {
    "pass": not trow_errs and all(v["t_verdict"] == "PASS" for v in t_verdicts),
    "covered_count": len(t_verdicts),
    "passed_count": sum(1 for v in t_verdicts if v["t_verdict"] == "PASS"),
    "deferred_cs2": [d["t_id"] for d in G3_DEFERRED_CS2_ROWS],
    "errors": trow_errs,
  }

  # 7. C6 window completeness check across ALL 40 runs (behavioral replay is C069).
  c6_errs: list[str] = []
  for rkey, rdir in sorted(run_dir_by_key.items()):
    sname, sub_name = rkey
    label = f"{sname}/{sub_name}" if sub_name != "." else sname
    is_vme = sname.startswith("w3_vme_")
    c6_errs.extend(_check_c6_window_integrity(rdir, label, is_vme=is_vme))
  if c6_errs:
    integrity_errors.extend(c6_errs)
  checks["window.c6_integrity"] = {
    "pass": not c6_errs,
    "windows_checked": len(run_dir_by_key),
    "behavioral_replay_claimed": False,
    "c6_scope": "window_integrity_only_c069_deferred",
    "errors": c6_errs,
  }

  # 8. KD-01..KD-04 registry adjudication.
  kd_errs: list[str] = []
  kd_ids = _parse_kd_registry(KNOWN_DEVIATIONS_PATH) if KNOWN_DEVIATIONS_PATH.is_file() else []
  expected_kds = ["KD-01", "KD-02", "KD-03", "KD-04"]
  if kd_ids != expected_kds:
    kd_errs.append(f"KD_REGISTRY_MISMATCH: parsed={kd_ids} != {expected_kds}")
  mal_md = resolved_inputs["c053_malignant_report"].read_text(encoding="utf-8")
  for kd in expected_kds:
    if kd not in mal_md:
      kd_errs.append(f"MALIGNANT_REPORT_MISSING_{kd}")
  if "Silent Deviations**: **0**" not in mal_md and "Silent Deviations: **0**" not in mal_md:
    kd_errs.append("MALIGNANT_REPORT_MISSING_ZERO_SILENT_DEVIATIONS")

  t29_v = c4_by_tid.get("T-29") or {}
  kd01_diag = list(t29_v.get("kd01_diagnostics") or [])
  if len(kd01_diag) < 2:
    kd_errs.append(f"KD01_DIAGNOSTICS_MISSING: count={len(kd01_diag)}")
  else:
    for d in kd01_diag:
      if not d.get("dut_matches_normative") or not d.get("raw_ref_differs_from_normative"):
        kd_errs.append(f"KD01_DIAGNOSTIC_INVALID: {d}")

  if kd_errs:
    failures.extend(kd_errs)
  kd_registry = {
    "registry_path": _portable_path(KNOWN_DEVIATIONS_PATH, out),
    "registry_sha256": _sha256_file(KNOWN_DEVIATIONS_PATH) if KNOWN_DEVIATIONS_PATH.is_file() else None,
    "adjudicated_ids": kd_ids,
    "silent_deviations": 0 if not kd_errs else len(kd_errs),
    "kd01_normative_policy": "OVF-ACC-01:max-normal_no_relaxation",
    "kd01_diagnostics": kd01_diag,
  }
  checks["kd.adjudication"] = {"pass": not kd_errs, "kd_registry": kd_registry, "errors": kd_errs}

  # 9. Paired negative & mutation proofs.
  mut_errs: list[str] = []
  loader_neg = _load_json(resolved_inputs["c053_loader_rejections"])
  rt_neg = _load_json(resolved_inputs["c053_runtime_faults"])
  chk_mut = _load_json(resolved_inputs["c053_checker_mutations"])
  if not loader_neg.get("all_rejected") or int(loader_neg.get("rejected_count", 0)) < 40:
    mut_errs.append(
      f"LOADER_REJECTIONS_INCOMPLETE: {loader_neg.get('rejected_count')}/{loader_neg.get('total')}"
    )
  if not rt_neg.get("all_satisfied") or int(rt_neg.get("passed", 0)) < 4:
    mut_errs.append(f"RUNTIME_FAULTS_INCOMPLETE: {rt_neg.get('passed')}/{rt_neg.get('total')}")
  if not chk_mut.get("all_killed") or int(chk_mut.get("killed_count", 0)) < 17:
    mut_errs.append(f"CHECKER_MUTATIONS_SURVIVED: {chk_mut.get('killed_count')}/{chk_mut.get('total')}")

  g3_mut_summary: dict[str, Any] | None = None
  if "g3_mutation_proof" in resolved_inputs:
    try:
      g3_mut = _load_json(resolved_inputs["g3_mutation_proof"])
    except (OSError, ValueError) as exc:
      g3_mut = {}
      integrity_errors.append(f"MALFORMED_G3_MUTATION_PROOF:{exc}")
    mut_errs.extend(_proof_errors(g3_mut, _baseline_digest(inputs_doc)))
    g3_mut_summary = {
      "killed_count": g3_mut.get("killed_count"),
      "total": g3_mut.get("total"),
      "all_killed": g3_mut.get("all_killed"),
    }

  if mut_errs:
    failures.extend(mut_errs)
  checks["mutations.paired_proof"] = {
    "pass": not mut_errs,
    "loader_rejections": f"{loader_neg.get('rejected_count')}/{loader_neg.get('total')}",
    "runtime_faults": f"{rt_neg.get('passed')}/{rt_neg.get('total')}",
    "c053_checker_mutations": f"{chk_mut.get('killed_count')}/{chk_mut.get('total')}",
    "g3_gate_mutations": g3_mut_summary,
    "errors": mut_errs,
  }

  # Final verdict & exit code precedence: 3 (integrity) > 1 (fail) > 2 (blocked) > 0 (pass).
  if integrity_errors:
    verdict = "MISSING_OR_TAMPERED"
    exit_code = EXIT_INTEGRITY
  elif failures:
    verdict = "FAIL"
    exit_code = EXIT_FAIL
  elif blocked:
    verdict = "BLOCKED"
    exit_code = EXIT_BLOCKED
  elif all(checks.get(k, {}).get("pass") for k in REQUIRED_G3_CHECKS):
    verdict = "PRECHECK_PASS" if preflight else "PASS"
    exit_code = EXIT_PASS
  else:
    verdict = "FAIL"
    exit_code = EXIT_FAIL

  gate = {
    "schema": GATE_SCHEMA,
    "stage": "G3",
    "card": "C054",
    "verdict": verdict,
    "exit_code": exit_code,
    "inputs_manifest": _portable_path(in_path, out),
    "inputs_sha256": _sha256_file(in_path),
    "behavioral_replay_claimed": False,
    "c6_scope": "window_integrity_only_c069_deferred",
    "kd_registry": kd_registry,
    "checks": checks,
    "failures": failures,
    "blocked": blocked,
    "integrity_errors": integrity_errors,
  }
  (out / "cs1_g3.json").write_text(json.dumps(gate, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  return gate, exit_code


# ---------------------------------------------------------------------------------------------------
# Live Paired G3-Gate Mutation Proof Runner (10 targeted mutations with anti-symlink isolation)
# ---------------------------------------------------------------------------------------------------

_G3_MUTANT_COPY_TOP_DIRS: dict[str, set[str]] = {
  "G3M1_bit_flip": {"w3_vme_malignant_numeric"},
  "G3M2_precision_widening_ulp": set(),
  "G3M3_fp16_substitution": {"w3_vme_families"},
  "G3M4_rvv_impersonating_vme": {"w3_vme_families"},
  "G3M5_expected_tamper": {"w3_vme_dual_contention"},
  "G3M11_observed_flags": {"w3_vme_malignant_numeric"},
  "G3M6_missing_family": set(),
  "G3M7_dangling_manifest_ref": set(),
  "G3M8_hash_tamper": {"w3_vme_families"},
  "G3M9_truncated_window_c6": {"w3_vme_families"},
  "G3M10_blocked_not_promoted": {"w3_scalar_foundation"},
  "G3M12_drained_switch": {"w3_vme_dual_contention"},
}

_MUTATION_ORACLES = {
  "G3M1_bit_flip": (1, "NUMERIC_FAIL:RTL_VS_PROFILE"),
  "G3M2_precision_widening_ulp": (1, "POLICY_VIOLATION:cs1_manifest.ulp_tolerance"),
  "G3M3_fp16_substitution": (1, "matmul_kblock output.bin bitwise mismatch"),
  "G3M4_rvv_impersonating_vme": (1, "VME_ENGINE_IMPERSONATION"),
  "G3M5_expected_tamper": (1, "DUAL_EXPECTED_MISMATCH:ctx0"),
  "G3M6_missing_family": (1, "MISSING_FAMILY:softmax_online:full"),
  "G3M7_dangling_manifest_ref": (3, "MISSING_EVIDENCE"),
  "G3M8_hash_tamper": (3, "output.bin: HASH_MISMATCH"),
  "G3M9_truncated_window_c6": (3, "NOT_FULLY_REPLAYABLE: dropped_by_quota=1"),
  "G3M10_blocked_not_promoted": (1, "UNPASSED_FAMILY:scalar:base"),
  "G3M11_observed_flags": (1, "malignant flags mismatch"),
  "G3M12_drained_switch": (1, "T-05: NO_DUAL_INFLIGHT_SWITCH"),
}


def _proof_errors(proof: Mapping[str, Any], baseline: str) -> list[str]:
  rows = proof.get("mutants")
  n = len(_MUTATION_ORACLES)
  if (
    proof.get("schema") != MUTATION_PROOF_SCHEMA
    or proof.get("baseline_sha256") != baseline
    or proof.get("baseline_verdict") != "PRECHECK_PASS"
    or proof.get("all_killed") is not True
    or proof.get("total") != n
    or proof.get("killed_count") != n
    or not isinstance(rows, list)
    or len(rows) != n
    or not all(isinstance(r, dict) for r in rows)
    or not all(isinstance(r.get("id"), str) for r in rows)
    or {r["id"] for r in rows} != set(_MUTATION_ORACLES)
  ):
    return ["INVALID_G3_MUTATION_PROOF:baseline, summary or mutant roster"]
  errors = []
  for row in rows:
    rc, reason = _MUTATION_ORACLES[row["id"]]
    reasons = row.get("reasons")
    if (
      row.get("killed") is not True
      or row.get("exit_code") != rc
      or row.get("expected_exit_codes") != [rc]
      or row.get("verdict") != ("FAIL" if rc == 1 else "MISSING_OR_TAMPERED")
      or not isinstance(reasons, list)
      or not any(isinstance(s, str) and reason in s for s in reasons)
    ):
      errors.append(f"INVALID_G3_MUTATION_PROOF:{row['id']}")
  return errors


def _bf16_u16_to_fp16_u16(bf16_bits: int) -> int:
  """Convert a BF16 bit pattern to IEEE 754 binary16 (FP16) bits for substitution testing."""
  f32 = struct.unpack("<f", struct.pack("<I", (bf16_bits & 0xFFFF) << 16))[0]
  try:
    return int(struct.unpack("<H", struct.pack("<e", f32))[0])
  except OverflowError:
    sign = (bf16_bits >> 15) & 1
    return (sign << 15) | 0x7C00


def _copy_cosim_isolated(src_cosim: Path, dst_cosim: Path, copy_dirs: set[str]) -> None:
  """Deep-copy mutated subdirs, c4_numeric_runs, and regular files; symlink untouched subdirs."""
  must_copy = set(copy_dirs) | {"c4_numeric_runs"}
  dst_cosim.mkdir(parents=True, exist_ok=True)
  for child in sorted(src_cosim.iterdir()):
    if child.name == "cs1_manifest.json":
      continue
    target = dst_cosim / child.name
    if not child.is_dir():
      shutil.copy2(child, target)
    elif child.name in must_copy:
      shutil.copytree(child, target)
    else:
      os.symlink(child.resolve(), target)


def _localize_g3_inputs_and_manifest(
  src_inputs: Path, dst_root: Path, copy_dirs: set[str]
) -> tuple[Path, Path, Path]:
  """Create an isolated temp copy of inputs.json + cs1_manifest.json with anti-symlink guards."""
  in_doc = _load_json(src_inputs)
  src_base = src_inputs.parent
  src_man = _resolve_ref_path(str(in_doc["inputs"]["cs1_manifest"]["path"]), src_base).resolve()
  src_cosim = src_man.parent

  dst_cosim = dst_root / "cosim"
  _copy_cosim_isolated(src_cosim, dst_cosim, copy_dirs)

  man = _load_json(src_man)
  src_cosim_abs = src_cosim.resolve()

  def rewrite(raw: str) -> str:
    p = _resolve_ref_path(raw, src_cosim).resolve()
    if p.is_relative_to(src_cosim_abs):
      return str(dst_cosim / p.relative_to(src_cosim_abs))
    return str(p)

  for entry in man.get("evidence") or []:
    entry["path"] = rewrite(str(entry["path"]))
  for entry in man.get("c4_numeric") or []:
    entry["run_dir"] = rewrite(str(entry["run_dir"]))
    c4_rdir = Path(entry["run_dir"])
    dut_p = c4_rdir / "dut_output.json"
    if dut_p.is_file():
      dut_doc = _load_json(dut_p)
      changed = False
      for c in dut_doc.get("cases") or []:
        if isinstance(c, dict) and "output_bin_path" in c:
          c["output_bin_path"] = rewrite(str(c["output_bin_path"]))
          changed = True
      if changed:
        assert dut_p.resolve().is_relative_to(dst_cosim.resolve())
        dut_p.write_text(json.dumps(dut_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        entry["dut_sha256"] = _sha256_file(dut_p)
  for row in man.get("g3_runs") or []:
    row["run_dir"] = rewrite(str(row["run_dir"]))

  dst_man = dst_cosim / "cs1_manifest.json"
  assert not dst_man.is_symlink()
  dst_man.write_text(json.dumps(man, indent=2, sort_keys=True) + "\n", encoding="utf-8")

  # Rewrite inputs.json pointing cs1_manifest & run_manifests into dst_cosim.
  new_inputs = json.loads(json.dumps(in_doc))
  for k, entry in new_inputs["inputs"].items():
    if k == "cs1_manifest":
      entry["path"] = str(dst_man)
      entry["sha256"] = _sha256_file(dst_man)
    else:
      entry["path"] = str(_resolve_ref_path(str(entry["path"]), src_base).resolve())
  for rrow in new_inputs["run_manifests"]:
    rp = _resolve_ref_path(str(rrow["path"]), src_base).resolve()
    if rp.is_relative_to(src_cosim_abs):
      rrow["path"] = str(dst_cosim / rp.relative_to(src_cosim_abs))
    else:
      rrow["path"] = str(rp)

  dst_inputs = dst_root / "inputs.json"
  dst_inputs.write_text(json.dumps(new_inputs, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  return dst_inputs, dst_man, dst_cosim


def _reseal_g3_temp(dst_inputs: Path, dst_man: Path, dst_cosim: Path, run_rel: str | None) -> None:
  """Recompute run_end.json, cs1_manifest.json, and inputs.json hashes inside temp copy."""
  if run_rel is not None:
    rdir = dst_cosim / run_rel
    assert rdir.resolve().is_relative_to(dst_cosim.resolve())
    if (
      (rdir / "run_end.json").is_file()
      and (rdir / "report.json").is_file()
      and (rdir / "manifest.json").is_file()
    ):
      re_doc = _load_json(rdir / "run_end.json")
      rep = _load_json(rdir / "report.json")
      re_doc["manifest_sha256"] = _sha256_file(rdir / "manifest.json")
      re_doc["report_sha256"] = _sha256_file(rdir / "report.json")
      re_doc["verdict"] = rep.get("verdict", re_doc.get("verdict"))
      (rdir / "run_end.json").write_text(
        json.dumps(re_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8"
      )

  man = _load_json(dst_man)
  for entry in man.get("evidence") or []:
    p = Path(entry["path"])
    if p.is_file():
      entry["sha256"] = _sha256_file(p)
  for entry in man.get("c4_numeric") or []:
    c4_rdir = Path(entry["run_dir"])
    dut_p = c4_rdir / "dut_output.json"
    if dut_p.is_file():
      dut_doc = _load_json(dut_p)
      dut_changed = False
      for c in dut_doc.get("cases") or []:
        if isinstance(c, dict) and "output_bin_path" in c and "output_sha256" in c:
          op = Path(str(c["output_bin_path"]))
          if op.is_file():
            new_sha = _sha256_file(op)
            if c["output_sha256"] != new_sha:
              c["output_sha256"] = new_sha
              dut_changed = True
      if dut_changed:
        assert dut_p.resolve().is_relative_to(dst_cosim.resolve())
        dut_p.write_text(json.dumps(dut_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        entry["dut_sha256"] = _sha256_file(dut_p)
  for row in man.get("g3_runs") or []:
    rd = Path(row["run_dir"])
    for rel in list((row.get("files_sha256") or {}).keys()):
      fp = rd / rel
      if fp.is_file():
        row["files_sha256"][rel] = _sha256_file(fp)
  dst_man.write_text(json.dumps(man, indent=2, sort_keys=True) + "\n", encoding="utf-8")

  in_doc = _load_json(dst_inputs)
  in_doc["inputs"]["cs1_manifest"]["sha256"] = _sha256_file(dst_man)
  for rrow in in_doc["run_manifests"]:
    mp = Path(rrow["path"])
    if mp.is_file():
      rrow["sha256"] = _sha256_file(mp)
  dst_inputs.write_text(json.dumps(in_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _delay_outstanding_a(rdir: Path) -> None:
  """Negative control: drain A before B issues; keep every retire, lease transition and output byte."""
  source = rdir / "probe/issue_raw.jsonl"
  rows = [json.loads(line) for line in source.read_text().splitlines()]
  retired = {}
  for line in (rdir / "retirements.jsonl").read_text().splitlines():
    r = json.loads(line)
    retired[(r["words"][0], r["words"][2])] = r["edge_ordinal"]
  probe, errors = g3_chk.parse_vme_region_probe(rdir / "probe/vme_region_raw.jsonl")
  assert probe and not errors
  start, end = next(
    (s["edge"], e["edge"])
    for s, e in pairwise(probe["inst_states"])
    if s["inst_busy"] and s["inst_owner"] == 0
  )
  boundary = max(edge for (ctx, _), edge in retired.items() if ctx == 1 and start < edge < end)
  pending: list[dict[str, int]] = []
  shifted = 0
  for row in rows:
    if row.get("event") != "issue_edge" or row["issue_ctx"] != 0 or row["edge"] < start:
      continue
    edge = row["edge"]
    lanes = row["lanes"]
    accepted = [lane.copy() for lane in lanes if lane["valid"] and lane["ready"]]
    crosses = edge <= boundary and any(retired[0, lane["op_seq"]] > boundary for lane in accepted)
    if not pending and not crosses:
      continue
    pending.extend(accepted)
    for lane in lanes:
      lane["valid"] = 0
    if edge <= boundary:
      shifted += len(accepted)
      continue
    for lane, op in zip(lanes, pending, strict=False):
      assert edge < retired[0, op["op_seq"]]
      lanes[lane["lane"]] = {**op, "lane": lane["lane"]}
    del pending[: len(lanes)]
  assert shifted and not pending
  source.write_text("".join(json.dumps(row, separators=(",", ":")) + "\n" for row in rows))


def _run_one_g3_mutant(args_tuple: tuple[str, str]) -> dict[str, Any]:
  mid, inputs_str = args_tuple
  src_inputs = Path(inputs_str)
  with tempfile.TemporaryDirectory(prefix=f"c054_mut_{mid}_") as tmp:
    troot = Path(tmp)
    original = _load_json(src_inputs)["inputs"]
    src_receipt = _resolve_ref_path(original["c053_receipt"]["path"], src_inputs.parent)
    attempt = troot / src_receipt.parent.parent.name
    dst_inputs, dst_man, dst_cosim = _localize_g3_inputs_and_manifest(
      src_inputs, attempt, _G3_MUTANT_COPY_TOP_DIRS[mid]
    )

    if mid == "G3M1_bit_flip":
      rel = "w3_vme_malignant_numeric/matmul_kblock_malignant"
      ob = dst_cosim / rel / "output.bin"
      assert ob.resolve().is_relative_to(dst_cosim.resolve())
      b = bytearray(ob.read_bytes())
      b[10] ^= 0x01
      ob.write_bytes(bytes(b))
      _reseal_g3_temp(dst_inputs, dst_man, dst_cosim, rel)
      want_codes = {EXIT_FAIL}
    elif mid == "G3M2_precision_widening_ulp":
      man = _load_json(dst_man)
      man["allow_kd01_relaxation"] = True
      man["ulp_tolerance"] = 1
      dst_man.write_text(json.dumps(man, indent=2, sort_keys=True) + "\n", encoding="utf-8")
      _reseal_g3_temp(dst_inputs, dst_man, dst_cosim, None)
      want_codes = {EXIT_FAIL}
    elif mid == "G3M3_fp16_substitution":
      rel = "w3_vme_families/matmul_kblock"
      ob = dst_cosim / rel / "output.bin"
      assert ob.resolve().is_relative_to(dst_cosim.resolve())
      raw = ob.read_bytes()
      fp16_bytes = bytearray()
      for i in range(0, len(raw), 2):
        bf = int.from_bytes(raw[i : i + 2], "little")
        fp16_bytes.extend(_bf16_u16_to_fp16_u16(bf).to_bytes(2, "little"))
      ob.write_bytes(bytes(fp16_bytes))
      _reseal_g3_temp(dst_inputs, dst_man, dst_cosim, rel)
      want_codes = {EXIT_FAIL}
    elif mid == "G3M4_rvv_impersonating_vme":
      rel = "w3_vme_families/matmul_kblock"
      retp = dst_cosim / rel / "retirements.jsonl"
      assert retp.resolve().is_relative_to(dst_cosim.resolve())
      # Replace every VTFMM_ALT word with RVV vadd.vv (0x02008057), keeping output.bin intact.
      out_lines: list[str] = []
      replaced = 0
      for raw_line in retp.read_text(encoding="utf-8").splitlines():
        if not raw_line.strip():
          continue
        row = json.loads(raw_line)
        w = int(row["words"][g3_chk.W_INSN])
        if (w & g3_chk.VTFMM_MASK) == g3_chk.VTFMM_MATCH:
          row["words"][g3_chk.W_INSN] = 0x02008057  # RVV vadd.vv v0, v0, v1
          replaced += 1
        out_lines.append(json.dumps(row, sort_keys=True))
      assert replaced >= 1
      retp.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
      rep_p = dst_cosim / rel / "report.json"
      rep = _load_json(rep_p)
      rep["retirements_sha256"] = _sha256_file(retp)
      rep_p.write_text(json.dumps(rep, indent=2, sort_keys=True) + "\n", encoding="utf-8")
      _reseal_g3_temp(dst_inputs, dst_man, dst_cosim, rel)
      want_codes = {EXIT_FAIL}
    elif mid == "G3M5_expected_tamper":
      rel = "w3_vme_dual_contention/dual"
      mp = dst_cosim / rel / "manifest.json"
      doc = _load_json(mp)
      doc["roles"][0]["expected_output_sha256"] = "0" * 64
      mp.write_text(json.dumps(doc, sort_keys=True) + "\n")
      _reseal_g3_temp(dst_inputs, dst_man, dst_cosim, rel)
      want_codes = {EXIT_FAIL}
    elif mid == "G3M11_observed_flags":
      rel = "w3_vme_malignant_numeric/matmul_kblock_malignant"
      rep_p = dst_cosim / rel / "report.json"
      assert rep_p.resolve().is_relative_to(dst_cosim.resolve())
      rep = _load_json(rep_p)
      rep["observed_flags"]["vme"] ^= 0x04
      rep_p.write_text(json.dumps(rep, indent=2, sort_keys=True) + "\n", encoding="utf-8")
      _reseal_g3_temp(dst_inputs, dst_man, dst_cosim, rel)
      want_codes = {EXIT_FAIL}
    elif mid == "G3M6_missing_family":
      man = _load_json(dst_man)
      man["g3_runs"] = [
        r for r in man["g3_runs"] if r.get("subcase") not in ("softmax_online", "softmax_online_tail")
      ]
      dst_man.write_text(json.dumps(man, indent=2, sort_keys=True) + "\n", encoding="utf-8")
      in_doc = _load_json(dst_inputs)
      in_doc["run_manifests"] = [
        r
        for r in in_doc["run_manifests"]
        if r.get("subcase") not in ("softmax_online", "softmax_online_tail")
      ]
      dst_inputs.write_text(json.dumps(in_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
      _reseal_g3_temp(dst_inputs, dst_man, dst_cosim, None)
      want_codes = {EXIT_FAIL}
    elif mid == "G3M7_dangling_manifest_ref":
      man = _load_json(dst_man)
      man["evidence"][0]["path"] = str(dst_cosim / "nonexistent_dangling_artifact.bin")
      dst_man.write_text(json.dumps(man, indent=2, sort_keys=True) + "\n", encoding="utf-8")
      in_doc = _load_json(dst_inputs)
      in_doc["inputs"]["cs1_manifest"]["sha256"] = _sha256_file(dst_man)
      dst_inputs.write_text(json.dumps(in_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
      want_codes = {EXIT_INTEGRITY}
    elif mid == "G3M8_hash_tamper":
      rel = "w3_vme_families/matmul_kblock"
      ob = dst_cosim / rel / "output.bin"
      assert ob.resolve().is_relative_to(dst_cosim.resolve())
      b = bytearray(ob.read_bytes())
      b[0] ^= 0xFF
      ob.write_bytes(bytes(b))
      # Intentionally DO NOT reseal -> exit 3 HASH_MISMATCH!
      want_codes = {EXIT_INTEGRITY}
    elif mid == "G3M9_truncated_window_c6":
      rel = "w3_vme_families/matmul_kblock"
      evp = dst_cosim / rel / "trace/evidence.json"
      assert evp.resolve().is_relative_to(dst_cosim.resolve())
      ev = _load_json(evp)
      ev["counts"]["dropped_by_quota"] = 1
      evp.write_text(json.dumps(ev, indent=2, sort_keys=True) + "\n", encoding="utf-8")
      rep_p = dst_cosim / rel / "report.json"
      rep = _load_json(rep_p)
      if isinstance(rep.get("trace"), dict):
        rep["trace"]["evidence_sha256"] = _sha256_file(evp)
      rep_p.write_text(json.dumps(rep, indent=2, sort_keys=True) + "\n", encoding="utf-8")
      _reseal_g3_temp(dst_inputs, dst_man, dst_cosim, rel)
      want_codes = {EXIT_INTEGRITY}
    elif mid == "G3M10_blocked_not_promoted":
      rel = "w3_scalar_foundation"
      rep_p = dst_cosim / rel / "report.json"
      assert rep_p.resolve().is_relative_to(dst_cosim.resolve())
      rep = _load_json(rep_p)
      rep["verdict"] = "BLOCKED"
      rep_p.write_text(json.dumps(rep, indent=2, sort_keys=True) + "\n", encoding="utf-8")
      _reseal_g3_temp(dst_inputs, dst_man, dst_cosim, rel)
      want_codes = {EXIT_FAIL}
    elif mid == "G3M12_drained_switch":
      rdir = dst_cosim / "w3_vme_dual_contention/dual"
      assert rdir.resolve().is_relative_to(dst_cosim.resolve())
      _delay_outstanding_a(rdir)
      want_codes = {EXIT_FAIL}
    else:
      raise ValueError(f"unknown G3 mutant id: {mid}")

    # Seal the *isolated* receipt to the localized manifest. Never write the source receipt.
    pins = _load_json(dst_inputs)
    for key, relpath in C053_PATHS.items():
      if key == "dual_issue":
        issue_path = attempt / relpath
        pins["inputs"][key].update(path=str(issue_path), sha256=_sha256_file(issue_path))
      elif key not in {"cs1_manifest", "c053_receipt"}:
        link = attempt / relpath
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(pins["inputs"][key]["path"])
    receipt = _load_json(src_receipt)
    receipt["cosim"]["cs1_manifest_sha256"] = _sha256_file(dst_man)
    rp = attempt / C053_PATHS["c053_receipt"]
    rp.parent.mkdir()
    rp.write_text(json.dumps(receipt, sort_keys=True) + "\n")
    pins["inputs"]["c053_receipt"].update(path=str(rp), sha256=_sha256_file(rp))
    pins["inputs"].pop("g3_mutation_proof", None)
    dst_inputs.write_text(json.dumps(pins, sort_keys=True) + "\n")
    gate_doc, rc = evaluate_g3_gate(dst_inputs, troot / "gate_out", preflight=True)
    reasons = (
      list(gate_doc.get("integrity_errors") or [])
      + list(gate_doc.get("failures") or [])
      + list(gate_doc.get("blocked") or [])
    )
    code, target_reason = _MUTATION_ORACLES[mid]
    killed = rc == code and any(target_reason in reason for reason in reasons)
    return {
      "id": mid,
      "killed": killed,
      "exit_code": rc,
      "expected_exit_codes": sorted(want_codes),
      "verdict": gate_doc.get("verdict"),
      "reasons": reasons,
    }


def run_g3_gate_mutations(inputs_path: Path, out_dir: Path, *, max_workers: int = 2) -> dict[str, Any]:
  """Prove each registered negative against a checked, content-bound positive baseline."""
  out = out_dir.resolve()
  out.mkdir(parents=True, exist_ok=True)
  base, rc = evaluate_g3_gate(inputs_path, out / "baseline", preflight=True)
  if rc != EXIT_PASS or base["verdict"] != "PRECHECK_PASS":
    raise ValueError(f"Mutation baseline did not pass: {out / 'baseline/cs1_g3.json'}")
  mutant_ids = tuple(_G3_MUTANT_COPY_TOP_DIRS.keys())
  jobs = [(mid, str(inputs_path.resolve())) for mid in mutant_ids]
  with ProcessPoolExecutor(max_workers=max_workers) as pool:
    results = list(pool.map(_run_one_g3_mutant, jobs))
  doc = {
    "schema": MUTATION_PROOF_SCHEMA,
    "baseline_verdict": base["verdict"],
    "baseline_sha256": _baseline_digest(_load_json(inputs_path)),
    "total": len(results),
    "killed_count": sum(1 for r in results if r["killed"]),
    "all_killed": all(r["killed"] for r in results),
    "mutants": results,
  }
  (out / "mutation_proof.json").write_text(
    json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8"
  )
  return doc


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--out", required=True, type=Path, help="Output directory for gate artifacts")
  parser.add_argument(
    "--evidence-index",
    type=Path,
    default=None,
    help="Optional path to inputs.json (or dir containing inputs.json); defaults to <out>/inputs.json",
  )
  parser.add_argument(
    "--build-inputs",
    action="store_true",
    help="Generate <out>/inputs.json explicitly from a C053 attempt directory / receipt",
  )
  parser.add_argument("--c053-attempt", type=Path, default=None, help="C053 attempt directory")
  parser.add_argument("--c053-receipt", type=Path, default=None, help="Optional explicit C053 receipt.json")
  parser.add_argument(
    "--g3-mutation-proof",
    type=Path,
    default=None,
    help="Optional paired G3 mutation_proof.json to bind into inputs.json",
  )
  parser.add_argument(
    "--run-mutations",
    action="store_true",
    help="Precheck the positive baseline and run the registered paired G3 mutations",
  )
  parser.add_argument("--spec", type=Path, default=G3_SPEC_PATH, help="Path to G3.yaml gate spec")
  args = parser.parse_args(argv)

  if args.build_inputs:
    if args.c053_attempt is None:
      print("error: --build-inputs requires --c053-attempt", file=sys.stderr)
      return 2
    out_inputs = build_inputs_manifest(
      args.c053_attempt, args.out, c053_receipt=args.c053_receipt, g3_mutation_proof=args.g3_mutation_proof
    )
    print(json.dumps({"inputs_manifest": str(out_inputs), "sha256": _sha256_file(out_inputs)}, indent=2))
    return 0

  idx = args.evidence_index or (args.out / "inputs.json")
  if idx.is_dir():
    idx = idx / "inputs.json"

  if args.run_mutations:
    if not idx.is_file():
      print(f"error: inputs manifest missing for --run-mutations: {idx}", file=sys.stderr)
      return EXIT_INTEGRITY
    doc = run_g3_gate_mutations(idx, args.out)
    print(json.dumps(doc, indent=2, sort_keys=True))
    return 0 if doc["all_killed"] else 1

  # Normalize external --evidence-index into <out>/inputs.json only when distinct & readable.
  if idx.is_file() and idx.resolve() != (args.out.resolve() / "inputs.json"):
    args.out.mkdir(parents=True, exist_ok=True)
    try:
      norm = _load_json(idx)
    except (OSError, ValueError, TypeError):
      # The evaluator emits the same structured error for local and external indexes.
      _, rc = evaluate_g3_gate(idx, args.out, spec_path=args.spec)
      return rc
    if isinstance(norm.get("inputs"), dict):
      for entry in norm["inputs"].values():
        if isinstance(entry, dict) and "path" in entry:
          entry["path"] = _portable_path(_resolve_ref_path(str(entry["path"]), idx.parent), args.out)
    if isinstance(norm.get("run_manifests"), list):
      for rrow in norm["run_manifests"]:
        if isinstance(rrow, dict) and "path" in rrow:
          rrow["path"] = _portable_path(_resolve_ref_path(str(rrow["path"]), idx.parent), args.out)
    copied_idx = args.out / "inputs.json"
    copied_idx.write_text(json.dumps(norm, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    idx = copied_idx

  gate, rc = evaluate_g3_gate(idx, args.out, spec_path=args.spec)
  print(json.dumps(gate, indent=2, sort_keys=True))
  return rc


if __name__ == "__main__":
  raise SystemExit(main())
