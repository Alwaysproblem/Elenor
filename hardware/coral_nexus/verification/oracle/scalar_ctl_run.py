"""C038 scalar control kernel oracle runner and acceptance CLI (W7-02 / W5-02).

One callable entry point for the real-run acceptance:
  * `load_case(...)` resolves a sealed package (`package_dir` or `slot_freeze.json` + slot), the
    binding's `launch_descriptors`, the L2 slot bindings and the writable task frame, then
    `run_case` drives the real linked `image.elf` on the pinned Spike reference
    (`spike_ref_driver` + `nexus_extend` scalar helper model) and checks:
      - independent golden output bytes (never inferred from the DUT/package),
      - the committed `golden_output.bin` produced by the kernel build (when present),
      - both MFE transfer directions in the final memory, and a Frame untouched outside the
        descriptors,
      - helper retire stream order (`mfe_submit/wait` pairs, `signal_phase`, `task_ret` last) and
        each helper's published offset and CSR number against the committed freeze,
      - the retire stream against the published image: count and straight-line order from the
        freeze row, every retired word equal to the `image.elf` bytes at its pc,
      - the fflags path against the independent `bitwise_scalar` model, record by record,
      - once-only delivery of the scheduled environment completions,
      - a clean retire-chain exit (`task_exit`), and
      - an optional DUT retire/memory comparison (`--dut-retire`).
  * Package authentication is delegated to the sealed C037 read-only Loader (`load_file`): the
    codec, the semantic `load_program`, the image ELF cross-check and the `linked_slot` /
    `slot_freeze` commitment all run there. The grading consumes only that Loader-verified package
    and the freeze its `linked_slot` commits; it re-derives none of the Loader's checks.

CLI:
  python scalar_ctl_run.py --binding H/kernels/bindings/scalar_ctl_v1.yaml \
      --package-dir out/package/A --input-file out/golden_input.bin --out report.json
  python scalar_ctl_run.py --binding ... --freeze out/slot_freeze.json --slot B --out report.json
"""

from __future__ import annotations

import hashlib
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import bitwise_scalar as bs
import nexus_extend as ne
import oracle_main as om
import spike_ref_driver as srd
import yaml

HERE = Path(__file__).resolve().parent
H = HERE.parents[1]
REPO = H.parents[1]

for _p in (str(REPO), str(H / "scripts" / "lib")):
  if _p not in sys.path:
    sys.path.insert(0, _p)

try:  # the sealed Loader + control plane are host-side only; degrade to a clear error at use.
  import package_build

  from pipeline_validator.config import HardwareConfig, SimConfig  # noqa: F401
  from pipeline_validator.package import PackageError, load_file
except ImportError:  # pragma: no cover
  package_build = None  # type: ignore[assignment]
  PackageError = Exception  # type: ignore[assignment,misc]
  load_file = None  # type: ignore[assignment]

DEFAULT_FRAME_BASE = 0x00040000
# C038 task frame reservation: descriptor frame_offsets reach 1024+bytes (output stripe), so the
# default is the declared 2048 reservation, not the older 32-word guess. --frame-length still wins.
DEFAULT_FRAME_LENGTH = 2048
DEFAULT_OUTPUT_FILL = 0xEE
FRAME_FILL = 0xCD  # the task frame starts as this fill byte; only descriptors may overwrite it
# Retire-record provenance tags written by spike_ref_driver.py.
ISA_SOURCE = "spike_isa_ref"
HELPER_SOURCE = "nexus_extend"
# The three architectural CSRs that hold the FP flag state: fflags, frm and fcsr (= {frm, fflags}).
FLAG_CSRS = (0x001, 0x002, 0x003)


class ScalarCaseError(Exception):
  def __init__(self, code: str, detail: str = "") -> None:
    super().__init__(f"{code}: {detail}" if detail else code)
    self.code = code
    self.detail = detail


