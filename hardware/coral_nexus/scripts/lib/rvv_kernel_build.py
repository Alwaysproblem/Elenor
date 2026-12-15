"""Build, audit and measure the real C049 RVV kernel images (W5-03).

One source image per family variant (``kernels/library/<family>/<stem>.S``), two fixed pre-linked
slots, the sealed launch-descriptor table the kernel's own scalar helpers index, and the C047
instruction-coverage pin. The class rules live in ``w5_package.contract.yaml``
``binding_manifest.rvv``; the canonical equations are read from ``binding_ir`` and never copied
here.

The chain is the shared one: AUTHORED checks (presence first, named exactly), COMPILED against the
family MLIR + semantic Loader, MEASURED from the linked text (coverage audit included), RECHECKED
against the target (text in ITCM, Frame scratch in the Frame -- never in DTCM), SEALED with the
slot freeze, and LOADED again through the read-only Loader. Scratch is a Frame budget: the Arena
scratch buffers the compiled layout allocates after the operands.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import shutil
import sys
from collections.abc import Mapping
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import yaml

LIB = Path(__file__).resolve().parent
H = LIB.parents[1]
REPO = H.parents[1]
sys.path.insert(0, str(LIB))

import measure_kernel as mk  # noqa: E402
import scalar_kernel_build as scalar  # noqa: E402
import vme_kernel_build as vme  # noqa: E402

from pipeline_validator.package import binding_ir  # noqa: E402

MeasureError = mk.MeasureError

MARCH = "rv32imf_zve32f_zicsr_zifencei_zbb_zfbfmin_zvfbfmin_zvfbfwma"
MABI = "ilp32"
INCLUDE = "c049_rvv.inc"
C050_INCLUDE = "c050_rvv.inc"
HELPER_INCLUDE = "cn_csrs.inc"
TABLE = H / "verification/oracle/oracle_capability.json"
UPSTREAM_PARAMS = H / "configs/params.d/upstream_coralnpu.json"
HBM_BASE = {"ins": 0x100000, "outs": 0x200000}
HBM_STRIDE = 0x20000
HBM_PROGRAM_BASE = 0x300000
REQUIRED_TARGET = {"tensor_input_bytes": 2, "accumulator_bytes": 4, "tensor_output_bytes": 2}
HELPER_CSR = {
  "mfe_submit": "nexus.mfe.submit",
  "wait": "nexus.event.wait",
  "signal_phase": "nexus.phase.signal",
  "task_ret": "nexus.task.ret",
}
TABLE_FORMAT = "bf16_le_interleaved_cos_sin"


def _sha(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------------------------------
# authored rules: presence first, each refusal names its input
# ---------------------------------------------------------------------------------------------------
def _sealed_numeric_profile_id() -> str:
  return str(binding_ir.contract()["package"]["numeric_profile"]["must_equal_id"])


def _is_standalone_rvv(manifest: Mapping[str, Any]) -> bool:
  return "entry_class" in manifest


def _standalone_row(
  binding: dict[str, Any], col_rows: list[dict[str, Any]], *, collection: Path | None
) -> dict[str, Any]:
  """Resolve a standalone non-collection rvv_frame binding against the sealed registry."""
  if collection is not None:
    raise MeasureError("IDENTITY_MISMATCH", "standalone rvv_frame bindings cannot resolve in a collection")
  manifest = binding["manifest_kernel"]
  if manifest.get("entry_class") != "rvv_frame":
    raise MeasureError(
      "REGISTRATION_MISMATCH", f"entry_class={manifest.get('entry_class')!r} != 'rvv_frame'"
    )
  kernel = binding.get("kernel", "")
  if not isinstance(kernel, str) or not re.fullmatch(r"[A-Za-z_]\w*", kernel, re.ASCII):
    raise MeasureError("IDENTITY_MISMATCH", f"invalid standalone kernel name {kernel!r}")
  if any(row["kernel"] == kernel for row in col_rows):
    raise MeasureError("IDENTITY_MISMATCH", f"{kernel!r} belongs to cs1_reference.yaml, not standalone")
  kernel_id = manifest.get("kernel_id", "")
  registration = binding_ir.kernel_registration(kernel_id)
  if registration is None:
    raise MeasureError("UNREGISTERED_KERNEL", f"{kernel_id!r} is not in the sealed contract")
  if registration.get("launch_rule") != "rvv_frame" or registration.get("class") != "rvv":
    raise MeasureError("REGISTRATION_MISMATCH", "the registration is not an rvv_frame entry")
  if manifest.get("kernel_version") != registration.get("version"):
    raise MeasureError("KERNEL_VERSION_MISMATCH", f"{manifest.get('kernel_version')!r}")
  if "equation" in manifest:
    raise MeasureError(
      "EQUATION_MISMATCH",
      "standalone rvv_frame binding must not carry equation; it is derived from the sealed registry",
    )
  if "numeric_profile" in manifest:
    raise MeasureError(
      "NUMERIC_PROFILE_MISMATCH",
      "standalone rvv_frame binding must not carry numeric_profile; it is derived from the sealed registry",
    )
  if binding.get("numeric_profile_id") != _sealed_numeric_profile_id():
    raise MeasureError("NUMERIC_PROFILE_MISMATCH", str(binding.get("numeric_profile_id")))
  source_node = manifest.get("source_node")
  if not isinstance(source_node, str) or not source_node.strip():
    raise MeasureError("MISSING_FIELD", "$.manifest_kernel.source_node")
  ref_doc = yaml.safe_load((H / "kernels/bindings/cs1_reference.yaml").read_text())
  if source_node in (ref_doc.get("source_node_map") or {}):
    raise MeasureError(
      "IDENTITY_MISMATCH", f"standalone source_node {source_node!r} collides with cs1_reference.yaml"
    )
  ref_rows = [row for row in col_rows if row["kernel_id"] == kernel_id]
  if len(ref_rows) != 1:
    raise MeasureError(
      "NOT_IN_COLLECTION", f"{kernel_id!r} has {len(ref_rows)} rvv_frame row(s) in cs1_reference.yaml"
    )
  ref_row = ref_rows[0]
  source_path = ref_row["library_dir"] / f"{kernel}.S"
  if not source_path.is_file():
    raise MeasureError("NO_SOURCE", f"standalone source {source_path} is absent")
  return {
    "kernel": kernel,
    "binding": f"{kernel}.yaml",
    "source": f"{ref_row['library']}/{kernel}.S",
    "library": ref_row["library"],
    "kernel_id": kernel_id,
    "family": registration["family"],
    "variant": ref_row["variant"],
    "mode_table": registration["mode_table"],
    "source_path": source_path,
    "library_dir": ref_row["library_dir"],
    "registration": registration,
    "standalone": True,
  }


def row_for(binding: dict[str, Any], collection: Path | None = None) -> dict[str, Any]:
  """The collection row of this binding's kernel id, from the rvv_frame rows of the collection."""
  manifest = binding["manifest_kernel"]
  col_rows = (
    vme.collection_rows(launch_rule="rvv_frame")
    if collection is None
    else vme.collection_rows(collection, launch_rule="rvv_frame")
  )
  if _is_standalone_rvv(manifest):
    return _standalone_row(binding, col_rows, collection=collection)
  kernel_id = manifest.get("kernel_id", "")
  rows = [row for row in col_rows if row["kernel_id"] == kernel_id]
  if len(rows) != 1:
    raise MeasureError(
      "NOT_IN_COLLECTION", f"{kernel_id!r} has {len(rows)} rvv_frame row(s) in cs1_reference.yaml"
    )
  row = rows[0]
  if binding["kernel"] != row["kernel"] or row["source_path"].stem != row["kernel"]:
    raise MeasureError("IDENTITY_MISMATCH", "binding kernel and collection source must name the same image")
  return row


