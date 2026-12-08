"""Reference consumer for the cn_package/v1 contract (C014).

This is a CONTRACT CONSUMER, not the package runtime: encode/decode of real packages and the Loader are
C037. It exists so the contract can be tested with real structured samples: a complete binding is
accepted and every kind of damage is rejected with a code that names the field.

Everything it enforces is read from `protocol/w5_package.contract.yaml`: the required fields, the dtype /
layout / permission sets, the helper table, the version domains. A test that deletes a required field
from the YAML therefore changes what this module accepts.

Strictness (CMP-14), implemented here and not delegated to a schema library:
  - duplicate JSON keys are rejected at parse time
  - NaN / Infinity are rejected at parse time
  - unknown fields are rejected at every level that declares its fields
  - types are exact (a bool is not an int, a float is not an int)
  - the package hash covers the declared parts and recomputing it after deleting a required contract
    step still fails, because the semantic checks run independently of the hash
"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Any, TypeGuard

import yaml

LIB = Path(__file__).resolve().parent
H = LIB.parents[1]
CONTRACT = H / "protocol" / "w5_package.contract.yaml"
CSR_NAMES = H / "protocol" / "csr_name_map.yaml"
ABI = H / "protocol" / "w3_vme_decl_abi_v1.json"
PROFILE = H / "protocol" / "w3_numeric_profile_v1.yaml"

PACKAGE_SCHEMA = "cn_package/v1"


class PackageError(Exception):
  """Coded rejection. `code` is stable; `field` names the offending field path."""

  def __init__(self, code: str, field: str, detail: str = "") -> None:
    super().__init__(f"{code} at {field}" + (f": {detail}" if detail else ""))
    self.code = code
    self.field = field


def load_contract(path: Path = CONTRACT) -> dict[str, Any]:
  return yaml.safe_load(path.read_text())  # type: ignore[no-any-return]


def load_mode_tables(contract: dict[str, Any]) -> dict[str, Any]:
  """The effective mode-table set: the UNION of binding_manifest.mode_table's ref and
  additional_refs files, loaded by contract path (never a second hardcoded location).
  A table id is an entry shaped {modes, transitions}; one id may never be defined twice."""
  spec = contract["binding_manifest"]["mode_table"]
  tables: dict[str, Any] = {}
  for rel in [spec["ref"], *spec.get("additional_refs", [])]:
    try:
      data = json.loads((H / rel).read_text())
    except OSError as exc:
      raise PackageError("MODE_TABLE_FILE_MISSING", rel, str(exc)) from exc
    except json.JSONDecodeError as exc:
      raise PackageError("MODE_TABLE_FILE_SCHEMA", rel, f"unreadable JSON: {exc}") from exc
    if data.get("schema") != "cn_vme_mode_tables/v1":
      raise PackageError("MODE_TABLE_FILE_SCHEMA", rel, f"{data.get('schema')!r}")
    for name, body in data.items():
      if isinstance(body, dict) and "modes" in body and "transitions" in body:
        if name in tables:
          raise PackageError("MODE_TABLE_REDEFINED", rel, f"table {name!r} is already defined")
        tables[name] = body
  return tables


def mode_table_files(contract: dict[str, Any]) -> dict[str, Path]:
  """The sealed file each effective table id lives in, by contract path (a policy pin's
  table digest is the digest of exactly this file)."""
  spec = contract["binding_manifest"]["mode_table"]
  files: dict[str, Path] = {}
  for rel in [spec["ref"], *spec.get("additional_refs", [])]:
    data = json.loads((H / rel).read_text())
    for name, body in data.items():
      if isinstance(body, dict) and "modes" in body and "transitions" in body:
        files.setdefault(name, H / rel)
  return files

def canonical_equations(loaded: dict[str, Any] | None = None) -> dict[str, str]:
  """The canonical per-operator equation strings (binding_manifest.rvv.equations is the authority;
  builders read them from here or from pipeline_validator.package.binding_ir, never a copy)."""
  contract = loaded if loaded is not None else load_contract()
  return dict(contract["binding_manifest"]["rvv"]["equations"])


def canonical_approximation(loaded: dict[str, Any] | None = None) -> dict[str, Any]:
  """The canonical softmax/softmax_online exp approximation parameters from binding_manifest.rvv."""
  contract = loaded if loaded is not None else load_contract()
  spec = contract["binding_manifest"]["rvv"]["approximation"]
  return {
    "algorithm": spec["algorithm"],
    "z_floor_f32_hex": spec["z_floor_f32_hex"],
    "scale_f32_hex": spec["scale_f32_hex"],
    "squarings": spec["squarings"],
    "coefficients_f32_hex": list(spec["coefficients_f32_hex"]),
    "max_abs_error": dict(spec["max_abs_error"]),
  }


def canonical_reduction_bounds(family: str, loaded: dict[str, Any] | None = None) -> dict[str, Any]:
  """The canonical reduction_bounds object for softmax/softmax_online/norm from binding_manifest.rvv."""
  contract = loaded if loaded is not None else load_contract()
  spec = contract["binding_manifest"]["rvv"]["reduction_bounds"]
  return {
    "max_sequence_len": spec["max_sequence_len"],
    "state_window": spec["state_window"],
    "domain": dict(spec["domain"]),
    "initial_state": dict(spec["initial_state_by_family"][family]),
  }


def canonical_recurrence_bounds(family: str, loaded: dict[str, Any] | None = None) -> dict[str, Any]:
  """The canonical recurrence_bounds object for recurrence/scan from binding_manifest.rvv."""
  contract = loaded if loaded is not None else load_contract()
  spec = contract["binding_manifest"]["rvv"]["recurrence_bounds"]["by_family"][family]
  return {
    "max_steps": spec["max_steps"],
    "state_window": spec["state_window"],
    "reassociation": spec["reassociation"],
    "domain": dict(spec["domain"]),
    "initial_state": dict(spec["initial_state"]),
    "fp_ops_per_step": dict(spec["fp_ops_per_step"]),
  }

# ---------------------------------------------------------------------------
# strict JSON
# ---------------------------------------------------------------------------
def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
  out: dict[str, Any] = {}
  for key, value in pairs:
    if key in out:
      raise PackageError("DUPLICATE_KEY", key)
    out[key] = value
  return out


def _no_constant(value: str) -> Any:
  raise PackageError("NON_FINITE_NUMBER", value)


def parse_strict(text: str) -> Any:
  """json.loads with duplicate-key and NaN/Infinity rejection (the same hooks the control plane uses)."""
  try:
    return json.loads(text, object_pairs_hook=_unique, parse_constant=_no_constant)
  except json.JSONDecodeError as exc:
    raise PackageError("INVALID_JSON", "$", exc.msg) from exc


def _finite(node: Any, path: str) -> None:
  if isinstance(node, float) and not math.isfinite(node):
    raise PackageError("NON_FINITE_NUMBER", path)
  if isinstance(node, dict):
    for k, v in node.items():
      _finite(v, f"{path}.{k}")
  elif isinstance(node, list):
    for i, v in enumerate(node):
      _finite(v, f"{path}[{i}]")


def canonical(value: Any) -> bytes:
  return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _is_int(value: Any) -> TypeGuard[int]:
  return type(value) is int


def _need_fields(obj: Any, required: list[str], path: str, *, allowed: list[str] | None = None) -> None:
  if not isinstance(obj, dict):
    raise PackageError("WRONG_TYPE", path, f"expected an object, got {type(obj).__name__}")
  for name in required:
    if name not in obj:
      raise PackageError("MISSING_FIELD", f"{path}.{name}")
  allowed_set = set(allowed if allowed is not None else required)
  for name in obj:
    if name not in allowed_set:
      raise PackageError("UNKNOWN_FIELD", f"{path}.{name}")

def _is_hex64(value: Any) -> bool:
  return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


# ---------------------------------------------------------------------------
# package hash
# ---------------------------------------------------------------------------
def package_hash(package: dict[str, Any], contract: dict[str, Any]) -> str:
  """sha256 over exactly the parts the contract says it covers (never over itself)."""
  covers = contract["package"]["package_hash"]["covers"]
  parts = {
    "image_sha256": (package.get("image") or {}).get("bytes_sha256"),
    "binding_manifest": package.get("binding_manifest"),
    "resource_manifest": package.get("resource_manifest"),
    "target_fingerprint": package.get("target_fingerprint"),
    "patch_mask": package.get("patch_mask"),
    "numeric_profile_id": package.get("numeric_profile_id"),
    "control_plane_artifact_hash": (package.get("control_plane") or {}).get("artifact_hash"),
  }
  missing = [name for name in covers if name not in parts]
  if missing:
    raise PackageError(
      "HASH_COVERAGE_UNKNOWN", "package_hash", f"contract names {missing} that this consumer cannot hash"
    )
  return hashlib.sha256(canonical({name: parts[name] for name in covers})).hexdigest()


def seal(package: dict[str, Any], contract: dict[str, Any]) -> dict[str, Any]:
  """Return a copy with package_hash filled in (validation first: a broken package is never sealed)."""
  body = {k: v for k, v in package.items() if k != "package_hash"}
  validate_package({**body, "package_hash": "0" * 64}, contract, check_hash=False)
  sealed = dict(body)
  sealed["package_hash"] = package_hash(sealed, contract)
  return sealed


# ---------------------------------------------------------------------------
# validation
# ---------------------------------------------------------------------------
def _check_view(
  view: Any,
  path: str,
  spec: dict[str, Any],
  contract_view: dict[str, Any],
  *,
  extra: tuple[str, ...] = (),
) -> None:
  _need_fields(
    view,
    spec["view_required_fields"],
    path,
    allowed=list(spec["view_required_fields"]) + list(extra),
  )
  if not isinstance(view["handle"], str) or not view["handle"].strip():
    raise PackageError("WRONG_TYPE", f"{path}.handle")
  shape = view["shape"]
  if not isinstance(shape, list) or not shape or not all(_is_int(d) and d > 0 for d in shape):
    raise PackageError("BAD_SHAPE", f"{path}.shape", "a shape is a non-empty list of positive integers")
  if view["dtype"] not in contract_view["dtypes"]:
    raise PackageError("BAD_DTYPE", f"{path}.dtype", f"{view['dtype']!r} not in {contract_view['dtypes']}")
  if view["layout"] not in contract_view["layouts"]:
    raise PackageError("BAD_LAYOUT", f"{path}.layout", f"{view['layout']!r}")
  if view["permission"] not in contract_view["permissions"]:
    raise PackageError("BAD_PERMISSION", f"{path}.permission", f"{view['permission']!r}")
  actual = view["actual_view"]
  if not isinstance(actual, str) or not actual.strip():
    raise PackageError(
      "MISSING_ACTUAL_VIEW", f"{path}.actual_view", "a binding must name the view it really reads or writes"
    )
  alias = view["alias"]
  if alias is not None and (not isinstance(alias, str) or not alias.strip()):
    raise PackageError("WRONG_TYPE", f"{path}.alias")


def validate_package(package: Any, contract: dict[str, Any], *, check_hash: bool = True) -> None:
  """Raise PackageError for the first violation; return None when the whole package is acceptable."""
  spec = contract["package"]
  _need_fields(package, spec["required_fields"], "$")
  if package["package_schema"] != contract["version_domains"]["package"]["id"]:
    raise PackageError("WRONG_VERSION", "$.package_schema", f"{package['package_schema']!r}")
  _finite(package, "$")

  # control plane is wrapped unchanged and keeps ITS OWN version domain
  cp = package["control_plane"]
  _need_fields(
    cp,
    ["schema_version", "compiler_abi", "artifact_hash"],
    "$.control_plane",
    allowed=["schema_version", "compiler_abi", "artifact_hash", "source_hash"],
  )
  dom = contract["version_domains"]["control_plane"]
  if cp["schema_version"] != dom["schema_version"] or type(cp["schema_version"]) is not int:
    raise PackageError("WRONG_VERSION", "$.control_plane.schema_version")
  if cp["compiler_abi"] != dom["compiler_abi"]:
    raise PackageError("WRONG_VERSION", "$.control_plane.compiler_abi")

  _check_image(package["image"], contract)
  _check_numeric(package, contract)
  mtables = load_mode_tables(contract)
  abi = json.loads(ABI.read_text())
  names = {d["name"] for d in yaml.safe_load(CSR_NAMES.read_text())["declared"]}
  _check_manifest(package, package["binding_manifest"], contract, mtables, abi, names, package["image"])
  _check_resources(package, contract)
  _check_patch_mask(package["patch_mask"], contract, package["binding_manifest"])

  if check_hash:
    if package["package_hash"] != package_hash(package, contract):
      raise PackageError("HASH_MISMATCH", "$.package_hash")


def _check_image(image: Any, contract: dict[str, Any]) -> None:
  spec = contract["image"]
  _need_fields(image, spec["required_fields"], "$.image")
  if not isinstance(image["bytes_sha256"], str) or len(image["bytes_sha256"]) != 64:
    raise PackageError("BAD_HASH", "$.image.bytes_sha256")
  if not _is_int(image["text_bytes"]) or image["text_bytes"] <= 0:
    raise PackageError("BAD_TEXT_BYTES", "$.image.text_bytes")
  if not _is_int(image["entry"]) or image["entry"] < 0:
    raise PackageError("WRONG_TYPE", "$.image.entry")
  prov = image["provenance"]
  _need_fields(prov, spec["provenance"]["required_fields"], "$.image.provenance")
  for key in spec["provenance"]["required_fields"]:
    if not isinstance(prov[key], str) or not prov[key].strip():
      raise PackageError(
        "NO_CONTROLLED_SOURCE",
        f"$.image.provenance.{key}",
        "an image with no controlled source is not an identity",
      )
  layout = image["link_layout"]
  _need_fields(layout, spec["link_layout"]["required_fields"], "$.image.link_layout")
  for key in spec["link_layout"]["required_fields"]:
    if not _is_int(layout[key]) or layout[key] < 0:
      raise PackageError("WRONG_TYPE", f"$.image.link_layout.{key}")
  if layout["text_bytes"] != image["text_bytes"]:
    raise PackageError(
      "TEXT_BYTES_DISAGREE",
      "$.image.link_layout.text_bytes",
      "text_bytes must equal the linked length everywhere it appears",
    )
  if layout["text_base"] <= layout["data_base"] < layout["text_base"] + layout["text_bytes"] or (
    layout["data_base"] <= layout["text_base"] < layout["data_base"] + layout["data_bytes"]
  ):
    raise PackageError("SEGMENT_OVERLAP", "$.image.link_layout", "text and data segments overlap")
  if not layout["text_base"] <= image["entry"] < layout["text_base"] + layout["text_bytes"]:
    raise PackageError("ENTRY_OUTSIDE_TEXT", "$.image.entry")
  itcm = spec["capacities"]["itcm_bytes"]["value"]
  if image["text_bytes"] > itcm:
    raise PackageError(
      "TEXT_EXCEEDS_CAPACITY",
      "$.image.text_bytes",
      f"{image['text_bytes']} > {itcm} B ITCM default; a different target needs a new target hash",
    )


def _check_numeric(package: dict[str, Any], contract: dict[str, Any]) -> None:
  want = contract["package"]["numeric_profile"]["must_equal_id"]
  if package["numeric_profile_id"] != want:
    raise PackageError(
      "NUMERIC_PROFILE_MISMATCH", "$.numeric_profile_id", f"{package['numeric_profile_id']!r} != {want!r}"
    )
  profile = yaml.safe_load(PROFILE.read_text())
  if profile["numeric_profile_id"] != want:
    raise PackageError(
      "NUMERIC_PROFILE_MISMATCH",
      "protocol/w3_numeric_profile_v1.yaml",
      "the profile file no longer carries the id this contract names",
    )
  if profile["support_status"] not in contract["package"]["numeric_profile"]["status_allowed"]:
    raise PackageError(
      "NUMERIC_PROFILE_STATUS", "protocol/w3_numeric_profile_v1.yaml", profile["support_status"]
    )


def _check_manifest(
  package: dict[str, Any],
  manifest: Any,
  contract: dict[str, Any],
  mtables: dict[str, Any],
  abi: dict[str, Any],
  csr_names: set[str],
  image: dict[str, Any],
) -> None:
  spec = contract["binding_manifest"]
  _need_fields(manifest, ["kernels"], "$.binding_manifest")
  kernels = manifest["kernels"]
  if not isinstance(kernels, list) or not kernels:
    raise PackageError("EMPTY_MANIFEST", "$.binding_manifest.kernels")
  registered = {k["id"]: k for k in spec["supported_kernels"]}
  seen_events: set[str] = set()
  mtfiles = mode_table_files(contract)
  for index, entry in enumerate(kernels):
    path = f"$.binding_manifest.kernels[{index}]"
    kid = entry.get("kernel_id") if isinstance(entry, dict) else None
    reg = registered.get(kid) if isinstance(kid, str) else None
    kclass = reg.get("class", "vme") if reg is not None else "vme"
    launch_rule = reg.get("launch_rule") if reg is not None else None
    allowed = list(spec["entry_required_fields"])
    if kclass == "scalar":
      allowed += ["launch_descriptors", "linked_slot"]
    elif kclass == "rvv":
      allowed += ["launch_descriptors", "linked_slot", "equation", "instruction_coverage"]
      if reg is not None and reg["family"] in spec["rvv"]["table_source"]["required_for_family"]:
        allowed.append("table_source")
      if reg is not None and reg["family"] in spec["rvv"]["approximation"]["required_for_family"]:
        allowed.append("approximation")
      if reg is not None and reg["family"] in spec["rvv"]["reduction_bounds"]["required_for_family"]:
        allowed.append("reduction_bounds")
      if reg is not None and reg["family"] in spec["rvv"]["recurrence_bounds"]["required_for_family"]:
        allowed.append("recurrence_bounds")
    elif launch_rule == "vme_frame":
      allowed += ["policy_pin", "slot_pin", "native_entry"]
    _need_fields(entry, spec["entry_required_fields"], path, allowed=allowed)
    if reg is None:
      raise PackageError("UNREGISTERED_KERNEL", f"{path}.kernel_id", f"{kid!r}")
    if entry["kernel_version"] != reg["version"] or not _is_int(entry["kernel_version"]):
      raise PackageError("KERNEL_VERSION_MISMATCH", f"{path}.kernel_version")
    _check_mode_table(entry, path, reg, mtables, spec, kclass)
    view_extra = ("window_bytes",) if kclass == "rvv" else ()
    for side in ("ins", "outs"):
      views = entry[side]
      if not isinstance(views, list) or not views:
        raise PackageError("MISSING_VIEWS", f"{path}.{side}", "a kernel needs explicit ins and outs")
      for j, view in enumerate(views):
        _check_view(view, f"{path}.{side}[{j}]", spec, spec["view"], extra=view_extra)
    _check_alias(entry, path)
    if launch_rule is not None and launch_rule == (spec.get("vme") or {}).get("launch_rule"):
      _check_vme_frame(entry, path, spec)
      _check_policy_pin(entry, path, mtfiles, package, manifest)
      _check_slot_pin(entry, path, spec)
    if kclass == "scalar":
      sspec = spec["scalar"]
      _check_scalar_dtypes(entry, path, sspec)
      for key in ("launch_descriptors", "linked_slot"):
        if key not in entry:
          raise PackageError("MISSING_FIELD", f"{path}.{key}")
      desc_count = _check_launch_descriptors(entry, path, sspec)
      _check_linked_slot(entry, path, sspec, image)
    elif kclass == "rvv":
      # Authored-field presence is named BEFORE any canonical comparison (the C048 ordering rule).
      rspec = spec["rvv"]
      for key in ("launch_descriptors", "linked_slot", "equation", "instruction_coverage"):
        if key not in entry:
          raise PackageError("MISSING_FIELD", f"{path}.{key}")
      family = reg["family"]
      if family in rspec["table_source"]["required_for_family"] and "table_source" not in entry:
        raise PackageError("MISSING_FIELD", f"{path}.table_source")
      if family in rspec["approximation"]["required_for_family"] and "approximation" not in entry:
        raise PackageError("MISSING_FIELD", f"{path}.approximation")
      if family in rspec["reduction_bounds"]["required_for_family"] and "reduction_bounds" not in entry:
        raise PackageError("MISSING_FIELD", f"{path}.reduction_bounds")
      if family in rspec["recurrence_bounds"]["required_for_family"] and "recurrence_bounds" not in entry:
        raise PackageError("MISSING_FIELD", f"{path}.recurrence_bounds")
      _check_rvv_views(entry, path, rspec, family)
      desc_count = _check_launch_descriptors(entry, path, spec["scalar"])
      _check_linked_slot(entry, path, spec["scalar"], image)
      _check_equation(entry, path, rspec, family)
      _check_table_source(entry, path, rspec, family)
      _check_approximation(entry, path, rspec, family)
      _check_reduction_bounds(entry, path, rspec, family)
      _check_recurrence_bounds(entry, path, rspec, family)
      _check_instruction_coverage(entry, path, rspec)
    else:
      _check_dtype_rule(entry, path, spec)
      desc_count = 0
    _check_initial(entry["initial"], path, spec, kclass)
    _check_scratch(entry["scratch"], path, spec)
    _check_events(entry["events"], path, spec, seen_events)
    if not isinstance(entry["clobber"], list) or not all(
      isinstance(c, str) and c for c in entry["clobber"]
    ):
      raise PackageError("WRONG_TYPE", f"{path}.clobber")
    if entry["numeric_profile"] != contract["package"]["numeric_profile"]["must_equal_id"]:
      raise PackageError("NUMERIC_PROFILE_MISMATCH", f"{path}.numeric_profile")
    _check_region(entry["region"], path, abi, kclass)
    if launch_rule == (spec.get("vme") or {}).get("launch_rule"):
      _check_native_entry(entry, path, image)
    _check_helpers(entry["helpers"], path, contract, csr_names, kclass, desc_count)


def _check_alias(entry: dict[str, Any], path: str) -> None:
  ins = {v["handle"]: v for v in entry["ins"]}
  for j, out in enumerate(entry["outs"]):
    if out["alias"] is None:
      continue
    target = ins.get(out["alias"])
    if target is None:
      raise PackageError(
        "ALIAS_UNKNOWN", f"{path}.outs[{j}].alias", f"{out['alias']!r} is not an input handle"
      )
    if target["permission"] == "r":
      raise PackageError(
        "ILLEGAL_ALIAS", f"{path}.outs[{j}].alias", "an output may not alias a read-only input"
      )
  handles = [v["handle"] for v in entry["ins"]] + [v["handle"] for v in entry["outs"]]
  if len(handles) != len(set(handles)):
    raise PackageError("DUPLICATE_HANDLE", path, "view handles must be unique within a kernel")


def _check_dtype_rule(entry: dict[str, Any], path: str, spec: dict[str, Any]) -> None:
  rule = spec["tensor_dtype_rule"]
  for j, out in enumerate(entry["outs"]):
    if out["dtype"] != rule["tensor_out"] and out["dtype"] != "i32":
      raise PackageError(
        "EXTERNAL_DTYPE_FORBIDDEN",
        f"{path}.outs[{j}].dtype",
        f"{out['dtype']!r}: the tensor output is {rule['tensor_out']}",
      )
  for j, view in enumerate(entry["ins"]):
    if view["dtype"] not in (rule["tensor_in"], "i32", "f32"):
      raise PackageError("BAD_DTYPE", f"{path}.ins[{j}].dtype")


def _pipeline_module(name: str) -> Any:
  """Import a module from the shared production package (repo root on sys.path), so the
  C014 consumer and the build validate from ONE implementation. The absolute repo path
  keeps the CLI working from any cwd."""
  import importlib
  import sys

  repo = H.parents[1]
  if str(repo) not in sys.path:
    sys.path.insert(0, str(repo))
  return importlib.import_module(f"pipeline_validator.package.{name}")


def _check_vme_frame(entry: dict[str, Any], path: str, spec: dict[str, Any]) -> None:
  """A vme_frame entry uses the SHARED binding_ir static half (dtype, permission and
  actual_view): one rule set for the build, the Loader and this consumer. binding_ir's
  coded reject is translated into this consumer's PackageError with field and detail preserved."""
  try:
    binding_ir = _pipeline_module("binding_ir")
  except ImportError as exc:  # fail closed: an unverifiable entry is never accepted
    raise PackageError(
      "VME_VIEWS_MISMATCH", path, f"the shared vme_frame checker is unavailable ({exc})"
    ) from exc
  try:
    binding_ir.validate_vme_frame_views(entry, path, spec)
  except binding_ir.PackageError as exc:
    raise PackageError(exc.code, exc.field, exc.detail) from exc


