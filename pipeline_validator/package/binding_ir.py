"""cn_package/v1 strict codec and structural validation (C037 / W5-01).

The rules come from ``hardware/coral_nexus/protocol/w5_package.contract.yaml`` (C014, sealed in G1) and
are read from it at import time, so this module holds no second copy of a capacity, a version or a
whitelist. A package is a plain JSON object; nothing here guesses a field: an unknown, missing, duplicated
or non-finite value is rejected and the error names the field path.

Layering: this module checks the package *as data*. Hashing and sealing are ``seal.py``; reading a sealed
file back is ``loader.py``. The C014 reference consumer under ``hardware/coral_nexus/scripts/lib`` is NOT
imported; the contract tests use it as an independent cross-check of this implementation.
"""

from __future__ import annotations

import hashlib
import json
import math
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

REPO = Path(__file__).resolve().parents[2]
H = REPO / "hardware/coral_nexus"  # the base every contract file reference is relative to
PROTOCOL = H / "protocol"
CONTRACT_PATH = PROTOCOL / "w5_package.contract.yaml"
CSR_NAMES_PATH = PROTOCOL / "csr_name_map.yaml"
ABI_PATH = PROTOCOL / "w3_vme_decl_abi_v1.json"
TABLES_PATH = PROTOCOL / "w3_vme_mode_tables_v1.json"
PROFILE_PATH = PROTOCOL / "w3_numeric_profile_v1.yaml"

PACKAGE_SCHEMA = "cn_package/v1"


class PackageError(Exception):
  """A coded rejection. ``code`` is stable and ``field`` is the JSON path of the offending value."""

  def __init__(self, code: str, field: str, detail: str = "") -> None:
    super().__init__(f"{code} at {field}" + (f": {detail}" if detail else ""))
    self.code = code
    self.field = field
    self.detail = detail


@lru_cache(maxsize=1)
def contract() -> dict[str, Any]:
  loaded = yaml.safe_load(CONTRACT_PATH.read_text())
  if not isinstance(loaded, dict) or loaded.get("version") != 1:
    raise PackageError("BAD_CONTRACT", str(CONTRACT_PATH), "w5_package.contract.yaml is unreadable")
  return loaded


@lru_cache(maxsize=1)
def _mode_catalog() -> tuple[dict[str, Any], dict[str, dict[str, str]]]:
  spec = contract()["binding_manifest"]["mode_table"]
  # The effective table set is the UNION of the contract's ref and additional_refs (the C048
  # reopen's separately sealed templates); every ref is hardware/coral_nexus-relative, exactly as
  # the contract writes it, with no existence-based fallback.
  tables: dict[str, Any] = {}
  sources: dict[str, dict[str, str]] = {}
  for ref in [spec["ref"], *spec.get("additional_refs", [])]:
    path = H / ref
    raw = path.read_bytes()
    loaded = parse_strict(raw.decode("utf-8"))
    if not isinstance(loaded, dict) or loaded.get("schema") != "cn_vme_mode_tables/v1":
      raise PackageError("MODE_TABLE_FILE_SCHEMA", ref)
    digest = hashlib.sha256(raw).hexdigest()
    for name, table in loaded.items():
      if name in ("schema", "status", "abi", "numeric_profile", "provenance"):
        continue
      if name in tables:
        raise PackageError("MODE_TABLE_DUPLICATED", str(path), f"{name!r} in two table files")
      tables[name] = table
      sources[name] = {"file": ref, "sha256": digest}
  return tables, sources


@lru_cache(maxsize=1)
def _references() -> tuple[dict[str, Any], dict[str, Any], set[str], dict[str, Any]]:
  abi = json.loads(ABI_PATH.read_text())
  names = {d["name"] for d in yaml.safe_load(CSR_NAMES_PATH.read_text())["declared"]}
  return abi, _mode_catalog()[0], names, yaml.safe_load(PROFILE_PATH.read_text())


def mode_table_sources() -> dict[str, dict[str, str]]:
  """The sealed file and its sha256 each known table name lives in (the policy pin's authority)."""
  return _mode_catalog()[1]


def kernel_registration(kernel_id: str) -> dict[str, Any] | None:
  """The contract's registration row of a kernel id, or None when the id is not registered."""
  spec = contract()["binding_manifest"]
  for row in spec["supported_kernels"]:
    if row["id"] == kernel_id:
      return row
  return None


def mode_tables() -> dict[str, Any]:
  """The sealed mode-table set: the union of the contract's ref and additional_refs."""
  return _references()[1]


def canonical_equations() -> dict[str, str]:
  """The canonical per-operator equation strings (``binding_manifest.rvv.equations`` is the
  authority; builders and validators read them from here, never from a second copy)."""
  return dict(contract()["binding_manifest"]["rvv"]["equations"])


def canonical_approximation() -> dict[str, Any]:
  """The canonical softmax/softmax_online exp approximation parameters from ``binding_manifest.rvv``."""
  spec = contract()["binding_manifest"]["rvv"]["approximation"]
  return {
    "algorithm": spec["algorithm"],
    "z_floor_f32_hex": spec["z_floor_f32_hex"],
    "scale_f32_hex": spec["scale_f32_hex"],
    "squarings": spec["squarings"],
    "coefficients_f32_hex": list(spec["coefficients_f32_hex"]),
    "max_abs_error": dict(spec["max_abs_error"]),
  }


def canonical_reduction_bounds(family: str) -> dict[str, Any]:
  """The canonical reduction_bounds object for softmax/softmax_online/norm from ``binding_manifest.rvv``."""
  spec = contract()["binding_manifest"]["rvv"]["reduction_bounds"]
  return {
    "max_sequence_len": spec["max_sequence_len"],
    "state_window": spec["state_window"],
    "domain": dict(spec["domain"]),
    "initial_state": dict(spec["initial_state_by_family"][family]),
  }