def _expect_signature(shape: list[int], template: list[Any], bound: dict[str, int], where: str) -> None:
  if len(shape) != len(template):
    raise MeasureError("RVV_SIGNATURE_MISMATCH", f"{where}: rank {len(template)} required")
  for dim, want in zip(shape, template, strict=True):
    if want in ("N", "T"):
      if want in bound and bound[want] != dim:
        raise MeasureError("RVV_SIGNATURE_MISMATCH", f"{where}: {want} binds once ({dim} != {bound[want]})")
      bound[want] = dim
    elif dim != want:
      raise MeasureError("RVV_SIGNATURE_MISMATCH", f"{where}: {dim} != {want}")


def verify_manifest(binding: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
  """Every authored rule that needs no collection row; MISSING_FIELD precedes every comparison."""
  if binding.get("layout") != ["A", "B"]:
    raise MeasureError("BAD_LAYOUT", "the C049 kernels use the two fixed slots [A, B]")
  if binding["target"].get("context_count") != config["constraints"]["context_count"]:
    raise MeasureError("TARGET_MISMATCH", "binding context_count != config")
  for key, want in REQUIRED_TARGET.items():
    if binding["target"].get(key) != want:
      raise MeasureError("TARGET_MISMATCH", f"target.{key} must stay {want} (BF16 in / FP32 / BF16 out)")
  if binding["target"].get("rvv_vlen") != 128:
    raise MeasureError("TARGET_MISMATCH", "rvv_vlen must stay 128")
  sealed_profile = _sealed_numeric_profile_id()
  if binding.get("numeric_profile_id") != sealed_profile:
    raise MeasureError("NUMERIC_PROFILE_MISMATCH", str(binding.get("numeric_profile_id")))

  manifest = binding["manifest_kernel"]
  standalone = _is_standalone_rvv(manifest)
  if standalone and manifest.get("entry_class") != "rvv_frame":
    raise MeasureError(
      "REGISTRATION_MISMATCH", f"entry_class={manifest.get('entry_class')!r} != 'rvv_frame'"
    )
  registration = binding_ir.kernel_registration(manifest.get("kernel_id", ""))
  if registration is None:
    raise MeasureError(
      "UNREGISTERED_KERNEL", f"{manifest.get('kernel_id')!r} is not in the sealed contract"
    )
  if registration.get("launch_rule") != "rvv_frame" or registration.get("class") != "rvv":
    raise MeasureError("REGISTRATION_MISMATCH", "the registration is not an rvv_frame entry")
  if manifest.get("kernel_version") != registration.get("version"):
    raise MeasureError("KERNEL_VERSION_MISMATCH", f"{manifest.get('kernel_version')!r}")
  if manifest.get("mode_table") != "none":
    raise MeasureError(
      "MODE_TABLE_MISMATCH", f"an rvv entry carries no mode table ({manifest.get('mode_table')!r})"
    )

  # Presence of the authored identity fields FIRST, each naming its exact path (the C048 ordering
  # rule: a missing field is never reported as a mismatch of some other field).
  for side in ("ins", "outs"):
    if side not in manifest:
      raise MeasureError("MISSING_FIELD", f"$.manifest_kernel.{side}")
  if not isinstance(manifest["ins"], list) or not manifest["ins"]:
    raise MeasureError("MISSING_VIEWS", "$.manifest_kernel.ins")
  if not isinstance(manifest["outs"], list) or not manifest["outs"]:
    raise MeasureError("MISSING_VIEWS", "$.manifest_kernel.outs")
  if standalone:
    if "equation" in manifest:
      raise MeasureError(
        "EQUATION_MISMATCH",
        "standalone rvv_frame binding must not carry equation; it is derived from the sealed registry",
      )
    if "numeric_profile" in manifest:
      raise MeasureError(
        "NUMERIC_PROFILE_MISMATCH",
        "standalone rvv_frame binding must not carry numeric_profile (derived from sealed registry)",
      )
    required_manifest_keys: tuple[str, ...] = ("launch_descriptors", "scratch", "clobber", "helpers")
  else:
    required_manifest_keys = ("equation", "launch_descriptors", "scratch", "clobber", "helpers")
  for key in required_manifest_keys:
    if key not in manifest:
      raise MeasureError("MISSING_FIELD", f"$.manifest_kernel.{key}")
  rspec = binding_ir.contract()["binding_manifest"]["rvv"]
  family = registration["family"]
  if family not in rspec["signatures"]:
    raise MeasureError("UNREGISTERED_KERNEL", f"family {family!r} has no rvv signature")
  # views: family signature, bf16, r/w, l1:<i> dense, optional exact-window input.
  bound: dict[str, int] = {}
  signature = rspec["signatures"][family]
  handles = {
    "ins": [*rspec["handles"]["ins_one"]] if len(manifest["ins"]) == 1 else [*rspec["handles"]["ins_two"]],
    "outs": [*rspec["handles"]["outs"]],
  }
  offset = 0
  for side in ("ins", "outs"):
    views = manifest[side]
    if len(views) != len(signature[side]):
      raise MeasureError("RVV_SIGNATURE_MISMATCH", f"{side}: {len(signature[side])} view(s) for {family}")
    if len(views) != len(handles[side]):
      raise MeasureError("RVV_SIGNATURE_MISMATCH", f"{side}: handle set for {family}")
    for j, view in enumerate(views):
      where = f"manifest_kernel.{side}[{j}]"
      if view.get("handle") != handles[side][j]:
        raise MeasureError("RVV_SIGNATURE_MISMATCH", f"{where}.handle must be {handles[side][j]!r}")
      if view.get("dtype") != "bf16":
        raise MeasureError("BAD_DTYPE", f"{where}.dtype must be bf16")
      if view.get("permission") != ("r" if side == "ins" else "w"):
        raise MeasureError("BAD_PERMISSION", f"{where}.permission")
      if view.get("actual_view") != f"l1:{offset + j}":
        raise MeasureError("RVV_VIEWS_MISMATCH", f"{where}.actual_view must be l1:{offset + j}")
      shape = view.get("shape")
      if not isinstance(shape, list) or not shape or not all(type(d) is int and d > 0 for d in shape):
        raise MeasureError("BAD_SHAPE", f"{where}.shape")
      _expect_signature(shape, signature[side][j], bound, f"{where}.shape")
      if "window_bytes" in view:
        if side != "ins" or view["window_bytes"] != 2 * math.prod(shape):
          raise MeasureError("RVV_VIEWS_MISMATCH", f"{where}.window_bytes must be the exact logical extent")
    offset += len(views)
  if "N" not in bound:
    raise MeasureError("RVV_SIGNATURE_MISMATCH", "the family signature binds no N")
  scratch_names = {entry.get("name") for entry in manifest["scratch"] if isinstance(entry, dict)}
  if scratch_names & {view["actual_view"] for view in (*manifest["ins"], *manifest["outs"])}:
    raise MeasureError("RVV_VIEWS_MISMATCH", "a scratch row names an operand buffer")
  for j, entry in enumerate(manifest["scratch"]):
    if set(entry) != {"name", "bytes", "bound_source"} or entry["bound_source"] != "static_analysis":
      raise MeasureError(
        "BAD_SCRATCH", f"scratch[{j}] must be {{name, bytes, bound_source: static_analysis}}"
      )
    if not isinstance(entry["bytes"], int) or entry["bytes"] <= 0:
      raise MeasureError("BAD_SCRATCH", f"scratch[{j}].bytes")
  if manifest.get("patch_mask") != []:
    raise MeasureError("PATCH_UNDECLARED", "a C049 kernel patches nothing")
  if manifest.get("region") != {"start": False, "end": False, "chains": []}:
    raise MeasureError("REGION_MISMATCH", "an rvv entry declares no VME region")
  if manifest.get("initial") != {"method": "none"}:
    raise MeasureError("BAD_INITIAL", "an rvv entry seeds nothing")
  if not isinstance(manifest.get("events"), dict) or "completion" not in manifest["events"]:
    raise MeasureError("MISSING_EVENT", "completion event is required")

  # launch descriptors: structurally dense, exact logical shape, and the helper coverage below.
  views = {view["handle"]: (view, side) for side in ("ins", "outs") for view in manifest[side]}
  descriptors = manifest["launch_descriptors"]
  if not isinstance(descriptors, list) or not descriptors:
    raise MeasureError("BAD_DESCRIPTOR", "the binding declares no launch descriptors")
  for index, desc in enumerate(descriptors):
    where = f"launch_descriptors[{index}]"
    if not isinstance(desc, dict) or set(desc) != {
      "index",
      "direction",
      "handle",
      "bytes",
      "slot_offset",
      "frame_offset",
    }:
      raise MeasureError(
        "BAD_DESCRIPTOR", f"{where}: needs index/direction/handle/bytes/slot_offset/frame_offset"
      )
    if desc["index"] != index:
      raise MeasureError("BAD_DESCRIPTOR", f"{where}.index must sit at its position")
    view, side = views.get(desc["handle"], (None, None))
    want_side = (
      "ins"
      if desc["direction"] == "l2_to_frame"
      else "outs"
      if desc["direction"] == "frame_to_l2"
      else None
    )
    if view is None or side != want_side:
      raise MeasureError("BAD_DESCRIPTOR", f"{where}.handle must name a {want_side} view")
    extent = 2 * math.prod(view["shape"])
    for key in ("bytes", "slot_offset", "frame_offset"):
      if type(desc[key]) is not int or desc[key] < 0 or desc[key] % 2:
        raise MeasureError("BAD_DESCRIPTOR", f"{where}.{key}: a whole number of BF16 elements")
    if desc["slot_offset"] != 0:
      raise MeasureError("BAD_DESCRIPTOR", f"{where}.slot_offset: every move starts at the view")
    if desc["bytes"] != extent:
      raise MeasureError(
        "BAD_DESCRIPTOR", f"{where}.bytes: exactly the logical {extent} B (no padding, no extra element)"
      )
  seen_directions = {desc["direction"] for desc in descriptors}
  if seen_directions != {"l2_to_frame", "frame_to_l2"}:
    raise MeasureError("BAD_DESCRIPTOR", "an entry needs at least one input and one output move")

  # helpers: exactly the four scalar helpers, covering the table in the kernel emission order.
  _check_helpers(manifest, descriptors)

  # equation: derived from the sealed registry for standalone rvv_frame; byte-checked for collection.
  canonical = binding_ir.canonical_equations()[family]
  if not standalone and manifest["equation"] != canonical:
    raise MeasureError("EQUATION_MISMATCH", f"$.manifest_kernel.equation != the canonical {family} string")
  _check_table_source(binding, manifest, family, rspec, views)
  # approximation & reduction_bounds: C050 softmax/softmax_online/norm contracts.
  _check_approximation(manifest, family, rspec)
  _check_reduction_bounds(manifest, family, rspec, bound["N"])
  # recurrence_bounds: C051 bounded scan/recurrence contracts.
  _check_recurrence_bounds(manifest, family, rspec, bound)
  return {"manifest": manifest, "registration": registration, "family": family, "bound": bound}


def _check_helpers(manifest: dict[str, Any], descriptors: list[dict[str, Any]]) -> None:
  helpers = manifest["helpers"]
  if not isinstance(helpers, list) or not helpers:
    raise MeasureError("MISSING_FIELD", "$.manifest_kernel.helpers")
  sequence: list[tuple[str, dict[str, Any]]] = []
  for index, helper in enumerate(helpers):
    if not isinstance(helper, dict) or helper.get("name") not in HELPER_CSR:
      raise MeasureError("HELPER_NAME", f"helpers[{index}].name")
    if helper.get("csr") != HELPER_CSR[helper["name"]]:
      raise MeasureError(
        "HELPER_CSR_MISMATCH", f"helpers[{index}].csr must be {HELPER_CSR[helper['name']]}"
      )
    if not isinstance(helper.get("params"), dict) or helper.get("resources") != {"stack_bytes": 0}:
      raise MeasureError("BAD_BINDING", f"helpers[{index}] must carry integer params and zero stack")
    sequence.append((helper["name"], helper["params"]))
  inputs = [desc for desc in descriptors if desc["direction"] == "l2_to_frame"]
  outputs = [desc for desc in descriptors if desc["direction"] == "frame_to_l2"]
  want: list[tuple[str, dict[str, Any]]] = []
  for desc in inputs:
    want += [("mfe_submit", {"index": desc["index"]}), ("wait", {"index": desc["index"]})]
  want.append(("signal_phase", {"phase": 0}))
  for desc in outputs:
    want += [("mfe_submit", {"index": desc["index"]}), ("wait", {"index": desc["index"]})]
  want += [("signal_phase", {"phase": 1}), ("task_ret", {"code": 0})]
  if sequence != want:
    raise MeasureError(
      "HELPER_ORDER",
      "helpers must be: submit/wait per input descriptor, signal_phase 0, submit/wait per output "
      "descriptor, signal_phase 1, task_ret 0",
    )


def _check_table_source(
  binding: dict[str, Any],
  manifest: dict[str, Any],
  family: str,
  rspec: dict[str, Any],
  views: dict[str, tuple[dict[str, Any], str]],
) -> None:
  if family not in rspec["table_source"]["required_for_family"]:
    if "table_source" in manifest:
      raise MeasureError("UNKNOWN_FIELD", "$.manifest_kernel.table_source: rope owns the pinned table")
    return
  if "table_source" not in manifest:
    raise MeasureError("MISSING_FIELD", "$.manifest_kernel.table_source")
  source = manifest["table_source"]
  where = "manifest_kernel.table_source"
  if set(source) != {"format", "origin", "bytes_hex", "sha256"}:
    raise MeasureError("TABLE_SOURCE_SHAPE", f"{where}: needs format/origin/bytes_hex/sha256")
  if source["format"] != TABLE_FORMAT:
    raise MeasureError("TABLE_SOURCE_FORMAT", f"{where}.format must be {TABLE_FORMAT!r}")
  if not isinstance(source["origin"], str) or not source["origin"].strip():
    raise MeasureError("TABLE_SOURCE_ORIGIN", f"{where}.origin must name the pinned oracle source")
  blob = source["bytes_hex"]
  if (
    not isinstance(blob, str) or not blob or len(blob) % 2 or any(c not in "0123456789abcdef" for c in blob)
  ):
    raise MeasureError("TABLE_SOURCE_HEX", f"{where}.bytes_hex must be non-empty lowercase hex")
  raw = bytes.fromhex(blob)
  digest = source["sha256"]
  if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
    raise MeasureError("TABLE_SOURCE_DIGEST", f"{where}.sha256 must be 64 lowercase hex digits")
  if _sha(raw) != digest:
    raise MeasureError("TABLE_SOURCE_DIGEST", f"{where}.sha256 is not the digest of bytes_hex")
  b_view, b_side = views.get("b", (None, None))
  if b_view is None or b_side != "ins" or manifest["ins"][1].get("handle") != "b":
    raise MeasureError("TABLE_SOURCE_SHAPE", "the pinned table must cover the b input view")
  want = 2 * math.prod(b_view["shape"])
  if len(raw) != want:
    raise MeasureError(
      "TABLE_SOURCE_SHAPE", f"{where}.bytes_hex: {len(raw)} bytes != the {want}-byte b view"
    )


def _check_approximation(manifest: dict[str, Any], family: str, rspec: dict[str, Any]) -> None:
  spec = rspec["approximation"]
  if family not in spec["required_for_family"]:
    if "approximation" in manifest:
      raise MeasureError(
        "UNKNOWN_FIELD", "$.manifest_kernel.approximation: softmax/softmax_online only"
      )
    return
  if "approximation" not in manifest:
    raise MeasureError("MISSING_FIELD", "$.manifest_kernel.approximation")
  approx = manifest["approximation"]
  where = "$.manifest_kernel.approximation"
  if not isinstance(approx, dict):
    raise MeasureError("APPROXIMATION_MISMATCH", f"{where}: must be a mapping")
  for key in spec["required_fields"]:
    if key not in approx:
      raise MeasureError("MISSING_FIELD", f"{where}.{key}")
  unknown = set(approx) - set(spec["required_fields"])
  if unknown:
    raise MeasureError("UNKNOWN_FIELD", f"{where}.{sorted(unknown)[0]}")
  err = approx["max_abs_error"]
  if not isinstance(err, dict):
    raise MeasureError("APPROXIMATION_MISMATCH", f"{where}.max_abs_error: must be a mapping")
  for key in ("numerator", "denominator"):
    if key not in err:
      raise MeasureError("MISSING_FIELD", f"{where}.max_abs_error.{key}")
  if set(err) != {"numerator", "denominator"}:
    raise MeasureError("UNKNOWN_FIELD", f"{where}.max_abs_error")
  for key in ("algorithm", "z_floor_f32_hex", "scale_f32_hex", "squarings", "coefficients_f32_hex"):
    if approx[key] != spec[key] or (key == "squarings" and type(approx[key]) is not int):
      raise MeasureError("APPROXIMATION_MISMATCH", f"{where}.{key}: {approx[key]!r} != {spec[key]!r}")
  for key in ("numerator", "denominator"):
    if type(err[key]) is not int or err[key] != spec["max_abs_error"][key]:
      raise MeasureError(
        "APPROXIMATION_MISMATCH",
        f"{where}.max_abs_error.{key}: {err[key]!r} != {spec['max_abs_error'][key]!r}",
      )


def _check_reduction_bounds(
  manifest: dict[str, Any], family: str, rspec: dict[str, Any], n_bound: int
) -> None:
  spec = rspec["reduction_bounds"]
  if family not in spec["required_for_family"]:
    if "reduction_bounds" in manifest:
      raise MeasureError(
        "UNKNOWN_FIELD", "$.manifest_kernel.reduction_bounds: softmax/softmax_online/norm only"
      )
    return
  if "reduction_bounds" not in manifest:
    raise MeasureError("MISSING_FIELD", "$.manifest_kernel.reduction_bounds")
  rb = manifest["reduction_bounds"]
  where = "$.manifest_kernel.reduction_bounds"
  if not isinstance(rb, dict):
    raise MeasureError("REDUCTION_BOUNDS_MISMATCH", f"{where}: must be a mapping")
  for key in spec["required_fields"]:
    if key not in rb:
      raise MeasureError("MISSING_FIELD", f"{where}.{key}")
  unknown = set(rb) - set(spec["required_fields"])
  if unknown:
    raise MeasureError("UNKNOWN_FIELD", f"{where}.{sorted(unknown)[0]}")
  dom = rb["domain"]
  if not isinstance(dom, dict):
    raise MeasureError("REDUCTION_BOUNDS_MISMATCH", f"{where}.domain: must be a mapping")
  for key in ("x_min_bf16_hex", "x_max_bf16_hex"):
    if key not in dom:
      raise MeasureError("MISSING_FIELD", f"{where}.domain.{key}")
  if set(dom) != {"x_min_bf16_hex", "x_max_bf16_hex"}:
    raise MeasureError("UNKNOWN_FIELD", f"{where}.domain")
  want_init = spec["initial_state_by_family"][family]
  init = rb["initial_state"]
  if not isinstance(init, dict):
    raise MeasureError("REDUCTION_BOUNDS_MISMATCH", f"{where}.initial_state: must be a mapping")
  for key in want_init:
    if key not in init:
      raise MeasureError("MISSING_FIELD", f"{where}.initial_state.{key}")
  if set(init) != set(want_init):
    raise MeasureError("UNKNOWN_FIELD", f"{where}.initial_state")
  for key in ("max_sequence_len", "state_window"):
    if type(rb[key]) is not int or rb[key] != spec[key]:
      raise MeasureError("REDUCTION_BOUNDS_MISMATCH", f"{where}.{key}: {rb[key]!r} != {spec[key]!r}")
  for key in ("x_min_bf16_hex", "x_max_bf16_hex"):
    if dom[key] != spec["domain"][key]:
      raise MeasureError(
        "REDUCTION_BOUNDS_MISMATCH", f"{where}.domain.{key}: {dom[key]!r} != {spec['domain'][key]!r}"
      )
  for key, want_val in want_init.items():
    if init[key] != want_val or (type(want_val) is int and type(init[key]) is not int):
      raise MeasureError(
        "REDUCTION_BOUNDS_MISMATCH", f"{where}.initial_state.{key}: {init[key]!r} != {want_val!r}"
      )
  if n_bound > rb["max_sequence_len"]:
    raise MeasureError(
      "REDUCTION_BOUNDS_MISMATCH",
      f"$.manifest_kernel.ins[0].shape: N={n_bound} exceeds max_sequence_len={rb['max_sequence_len']}",
    )


def _check_recurrence_bounds(
  manifest: dict[str, Any], family: str, rspec: dict[str, Any], bound: dict[str, int]
) -> None:
  spec = rspec["recurrence_bounds"]
  if family not in spec["required_for_family"]:
    if "recurrence_bounds" in manifest:
      raise MeasureError("UNKNOWN_FIELD", "$.manifest_kernel.recurrence_bounds: recurrence/scan only")
    return
  if "recurrence_bounds" not in manifest:
    raise MeasureError("MISSING_FIELD", "$.manifest_kernel.recurrence_bounds")
  want = spec["by_family"][family]
  rb = manifest["recurrence_bounds"]
  where = "$.manifest_kernel.recurrence_bounds"
  if not isinstance(rb, dict):
    raise MeasureError("RECURRENCE_BOUNDS_MISMATCH", f"{where}: must be a mapping")
  for key in spec["required_fields"]:
    if key not in rb:
      raise MeasureError("MISSING_FIELD", f"{where}.{key}")
  unknown = set(rb) - set(spec["required_fields"])
  if unknown:
    raise MeasureError("UNKNOWN_FIELD", f"{where}.{sorted(unknown)[0]}")
  for subkey in ("domain", "initial_state", "fp_ops_per_step"):
    sub = rb[subkey]
    want_sub = want[subkey]
    if not isinstance(sub, dict):
      raise MeasureError("RECURRENCE_BOUNDS_MISMATCH", f"{where}.{subkey}: must be a mapping")
    for key in want_sub:
      if key not in sub:
        raise MeasureError("MISSING_FIELD", f"{where}.{subkey}.{key}")
    extra = set(sub) - set(want_sub)
    if extra:
      raise MeasureError("UNKNOWN_FIELD", f"{where}.{subkey}.{sorted(extra)[0]}")
  for key in ("max_steps", "state_window"):
    if type(rb[key]) is not int or rb[key] != want[key]:
      raise MeasureError("RECURRENCE_BOUNDS_MISMATCH", f"{where}.{key}: {rb[key]!r} != {want[key]!r}")
  if rb["reassociation"] != want["reassociation"]:
    raise MeasureError(
      "RECURRENCE_BOUNDS_MISMATCH",
      f"{where}.reassociation: {rb['reassociation']!r} != {want['reassociation']!r}",
    )
  for key, want_val in want["domain"].items():
    if rb["domain"][key] != want_val:
      raise MeasureError(
        "RECURRENCE_BOUNDS_MISMATCH", f"{where}.domain.{key}: {rb['domain'][key]!r} != {want_val!r}"
      )
  for key, want_val in want["initial_state"].items():
    if rb["initial_state"][key] != want_val:
      raise MeasureError(
        "RECURRENCE_BOUNDS_MISMATCH",
        f"{where}.initial_state.{key}: {rb['initial_state'][key]!r} != {want_val!r}",
      )
  for key, want_val in want["fp_ops_per_step"].items():
    got_val = rb["fp_ops_per_step"][key]
    if type(got_val) is not int or got_val != want_val:
      raise MeasureError(
        "RECURRENCE_BOUNDS_MISMATCH", f"{where}.fp_ops_per_step.{key}: {got_val!r} != {want_val!r}"
      )
  t_bound = bound.get("T", 0)
  n_bound = bound.get("N", 0)
  if t_bound > rb["max_steps"]:
    raise MeasureError(
      "RECURRENCE_BOUNDS_MISMATCH",
      f"$.manifest_kernel.ins[0].shape: T={t_bound} exceeds max_steps={rb['max_steps']}",
    )
  if n_bound > rb["state_window"]:
    raise MeasureError(
      "RECURRENCE_BOUNDS_MISMATCH",
      f"$.manifest_kernel.ins[0].shape: N={n_bound} exceeds state_window={rb['state_window']}",
    )


# ---------------------------------------------------------------------------------------------------
# the compiled control plane, the actual descriptor table and the Frame geometry
# ---------------------------------------------------------------------------------------------------
def compile_control(binding: dict[str, Any], row: dict[str, Any]) -> dict[str, Any]:
  """Compile the family MLIR, prove the binding views against it, and derive the REAL descriptors."""
  from pipeline_validator.compiler import compile_program
  from pipeline_validator.config import HardwareConfig, SimConfig
  from pipeline_validator.execution_ir import ExecTileGroupTask, GlobalBinding, launch_descriptors
  from pipeline_validator.loader import load_program
  from pipeline_validator.package.seal import check_vme_launch
  from pipeline_validator.workload_ir import parse_workload_ir

  mlir = row["library_dir"] / f"{binding['kernel']}.mlir"
  if not mlir.is_file():
    raise MeasureError("NO_SOURCE", f"control plane {mlir} is absent")
  manifest = binding["manifest_kernel"]
  hw, sim = HardwareConfig(), SimConfig(fidelity="runtime")
  program = compile_program(parse_workload_ir(mlir.read_text()), hw, sim)
  try:
    role = check_vme_launch(manifest, program.entry, code="RVV_VIEWS_MISMATCH")
    observed = launch_descriptors(role)
  except (binding_ir.PackageError, ValueError) as exc:
    raise MeasureError("RVV_LAUNCH_MISMATCH", str(exc)) from exc
  if observed != manifest["launch_descriptors"]:
    raise MeasureError(
      "RVV_LAUNCH_MISMATCH", "the sealed launch descriptors are not the compiled program's own direct moves"
    )
  layout = role.tile_program.layout
  if layout is None:
    raise MeasureError("RVV_VIEWS_MISMATCH", "the compiled program carries no Frame layout")
  frames = {row_.buffer_id: row_ for row_ in layout.buffer_layouts}
  assert isinstance(program.entry, ExecTileGroupTask)  # check_vme_launch returned its sole role
  globals_ = program.entry.global_inputs
  views = [*manifest["ins"], *manifest["outs"]]
  if len(globals_) != len(views):
    raise MeasureError("RVV_VIEWS_MISMATCH", "the program does not name one global per view")
  bindings: dict[str, GlobalBinding] = {}
  regions = []
  cursor = 0
  for side, base0 in (("ins", HBM_BASE["ins"]), ("outs", HBM_BASE["outs"])):
    for j, view in enumerate(manifest[side]):
      grow = globals_[len(bindings)]
      buffer = frames.get(view["actual_view"])
      if buffer is None or buffer.logical_bytes != 2 * math.prod(view["shape"]):
        raise MeasureError(
          "RVV_VIEWS_MISMATCH", f"{view['handle']}: the Arena buffer is not the exact logical shape"
        )
      if (view.get("external"), tuple(view["shape"]), view["dtype"], buffer.logical_bytes) != (
        grow.name,
        grow.dims,
        grow.dtype,
        grow.size_bytes,
      ):
        raise MeasureError("RVV_VIEWS_MISMATCH", f"the global view does not match {view['handle']}")
      bindings[grow.name] = GlobalBinding(
        grow.name, base0 + j * HBM_STRIDE, buffer.logical_bytes, view["permission"]
      )
      regions.append(
        {
          "offset": int(buffer.arena_offset),
          "bytes": int(buffer.logical_bytes),
          "name": view["actual_view"],
        }
      )
      cursor = max(cursor, int(buffer.arena_offset) + int(buffer.logical_bytes))
  scratch = []
  for entry in manifest["scratch"]:
    buffer = frames.get(entry["name"])
    if buffer is None:
      raise MeasureError("RVV_VIEWS_MISMATCH", f"scratch {entry['name']!r} is not an Arena buffer")
    if int(buffer.logical_bytes) != entry["bytes"]:
      raise MeasureError(
        "RVV_VIEWS_MISMATCH",
        f"scratch {entry['name']!r} is {entry['bytes']} B in the binding "
        f"and {buffer.logical_bytes} B in the layout",
      )
    scratch.append(
      {"id": entry["name"], "offset": int(buffer.arena_offset), "bytes": int(buffer.logical_bytes)}
    )
  for row_ in sorted(
    (frames[entry["name"]] for entry in manifest["scratch"]), key=lambda item: item.arena_offset
  ):
    stripe_round = row_.stripe_bytes * row_.banks
    if row_.arena_offset != (cursor + stripe_round - 1) // stripe_round * stripe_round:
      raise MeasureError(
        "RVV_VIEWS_MISMATCH",
        f"scratch {row_.buffer_id!r} must sit contiguously after the operand Frame range",
      )
    cursor = int(row_.arena_offset) + int(row_.logical_bytes)
  envelope = max(int(buffer.arena_offset) + int(buffer.logical_bytes) for buffer in frames.values())
  if envelope > int(layout.reserved_bytes):
    raise MeasureError(
      "FRAME_OVER_CAPACITY",
      f"the Frame envelope {envelope} B exceeds the compiled reservation {layout.reserved_bytes} B",
    )
  try:
    load_program(program, hw, sim, actual_bindings=bindings)
  except (ValueError, TypeError) as exc:
    raise MeasureError("CONTROL_PLANE_REJECTED", str(exc)) from exc
  return {
    "fields": {
      "schema_version": program.schema_version,
      "compiler_abi": program.compiler_abi,
      "artifact_hash": program.artifact_hash,
      "source_hash": program.source_hash,
    },
    "mlir": str(mlir),
    "regions": sorted(regions, key=lambda item: item["offset"]),
    "scratch_buffers": scratch,
    "globals": {
      grow.name: size for grow, size in zip(globals_, (r["bytes"] for r in regions), strict=True)
    },
    "reserved_bytes": int(layout.reserved_bytes),
    "per_bank_bytes": [int(x) for x in layout.per_bank_bytes],
    "envelope_bytes": envelope,
    "program": program,
    "hw": hw,
    "sim": sim,
    "bindings": bindings,
  }


# ---------------------------------------------------------------------------------------------------
# the real build: both fixed slots, audited and measured
# ---------------------------------------------------------------------------------------------------
def _toolchain() -> Path:
  if not mk.TOOLCHAIN.is_dir():
    raise MeasureError("NO_TOOLCHAIN", f"{mk.TOOLCHAIN} missing (cn env seed pulls the locked archive)")
  return mk.TOOLCHAIN


def open_table() -> dict[str, Any]:
  try:
    table = json.loads(TABLE.read_text())
  except (OSError, json.JSONDecodeError) as exc:
    raise MeasureError("COVERAGE_TABLE_MISMATCH", f"{TABLE}: {exc}") from exc
  return table


def table_digest(table: Mapping[str, Any]) -> str:
  """The pin the Loader re-derives: sha256 of the class-table projection ({schema, classes})."""
  from pipeline_validator.package.seal import coverage_table_projection

  return _sha(coverage_table_projection(table))


def audit(
  body: bytes,
  table: Mapping[str, Any],
  *,
  kernel: Mapping[str, Any] | None = None,
  entry_offset: int = 0,
) -> dict[str, Any]:
  from pipeline_validator.package import instruction_coverage as ic

  try:
    count = ic.audit_text(body, table)
    loop_report = ic.audit_controlled_loops(
      body, table, entry_offset=entry_offset, require_terminal=(kernel is not None)
    )
    if kernel is not None:
      ic.verify_helper_sequence(
        {"helper_sequence": loop_report["reachable_helper_sequence"]}, kernel["helpers"]
      )
      ic.verify_recurrence_fp_ops(loop_report, kernel)
      ic.verify_widen_counts(loop_report, kernel)
  except ic.InstructionCoverageError as exc:
    raise MeasureError(exc.code, str(exc)) from exc
  if count != len(body) // 4:
    raise MeasureError("COVERAGE_COUNT_MISMATCH", f"decoded {count} != {len(body) // 4} words")
  report: dict[str, Any] = {
    "instruction_count": count,
    "loops": loop_report["loops"],
    "effective_forms": loop_report["effective_forms"],
  }
  coverage_report = getattr(ic, "coverage_report", None)
  if coverage_report is not None:
    detail = coverage_report(body, table)
    report["forms"] = detail.get("forms", {})
    report["classes"] = detail.get("classes", {})
    report["helper_sequence"] = detail.get("helper_sequence", [])
  return report


def _provenance(source: Path, row: dict[str, Any]) -> dict[str, str]:
  source_text = source.read_text()
  inputs = {
    "source": source_text,
    INCLUDE: (H / "kernels/library" / INCLUDE).read_text(),
    "cn_layout.json": (H / "protocol/generated/cn_layout.json").read_text(),
    "cn_messages.h": (H / "protocol/generated/cn_messages.h").read_text(),
  }
  if f'"{C050_INCLUDE}"' in source_text:
    inputs[C050_INCLUDE] = (H / "kernels/library" / C050_INCLUDE).read_text()
  for slot in ("a", "b"):
    inputs[f"slot_{slot}.ld"] = (row["library_dir"] / f"slot_{slot}.ld").read_text()
  return {
    "builder": json.loads((H / "env/image.lock").read_text())["tag"],
    "toolchain_lock_sha256": json.loads((H / "env/tools.lock").read_text())["rv32_toolchain"]["sha256"],
    "source_sha256": _sha(
      json.dumps({name: _sha(text.encode()) for name, text in inputs.items()}, sort_keys=True).encode()
    ),
  }


def link_slot_text(
  source: Path, build: Path, slot: dict[str, Any], kernel_id: str, tool: Path
) -> tuple[bytes, bytes]:
  """Assemble staged source and link one independently checked, fixed RV32 slot."""
  obj, image = f"{source.stem}.o", f"{source.stem}.elf"
  mk._run(
    [
      str(tool / "clang"),
      "--target=riscv32-unknown-elf",
      f"-march={MARCH}",
      f"-mabi={MABI}",
      "-mcmodel=medany",
      "-ffreestanding",
      "-fno-builtin",
      "-Wa,--no-warn",
      "-I.",
      "-c",
      source.name,
      "-o",
      obj,
    ],
    cwd=build,
  )
  readelf = str(tool / "riscv64-unknown-elf-readelf")
  scalar.text_bytes_of(
    scalar.section_table(mk._run([readelf, "-SW", obj], cwd=build)),
    slot,
    f"slot {slot['name']} object",
    kernel_id,
  )
  try:
    mk._run(
      [
        str(tool / "riscv64-unknown-elf-ld.bfd"),
        "-m",
        "elf32lriscv",
        "-T",
        "slot.ld",
        f"--entry={source.stem}",
        "-o",
        image,
        obj,
      ],
      cwd=build,
    )
  except MeasureError as exc:
    raise MeasureError("LINK_FAILED", f"slot {slot['name']}: {exc.detail}") from exc
  sections = mk._run([readelf, "-SW", "-l", image], cwd=build)
  elf = (build / image).read_bytes()
  scalar.check_relocatable(elf, build)
  body = scalar.check_image(elf, slot, sections, kernel_id)
  (build / f"{source.stem}.dis").write_text(mk._run([str(tool / "llvm-objdump"), "-d", image], cwd=build))
  return elf, body


def measure(
  binding: dict[str, Any], config: dict[str, Any], row: dict[str, Any], control: dict[str, Any], out: Path
) -> dict[str, Any]:
  """Assemble, link, audit and measure both fixed slots; write the shared slot freeze."""
  source = row["source_path"]
  if not source.is_file():
    raise MeasureError("NO_SOURCE", f"{source} is absent: no authored image exists")
  tool = _toolchain()
  slots = vme.slot_table(config)
  vme.check_link_scripts(row, slots)
  table = open_table()
  manifest = binding["manifest_kernel"]
  kernel_id = manifest["kernel_id"]
  out.mkdir(parents=True, exist_ok=True)
  provenance = _provenance(source, row)
  texts: dict[str, bytes] = {}
  images: dict[str, dict[str, Any]] = {}
  audits: dict[str, dict[str, Any]] = {}
  for slot in slots:
    build = out / "measure" / slot["name"]
    build.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, build / source.name)
    shutil.copyfile(row["library_dir"] / f"slot_{slot['name'].lower()}.ld", build / "slot.ld")
    shutil.copyfile(H / "kernels/library" / INCLUDE, build / INCLUDE)
    if f'"{C050_INCLUDE}"' in source.read_text():
      shutil.copyfile(H / "kernels/library" / C050_INCLUDE, build / C050_INCLUDE)
    scalar._cut_csrs(build)
    elf, body = link_slot_text(source, build, slot, kernel_id, tool)
    audits[slot["name"]] = audit(body, table, kernel=manifest)
    if "assembly" in binding and not audits[slot["name"]]["forms"].get("vzext.vf2"):
      raise MeasureError("INSTRUCTION_NOT_COVERED", "alternate assembly requires proved integer widening")
    texts[slot["name"]] = body
    images[slot["name"]] = {"slot": slot, "elf": elf, "body": body, "image_sha256": _sha(elf)}
  if len(set(texts.values())) != 1:
    raise MeasureError("IMAGE_DIFFERS_BETWEEN_SLOTS", "the slots' text differs")
  counts = {name: value["instruction_count"] for name, value in audits.items()}
  if len(set(counts.values())) != 1:
    raise MeasureError("COVERAGE_COUNT_MISMATCH", f"per-slot counts differ: {counts}")

  # The class pin contributes to both slot hashes in the frozen T-32 source
  # map. Rebuild old programs under their exact old authority, never by name.
  from pipeline_validator.package.instruction_coverage import WIDEN_CLASS
  from pipeline_validator.package.seal import c049_coverage_table

  try:
    digest = table_digest(table if WIDEN_CLASS in audits["A"]["classes"] else c049_coverage_table(table))
  except binding_ir.PackageError as exc:
    raise MeasureError(exc.code, str(exc)) from exc

  constraints = config["constraints"]
  text_bytes = len(texts["A"])
  if text_bytes > constraints["itcm_bytes"]:
    raise MeasureError("TEXT_EXCEEDS_CAPACITY", f"{text_bytes} > {constraints['itcm_bytes']}")
  # scratch is a Frame budget, never DTCM: the data side is the proven stack only (zero here).
  frame = control["envelope_bytes"]
  reserved = int(control["reserved_bytes"])
  per_bank = [int(x) for x in control["per_bank_bytes"]]
  if sum(per_bank) != reserved:
    raise MeasureError(
      "FRAME_RESERVATION_MISMATCH",
      f"sum(per_bank_bytes)={sum(per_bank)} != layout.reserved_bytes={reserved}",
    )
  banks = scalar.bank_proof(config, frame, reserved_bytes=reserved)
  if len(per_bank) != banks["banks"]:
    raise MeasureError(
      "FRAME_RESERVATION_MISMATCH",
      f"per_bank_bytes has {len(per_bank)} banks != {banks['banks']}",
    )
  scratch_bytes = sum(int(item["bytes"]) for item in control["scratch_buffers"])
  freeze = {
    "schema": "cn_slot_freeze/v1",
    "kernel": binding["kernel"],
    "kernel_id": kernel_id,
    "kernel_version": manifest["kernel_version"],
    "isa": {
      "march": MARCH,
      "mabi": MABI,
      "mcmodel": "medany",
      "note": "the C049 RVV ISA set: no VME declaration/mode instructions are encodable here",
    },
    "frame": {
      "base_register": "a0",
      "live_bytes_per_context": frame,
      "reserved_bytes_per_context": control["reserved_bytes"],
      "regions": control["regions"],
      "scratch": control["scratch_buffers"],
      "stripe_round_bytes": banks["stripe_round_bytes"],
      "reservation_bytes_per_context": banks["frame_reservation_bytes_per_context"],
    },
    "helper_sequence": [
      {"name": helper["name"], "csr": helper["csr"], "params": helper["params"]}
      for helper in manifest["helpers"]
    ],
    "clobber": manifest["clobber"],
    "instruction_coverage": {"table_sha256": digest, "instruction_count": counts["A"]},
    "resource_manifest": {
      "text_bytes": text_bytes,
      "static_data_bytes": 0,
      "stack_bytes": 0,
      "scratch_bytes": scratch_bytes,
      "frame_live_bytes": frame,
      "frame_reservation_bytes": banks["frame_reservation_bytes_per_context"],
      "bound_source": "static_analysis",
    },
    "slots": [
      {
        "name": slot["name"],
        "program_id": slot["program_id"],
        "entry": slot["text_base"],
        "text_base": slot["text_base"],
        "text_bytes": len(images[slot["name"]]["body"]),
        "data_base": slot["data_base"],
        "data_bytes": 0,
        "image_sha256": images[slot["name"]]["image_sha256"],
        "stack_bytes": 0,
        "scratch_bytes": 0,
        "spill_bytes": 0,
        "instruction_count": counts[slot["name"]],
        "elf": f"{slot['name']}/image.elf",
      }
      for slot in slots
    ],
    "slot_geometry": {
      "program_slots": constraints["program_slots"],
      "itcm_bytes": constraints["itcm_bytes"],
      "dtcm_bytes": constraints["dtcm_bytes"],
      "itcm_origin": mk.ITCM_ORIGIN,
      "dtcm_origin": mk.DTCM_ORIGIN,
      "text_bytes_per_slot": slots[0]["text_bytes_per_slot"],
      "data_bytes_per_slot": slots[0]["data_bytes_per_slot"],
      "rule": (
        "slot k owns the k-th equal part of ITCM and DTCM; the link scripts state exactly these regions"
      ),
    },
    "bank_capacity": banks,
    "provenance": provenance,
  }
  (out / "slot_freeze.json").write_text(json.dumps(freeze, indent=2, sort_keys=True) + "\n")
  return {
    "freeze": freeze,
    "images": images,
    "audits": audits,
    "control": control,
    "provenance": provenance,
  }