def _policy_sha256(package: dict[str, Any], manifest: dict[str, Any], entry: dict[str, Any]) -> str:
  """The ACTUAL policy digest of this entry, computed by the ONE shared compiler
  (`vme_policy.policy_payload_for`, which never consults a pin and accepts no registry
  override). The package view names this very entry as the manifest's kernel record."""
  try:
    vme_policy = _pipeline_module("vme_policy")
  except ImportError as exc:  # fail closed: an unverifiable pin is never accepted
    raise PackageError(
      "POLICY_PIN_MISMATCH",
      "$.binding_manifest",
      f"the shared policy compiler is unavailable ({exc})",
    ) from exc
  view = {**package, "binding_manifest": {**manifest, "kernels": [entry]}}
  return vme_policy.policy_payload_for(view).policy_sha256()




def _check_policy_pin(
  entry: dict[str, Any],
  path: str,
  mtfiles: dict[str, Path],
  package: dict[str, Any],
  manifest: dict[str, Any],
) -> None:
  """The build-written policy pin of a vme_frame entry. Both digests are verified against
  their real sources: table_sha256 against the sealed table file the entry's mode_table
  resolves to, and policy_sha256 against the ACTUAL compiled policy stream (the same
  shared compiler the build and the Loader use)."""
  pin = entry.get("policy_pin")
  if pin is None:
    raise PackageError(
      "POLICY_PIN_MISMATCH",
      f"{path}.policy_pin",
      "a vme_frame entry carries the build-written policy pin; an unpinned package is never sealed",
    )
  pin_path = f"{path}.policy_pin"
  _need_fields(pin, ["table_sha256", "policy_sha256"], pin_path)
  for key in ("table_sha256", "policy_sha256"):
    if (
      not isinstance(pin[key], str)
      or len(pin[key]) != 64
      or any(c not in "0123456789abcdef" for c in pin[key])
    ):
      raise PackageError("BAD_HASH", f"{pin_path}.{key}")
  table_file = mtfiles.get(entry["mode_table"])
  if table_file is None:
    raise PackageError("MODE_TABLE_UNKNOWN", f"{path}.mode_table")
  if pin["table_sha256"] != hashlib.sha256(table_file.read_bytes()).hexdigest():
    raise PackageError(
      "POLICY_PIN_MISMATCH",
      f"{pin_path}.table_sha256",
      "not the digest of the sealed table file this kernel's mode_table names",
    )
  expected = _policy_sha256(package, manifest, entry)
  if pin["policy_sha256"] != expected:
    raise PackageError(
      "POLICY_PIN_MISMATCH",
      f"{pin_path}.policy_sha256",
      "the pinned policy is not the policy these sealed inputs compile to",
    )