def canonical_recurrence_bounds(family: str) -> dict[str, Any]:
  """The canonical recurrence_bounds object for recurrence/scan from ``binding_manifest.rvv``."""
  spec = contract()["binding_manifest"]["rvv"]["recurrence_bounds"]["by_family"][family]
  return {
    "max_steps": spec["max_steps"],
    "state_window": spec["state_window"],
    "reassociation": spec["reassociation"],
    "domain": dict(spec["domain"]),
    "initial_state": dict(spec["initial_state"]),
    "fp_ops_per_step": dict(spec["fp_ops_per_step"]),
  }


# ---------------------------------------------------------------------------------------------------
# strict JSON
# ---------------------------------------------------------------------------------------------------
def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
  out: dict[str, Any] = {}
  for key, value in pairs:
    if key in out:
      raise PackageError("DUPLICATE_KEY", f"$.{key}", "a JSON object may not repeat a key")
    out[key] = value
  return out


def _reject_constant(token: str) -> Any:
  raise PackageError("NON_FINITE_NUMBER", "$", f"{token} is not a finite number")


def parse_strict(text: str) -> Any:
  """``json.loads`` with duplicate-key and NaN/Infinity rejection (the control plane's own hooks)."""
  if type(text) is not str:
    raise PackageError("WRONG_TYPE", "$", "a package is JSON text")
  try:
    return json.loads(text, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
  except json.JSONDecodeError as exc:
    raise PackageError("INVALID_JSON", "$", exc.msg) from exc


def canonical(value: Any) -> bytes:
  """The one byte form the hash is computed over (matches the control plane's canonical JSON)."""
  try:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
  except ValueError as exc:
    raise PackageError("NON_FINITE_NUMBER", "$", str(exc)) from exc


def encode(package: dict[str, Any]) -> str:
  """Deterministic text form of a package (stable key order, one trailing newline)."""
  try:
    return json.dumps(package, sort_keys=True, indent=2, allow_nan=False) + "\n"
  except ValueError as exc:
    raise PackageError("NON_FINITE_NUMBER", "$", str(exc)) from exc


def _is_int(value: Any) -> bool:
  return type(value) is int


def _finite(node: Any, path: str) -> None:
  if isinstance(node, float) and not math.isfinite(node):
    raise PackageError("NON_FINITE_NUMBER", path)
  if isinstance(node, dict):
    for key, value in node.items():
      _finite(value, f"{path}.{key}")
  elif isinstance(node, list):
    for index, value in enumerate(node):
      _finite(value, f"{path}[{index}]")


def _fields(obj: Any, required: list[str], path: str, *, allowed: list[str] | None = None) -> None:
  if not isinstance(obj, dict):
    raise PackageError("WRONG_TYPE", path, f"expected an object, got {type(obj).__name__}")
  for name in required:
    if name not in obj:
      raise PackageError("MISSING_FIELD", f"{path}.{name}")
  permitted = set(allowed if allowed is not None else required)
  for name in obj:
    if name not in permitted:
      raise PackageError("UNKNOWN_FIELD", f"{path}.{name}")


def _hex64(value: Any, path: str) -> None:
  if not isinstance(value, str) or len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
    raise PackageError("BAD_HASH", path, "expected 64 lowercase hex digits")


# ---------------------------------------------------------------------------------------------------
# structural validation (everything except the hash, which is seal.py's)
# ---------------------------------------------------------------------------------------------------
def validate(package: Any) -> None:
  """Raise ``PackageError`` for the first violation; return None when the structure is acceptable."""
  spec = contract()
  _fields(package, spec["package"]["required_fields"], "$")
  if package["package_schema"] != spec["version_domains"]["package"]["id"]:
    raise PackageError("WRONG_VERSION", "$.package_schema", f"{package['package_schema']!r}")
  _finite(package, "$")
  _control_plane(package["control_plane"], spec)
  _image(package["image"], spec)
  _numeric(package, spec)
  abi, tables, csr_names, _ = _references()
  _manifest(package["binding_manifest"], spec, tables, abi, csr_names, package["image"])
  _resources(package, spec)
  _patch_mask(package["patch_mask"], spec)
  _hex64(package["package_hash"], "$.package_hash")


def _control_plane(cp: Any, spec: dict[str, Any]) -> None:
  _fields(
    cp,
    ["schema_version", "compiler_abi", "artifact_hash"],
    "$.control_plane",
    allowed=["schema_version", "compiler_abi", "artifact_hash", "source_hash"],
  )
  domain = spec["version_domains"]["control_plane"]
  if not _is_int(cp["schema_version"]) or cp["schema_version"] != domain["schema_version"]:
    raise PackageError("WRONG_VERSION", "$.control_plane.schema_version")
  if cp["compiler_abi"] != domain["compiler_abi"]:
    raise PackageError("WRONG_VERSION", "$.control_plane.compiler_abi")
  _hex64(cp["artifact_hash"], "$.control_plane.artifact_hash")
  if "source_hash" in cp:
    _hex64(cp["source_hash"], "$.control_plane.source_hash")


def _image(image: Any, spec: dict[str, Any]) -> None:
  rules = spec["image"]
  _fields(image, rules["required_fields"], "$.image")
  _hex64(image["bytes_sha256"], "$.image.bytes_sha256")
  if not _is_int(image["text_bytes"]) or image["text_bytes"] <= 0:
    raise PackageError("BAD_TEXT_BYTES", "$.image.text_bytes", "must be the real linked length")
  if not _is_int(image["entry"]) or image["entry"] < 0:
    raise PackageError("WRONG_TYPE", "$.image.entry")
  prov = image["provenance"]
  _fields(prov, rules["provenance"]["required_fields"], "$.image.provenance")
  for key in rules["provenance"]["required_fields"]:
    if not isinstance(prov[key], str) or not prov[key].strip():
      raise PackageError(
        "NO_CONTROLLED_SOURCE", f"$.image.provenance.{key}", "a hash of unknown bytes is not an identity"
      )
  layout = image["link_layout"]
  _fields(layout, rules["link_layout"]["required_fields"], "$.image.link_layout")
  for key in rules["link_layout"]["required_fields"]:
    if not _is_int(layout[key]) or layout[key] < 0:
      raise PackageError("WRONG_TYPE", f"$.image.link_layout.{key}")
  if layout["text_bytes"] != image["text_bytes"]:
    raise PackageError("TEXT_BYTES_DISAGREE", "$.image.link_layout.text_bytes")
  if _overlap(layout["text_base"], layout["text_bytes"], layout["data_base"], layout["data_bytes"]):
    raise PackageError("SEGMENT_OVERLAP", "$.image.link_layout", "text and data segments overlap")
  if not layout["text_base"] <= image["entry"] < layout["text_base"] + layout["text_bytes"]:
    raise PackageError("ENTRY_OUTSIDE_TEXT", "$.image.entry")
  itcm = rules["capacities"]["itcm_bytes"]["value"]
  if image["text_bytes"] > itcm:
    raise PackageError("TEXT_EXCEEDS_CAPACITY", "$.image.text_bytes", f"{image['text_bytes']} > {itcm}")


def _overlap(a_base: int, a_len: int, b_base: int, b_len: int) -> bool:
  return a_base < b_base + b_len and b_base < a_base + a_len


def _numeric(package: dict[str, Any], spec: dict[str, Any]) -> None:
  want = spec["package"]["numeric_profile"]["must_equal_id"]
  if package["numeric_profile_id"] != want:
    raise PackageError(
      "NUMERIC_PROFILE_MISMATCH", "$.numeric_profile_id", f"{package['numeric_profile_id']!r}"
    )
  profile = _references()[3]
  if profile["numeric_profile_id"] != want:
    raise PackageError(
      "NUMERIC_PROFILE_MISMATCH", str(PROFILE_PATH), "the profile no longer carries this id"
    )
  if profile["support_status"] not in spec["package"]["numeric_profile"]["status_allowed"]:
    raise PackageError("NUMERIC_PROFILE_STATUS", str(PROFILE_PATH), str(profile["support_status"]))


def _view(view: Any, path: str, spec: dict[str, Any], *, extra: tuple[str, ...] = ()) -> None:
  rules = spec["view"]
  _fields(
    view, spec["view_required_fields"], path, allowed=list(spec["view_required_fields"]) + list(extra)
  )
  if not isinstance(view["handle"], str) or not view["handle"].strip():
    raise PackageError("WRONG_TYPE", f"{path}.handle")
  shape = view["shape"]
  if not isinstance(shape, list) or not shape or not all(_is_int(d) and d > 0 for d in shape):
    raise PackageError("BAD_SHAPE", f"{path}.shape", "a non-empty list of positive integers")
  for key, allowed, code in (
    ("dtype", rules["dtypes"], "BAD_DTYPE"),
    ("layout", rules["layouts"], "BAD_LAYOUT"),
    ("permission", rules["permissions"], "BAD_PERMISSION"),
  ):
    if view[key] not in allowed:
      raise PackageError(code, f"{path}.{key}", f"{view[key]!r} not in {allowed}")
  if not isinstance(view["actual_view"], str) or not view["actual_view"].strip():
    raise PackageError(
      "MISSING_ACTUAL_VIEW", f"{path}.actual_view", "a binding names the view it really touches"
    )
  alias = view["alias"]
  if alias is not None and (not isinstance(alias, str) or not alias.strip()):
    raise PackageError("WRONG_TYPE", f"{path}.alias")


def _manifest(
  manifest: Any,
  spec_all: dict[str, Any],
  tables: dict[str, Any],
  abi: dict[str, Any],
  csr_names: set[str],
  image: dict[str, Any],
) -> None:
  spec = spec_all["binding_manifest"]
  _fields(manifest, ["kernels"], "$.binding_manifest")
  kernels = manifest["kernels"]
  if not isinstance(kernels, list) or not kernels:
    raise PackageError("EMPTY_MANIFEST", "$.binding_manifest.kernels")
  registered = {k["id"]: k for k in spec["supported_kernels"]}
  if any(isinstance(k, dict) and "entry_class" in k for k in kernels):
    from .cu_frame import validate_entry

    if len(kernels) != 1 or kernels[0].get("entry_class") != "cu_frame":
      raise PackageError("CU_CLASS_MIXING", "$.binding_manifest.kernels")
    validate_entry(kernels[0], "$.binding_manifest.kernels[0]", spec, image)
    return
  seen_events: set[str] = set()
  for index, entry in enumerate(kernels):
    path = f"$.binding_manifest.kernels[{index}]"
    kid = entry.get("kernel_id") if isinstance(entry, dict) else None
    reg = registered.get(kid) if isinstance(kid, str) else None
    kclass = reg.get("class", "vme") if reg is not None else "vme"
    extras: list[str] = []
    if kclass == "scalar":
      extras = ["launch_descriptors", "linked_slot"]
    elif kclass == "rvv" and reg is not None:
      extras = ["launch_descriptors", "linked_slot", "equation", "instruction_coverage"]
      if reg["family"] in spec["rvv"]["table_source"]["required_for_family"]:
        extras.append("table_source")
      if reg["family"] in spec["rvv"]["approximation"]["required_for_family"]:
        extras.append("approximation")
      if reg["family"] in spec["rvv"]["reduction_bounds"]["required_for_family"]:
        extras.append("reduction_bounds")
      if reg["family"] in spec["rvv"]["recurrence_bounds"]["required_for_family"]:
        extras.append("recurrence_bounds")
    elif (reg or {}).get("launch_rule") == spec["vme"]["launch_rule"]:
      extras = ["policy_pin", "slot_pin", "native_entry"]
    allowed = list(spec["entry_required_fields"]) + extras
    _fields(entry, spec["entry_required_fields"], path, allowed=allowed)
    if reg is None:
      raise PackageError("UNREGISTERED_KERNEL", f"{path}.kernel_id", f"{entry['kernel_id']!r}")
    if not _is_int(entry["kernel_version"]) or entry["kernel_version"] != reg["version"]:
      raise PackageError("KERNEL_VERSION_MISMATCH", f"{path}.kernel_version")
    view_extra = ("window_bytes",) if kclass == "rvv" else ()
    for side in ("ins", "outs"):
      views = entry[side]
      if not isinstance(views, list) or not views:
        raise PackageError("MISSING_VIEWS", f"{path}.{side}", "a kernel needs explicit ins and outs")
      for j, view in enumerate(views):
        _view(view, f"{path}.{side}[{j}]", spec, extra=view_extra)
    _aliases(entry, path)
    if kclass == "scalar":
      sspec = spec["scalar"]
      _scalar_dtypes(entry, path, sspec)
      for key in ("launch_descriptors", "linked_slot"):
        if key not in entry:
          raise PackageError("MISSING_FIELD", f"{path}.{key}")
      desc_count = _launch_descriptors(entry, path, sspec)
      _linked_slot(entry, path, sspec, image)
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
      _rvv_views(entry, path, rspec, family)
      desc_count = _launch_descriptors(entry, path, spec["scalar"])
      _linked_slot(entry, path, spec["scalar"], image)
      _equation(entry, path, rspec, family)
      _table_source(entry, path, rspec, family)
      _approximation(entry, path, rspec, family)
      _reduction_bounds(entry, path, rspec, family)
      _recurrence_bounds(entry, path, rspec, family)
      _instruction_coverage(entry, path, rspec)
    else:
      _dtype_rule(entry, path, spec)
      desc_count = 0
    _initial(entry["initial"], path, spec, kclass)
    _scratch(entry["scratch"], path, spec)
    _events(entry["events"], path, spec, seen_events)
    if not isinstance(entry["clobber"], list) or not all(
      isinstance(c, str) and c for c in entry["clobber"]
    ):
      raise PackageError("WRONG_TYPE", f"{path}.clobber")
    if entry["numeric_profile"] != spec_all["package"]["numeric_profile"]["must_equal_id"]:
      raise PackageError("NUMERIC_PROFILE_MISMATCH", f"{path}.numeric_profile")
    _mode_table(entry, path, reg, tables, spec, kclass)
    _region(entry["region"], path, abi, kclass)
    _helpers(entry["helpers"], path, spec_all, csr_names, kclass, desc_count)
    if reg.get("launch_rule") == spec_all["binding_manifest"]["vme"]["launch_rule"]:
      validate_vme_frame_views(entry, path, spec)
      _vme_frame_policy_pin(entry, path)
      _vme_frame_slot_pin(entry, path)
      _vme_frame_native_entry(entry, path, image)
    _patch_mask_entry(entry["patch_mask"], path, spec_all)


def slot_program_id_map() -> dict[str, int]:
  """The one frozen slot identity mapping (A -> 1, B -> 2): the contract's own authority."""
  spec = contract()["binding_manifest"]
  mapping = spec["scalar"]["linked_slot"]["slot_program_id"]
  return {str(k): int(v) for k, v in mapping.items()}


def _vme_frame_slot_pin(entry: dict[str, Any], path: str) -> None:
  """binding_manifest.vme.slot_pin (C048 reopen), structural half: present, well-formed, and the
  program_id is the CONTRACT's slot mapping, never a sidecar's claim. The placement agreement with
  the freeze rows is slot_freeze.check_measurements' (SLOT_PIN_MISMATCH)."""
  pin = entry.get("slot_pin")
  ppath = f"{path}.slot_pin"
  if not isinstance(pin, dict) or set(pin) != {"slot", "program_id", "freeze_sha256"}:
    raise PackageError(
      "SLOT_PIN_MISMATCH", ppath, "a vme_frame entry carries {slot, program_id, freeze_sha256}"
    )
  if pin["slot"] not in ("A", "B"):
    raise PackageError(
      "SLOT_PIN_MISMATCH", f"{ppath}.slot", f"{pin['slot']!r} is not a frozen slot identity"
    )
  if not _is_int(pin["program_id"]) or pin["program_id"] != slot_program_id_map()[pin["slot"]]:
    raise PackageError(
      "SLOT_PIN_MISMATCH",
      f"{ppath}.program_id",
      f"slot {pin['slot']!r} is program_id {slot_program_id_map()[pin['slot']]} by the contract mapping",
    )
  _hex64(pin["freeze_sha256"], f"{ppath}.freeze_sha256")


def _vme_frame_native_entry(entry: dict[str, Any], path: str, image: dict[str, Any]) -> None:
  """binding_manifest.vme.native_entry (C048 native entry), static half: a non-empty ordered list
  of text-relative half-open instruction ranges derived from the image's own asm-block symbols.
  Symbol agreement with the shipped ELF is the Loader's (NATIVE_ENTRY_MISMATCH)."""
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
    if type(cid) is not int or not 0 <= cid <= 31:
      raise PackageError(
        "DECL_OPERAND_OUT_OF_DOMAIN",
        f"{path}.region.chains[{index}].id",
        f"chain id {cid!r} is not expressible by the 5-bit csrrwi uimm carrier",
      )


def _vme_frame_policy_pin(entry: dict[str, Any], path: str) -> None:
  """binding_manifest.vme.policy_pin (C048 reopen), static half: the pin is present, well-formed
  and names the sealed table file the entry's mode_table resolves to. The compiled-policy half
  (policy_sha256 vs the recomputed setup-word stream) is vme_policy.compile_vme_policy's."""
  pin = entry.get("policy_pin")
  ppath = f"{path}.policy_pin"
  if not isinstance(pin, dict) or set(pin) != {"table_sha256", "policy_sha256"}:
    raise PackageError(
      "POLICY_PIN_MISMATCH", ppath, "a vme_frame entry carries {table_sha256, policy_sha256}"
    )
  _hex64(pin["table_sha256"], f"{ppath}.table_sha256")
  _hex64(pin["policy_sha256"], f"{ppath}.policy_sha256")
  source = mode_table_sources().get(entry["mode_table"])
  if source is None or pin["table_sha256"] != source["sha256"]:
    raise PackageError(
      "POLICY_PIN_MISMATCH",
      f"{ppath}.table_sha256",
      f"mode_table {entry['mode_table']!r} does not resolve to the pinned sealed file",
    )


def validate_vme_frame_views(entry: dict[str, Any], path: str, spec: dict[str, Any]) -> None:
  """binding_manifest.vme (C048 reopen), static half: actual_view names the Frame-backed l1 buffer
  the transfer program binds, dense over ins+outs. The formals/descriptor agreement with the
  wrapped CompiledProgram is seal.verify_control_plane's (control-plane half, same reject code)."""
  ins = len(entry["ins"])
  for index, view in enumerate((*entry["ins"], *entry["outs"])):
    origin = "ins" if index < ins else "outs"
    j = index if origin == "ins" else index - ins
    want = f"l1:{index}"
    tensor_type = spec["tensor_dtype_rule"]["tensor_in" if origin == "ins" else "tensor_out"]
    if view["dtype"] != tensor_type:
      raise PackageError("EXTERNAL_DTYPE_FORBIDDEN", f"{path}.{origin}[{j}].dtype")
    if view["permission"] != ("r" if origin == "ins" else "w"):
      raise PackageError("VME_VIEWS_MISMATCH", f"{path}.{origin}[{j}].permission")
    if view["actual_view"] != want:
      raise PackageError(
        "VME_VIEWS_MISMATCH",
        f"{path}.{origin}[{j}].actual_view",
        f"a vme_frame kernel names its Frame buffer: {view['actual_view']!r} != {want!r}",
      )


def _aliases(entry: dict[str, Any], path: str) -> None:
  handles = [v["handle"] for v in entry["ins"]] + [v["handle"] for v in entry["outs"]]
  if len(handles) != len(set(handles)):
    raise PackageError("DUPLICATE_HANDLE", path, "view handles are unique within a kernel")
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


def _dtype_rule(entry: dict[str, Any], path: str, spec: dict[str, Any]) -> None:
  rule = spec["tensor_dtype_rule"]
  for j, out in enumerate(entry["outs"]):
    if out["dtype"] not in (rule["tensor_out"], "i32"):
      raise PackageError("EXTERNAL_DTYPE_FORBIDDEN", f"{path}.outs[{j}].dtype", f"{out['dtype']!r}")
  for j, view in enumerate(entry["ins"]):
    if view["dtype"] not in (rule["tensor_in"], "i32", "f32"):
      raise PackageError("BAD_DTYPE", f"{path}.ins[{j}].dtype")


_DTYPE_BYTES = {"i32": 4, "f32": 4, "bf16": 2}


def _scalar_dtypes(entry: dict[str, Any], path: str, sspec: dict[str, Any]) -> None:
  """A scalar-class kernel reads and writes i32 views only (no tensor path at all)."""
  allowed = sspec["view_dtypes"]
  for side in ("ins", "outs"):
    for j, view in enumerate(entry[side]):
      if view["dtype"] not in allowed:
        raise PackageError(
          "SCALAR_VIEW_DTYPE", f"{path}.{side}[{j}].dtype", f"{view['dtype']!r}: scalar views are {allowed}"
        )


def _launch_descriptors(entry: dict[str, Any], path: str, sspec: dict[str, Any]) -> int:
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
    _fields(desc, spec["required_fields"], dpath)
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
        "BAD_DESCRIPTOR", f"{dpath}.handle", f"{handle!r} must name a declared {want_side} view"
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
        "BAD_DESCRIPTOR", f"{dpath}.slot_offset", "slot_offset+bytes exceeds the declared view extent"
      )
  need = spec.get("min_per_direction")
  if need:
    for direction in spec["directions"]:
      if sum(1 for d in table if d["direction"] == direction) < need:
        raise PackageError("BAD_DESCRIPTOR", tpath, f"at least {need} '{direction}' descriptor(s) required")
  return len(table)


