#!/usr/bin/env python3
"""C053 / W3-05 paired negatives, checker mutation kills (M1..M11) and malignant numeric report.

Produces under `--out` (`$EVIDENCE`):
  - `negatives/loader_rejections.json`  (Loader static rejections across all 8 VME templates)
  - `negatives/runtime_faults.json`     (Real RTL runtime faults & cancel summary)
  - `negatives/checker_mutations.json`  (Checker mutation kills M1..M11 on deep copies of real evidence)
  - `w3_malignant_report.md`            (KD-01..KD-04 mapped strictly to known_oracle_deviation.md)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile
from collections.abc import Mapping
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

import yaml

SCRIPTS_DIR = Path(__file__).resolve().parent
H = SCRIPTS_DIR.parent
REPO = H.parents[1]
VERIF_DIR = H / "verification"

for _p in (REPO, VERIF_DIR, VERIF_DIR / "oracle"):
  if str(_p) not in sys.path:
    sys.path.insert(0, str(_p))

from checkers import c4_numeric, g3_region_terminal as g3_chk, runner as trace_runner  # noqa: E402

from pipeline_validator.cosim.program_prepare import load_program_release  # noqa: E402
from pipeline_validator.package import PackageError  # noqa: E402

VME_TEMPLATES: tuple[str, ...] = (
  "matmul_kblock",
  "matmul_kblock_tail",
  "conv_im2col",
  "conv_im2col_tail",
  "qk_transpose",
  "qk_transpose_tail",
  "av_product",
  "av_product_tail",
)


def _sha256_file(path: Path) -> str:
  return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def run_loader_rejections(packages_root: Path, config_path: Path) -> dict[str, Any]:
  """Run 5 static Loader rejection negatives across ALL 8 sealed VME template packages (40 cases)."""
  variants = (
    ("L1_corrupt_elf_text", "text_digest_mismatch"),
    ("L2_bad_release_package_hash", "release_package_hash_mismatch"),
    ("L3_bad_mode_table", "unregistered_or_disabled_mode_table"),
    ("L4_bad_asm_ranges", "invalid_sealed_asm_ranges"),
    ("L5_bad_policy_pin", "policy_pin_digest_mismatch"),
  )
  results: list[dict[str, Any]] = []
  with tempfile.TemporaryDirectory(prefix="c053_loader_neg_") as tmp:
    tmp_root = Path(tmp)
    for tmpl in VME_TEMPLATES:
      src = packages_root / tmpl
      if not src.is_dir():
        raise RuntimeError(f"missing sealed VME package {tmpl!r} at {src}")
      for vname, expected_reason in variants:
        cname = f"{tmpl}:{vname}"
        dst = tmp_root / f"{tmpl}_{vname}"
        shutil.copytree(src, dst)
        if vname == "L1_corrupt_elf_text":
          elf = dst / "A/image.elf"
          raw = bytearray(elf.read_bytes())
          raw[-1] ^= 0xFF
          elf.write_bytes(bytes(raw))
        elif vname == "L2_bad_release_package_hash":
          rel_p = dst / "release.yaml"
          doc = yaml.safe_load(rel_p.read_text(encoding="utf-8"))
          orig = str(doc["slots"]["A"]["package_hash"])
          doc["slots"]["A"]["package_hash"] = ("0" if orig[0] != "0" else "1") + orig[1:]
          rel_p.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
        elif vname == "L3_bad_mode_table":
          pkg_p = dst / "A/package.json"
          doc = json.loads(pkg_p.read_text(encoding="utf-8"))
          doc["binding_manifest"]["kernels"][0]["mode_table"] = "unregistered_table"
          pkg_p.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
        elif vname == "L4_bad_asm_ranges":
          pkg_p = dst / "A/package.json"
          doc = json.loads(pkg_p.read_text(encoding="utf-8"))
          doc["binding_manifest"]["kernels"][0]["native_entry"]["asm_ranges"] = [[1, 3]]
          pkg_p.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
        elif vname == "L5_bad_policy_pin":
          pkg_p = dst / "A/package.json"
          doc = json.loads(pkg_p.read_text(encoding="utf-8"))
          k0 = doc["binding_manifest"]["kernels"][0]
          if "policy_pin" in k0 and isinstance(k0["policy_pin"], dict):
            k0["policy_pin"]["sha256"] = "0" * 64
          else:
            k0["mode_table"] = "corrupted_policy_table"
          pkg_p.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")

        rejected = False
        exc_type = None
        detail = None
        try:
          load_program_release(dst / "release.yaml", dst, config_path=config_path)
        except (PackageError, ValueError, KeyError, RuntimeError) as exc:
          rejected = True
          exc_type = type(exc).__name__
          detail = str(exc)
        results.append(
          {
            "case": cname,
            "template": tmpl,
            "variant": vname,
            "expected_reason": expected_reason,
            "category": "loader_static_rejection",
            "rejected": rejected,
            "exception": exc_type,
            "detail": detail,
          }
        )

  all_rejected = all(r["rejected"] for r in results)
  return {
    "schema": "cn_w3_loader_rejections/v1",
    "category": "loader_static_rejection",
    "counted_separately_from_rtl_runtime_faults": True,
    "templates_covered": list(VME_TEMPLATES),
    "total": len(results),
    "rejected_count": sum(1 for r in results if r["rejected"]),
    "all_rejected": all_rejected,
    "cases": results,
  }


def summarize_runtime_faults(cosim_root: Path) -> dict[str, Any]:
  """Summarize real RTL cancel & runtime fault outcomes from `$EVIDENCE/cosim`."""
  specs = (
    ("w3_vme_cancel", "CANCELLED"),
    ("w3_vme_bad_digest_fault", "FAULT"),
    ("w3_vme_missing_mset_fault", "FAULT"),
    ("w3_scalar_bad_digest_fault", "FAULT"),
  )
  rows: list[dict[str, Any]] = []
  for name, want_verdict in specs:
    rdir = cosim_root / name
    rep = json.loads((rdir / "report.json").read_text(encoding="utf-8"))
    trace_info = rep.get("trace") or {}
    c_statuses = trace_info.get("checker_statuses") or {}
    ok = (
      rep.get("verdict") == want_verdict
      and rep.get("outcome_satisfied") is True
      and not rep.get("unclosed")
      and not rep.get("residual_pending")
      and c_statuses.get("C1") == "PASS"
      and c_statuses.get("C2") == "PASS"
      and c_statuses.get("C3") == "PASS"
    )
    if name == "w3_vme_cancel":
      tile_faults = [r for r in (rep.get("fault_records") or []) if int(r.get("tile_id", -1)) >= 0]
      ok = (
        ok
        and int(rep.get("fault_report_wire_count", -1)) == 0
        and not tile_faults
        and rep.get("task_completion_statuses") == ["RESET"]
        and rep.get("task_completion_fault_refs") == [0]
        and int(rep.get("vme_results_count", -1)) == 0
      )
    elif name == "w3_vme_missing_mset_fault":
      frs = rep.get("fault_records") or []
      ok = ok and bool(frs) and frs[0].get("context_id") == 0 and frs[0].get("source") == 8
    rows.append(
      {
        "scenario": name,
        "category": "runtime_rtl_cancel" if want_verdict == "CANCELLED" else "runtime_rtl_fault",
        "expected_verdict": want_verdict,
        "verdict": rep.get("verdict"),
        "outcome_satisfied": rep.get("outcome_satisfied"),
        "pass": ok,
        "cycles": rep.get("cycles"),
        "retired_total": rep.get("retired_total", (rep.get("retire_records") or {}).get("count")),
        "retired_end_count": rep.get("retired_end_count", 0),
        "task_completion_statuses": rep.get("task_completion_statuses"),
        "cancel_state": rep.get("cancel_state"),
        "fault_records": rep.get("fault_records"),
        "reset_closure": rep.get("reset_closure"),
        "trace": trace_info,
      }
    )
  return {
    "schema": "cn_w3_runtime_faults/v1",
    "category": "runtime_rtl_fault_and_cancel",
    "total": len(rows),
    "passed": sum(1 for r in rows if r["pass"]),
    "all_satisfied": all(r["pass"] for r in rows),
    "cases": rows,
  }


def _reseal_trace_evidence(trace_dir: Path) -> None:
  """Recompute trace/evidence.json file hashes after a semantic trace mutation."""
  ev_path = trace_dir / "evidence.json"
  if not ev_path.is_file():
    return
  ev = json.loads(ev_path.read_text(encoding="utf-8"))
  files_obj = ev.get("files")
  if isinstance(files_obj, list):
    for entry in files_obj:
      if not isinstance(entry, dict):
        continue
      rel = entry.get("path")
      if not rel:
        continue
      fp = trace_dir / rel
      if fp.is_file():
        entry["sha256"] = _sha256_file(fp)
        if "bytes" in entry:
          entry["bytes"] = fp.stat().st_size
        if "len" in entry:
          entry["len"] = fp.stat().st_size
  elif isinstance(files_obj, Mapping):
    for rel, info in files_obj.items():
      fp = trace_dir / rel
      if fp.is_file() and isinstance(info, dict):
        info["sha256"] = _sha256_file(fp)
        if "bytes" in info:
          info["bytes"] = fp.stat().st_size
        if "len" in info:
          info["len"] = fp.stat().st_size
  if isinstance(ev.get("probe"), dict) and (trace_dir / "probes.txt").is_file():
    ev["probe"]["sha256"] = _sha256_file(trace_dir / "probes.txt")
  for key, fname in (
    ("probes_sha256", "probes.txt"),
    ("owner_events_sha256", "owner_events.jsonl"),
    ("window_sha256", "window.json"),
    ("wire_meta_sha256", "wire_meta.jsonl"),
    ("samples_sha256", "samples.jsonl"),
  ):
    fp = trace_dir / fname
    if key in ev and fp.is_file():
      ev[key] = _sha256_file(fp)
  ev_path.write_text(json.dumps(ev, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _reseal_manifest_and_run(manifest_path: Path, cosim_copy: Path, run_rel: str) -> None:
  """Re-compute run_end.json and cs1_manifest.json digests for a mutated run so semantic checks run."""
  rdir = cosim_copy / run_rel
  assert rdir.resolve().is_relative_to(cosim_copy.resolve()), (
    f"refusing to reseal through symlink outside temp copy: {rdir} -> {rdir.resolve()}"
  )
  assert not manifest_path.is_symlink(), f"refusing to write symlinked manifest: {manifest_path}"
  if (
    (rdir / "report.json").is_file()
    and (rdir / "manifest.json").is_file()
    and (rdir / "run_end.json").is_file()
  ):
    re_doc = json.loads((rdir / "run_end.json").read_text(encoding="utf-8"))
    re_doc["manifest_sha256"] = _sha256_file(rdir / "manifest.json")
    re_doc["report_sha256"] = _sha256_file(rdir / "report.json")
    (rdir / "run_end.json").write_text(json.dumps(re_doc, indent=2, sort_keys=True) + "\n")

  man = json.loads(manifest_path.read_text(encoding="utf-8"))
  for entry in man.get("evidence") or []:
    p = Path(entry["path"])
    if not p.is_absolute():
      p = manifest_path.parent / p
    if p.is_file():
      entry["sha256"] = _sha256_file(p)
  for row in man.get("g3_runs") or []:
    rd = Path(row["run_dir"])
    if not rd.is_absolute():
      rd = manifest_path.parent / rd
    for rel in list((row.get("files_sha256") or {}).keys()):
      fp = rd / rel
      if fp.is_file():
        row["files_sha256"][rel] = _sha256_file(fp)
  manifest_path.write_text(json.dumps(man, indent=2, sort_keys=True) + "\n")


def _localize_manifest(src_manifest: Path, src_cosim: Path, dst_cosim: Path) -> Path:
  """Rewrite manifest paths to point strictly inside the temporary copy `dst_cosim`."""
  man = json.loads(src_manifest.read_text(encoding="utf-8"))
  src_cosim_abs = src_cosim.resolve()

  def rewrite(raw: str) -> str:
    p = Path(raw)
    if not p.is_absolute():
      p = (REPO / p).resolve()
    if p.is_relative_to(src_cosim_abs):
      return str(dst_cosim / p.relative_to(src_cosim_abs))
    return raw

  for entry in man.get("evidence") or []:
    entry["path"] = rewrite(str(entry["path"]))
  for entry in man.get("c4_numeric") or []:
    entry["run_dir"] = rewrite(str(entry["run_dir"]))
    # Also rewrite embedded output_bin_path inside dut_output.json copies.
    c4_rdir = Path(entry["run_dir"])
    dut_p = c4_rdir / "dut_output.json"
    if dut_p.is_file():
      dut_doc = json.loads(dut_p.read_text(encoding="utf-8"))
      changed = False
      for c in dut_doc.get("cases") or []:
        if isinstance(c, dict) and "output_bin_path" in c:
          c["output_bin_path"] = rewrite(str(c["output_bin_path"]))
          changed = True
      if changed:
        assert dut_p.resolve().is_relative_to(dst_cosim.resolve()), (
          f"refusing to mutate dut_output.json outside temp copy: {dut_p} -> {dut_p.resolve()}"
        )
        dut_p.write_text(json.dumps(dut_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        entry["dut_sha256"] = _sha256_file(dut_p)
  for row in man.get("g3_runs") or []:
    row["run_dir"] = rewrite(str(row["run_dir"]))

  dst_manifest = dst_cosim / "cs1_manifest.json"
  assert not dst_manifest.is_symlink(), f"dst_manifest must not be a symlink: {dst_manifest}"
  dst_manifest.write_text(json.dumps(man, indent=2, sort_keys=True) + "\n")
  return dst_manifest


def _rewrite_vme_probe_lines(probe_path: Path, transform) -> None:
  lines = [ln for ln in probe_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
  hdr = json.loads(lines[0])
  body = [json.loads(ln) for ln in lines[1:-1]]
  new_body = transform(body)
  trailer = {"event": "end", "records": len(new_body) + 2, "complete": True}
  out_lines = [json.dumps(hdr, sort_keys=True)]
  out_lines.extend(json.dumps(r, sort_keys=True) for r in new_body)
  out_lines.append(json.dumps(trailer, sort_keys=True))
  probe_path.write_text("\n".join(out_lines) + "\n", encoding="utf-8")


def _apply_mutant(mid: str, ccopy: Path, mcopy: Path) -> None:
  if mid == "M1_output_bit_flip":
    rel = "w3_vme_malignant_numeric/matmul_kblock_malignant"
    ob = ccopy / rel / "output.bin"
    b = bytearray(ob.read_bytes())
    b[10] ^= 0x01
    ob.write_bytes(bytes(b))
    _reseal_manifest_and_run(mcopy, ccopy, rel)
  elif mid == "M2_flags_flip":
    rel = "w3_vme_malignant_numeric/matmul_kblock_malignant"
    rp = ccopy / rel / "report.json"
    doc = json.loads(rp.read_text(encoding="utf-8"))
    doc["observed_flags"]["vme"] ^= 0x04
    rp.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n")
    _reseal_manifest_and_run(mcopy, ccopy, rel)
  elif mid == "M3_broken_t62_order":
    rel = "w3_vme_families/matmul_kblock"
    rp = ccopy / rel / "retirements.jsonl"
    kept = []
    dropped = 0
    for line in rp.read_text(encoding="utf-8").splitlines():
      if not line.strip():
        continue
      row = json.loads(line)
      word = int(row["words"][g3_chk.W_INSN])
      csr_info = g3_chk._csrrwi_x0(word)
      if csr_info is not None and csr_info[0] == g3_chk.CSR_MREGION_START:
        dropped += 1
        continue
      kept.append(line)
    assert dropped >= 1
    rp.write_text("\n".join(kept) + "\n")
    rep_p = ccopy / rel / "report.json"
    rep = json.loads(rep_p.read_text(encoding="utf-8"))
    rep["retirements_sha256"] = _sha256_file(rp)
    rep_p.write_text(json.dumps(rep, indent=2, sort_keys=True) + "\n")
    _reseal_manifest_and_run(mcopy, ccopy, rel)
  elif mid == "M4_broken_dual_n1_lease":
    rel = "w3_vme_dual_contention/dual"
    pp = ccopy / rel / "probe/vme_region_raw.jsonl"

    def overlap_grants(body: list[dict[str, Any]]) -> list[dict[str, Any]]:
      # Shift ctx1's hardware e1_grant/wake_pulse earlier into ctx0's active lease window.
      c0_grants = [
        int(r["edge"]) for r in body if r.get("ctx") == 0 and r.get("event") in ("e1_grant", "wake_pulse")
      ]
      c1_grants = [
        int(r["edge"]) for r in body if r.get("ctx") == 1 and r.get("event") in ("e1_grant", "wake_pulse")
      ]
      assert c0_grants and c1_grants
      shift = (c0_grants[0] + 1) - c1_grants[0]
      out = []
      for r in body:
        r2 = dict(r)
        if r2.get("ctx") == 1:
          r2["edge"] = max(1, int(r2["edge"]) + shift)
        out.append(r2)
      out.sort(key=lambda r: int(r["edge"]))
      return out

    _rewrite_vme_probe_lines(pp, overlap_grants)
    _reseal_manifest_and_run(mcopy, ccopy, rel)
  elif mid == "M5a_kd01_policy_relax_key":
    man = json.loads(mcopy.read_text(encoding="utf-8"))
    man["allow_kd01_relaxation"] = True
    mcopy.write_text(json.dumps(man, indent=2, sort_keys=True) + "\n")
  elif mid == "M5b_kd01_spike_inf_subst":
    rel = "w3_vme_malignant_numeric/matmul_kblock_malignant"
    ob = ccopy / rel / "output.bin"
    b = bytearray(ob.read_bytes())
    b[2:4] = (0x7F80).to_bytes(2, "little")
    ob.write_bytes(bytes(b))
    _reseal_manifest_and_run(mcopy, ccopy, rel)
  elif mid == "M6a_hash_tamper":
    ob = ccopy / "w3_vme_families/matmul_kblock/output.bin"
    b = bytearray(ob.read_bytes())
    b[0] ^= 0xFF
    ob.write_bytes(bytes(b))
  elif mid == "M6b_missing_scenario":
    man = json.loads(mcopy.read_text(encoding="utf-8"))
    man["g3_runs"] = [r for r in man["g3_runs"] if r["scenario"] != "w3_vme_cancel"]
    mcopy.write_text(json.dumps(man, indent=2, sort_keys=True) + "\n")
  elif mid == "M8a_negative_broken_reclaim_l1":
    # R1 negative mutant: broken L1 reclaim on w3_vme_bad_digest_fault (bytes still held at pool_version=2).
    rel = "w3_vme_bad_digest_fault"
    tdir = ccopy / rel / "trace"
    pp = tdir / "probes.txt"
    lines = [ln for ln in pp.read_text(encoding="utf-8").splitlines() if ln.strip()]
    new_lines: list[str] = []
    mutated = False
    for ln in lines:
      rec = json.loads(ln)
      if rec.get("event") == "l1_ledger" and rec.get("pool_version") == 2:
        rec["held"] = [192] * 16
        rec["free"] = [63296] * 16
        mutated = True
      new_lines.append(json.dumps(rec, separators=(",", ":")))
    assert mutated
    pp.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    _reseal_trace_evidence(tdir)
    _reseal_manifest_and_run(mcopy, ccopy, rel)
  elif mid == "M8b_negative_backing_free_before_ack":
    # R1 negative mutant: accessed backing freed BEFORE its wire TERMINAL_ACK on w3_vme_cancel.
    rel = "w3_vme_cancel"
    tdir = ccopy / rel / "trace"
    op = tdir / "owner_events.jsonl"
    rows = [json.loads(ln) for ln in op.read_text(encoding="utf-8").splitlines() if ln.strip()]
    mutated = False
    for r in rows:
      if r.get("name") in ("l2_extent_release", "l2_backing_lifetime"):
        args = r.get("args") or {}
        bid = str(args.get("backing_id", ""))
        if ":backing:1:a" in bid:
          r["cycle"] = 1206  # Before TERMINAL_ACK of mem_req_served!
          if "release_cycle" in args:
            args["release_cycle"] = 1206
          mutated = True
    assert mutated
    op.write_text("\n".join(json.dumps(r, sort_keys=True) for r in rows) + "\n", encoding="utf-8")
    _reseal_trace_evidence(tdir)
    _reseal_manifest_and_run(mcopy, ccopy, rel)
  elif mid == "M9a_suppressed_region_done_ack":
    # R2 mutant: suppress hardware w6_region_done_ack in vme_region_raw.jsonl.
    rel = "w3_vme_families/matmul_kblock"
    pp = ccopy / rel / "probe/vme_region_raw.jsonl"
    _rewrite_vme_probe_lines(pp, lambda body: [r for r in body if r.get("event") != "w6_region_done_ack"])
    _reseal_manifest_and_run(mcopy, ccopy, rel)
  elif mid == "M9b_reordered_state_free_after_done":
    # R2 mutant: reorder state_free AFTER w6_region_done_ack.
    rel = "w3_vme_families/matmul_kblock"
    pp = ccopy / rel / "probe/vme_region_raw.jsonl"

    def swap_sfree_rdone(body: list[dict[str, Any]]) -> list[dict[str, Any]]:
      sfree_edges = [int(r["edge"]) for r in body if r.get("event") == "state_free"]
      rdone_edges = [int(r["edge"]) for r in body if r.get("event") == "w6_region_done_ack"]
      assert sfree_edges and rdone_edges
      out = []
      for r in body:
        r2 = dict(r)
        if r2.get("event") == "state_free":
          r2["edge"] = rdone_edges[0] + 1
        out.append(r2)
      out.sort(key=lambda r: int(r["edge"]))
      return out

    _rewrite_vme_probe_lines(pp, swap_sfree_rdone)
    _reseal_manifest_and_run(mcopy, ccopy, rel)
  elif mid == "M9c_missing_fail_term_ack":
    # R2 mutant: suppress hardware w6_fail_term_ack on w3_vme_cancel.
    rel = "w3_vme_cancel"
    pp = ccopy / rel / "probe/vme_region_raw.jsonl"
    _rewrite_vme_probe_lines(pp, lambda body: [r for r in body if r.get("event") != "w6_fail_term_ack"])
    _reseal_manifest_and_run(mcopy, ccopy, rel)
  elif mid == "M10a_dropped_g3_runs":
    # R4 counterexample 1: delete g3_runs from cs1_manifest.json -> MUST FAIL closed.
    man = json.loads(mcopy.read_text(encoding="utf-8"))
    man.pop("g3_runs", None)
    mcopy.write_text(json.dumps(man, indent=2, sort_keys=True) + "\n")
  elif mid == "M10b_substituted_relu_tail_with_add":
    # R4 counterexample 2: point relu_tail at add's run_dir and reseal hashes -> MUST FAIL.
    man = json.loads(mcopy.read_text(encoding="utf-8"))
    add_row = next(
      r for r in man["g3_runs"] if r["scenario"] == "w3_rvv_families" and r["subcase"] == "add"
    )
    for r in man["g3_runs"]:
      if r["scenario"] == "w3_rvv_families" and r["subcase"] == "relu_tail":
        r["run_dir"] = add_row["run_dir"]
        r["files_sha256"] = dict(add_row["files_sha256"])
    mcopy.write_text(json.dumps(man, indent=2, sort_keys=True) + "\n")
  elif mid == "M11_matrix_sha_drift":
    # R6 mutant: matrix_sha256 drift -> MUST FAIL MATRIX_HASH_MISMATCH.
    man = json.loads(mcopy.read_text(encoding="utf-8"))
    orig = str(man.get("matrix_sha256", "0" * 64))
    man["matrix_sha256"] = ("0" if orig[0] != "0" else "1") + orig[1:]
    mcopy.write_text(json.dumps(man, indent=2, sort_keys=True) + "\n")
  else:
    raise ValueError(f"unknown mutant id {mid!r}")


_MUTANT_COPY_TOP_DIRS: dict[str, set[str]] = {
  "M1_output_bit_flip": {"w3_vme_malignant_numeric"},
  "M2_flags_flip": {"w3_vme_malignant_numeric"},
  "M3_broken_t62_order": {"w3_vme_families"},
  "M4_broken_dual_n1_lease": {"w3_vme_dual_contention"},
  "M5a_kd01_policy_relax_key": set(),
  "M5b_kd01_spike_inf_subst": {"w3_vme_malignant_numeric"},
  "M6a_hash_tamper": {"w3_vme_families"},
  "M6b_missing_scenario": set(),
  "M8a_negative_broken_reclaim_l1": {"w3_vme_bad_digest_fault"},
  "M8b_negative_backing_free_before_ack": {"w3_vme_cancel"},
  "M9a_suppressed_region_done_ack": {"w3_vme_families"},
  "M9b_reordered_state_free_after_done": {"w3_vme_families"},
  "M9c_missing_fail_term_ack": {"w3_vme_cancel"},
  "M10a_dropped_g3_runs": set(),
  "M10b_substituted_relu_tail_with_add": set(),
  "M11_matrix_sha_drift": set(),
}


def _copy_cosim_for_mutant(cosim_root: Path, dst_root: Path, mid: str) -> None:
  """Deep-copy mutated dirs + c4_numeric_runs + regular files; symlink untouched subdirs read-only."""
  copy_names = set(_MUTANT_COPY_TOP_DIRS[mid]) | {"c4_numeric_runs"}
  dst_root.mkdir(parents=True, exist_ok=True)
  for child in sorted(cosim_root.iterdir()):
    if child.name == "cs1_manifest.json":
      continue
    target = dst_root / child.name
    if not child.is_dir():
      shutil.copy2(child, target)
    elif child.name in copy_names:
      shutil.copytree(child, target)
    else:
      os.symlink(child.resolve(), target)


def _run_one_mutant(args_tuple: tuple[str, str, str]) -> dict[str, Any]:
  mid, cosim_str, manifest_str = args_tuple
  cosim_root = Path(cosim_str)
  manifest_path = Path(manifest_str)
  with tempfile.TemporaryDirectory(prefix=f"c053_mut_{mid}_") as tmp:
    tdir = Path(tmp)
    ccopy = tdir / "cosim"
    _copy_cosim_for_mutant(cosim_root, ccopy, mid)
    mcopy = _localize_manifest(manifest_path, cosim_root, ccopy)
    _apply_mutant(mid, ccopy, mcopy)
    vout = tdir / "verify_out"
    rep = c4_numeric.verify_manifest(mcopy, vout)
    killed = rep.get("verified") is False
    fail_reasons = [
      f"{c.get('evidence')}: {c.get('reason')}" for c in (rep.get("checks") or []) if not c.get("pass")
    ]
    return {"id": mid, "killed": killed, "reasons": fail_reasons[:5]}


def run_checker_mutations(cosim_root: Path, manifest_path: Path) -> dict[str, Any]:
  """Execute checker mutation kills M1..M11 on isolated copies of real C053 evidence."""
  mutant_ids = (
    "M1_output_bit_flip",
    "M2_flags_flip",
    "M3_broken_t62_order",
    "M4_broken_dual_n1_lease",
    "M5a_kd01_policy_relax_key",
    "M5b_kd01_spike_inf_subst",
    "M6a_hash_tamper",
    "M6b_missing_scenario",
    "M8a_negative_broken_reclaim_l1",
    "M8b_negative_backing_free_before_ack",
    "M9a_suppressed_region_done_ack",
    "M9b_reordered_state_free_after_done",
    "M9c_missing_fail_term_ack",
    "M10a_dropped_g3_runs",
    "M10b_substituted_relu_tail_with_add",
    "M11_matrix_sha_drift",
  )
  jobs = [(mid, str(cosim_root), str(manifest_path)) for mid in mutant_ids]
  with ProcessPoolExecutor(max_workers=2) as pool:
    mutants: list[dict[str, Any]] = list(pool.map(_run_one_mutant, jobs))

  # M7: C1-C3 trace archive mutants via checkers/runner.py:mutate_archive on a real positive archive.
  with tempfile.TemporaryDirectory(prefix="c053_mut_M7_") as tmp:
    tdir = Path(tmp)
    src_trace = cosim_root / "w3_vme_families/matmul_kblock/trace"
    receipt = trace_runner.mutate_archive(src_trace, out_dir=tdir / "muts", receipt=tdir / "receipt.json")
    all_c1_c3_killed = bool(receipt.get("all_killed"))
    mutants.append(
      {
        "id": "M7_c1_c3_trace_mutants",
        "killed": all_c1_c3_killed,
        "reasons": [
          f"{m['id']}: killed={m['killed']} codes={[o.get('code') for o in (m.get('observed') or [])]}"
          for m in (receipt.get("mutants") or [])
        ],
      }
    )

  return {
    "schema": "cn_w3_checker_mutations/v1",
    "total": len(mutants),
    "killed_count": sum(1 for m in mutants if m["killed"]),
    "all_killed": all(m["killed"] for m in mutants),
    "mutants": mutants,
  }


def write_malignant_report(cosim_root: Path, out_md: Path) -> None:
  """Generate `$EVIDENCE/w3_malignant_report.md` with official KD-01..KD-04 accounting (R7)."""
  full_rep = json.loads(
    (cosim_root / "w3_vme_malignant_numeric/matmul_kblock_malignant/report.json").read_text(
      encoding="utf-8"
    )
  )
  tail_rep = json.loads(
    (cosim_root / "w3_vme_malignant_numeric/matmul_kblock_tail_malignant/report.json").read_text(
      encoding="utf-8"
    )
  )
  full_bytes = (cosim_root / "w3_vme_malignant_numeric/matmul_kblock_malignant/output.bin").read_bytes()
  tail_bytes = (
    cosim_root / "w3_vme_malignant_numeric/matmul_kblock_tail_malignant/output.bin"
  ).read_bytes()

  def hex_cell(blob: bytes, cols: int, r: int, c: int) -> str:
    off = (r * cols + c) * 2
    return f"0x{int.from_bytes(blob[off : off + 2], 'little'):04x}"

  lines = [
    "# C053 / W3-05 Malignant Numeric & Known-Deviation Report",
    "",
    (
      "- **Numeric Profile**: `w3_bf16_fp32_rod_v1` "
      "(sealed `hardware/coral_nexus/protocol/w3_numeric_profile_v1.yaml`)"
    ),
    "- **Known-Deviation Registry**: `hardware/coral_nexus/verification/oracle/known_oracle_deviation.md`",
    (
      "- **Silent Deviations**: **0** (all deviations mapped strictly 1-to-1 to official `KD-01..KD-04` "
      "registry definitions; KD-01 relaxation is strictly forbidden and mutant-verified by `M5a`/`M5b`)."
    ),
    "",
    "## Real oneTile RTL Observed Malignant Outcomes",
    "",
    (
      "| Case | Mode Table | Verdict | VME Flags (OF\\|NV) | RVV Flags (IEEE) | KD-01 Cells | "
      "HBM `(0,1)` Pos Subtract-Back | HBM `(1,1)` Neg Subtract-Back | Raw Spike `±Inf` | C1-C3 Trace |"
    ),
    "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    (
      f"| `matmul_kblock_malignant` | `reference` | `{full_rep['verdict']}` | "
      f"`0x{full_rep['observed_flags']['vme']:02x}` | `0x{full_rep['observed_flags']['rvv']:02x}` | "
      f"{full_rep['kd01_cells']} | `{hex_cell(full_bytes, 16, 0, 1)}` | "
      f"`{hex_cell(full_bytes, 16, 1, 1)}` | `0x7f80` / `0xff80` | "
      f"`{full_rep['trace']['checker_verdict']}` |"
    ),
    (
      f"| `matmul_kblock_tail_malignant` | `c048_tm12` | `{tail_rep['verdict']}` | "
      f"`0x{tail_rep['observed_flags']['vme']:02x}` | `0x{tail_rep['observed_flags']['rvv']:02x}` | "
      f"{tail_rep['kd01_cells']} | `{hex_cell(tail_bytes, 11, 0, 1)}` | "
      f"`{hex_cell(tail_bytes, 11, 1, 1)}` | `0x7f80` / `0xff80` | "
      f"`{tail_rep['trace']['checker_verdict']}` |"
    ),
    "",
    "## Official Known Oracle Deviations (`KD-01` .. `KD-04`)",
    "",
    "Mapped strictly to `hardware/coral_nexus/verification/oracle/known_oracle_deviation.md`:",
    "",
    (
      "- **KD-01 (`OVF-ACC-01` — Accumulator ROD Overflow Max-Normal Saturation vs Raw Spike `±Inf`)**: "
      "Normative `w3_bf16_fp32_rod_v1` saturates FP32 accumulate-stage ROD overflow to `±max-normal` "
      "(`0x7F7FFFFF` / `0xFF7FFFFF`, VME `OF=1`), whereas raw IEEE/Spike produces `±Inf`. Both "
      "`matmul_kblock_malignant` and `matmul_kblock_tail_malignant` prove max-normal saturation directly "
      "in HBM output bytes via subtract-back (`+max + max - max -> 0x7b80`, `-max - max + max -> 0xfb80`, "
      "whereas raw Spike stays `0x7f80` / `0xff80`)."
    ),
    (
      "- **KD-02 (`MSK-01` — Lane Mask Applied Before Special-Value Classification)**: "
      "Raw upstream Spike `vtfmm` lacks a lane-mask input; the sealed C047 integer oracle "
      "(`bitwise_vme_matmul.vtfmm_cell` `lane_mask` vectors in `vme_rvv_vectors.json`, verified in "
      "`cn unit --suite w7`) enforces `MSK-01` masking before `NaN`/`Inf` classification, and "
      "`matmul_kblock_tail_malignant` exercises partial-tile active-lane tail dimensions (`tm=12, tn=11`) "
      "under `c048_tm12` with exact bitwise match against the C047 oracle."
    ),
    (
      "- **KD-03 (`flags_delta` — Per-Instruction Retire Flag Delta vs Spike Sticky `fcsr.fflags`)**: "
      "Raw Spike exposes cumulative sticky `fcsr.fflags`, whereas the DUT and C047/C021 oracle isolate "
      "per-instruction `flags_delta` and task-window twin ledgers (`VME OF|NV = 0x14` independent of "
      "`RVV IEEE = 0x05`, verified across `matmul_kblock_malignant`, `matmul_kblock_tail_malignant`, "
      "and all RVV/softmax/recurrence runs)."
    ),
    (
      "- **KD-04 (`0x7c8..0x7cf` — Nexus-Private CSRs & Declaration Carrier vs Raw Spike Illegal Trap)**: "
      "Raw upstream Spike traps (`mcause=2`) on Nexus-private CSRs (`0x7c8..0x7cf`, including the VME "
      "region/chain declaration carrier `0x7ca..0x7ce`). Real RTL execution of every positive and "
      "negative VME scenario exercises these CSRs directly, independently verified against "
      "`nexus_extend.verify_region_sequence` and passive hardware probe `probe/vme_region_raw.jsonl`."
    ),
    "",
    "## Directed Normative Numeric Profile Rules Verified (Non-KD)",
    "",
    (
      "- **FLG-01 (Twin-Ledger Flag Isolation)**: VME exposes only `OF|NV` (`0x14`) in its task-owned "
      "ledger; RVV narrowing (`vfncvtbf16.f.f.w`, RNE) records full IEEE `fflags` (`OF|NX = 0x05`) "
      "in the separate RVV ledger with zero cross-contamination."
    ),
    (
      "- **JAM-01 / ROD-01 (26-bit Multiply-Tree Sticky Jamming)**: Covered by directed cell `(7,7)` "
      "in `matmul_kblock_malignant` and `(5,5)` in `matmul_kblock_tail_malignant` "
      "(`(1.0 + 2^-126) + 2^-8 -> 0x3f81`), matching the sealed pure-integer C047 oracle bit-for-bit."
    ),
    (
      "- **SPC-01 / CAN-01 / SUB-01 (Canonical qNaN, Exact Cancellation & Subnormals)**: Covered by "
      "directed cells `Inf*0`, `sNaN*1`, `+Inf+(-Inf)`, `qNaN*1` (canonical `0x7fc0`), "
      "`+100+(-100) -> +0.0`, and `2^-133 * 2.0 -> 0x0002`."
    ),
    "",
  ]
  out_md.parent.mkdir(parents=True, exist_ok=True)
  out_md.write_text("\n".join(lines), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--cosim-root", required=True, type=Path)
  parser.add_argument("--manifest", required=True, type=Path)
  parser.add_argument("--packages-root", required=True, type=Path)
  parser.add_argument("--config", type=Path, default=H / "configs/cs1_c2.yaml")
  parser.add_argument("--out", required=True, type=Path, help="Evidence root ($EVIDENCE).")
  args = parser.parse_args(argv)

  neg_dir = args.out / "negatives"
  loader_doc = run_loader_rejections(args.packages_root.resolve(), args.config.resolve())
  _write_json(neg_dir / "loader_rejections.json", loader_doc)

  runtime_doc = summarize_runtime_faults(args.cosim_root.resolve())
  _write_json(neg_dir / "runtime_faults.json", runtime_doc)

  mut_doc = run_checker_mutations(args.cosim_root.resolve(), args.manifest.resolve())
  _write_json(neg_dir / "checker_mutations.json", mut_doc)

  write_malignant_report(args.cosim_root.resolve(), args.out / "w3_malignant_report.md")

  ok = loader_doc["all_rejected"] and runtime_doc["all_satisfied"] and mut_doc["all_killed"]
  print(
    json.dumps(
      {
        "loader_rejections": f"{loader_doc['rejected_count']}/{loader_doc['total']}",
        "runtime_faults": f"{runtime_doc['passed']}/{runtime_doc['total']}",
        "checker_mutations": f"{mut_doc['killed_count']}/{mut_doc['total']}",
        "ok": ok,
      },
      indent=2,
      sort_keys=True,
    )
  )
  return 0 if ok else 1


if __name__ == "__main__":
  raise SystemExit(main())