def _check_native_entry(entry: dict[str, Any], path: str, image: dict[str, Any]) -> None:
  """The build-written native entry of a vme_frame kernel: ordered, non-overlapping, 4-byte aligned
  text-relative half-open instruction ranges derived from the image's asm-block symbols. Symbol
  agreement with the shipped ELF is the Loader's NATIVE_ENTRY_MISMATCH."""
  block = entry.get("native_entry")
  npath = f"{path}.native_entry"
  if not isinstance(block, dict) or set(block) != {"asm_ranges"}:
    raise PackageError("NATIVE_ENTRY_MISMATCH", npath, "a vme_frame entry carries {asm_ranges}")
  ranges = block["asm_ranges"]
  if not isinstance(ranges, list) or not ranges:
    raise PackageError("NATIVE_ENTRY_MISMATCH", f"{npath}.asm_ranges", "at least one asm block")
  previous_end = 0
  for index, item in enumerate(ranges):
    rpath = f"{npath}.asm_ranges[{index}]"
    if not isinstance(item, list) or len(item) != 2 or not all(_is_int(v) for v in item):
      raise PackageError("NATIVE_ENTRY_MISMATCH", rpath, "a range is a [begin, end) integer pair")
    begin, end = item
    if begin < 0 or end <= begin:
      raise PackageError("NATIVE_ENTRY_MISMATCH", rpath, "begin < end and both non-negative")
    if begin % 4 or end % 4:
      raise PackageError(
        "NATIVE_ENTRY_MISMATCH", rpath, "endpoints are 4-byte instruction boundaries (.option norvc)"
      )
    if begin < previous_end:
      raise PackageError(
        "NATIVE_ENTRY_MISMATCH", rpath, "ranges are ordered and non-overlapping in text order"
      )
    previous_end = end
  if previous_end > image["text_bytes"]:
    raise PackageError(
      "NATIVE_ENTRY_MISMATCH",
      f"{npath}.asm_ranges[-1][1]",
      f"range end {previous_end} is outside the {image['text_bytes']}-byte text",
    )
  for index, chain in enumerate(entry["region"]["chains"]):
    cid = chain.get("id") if isinstance(chain, dict) else None
    if not _is_int(cid) or not 0 <= cid <= 31:
      raise PackageError(
        "DECL_OPERAND_OUT_OF_DOMAIN",
        f"{path}.region.chains[{index}].id",
        f"chain id {cid!r} is not expressible by the 5-bit csrrwi uimm carrier",
      )


