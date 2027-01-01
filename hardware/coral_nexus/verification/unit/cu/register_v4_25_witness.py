"""Controlled external V4-25 witness registration draft generator (R07/R08/AT-04).

Generates a strict, non-self-signed `cn_cu_v4_run_witness/v1` draft (`registration_mode:
strict_v4_25_r07_r08`, `registration_status: PENDING_INDEPENDENT_APPROVAL`, `self_signed: false`)
with COMPLETE pre-capture real-slot `program` + `input_sha256` pins for all 11 general/repair/AT-03
rows (24 subcases), all 4 `triple_lmd` rows (N=1..4), and all AT-04 refusal/control inputs.

Hard separation & anti-circularity guarantees:
- NEVER reads verified raw capture streams (`runs/`, `normal/`, `passive/`, `edges.jsonl`,
  `probe/*.jsonl`, `case_index.json`, `report.json`, `receipt.json`, `oracle_report.json`,
  `run_end.json`).
- NEVER computes oracle outputs or writes forbidden verdict/oracle keys.
- NEVER creates the target `<E>` formal attempt directory (`--attempt-root` is checked for R1
  witness independence only).
- NEVER self-signs or self-approves: `cu_v4_examples_verifier.load_and_verify_witness` rejects the
  draft until an independent reviewer inspects it, sets `approved_by` and
  `registration_status: APPROVED`, records its external SHA-256, and passes both to
  `run_n4_examples.py prepare` / `verify`.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import yaml

REPO = Path(__file__).resolve().parents[5]
if str(REPO) not in sys.path:
  sys.path.insert(0, str(REPO))

from hardware.coral_nexus.verification.checkers.cu_v4_examples_verifier import (  # noqa: E402
  WITNESS_SCHEMA,
  VerifierError,
  _assert_witness_outside_root,
  _check_no_forbidden_keys,
  validate_g1_gate_report,
)
from hardware.coral_nexus.verification.checkers.cu_v4_r07_r08_check import (  # noqa: E402
  AMENDMENTS_RELPATH,
  FULL_SCOPE,
  REQUIRED_AT04_LIVE_RTL_INPUTS,
  REQUIRED_AT04_POLICY_ARTIFACTS,
  STRICT_REGISTRATION_MODE,
  R07R08CheckError,
  export_authoritative_arch_oracle_contracts,
  export_authoritative_subcase_contracts,
  export_authoritative_triple_lmd_contracts,
  validate_witness_approval_and_contracts,
)
from hardware.coral_nexus.verification.checkers.cu_v4_row_contracts import (  # noqa: E402
  LEGACY_CS1_CONFIG_RELPATH,
  LEGACY_CS1_MATMUL_SCENARIO_RELPATH,
  LEGACY_CS1_RVV_SCENARIO_RELPATH,
  RowContractError,
  export_authoritative_arch_row_contracts,
  export_authoritative_cancel_contracts,
  export_authoritative_composite_row_refs,
  export_authoritative_legacy_contracts,
  is_nonzero_hex64,
  validate_legacy_dual_slot_package_pin,
)
from hardware.coral_nexus.verification.matrix.cu_v4_functional_matrix import (  # noqa: E402
  all_matrix_rows,
  validate_functional_matrix,
)
from hardware.coral_nexus.verification.oracle.cu_v4_example_inputs import (  # noqa: E402
  FORMAL_EXAMPLES,
  build_example_inputs,
)
from pipeline_validator.config import _StrictHwYamlLoader  # noqa: E402
from pipeline_validator.cosim.cu_abi import canonical_bytes, sha256_hex  # noqa: E402
from pipeline_validator.cosim.cu_capture import file_sha256  # noqa: E402
from pipeline_validator.package import (  # noqa: E402
  PackageError,
  package_hash as compute_package_hash,
  parse_strict,
  verify as verify_package_seal,
  verify_image,
)

PENDING_APPROVAL_SENTINEL = "PENDING_INDEPENDENT_APPROVAL"
_DEFAULT_CFG_REL = "hardware/coral_nexus/configs/cu_c2_n4.yaml"
_DEFAULT_MATRIX_REL = "hardware/coral_nexus/verification/matrix/cu_v4_functional_matrix.yaml"
_DEFAULT_TRACEABILITY_REL = "hardware/coral_nexus/verification/matrix/cu_v4_traceability.yaml"

_BUILD_KEYS_ORDERED: tuple[tuple[str, str, str | None], ...] = (
  ("v4_n4", "cu_c2_n4", "cu_exec_v4_n4_readback.json"),
  ("v4_n3", "cu_c2_n3", "cu_exec_v4_n3_readback.json"),
  ("v4_n2", "cu_c2_n2", "cu_exec_v4_n2_readback.json"),
  ("v4_n1", "cu_c2_n1", "cu_exec_v4_n1_readback.json"),
  ("r5_n2", "cu_c2_n2", "cu_exec_r5_n2_readback.json"),
  ("r5_n1", "cu_c2_n1", "cu_exec_r5_n1_readback.json"),
  ("cs1_c2", "cs1_c2", None),
  ("cs1_c2_vme", "cs1_c2", None),
)

_FORBIDDEN_CAPTURE_PARTS = frozenset({"normal", "passive", "runs", "probe"})
_FORBIDDEN_CAPTURE_FILES = frozenset(
  {
    "edges.jsonl",
    "window.json",
    "services.json",
    "boundary.json",
    "report.json",
    "receipt.json",
    "oracle_report.json",
    "run_end.json",
    "case_index.json",
  }
)


def _sha256_bytes(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


def _is_hex64(val: Any) -> bool:
  return isinstance(val, str) and len(val) == 64 and all(c in "0123456789abcdef" for c in val)


def _assert_no_capture_stream_path(path: Path, label: str) -> None:
  """Refuse any path pointing into captured raw streams or verifier outputs."""
  if path.is_symlink():
    raise VerifierError("input_error", f"{label}: symlink forbidden ({path})")
  parts = set(path.parts)
  bad_parts = parts & _FORBIDDEN_CAPTURE_PARTS
  if bad_parts:
    raise VerifierError(
      "input_error", f"{label}: refuses capture/raw-stream path component(s) {sorted(bad_parts)} in {path}"
    )
  if path.name in _FORBIDDEN_CAPTURE_FILES:
    raise VerifierError("input_error", f"{label}: refuses capture/report artifact {path.name!r}")
  if path.is_dir():
    for bad in _FORBIDDEN_CAPTURE_FILES | _FORBIDDEN_CAPTURE_PARTS:
      if (path / bad).exists():
        raise VerifierError(
          "input_error",
          f"{label}: pre-capture directory {path} contains forbidden capture artifact {bad!r}",
        )


def _read_json_regular(path: Path, label: str) -> dict[str, Any]:
  _assert_no_capture_stream_path(path, label)
  if not path.is_file():
    raise VerifierError("input_error", f"{label}: missing required file {path}")
  obj = parse_strict(path.read_text(encoding="utf-8"))
  if not isinstance(obj, dict):
    raise VerifierError("input_error", f"{label}: expected JSON object in {path}")
  return obj


def _load_builds_from_dir(
  builds_dir: Path, *, fallback_primary: Path | None = None
) -> tuple[str, dict[str, dict[str, Any]]]:
  """Read and authenticate all 8 synchronized pre-capture builds from `builds_dir`."""
  _assert_no_capture_stream_path(builds_dir, "builds_sync_dir")
  if not builds_dir.is_dir():
    raise VerifierError("input_error", f"missing builds_sync_dir: {builds_dir}")
  mat_sha: str | None = None
  builds: dict[str, dict[str, Any]] = {}
  for bkey, target_name, rb_name in _BUILD_KEYS_ORDERED:
    bdir = builds_dir / bkey
    if bkey == "v4_n4" and not bdir.is_dir() and fallback_primary is not None:
      bdir = fallback_primary
    if not bdir.is_dir():
      raise VerifierError("input_error", f"missing pre-capture build directory {bdir}")
    lib_p = bdir / "libcn_cosim.so"
    meta_p = bdir / "build_meta.json"
    mat_p = bdir / "work/materialize_manifest.json"
    prov_p = bdir / "provider_readback.json"
    for fp, nm in (
      (lib_p, f"{bkey}/libcn_cosim.so"),
      (meta_p, f"{bkey}/build_meta.json"),
      (mat_p, f"{bkey}/work/materialize_manifest.json"),
      (prov_p, f"{bkey}/provider_readback.json"),
    ):
      _assert_no_capture_stream_path(fp, nm)
      if not fp.is_file():
        raise VerifierError("input_error", f"missing pre-capture build artifact: {fp}")
    meta = _read_json_regular(meta_p, f"{bkey}/build_meta.json")
    prov = _read_json_regular(prov_p, f"{bkey}/provider_readback.json")
    if prov.get("dlopen") != "ok":
      raise VerifierError("input_error", f"{bkey}: provider_readback.json dlopen != ok")
    if meta.get("target") != target_name:
      raise VerifierError(
        "input_error", f"{bkey}: build_meta target {meta.get('target')!r} != {target_name!r}"
      )
    lib_sha = file_sha256(lib_p)
    this_mat = file_sha256(mat_p)
    if meta.get("library_sha256") != lib_sha or meta.get("materialize_manifest_sha256") != this_mat:
      raise VerifierError("input_error", f"{bkey}: build_meta.json internal digest mismatch")
    if mat_sha is None:
      mat_sha = this_mat
    elif this_mat != mat_sha:
      raise VerifierError(
        "input_error", f"{bkey}: materialize_manifest.json sha256 {this_mat} != shared {mat_sha}"
      )
    entry: dict[str, Any] = {
      "target": target_name,
      "library_sha256": lib_sha,
      "receipt_sha256": file_sha256(meta_p),
    }
    if rb_name is not None:
      rb_p = bdir / rb_name
      _assert_no_capture_stream_path(rb_p, f"{bkey}/{rb_name}")
      if not rb_p.is_file():
        raise VerifierError("input_error", f"missing build readback {rb_p}")
      entry["cu_readback_file"] = rb_name
      entry["cu_readback_sha256"] = file_sha256(rb_p)
      if meta.get("cu_source_sha256") is not None:
        entry["cu_source_sha256"] = str(meta["cu_source_sha256"])
    builds[bkey] = entry
  assert mat_sha is not None
  return mat_sha, builds


def _load_sources_report_sha(src_report_path: Path) -> str:
  src_obj = _read_json_regular(src_report_path, "sources_report.json")
  if src_obj.get("schema") != "cn_sources_report/v1" or src_obj.get("pass") is not True:
    raise VerifierError("input_error", f"sources_report.json did not pass: {src_report_path}")
  return file_sha256(src_report_path)


def _load_precapture_sources_and_builds(
  precapture_root: Path,
) -> tuple[dict[str, str], dict[str, dict[str, Any]]]:
  """Read ONLY pre-capture `sources/sources_report.json` and `builds_sync/*` (or `build/`)."""
  src_sha = _load_sources_report_sha(precapture_root / "sources/sources_report.json")
  mat_sha, builds = _load_builds_from_dir(
    precapture_root / "builds_sync", fallback_primary=precapture_root / "build"
  )
  return {"sources_report_sha256": src_sha, "materialize_manifest_sha256": mat_sha}, builds


def _load_precapture_example_packages(packages_root: Path) -> dict[str, dict[str, Any]]:
  """Read ONLY pre-capture dual-slot packages for the 5 formal examples."""
  _assert_no_capture_stream_path(packages_root, "packages_dir")
  pkgs: dict[str, dict[str, Any]] = {}
  for ex_name in FORMAL_EXAMPLES:
    pdir = packages_root / ex_name
    _assert_no_capture_stream_path(pdir, f"packages/{ex_name}")
    rel_p = pdir / "release.yaml"
    frz_p = pdir / "slot_freeze.json"
    for fp in (rel_p, frz_p):
      if not fp.is_file():
        raise VerifierError("input_error", f"missing package artifact {fp}")
    slots_out: dict[str, dict[str, str]] = {}
    for slot in ("A", "B"):
      elf_p = pdir / slot / "image.elf"
      pkg_p = pdir / slot / "package.json"
      if not elf_p.is_file() or not pkg_p.is_file():
        raise VerifierError("input_error", f"missing slot {slot} package artifact under {pdir}")
      pkg_obj = _read_json_regular(pkg_p, f"packages/{ex_name}/{slot}/package.json")
      try:
        verify_package_seal(pkg_obj)
        calc_hash = compute_package_hash(pkg_obj)
        verify_image(pkg_obj, elf_p.read_bytes())
      except PackageError as exc:
        raise VerifierError("input_error", f"packages/{ex_name}/{slot}: seal/ELF failed: {exc}") from exc
      if str(pkg_obj.get("package_hash", "")) != calc_hash:
        raise VerifierError("input_error", f"packages/{ex_name}/{slot}: package_hash != recomputed seal")
      (kernel,) = pkg_obj["binding_manifest"]["kernels"]
      if kernel["setup_policy"]["schema"] != "cn_cu_setup_policy/v4":
        raise VerifierError("input_error", f"packages/{ex_name}/{slot}: non-v4 setup_policy")
      slots_out[slot] = {"elf_sha256": file_sha256(elf_p), "package_hash": calc_hash}
    pkgs[ex_name] = {
      "release_yaml_sha256": file_sha256(rel_p),
      "slot_freeze_sha256": file_sha256(frz_p),
      "slots": slots_out,
    }
  return pkgs


def _extract_cu_seal_from_g1_report(g1_cu_report_path: Path) -> str:
  doc = _read_json_regular(g1_cu_report_path, "g1_cu_report")
  res = validate_g1_gate_report(doc, want_scope="cu", label="register_v4_25_witness G1 --scope cu")
  detail = str(res["cu_seal_detail"] or "")
  for token in detail.replace("=", " ").replace(",", " ").split():
    if _is_hex64(token):
      return token
  raise VerifierError("input_error", f"could not extract 64-hex cu.seal digest from {detail!r}")


def _verify_complete_release_ab_seals(rdir: Path, *, label: str) -> dict[str, dict[str, str]]:
  """Verify BOTH A and B slots of a complete pre-capture release directory pass seals & ELF checks."""
  _assert_no_capture_stream_path(rdir, label)
  out: dict[str, dict[str, str]] = {}
  for s in ("A", "B"):
    rel_p = rdir / "release.yaml"
    frz_p = rdir / "slot_freeze.json"
    elf_p = rdir / s / "image.elf"
    pkg_p = rdir / s / "package.json"
    for fp in (rel_p, frz_p, elf_p, pkg_p):
      _assert_no_capture_stream_path(fp, f"{label}.{s}.{fp.name}")
      if not fp.is_file():
        raise VerifierError("input_error", f"{label} slot {s}: missing pre-capture artifact {fp}")
    pkg_obj = _read_json_regular(pkg_p, f"{label}/{s}/package.json")
    try:
      verify_package_seal(pkg_obj)
      calc_hash = compute_package_hash(pkg_obj)
      verify_image(pkg_obj, elf_p.read_bytes())
    except PackageError as exc:
      raise VerifierError(
        "input_error", f"{label} slot {s}: package/ELF verification failed: {exc}"
      ) from exc
    if str(pkg_obj.get("package_hash", "")) != calc_hash:
      raise VerifierError("input_error", f"{label} slot {s}: package_hash != recomputed seal")
    (kernel,) = pkg_obj["binding_manifest"]["kernels"]
    pol = kernel["setup_policy"]
    if pol.get("schema") != "cn_cu_setup_policy/v4":
      raise VerifierError("input_error", f"{label} slot {s}: non-v4 setup_policy")
    out[s] = {
      "release_yaml_sha256": file_sha256(rel_p),
      "slot_freeze_sha256": file_sha256(frz_p),
      "elf_sha256": file_sha256(elf_p),
      "package_hash": calc_hash,
      "policy_sha256": sha256_hex(canonical_bytes(pol)),
    }
  if out["A"]["elf_sha256"] == out["B"]["elf_sha256"]:
    raise VerifierError("input_error", f"{label}: complete release slots A and B must have distinct ELFs")
  if out["A"]["package_hash"] == out["B"]["package_hash"]:
    raise VerifierError(
      "input_error", f"{label}: complete release slots A and B must have distinct package_hash"
    )
  return out


def _resolve_release_spec(raw_rel: Any, map_dir: Path, *, label: str) -> Path | dict[str, Path]:
  if isinstance(raw_rel, Mapping):
    rel_map = {str(sk): _resolve_rel_path(map_dir, str(sv)) for sk, sv in raw_rel.items()}
    if set(rel_map.keys()) != {"A", "B"}:
      raise VerifierError(
        "input_error", f"arch_precapture_map {label} composed release_dir must cover ['A', 'B']"
      )
    return rel_map
  return _resolve_rel_path(map_dir, str(raw_rel))


def _pin_v4_dual_slot_program_unrestricted(
  rel_spec: Path | Mapping[str, Path], *, label: str
) -> dict[str, Any]:
  """Verify complete dual-slot A/B V4 seals/ELFs/policies (single or composed) and return pin."""
  if isinstance(rel_spec, Mapping):
    comp_a = _verify_complete_release_ab_seals(rel_spec["A"], label=f"{label}[rel_A]")
    comp_b = _verify_complete_release_ab_seals(rel_spec["B"], label=f"{label}[rel_B]")
    slots_pin = {"A": comp_a["A"], "B": comp_b["B"]}
    if slots_pin["A"]["elf_sha256"] == slots_pin["B"]["elf_sha256"]:
      raise VerifierError("input_error", f"{label}: composed slots A and B must have distinct ELFs")
    if slots_pin["A"]["package_hash"] == slots_pin["B"]["package_hash"]:
      raise VerifierError("input_error", f"{label}: composed slots A and B must have distinct package_hash")
    return {"slots": slots_pin}
  return {"slots": _verify_complete_release_ab_seals(rel_spec, label=label)}


def _pin_inputs_dir(in_dir: Path, names: Sequence[str], *, label: str) -> dict[str, str]:
  _assert_no_capture_stream_path(in_dir, f"{label}.inputs_dir")
  if not in_dir.is_dir():
    raise VerifierError("input_error", f"{label}: missing inputs_dir {in_dir}")
  in_shas: dict[str, str] = {}
  for iname in names:
    fp = in_dir / f"{iname}.bin"
    _assert_no_capture_stream_path(fp, f"{label}.input.{iname}")
    if not fp.is_file():
      raise VerifierError("input_error", f"{label}: missing input {fp}")
    in_shas[iname] = file_sha256(fp)
  return in_shas


def _pin_legacy_dual_slot_package(pkg_dir: Path, *, label: str) -> dict[str, Any]:
  """Verify & pin a legacy `cs1_c2` dual-slot A/B package (no v4 setup_policy)."""
  _assert_no_capture_stream_path(pkg_dir, label)
  rel_p = pkg_dir / "release.yaml"
  frz_p = pkg_dir / "slot_freeze.json"
  for fp in (rel_p, frz_p):
    _assert_no_capture_stream_path(fp, f"{label}.{fp.name}")
    if not fp.is_file():
      raise VerifierError("input_error", f"{label}: missing legacy package artifact {fp}")
  slots_out: dict[str, dict[str, str]] = {}
  for s in ("A", "B"):
    elf_p = pkg_dir / s / "image.elf"
    pkg_p = pkg_dir / s / "package.json"
    for fp in (elf_p, pkg_p):
      _assert_no_capture_stream_path(fp, f"{label}.{s}.{fp.name}")
      if not fp.is_file():
        raise VerifierError("input_error", f"{label} slot {s}: missing legacy artifact {fp}")
    pkg_obj = _read_json_regular(pkg_p, f"{label}/{s}/package.json")
    try:
      verify_package_seal(pkg_obj)
      calc_hash = compute_package_hash(pkg_obj)
      verify_image(pkg_obj, elf_p.read_bytes())
    except PackageError as exc:
      raise VerifierError(
        "input_error", f"{label} slot {s}: legacy package/ELF seal failed: {exc}"
      ) from exc
    if str(pkg_obj.get("package_hash", "")) != calc_hash:
      raise VerifierError("input_error", f"{label} slot {s}: package_hash != recomputed seal")
    slots_out[s] = {"elf_sha256": file_sha256(elf_p), "package_hash": calc_hash}
  pin = {
    "release_yaml_sha256": file_sha256(rel_p),
    "slot_freeze_sha256": file_sha256(frz_p),
    "slots": slots_out,
  }
  try:
    validate_legacy_dual_slot_package_pin(pin, label=label)
  except RowContractError as exc:
    raise VerifierError(exc.verdict, str(exc)) from exc
  return pin


def _extract_legacy_cs1_input_pins(
  repo_root: Path,
) -> tuple[dict[str, dict[str, str]], dict[str, dict[str, str]]]:
  """Read ONLY input block digests from committed legacy CS1 scenario YAMLs (never `expected_blob`)."""
  mm_scen_p = repo_root / LEGACY_CS1_MATMUL_SCENARIO_RELPATH
  mm_scen = yaml.load(mm_scen_p.read_text(encoding="utf-8"), Loader=_StrictHwYamlLoader)
  dual_p = repo_root / str(mm_scen["oracle_scenario"])
  dual_doc = yaml.load(dual_p.read_text(encoding="utf-8"), Loader=_StrictHwYamlLoader)
  base_p = repo_root / str(dual_doc["base_scenario"])
  base_doc = yaml.load(base_p.read_text(encoding="utf-8"), Loader=_StrictHwYamlLoader)
  base_case = next(c for c in base_doc["cases"] if c["name"] == str(dual_doc["case"]))
  mm_ctx0 = {str(b["binding"]): str(b["sha256"]) for b in base_case["input"]["blocks"]}
  mm_ctx1 = {str(b["binding"]): str(b["sha256"]) for b in dual_doc["second_input"]["blocks"]}
  mm_inputs = {"ctx0": mm_ctx0, "ctx1": mm_ctx1}

  rvv_scen_p = repo_root / LEGACY_CS1_RVV_SCENARIO_RELPATH
  rvv_doc = yaml.load(rvv_scen_p.read_text(encoding="utf-8"), Loader=_StrictHwYamlLoader)
  rvv_inputs = {
    str(c["name"]): {str(b["binding"]): str(b["sha256"]) for b in c["input"]["blocks"]}
    for c in rvv_doc["cases"]
  }
  return mm_inputs, rvv_inputs


def _pin_precapture_release(
  rel_spec: Path | Mapping[str, Path],
  *,
  executed_slots: list[str],
  expected_contract: Mapping[str, Any],
  is_triple: bool,
  verify_complete_dual_slot: bool = False,
  label: str,
) -> dict[str, Any]:
  """Inspect pre-capture single or composed release dir(s), verify policy & seals, and pin real slots."""
  if verify_complete_dual_slot:
    if isinstance(rel_spec, Mapping):
      for sk, comp_dir in sorted(rel_spec.items()):
        _verify_complete_release_ab_seals(comp_dir, label=f"{label}[rel_{sk}]")
    else:
      _verify_complete_release_ab_seals(rel_spec, label=label)

  slots_pin: dict[str, dict[str, str]] = {}
  for s in executed_slots:
    rdir = rel_spec[s] if isinstance(rel_spec, Mapping) else rel_spec
    _assert_no_capture_stream_path(rdir, f"{label}.slot_{s}")
    rel_p = rdir / "release.yaml"
    frz_p = rdir / "slot_freeze.json"
    elf_p = rdir / s / "image.elf"
    pkg_p = rdir / s / "package.json"
    for fp in (rel_p, frz_p, elf_p, pkg_p):
      _assert_no_capture_stream_path(fp, f"{label}.{s}.{fp.name}")
      if not fp.is_file():
        raise VerifierError("input_error", f"{label} slot {s}: missing pre-capture artifact {fp}")
    pkg_obj = _read_json_regular(pkg_p, f"{label}/{s}/package.json")
    try:
      verify_package_seal(pkg_obj)
      calc_hash = compute_package_hash(pkg_obj)
      verify_image(pkg_obj, elf_p.read_bytes())
    except PackageError as exc:
      raise VerifierError(
        "input_error", f"{label} slot {s}: package/ELF verification failed: {exc}"
      ) from exc
    if str(pkg_obj.get("package_hash", "")) != calc_hash:
      raise VerifierError("input_error", f"{label} slot {s}: package_hash != recomputed seal")
    (kernel,) = pkg_obj["binding_manifest"]["kernels"]
    pol = kernel["setup_policy"]
    if pol.get("schema") != "cn_cu_setup_policy/v4":
      raise VerifierError("input_error", f"{label} slot {s}: non-v4 setup_policy")

    if is_triple:
      want_sources = list(expected_contract["chain_sources_by_slot"][s])
      want_roles = list(expected_contract["chain_input_roles_by_slot"][s])
      want_banks = list(expected_contract["am_banks_by_slot"][s])
      want_in = dict(expected_contract["binding_byte_lengths_by_slot"][s]["inputs"])
      want_out = dict(expected_contract["binding_byte_lengths_by_slot"][s]["outputs"])
      got_banks = [int(a["bank"]) for a in pol.get("actions") or () if a.get("kind") == "chain"]
      if got_banks != want_banks:
        raise VerifierError(
          "input_error", f"{label} slot {s}: pre-capture policy banks {got_banks} != {want_banks}"
        )
    else:
      want_sources = list(expected_contract["chain_sources"])
      want_roles = list(expected_contract["chain_input_roles"])
      want_in = dict(expected_contract["input_byte_lengths"])
      want_out = dict(expected_contract["output_byte_lengths"])

    pol_in = {b["name"]: int(b["byte_length"]) for b in pol["bindings"] if b["access"] == "r"}
    pol_out = {b["name"]: int(b["byte_length"]) for b in pol["bindings"] if b["access"] == "w"}
    if pol_in != want_in or pol_out != want_out:
      raise VerifierError(
        "input_error",
        f"{label} slot {s}: pre-capture policy bindings (in={pol_in}, out={pol_out}) != "
        f"(in={want_in}, out={want_out})",
      )
    got_sources = [str(c.get("source")) for c in pol.get("chains") or ()]
    if got_sources != want_sources:
      raise VerifierError(
        "input_error",
        f"{label} slot {s}: pre-capture policy chain sources {got_sources} != authoritative {want_sources}",
      )
    got_roles = [[str(ci.get("a_src")), str(ci.get("b_src"))] for ci in pol.get("chain_inputs") or ()]
    if got_roles != want_roles:
      raise VerifierError(
        "input_error",
        f"{label} slot {s}: pre-capture policy chain_inputs {got_roles} != authoritative {want_roles}",
      )

    slots_pin[s] = {
      "release_yaml_sha256": file_sha256(rel_p),
      "slot_freeze_sha256": file_sha256(frz_p),
      "elf_sha256": file_sha256(elf_p),
      "package_hash": calc_hash,
      "policy_sha256": sha256_hex(canonical_bytes(pol)),
    }
  return {"slots": slots_pin}


def _resolve_rel_path(base_dir: Path, raw_path: str) -> Path:
  p = Path(raw_path)
  if not p.is_absolute():
    p = (base_dir / p).resolve()
  return p


def _pin_one_entry_release_and_inputs(
  entry: Mapping[str, Any],
  *,
  dst_contract: dict[str, Any],
  map_dir: Path,
  slots_to_pin: list[str],
  is_triple: bool,
  verify_complete_dual_slot: bool,
  label: str,
) -> None:
  if not isinstance(entry, Mapping) or "release_dir" not in entry or "inputs_dir" not in entry:
    raise VerifierError(
      "input_error", f"arch_precapture_map {label} requires both release_dir and inputs_dir"
    )
  raw_rel = entry["release_dir"]
  if isinstance(raw_rel, Mapping):
    rel_map: dict[str, Path] = {str(sk): _resolve_rel_path(map_dir, str(sv)) for sk, sv in raw_rel.items()}
    missing_slots = set(slots_to_pin) - set(rel_map.keys())
    if missing_slots:
      raise VerifierError(
        "input_error",
        f"arch_precapture_map {label} composed release_dir missing slot(s) {sorted(missing_slots)}",
      )
    rel_spec: Path | dict[str, Path] = rel_map
  else:
    rel_spec = _resolve_rel_path(map_dir, str(raw_rel))
  dst_contract["program"] = _pin_precapture_release(
    rel_spec,
    executed_slots=slots_to_pin,
    expected_contract=dst_contract,
    is_triple=is_triple,
    verify_complete_dual_slot=verify_complete_dual_slot,
    label=label,
  )
  in_dir = _resolve_rel_path(map_dir, str(entry["inputs_dir"]))
  dst_contract["input_sha256"] = _pin_inputs_dir(in_dir, list(dst_contract["input_names"]), label=label)


def _apply_arch_precapture_pins(
  arch_map_path: Path,
  *,
  repo_root: Path,
  expected_cu_seal_sha256: str,
  subcase_contracts: dict[str, dict[str, dict[str, Any]]],
  triple_contracts: dict[str, dict[str, Any]],
  arch_oracle_contracts: dict[str, dict[str, Any]],
  cancel_contracts: dict[str, dict[str, dict[str, Any]]],
  arch_row_contracts: dict[str, dict[str, Any]],
  legacy_contracts: dict[str, dict[str, Any]],
) -> tuple[str, dict[str, Any]]:
  """Attach mandatory pre-capture dual-slot A/B program/input & policy/legacy pins across all 38 rows."""
  _assert_no_capture_stream_path(arch_map_path, "arch_precapture_map")
  if not arch_map_path.is_file():
    raise VerifierError("input_error", f"arch_precapture_map not found: {arch_map_path}")
  map_sha = file_sha256(arch_map_path)
  raw = yaml.load(arch_map_path.read_text(encoding="utf-8"), Loader=_StrictHwYamlLoader)
  if not isinstance(raw, Mapping):
    raise VerifierError("input_error", f"arch_precapture_map must be a YAML/JSON mapping: {arch_map_path}")
  map_dir = arch_map_path.parent

  # 1. General 11 rows (24 subcases) + 4 triple_lmd rows: ALL pinned for complete dual-slot A/B!
  for section_key, target_map, is_triple in (
    ("subcase_contracts", subcase_contracts, False),
    ("triple_lmd_contracts", triple_contracts, True),
  ):
    sec = raw.get(section_key)
    if not isinstance(sec, Mapping) or not sec:
      raise VerifierError("input_error", f"arch_precapture_map.{section_key} must be a non-empty mapping")
    for rid, subs in sec.items():
      if rid not in target_map:
        raise VerifierError("input_error", f"arch_precapture_map unknown row {rid!r}")
      dst_subs = target_map[rid]["subcases"] if is_triple else target_map[rid]
      if not isinstance(subs, Mapping):
        raise VerifierError("input_error", f"arch_precapture_map.{rid} must be a mapping")
      for sname, entry in subs.items():
        if sname not in dst_subs or not isinstance(entry, Mapping):
          raise VerifierError("input_error", f"arch_precapture_map unknown subcase {rid}/{sname}")
        sc = dst_subs[sname]
        _pin_one_entry_release_and_inputs(
          entry,
          dst_contract=sc,
          map_dir=map_dir,
          slots_to_pin=["A", "B"],
          is_triple=is_triple,
          verify_complete_dual_slot=True,
          label=f"{rid}/{sname}",
        )

  # 2. BLOCKER-1 arch_oracle_contracts (four_mac, repair_p1_04, at01 n1..n4, pipe_controls) A/B + inputs.
  raw_ao = raw.get("arch_oracle_contracts")
  if not isinstance(raw_ao, Mapping) or set(raw_ao.keys()) != set(arch_oracle_contracts.keys()):
    raise VerifierError(
      "input_error",
      f"arch_precapture_map.arch_oracle_contracts must cover {sorted(arch_oracle_contracts.keys())}",
    )
  for simple_row in ("four_mac_n4_2plus2", "repair_p1_04_n1_dual_am_no_selector"):
    _pin_one_entry_release_and_inputs(
      raw_ao[simple_row],
      dst_contract=arch_oracle_contracts[simple_row],
      map_dir=map_dir,
      slots_to_pin=["A", "B"],
      is_triple=True,
      verify_complete_dual_slot=True,
      label=simple_row,
    )
  for nested_row, sub_key in (("at01_v4_single_ctx_multi_vme", "targets"), ("pipe_controls", "groups")):
    raw_nested = raw_ao.get(nested_row)
    dst_nested = arch_oracle_contracts[nested_row][sub_key]
    if (
      not isinstance(raw_nested, Mapping)
      or not isinstance(raw_nested.get(sub_key), Mapping)
      or set(raw_nested[sub_key].keys()) != set(dst_nested.keys())
    ):
      raise VerifierError(
        "input_error",
        f"arch_precapture_map.arch_oracle_contracts.{nested_row}.{sub_key} must cover "
        f"{sorted(dst_nested.keys())}",
      )
    for skey, dst_unit in sorted(dst_nested.items()):
      _pin_one_entry_release_and_inputs(
        raw_nested[sub_key][skey],
        dst_contract=dst_unit,
        map_dir=map_dir,
        slots_to_pin=["A", "B"],
        is_triple=True,
        verify_complete_dual_slot=True,
        label=f"{nested_row}/{skey}",
      )

  # 3. AT-04 pre-capture policy refusal artifacts & 8 live-RTL control input sets.
  raw_at04 = raw.get("at04_control_pins")
  if not isinstance(raw_at04, Mapping):
    raise VerifierError("input_error", "arch_precapture_map missing required at04_control_pins mapping")
  raw_pols = raw_at04.get("policy_artifacts")
  raw_live = raw_at04.get("live_rtl_inputs")
  if not isinstance(raw_pols, Mapping) or set(raw_pols.keys()) != set(REQUIRED_AT04_POLICY_ARTIFACTS):
    raise VerifierError(
      "input_error",
      "arch_precapture_map.at04_control_pins.policy_artifacts must cover "
      f"{list(REQUIRED_AT04_POLICY_ARTIFACTS)}",
    )
  if not isinstance(raw_live, Mapping) or set(raw_live.keys()) != set(REQUIRED_AT04_LIVE_RTL_INPUTS):
    raise VerifierError(
      "input_error",
      "arch_precapture_map.at04_control_pins.live_rtl_inputs must cover "
      f"{sorted(REQUIRED_AT04_LIVE_RTL_INPUTS)}",
    )
  at04_pol_shas: dict[str, str] = {}
  for fname in REQUIRED_AT04_POLICY_ARTIFACTS:
    fp = _resolve_rel_path(map_dir, str(raw_pols[fname]))
    _read_json_regular(fp, f"at04_policy.{fname}")
    at04_pol_shas[fname] = file_sha256(fp)
  at04_live_shas: dict[str, dict[str, str]] = {}
  for ctrl_name, req_names in REQUIRED_AT04_LIVE_RTL_INPUTS.items():
    cdir = _resolve_rel_path(map_dir, str(raw_live[ctrl_name]))
    at04_live_shas[ctrl_name] = _pin_inputs_dir(cdir, req_names, label=f"at04_live_inputs.{ctrl_name}")

  # 4. Remaining 11 cancel points (4 rows): dual-slot A/B program + Gen-1/Gen-2 real inputs.
  raw_cancel = raw.get("cancel_contracts")
  if not isinstance(raw_cancel, Mapping) or set(raw_cancel.keys()) != set(cancel_contracts.keys()):
    raise VerifierError(
      "input_error", f"arch_precapture_map.cancel_contracts must cover {sorted(cancel_contracts.keys())}"
    )
  for rid, dst_cps in cancel_contracts.items():
    src_cps = raw_cancel[rid]
    if not isinstance(src_cps, Mapping) or set(src_cps.keys()) != set(dst_cps.keys()):
      raise VerifierError(
        "input_error", f"arch_precapture_map.cancel_contracts.{rid} must cover {sorted(dst_cps.keys())}"
      )
    for cp, dst_sc in dst_cps.items():
      centry = src_cps[cp]
      clbl = f"cancel_contracts.{rid}.{cp}"
      if not isinstance(centry, Mapping):
        raise VerifierError("input_error", f"arch_precapture_map.{clbl} must be a mapping")
      for rk in ("release_dir", "gen1_inputs_dir", "gen2_inputs_dir"):
        if rk not in centry:
          raise VerifierError("input_error", f"arch_precapture_map.{clbl} missing {rk}")
      rel_spec = _resolve_release_spec(centry["release_dir"], map_dir, label=clbl)
      dst_sc["program"] = _pin_v4_dual_slot_program_unrestricted(rel_spec, label=clbl)
      dst_sc["gen1_input_sha256"] = _pin_inputs_dir(
        _resolve_rel_path(map_dir, str(centry["gen1_inputs_dir"])),
        dst_sc["gen1_input_names"],
        label=f"{clbl}.gen1",
      )
      dst_sc["gen2_input_sha256"] = _pin_inputs_dir(
        _resolve_rel_path(map_dir, str(centry["gen2_inputs_dir"])),
        dst_sc["gen2_input_names"],
        label=f"{clbl}.gen2",
      )

  # 5. Standalone architecture & refusal rows (AT-06, P1-05, P2-01, P1-02, AT-02a).
  raw_ar = raw.get("arch_row_contracts")
  if not isinstance(raw_ar, Mapping) or set(raw_ar.keys()) != set(arch_row_contracts.keys()):
    raise VerifierError(
      "input_error",
      f"arch_precapture_map.arch_row_contracts must cover {sorted(arch_row_contracts.keys())}",
    )

  # 5a. AT-06 (5 dual-slot captures)
  at06_dst = arch_row_contracts["at06_v4_original_rvv_functional_and_overlap"]["captures"]
  at06_src = (raw_ar["at06_v4_original_rvv_functional_and_overlap"] or {}).get("captures")
  if not isinstance(at06_src, Mapping) or set(at06_src.keys()) != set(at06_dst.keys()):
    raise VerifierError("input_error", f"arch_precapture_map AT-06 captures != {sorted(at06_dst)}")
  for cname, dst_cap in sorted(at06_dst.items()):
    src_cap = at06_src[cname]
    clbl = f"at06.{cname}"
    if not isinstance(src_cap, Mapping) or "release_dir" not in src_cap or "inputs_dir" not in src_cap:
      raise VerifierError("input_error", f"arch_precapture_map.{clbl} requires release_dir and inputs_dir")
    rel_spec = _resolve_release_spec(src_cap["release_dir"], map_dir, label=clbl)
    dst_cap["program"] = _pin_v4_dual_slot_program_unrestricted(rel_spec, label=clbl)
    dst_cap["input_sha256"] = _pin_inputs_dir(
      _resolve_rel_path(map_dir, str(src_cap["inputs_dir"])), dst_cap["input_names"], label=clbl
    )

  # 5b. P1-05 (dual-slot program + baseline & peer_dual inputs)
  p105_dst = arch_row_contracts["repair_p1_05_narrowed_end_scope"]
  p105_src = raw_ar["repair_p1_05_narrowed_end_scope"]
  if not isinstance(p105_src, Mapping):
    raise VerifierError("input_error", "arch_precapture_map.repair_p1_05 must be a mapping")
  for rk in ("release_dir", "baseline_inputs_dir", "peer_dual_inputs_dir"):
    if rk not in p105_src:
      raise VerifierError("input_error", f"arch_precapture_map.repair_p1_05 missing {rk}")
  p105_dst["program"] = _pin_v4_dual_slot_program_unrestricted(
    _resolve_release_spec(p105_src["release_dir"], map_dir, label="repair_p1_05"), label="repair_p1_05"
  )
  p105_dst["baseline_input_sha256"] = _pin_inputs_dir(
    _resolve_rel_path(map_dir, str(p105_src["baseline_inputs_dir"])),
    p105_dst["baseline_input_names"],
    label="repair_p1_05.baseline",
  )
  p105_dst["peer_dual_input_sha256"] = _pin_inputs_dir(
    _resolve_rel_path(map_dir, str(p105_src["peer_dual_inputs_dir"])),
    p105_dst["peer_dual_input_names"],
    label="repair_p1_05.peer_dual",
  )

  # 5c. P2-01 (wake vs whole-task dual-slot programs + shared ex4 inputs)
  p201_dst = arch_row_contracts["repair_p2_01_last_use_w1_reclaim"]
  p201_src = (raw_ar["repair_p2_01_last_use_w1_reclaim"] or {}).get("controls")
  if not isinstance(p201_src, Mapping) or set(p201_src.keys()) != set(p201_dst["controls"].keys()):
    raise VerifierError(
      "input_error", f"arch_precapture_map P2-01 controls != {sorted(p201_dst['controls'])}"
    )
  for cname, dst_ctrl in sorted(p201_dst["controls"].items()):
    src_ctrl = p201_src[cname]
    clbl = f"repair_p2_01.{cname}"
    if not isinstance(src_ctrl, Mapping) or "release_dir" not in src_ctrl or "inputs_dir" not in src_ctrl:
      raise VerifierError("input_error", f"arch_precapture_map.{clbl} requires release_dir and inputs_dir")
    dst_ctrl["program"] = _pin_v4_dual_slot_program_unrestricted(
      _resolve_release_spec(src_ctrl["release_dir"], map_dir, label=clbl), label=clbl
    )
    dst_ctrl["input_sha256"] = _pin_inputs_dir(
      _resolve_rel_path(map_dir, str(src_ctrl["inputs_dir"])), p201_dst["input_names"], label=clbl
    )

  # 5d. P1-02 & AT-02a refusal policies + target config SHA-256 pins
  for rid in ("repair_p1_02_general_value_dag_and_widen", "at02a_v4_quota_and_deadlock_controls"):
    ref_dst = arch_row_contracts[rid]["refusals"]
    pol_src = (raw_ar[rid] or {}).get("policy_artifacts") or {}
    if not isinstance(pol_src, Mapping):
      raise VerifierError("input_error", f"arch_precapture_map.{rid}.policy_artifacts must be mapping")
    for case_id, dst_case in sorted(ref_dst.items()):
      cfg_p = repo_root / "hardware/coral_nexus" / str(dst_case["config_relpath"])
      if not cfg_p.is_file():
        raise VerifierError("input_error", f"{rid}/{case_id}: missing target config {cfg_p}")
      dst_case["config_sha256"] = file_sha256(cfg_p)
      if dst_case["replay_kind"] == "v4_policy_validate":
        pentry = pol_src.get(case_id)
        if not isinstance(pentry, Mapping) or "path" not in pentry or "text_bytes" not in pentry:
          raise VerifierError(
            "input_error",
            f"arch_precapture_map.{rid}.policy_artifacts.{case_id} requires path and text_bytes",
          )
        fp = _resolve_rel_path(map_dir, str(pentry["path"]))
        _read_json_regular(fp, f"{rid}.{case_id}.policy")
        dst_case["policy_artifact_sha256"] = file_sha256(fp)
        dst_case["text_bytes"] = int(pentry["text_bytes"])

  # 6. Segregated legacy contracts (CS1 matmul_dual + 12 RVV smoke + R5 configs + G1 seal).
  raw_leg = raw.get("legacy_contracts")
  if not isinstance(raw_leg, Mapping):
    raise VerifierError("input_error", "arch_precapture_map missing required legacy_contracts mapping")
  cs1_cfg_p = repo_root / LEGACY_CS1_CONFIG_RELPATH
  mm_scen_p = repo_root / LEGACY_CS1_MATMUL_SCENARIO_RELPATH
  rvv_scen_p = repo_root / LEGACY_CS1_RVV_SCENARIO_RELPATH
  for fp, nm in (
    (cs1_cfg_p, "cs1_c2.yaml"),
    (mm_scen_p, "matmul_dual_onetile.yaml"),
    (rvv_scen_p, "w5_rvv_smoke.yaml"),
  ):
    if not fp.is_file():
      raise VerifierError("input_error", f"legacy_contracts: missing repo file {nm}: {fp}")
  cs1_cfg_sha = file_sha256(cs1_cfg_p)
  mm_in_pins, rvv_in_pins = _extract_legacy_cs1_input_pins(repo_root)

  mm_src = raw_leg.get("legacy_reg_cs1_matmul_dual")
  if not isinstance(mm_src, Mapping) or "package_dir" not in mm_src:
    raise VerifierError("input_error", "arch_precapture_map.legacy_reg_cs1_matmul_dual missing package_dir")
  mm_dst = legacy_contracts["legacy_reg_cs1_matmul_dual"]
  mm_dst["config_sha256"] = cs1_cfg_sha
  mm_dst["scenario_sha256"] = file_sha256(mm_scen_p)
  mm_dst["package"] = _pin_legacy_dual_slot_package(
    _resolve_rel_path(map_dir, str(mm_src["package_dir"])), label="legacy_cs1_matmul.matmul_kblock"
  )
  mm_dst["input_sha256"] = mm_in_pins

  rvv_src = (raw_leg.get("legacy_reg_cs1_rvv_smoke") or {}).get("cases")
  rvv_dst = legacy_contracts["legacy_reg_cs1_rvv_smoke"]
  if not isinstance(rvv_src, Mapping) or set(rvv_src.keys()) != set(rvv_dst["cases"].keys()):
    raise VerifierError(
      "input_error", f"arch_precapture_map.legacy_reg_cs1_rvv_smoke.cases != {sorted(rvv_dst['cases'])}"
    )
  rvv_dst["config_sha256"] = cs1_cfg_sha
  rvv_dst["scenario_sha256"] = file_sha256(rvv_scen_p)
  for cname, dst_c in sorted(rvv_dst["cases"].items()):
    src_c = rvv_src[cname]
    if not isinstance(src_c, Mapping) or "package_dir" not in src_c:
      raise VerifierError("input_error", f"arch_precapture_map legacy rvv.{cname} missing package_dir")
    dst_c["package"] = _pin_legacy_dual_slot_package(
      _resolve_rel_path(map_dir, str(src_c["package_dir"])), label=f"legacy_cs1_rvv.{cname}"
    )
    dst_c["input_sha256"] = dict(rvv_in_pins[cname])

  r5_dst = legacy_contracts["legacy_reg_r5_v3_and_v1_v2_packages"]
  r5_dst["config_sha256"] = {
    "cu_c2_n1": file_sha256(repo_root / "hardware/coral_nexus/configs/cu_c2_n1.yaml"),
    "cu_c2_n4": file_sha256(repo_root / "hardware/coral_nexus/configs/cu_c2_n4.yaml"),
  }
  g1_dst = legacy_contracts["legacy_reg_g1_and_g1_cu_seals"]
  g1_dst["expected_cu_seal_sha256"] = expected_cu_seal_sha256

  return map_sha, {"policy_artifacts_sha256": at04_pol_shas, "live_rtl_inputs_sha256": at04_live_shas}


def _build_examples_registration(input_spec_id: str) -> dict[str, dict[str, Any]]:
  """Build deterministic logical & packed input SHA-256 registrations (zero oracle math!)."""
  out: dict[str, dict[str, Any]] = {}
  for ex_name in FORMAL_EXAMPLES:
    bundle = build_example_inputs(ex_name, input_spec_id)
    out[ex_name] = {
      "input_spec_id": input_spec_id,
      "modes": ["ctx0", "ctx1", "dual", "slot_swap"],
      "logical_input_sha256": copy.deepcopy(bundle.logical_sha256),
      "packed_input_sha256": copy.deepcopy(bundle.packed_sha256),
      "oracle_profile": {"id": ex_name, "numeric_profile": "w3_bf16_fp32_rod_v1"},
    }
  return out


def build_v4_25_witness_draft(
  *,
  batch_id: str,
  attempt_id: str,
  launch_nonce: str,
  repo_root: Path = REPO,
  baseline_witness: Path | None = None,
  baseline_witness_sha256: str | None = None,
  precapture_root: Path | None = None,
  builds_sync_dir: Path | None = None,
  sources_report: Path | None = None,
  packages_dir: Path | None = None,
  expected_cu_seal_sha256: str | None = None,
  g1_cu_report: Path | None = None,
  input_spec_id: str = "default_v4_25",
  arch_precapture_map: Path | None = None,
  prepare_arch_from_source: Path | None = None,
) -> dict[str, Any]:
  """Construct an unapproved, strictly non-self-signed V4-25 external witness registration draft."""
  if not batch_id.strip() or not attempt_id.strip() or not launch_nonce.strip():
    raise VerifierError("input_error", "batch_id, attempt_id, and launch_nonce must be non-empty")
  if batch_id == launch_nonce:
    raise VerifierError("input_error", "R1/R6 violation: batch_id must differ from launch_nonce")
  if baseline_witness is None and precapture_root is None and builds_sync_dir is None:
    raise VerifierError(
      "input_error",
      "must supply --precapture-root, --builds-sync-dir, "
      "and/or --baseline-witness (+ --baseline-witness-sha256)",
    )
  if arch_precapture_map is not None and prepare_arch_from_source is not None:
    raise VerifierError(
      "input_error", "specify either --arch-precapture-map or --prepare-arch-from-source, not both"
    )
  if arch_precapture_map is None and prepare_arch_from_source is None:
    raise VerifierError(
      "input_error",
      f"{STRICT_REGISTRATION_MODE} requires complete pre-capture R07/AT-04 pins: supply "
      "--arch-precapture-map or --prepare-arch-from-source",
    )

  # 1. Authenticate authoritative repo matrix, traceability, amendments, and target config.
  mat_p = repo_root / _DEFAULT_MATRIX_REL
  tr_p = repo_root / _DEFAULT_TRACEABILITY_REL
  am_p = repo_root / AMENDMENTS_RELPATH
  cfg_p = repo_root / _DEFAULT_CFG_REL
  for p, nm in (
    (mat_p, "functional_matrix"),
    (tr_p, "traceability"),
    (am_p, "review_amendments"),
    (cfg_p, "cu_c2_n4_config"),
  ):
    if not p.is_file():
      raise VerifierError("input_error", f"missing authoritative repo file ({nm}): {p}")
  mat_doc = yaml.safe_load(mat_p.read_bytes())
  validate_functional_matrix(mat_doc, repo=repo_root)
  mat_sha = file_sha256(mat_p)
  tr_sha = file_sha256(tr_p)
  am_sha = file_sha256(am_p)
  cfg_sha = file_sha256(cfg_p)

  ex_ids = {str(r["id"]) for r in mat_doc["five_examples_15_pairs"]} | {
    str(r["id"]) for r in mat_doc["five_examples_slot_swap_controls"]
  }
  arch_rows = [rid for rid in all_matrix_rows(mat_doc) if rid not in ex_ids]

  # 2. Load & cross-check sources, 8 synced builds, 5 example packages, and cu.seal strictly from
  #    pre-capture materials and/or the SHA-256-authenticated read-only baseline witness.
  sources_sec: dict[str, str] | None = None
  builds_sec: dict[str, dict[str, Any]] | None = None
  packages_sec: dict[str, dict[str, Any]] | None = None
  cu_seal: str | None = expected_cu_seal_sha256
  verified_base_sha: str | None = None
  builds_sync_verified = False
  sources_report_verified = False
  packages_verified = False

  if baseline_witness is not None:
    if not _is_hex64(baseline_witness_sha256):
      raise VerifierError(
        "input_error", "--baseline-witness requires exact 64-hex --baseline-witness-sha256"
      )
    _assert_no_capture_stream_path(baseline_witness, "baseline_witness")
    if not baseline_witness.is_file():
      raise VerifierError("input_error", f"baseline witness not found: {baseline_witness}")
    raw_base = baseline_witness.read_bytes()
    actual_base_sha = _sha256_bytes(raw_base)
    if actual_base_sha != baseline_witness_sha256:
      raise VerifierError(
        "input_error",
        f"baseline witness sha256 mismatch: got {actual_base_sha} != {baseline_witness_sha256}",
      )
    base_doc = yaml.load(raw_base.decode("utf-8"), Loader=_StrictHwYamlLoader)
    if not isinstance(base_doc, dict) or base_doc.get("schema") != WITNESS_SCHEMA:
      raise VerifierError("input_error", f"invalid baseline witness schema in {baseline_witness}")
    _check_no_forbidden_keys(base_doc)
    try:
      validate_witness_approval_and_contracts(
        base_doc, witness_sha256=actual_base_sha, allow_historical_regrade=True
      )
    except R07R08CheckError as exc:
      raise VerifierError(exc.verdict, f"baseline witness failed approval/contract check: {exc}") from exc
    if base_doc.get("batch_id") == batch_id or base_doc.get("launch_nonce") == launch_nonce:
      raise VerifierError(
        "input_error", "new registration must use fresh batch_id and launch_nonce distinct from baseline"
      )
    sources_sec = copy.deepcopy(base_doc["sources"])
    builds_sec = copy.deepcopy(base_doc["builds"])
    packages_sec = copy.deepcopy(base_doc["packages"])
    if cu_seal is None and isinstance(base_doc.get("architecture_scope"), Mapping):
      cand_seal = base_doc["architecture_scope"].get("expected_cu_seal_sha256")
      if _is_hex64(cand_seal):
        cu_seal = str(cand_seal)
    verified_base_sha = actual_base_sha

  if precapture_root is not None:
    if not precapture_root.is_dir():
      raise VerifierError("input_error", f"precapture_root not found: {precapture_root}")
    _assert_no_capture_stream_path(precapture_root, "precapture_root")
    pre_sources, pre_builds = _load_precapture_sources_and_builds(precapture_root)
    pre_pkgs = _load_precapture_example_packages(precapture_root / "packages")
    if sources_sec is not None and pre_sources != sources_sec:
      raise VerifierError(
        "input_error", "precapture_root sources diverge from authenticated baseline witness"
      )
    if builds_sec is not None and pre_builds != builds_sec:
      raise VerifierError(
        "input_error", "precapture_root builds diverge from authenticated baseline witness"
      )
    if packages_sec is not None and pre_pkgs != packages_sec:
      raise VerifierError(
        "input_error", "precapture_root packages diverge from authenticated baseline witness"
      )
    sources_sec, builds_sec, packages_sec = pre_sources, pre_builds, pre_pkgs
    builds_sync_verified = True
    sources_report_verified = True
    packages_verified = True
    if cu_seal is None and g1_cu_report is None:
      cand_g1 = precapture_root / "gates/g1_cu/g1_gate_report.json"
      if cand_g1.is_file():
        g1_cu_report = cand_g1

  if builds_sync_dir is not None:
    mat_sha_bs, bs_builds = _load_builds_from_dir(builds_sync_dir)
    if builds_sec is not None and bs_builds != builds_sec:
      raise VerifierError(
        "input_error", "builds_sync_dir library/receipt digests diverge from baseline witness"
      )
    if sources_sec is not None and sources_sec.get("materialize_manifest_sha256") != mat_sha_bs:
      raise VerifierError(
        "input_error",
        f"builds_sync_dir materialize_manifest_sha256 {mat_sha_bs} != baseline "
        f"{sources_sec.get('materialize_manifest_sha256')}",
      )
    builds_sec = bs_builds
    if sources_sec is None:
      sources_sec = {"materialize_manifest_sha256": mat_sha_bs}
    builds_sync_verified = True

  if sources_report is not None:
    src_sha_live = _load_sources_report_sha(sources_report)
    if (
      sources_sec is not None
      and "sources_report_sha256" in sources_sec
      and sources_sec["sources_report_sha256"] != src_sha_live
    ):
      raise VerifierError(
        "input_error",
        f"sources_report sha256 {src_sha_live} != baseline {sources_sec['sources_report_sha256']}",
      )
    sources_sec = dict(sources_sec or {})
    sources_sec["sources_report_sha256"] = src_sha_live
    sources_report_verified = True

  if prepare_arch_from_source is not None:
    from hardware.coral_nexus.verification.unit.cu.collect_v4_architecture import (
      prepare_r07_precapture_bundle,
    )

    _assert_no_capture_stream_path(prepare_arch_from_source, "prepare_arch_from_source")
    arch_precapture_map = prepare_r07_precapture_bundle(
      prepare_arch_from_source,
      packages_dir=packages_dir,
      build_five_example_packages=(packages_dir is None),
      input_spec_id=input_spec_id,
    )
    if packages_dir is None:
      packages_dir = prepare_arch_from_source / "packages"

  if packages_dir is not None:
    live_pkgs = _load_precapture_example_packages(packages_dir)
    if packages_sec is not None and live_pkgs != packages_sec:
      raise VerifierError("input_error", "packages_dir digests diverge from authenticated baseline witness")
    packages_sec = live_pkgs
    packages_verified = True

  if g1_cu_report is not None:
    g1_seal = _extract_cu_seal_from_g1_report(g1_cu_report)
    if cu_seal is not None and cu_seal != g1_seal:
      raise VerifierError("input_error", f"g1_cu_report seal {g1_seal} != expected {cu_seal}")
    cu_seal = g1_seal

  if (
    sources_sec is None
    or "sources_report_sha256" not in sources_sec
    or "materialize_manifest_sha256" not in sources_sec
    or builds_sec is None
    or packages_sec is None
  ):
    raise VerifierError("input_error", "incomplete sources/builds/packages for witness registration")
  if not is_nonzero_hex64(cu_seal):
    raise VerifierError(
      "input_error",
      "missing or all-zero 64-hex expected_cu_seal_sha256 (provide --expected-cu-seal-sha256, "
      "--g1-cu-report, or --baseline-witness)",
    )
  assert isinstance(cu_seal, str)

  # 3. Assemble ALL 38/38 authoritative architecture row contracts with dual-slot pre-capture pins.
  assert arch_precapture_map is not None
  subcase_contracts = export_authoritative_subcase_contracts()
  triple_contracts = export_authoritative_triple_lmd_contracts()
  arch_oracle_contracts = export_authoritative_arch_oracle_contracts()
  cancel_contracts = export_authoritative_cancel_contracts()
  arch_row_contracts = export_authoritative_arch_row_contracts()
  legacy_contracts = export_authoritative_legacy_contracts()
  composite_row_refs = export_authoritative_composite_row_refs()
  arch_map_sha, at04_control_pins = _apply_arch_precapture_pins(
    arch_precapture_map,
    repo_root=repo_root,
    expected_cu_seal_sha256=cu_seal,
    subcase_contracts=subcase_contracts,
    triple_contracts=triple_contracts,
    arch_oracle_contracts=arch_oracle_contracts,
    cancel_contracts=cancel_contracts,
    arch_row_contracts=arch_row_contracts,
    legacy_contracts=legacy_contracts,
  )

  draft: dict[str, Any] = {
    "schema": WITNESS_SCHEMA,
    "registration_mode": STRICT_REGISTRATION_MODE,
    "registration_status": PENDING_APPROVAL_SENTINEL,
    "self_signed": False,
    "batch_id": batch_id,
    "attempt_id": attempt_id,
    "launch_nonce": launch_nonce,
    "approved_by": PENDING_APPROVAL_SENTINEL,
    "scope": FULL_SCOPE,
    "target": "cu_c2_n4",
    "registration_provenance": {
      "generator": "hardware/coral_nexus/verification/unit/cu/register_v4_25_witness.py",
      "mode": (
        "baseline_and_precapture"
        if (verified_base_sha and (precapture_root or builds_sync_verified or packages_verified))
        else ("baseline_witness" if verified_base_sha else "precapture_sources")
      ),
      "raw_capture_streams_read": False,
      "baseline_witness_sha256": verified_base_sha,
      "builds_sync_verified": builds_sync_verified,
      "sources_report_verified": sources_report_verified,
      "packages_verified": packages_verified,
      "arch_precapture_map_sha256": arch_map_sha,
      "matrix_sha256": mat_sha,
      "traceability_sha256": tr_sha,
      "amendments_sha256": am_sha,
    },
    "sources": sources_sec,
    "builds": builds_sec,
    "packages": packages_sec,
    "examples": _build_examples_registration(input_spec_id),
    "architecture_scope": {
      "rows": arch_rows,
      "expected_cu_seal_sha256": cu_seal,
      "amendments_ref": {"path": AMENDMENTS_RELPATH, "sha256": am_sha},
      "subcase_contracts": subcase_contracts,
      "triple_lmd_contracts": triple_contracts,
      "arch_oracle_contracts": arch_oracle_contracts,
      "at04_control_pins": at04_control_pins,
      "cancel_contracts": cancel_contracts,
      "arch_row_contracts": arch_row_contracts,
      "legacy_contracts": legacy_contracts,
      "composite_row_refs": composite_row_refs,
    },
    "config": {"path": _DEFAULT_CFG_REL, "sha256": cfg_sha},
    "matrix_ref": {"path": _DEFAULT_MATRIX_REL, "sha256": mat_sha},
    "traceability_ref": {"path": _DEFAULT_TRACEABILITY_REL, "sha256": tr_sha},
  }

  # 4. Self-check structure (zero forbidden keys, ALL strict pins valid if independently approved).
  _check_no_forbidden_keys(draft)
  probe_approved = copy.deepcopy(draft)
  probe_approved["registration_status"] = "APPROVED"
  probe_approved["approved_by"] = "independent-reviewer-probe"
  try:
    validate_witness_approval_and_contracts(probe_approved, allow_historical_regrade=False)
  except R07R08CheckError as exc:
    raise VerifierError(exc.verdict, f"internal draft contract self-check failed: {exc}") from exc
  return draft


def write_v4_25_witness_draft(
  draft: Mapping[str, Any], out_path: Path, *, attempt_root: Path | None = None
) -> str:
  """Write draft YAML strictly outside `attempt_root` without creating it, returning SHA-256."""
  if attempt_root is not None:
    _assert_witness_outside_root(out_path, attempt_root)
  _assert_no_capture_stream_path(out_path, "out_path")
  out_path.parent.mkdir(parents=True, exist_ok=True)
  rendered = yaml.safe_dump(dict(draft), sort_keys=False).encode("utf-8")
  tmp = out_path.parent / f".{out_path.name}.{os.getpid()}.tmp"
  tmp.write_bytes(rendered)
  tmp.replace(out_path)
  return _sha256_bytes(rendered)


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument(
    "--out", type=Path, required=True, help="Output path for draft witness YAML (outside <E>)"
  )
  parser.add_argument("--batch-id", required=True, help="Unique batch_id for the new V4-25 batch")
  parser.add_argument(
    "--attempt-id", required=True, help="New attempt directory name (e.g. attempt-v4-25-r4)"
  )
  parser.add_argument("--launch-nonce", required=True, help="Fresh unique launch_nonce (!= batch_id)")
  parser.add_argument(
    "--attempt-root",
    type=Path,
    default=None,
    help="Optional target <E> directory to enforce R1 --out outside <E> (never created by this script)",
  )
  parser.add_argument(
    "--precapture-root",
    type=Path,
    default=None,
    help="Pre-capture directory holding ONLY sources/, build(s)/, packages/ (never runs/ or passive/)",
  )
  parser.add_argument(
    "--builds-sync-dir",
    type=Path,
    default=None,
    help="Verified synchronized 8-library builds_sync directory (e.g. builds_sync_r3)",
  )
  parser.add_argument(
    "--sources-report",
    type=Path,
    default=None,
    help="Verified pre-capture sources_report.json (e.g. gates_r3/sources_verify/sources_report.json)",
  )
  parser.add_argument(
    "--packages-dir",
    type=Path,
    default=None,
    help="Pre-capture 5-example packages directory (never containing runs/ or captures)",
  )
  parser.add_argument(
    "--baseline-witness",
    type=Path,
    default=None,
    help="Optional approved read-only baseline external witness YAML",
  )
  parser.add_argument(
    "--baseline-witness-sha256", default=None, help="Exact 64-hex SHA-256 of --baseline-witness"
  )
  parser.add_argument("--expected-cu-seal-sha256", default=None, help="Explicit 64-hex G1 --scope cu seal")
  parser.add_argument("--g1-cu-report", type=Path, default=None, help="Optional g1_cu g1_gate_report.json")
  parser.add_argument(
    "--input-spec-id", default="default_v4_25", help="Deterministic example input spec id"
  )
  parser.add_argument(
    "--arch-precapture-map",
    type=Path,
    default=None,
    help="YAML/JSON mapping pre-capture architecture release_dir/inputs_dir & AT-04 controls",
  )
  parser.add_argument(
    "--prepare-arch-from-source",
    type=Path,
    default=None,
    help=(
      "Prepare all R07/AT-04 pre-capture packages & inputs from repo source into this dir before pinning"
    ),
  )
  args = parser.parse_args(argv)
  try:
    draft = build_v4_25_witness_draft(
      batch_id=args.batch_id,
      attempt_id=args.attempt_id,
      launch_nonce=args.launch_nonce,
      baseline_witness=args.baseline_witness,
      baseline_witness_sha256=args.baseline_witness_sha256,
      precapture_root=args.precapture_root,
      builds_sync_dir=args.builds_sync_dir,
      sources_report=args.sources_report,
      packages_dir=args.packages_dir,
      expected_cu_seal_sha256=args.expected_cu_seal_sha256,
      g1_cu_report=args.g1_cu_report,
      input_spec_id=args.input_spec_id,
      arch_precapture_map=args.arch_precapture_map,
      prepare_arch_from_source=args.prepare_arch_from_source,
    )
    draft_sha = write_v4_25_witness_draft(draft, args.out, attempt_root=args.attempt_root)
    sub_count = sum(len(v) for v in draft["architecture_scope"]["subcase_contracts"].values())
    tri_count = sum(
      len(v["subcases"]) for v in draft["architecture_scope"]["triple_lmd_contracts"].values()
    )
    ao = draft["architecture_scope"]["arch_oracle_contracts"]
    ao_units = 2 + len(ao["at01_v4_single_ctx_multi_vme"]["targets"]) + len(ao["pipe_controls"]["groups"])
    cancel_pts = sum(len(v) for v in draft["architecture_scope"]["cancel_contracts"].values())
    summary = {
      "status": PENDING_APPROVAL_SENTINEL,
      "self_signed": False,
      "registration_mode": draft["registration_mode"],
      "draft_path": str(args.out),
      "draft_sha256": draft_sha,
      "batch_id": args.batch_id,
      "attempt_id": args.attempt_id,
      "target_attempt_root": str(args.attempt_root) if args.attempt_root is not None else None,
      "architecture_rows": len(draft["architecture_scope"]["rows"]),
      "unpinned_architecture_rows": 0,
      "general_subcase_rows": len(draft["architecture_scope"]["subcase_contracts"]),
      "general_subcases_pinned": sub_count,
      "triple_lmd_rows": len(draft["architecture_scope"]["triple_lmd_contracts"]),
      "triple_lmd_subcases_pinned": tri_count,
      "arch_oracle_groups": len(ao),
      "arch_oracle_units_pinned": ao_units,
      "at04_policy_artifacts_pinned": len(
        draft["architecture_scope"]["at04_control_pins"]["policy_artifacts_sha256"]
      ),
      "at04_live_rtl_controls_pinned": len(
        draft["architecture_scope"]["at04_control_pins"]["live_rtl_inputs_sha256"]
      ),
      "cancel_rows": len(draft["architecture_scope"]["cancel_contracts"]),
      "cancel_points_pinned": cancel_pts,
      "arch_row_contracts": len(draft["architecture_scope"]["arch_row_contracts"]),
      "legacy_rows": len(draft["architecture_scope"]["legacy_contracts"]),
      "composite_rows": len(draft["architecture_scope"]["composite_row_refs"]),
      "next_step": (
        "Have an independent reviewer inspect the draft, set approved_by and "
        "registration_status: APPROVED, record sha256sum of the approved YAML outside <E>, "
        "then pass --witness and --witness-sha256 to run_n4_examples.py prepare/verify."
      ),
    }
    sys.stdout.write(json.dumps(summary, indent=2, sort_keys=True) + "\n")
    return 0
  except VerifierError as exc:
    sys.stderr.write(f"register_v4_25_witness [{exc.verdict}]: {exc}\n")
    return exc.exit_code


if __name__ == "__main__":
  raise SystemExit(main())