def _linked_slot(entry: dict[str, Any], path: str, sspec: dict[str, Any], image: dict[str, Any]) -> None:
  """The build-written fixed linked placement, sealed inside the binding entry: it must agree with the
  package's own image (entry, link_layout, bytes digest) and name a registered slot identity."""
  spec = sspec["linked_slot"]
  link = entry["linked_slot"]
  lpath = f"{path}.linked_slot"
  _fields(link, spec["required_fields"], lpath)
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
        "SLOT_LAYOUT_MISMATCH", f"{lpath}.{key}", f"{link[key]!r} != this package's image {want!r}"
      )
  _hex64(link["freeze_sha256"], f"{lpath}.freeze_sha256")


def _view_slot_extent(view: dict[str, Any]) -> int:
  """The L2-side byte span a descriptor may address: the declared rvv input window when present,
  else the view's logical extent."""
  window = view.get("window_bytes")
  if type(window) is int:
    return window
  return _DTYPE_BYTES.get(view["dtype"], 1) * math.prod(view["shape"])


def _rvv_views(entry: dict[str, Any], path: str, rspec: dict[str, Any], family: str) -> None:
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


def _equation(entry: dict[str, Any], path: str, rspec: dict[str, Any], family: str) -> None:
  """binding_manifest.rvv.equations (C049): the sealed string equals the canonical family string
  byte for byte; shapes live in the views, never in the equation."""
  canonical = rspec["equations"][family]
  got = entry["equation"]
  if not isinstance(got, str) or got != canonical:
    raise PackageError(
      "EQUATION_MISMATCH", f"{path}.equation", f"must equal the canonical {family} equation {canonical!r}"
    )