def _check_slot_pin(entry: dict[str, Any], path: str, spec: dict[str, Any]) -> None:
  """The build-written slot pin of a vme_frame entry: the frozen slot identity comes from
  the contract's own slot_program_id mapping, never a sidecar's claim. The freeze_sha256
  recompute against slot_freeze.json and the row-vs-package re-verification are the
  Loader's (it owns the sidecar); here the shape and the contract mapping are exact."""
  spin = entry.get("slot_pin")
  if spin is None:
    raise PackageError(
      "SLOT_PIN_MISMATCH",
      f"{path}.slot_pin",
      "a vme_frame entry carries the build-written slot pin; an unpinned package is never sealed",
    )
  spath = f"{path}.slot_pin"
  _need_fields(spin, ["slot", "program_id", "freeze_sha256"], spath)
  link = spec["scalar"]["linked_slot"]
  if spin["slot"] not in link["slot_names"]:
    raise PackageError("SLOT_NAME_UNKNOWN", f"{spath}.slot", f"{spin['slot']!r}")
  if spin["program_id"] != link["slot_program_id"][spin["slot"]]:
    raise PackageError(
      "SLOT_PIN_MISMATCH",
      f"{spath}.program_id",
      f"slot {spin['slot']!r} is program_id {link['slot_program_id'][spin['slot']]}",
    )
  if not _is_int(spin["program_id"]) or spin["program_id"] <= 0:
    raise PackageError("WRONG_TYPE", f"{spath}.program_id")
  if (
    not isinstance(spin["freeze_sha256"], str)
    or len(spin["freeze_sha256"]) != 64
    or any(c not in "0123456789abcdef" for c in spin["freeze_sha256"])
  ):
    raise PackageError("BAD_HASH", f"{spath}.freeze_sha256")


_DTYPE_BYTES = {"i32": 4, "f32": 4, "bf16": 2}


def _check_scalar_dtypes(entry: dict[str, Any], path: str, sspec: dict[str, Any]) -> None:
  """A scalar-class kernel reads and writes i32 views only (no tensor path at all)."""
  allowed = sspec["view_dtypes"]
  for side in ("ins", "outs"):
    for j, view in enumerate(entry[side]):
      if view["dtype"] not in allowed:
        raise PackageError(
          "SCALAR_VIEW_DTYPE", f"{path}.{side}[{j}].dtype", f"{view['dtype']!r}: scalar views are {allowed}"
        )