# ---------------------------------------------------------------------------------------------------
# publication: two sealed packages, one freeze, one release
# ---------------------------------------------------------------------------------------------------
def independent_target(binding_target: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
  params = {p["name"]: p["value"] for p in json.loads(UPSTREAM_PARAMS.read_text())["params"]}
  return {
    **binding_target,
    "rvv_vlen": params["rvv_vlen_bits"],
    "context_count": config["constraints"]["context_count"],
  }


def publish(
  binding: dict[str, Any],
  config: dict[str, Any],
  control: dict[str, Any],
  measured: dict[str, Any],
  out: Path,
  *,
  published: Path,
) -> dict[str, Any]:
  from pipeline_validator.compiled_program import serialize_compiled_program
  from pipeline_validator.package import PackageError, encode, load_file, seal
  from pipeline_validator.package.slot_freeze import freeze_digest, verify_slot_freeze

  freeze = measured["freeze"]
  commitment = freeze_digest(freeze)
  manifest = binding["manifest_kernel"]
  standalone = _is_standalone_rvv(manifest)
  sealed_profile = _sealed_numeric_profile_id()
  family = str(control["family"])
  sealed_equation = binding_ir.canonical_equations()[family]
  provenance = measured["provenance"]
  compiled_text = serialize_compiled_program(control["program"])
  reports: dict[str, dict[str, Any]] = {}
  loaded: dict[str, Any] = {}
  for slot in vme.slot_table(config):
    image = measured["images"][slot["name"]]
    body = image["body"]
    entry_base = {k: v for k, v in manifest.items() if k != "entry_class"} if standalone else manifest
    entry = {
      **entry_base,
      **({"equation": sealed_equation, "numeric_profile": sealed_profile} if standalone else {}),
      "ins": [{k: v for k, v in view.items() if k != "external"} for view in manifest["ins"]],
      "outs": [{k: v for k, v in view.items() if k != "external"} for view in manifest["outs"]],
      "linked_slot": {
        "slot": slot["name"],
        "program_id": slot["program_id"],
        "entry": slot["text_base"],
        "text_base": slot["text_base"],
        "text_bytes": len(body),
        "data_base": slot["data_base"],
        "data_bytes": 0,
        "image_sha256": image["image_sha256"],
        "freeze_sha256": commitment,
      },
      "instruction_coverage": freeze["instruction_coverage"],
    }
    resource = freeze["resource_manifest"]
    package = {
      "package_schema": "cn_package/v1",
      "control_plane": control["fields"],
      "image": {
        "bytes_sha256": image["image_sha256"],
        "text_bytes": len(body),
        "entry": slot["text_base"],
        "link_layout": {
          "text_base": slot["text_base"],
          "text_bytes": len(body),
          "data_base": slot["data_base"],
          "data_bytes": 0,
        },
        "provenance": provenance,
      },
      "binding_manifest": {"kernels": [entry]},
      "resource_manifest": {
        "text_bytes": resource["text_bytes"],
        "static_data_bytes": resource["static_data_bytes"],
        "stack_bytes": resource["stack_bytes"],
        "scratch_bytes": resource["scratch_bytes"],
        "bound_source": resource["bound_source"],
      },
      "target_fingerprint": binding["target"],
      "numeric_profile_id": sealed_profile if standalone else binding["numeric_profile_id"],
      "patch_mask": [],
    }
    try:
      sealed = seal(
        package,
        compiled_text=compiled_text,
        hw=control["hw"],
        sim=control["sim"],
        actual_bindings=control["bindings"],
        slot_freeze=freeze,
      )
    except PackageError as exc:
      raise MeasureError("SEAL_REFUSED", f"{exc.code}: {exc.detail}") from exc
    slot_dir = out / slot["name"]
    slot_dir.mkdir(parents=True, exist_ok=True)
    (slot_dir / "image.elf").write_bytes(image["elf"])
    (slot_dir / "compiled_program.json").write_text(compiled_text)
    (slot_dir / "package.json").write_text(encode(sealed))
    try:
      loaded[slot["name"]] = load_file(
        slot_dir / "package.json",
        compiled_path=slot_dir / "compiled_program.json",
        hw=control["hw"],
        sim=control["sim"],
        actual_bindings=control["bindings"],
        image_path=slot_dir / "image.elf",
        target=independent_target(binding["target"], config),
        slot_freeze=freeze,
      )
    except PackageError as exc:
      raise MeasureError("LOAD_REFUSED", f"{exc.code}: {exc.detail}") from exc
    reports[slot["name"]] = {
      "package": f"{slot['name']}/package.json",
      "image": f"{slot['name']}/image.elf",
      "package_hash": sealed["package_hash"],
      "image_sha256": sealed["image"]["bytes_sha256"],
      "text_bytes": sealed["image"]["text_bytes"],
      "instruction_count": sealed["binding_manifest"]["kernels"][0]["instruction_coverage"][
        "instruction_count"
      ],
    }
  freeze["packages"] = {
    slot["name"]: {
      "path": f"{slot['name']}/package.json",
      "program_id": slot["program_id"],
      "version": manifest["kernel_version"],
      "package_hash": reports[slot["name"]]["package_hash"],
      "image_sha256": reports[slot["name"]]["image_sha256"],
    }
    for slot in vme.slot_table(config)
  }
  verify_slot_freeze(freeze, loaded)
  (out / "slot_freeze.json").write_text(json.dumps(freeze, indent=2, sort_keys=True) + "\n")
  release = {
    "schema": "cn_program_scenario/v1",
    "name": f"{binding['kernel']}_rvv",
    "slot_freeze": "slot_freeze.json",
    "slots": {
      slot["name"]: {
        "package": f"{slot['name']}/package.json",
        "package_hash": reports[slot["name"]]["package_hash"],
        "hbm_iova": HBM_PROGRAM_BASE + slot["text_base"],
      }
      for slot in vme.slot_table(config)
    },
    "launch_bindings": {
      name: {
        "base_iova": binding_.base_iova,
        "size_bytes": binding_.size_bytes,
        "permissions": binding_.permissions,
      }
      for name, binding_ in control["bindings"].items()
    },
    "release": {
      "freeze_sha256": commitment,
      "image_sha256": {name: reports[name]["image_sha256"] for name in reports},
    },
  }
  (out / "release.yaml").write_text(yaml.safe_dump(release, sort_keys=False))
  build_report = {
    "schema": "cn_rvv_build_report/v1",
    "kernel": binding["kernel"],
    "kernel_id": manifest["kernel_id"],
    "family": measured["control"].get("family", ""),
    "source": str(measured["source"].relative_to(H)) if measured.get("source") else "",
    "frame": {
      "regions": freeze["frame"]["regions"],
      "scratch": freeze["frame"]["scratch"],
      "live_bytes_per_context": freeze["frame"]["live_bytes_per_context"],
      "reserved_bytes_per_context": freeze["frame"]["reserved_bytes_per_context"],
    },
    "instruction_coverage": freeze["instruction_coverage"],
    "slots": {name: measured["audits"][name] for name in measured["audits"]},
    "packages": reports,
    "release": "release.yaml",
  }
  (out / "rvv_build_report.json").write_text(json.dumps(build_report, indent=2, sort_keys=True) + "\n")
  return {
    "packages": reports,
    "release": str(published / "release.yaml"),
    "slot_freeze": str(published / "slot_freeze.json"),
  }


def build(
  binding: dict[str, Any],
  config: dict[str, Any],
  out: Path,
  *,
  row: dict[str, Any] | None = None,
) -> dict[str, Any]:
  """The whole C049 chain for one authored binding, published atomically.

  Same publication entry as the scalar class: everything is measured, sealed and reloaded inside a
  staging directory under ``out``; only after both slots' read-only Loader reloads and the slot
  freeze cross-check succeed are the products moved into ``out``. A refusal at any step leaves the
  output directory as it was found (no A/B package, no release, no freeze behind).
  """
  if row is None:
    row = row_for(binding)
    # As with cu_frame, the alternate assembly shares the original MLIR,
    # Frame, views and helpers. A collection can never redirect a source.
    if "assembly" in binding:
      assembly = binding["assembly"]
      if not isinstance(assembly, str) or not re.fullmatch(r"[A-Za-z_]\w*", assembly, re.ASCII):
        raise MeasureError("IDENTITY_MISMATCH", "invalid standalone RVV assembly stem")
      row = {**row, "source_path": row["library_dir"] / f"{assembly}.S"}
  else:
    if "assembly" in binding:
      raise MeasureError("IDENTITY_MISMATCH", "collection source cannot be overridden")
    if not Path(row["source_path"]).is_file():
      raise MeasureError("NO_SOURCE", f"source {row['source_path']} is absent")
    if (
      binding["kernel"] != row["kernel"]
      or Path(row["source_path"]).stem != row["kernel"]
      or binding["manifest_kernel"].get("kernel_id") != row["kernel_id"]
    ):
      raise MeasureError(
        "IDENTITY_MISMATCH", "binding kernel and collection source must name the same image"
      )
  verified = verify_manifest(binding, config)
  control = compile_control(binding, row)
  control["family"] = verified["family"]
  out = Path(out)
  out.mkdir(parents=True, exist_ok=True)
  with TemporaryDirectory(dir=out) as scratch:
    stage = Path(scratch)
    measured = measure(binding, config, row, control, stage)
    measured["source"] = row["source_path"]
    report = publish(binding, config, control, measured, stage, published=out)
    for product in stage.iterdir():
      product.rename(out / product.name)
  return {**report, "reload_identical": True}