def _table_source(entry: dict[str, Any], path: str, rspec: dict[str, Any], family: str) -> None:
  """binding_manifest.rvv.table_source (C049), authored half: rope's pinned BF16 table is
  self-consistent (format, hex form, digest, byte count) and covers exactly the b view."""
  spec = rspec["table_source"]
  if family not in spec["required_for_family"]:
    return  # presence on any other family is already rejected by the entry's allowed field set
  source = entry["table_source"]
  tpath = f"{path}.table_source"
  _fields(source, spec["required_fields"], tpath)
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
  _hex64(source["sha256"], f"{tpath}.sha256")
  if hashlib.sha256(raw).hexdigest() != source["sha256"]:
    raise PackageError("TABLE_SOURCE_DIGEST", f"{tpath}.sha256", "not the digest of bytes_hex")
  table_view = entry["ins"][1]
  want = _DTYPE_BYTES[table_view["dtype"]] * math.prod(table_view["shape"])
  if len(raw) != want:
    raise PackageError(
      "TABLE_SOURCE_SHAPE", f"{tpath}.bytes_hex", f"{len(raw)} bytes != the {want}-byte ins[1] view"
    )


def _approximation(entry: dict[str, Any], path: str, rspec: dict[str, Any], family: str) -> None:
  """binding_manifest.rvv.approximation (C050): deterministic exp params and error bound."""
  spec = rspec["approximation"]
  if family not in spec["required_for_family"]:
    return
  approx = entry["approximation"]
  apath = f"{path}.approximation"
  _fields(approx, spec["required_fields"], apath)
  _fields(approx["max_abs_error"], ["numerator", "denominator"], f"{apath}.max_abs_error")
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