def _check_launch_descriptors(entry: dict[str, Any], path: str, sspec: dict[str, Any]) -> int:
  """The sealed launch-descriptor table every mfe_submit/wait operand indexes. Returns the table size."""
  spec = sspec["launch_descriptors"]
  table = entry["launch_descriptors"]
  tpath = f"{path}.launch_descriptors"
  if not isinstance(table, list) or not table:
    raise PackageError("BAD_DESCRIPTOR", tpath, "a scalar kernel declares its launch descriptors")
  views = {v["handle"]: (v, "ins") for v in entry["ins"]}
  views.update({v["handle"]: (v, "outs") for v in entry["outs"]})
  seen_directions: set[str] = set()
  for i, desc in enumerate(table):
    dpath = f"{tpath}[{i}]"
    _need_fields(desc, spec["required_fields"], dpath)
    if not _is_int(desc["index"]):
      raise PackageError("BAD_DESCRIPTOR", f"{dpath}.index", "index is a real integer")
    if spec.get("dense_index") is True and desc["index"] != i:
      raise PackageError(
        "BAD_DESCRIPTOR", f"{dpath}.index", f"index {desc['index']!r} must sit at position {i}"
      )
    direction = desc["direction"]
    if direction not in spec["directions"]:
      raise PackageError("BAD_DESCRIPTOR", f"{dpath}.direction", f"{direction!r}")
    seen_directions.add(direction)
    handle = desc["handle"]
    want_side = "ins" if direction == spec["directions"][0] else "outs"
    got = views.get(handle) if isinstance(handle, str) else None
    if got is None or got[1] != want_side:
      raise PackageError(
        "BAD_DESCRIPTOR",
        f"{dpath}.handle",
        f"{handle!r} must name a declared {want_side} view",
      )
    view, _ = got
    if direction == spec["directions"][0] and view["permission"] != "r":
      raise PackageError(
        "BAD_DESCRIPTOR", f"{dpath}.handle", f"{handle!r}: a load source is a read-only view"
      )
    if direction != spec["directions"][0] and view["permission"] == "r":
      raise PackageError(
        "BAD_DESCRIPTOR", f"{dpath}.handle", f"{handle!r}: a store target is a writable view"
      )
    if not _is_int(desc["bytes"]) or desc["bytes"] <= 0:
      raise PackageError("BAD_DESCRIPTOR", f"{dpath}.bytes")
    for key in ("slot_offset", "frame_offset"):
      if not _is_int(desc[key]) or desc[key] < 0:
        raise PackageError("BAD_DESCRIPTOR", f"{dpath}.{key}")
    if spec.get("alignment") == "element":
      width = _DTYPE_BYTES.get(view["dtype"], 1)
      for key in ("bytes", "slot_offset", "frame_offset"):
        if desc[key] % width:
          raise PackageError(
            "BAD_DESCRIPTOR", f"{dpath}.{key}", "offsets and length are whole elements of the view dtype"
          )
    extent = _view_slot_extent(view)
    if desc["slot_offset"] + desc["bytes"] > extent:
      raise PackageError(
        "BAD_DESCRIPTOR",
        f"{dpath}.slot_offset",
        "slot_offset+bytes exceeds the declared view extent",
      )
  need = spec.get("min_per_direction")
  if need:
    for direction in spec["directions"]:
      if sum(1 for d in table if d["direction"] == direction) < need:
        raise PackageError(
          "BAD_DESCRIPTOR", tpath, f"at least {need} '{direction}' descriptor(s) required"
        )
  return len(table)

def _check_linked_slot(
  entry: dict[str, Any], path: str, sspec: dict[str, Any], image: dict[str, Any]
) -> None:
  """The build-written fixed linked placement, sealed inside the binding entry: it must agree with the
  package's own image (entry, link_layout, bytes digest) and name a registered slot identity."""
  spec = sspec["linked_slot"]
  link = entry["linked_slot"]
  lpath = f"{path}.linked_slot"
  _need_fields(link, spec["required_fields"], lpath)
  if link["slot"] not in spec["slot_names"]:
    raise PackageError("SLOT_NAME_UNKNOWN", f"{lpath}.slot", f"{link['slot']!r}")
  if link["program_id"] != spec["slot_program_id"][link["slot"]]:
    raise PackageError(
      "SLOT_IDENTITY_MISMATCH",
      f"{lpath}.program_id",
      f"slot {link['slot']!r} is program_id {spec['slot_program_id'][link['slot']]}",
    )
  if not _is_int(link["program_id"]) or link["program_id"] <= 0:
    raise PackageError("WRONG_TYPE", f"{lpath}.program_id")
  layout = image["link_layout"]
  pairs = (
    ("entry", image["entry"]),
    ("text_base", layout["text_base"]),
    ("text_bytes", layout["text_bytes"]),
    ("data_base", layout["data_base"]),
    ("data_bytes", layout["data_bytes"]),
    ("image_sha256", image["bytes_sha256"]),
  )
  for key, want in pairs:
    if link[key] != want:
      raise PackageError(
        "SLOT_LAYOUT_MISMATCH",
        f"{lpath}.{key}",
        f"{link[key]!r} != this package's image {want!r}",
      )
  if (
    not isinstance(link["freeze_sha256"], str)
    or len(link["freeze_sha256"]) != 64
    or any(c not in "0123456789abcdef" for c in link["freeze_sha256"])
  ):
    raise PackageError("BAD_HASH", f"{lpath}.freeze_sha256")


def _view_slot_extent(view: dict[str, Any]) -> int:
  """The L2-side byte span a descriptor may address: the declared rvv input window when present,
  else the view's logical extent."""
  window = view.get("window_bytes")
  if _is_int(window):
    return window
  return _DTYPE_BYTES.get(view["dtype"], 1) * math.prod(view["shape"])


def _check_rvv_views(entry: dict[str, Any], path: str, rspec: dict[str, Any], family: str) -> None:
  """binding_manifest.rvv (C049 reopen), authored half: every view matches the family signature
  exactly (dtype, permission, shape with one bound N, handle, actual_view, optional input window)."""
  signature = rspec["signatures"][family]
  error = "RVV_SIGNATURE_MISMATCH"
  bound: dict[str, int] = {}
  for side in ("ins", "outs"):
    views = entry[side]
    want_shapes = signature[side]
    if len(views) != len(want_shapes):
      raise PackageError(
        error, f"{path}.{side}", f"the {family} operator takes {len(want_shapes)} view(s), got {len(views)}"
      )
    offset = 0 if side == "ins" else len(entry["ins"])
    for j, (view, want) in enumerate(zip(views, want_shapes)):
      vpath = f"{path}.{side}[{j}]"
      if view["dtype"] not in rspec["view_dtypes"]:
        raise PackageError(error, f"{vpath}.dtype", f"an rvv kernel's tensors are {rspec['view_dtypes']}")
      if view["permission"] != ("r" if side == "ins" else "w"):
        raise PackageError(error, f"{vpath}.permission")
      if view["actual_view"] != f"l1:{offset + j}":
        raise PackageError(
          error, f"{vpath}.actual_view", f"an rvv kernel names its Frame buffer l1:{offset + j}"
        )
      shape = view["shape"]
      if len(shape) != len(want):
        raise PackageError(error, f"{vpath}.shape", f"rank {len(want)} for the {family} operator")
      for dim, template in zip(shape, want):
        if template in ("N", "T"):
          if template in bound and dim != bound[template]:
            raise PackageError(
              error, f"{vpath}.shape", f"{template} binds once per entry: {dim} != {bound[template]}"
            )
          bound[template] = dim
        elif dim != template:
          raise PackageError(error, f"{vpath}.shape", f"{dim} != {template}")
      if "window_bytes" in view:
        if side != "ins":
          raise PackageError("UNKNOWN_FIELD", f"{vpath}.window_bytes", "an input window only")
        width = _DTYPE_BYTES[view["dtype"]]
        window = view["window_bytes"]
        if not _is_int(window) or window != width * math.prod(shape):
          raise PackageError(
            error,
            f"{vpath}.window_bytes",
            "when present it equals the logical extent exactly (no pads travel with the package)",
          )
  if "N" not in bound:
    raise PackageError(error, f"{path}.ins", "the family signature binds N")
  handles = rspec["handles"]
  want_handles = handles["ins_two"] if len(entry["ins"]) == 2 else handles["ins_one"]
  if [v["handle"] for v in entry["ins"]] != list(want_handles):
    raise PackageError(error, f"{path}.ins", f"handles are exactly {list(want_handles)}")
  if [v["handle"] for v in entry["outs"]] != list(handles["outs"]):
    raise PackageError(error, f"{path}.outs", f"handles are exactly {list(handles['outs'])}")