def _sha(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


@dataclass
class ScalarCase:
  """One fully-resolved oracle run for a scalar control package."""

  slot: str
  elf_path: Path
  entry_pc: int
  package: dict[str, Any] | None
  binding: dict[str, Any]
  kernel: dict[str, Any]
  descriptors: list[dict[str, Any]]
  bindings: dict[str, dict[str, int]]
  frame_base: int
  frame_length: int
  input_bytes: bytes
  expected_bytes: bytes
  golden_file_bytes: bytes | None
  golden_input_bytes: bytes | None
  out_range: dict[str, int]
  env_events: list[dict[str, Any]]
  l2_source: str
  freeze_dir: Path | None = None
  freeze: dict[str, Any] | None = None  # the committed slot_freeze.json (Loader-verified digest)
  verified: dict[str, Any] = field(default_factory=dict)
  wait_events: list[Any] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Resolution helpers (sealed/binding documents only; nothing guessed).
# ---------------------------------------------------------------------------


def _kernel_doc(binding: dict[str, Any], package: dict[str, Any] | None) -> dict[str, Any]:
  if package is not None:
    kernels = ((package.get("binding_manifest") or {}).get("kernels")) or []
    if len(kernels) != 1:
      raise ScalarCaseError("PACKAGE_KERNELS", f"expected exactly one kernel, got {len(kernels)}")
    return kernels[0]
  manifest = binding.get("manifest_kernel")
  if isinstance(manifest, dict):
    return manifest
  raise ScalarCaseError("BINDING_KERNEL", "no manifest_kernel in binding and no package given")


def _launch_descriptors(kernel: dict[str, Any], binding: dict[str, Any]) -> list[dict[str, Any]]:
  descs = kernel.get("launch_descriptors") or binding.get("launch_descriptors") or []
  if not descs:
    raise ScalarCaseError(
      "DESCRIPTORS_MISSING", "no launch_descriptors in binding_manifest kernel or binding"
    )
  return [dict(d) for d in descs]


def _view_handles(kernel: dict[str, Any], binding: dict[str, Any]) -> dict[str, str]:
  """`{handle: permission}` from the canonical ins/outs views."""
  out: dict[str, str] = {}
  for side, perm in (("ins", "r"), ("outs", "w")):
    for v in kernel.get(side) or binding.get(side) or []:
      handle = str(v.get("handle"))
      out[handle] = str(v.get("permission", perm))
  return out


def _ranges_from(doc: Any) -> dict[str, dict[str, Any]]:
  """Collect `name -> {base,length}` from dict-/list-shaped tables or GlobalBinding objects."""
  out: dict[str, dict[str, Any]] = {}
  items: Any
  if isinstance(doc, dict):
    items = doc.items()
  elif isinstance(doc, list):
    items = enumerate(doc)
  else:
    return out
  for key, rng in items:
    if isinstance(rng, dict):
      name = rng.get("name") or rng.get("handle") or rng.get("global") or rng.get("id") or key
      base = rng.get("base", rng.get("address", rng.get("base_iova")))
      length = rng.get("length", rng.get("bytes", rng.get("size", rng.get("size_bytes"))))
      access = str(rng.get("access", rng.get("permission", rng.get("permissions", ""))))
    else:  # GlobalBinding-like object
      name = getattr(rng, "name", key)
      base = getattr(rng, "base_iova", getattr(rng, "base", None))
      length = getattr(rng, "size_bytes", getattr(rng, "length", None))
      access = str(getattr(rng, "permissions", getattr(rng, "access", "")))
    if name is None or base is None or length is None:
      continue
    out[str(name)] = {"base": int(base), "length": int(length), "access": access}
  return out


def _resolve_l2_slots(
  *,
  descriptors: list[dict[str, Any]],
  kernel: dict[str, Any],
  binding: dict[str, Any],
  package: dict[str, Any] | None,
  compiled: dict[str, Any] | None,
  actual_bindings: dict[str, Any] | None,
  overrides: dict[str, int],
) -> tuple[dict[str, dict[str, int]], str]:
  """Resolve `handle -> {base,length}` for every descriptor handle.

  Order: explicit overrides > binding globals/slots > view_map > compiled/control-plane
  bindings mapped through `actual_view` (`l2.<global>`) > permission-ordered fallback.
  """
  needed = {d["handle"] for d in descriptors}
  out: dict[str, dict[str, int]] = {}

  for handle in needed:
    if handle in overrides:
      out[handle] = {"base": overrides[handle], "length": overrides.get(f"{handle}:length", 0)}

  source = "cli-override"

  if set(out) != needed:
    source = ""
    for cand_name, cand in (
      ("binding.globals", binding.get("globals")),
      ("binding.slots", binding.get("slots")),
      ("binding.l2_slots", binding.get("l2_slots")),
      ("kernel.view_map", kernel.get("view_map")),
      ("binding.view_map", binding.get("view_map")),
      ("binding.launch_map", binding.get("launch_map")),
    ):
      ranges = _ranges_from(cand)
      hits = {h: r for h, r in ranges.items() if h in needed}
      if hits:
        out.update(hits)
        source = cand_name
        break

    # Map each handle's `actual_view` ("l2.<global>") onto the control-plane bindings.
    global_ranges = (
      _ranges_from(actual_bindings)
      or _ranges_from((compiled or {}).get("globals"))
      or _ranges_from((package or {}).get("globals"))
    )
    for side in ("ins", "outs"):
      for v in kernel.get(side) or binding.get(side) or []:
        handle = str(v.get("handle"))
        if handle in out or handle not in needed:
          continue
        view = str(v.get("actual_view") or "")
        gname = view.split(".", 1)[-1] if "." in view else view
        if gname in global_ranges:
          out[handle] = global_ranges[gname]
          source = source or "control_plane.bindings(actual_view)"

    if set(out) != needed:
      # Permission-ordered fallback: ins handles take readable globals, outs writable ones.
      handles = _view_handles(kernel, binding)
      readable = [n for n, r in global_ranges.items() if "r" in str(r.get("access", ""))]
      writable = [n for n, r in global_ranges.items() if "w" in str(r.get("access", ""))]
      r_i = w_i = 0
      for d in descriptors:
        h = d["handle"]
        if h in out:
          continue
        perm = handles.get(h, "")
        if perm == "r" and r_i < len(readable):
          out[h] = global_ranges[readable[r_i]]
          r_i += 1
        elif perm == "w" and w_i < len(writable):
          out[h] = global_ranges[writable[w_i]]
          w_i += 1
      source = source or "control_plane.bindings(permission-ordered)"

  if set(out) != needed:
    raise ScalarCaseError(
      "SLOTS_UNRESOLVED", f"no L2 range for handles {sorted(needed - set(out))}; pass --l2 <handle>=<base>"
    )
  for handle, rng in out.items():
    if rng["length"] <= 0:
      for d in descriptors:
        if d["handle"] == handle:
          rng["length"] = max(rng["length"], d["slot_offset"] + d["bytes"])
  return out, source


def _find_golden_file(package_dir: Path | None, freeze_dir: Path | None, name: str) -> bytes | None:
  for base in (package_dir, freeze_dir):
    if base is None:
      continue
    for cand in (base / name, base.parent / name):
      if cand.is_file():
        return cand.read_bytes()
  return None


# `linked_slot` authentication is NOT re-implemented here: `load_file` already runs
# `slot_freeze.check_measurements` (image sha/entry/layout/freeze cross-hash) and the semantic
# loader over the wrapped CompiledProgram. Duplicating it would create a second convention.

# ---------------------------------------------------------------------------
# Case loading / execution.
# ---------------------------------------------------------------------------


def load_case(
  *,
  binding_path: Path,
  package_dir: Path | None = None,
  freeze_path: Path | None = None,
  slot: str | None = None,
  config_path: Path | None = None,
  frame_base: int = DEFAULT_FRAME_BASE,
  frame_length: int = DEFAULT_FRAME_LENGTH,
  l2_overrides: dict[str, int] | None = None,
  input_bytes: bytes | None = None,
  output_fill: int = DEFAULT_OUTPUT_FILL,
  expect_hex: bytes | None = None,
  expect_addend: int | None = None,
  event_ordinals: tuple[int, int] = (1, 4095),
  max_steps: int = 4096,
) -> ScalarCase:
  """Resolve everything the real run needs from sealed/binding documents."""
  if not binding_path.is_file():
    raise ScalarCaseError("BINDING_MISSING", str(binding_path))
  binding = yaml.safe_load(binding_path.read_text())

  if package_build is None or load_file is None:
    raise ScalarCaseError("LOADER_UNAVAILABLE", "pipeline_validator/package_build import failed")
  try:
    _ctrl_fields, _ctrl_text, (hw, sim, actual_bindings) = package_build.control_plane(
      str(binding.get("kernel"))
    )
  except Exception as exc:  # BuildError(AUTHORED) for unknown kernels
    raise ScalarCaseError("CONTROL_PLANE_FAILED", f"{type(exc).__name__}: {exc}") from exc

  cfg_path = config_path or (H / "configs" / "cs1_c2.yaml")
  config = yaml.safe_load(cfg_path.read_text()) if cfg_path.is_file() else {}
  target = package_build.independent_target(binding.get("target") or {}, config)

  slot_name = slot or "A"
  freeze_doc: dict[str, Any] | None = None
  freeze_dir: Path | None = None
  package_dir_r: Path | None = package_dir

  if freeze_path is not None:
    if slot_name not in ("A", "B"):
      raise ScalarCaseError("SLOT_UNKNOWN", f"slot must be A or B, got {slot_name!r}")
    freeze_doc = json.loads(freeze_path.read_text())
    freeze_dir = freeze_path.parent
    # The freeze's packages mapping only records identity; the package itself always lives at
    # the known `<freeze_dir>/<slot>/package.json` (`cn package --out dir` layout). A path taken
    # from the unverified index would let a forged index point anywhere.
    package_dir_r = freeze_dir / slot_name
    pkgs = freeze_doc.get("packages") or {}
    if slot_name not in pkgs:
      raise ScalarCaseError("SLOT_MISSING", f"{slot_name} not in slot_freeze.packages")
  elif package_dir_r is not None:
    # Auto-discover the shared freeze the way `cn package --out dir` lays it out.
    for cand in (package_dir_r / "slot_freeze.json", package_dir_r.parent / "slot_freeze.json"):
      if cand.is_file():
        freeze_doc = json.loads(cand.read_text())
        freeze_dir = cand.parent
        break

  if package_dir_r is None or not (package_dir_r / "package.json").is_file():
    raise ScalarCaseError("PACKAGE_MISSING", "pass --package-dir or --freeze")

  # The sealed read-only Loader is the ONLY authentication path (C037): compiled program codec +
  # semantic load_program + image ELF cross-check + slot_freeze commitment. Fails closed.
  package_path = package_dir_r / "package.json"
  compiled_path = package_dir_r / "compiled_program.json"
  image_path = package_dir_r / "image.elf"
  try:
    loaded = load_file(
      package_path,
      compiled_path=compiled_path,
      hw=hw,
      sim=sim,
      actual_bindings=actual_bindings,
      image_path=image_path,
      target=target,
      slot_freeze=freeze_doc,
    )
  except PackageError as exc:
    code = getattr(exc, "code", "PACKAGE_REJECTED")
    if code == "SLOT_FREEZE_MISMATCH" and freeze_doc is None:
      raise ScalarCaseError(
        "SLOT_FREEZE_MISSING", "linked_slot requires slot_freeze.json next to the package (or --freeze)"
      ) from exc
    raise ScalarCaseError(code, f"{getattr(exc, 'field', '$')}: {getattr(exc, 'detail', exc)}") from exc
  package = loaded.to_dict()

  kernel = _kernel_doc(binding, package)
  linked = kernel.get("linked_slot") or {}
  if slot is not None and linked.get("slot") and linked["slot"] != slot_name:
    raise ScalarCaseError(
      "SLOT_MISMATCH", f"requested {slot_name} but package linked_slot={linked['slot']}"
    )
  if freeze_doc is not None:
    pkg_entry = (freeze_doc.get("packages") or {}).get(str(linked.get("slot")))
    if pkg_entry and pkg_entry.get("package_hash") != loaded.package_hash:
      raise ScalarCaseError(
        "FREEZE_IDENTITY_MISMATCH",
        f"freeze packages.{linked.get('slot')}.package_hash != loaded {loaded.package_hash}",
      )
  verified: dict[str, Any] = {
    "loader": {"ok": True, "package_hash": loaded.package_hash},
    "linked_slot": {
      "ok": True,
      "slot": linked.get("slot"),
      "program_id": linked.get("program_id"),
      "freeze_sha256": linked.get("freeze_sha256"),
    },
  }

  descriptors = _launch_descriptors(kernel, binding)
  compiled: dict[str, Any] | None = None
  if compiled_path.is_file():
    compiled = json.loads(compiled_path.read_text())

  bindings, l2_source = _resolve_l2_slots(
    descriptors=descriptors,
    kernel=kernel,
    binding=binding,
    package=package,
    compiled=compiled,
    actual_bindings=actual_bindings,
    overrides=l2_overrides or {},
  )

  wait_events: list[dict[str, Any]] = kernel.get("wait_events") or binding.get("wait_events") or []
  env = {
    "descriptors": descriptors,
    "wait_events": wait_events,
    "bindings": bindings,
    "frame_base": frame_base,
    "frame_length": frame_length,
  }
  ne.scalar_env_from_dict(env)  # fail closed on a malformed env before touching Spike

  golden_input = _find_golden_file(package_dir_r, freeze_dir, "golden_input.bin")
  if input_bytes is None:
    if golden_input is None:
      raise ScalarCaseError("INPUT_MISSING", "pass --input-hex/--input-file or ship golden_input.bin")
    input_bytes = golden_input
  in_words = len(input_bytes) // 4
  in_desc = next((d for d in descriptors if d["direction"] == "l2_to_frame"), None)
  if in_desc is not None and len(input_bytes) != in_desc["bytes"]:
    raise ScalarCaseError(
      "INPUT_LENGTH", f"input {len(input_bytes)}B != descriptor bytes {in_desc['bytes']}"
    )

  out_desc = next((d for d in descriptors if d["direction"] == "frame_to_l2"), None)
  if out_desc is None:
    raise ScalarCaseError("OUTPUT_DESCRIPTOR", "no frame_to_l2 descriptor")
  out_rng = bindings[out_desc["handle"]]
  out_base = out_rng["base"] + out_desc["slot_offset"]
  out_range = {"address": out_base, "length": out_desc["bytes"]}

  golden_file = _find_golden_file(package_dir_r, freeze_dir, "golden_output.bin")
  if expect_hex is not None:
    expected = expect_hex
  elif expect_addend is not None:
    expected = b"".join(
      ((int.from_bytes(input_bytes[4 * i : 4 * (i + 1)], "little") + expect_addend) & 0xFFFFFFFF).to_bytes(
        4, "little"
      )
      for i in range(in_words)
    )
  elif golden_file is not None and golden_input is not None and input_bytes == golden_input:
    # The sealed golden output is the expectation ONLY for the exact sealed
    # input; any other input needs an explicit --expect-hex/--expect-file/
    # --expect-addend, never the golden file.
    expected = golden_file
  else:
    raise ScalarCaseError(
      "GOLDEN_MISSING",
      "no expectation: pass --expect-hex/--expect-file/--expect-addend; golden_output.bin "
      "is the expectation only for the exact golden_input.bin input",
    )
  if len(expected) != out_range["length"]:
    raise ScalarCaseError(
      "GOLDEN_LENGTH", f"expected {len(expected)}B != output range {out_range['length']}B"
    )

  n_desc = len(descriptors)
  env_events: list[dict[str, Any]] = []
  for d in descriptors:
    ordinal = (
      event_ordinals[0]
      if d["index"] == 0
      else (event_ordinals[1] if d["index"] == n_desc - 1 else 2 + d["index"])
    )
    env_events.append(
      {"step_ordinal": ordinal, "kind": "EVENT_DONE", "key": int(d["index"]), "status": "DONE"}
    )

  entry = int((package.get("image") or {}).get("entry", 0))
  return ScalarCase(
    slot=slot_name,
    elf_path=package_dir_r / "image.elf",
    entry_pc=entry,
    package=package,
    binding=binding,
    kernel=kernel,
    descriptors=descriptors,
    bindings=bindings,
    frame_base=frame_base,
    frame_length=frame_length,
    input_bytes=input_bytes,
    expected_bytes=expected,
    golden_file_bytes=golden_file,
    golden_input_bytes=golden_input,
    out_range=out_range,
    env_events=env_events,
    l2_source=l2_source,
    freeze_dir=freeze_dir,
    freeze=freeze_doc,
    verified=verified,
    wait_events=wait_events,
  )


def _spike_memory_regions(case: ScalarCase) -> list[tuple[int, int]]:
  """Page-aligned, merged backing regions covering the ELF spans, the task frame and L2 slots.

  Spike's default map (spike_simulator.cc) does not back 0x00040000 (frame) or the L2 launch
  windows, so they are declared explicitly — never relying on the ELF's link layout alone.
  """
  spans: list[tuple[int, int]] = [(case.frame_base, case.frame_length)]
  for rng in case.bindings.values():
    spans.append((rng["base"], max(rng["length"], 4)))
  layout = ((case.package or {}).get("image") or {}).get("link_layout") or {}
  for key_base, key_len in (("text_base", "text_bytes"), ("data_base", "data_bytes")):
    base, length = int(layout.get(key_base, 0)), int(layout.get(key_len, 0))
    # base may legitimately be 0 (slot A text); only length decides whether a span exists.
    if length:
      spans.append((base, length))
  page = 0x1000
  merged: list[tuple[int, int]] = []
  for base, length in sorted(spans):
    lo = base & ~(page - 1)
    hi = (base + length + page - 1) & ~(page - 1)
    if merged and lo <= merged[-1][0] + merged[-1][1]:
      start, span_len = merged[-1]
      merged[-1] = (start, max(span_len, hi - start))
    else:
      merged.append((lo, hi - lo))
  return merged


def build_request(
  case: ScalarCase,
  *,
  ctx_slot: int = 0,
  ctx_generation: int = 1,
  max_steps: int = 4096,
  output_fill: int = DEFAULT_OUTPUT_FILL,
) -> srd.TraceRequest:
  """Assemble the TraceRequest: ELF + entry + env + seeded memory, all from the case."""
  in_desc = next(d for d in case.descriptors if d["direction"] == "l2_to_frame")
  in_base = case.bindings[in_desc["handle"]]["base"] + in_desc["slot_offset"]
  out_desc = next(d for d in case.descriptors if d["direction"] == "frame_to_l2")
  out_base = case.bindings[out_desc["handle"]]["base"] + out_desc["slot_offset"]
  initial_memory = [
    {"address": in_base, "hex": case.input_bytes.hex()},
    {"address": out_base, "hex": (bytes([output_fill]) * out_desc["bytes"]).hex()},
    {"address": case.frame_base, "hex": (bytes([FRAME_FILL]) * case.frame_length).hex()},
  ]
  # Every descriptor's L2 range is dumped so the transfer proof can compare each slot with its
  # Frame stripe (order-preserving, de-duplicated; the golden/Frame/input ranges stay present).
  ranges: dict[tuple[int, int], None] = {
    (out_base, int(out_desc["bytes"])): None,
    (case.frame_base, case.frame_length): None,
    (in_base, int(in_desc["bytes"])): None,
  }
  for d in case.descriptors:
    slot = case.bindings[d["handle"]]["base"] + int(d["slot_offset"])
    ranges[(slot, int(d["bytes"]))] = None
  read_ranges = [{"address": addr, "length": length} for addr, length in ranges]
  return srd.TraceRequest(
    elf_path=str(case.elf_path),
    entry_pc=case.entry_pc,
    ctx_slot=ctx_slot,
    ctx_generation=ctx_generation,
    max_steps=max_steps,
    initial_gpr={"a0": case.frame_base},  # sealed ABI: frame_base arrives at a0
    initial_memory=initial_memory,
    read_memory_ranges=read_ranges,
    enable_nexus_extend=True,
    memory_regions=_spike_memory_regions(case),
    env_events=case.env_events,
    scalar_env={
      "descriptors": case.descriptors,
      "wait_events": case.wait_events,
      "bindings": case.bindings,
      "frame_base": case.frame_base,
      "frame_length": case.frame_length,
    },
  )


def _hex(value: int) -> str:
  return f"0x{value & 0xFFFFFFFF:08x}"


def _positive_int(value: Any) -> int | None:
  """A positive `int` (never a bool or a float); None for anything else."""
  if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
    return None
  return value


def _nonneg_int(value: Any) -> int | None:
  """A non-negative `int` (never a bool or a float); None for anything else."""
  if isinstance(value, bool) or not isinstance(value, int) or value < 0:
    return None
  return value


def _decode_b_imm(word: int) -> int:
  """Signed 13-bit B-type immediate of a 32-bit RV32I branch word."""
  raw = (
    (((word >> 31) & 1) << 12)
    | (((word >> 7) & 1) << 11)
    | (((word >> 25) & 0x3F) << 5)
    | (((word >> 8) & 0xF) << 1)
  )
  return raw - 0x2000 if (raw & 0x1000) else raw


def _flag_names(value: int) -> list[str]:
  """Names of the set fflags bits, in CSR bit order NV, DZ, OF, UF, NX."""
  return [
    name
    for bit, name in (
      (bs.FLAG_NV, "NV"),
      (bs.FLAG_DZ, "DZ"),
      (bs.FLAG_OF, "OF"),
      (bs.FLAG_UF, "UF"),
      (bs.FLAG_NX, "NX"),
    )
    if value & bit
  ]


def _exact_text(bits: int) -> str:
  """Exact value of a binary32 as a power of two (`2^-130`) or a fraction; never `float`."""
  _kind, sign, value = bs.decode_fp32(bits)
  if value is None:
    return "non-finite"
  mag = -value if sign else value
  if mag == 0:
    return "0"
  if mag.denominator == 1 and mag.numerator & (mag.numerator - 1) == 0:
    text = f"2^{mag.numerator.bit_length() - 1}"
  elif mag.numerator == 1 and mag.denominator & (mag.denominator - 1) == 0:
    text = f"2^-{mag.denominator.bit_length() - 1}"
  else:
    text = str(mag)
  return f"-{text}" if sign else text


def _elf_load_segments(elf: bytes, path: Path) -> list[tuple[int, int, int]]:
  """`(p_vaddr, p_offset, p_filesz)` of every PT_LOAD of a little-endian ELF32 image."""
  if len(elf) < 52 or elf[:7] != b"\x7fELF\x01\x01\x01":
    raise ScalarCaseError("ELF_NOT_ELF32LE", f"{path} is not a little-endian ELF32 image")
  e_phoff = int.from_bytes(elf[0x1C:0x20], "little")
  e_phentsize = int.from_bytes(elf[0x2A:0x2C], "little")
  e_phnum = int.from_bytes(elf[0x2C:0x2E], "little")
  segments: list[tuple[int, int, int]] = []
  for index in range(e_phnum):
    start = e_phoff + index * e_phentsize
    phdr = elf[start : start + 32]
    if len(phdr) < 32:
      raise ScalarCaseError("ELF_PHDR_TRUNCATED", f"{path}: program header {index} is truncated")
    if int.from_bytes(phdr[0:4], "little") == 1:  # PT_LOAD
      segments.append(
        (
          int.from_bytes(phdr[8:12], "little"),
          int.from_bytes(phdr[4:8], "little"),
          int.from_bytes(phdr[16:20], "little"),
        )
      )
  return segments


def _elf_word_at(elf: bytes, segments: list[tuple[int, int, int]], pc: int) -> int | None:
  """The 32-bit word the image file places at `pc`; None when no PT_LOAD covers it."""
  for vaddr, offset, size in segments:
    if vaddr <= pc and pc + 4 <= vaddr + size:
      start = offset + (pc - vaddr)
      return int.from_bytes(elf[start : start + 4], "little")
  return None


def _fp_form(word: int) -> str:
  """`"fadd.s"`, `"fmul.s"`, `"fdiv.s"`, `"fmv.w.x"`, `"fmv.x.w"`, `"other"`, else `""`.

  The flag model covers `fadd.s`/`fmul.s`/`fdiv.s` plus `fmv.w.x`/`fmv.x.w` bit moves. Every other
  FP instruction (fsub.s, sqrt, conversion, comparison, sign injection, fused ops, FP loads/stores)
  fails closed.
  """
  opcode = word & 0x7F
  if opcode == 0x53:
    funct7 = (word >> 25) & 0x7F
    funct3 = (word >> 12) & 0x7
    rs2 = (word >> 20) & 0x1F
    if funct7 == 0x00:
      return "fadd.s"
    if funct7 == 0x08:
      return "fmul.s"
    if funct7 == 0x0C:
      return "fdiv.s"
    if funct7 == 0x78 and funct3 == 0 and rs2 == 0:
      return "fmv.w.x"
    if funct7 == 0x70 and funct3 == 0 and rs2 == 0:
      return "fmv.x.w"
    return "other"
  return "other" if opcode in (0x07, 0x27, 0x43, 0x47, 0x4B, 0x4F) else ""


def _validate_control_flow(
  case: ScalarCase, elf: bytes, segments: list[tuple[int, int, int]]
) -> dict[str, Any] | None:
  """Validate a `single_forward_beq` control-flow freeze entry against the published ELF."""
  cf = (case.freeze or {}).get("control_flow")
  if not isinstance(cf, dict) or cf.get("kind") != "single_forward_beq":
    return None
  branch_offset = _nonneg_int(cf.get("branch_offset"))
  target_offset = _nonneg_int(cf.get("target_offset"))
  paths = cf.get("paths")
  if branch_offset is None or target_offset is None or not isinstance(paths, dict):
    return None
  taken = paths.get("taken")
  not_taken = paths.get("not_taken")
  if not isinstance(taken, dict) or not isinstance(not_taken, dict):
    return None
  taken_rc = _positive_int(taken.get("retire_count"))
  not_taken_rc = _positive_int(not_taken.get("retire_count"))
  taken_hs = taken.get("helper_sequence")
  not_taken_hs = not_taken.get("helper_sequence")
  if (
    taken_rc is None
    or not_taken_rc is None
    or not isinstance(taken_hs, list)
    or not isinstance(not_taken_hs, list)
  ):
    return None
  req_keys = {"offset", "helper", "csr", "form", "operand"}
  if not all(isinstance(e, dict) and req_keys <= set(e) for e in (*taken_hs, *not_taken_hs)):
    return None
  layout = ((case.package or {}).get("image") or {}).get("link_layout") or {}
  text_bytes = _positive_int(layout.get("text_bytes"))
  if text_bytes is None or not (0 <= branch_offset < target_offset < text_bytes):
    return None
  if branch_offset % 4 != 0 or target_offset % 4 != 0:
    return None
  branch_idx = branch_offset // 4
  target_idx = target_offset // 4
  if target_idx <= branch_idx + 1:
    return None
  branch_pc = case.entry_pc + branch_offset
  target_pc = case.entry_pc + target_offset
  branch_word = _elf_word_at(elf, segments, branch_pc)
  if branch_word is None or (branch_word & 0x7F) != 0x63 or ((branch_word >> 12) & 0x7) != 0:
    return None
  if branch_pc + _decode_b_imm(branch_word) != target_pc:
    return None
  return {
    "branch_offset": branch_offset,
    "target_offset": target_offset,
    "branch_idx": branch_idx,
    "target_idx": target_idx,
    "target_pc": target_pc,
    "paths": {
      "taken": {"retire_count": taken_rc, "helper_sequence": taken_hs},
      "not_taken": {"retire_count": not_taken_rc, "helper_sequence": not_taken_hs},
    },
  }


def _check_retire(
  case: ScalarCase,
  retire: list[dict[str, Any]],
  elf: bytes,
  segments: list[tuple[int, int, int]],
  ctx: tuple[int, int] | None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
  """The retire stream is the published image executed straight-line from its entry, exactly once.

  The expected count comes from the committed freeze row (`instruction_count`, `retire_count`), and
  every retired `(pc, insn)` pair must equal the bytes of the published `image.elf` at that pc.
  """
  diffs: list[dict[str, Any]] = []
  info: dict[str, Any] = {"records": len(retire)}
  rows = (case.freeze or {}).get("slots") or []
  row: dict[str, Any] | None = next(
    (r for r in rows if isinstance(r, dict) and r.get("name") == case.slot), None
  )
  if row is None:
    return info | {"ok": False}, [{"kind": "RETIRE_FREEZE_ROW_MISSING", "slot": case.slot, "row": None}]
  # `slot_freeze.check_measurements` ties layout/entry/image to the freeze row but never looks at
  # the counts, so they are validated here before use: positive ints, each no larger than the
  # Loader-checked text span allows (4 bytes per instruction).
  layout = ((case.package or {}).get("image") or {}).get("link_layout") or {}
  text_bytes = _positive_int(layout.get("text_bytes"))
  n_insn = _positive_int(row.get("instruction_count"))
  n_retire = _positive_int(row.get("retire_count"))
  limit = text_bytes // 4 if text_bytes is not None else 0
  if n_insn is None or n_retire is None or n_insn > limit or n_retire > limit:
    return info | {"ok": False}, [
      {
        "kind": "RETIRE_FREEZE_ROW_INVALID",
        "slot": case.slot,
        "instruction_count": row.get("instruction_count"),
        "retire_count": row.get("retire_count"),
        "text_bytes": layout.get("text_bytes"),
      }
    ]
  sealed = ((case.package or {}).get("image") or {}).get("bytes_sha256")
  checked = _sha(elf)
  info.update(
    instruction_count=n_insn,
    retire_count=n_retire,
    entry=_hex(case.entry_pc),
    text_bytes=row.get("text_bytes"),
    image_sha256=sealed,
    image_sha256_checked=checked,
  )
  if checked != sealed:
    diffs.append(
      {"kind": "IMAGE_SHA_MISMATCH", "file": str(case.elf_path), "sealed": sealed, "read": checked}
    )
  cf = (case.freeze or {}).get("control_flow")
  if cf is None:
    # Lazy comparison: nothing here is sized by a freeze-supplied count.
    first = next(
      (i for i, rec in enumerate(retire) if int(rec["pc_rdata"]) != case.entry_pc + 4 * i),
      min(len(retire), n_insn) if len(retire) != n_insn else None,
    )
    if first is not None:
      diffs.append(
        {
          "kind": "RETIRE_STREAM",
          "expected_records": n_insn,
          "actual_records": len(retire),
          "first_divergence": {
            "record": first,
            "expected_pc": _hex(case.entry_pc + 4 * first) if first < n_insn else None,
            "actual_pc": _hex(int(retire[first]["pc_rdata"])) if first < len(retire) else None,
          },
        }
      )
    if n_insn != n_retire:
      diffs.append({"kind": "RETIRE_COUNT_MISMATCH", "instruction_count": n_insn, "retire_count": n_retire})
  else:
    resolved_cf = _validate_control_flow(case, elf, segments)
    if resolved_cf is None or resolved_cf["target_idx"] >= n_insn:
      diffs.append({"kind": "RETIRE_CONTROL_FLOW_INVALID", "slot": case.slot})
      return info | {"ok": False}, diffs
    branch_idx = resolved_cf["branch_idx"]
    target_idx = resolved_cf["target_idx"]
    target_pc = resolved_cf["target_pc"]
    taken_pcs = [case.entry_pc + 4 * i for i in range(0, branch_idx + 1)] + [
      case.entry_pc + 4 * i for i in range(target_idx, n_insn)
    ]
    not_taken_pcs = [case.entry_pc + 4 * i for i in range(0, target_idx)]
    taken_rc = resolved_cf["paths"]["taken"]["retire_count"]
    not_taken_rc = resolved_cf["paths"]["not_taken"]["retire_count"]
    if (
      taken_rc != len(taken_pcs)
      or not_taken_rc != len(not_taken_pcs)
      or n_retire not in (len(taken_pcs), len(not_taken_pcs))
    ):
      diffs.append(
        {
          "kind": "RETIRE_COUNT_MISMATCH",
          "instruction_count": n_insn,
          "retire_count": n_retire,
          "taken_retire_count": taken_rc,
          "expected_taken_records": len(taken_pcs),
          "not_taken_retire_count": not_taken_rc,
          "expected_not_taken_records": len(not_taken_pcs),
        }
      )
    if len(retire) > branch_idx + 1 and int(retire[branch_idx + 1]["pc_rdata"]) == target_pc:
      path_name = "taken"
      expected_pcs = taken_pcs
    else:
      path_name = "not_taken"
      expected_pcs = not_taken_pcs
    info["executed_path"] = path_name
    first = next(
      (
        i
        for i, (rec, exp_pc) in enumerate(zip(retire, expected_pcs))
        if int(rec["pc_rdata"]) != exp_pc
      ),
      min(len(retire), len(expected_pcs)) if len(retire) != len(expected_pcs) else None,
    )
    if first is not None:
      diffs.append(
        {
          "kind": "RETIRE_STREAM",
          "expected_records": len(expected_pcs),
          "actual_records": len(retire),
          "first_divergence": {
            "record": first,
            "expected_pc": _hex(expected_pcs[first]) if first < len(expected_pcs) else None,
            "actual_pc": _hex(int(retire[first]["pc_rdata"])) if first < len(retire) else None,
          },
        }
      )
  ctx_seen = {(int(r.get("ctx_slot", 0)), int(r.get("ctx_generation", 0))) for r in retire}
  if len(ctx_seen) > 1:
    diffs.append({"kind": "RETIRE_CTX_MIXED", "ctx": sorted(ctx_seen)})
  elif retire and ctx is not None and ctx_seen != {ctx}:
    diffs.append({"kind": "RETIRE_CTX_MISMATCH", "expected": list(ctx), "actual": sorted(ctx_seen)})
  for i, rec in enumerate(retire):
    pc = int(rec["pc_rdata"])
    if rec.get("valid") != 1 or rec.get("trap", 0) not in (0, False):
      diffs.append(
        {
          "kind": "RETIRE_RECORD_INVALID",
          "record": i,
          "pc": _hex(pc),
          "valid": rec.get("valid"),
          "trap": rec.get("trap"),
        }
      )
      break
    word = _elf_word_at(elf, segments, pc)
    if word is None:
      diffs.append({"kind": "RETIRE_PC_OUTSIDE_IMAGE", "record": i, "pc": _hex(pc)})
      break
    if word != int(rec["insn"]):
      diffs.append(
        {
          "kind": "RETIRE_INSN_MISMATCH",
          "record": i,
          "pc": _hex(pc),
          "retired": _hex(int(rec["insn"])),
          "image": _hex(word),
        }
      )
      break
  info["ctx"] = sorted(ctx_seen)
  info["ok"] = not diffs
  return info, diffs


def _check_helper_map(
  case: ScalarCase,
  trace: dict[str, Any],
  retire: list[dict[str, Any]],
  elf: bytes,
  segments: list[tuple[int, int, int]],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
  """Every helper sits where the committed freeze says and addresses the CSR the layout generated.

  Freeze `helper_sequence` (offset, helper, csr, operand) must agree four ways: the published image
  bytes at `entry + offset` decode to the sealed carrier addressing the generated CSR number, the
  retire record at that pc is a helper record, the adapter executed that helper on that CSR name,
  and the binding lists the same helper with the same operand at the same position.
  """
  cf = (case.freeze or {}).get("control_flow")
  executed_path: str | None = None
  if cf is None:
    sequence = (case.freeze or {}).get("helper_sequence")
    if not isinstance(sequence, list):
      return {"ok": False}, [{"kind": "HELPER_SEQUENCE_FREEZE_MISSING", "slot": case.slot}]
  else:
    resolved_cf = _validate_control_flow(case, elf, segments)
    if resolved_cf is None:
      return {"ok": False}, [{"kind": "HELPER_SEQUENCE_FREEZE_MISSING", "slot": case.slot}]
    branch_idx = resolved_cf["branch_idx"]
    if (
      len(retire) > branch_idx + 1
      and int(retire[branch_idx + 1]["pc_rdata"]) == resolved_cf["target_pc"]
    ):
      executed_path = "taken"
    else:
      executed_path = "not_taken"
    sequence = resolved_cf["paths"][executed_path]["helper_sequence"]
  diffs: list[dict[str, Any]] = []
  address_by_name = {spec.name: spec.address for spec in ne.load_nexus_csr_catalog().values()}
  retire_by_pc = {int(r["pc_rdata"]): r for r in retire}
  executed_by_pc = {int(h["pc"]): h for h in trace.get("helper_trace") or []}
  binding = case.kernel.get("helpers") or []
  rows: list[dict[str, Any]] = []
  expected_pcs: set[int] = set()
  for index, entry in enumerate(sequence):
    pc = case.entry_pc + int(entry["offset"])
    expected_pcs.add(pc)
    address = address_by_name.get(str(entry["csr"]))
    word = _elf_word_at(elf, segments, pc)
    rec = retire_by_pc.get(pc)
    executed = executed_by_pc.get(pc)
    problems: list[str] = []
    if word is None:
      problems.append("offset is outside the published image")
    if address is None:
      problems.append("csr is not in the generated layout")
    if rec is None or rec.get("source") != HELPER_SOURCE:
      problems.append("no helper retire record at this pc")
    if executed is None:
      problems.append("the adapter executed no helper at this pc")
    if word is not None and address is not None:
      decoded = ne.NexusContextAdapter.decode_zicsr(word)
      if (
        decoded is None
        or decoded[0] != str(entry["form"]).split()[0]
        or decoded[1] != 0
        or decoded[2] != int(entry["operand"])
        or decoded[3] != address
      ):
        problems.append(f"published word {_hex(word)} is not {entry['form']} for {entry['csr']}")
    if executed is not None and (
      executed.get("csr_name") != entry["csr"]
      or str(executed.get("scalar_kind", "")).lower() != str(entry["helper"]).lower()
    ):
      problems.append("the adapter's helper/csr differ from the freeze")
    bound = binding[index] if index < len(binding) else None
    if bound is None:
      problems.append("the binding lists no helper at this position")
    elif bound["name"].lower() != str(entry["helper"]).lower() or list(bound["params"].values()) != [
      int(entry["operand"])
    ]:
      problems.append("the binding helper differs from the freeze")
    rows.append(
      {
        "offset": int(entry["offset"]),
        "pc": _hex(pc),
        "helper": entry["helper"],
        "csr": entry["csr"],
        "csr_address": _hex(address) if address is not None else None,
        "operand": int(entry["operand"]),
        "ok": not problems,
        "problems": problems,
      }
    )
  stray_pcs = [pc for pc, r in retire_by_pc.items() if r.get("source") == HELPER_SOURCE]
  stray = sorted(pc for pc in stray_pcs if pc not in expected_pcs)
  if stray:
    diffs.append({"kind": "HELPER_UNEXPECTED", "pcs": [_hex(pc) for pc in stray]})
  bad = [row for row in rows if not row["ok"]]
  if bad:
    diffs.append({"kind": "HELPER_MAP", "helpers": bad})
  out_info: dict[str, Any] = {"ok": not diffs, "helpers": rows}
  if executed_path is not None:
    out_info["executed_path"] = executed_path
  return out_info, diffs


def _check_fflags(
  retire: list[dict[str, Any]], trace: dict[str, Any]
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
  """Grade the fflags path against the independent bitwise model, record by record.

  Model: `bitwise_scalar.{fadd_s,fmul_s,fdiv_s}` for `fadd.s`/`fmul.s`/`fdiv_s` with a static
  rounding mode, `bitwise_scalar.csr_step_expectation` for every access to fflags/frm/fcsr, and
  plain bit moves for `fmv.w.x`/`fmv.x.w`. Operands count only when an earlier write-back in this
  same retire stream proves them. After each
  record the architectural fflags read back from Spike (`arch_fflags_stream`) must equal the modeled
  value. The path must also be real: an FP instruction raises a flag that a later `csrr` observes.
  """
  initial = trace.get("initial_csr") or {}
  stream = trace.get("arch_fflags_stream")
  if (
    not {"fflags", "frm", "fcsr"} <= set(initial)
    or not isinstance(stream, list)
    or len(stream) != len(retire)
  ):
    return {"ok": False}, [
      {
        "kind": "FFLAGS_EVIDENCE_MISSING",
        "records": len(retire),
        "arch_fflags_stream": None if stream is None else len(stream),
      }
    ]
  diffs: list[dict[str, Any]] = []
  fcsr0 = int(initial["fcsr"]) & 0xFF
  if (fcsr0 & bs.FFLAGS_MASK) != (int(initial["fflags"]) & bs.FFLAGS_MASK) or ((fcsr0 >> 5) & 7) != (
    int(initial["frm"]) & 7
  ):
    diffs.append({"kind": "FFLAGS_INITIAL_INCONSISTENT", "initial_csr": initial})
    fcsr0 = ((int(initial["frm"]) & 7) << 5) | (int(initial["fflags"]) & bs.FFLAGS_MASK)
  fcsr = fcsr0
  x_regs: dict[int, int] = {0: 0}
  f_regs: dict[int, int] = {}
  fp_ops: list[dict[str, Any]] = []
  reads: list[dict[str, Any]] = []
  writes: list[dict[str, Any]] = []
  raised_live = 0
  observed = False
  fp_arith_models = {
    "fadd.s": bs.fadd_s,
    "fmul.s": bs.fmul_s,
    "fdiv.s": bs.fdiv_s,
  }

  def _delta_diff(kind: str, i: int, pc: int, retired: int, expected: int) -> dict[str, Any]:
    return {"kind": kind, "record": i, "pc": _hex(pc), "retired": retired, "expected": expected}

  for i, rec in enumerate(retire):
    pc, word = int(rec["pc_rdata"]), int(rec["insn"])
    delta = int(rec.get("flags_delta") or 0)
    if rec.get("source") != ISA_SOURCE:
      if delta != 0:
        diffs.append(_delta_diff("FFLAGS_DELTA_UNEXPECTED", i, pc, delta, 0))
    else:
      if delta >> bs.VXSAT_SHIFT:
        diffs.append({"kind": "VXSAT_DELTA_UNEXPECTED", "record": i, "pc": _hex(pc), "retired": delta})
      zicsr = ne.NexusContextAdapter.decode_zicsr(word)
      form = _fp_form(word)
      if zicsr is not None and zicsr[3] in FLAG_CSRS:
        mnemonic, rd, rs1_field, csr, _funct3 = zicsr
        rs1_is_x0 = rs1_field == 0
        is_write = mnemonic in ("csrrw", "csrrwi") or not rs1_is_x0
        immediate = mnemonic in ("csrrwi", "csrrsi", "csrrci")
        operand = rs1_field if immediate else x_regs.get(rs1_field, 0 if rs1_is_x0 else None)
        if delta & bs.FFLAGS_MASK:
          diffs.append(_delta_diff("FFLAGS_DELTA_MISMATCH", i, pc, delta, 0))
        if operand is None:
          diffs.append(
            {"kind": "FFLAGS_OPERAND_UNPROVEN", "record": i, "pc": _hex(pc), "registers": [f"x{rs1_field}"]}
          )
        else:
          old = {0x001: fcsr & bs.FFLAGS_MASK, 0x002: (fcsr >> 5) & 7, 0x003: fcsr & 0xFF}[csr]
          try:
            step = bs.csr_step_expectation(csr, mnemonic, old, operand, rs1_is_x0=rs1_is_x0)
          except bs.BitwiseScalarError as exc:
            diffs.append(
              {"kind": "FFLAGS_CSR_MODEL_UNSUPPORTED", "record": i, "pc": _hex(pc), "code": exc.code}
            )
          else:
            if rd != 0:
              got = int(rec.get("x_rd_val", 0))
              if rec.get("x_rd") != rd or got != step.rd_value:
                diffs.append(
                  {
                    "kind": "FFLAGS_CSR_READBACK_MISMATCH",
                    "record": i,
                    "pc": _hex(pc),
                    "retired": _hex(got),
                    "expected": _hex(step.rd_value),
                  }
                )
              x_regs[rd] = step.rd_value
            if is_write:
              if csr == 0x001:
                fcsr = (fcsr & ~bs.FFLAGS_MASK) | (step.new_value & bs.FFLAGS_MASK)
              elif csr == 0x002:
                fcsr = (fcsr & ~0xE0) | ((step.new_value & 7) << 5)
              else:
                fcsr = step.new_value & 0xFF
              if csr != 0x002:
                raised_live = 0
                writes.append(
                  {
                    "record": i,
                    "pc": _hex(pc),
                    "mnemonic": mnemonic,
                    "csr": _hex(csr),
                    "fflags": fcsr & bs.FFLAGS_MASK,
                    "fflags_names": _flag_names(fcsr),
                  }
                )
            if rd != 0 and csr != 0x002:
              value = step.rd_value & bs.FFLAGS_MASK
              observed = observed or bool(value & raised_live)
              reads.append(
                {
                  "record": i,
                  "pc": _hex(pc),
                  "mnemonic": mnemonic,
                  "csr": _hex(csr),
                  "register": f"x{rd}",
                  "fflags": value,
                  "fflags_names": _flag_names(value),
                }
              )
      elif form in fp_arith_models:
        rm = (word >> 12) & 7
        fs1, fs2, fd = (word >> 15) & 31, (word >> 20) & 31, (word >> 7) & 31
        a, b = f_regs.get(fs1), f_regs.get(fs2)
        if rm not in bs.LEGAL_SCALAR_FRM:
          diffs.append({"kind": "FFLAGS_RM_UNSUPPORTED", "record": i, "pc": _hex(pc), "rm": rm})
        elif a is None or b is None:
          diffs.append(
            {
              "kind": "FFLAGS_OPERAND_UNPROVEN",
              "record": i,
              "pc": _hex(pc),
              "registers": [f"f{fs1}", f"f{fs2}"],
            }
          )
        else:
          result = fp_arith_models[form](a, b, insn_rm=rm, csr_frm=(fcsr >> 5) & 7)
          got = int(rec.get("f_rd_val", 0))
          fp_ops.append(
            {
              "record": i,
              "pc": _hex(pc),
              "insn": _hex(word),
              "op": form,
              "rd": f"f{fd}",
              "fs1": {"reg": f"f{fs1}", "bits": _hex(a), "value": _exact_text(a)},
              "fs2": {"reg": f"f{fs2}", "bits": _hex(b), "value": _exact_text(b)},
              "rm": ("rne", "rtz", "rdn", "rup", "rmm")[rm],
              "expected_result": _hex(result.bits),
              "retired_result": _hex(got),
              "expected_fflags": result.fflags_delta,
              "expected_fflags_names": _flag_names(result.fflags_delta),
              "retired_flags_delta": delta & bs.FFLAGS_MASK,
            }
          )
          if rec.get("f_rd") != fd or got != result.bits:
            diffs.append(
              {
                "kind": "FFLAGS_RESULT_MISMATCH",
                "record": i,
                "pc": _hex(pc),
                "retired": _hex(got),
                "expected": _hex(result.bits),
              }
            )
          if (delta & bs.FFLAGS_MASK) != result.fflags_delta:
            diffs.append(
              _delta_diff("FFLAGS_DELTA_MISMATCH", i, pc, delta & bs.FFLAGS_MASK, result.fflags_delta)
            )
          f_regs[fd] = result.bits
          fcsr |= result.fflags_delta
          raised_live |= result.fflags_delta
      elif form == "fmv.w.x":
        rs1, fd = (word >> 15) & 31, (word >> 7) & 31
        moved = x_regs.get(rs1)
        got = int(rec.get("f_rd_val", 0))
        if moved is None:
          diffs.append(
            {"kind": "FFLAGS_OPERAND_UNPROVEN", "record": i, "pc": _hex(pc), "registers": [f"x{rs1}"]}
          )
        else:
          if rec.get("f_rd") != fd or got != moved:
            diffs.append(
              {
                "kind": "FFLAGS_RESULT_MISMATCH",
                "record": i,
                "pc": _hex(pc),
                "retired": _hex(got),
                "expected": _hex(moved),
              }
            )
          f_regs[fd] = moved
        if delta & bs.FFLAGS_MASK:
          diffs.append(_delta_diff("FFLAGS_DELTA_MISMATCH", i, pc, delta, 0))
      elif form == "fmv.x.w":
        fs1, rd = (word >> 15) & 31, (word >> 7) & 31
        moved = f_regs.get(fs1)
        got = int(rec.get("x_rd_val", 0)) & 0xFFFFFFFF
        if moved is None:
          diffs.append(
            {"kind": "FFLAGS_OPERAND_UNPROVEN", "record": i, "pc": _hex(pc), "registers": [f"f{fs1}"]}
          )
        elif rd != 0:
          if not rec.get("x_wb") or rec.get("x_rd") != rd or got != moved:
            diffs.append(
              {
                "kind": "FFLAGS_RESULT_MISMATCH",
                "record": i,
                "pc": _hex(pc),
                "retired": _hex(got),
                "expected": _hex(moved),
              }
            )
          x_regs[rd] = moved
        if delta & bs.FFLAGS_MASK:
          diffs.append(_delta_diff("FFLAGS_DELTA_MISMATCH", i, pc, delta, 0))
      elif form == "other":
        diffs.append({"kind": "FFLAGS_MODEL_UNSUPPORTED", "record": i, "pc": _hex(pc), "insn": _hex(word)})
      else:
        if delta & bs.FFLAGS_MASK:
          diffs.append(_delta_diff("FFLAGS_DELTA_MISMATCH", i, pc, delta, 0))
        if rec.get("x_wb") and rec.get("x_rd") not in (None, 0):
          x_regs[int(rec["x_rd"])] = int(rec["x_rd_val"]) & 0xFFFFFFFF
    read_back = int(stream[i]) & bs.FFLAGS_MASK
    if read_back != (fcsr & bs.FFLAGS_MASK):
      diffs.append(
        {
          "kind": "FFLAGS_ARCH_STREAM_MISMATCH",
          "record": i,
          "pc": _hex(pc),
          "read_back": read_back,
          "modeled": fcsr & bs.FFLAGS_MASK,
        }
      )
  final = trace.get("final_csr") or {}
  final_fflags, final_frm = fcsr & bs.FFLAGS_MASK, (fcsr >> 5) & 7
  final_got = (final.get("fflags"), final.get("fcsr"), final.get("frm"))
  if final_got != (final_fflags, fcsr & 0xFF, final_frm):
    diffs.append(
      {
        "kind": "FFLAGS_FINAL_MISMATCH",
        "final_csr": dict(zip(("fflags", "fcsr", "frm"), final_got)),
        "modeled": {"fflags": final_fflags, "fcsr": fcsr & 0xFF, "frm": final_frm},
      }
    )
  if not fp_ops:
    diffs.append({"kind": "FFLAGS_PATH_MISSING", "detail": "the image executes no modeled FP instruction"})
  elif not any(op["expected_fflags"] for op in fp_ops):
    diffs.append({"kind": "FFLAGS_PATH_VACUOUS", "detail": "no FP instruction raises a flag"})
  if not observed:
    diffs.append(
      {"kind": "FFLAGS_RAISE_NOT_OBSERVED", "detail": "no csrr of fflags observes a raised flag"}
    )
  info: dict[str, Any] = {
    "ok": not diffs,
    "model": (
      "bitwise_scalar.{fadd_s,fmul_s,fdiv_s} (fadd.s/fmul.s/fdiv.s, static rm) + "
      "fmv.w.x/fmv.x.w bit moves + "
      "bitwise_scalar.csr_step_expectation (fflags/frm/fcsr); any other FP form fails closed"
    ),
    "initial_fflags": fcsr0 & bs.FFLAGS_MASK,
    "fp_ops": fp_ops,
    "reads": reads,
    "writes": writes,
    "raise_observed_by_software": observed,
    "final_fflags": final_fflags,
    "final_fflags_names": _flag_names(final_fflags),
  }
  return info, diffs


def _check_transfers(
  case: ScalarCase, trace: dict[str, Any]
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
  """Both MFE directions leave the same bytes on each side, sources stay intact, the Frame is bounded.

  Independent of the helper model (final memory only). For every descriptor the Frame stripe and its
  L2 range must be byte-identical; the seeded input must still sit in its L2 range; the expected
  output must also sit in the Frame stripe (so the L2 bytes came from the Frame, not from the
  oracle's own seeding); and every Frame byte outside all descriptors must still be the fill.
  """
  dumps = trace.get("memory_bytes") or {}

  def _dump(address: int, length: int) -> bytes | None:
    text = dumps.get(f"0x{address:08x}:{length}")
    return bytes.fromhex(text) if text is not None else None

  frame = _dump(case.frame_base, case.frame_length)
  covered = bytearray(case.frame_length)
  in_desc = next((d for d in case.descriptors if d["direction"] == "l2_to_frame"), None)
  rows: list[dict[str, Any]] = []
  for d in case.descriptors:
    length, offset = int(d["bytes"]), int(d["frame_offset"])
    slot = case.bindings[d["handle"]]["base"] + int(d["slot_offset"])
    for k in range(offset, min(offset + length, case.frame_length)):
      covered[k] = 1
    stripe = frame[offset : offset + length] if frame is not None else None
    l2 = _dump(slot, length)
    problems: list[str] = []
    if stripe is None or l2 is None or len(stripe) != length or len(l2) != length:
      problems.append("the final Frame stripe or L2 range was not dumped")
    else:
      if stripe != l2:
        problems.append("the Frame stripe and the L2 range differ")
      if in_desc is not None and d["index"] == in_desc["index"] and l2 != case.input_bytes:
        problems.append("the L2 input range no longer holds the input bytes")
      if (
        d["direction"] == "frame_to_l2"
        and (slot, length) == (case.out_range["address"], case.out_range["length"])
        and stripe != case.expected_bytes
      ):
        problems.append("the Frame output stripe does not hold the expected bytes")
    rows.append(
      {
        "index": int(d["index"]),
        "direction": str(d["direction"]),
        "handle": str(d["handle"]),
        "bytes": length,
        "frame_offset": offset,
        "l2_address": _hex(slot),
        "ok": not problems,
        "problems": problems,
      }
    )
  diffs: list[dict[str, Any]] = []
  touched: list[int] = []
  if frame is None:
    diffs.append({"kind": "FRAME_NOT_DUMPED", "range": f"0x{case.frame_base:08x}:{case.frame_length}"})
  else:
    touched = [i for i in range(case.frame_length) if not covered[i] and frame[i] != FRAME_FILL]
    if touched:
      diffs.append(
        {"kind": "FRAME_TOUCHED_OUTSIDE_DESCRIPTORS", "first_offset": touched[0], "count": len(touched)}
      )
  bad = [row for row in rows if not row["ok"]]
  if bad:
    diffs.append({"kind": "TRANSFER_MISMATCH", "descriptors": bad})
  info = {
    "ok": not diffs,
    "frame_fill": f"0x{FRAME_FILL:02x}",
    "frame_untouched_outside_descriptors": frame is not None and not touched,
    "descriptors": rows,
  }
  return info, diffs


def _check_env_events(
  case: ScalarCase, trace: dict[str, Any]
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
  """Every scheduled environment completion is injected exactly once (never re-delivered)."""
  scheduled = sorted((int(e["key"]), int(e["step_ordinal"])) for e in case.env_events)
  logged = sorted(
    (int(e["key"]), int(e["step_ordinal"]))
    for e in (trace.get("scalar_helpers") or {}).get("env_log") or []
  )
  diffs: list[dict[str, Any]] = []
  if logged != scheduled:
    diffs.append({"kind": "ENV_EVENT_DELIVERY", "scheduled": scheduled, "logged": logged})
  return {"ok": not diffs, "scheduled": scheduled, "logged": logged}, diffs


def evaluate(
  case: ScalarCase,
  trace: dict[str, Any],
  *,
  dut_doc: dict[str, Any] | None = None,
  ctx: tuple[int, int] | None = None,
) -> dict[str, Any]:
  """Grade the real run; every section is verdict-bearing and `diffs` names each failure by kind.

  Golden bytes, helper order and clean exit; then the retire stream against the published image and
  freeze (count, order, bytes, helper placement), the fflags path against `bitwise_scalar`, both
  transfer directions in the final memory, once-only env-event delivery, and an optional DUT compare.
  """
  diffs: list[dict[str, Any]] = []
  out_key = f"0x{case.out_range['address']:08x}:{case.out_range['length']}"
  actual_hex = (trace.get("memory_bytes") or {}).get(out_key)
  if actual_hex is None:
    diffs.append({"kind": "OUTPUT_RANGE_NOT_DUMPED", "range": out_key})
    actual = b""
  else:
    actual = bytes.fromhex(actual_hex)
  golden_diffs: list[dict[str, Any]] = []
  for i, (ab, eb) in enumerate(zip(actual, case.expected_bytes)):
    if ab != eb:
      golden_diffs.append(
        {
          "byte_offset": i,
          "actual": f"0x{ab:02x}",
          "expected": f"0x{eb:02x}",
          "bit_diff": om.first_diff_bit(ab, eb, 8),
        }
      )
  if len(actual) != len(case.expected_bytes):
    golden_diffs.append({"length_actual": len(actual), "length_expected": len(case.expected_bytes)})
  golden_match = not golden_diffs

  golden_file_match: bool | None = None
  if (
    case.golden_file_bytes is not None
    and case.golden_input_bytes is not None
    and case.input_bytes == case.golden_input_bytes
  ):
    # The sealed golden output is the output OF THE EXACT SEALED INPUT only: it
    # is checked byte for byte when this owner ran that exact input. A per-owner
    # input that differs can never produce it; every owner is always checked
    # against its own expected_output through golden_diffs above regardless.
    golden_file_match = actual == case.golden_file_bytes

  helpers = ((trace.get("scalar_helpers") or {}).get("helpers")) or []
  kinds = [h["kind"] for h in helpers]
  n_desc = len(case.descriptors)
  expected = [(helper["name"], helper["params"]) for helper in case.kernel["helpers"]]
  actual_helpers = [
    (h["kind"].lower(), {k: v for k, v in h["effect"].items() if k in {"index", "phase", "code"}})
    for h in helpers
  ]
  helper_stream_ok = actual_helpers == expected and kinds[-1:] == ["TASK_RET"]
  settled = sorted((trace.get("scalar_helpers") or {}).get("settled") or [])
  if settled != list(range(n_desc)):
    helper_stream_ok = False
  if not (trace.get("scalar_helpers") or {}).get("task_finished"):
    helper_stream_ok = False
  exit_clean = bool((trace.get("task_exit") or {}).get("clean"))

  waits = [h for h in helpers if h["kind"] == "WAIT"]
  parked_witness = any((h.get("effect") or {}).get("parked") for h in waits)
  direct_witness = any((h.get("effect") or {}).get("parked") is False for h in waits)

  retire = trace.get("retire_stream") or []
  last = retire[-1] if retire else {}
  last_is_task_ret = (
    last.get("source") == HELPER_SOURCE and (trace.get("scalar_helpers") or {}).get("task_finished") is True
  )

  dut_diffs: list[dict[str, Any]] | None = None
  if dut_doc is not None:
    dut_diffs = om.compare_retire_and_memory(
      oracle_trace={"retire_stream": retire, "memory_bytes": trace.get("memory_bytes") or {}},
      dut_trace=dut_doc,
    )

  if not golden_match:
    diffs.append({"kind": "GOLDEN_MISMATCH", "first": golden_diffs[0] if golden_diffs else None})
  if golden_file_match is False:
    diffs.append({"kind": "GOLDEN_FILE_MISMATCH"})
  if not helper_stream_ok:
    diffs.append({"kind": "HELPER_STREAM", "actual": actual_helpers, "expected": expected})
  if not exit_clean:
    diffs.append({"kind": "TASK_EXIT_UNCLEAN", "task_exit": trace.get("task_exit")})
  if not last_is_task_ret:
    diffs.append({"kind": "LAST_RETIRE_NOT_TASK_RET", "last": last.get("insn")})
  if dut_diffs:
    diffs.append({"kind": "DUT_MISMATCH", "first": dut_diffs[0]})

  try:
    elf = case.elf_path.read_bytes()
  except OSError as exc:
    raise ScalarCaseError("IMAGE_UNREADABLE", f"{case.elf_path}: {exc}") from exc
  segments = _elf_load_segments(elf, case.elf_path)
  retire_info, retire_diffs = _check_retire(case, retire, elf, segments, ctx)
  helper_map, helper_map_diffs = _check_helper_map(case, trace, retire, elf, segments)
  fflags, fflags_diffs = _check_fflags(retire, trace)
  transfer, transfer_diffs = _check_transfers(case, trace)
  env_events, env_diffs = _check_env_events(case, trace)
  for section_diffs in (retire_diffs, helper_map_diffs, fflags_diffs, transfer_diffs, env_diffs):
    diffs.extend(section_diffs)

  verdict = "PASS" if not diffs else "FAIL"
  return {
    "schema": "cn_scalar_ctl_run/v1",
    "verdict": verdict,
    "slot": case.slot,
    "package_hash": (case.package or {}).get("package_hash"),
    "image_sha256": (case.package or {}).get("image", {}).get("bytes_sha256"),
    "entry": (case.package or {}).get("image", {}).get("entry"),
    "l2_source": case.l2_source,
    "verified": case.verified,
    "golden": {
      "match": golden_match,
      "golden_file_match": golden_file_match,
      "out_range": out_key,
      "expected_sha256": _sha(case.expected_bytes),
      "actual_sha256": _sha(actual) if actual else None,
      "diffs": golden_diffs[:8],
    },
    "helper_stream": {
      "ok": helper_stream_ok,
      "kinds": kinds,
      "settled": settled,
      "signal_phases": (trace.get("scalar_helpers") or {}).get("signal_phases"),
      "parked_witness": parked_witness,
      "direct_witness": direct_witness,
    },
    "helper_map": helper_map,
    "retire": retire_info,
    "fflags": fflags,
    "transfer": transfer,
    "env_events": env_events,
    "task_exit": trace.get("task_exit"),
    "steps_executed": trace.get("steps_executed"),
    "halted": trace.get("halted"),
    "retire_records": len(retire),
    "dut_diffs": dut_diffs,
    "diffs": diffs,
    "build_meta": trace.get("build_meta"),
    "nexus_csr_values": trace.get("nexus_csr_values"),
  }


def run_case(case: ScalarCase, **kwargs: Any) -> tuple[dict[str, Any], dict[str, Any]]:
  """Execute the case on the pinned Spike reference and grade it."""
  req = build_request(
    case,
    **{k: v for k, v in kwargs.items() if k in ("ctx_slot", "ctx_generation", "max_steps", "output_fill")},
  )
  trace = srd.run_trace_request(req)
  report = evaluate(case, trace, dut_doc=kwargs.get("dut_doc"), ctx=(req.ctx_slot, req.ctx_generation))
  return report, trace


def _parse_int(text: str) -> int:
  return int(text, 0)


def main() -> int:
  import argparse

  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--binding", required=True, help="binding yaml (scalar_ctl_v1.yaml)")
  src = parser.add_mutually_exclusive_group(required=True)
  src.add_argument("--package-dir", help="dir containing package.json/image.elf/compiled_program.json")
  src.add_argument("--freeze", help="slot_freeze.json; requires --slot")
  parser.add_argument("--slot", default="A", help="slot name inside slot_freeze.json (A|B)")
  parser.add_argument("--config", type=Path, help="cs1_target config yaml for the Loader target")
  parser.add_argument("--frame-base", type=_parse_int, default=DEFAULT_FRAME_BASE)
  parser.add_argument("--frame-length", type=_parse_int, default=DEFAULT_FRAME_LENGTH)
  parser.add_argument(
    "--l2",
    action="append",
    default=[],
    metavar="HANDLE=HEX",
    help="override L2 slot base, repeatable (e.g. --l2 input=0x100000 --l2 output=0x200000)",
  )
  parser.add_argument("--l2-length", action="append", default=[], metavar="HANDLE=INT")
  parser.add_argument("--input-hex", help="input bytes as hex (else golden_input.bin)")
  parser.add_argument("--input-file", type=Path)
  parser.add_argument("--output-fill", type=_parse_int, default=DEFAULT_OUTPUT_FILL)
  exp = parser.add_mutually_exclusive_group()
  exp.add_argument("--expect-hex", help="expected output bytes as hex")
  exp.add_argument("--expect-file", type=Path)
  exp.add_argument("--expect-addend", type=int, help="expected = input words + addend (i32 LE)")
  parser.add_argument("--dut-retire", type=Path, help="optional DUT retire/memory json to compare")
  parser.add_argument("--ctx-slot", type=int, default=0)
  parser.add_argument("--ctx-generation", type=int, default=1)
  parser.add_argument("--steps", type=int, default=4096)
  parser.add_argument("--out", required=True, type=Path, help="write the JSON report here")
  parser.add_argument("--trace-out", type=Path, help="optionally dump the raw trace json")
  args = parser.parse_args()

  overrides: dict[str, int] = {}
  for item in args.l2:
    name, _, val = item.partition("=")
    overrides[name] = _parse_int(val)
  for item in args.l2_length:
    name, _, val = item.partition("=")
    overrides[f"{name}:length"] = int(val, 0)

  input_bytes: bytes | None = None
  if args.input_hex:
    input_bytes = bytes.fromhex(args.input_hex)
  elif args.input_file:
    input_bytes = args.input_file.read_bytes()

  expect_hex: bytes | None = None
  if args.expect_hex:
    expect_hex = bytes.fromhex(args.expect_hex)
  elif args.expect_file:
    expect_hex = args.expect_file.read_bytes()

  case = load_case(
    binding_path=Path(args.binding),
    package_dir=Path(args.package_dir) if args.package_dir else None,
    freeze_path=Path(args.freeze) if args.freeze else None,
    slot=args.slot,
    config_path=args.config,
    frame_base=args.frame_base,
    frame_length=args.frame_length,
    l2_overrides=overrides,
    input_bytes=input_bytes,
    output_fill=args.output_fill,
    expect_hex=expect_hex,
    expect_addend=args.expect_addend,
    max_steps=args.steps,
  )
  dut_doc = json.loads(args.dut_retire.read_text()) if args.dut_retire else None
  report, trace = run_case(
    case,
    ctx_slot=args.ctx_slot,
    ctx_generation=args.ctx_generation,
    max_steps=args.steps,
    output_fill=args.output_fill,
    dut_doc=dut_doc,
  )
  args.out.parent.mkdir(parents=True, exist_ok=True)
  args.out.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
  if args.trace_out:
    args.trace_out.write_text(json.dumps(trace, indent=2, sort_keys=True) + "\n")
  print(json.dumps({"verdict": report["verdict"], "out": str(args.out)}, sort_keys=True))
  return 0 if report["verdict"] == "PASS" else 1


if __name__ == "__main__":
  sys.exit(main())