def _reduction_bounds(entry: dict[str, Any], path: str, rspec: dict[str, Any], family: str) -> None:
  """binding_manifest.rvv.reduction_bounds (C050): sequence bound, window, domain and init."""
  spec = rspec["reduction_bounds"]
  if family not in spec["required_for_family"]:
    return
  rb = entry["reduction_bounds"]
  bpath = f"{path}.reduction_bounds"
  _fields(rb, spec["required_fields"], bpath)
  _fields(rb["domain"], ["x_min_bf16_hex", "x_max_bf16_hex"], f"{bpath}.domain")
  want_init = spec["initial_state_by_family"][family]
  _fields(rb["initial_state"], list(want_init), f"{bpath}.initial_state")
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


def _recurrence_bounds(entry: dict[str, Any], path: str, rspec: dict[str, Any], family: str) -> None:
  """binding_manifest.rvv.recurrence_bounds (C051): step bound, state window, init, domain & FP ops."""
  spec = rspec["recurrence_bounds"]
  if family not in spec["required_for_family"]:
    return
  want = spec["by_family"][family]
  rb = entry["recurrence_bounds"]
  bpath = f"{path}.recurrence_bounds"
  _fields(rb, spec["required_fields"], bpath)
  _fields(rb["domain"], list(want["domain"]), f"{bpath}.domain")
  _fields(rb["initial_state"], list(want["initial_state"]), f"{bpath}.initial_state")
  _fields(rb["fp_ops_per_step"], list(want["fp_ops_per_step"]), f"{bpath}.fp_ops_per_step")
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
        "RECURRENCE_BOUNDS_MISMATCH", f"{bpath}.domain.{key}", f"{rb['domain'][key]!r} != {want_val!r}"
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
        "RECURRENCE_BOUNDS_MISMATCH", f"{bpath}.fp_ops_per_step.{key}", f"{got_val!r} != {want_val!r}"
      )
  t_val, n_val = entry["ins"][0]["shape"][0], entry["ins"][0]["shape"][1]
  if t_val > rb["max_steps"]:
    raise PackageError(
      "RECURRENCE_BOUNDS_MISMATCH", f"{path}.ins[0].shape", f"T={t_val} exceeds max_steps={rb['max_steps']}"
    )
  if n_val > rb["state_window"]:
    raise PackageError(
      "RECURRENCE_BOUNDS_MISMATCH",
      f"{path}.ins[0].shape",
      f"N={n_val} exceeds state_window={rb['state_window']}",
    )