def _check_equation(entry: dict[str, Any], path: str, rspec: dict[str, Any], family: str) -> None:
  """binding_manifest.rvv.equations (C049): the sealed string equals the canonical family string
  byte for byte; shapes live in the views, never in the equation."""
  canonical = rspec["equations"][family]
  got = entry["equation"]
  if not isinstance(got, str) or got != canonical:
    raise PackageError(
      "EQUATION_MISMATCH", f"{path}.equation", f"must equal the canonical {family} equation {canonical!r}"
    )


def _check_table_source(entry: dict[str, Any], path: str, rspec: dict[str, Any], family: str) -> None:
  """binding_manifest.rvv.table_source (C049), authored half: rope's pinned BF16 table is
  self-consistent (format, hex form, digest, byte count) and covers exactly the b view."""
  spec = rspec["table_source"]
  if family not in spec["required_for_family"]:
    return  # presence on any other family is already rejected by the entry's allowed field set
  source = entry["table_source"]
  tpath = f"{path}.table_source"
  _need_fields(source, spec["required_fields"], tpath)
  if source["format"] != spec["format"]:
    raise PackageError(
      "TABLE_SOURCE_FORMAT", f"{tpath}.format", f"{source['format']!r} != {spec['format']!r}"
    )
  if not isinstance(source["origin"], str) or not source["origin"].strip():
    raise PackageError("WRONG_TYPE", f"{tpath}.origin", "names the pinned oracle source")
  blob = source["bytes_hex"]
  bad_hex = not isinstance(blob, str) or not blob or len(blob) % 2
  if bad_hex or any(c not in "0123456789abcdef" for c in blob):
    raise PackageError("TABLE_SOURCE_HEX", f"{tpath}.bytes_hex", "non-empty lowercase hex bytes")
  raw = bytes.fromhex(blob)
  if not _is_hex64(source["sha256"]):
    raise PackageError("BAD_HASH", f"{tpath}.sha256")
  if hashlib.sha256(raw).hexdigest() != source["sha256"]:
    raise PackageError("TABLE_SOURCE_DIGEST", f"{tpath}.sha256", "not the digest of bytes_hex")
  table_view = entry["ins"][1]
  want = _DTYPE_BYTES[table_view["dtype"]] * math.prod(table_view["shape"])
  if len(raw) != want:
    raise PackageError(
      "TABLE_SOURCE_SHAPE", f"{tpath}.bytes_hex", f"{len(raw)} bytes != the {want}-byte ins[1] view"
    )


def _check_approximation(entry: dict[str, Any], path: str, rspec: dict[str, Any], family: str) -> None:
  """binding_manifest.rvv.approximation (C050): deterministic exp params and error bound."""
  spec = rspec["approximation"]
  if family not in spec["required_for_family"]:
    return
  approx = entry["approximation"]
  apath = f"{path}.approximation"
  _need_fields(approx, spec["required_fields"], apath)
  _need_fields(approx["max_abs_error"], ["numerator", "denominator"], f"{apath}.max_abs_error")
  for key in ("algorithm", "z_floor_f32_hex", "scale_f32_hex", "squarings", "coefficients_f32_hex"):
    if approx[key] != spec[key] or (key == "squarings" and not _is_int(approx[key])):
      raise PackageError("APPROXIMATION_MISMATCH", f"{apath}.{key}", f"{approx[key]!r} != {spec[key]!r}")
  err_bound = approx["max_abs_error"]
  for key in ("numerator", "denominator"):
    if not _is_int(err_bound[key]) or err_bound[key] != spec["max_abs_error"][key]:
      raise PackageError(
        "APPROXIMATION_MISMATCH",
        f"{apath}.max_abs_error.{key}",
        f"{err_bound[key]!r} != {spec['max_abs_error'][key]!r}",
      )


def _check_reduction_bounds(entry: dict[str, Any], path: str, rspec: dict[str, Any], family: str) -> None:
  """binding_manifest.rvv.reduction_bounds (C050): sequence bound, window, domain and init."""
  spec = rspec["reduction_bounds"]
  if family not in spec["required_for_family"]:
    return
  rb = entry["reduction_bounds"]
  bpath = f"{path}.reduction_bounds"
  _need_fields(rb, spec["required_fields"], bpath)
  _need_fields(rb["domain"], ["x_min_bf16_hex", "x_max_bf16_hex"], f"{bpath}.domain")
  want_init = spec["initial_state_by_family"][family]
  _need_fields(rb["initial_state"], list(want_init), f"{bpath}.initial_state")
  for key in ("max_sequence_len", "state_window"):
    if not _is_int(rb[key]) or rb[key] != spec[key]:
      raise PackageError("REDUCTION_BOUNDS_MISMATCH", f"{bpath}.{key}", f"{rb[key]!r} != {spec[key]!r}")
  for key in ("x_min_bf16_hex", "x_max_bf16_hex"):
    if rb["domain"][key] != spec["domain"][key]:
      raise PackageError(
        "REDUCTION_BOUNDS_MISMATCH",
        f"{bpath}.domain.{key}",
        f"{rb['domain'][key]!r} != {spec['domain'][key]!r}",
      )
  for key, want_val in want_init.items():
    got_val = rb["initial_state"][key]
    if got_val != want_val or (type(want_val) is int and not _is_int(got_val)):
      raise PackageError(
        "REDUCTION_BOUNDS_MISMATCH", f"{bpath}.initial_state.{key}", f"{got_val!r} != {want_val!r}"
      )
  n_val = entry["ins"][0]["shape"][0]
  if n_val > rb["max_sequence_len"]:
    raise PackageError(
      "REDUCTION_BOUNDS_MISMATCH",
      f"{path}.ins[0].shape",
      f"N={n_val} exceeds max_sequence_len={rb['max_sequence_len']}",
    )


def _check_recurrence_bounds(entry: dict[str, Any], path: str, rspec: dict[str, Any], family: str) -> None:
  """binding_manifest.rvv.recurrence_bounds (C051): step bound, state window, init, domain & FP ops."""
  spec = rspec["recurrence_bounds"]
  if family not in spec["required_for_family"]:
    return
  want = spec["by_family"][family]
  rb = entry["recurrence_bounds"]
  bpath = f"{path}.recurrence_bounds"
  _need_fields(rb, spec["required_fields"], bpath)
  _need_fields(rb["domain"], list(want["domain"]), f"{bpath}.domain")
  _need_fields(rb["initial_state"], list(want["initial_state"]), f"{bpath}.initial_state")
  _need_fields(rb["fp_ops_per_step"], list(want["fp_ops_per_step"]), f"{bpath}.fp_ops_per_step")
  for key in ("max_steps", "state_window"):
    if not _is_int(rb[key]) or rb[key] != want[key]:
      raise PackageError("RECURRENCE_BOUNDS_MISMATCH", f"{bpath}.{key}", f"{rb[key]!r} != {want[key]!r}")
  if rb["reassociation"] != want["reassociation"]:
    raise PackageError(
      "RECURRENCE_BOUNDS_MISMATCH",
      f"{bpath}.reassociation",
      f"{rb['reassociation']!r} != {want['reassociation']!r}",
    )
  for key, want_val in want["domain"].items():
    if rb["domain"][key] != want_val:
      raise PackageError(
        "RECURRENCE_BOUNDS_MISMATCH",
        f"{bpath}.domain.{key}",
        f"{rb['domain'][key]!r} != {want_val!r}",
      )
  for key, want_val in want["initial_state"].items():
    if rb["initial_state"][key] != want_val:
      raise PackageError(
        "RECURRENCE_BOUNDS_MISMATCH",
        f"{bpath}.initial_state.{key}",
        f"{rb['initial_state'][key]!r} != {want_val!r}",
      )
  for key, want_val in want["fp_ops_per_step"].items():
    got_val = rb["fp_ops_per_step"][key]
    if not _is_int(got_val) or got_val != want_val:
      raise PackageError(
        "RECURRENCE_BOUNDS_MISMATCH",
        f"{bpath}.fp_ops_per_step.{key}",
        f"{got_val!r} != {want_val!r}",
      )
  t_val, n_val = entry["ins"][0]["shape"][0], entry["ins"][0]["shape"][1]
  if t_val > rb["max_steps"]:
    raise PackageError(
      "RECURRENCE_BOUNDS_MISMATCH",
      f"{path}.ins[0].shape",
      f"T={t_val} exceeds max_steps={rb['max_steps']}",
    )
  if n_val > rb["state_window"]:
    raise PackageError(
      "RECURRENCE_BOUNDS_MISMATCH",
      f"{path}.ins[0].shape",
      f"N={n_val} exceeds state_window={rb['state_window']}",
    )