def _instruction_coverage(entry: dict[str, Any], path: str, rspec: dict[str, Any]) -> None:
  """binding_manifest.rvv.instruction_coverage (C049), authored half: the build-written pin names
  the class-table projection digest and the exact decoded instruction count."""
  spec = rspec["instruction_coverage"]
  pin = entry["instruction_coverage"]
  ppath = f"{path}.instruction_coverage"
  _fields(pin, spec["required_fields"], ppath)
  _hex64(pin["table_sha256"], f"{ppath}.table_sha256")
  if not _is_int(pin["instruction_count"]) or pin["instruction_count"] <= 0:
    raise PackageError("WRONG_TYPE", f"{ppath}.instruction_count", "a positive decoded count")


def _initial(initial: Any, path: str, spec: dict[str, Any], kclass: str) -> None:
  _fields(initial, ["method"], f"{path}.initial", allowed=["method", "note"])
  if kclass in ("scalar", "rvv"):
    want = spec[kclass]["initial_method"]
    if initial["method"] != want:
      raise PackageError(
        "BAD_INITIAL", f"{path}.initial.method", f"a {kclass} kernel seeds nothing ({initial['method']!r})"
      )
    return
  if initial["method"] not in spec["initial"]["methods"]:
    raise PackageError(
      "BAD_INITIAL", f"{path}.initial.method", f"a seed is one of {spec['initial']['methods']}"
    )