def _check_instruction_coverage(entry: dict[str, Any], path: str, rspec: dict[str, Any]) -> None:
  """binding_manifest.rvv.instruction_coverage (C049), authored half: the build-written pin names
  the class-table projection digest and the exact decoded instruction count."""
  spec = rspec["instruction_coverage"]
  pin = entry["instruction_coverage"]
  ppath = f"{path}.instruction_coverage"
  _need_fields(pin, spec["required_fields"], ppath)
  if not _is_hex64(pin["table_sha256"]):
    raise PackageError("BAD_HASH", f"{ppath}.table_sha256")
  if not _is_int(pin["instruction_count"]) or pin["instruction_count"] <= 0:
    raise PackageError("WRONG_TYPE", f"{ppath}.instruction_count", "a positive decoded count")


def _check_initial(initial: Any, path: str, spec: dict[str, Any], kclass: str) -> None:
  _need_fields(initial, ["method"], f"{path}.initial", allowed=["method", "note"])
  if kclass in ("scalar", "rvv"):
    if initial["method"] != spec[kclass]["initial_method"]:
      raise PackageError(
        "BAD_INITIAL", f"{path}.initial.method", f"a {kclass} kernel seeds nothing ({initial['method']!r})"
      )
    return
  if initial["method"] not in spec["initial"]["methods"]:
    raise PackageError(
      "BAD_INITIAL",
      f"{path}.initial.method",
      f"{initial['method']!r}: a seed is one of {spec['initial']['methods']}",
    )


def _check_scratch(scratch: Any, path: str, spec: dict[str, Any]) -> None:
  if not isinstance(scratch, list):
    raise PackageError("WRONG_TYPE", f"{path}.scratch")
  for j, item in enumerate(scratch):
    _need_fields(item, spec["scratch"]["required_fields"], f"{path}.scratch[{j}]")
    if not _is_int(item["bytes"]) or item["bytes"] <= 0:
      raise PackageError("BAD_SCRATCH", f"{path}.scratch[{j}].bytes")
    if item["bound_source"] not in spec["scratch"]["bound_source_values"]:
      raise PackageError(
        "BOUND_NOT_STATIC",
        f"{path}.scratch[{j}].bound_source",
        f"{item['bound_source']!r}: a measured peak is evidence, not a bound",
      )


def _check_events(events: Any, path: str, spec: dict[str, Any], seen: set[str]) -> None:
  _need_fields(
    events,
    spec["events"]["required"],
    f"{path}.events",
    allowed=spec["events"]["required"] + spec["events"]["optional"],
  )
  names: list[str] = []
  for key, value in events.items():
    if not isinstance(value, str) or not value.strip():
      raise PackageError("WRONG_TYPE", f"{path}.events.{key}")
    names.append(value)
  if len(names) != len(set(names)):
    raise PackageError("DUPLICATE_EVENT", f"{path}.events", "event names are unique within a Context")
  for name in names:
    if name in seen:
      raise PackageError("DUPLICATE_EVENT", f"{path}.events", f"{name!r} is already used by another kernel")
    seen.add(name)


def _check_mode_table(
  entry: dict[str, Any],
  path: str,
  reg: dict[str, Any],
  mtables: dict[str, Any],
  spec: dict[str, Any],
  kclass: str,
) -> None:
  mode = entry["mode_table"]
  if kclass in ("scalar", "rvv"):
    if mode != spec[kclass]["mode_table"]:
      raise PackageError(
        "MODE_TABLE_MISMATCH", f"{path}.mode_table", f"a {kclass} kernel has no mode table ({mode!r})"
      )
    return
  if mode != reg["mode_table"]:
    raise PackageError(
      "MODE_TABLE_MISMATCH", f"{path}.mode_table", f"{mode!r} is not the table sealed for {reg['id']}"
    )
  if mode not in mtables:
    raise PackageError("MODE_TABLE_UNKNOWN", f"{path}.mode_table", f"{mode!r}")


def _check_region(region: Any, path: str, abi: dict[str, Any], kclass: str) -> None:
  _need_fields(region, ["start", "end", "chains"], f"{path}.region")
  if kclass in ("scalar", "rvv"):
    if region["start"] is not False or region["end"] is not False or region["chains"] != []:
      raise PackageError(
        "RVV_REGION_FORBIDDEN" if kclass == "rvv" else "SCALAR_REGION_FORBIDDEN",
        f"{path}.region",
        f"a {kclass} kernel declares no VME region: {{start: false, end: false, chains: []}}",
      )
    return
  if region["start"] is not True or region["end"] is not True:
    raise PackageError("REGION_BOUNDS_MISSING", f"{path}.region", "START and END must both be declared")
  chains = region["chains"]
  if not isinstance(chains, list):
    raise PackageError("WRONG_TYPE", f"{path}.region.chains")
  kinds = set(abi["declaration"]["kinds"])
  for j, chain in enumerate(chains):
    _need_fields(chain, ["id", "steps"], f"{path}.region.chains[{j}]")
    steps = chain["steps"]
    if not isinstance(steps, list) or any(s not in kinds for s in steps):
      raise PackageError(
        "BAD_CHAIN_KIND", f"{path}.region.chains[{j}].steps", "every step must be an ABI declaration kind"
      )
    if not steps or steps[0] != "CHAIN_FIRST":
      raise PackageError("CHAIN_WITHOUT_FIRST", f"{path}.region.chains[{j}]")
    if steps.count("CHAIN_FIRST") != 1:
      raise PackageError("DUPLICATE_FIRST", f"{path}.region.chains[{j}]")
    if steps[-1] != "CHAIN_FINAL" or steps.count("CHAIN_FINAL") != 1:
      raise PackageError("CHAIN_WITHOUT_FINAL", f"{path}.region.chains[{j}]")


def _check_helpers(
  helpers: Any, path: str, contract: dict[str, Any], csr_names: set[str], kclass: str, desc_count: int
) -> None:
  spec = contract["helpers"]
  if not isinstance(helpers, list):
    raise PackageError("WRONG_TYPE", f"{path}.helpers")
  registered = {h["name"]: h for h in spec["registered"]}
  scalar_names = set(contract["binding_manifest"]["scalar"]["helpers_exact"])
  for j, helper in enumerate(helpers):
    hp = f"{path}.helpers[{j}]"
    _need_fields(helper, spec["entry_required_fields"], hp)
    reg = registered.get(helper["name"])
    if reg is None:
      raise PackageError("UNDECLARED_HELPER", f"{hp}.name", f"{helper['name']!r} cannot be called")
    if helper["csr"] != reg["csr"] or helper["csr"] not in csr_names:
      raise PackageError(
        "HELPER_CSR_MISMATCH", f"{hp}.csr", "a CSR is referenced by its generated logical name only"
      )
    if (
      not isinstance(helper["csr"], str)
      or helper["csr"].startswith(("0x", "0X"))
      or helper["csr"].isdigit()
    ):
      raise PackageError("HAND_WRITTEN_ADDRESS", f"{hp}.csr")
    if helper["barrier"] not in spec["barrier_kinds"]:
      raise PackageError(
        "BAD_BARRIER",
        f"{hp}.barrier",
        f"{helper['barrier']!r}: a helper needs a compiler-reordering barrier",
      )
    if not isinstance(helper["observable"], str) or not helper["observable"].strip():
      raise PackageError(
        "MISSING_OBSERVABLE", f"{hp}.observable", "a helper must state what it makes observable"
      )
  if kclass in ("scalar", "rvv"):
    if {h["name"] for h in helpers} != scalar_names:
      raise PackageError(
        "SCALAR_HELPER_SET",
        f"{path}.helpers",
        f"a {kclass} kernel's helper names are exactly {sorted(scalar_names)}",
      )
    _check_scalar_operands(helpers, path, desc_count, contract["binding_manifest"]["scalar"])
  elif any(h["name"] in scalar_names for h in helpers):
    raise PackageError(
      "HELPER_WRONG_CLASS", f"{path}.helpers", "a scalar helper cannot be called from a VME entry"
    )