def _scratch(scratch: Any, path: str, spec: dict[str, Any]) -> None:
  if not isinstance(scratch, list):
    raise PackageError("WRONG_TYPE", f"{path}.scratch")
  for j, item in enumerate(scratch):
    _fields(item, spec["scratch"]["required_fields"], f"{path}.scratch[{j}]")
    if not _is_int(item["bytes"]) or item["bytes"] <= 0:
      raise PackageError("BAD_SCRATCH", f"{path}.scratch[{j}].bytes")
    if item["bound_source"] not in spec["scratch"]["bound_source_values"]:
      raise PackageError(
        "BOUND_NOT_STATIC", f"{path}.scratch[{j}].bound_source", "a measured peak is evidence, not a bound"
      )


def _events(events: Any, path: str, spec: dict[str, Any], seen: set[str]) -> None:
  rules = spec["events"]
  _fields(events, rules["required"], f"{path}.events", allowed=rules["required"] + rules["optional"])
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


def _mode_table(
  entry: dict[str, Any],
  path: str,
  reg: dict[str, Any],
  tables: dict[str, Any],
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
    raise PackageError("MODE_TABLE_MISMATCH", f"{path}.mode_table", f"{mode!r}")
  if mode not in tables:
    raise PackageError("MODE_TABLE_UNKNOWN", f"{path}.mode_table", f"{mode!r}")


def _region(region: Any, path: str, abi: dict[str, Any], kclass: str) -> None:
  _fields(region, ["start", "end", "chains"], f"{path}.region")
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
    cpath = f"{path}.region.chains[{j}]"
    _fields(chain, ["id", "steps"], cpath)
    steps = chain["steps"]
    if not isinstance(steps, list) or any(s not in kinds for s in steps):
      raise PackageError("BAD_CHAIN_KIND", f"{cpath}.steps", "every step is an ABI declaration kind")
    if not steps or steps[0] != "CHAIN_FIRST":
      raise PackageError("CHAIN_WITHOUT_FIRST", cpath)
    if steps.count("CHAIN_FIRST") != 1:
      raise PackageError("DUPLICATE_FIRST", cpath)
    if steps[-1] != "CHAIN_FINAL" or steps.count("CHAIN_FINAL") != 1:
      raise PackageError("CHAIN_WITHOUT_FINAL", cpath)


def _helpers(
  helpers: Any, path: str, spec_all: dict[str, Any], csr_names: set[str], kclass: str, desc_count: int
) -> None:
  spec = spec_all["helpers"]
  if not isinstance(helpers, list):
    raise PackageError("WRONG_TYPE", f"{path}.helpers")
  registered = {h["name"]: h for h in spec["registered"]}
  scalar_names = set(spec_all["binding_manifest"]["scalar"]["helpers_exact"])
  for j, helper in enumerate(helpers):
    hp = f"{path}.helpers[{j}]"
    _fields(helper, spec["entry_required_fields"], hp)
    reg = registered.get(helper["name"])
    if reg is None:
      raise PackageError("UNDECLARED_HELPER", f"{hp}.name", f"{helper['name']!r} cannot be called")
    csr = helper["csr"]
    if not isinstance(csr, str) or csr.startswith(("0x", "0X")) or csr.isdigit():
      raise PackageError("HAND_WRITTEN_ADDRESS", f"{hp}.csr")
    if csr != reg["csr"] or csr not in csr_names:
      raise PackageError(
        "HELPER_CSR_MISMATCH", f"{hp}.csr", "a CSR is referenced by its generated logical name"
      )
    if helper["barrier"] not in spec["barrier_kinds"]:
      raise PackageError("BAD_BARRIER", f"{hp}.barrier", f"{helper['barrier']!r}")
    if not isinstance(helper["observable"], str) or not helper["observable"].strip():
      raise PackageError("MISSING_OBSERVABLE", f"{hp}.observable")
  if kclass in ("scalar", "rvv"):
    if {h["name"] for h in helpers} != scalar_names:
      raise PackageError(
        "SCALAR_HELPER_SET",
        f"{path}.helpers",
        f"a {kclass} kernel's helper names are exactly {sorted(scalar_names)}",
      )
    _scalar_operands(helpers, path, desc_count, spec_all["binding_manifest"]["scalar"])
  elif any(h["name"] in scalar_names for h in helpers):
    raise PackageError(
      "HELPER_WRONG_CLASS", f"{path}.helpers", "a scalar helper cannot be called from a VME entry"
    )


def _scalar_operands(helpers: list[Any], path: str, desc_count: int, sspec: dict[str, Any]) -> None:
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
        "BAD_HELPER_OPERAND", f"{hp}.params.{field}", f"{value!r} not in {rules['values']}"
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
    submitted != desc_count or waited != desc_count or submits != waits or submits != set(range(desc_count))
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
    raise PackageError("SCALAR_HELPER_SET", f"{path}.helpers", "exactly one task_ret retires the task")


def _patch_mask_entry(mask: Any, path: str, spec_all: dict[str, Any]) -> None:
  if not isinstance(mask, list):
    raise PackageError("WRONG_TYPE", f"{path}.patch_mask")
  seen: set[str] = set()
  spec = spec_all["patch_mask"]
  for j, item in enumerate(mask):
    _fields(item, spec["required_fields"], f"{path}.patch_mask[{j}]")
    if item["layer"] not in spec["layers"]:
      raise PackageError("BAD_PATCH_LAYER", f"{path}.patch_mask[{j}].layer", f"{item['layer']!r}")
    if item["field"] in seen:
      raise PackageError("DUPLICATE_PATCH_FIELD", f"{path}.patch_mask[{j}].field")
    seen.add(item["field"])


def _resources(package: dict[str, Any], spec: dict[str, Any]) -> None:
  rm = package["resource_manifest"]
  keys = ["text_bytes", "static_data_bytes", "stack_bytes", "scratch_bytes", "bound_source"]
  _fields(rm, keys, "$.resource_manifest")
  for key in keys[:4]:
    if not _is_int(rm[key]) or rm[key] < 0:
      raise PackageError("WRONG_TYPE", f"$.resource_manifest.{key}")
  if rm["bound_source"] not in spec["binding_manifest"]["scratch"]["bound_source_values"]:
    raise PackageError(
      "BOUND_NOT_STATIC", "$.resource_manifest.bound_source", "only static analysis is a bound"
    )
  if rm["text_bytes"] != package["image"]["text_bytes"]:
    raise PackageError("TEXT_BYTES_DISAGREE", "$.resource_manifest.text_bytes")
  caps = spec["image"]["capacities"]
  layout = package["image"]["link_layout"]
  if rm["static_data_bytes"] != layout["data_bytes"]:
    raise PackageError("DATA_BYTES_DISAGREE", "$.resource_manifest.static_data_bytes")
  if rm["static_data_bytes"] + rm["stack_bytes"] + rm["scratch_bytes"] > caps["dtcm_bytes"]["value"]:
    raise PackageError(
      "DATA_EXCEEDS_CAPACITY", "$.resource_manifest", f"> {caps['dtcm_bytes']['value']} B DTCM"
    )
  if rm["stack_bytes"] > caps["stack_bytes"]["value"]:
    raise PackageError(
      "STACK_EXCEEDS_CAPACITY", "$.resource_manifest.stack_bytes", f"> {caps['stack_bytes']['value']}"
    )
  tf = package["target_fingerprint"]
  fp = ["tensor_input_bytes", "accumulator_bytes", "tensor_output_bytes", "rvv_vlen", "context_count"]
  cu = package["binding_manifest"]["kernels"][0].get("entry_class") == "cu_frame"
  _fields(tf, [*fp, "target_name", "capabilities_sha256"] if cu else fp, "$.target_fingerprint")
  if cu:
    from .cu_policy_contract import (
      OPERATION_SCHEMA,
      R5_SCHEMA,
      SCHEMA,
      TARGETS,
      V4_SCHEMA,
      validate_r5_policy,
      validate_setup_policy,
      validate_v4_policy,
    )
    from .cu_progress import V4_VERSION, check_operation_policy

    name = tf["target_name"]
    if not isinstance(name, str) or name not in TARGETS:
      raise PackageError("CU_TARGET", "$.target_fingerprint.target_name")
    _hex64(tf["capabilities_sha256"], "$.target_fingerprint.capabilities_sha256")
    p = package["binding_manifest"]["kernels"][0]["setup_policy"]
    if p.get("target_sha256") != tf["capabilities_sha256"] or package["patch_mask"]:
      raise PackageError("CU_POLICY_IDENTITY", "$.binding_manifest")
    # Structural check against the named profile; Loader independently checks the supplied device target.
    target = yaml.safe_load((H / f"configs/{name}.yaml").read_bytes())
    if p.get("schema") == V4_SCHEMA:
      validate_v4_policy(
        p,
        target=target,
        text_bytes=package["image"]["text_bytes"],
        expected_sha256=hashlib.sha256(canonical(p)).hexdigest(),
      )
      if package["binding_manifest"]["kernels"][0]["cu_progress"]["version"] != V4_VERSION:
        raise PackageError(
          "CU_PROGRESS_MISMATCH",
          "$.binding_manifest.kernels[0].cu_progress.version",
          f"v4 policy requires {V4_VERSION}",
        )
    elif p.get("schema") == R5_SCHEMA:
      validate_r5_policy(
        p,
        target=target,
        text_bytes=package["image"]["text_bytes"],
        expected_sha256=hashlib.sha256(canonical(p)).hexdigest(),
      )
    elif p.get("schema") == OPERATION_SCHEMA:
      check_operation_policy(p, target, package["image"]["text_bytes"])
    elif p.get("schema") == SCHEMA:
      validate_setup_policy(p, target=target, expected_sha256=hashlib.sha256(canonical(p)).hexdigest())
    else:
      raise PackageError("CU_POLICY_VERSION", "$.setup_policy.schema")
  for key in fp:
    if not _is_int(tf[key]) or tf[key] <= 0:
      raise PackageError("WRONG_TYPE", f"$.target_fingerprint.{key}")
  if (tf["tensor_input_bytes"], tf["accumulator_bytes"], tf["tensor_output_bytes"]) != (2, 4, 2):
    raise PackageError(
      "TARGET_DTYPE_MISMATCH", "$.target_fingerprint", "BF16 in, FP32 accumulator, BF16 out"
    )


def _patch_mask(mask: Any, spec: dict[str, Any]) -> None:
  rules = spec["patch_mask"]
  if not isinstance(mask, list):
    raise PackageError("WRONG_TYPE", "$.patch_mask")
  seen: set[str] = set()
  for j, item in enumerate(mask):
    _fields(item, rules["required_fields"], f"$.patch_mask[{j}]")
    if item["layer"] not in rules["layers"]:
      raise PackageError("BAD_PATCH_LAYER", f"$.patch_mask[{j}].layer", f"{item['layer']!r}")
    if item["field"] in seen:
      raise PackageError("DUPLICATE_PATCH_FIELD", f"$.patch_mask[{j}].field")
    seen.add(item["field"])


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


def layouts_coexist(a: dict[str, Any], b: dict[str, Any]) -> None:
  """Two fixed pre-linked images may be resident together only if their address ranges are disjoint."""
  la, lb = a["image"]["link_layout"], b["image"]["link_layout"]
  for ab, an in ((la["text_base"], la["text_bytes"]), (la["data_base"], la["data_bytes"])):
    for bb, bn in ((lb["text_base"], lb["text_bytes"]), (lb["data_base"], lb["data_bytes"])):
      if _overlap(ab, an, bb, bn):
        raise PackageError("IMAGES_OVERLAP", "image.link_layout", f"[{ab:#x},+{an}) vs [{bb:#x},+{bn})")