def _check_scalar_operands(
  helpers: list[Any], path: str, desc_count: int, sspec: dict[str, Any]
) -> None:
  """Each scalar helper's params object carries exactly the operand the ABI resolves."""
  operand = sspec["helper_operand"]
  seen_unique: dict[str, set[Any]] = {}
  for j, helper in enumerate(helpers):
    hp = f"{path}.helpers[{j}]"
    rules = operand[helper["name"]]
    params = helper["params"]
    field = rules["field"]
    if not isinstance(params, dict) or set(params) != {field}:
      raise PackageError(
        "BAD_HELPER_OPERAND", f"{hp}.params", f"{helper['name']} takes exactly {{{field!r}}}"
      )
    value = params[field]
    if rules.get("from") is not None:
      if not _is_int(value) or value < 0 or value >= desc_count:
        raise PackageError(
          "DESCRIPTOR_UNKNOWN",
          f"{hp}.params.{field}",
          f"index {value!r} resolves into launch_descriptors ({desc_count} entries)",
        )
    elif not _is_int(value) or value not in rules["values"]:
      raise PackageError(
        "BAD_HELPER_OPERAND",
        f"{hp}.params.{field}",
        f"{value!r} not in {rules['values']}",
      )
    if rules.get("unique_per_entry") is True:
      seen = seen_unique.setdefault(helper["name"], set())
      if value in seen:
        raise PackageError("DUPLICATE_OPERAND", f"{hp}.params.{field}", f"{value!r} already used")
      seen.add(value)
  submits = {h["params"]["index"] for h in helpers if h["name"] == "mfe_submit"}
  waits = {h["params"]["index"] for h in helpers if h["name"] == "wait"}
  submitted = sum(1 for h in helpers if h["name"] == "mfe_submit")
  waited = sum(1 for h in helpers if h["name"] == "wait")
  if (
    submitted != desc_count
    or waited != desc_count
    or submits != waits
    or submits != set(range(desc_count))
  ):
    raise PackageError(
      "DESCRIPTOR_UNKNOWN",
      f"{path}.helpers",
      "every launch_descriptors index is submitted and waited exactly once",
    )
  phases = {h["params"]["phase"] for h in helpers if h["name"] == "signal_phase"}
  if phases != set(operand["signal_phase"]["values"]):
    raise PackageError(
      "BAD_HELPER_OPERAND",
      f"{path}.helpers",
      f"signal_phase must cover exactly {operand['signal_phase']['values']}",
    )
  if sum(1 for h in helpers if h["name"] == "task_ret") != 1:
    raise PackageError(
      "SCALAR_HELPER_SET", f"{path}.helpers", "exactly one task_ret retires the task"
    )


def _check_resources(package: dict[str, Any], contract: dict[str, Any]) -> None:
  rm = package["resource_manifest"]
  _need_fields(
    rm,
    ["text_bytes", "static_data_bytes", "stack_bytes", "scratch_bytes", "bound_source"],
    "$.resource_manifest",
  )
  for key in ("text_bytes", "static_data_bytes", "stack_bytes", "scratch_bytes"):
    if not _is_int(rm[key]) or rm[key] < 0:
      raise PackageError("WRONG_TYPE", f"$.resource_manifest.{key}")
  if rm["bound_source"] != "static_analysis":
    raise PackageError(
      "BOUND_NOT_STATIC", "$.resource_manifest.bound_source", "only bounded static analysis is a bound"
    )
  if rm["text_bytes"] != package["image"]["text_bytes"]:
    raise PackageError(
      "TEXT_BYTES_DISAGREE", "$.resource_manifest.text_bytes", "must equal the real image length"
    )
  caps = contract["image"]["capacities"]
  if rm["stack_bytes"] > caps["dtcm_bytes"]["value"]:
    raise PackageError("STACK_EXCEEDS_CAPACITY", "$.resource_manifest.stack_bytes")
  tf = package["target_fingerprint"]
  _need_fields(
    tf,
    ["tensor_input_bytes", "accumulator_bytes", "tensor_output_bytes", "rvv_vlen", "context_count"],
    "$.target_fingerprint",
  )
  if (tf["tensor_input_bytes"], tf["accumulator_bytes"], tf["tensor_output_bytes"]) != (2, 4, 2):
    raise PackageError(
      "TARGET_DTYPE_MISMATCH", "$.target_fingerprint", "BF16 in, FP32 accumulator, BF16 out"
    )
  for key in ("rvv_vlen", "context_count"):
    if not _is_int(tf[key]) or tf[key] <= 0:
      raise PackageError("WRONG_TYPE", f"$.target_fingerprint.{key}")


def _check_patch_mask(mask: Any, contract: dict[str, Any], manifest: dict[str, Any]) -> None:
  spec = contract["patch_mask"]
  if not isinstance(mask, list):
    raise PackageError("WRONG_TYPE", "$.patch_mask")
  fields: set[str] = set()
  for j, item in enumerate(mask):
    _need_fields(item, spec["required_fields"], f"$.patch_mask[{j}]")
    if item["layer"] not in spec["layers"]:
      raise PackageError("BAD_PATCH_LAYER", f"$.patch_mask[{j}].layer", f"{item['layer']!r}")
    if item["field"] in fields:
      raise PackageError("DUPLICATE_PATCH_FIELD", f"$.patch_mask[{j}].field")
    fields.add(item["field"])


def patch_allowed(package: dict[str, Any], field: str, layer: str) -> None:
  """A field absent from patch_mask is never modified; the declared layer is the only one allowed."""
  for item in package["patch_mask"]:
    if item["field"] == field:
      if item["layer"] != layer:
        raise PackageError(
          "PATCH_WRONG_LAYER", field, f"declared for {item['layer']!r}, attempted by {layer!r}"
        )
      return
  raise PackageError("PATCH_UNDECLARED", field, "a field not in patch_mask is never modified at run time")


def load(text: str, contract: dict[str, Any]) -> dict[str, Any]:
  """Read-only load: strict parse, full validation, hash check. The Loader repairs nothing."""
  package = parse_strict(text)
  validate_package(package, contract)
  return package  # type: ignore[no-any-return]


def residency_reuse_allowed(references: int, invalidation_acked: bool) -> None:
  """A slot is reusable only at zero references AND after the invalidation ACK."""
  if references != 0:
    raise PackageError("SLOT_IN_USE", "slot", f"{references} references")
  if not invalidation_acked:
    raise PackageError("INVALIDATION_NOT_ACKED", "slot")


def layouts_coexist(a: dict[str, Any], b: dict[str, Any]) -> None:
  """Two fixed pre-linked images may coexist only if their address ranges are disjoint."""
  la, lb = a["image"]["link_layout"], b["image"]["link_layout"]
  ra = [(la["text_base"], la["text_bytes"]), (la["data_base"], la["data_bytes"])]
  rb = [(lb["text_base"], lb["text_bytes"]), (lb["data_base"], lb["data_bytes"])]
  for sa, na in ra:
    for sb, nb in rb:
      if sa < sb + nb and sb < sa + na:
        raise PackageError("IMAGES_OVERLAP", "image.link_layout", f"[{sa:#x},+{na}) vs [{sb:#x},+{nb})")
