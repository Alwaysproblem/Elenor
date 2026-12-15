"""Case-owned oneTile schedules over Loader-verified programs and private wave storage."""

from __future__ import annotations

import re
from dataclasses import KW_ONLY, dataclass, replace
from math import prod
from typing import TYPE_CHECKING, Any

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from pipeline_validator.config import HardwareConfig
from pipeline_validator.cosim.native_vme_dual import (
  DualInputError,
  collect_dispatches,
  dispatch_symbol,
  split_sealed_module,
)
from pipeline_validator.execution_ir import (
  ExecL2Buffer,
  ExecTileGroupTask,
  ExecTileRoleBinding,
  GlobalBinding,
  launch_descriptors,
)

if TYPE_CHECKING:
  from hardware.coral_nexus.verification.checkers.cu_workloads_check import WorkloadCase
  from pipeline_validator.cosim.program_prepare import ProgramRelease
  from pipeline_validator.profiles import ContextResources

_Sealed = tuple[str, ExecTileGroupTask, dict[str, Any]]


@dataclass(frozen=True)
class WaveSpec:
  wave_id: str
  ctx: int
  slot: str
  case: WorkloadCase
  prev_wave_id: str | None = None
  _: KW_ONLY
  other_dependencies: tuple[str, ...] = ()
  input_from: str | None = None
  warmup: bool = False

  @property
  def dependencies(self) -> tuple[str, ...]:
    if self.prev_wave_id is None:
      return self.other_dependencies
    return (self.prev_wave_id, *self.other_dependencies)


@dataclass(frozen=True)
class _Template:
  symbol: str
  body: str
  contract: ContextResources
  l1_mode: int
  role: ExecTileRoleBinding
  views: tuple[ExecL2Buffer, ...]
  names: tuple[str, ...]
  types: tuple[str, ...]

  @property
  def output(self) -> int:
    return len(self.views) - 1


def _template(slot: str, sealed: _Sealed) -> _Template:
  source, task, kernel = sealed
  contract = task.resource_contract
  try:
    dispatches = collect_dispatches(task)
    symbol = dispatch_symbol(source)
    head = split_sealed_module(source)
  except DualInputError as exc:
    raise CaptureError("input_error", f"slot {slot}: {exc}") from exc
  prefix = "builtin.module {\n"
  if (
    not head.startswith(prefix)
    or len(dispatches) != 1
    or contract is None
    or contract.logical_tasks != 1
    or contract.l2_cache
  ):
    raise CaptureError("input_error", f"slot {slot}: expected a single-Task sealed template")
  _, request, role = dispatches[0]
  domain = role.task_domain
  buffers = {b.slot: b for b in task.l2_buffers}
  names = tuple(g.name for g in task.global_inputs)
  if (
    role.tile_program.name != symbol
    or role.tile_mask != 1
    or role.global_actuals
    or role.context_id is not None
    or domain is None
    or (domain.from_task, domain.to_task) != (0, 1)
    or len(names) < 2
    or len(set(names)) != len(names)
    or len(names) != len(role.actuals)
    or len(names) != len(buffers)
    or set(role.actuals) != set(buffers)
    or set(role.read_actuals) != set(role.actuals[:-1])
    or role.write_actuals != role.actuals[-1:]
  ):
    raise CaptureError("input_error", f"slot {slot}: expected private inputs and one final output")
  views = tuple(buffers[name] for name in role.actuals)
  ins, outs = kernel.get("ins"), kernel.get("outs")
  if (
    not isinstance(ins, list) or not isinstance(outs, list) or len(ins) != len(views) - 1 or len(outs) != 1
  ):
    raise CaptureError("input_error", f"slot {slot}: incomplete kernel binding manifest")
  for i, (view, g, operand) in enumerate(zip(views, task.global_inputs, (*ins, *outs), strict=True)):
    incoming = i < len(ins)
    if (
      view.sharing != "private"
      or view.role != ("in" if incoming else "out")
      or (view.dims, view.dtype, view.bytes) != (g.dims, g.dtype, g.size_bytes)
      or view.element_bytes != 2
      or view.dtype != "bf16"
      or view.bytes != 2 * prod(view.dims)
      or not isinstance(operand, dict)
      or operand.get("handle") != view.slot
      or operand.get("permission") != ("r" if incoming else "w")
      or operand.get("layout") != "contiguous"
      or operand.get("alias") is not None
      or operand.get("dtype") != view.dtype
      or operand.get("shape") != list(view.dims)
    ):
      raise CaptureError("input_error", f"slot {slot}: incompatible sealed operand {g.name}")
  if kernel.get("entry_class") == "cu_frame":
    policy = kernel.get("setup_policy")
    expected = [
      {"name": name, "access": "r" if view.role == "in" else "w", "byte_length": view.bytes}
      for name, view in zip(names, views, strict=True)
    ]
    if not isinstance(policy, dict) or policy.get("bindings") != expected:
      raise CaptureError("input_error", f"slot {slot}: CU policy does not describe the sealed globals")
  types = tuple("x".join((*map(str, b.dims), b.dtype)) for b in views)
  return _Template(
    symbol, head[len(prefix) :], contract, request.requested_l1_mode, role, views, names, types
  )


def _matrix_input(producer: _Template, consumer: _Template) -> str:
  """Project only the schedule's L2 input type. The flat Frame load and ELF stay sealed.

  Dispatch requires identical L2 formal/actual types, but a tile.load is a byte-linear
  transfer. Only admit the two whole, offset-zero BF16 views of the very same 512 bytes.
  launch_descriptors also rejects non-unit strides and non-contiguous physical spans.
  """
  c, x = producer.views[-1], consumer.views[0]
  if (
    (producer.symbol, consumer.symbol) != ("matmul_kblock", "rvv_relu_256")
    or producer.names != ("MAT_A", "MAT_B", "MAT_C")
    or consumer.names != ("X", "Y")
    or (c.dims, x.dims) != ((16, 16), (256,))
    or c.bytes != x.bytes
    or c.alignment != x.alignment
  ):
    raise CaptureError("input_error", "input_from requires contiguous 16x16 BF16 C and flat ReLU X")
  for template, view, direction, index, offset in (
    (producer, c, "frame_to_l2", 2, 2048),
    (consumer, x, "l2_to_frame", 0, 0),
  ):
    try:
      moves = launch_descriptors(template.role)
    except ValueError as exc:
      raise CaptureError("input_error", f"{template.symbol}: invalid handoff descriptor: {exc}") from exc
    if [m for m in moves if m["handle"] == view.slot] != [
      {
        "index": index,
        "handle": view.slot,
        "direction": direction,
        "frame_offset": offset,
        "slot_offset": 0,
        "bytes": 512,
      }
    ]:
      raise CaptureError("input_error", f"{template.symbol}: expected a full 512-byte C handoff")

  # Match the canonical sealed declaration, not every occurrence of the flat type:
  # Y, the two Frame allocations and the actual MFE instructions must remain verbatim.
  formal = "%p_x: !nest.l2_buffer<256xbf16>"
  subview = "tile.subview %p_x offsets = [0] sizes = [256] strides = [1] : !nest.l2_view<256xbf16>"
  body = consumer.body
  if body.count(formal) != 1 or body.count(subview) != 1:
    raise CaptureError("input_error", "expected the canonical full-width ReLU input view")
  return body.replace(formal, "%p_x: !nest.l2_buffer<16x16xbf16>").replace(
    subview,
    "tile.subview %p_x offsets = [0, 0] sizes = [16, 16] strides = [1, 1] : !nest.l2_view<16x16xbf16>",
  )


def _input_name(wave: WaveSpec, name: str) -> str:
  if name in ("MAT_A", "MAT_B") and name not in wave.case.inputs:
    return name.removeprefix("MAT_")
  return name


def _plan(
  waves: list[WaveSpec], sealed_by_slot: dict[str, _Sealed]
) -> tuple[dict[str, _Template], dict[str, int], set[str]]:
  """Validate one common binding graph for source emission and HBM relocation."""
  from hardware.coral_nexus.verification.checkers.cu_workloads_check import WorkloadCase

  if not waves or not sealed_by_slot or not set(sealed_by_slot) <= {"A", "B"}:
    raise CaptureError("input_error", "expected waves over one or two loaded program slots")
  templates = {slot: _template(slot, sealed_by_slot[slot]) for slot in sorted(sealed_by_slot)}
  indices: dict[str, int] = {}
  producers: set[str] = set()
  measured = False
  for idx, w in enumerate(waves):
    if (
      not isinstance(w, WaveSpec)
      or not isinstance(w.wave_id, str)
      or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", w.wave_id)
      or w.wave_id in indices
      or type(w.ctx) is not int
      or w.ctx not in (0, 1)
      or not isinstance(w.slot, str)
      or w.slot not in templates
      or not isinstance(w.case, WorkloadCase)
      or type(w.warmup) is not bool
      or (measured and w.warmup)
      or not isinstance(w.other_dependencies, tuple)
    ):
      raise CaptureError("input_error", f"invalid wave or warmup order at dispatch {idx}")
    measured |= not w.warmup
    deps = w.dependencies
    if any(not isinstance(d, str) or d not in indices for d in deps) or len(set(deps)) != len(deps):
      raise CaptureError("input_error", f"{w.wave_id}: dependencies must name distinct earlier waves")
    t = templates[w.slot]
    case = w.case
    if (
      not isinstance(case.inputs, dict)
      or not isinstance(case.outputs, dict)
      or case.outputs.keys() != {"Y"}
      or not isinstance(case.outputs["Y"], bytes)
      or len(case.outputs["Y"]) != t.views[-1].bytes
      or any(type(flags) is not int or not 0 <= flags < 32 for flags in (case.vme_flags, case.rvv_flags))
      or type(case.blocks) is not int
      or case.blocks < 1
      or type(case.useful_macs) is not int
      or case.useful_macs < 0
    ):
      raise CaptureError("input_error", f"{w.wave_id}: invalid workload case or output byte count")
    if w.input_from is not None:
      src = w.input_from
      if (
        not isinstance(src, str)
        or src not in indices
        or src in producers
        or waves[indices[src]].warmup != w.warmup
        or case.inputs
      ):
        raise CaptureError("input_error", f"{w.wave_id}: expected one earlier L2 producer and no HBM seed")
      producers.add(src)
    else:
      keys = tuple(_input_name(w, name) for name in t.names[:-1])
      if case.inputs.keys() != set(keys) or any(
        not isinstance(case.inputs[key], bytes) or len(case.inputs[key]) != t.views[i].bytes
        for i, key in enumerate(keys)
      ):
        raise CaptureError("input_error", f"{w.wave_id}: input keys or bytes differ from the sealed views")
    indices[w.wave_id] = idx
  if not measured:
    raise CaptureError("input_error", "a warmup-only schedule has no measurement")
  first = templates[waves[0].slot].contract
  if any(
    (t.contract.l2_mode, t.contract.allowed_profiles) != (first.l2_mode, first.allowed_profiles)
    for t in templates.values()
  ):
    raise CaptureError("input_error", "incompatible Group resource profiles")
  if producers or {t.symbol for t in templates.values()} == {"matmul_kblock", "rvv_relu_256"}:
    if (
      any(
        (w.wave_id in producers) == (w.input_from is not None)
        or w.slot != ("A" if w.wave_id in producers else "B")
        for w in waves
      )
      or not producers
    ):
      raise CaptureError("input_error", "mixed schedule requires one-to-one matrix A to ReLU B handoffs")
    body = _matrix_input(templates["A"], templates["B"])
    templates["B"] = replace(templates["B"], body=body)
  return templates, indices, producers


def _build_multiwave_mlir(
  waves: list[WaveSpec],
  sealed_by_slot: dict[str, _Sealed],
  *,
  context_name: str,
  prefetch_order: tuple[str, ...] = (),
) -> tuple[str, dict[str, tuple[str, str]]]:
  """Build one Group context. Only final results have a (global name, output label)."""
  templates, indices, producers = _plan(waves, sealed_by_slot)
  if not isinstance(context_name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.$-]*", context_name):
    raise CaptureError("input_error", "invalid workload context symbol")
  if not isinstance(prefetch_order, tuple) or (
    prefetch_order
    and (
      len(prefetch_order) != len(waves)
      or any(not isinstance(name, str) for name in prefetch_order)
      or set(prefetch_order) != indices.keys()
    )
  ):
    raise CaptureError("input_error", "prefetch_order must be a permutation of all wave IDs")
  # Explicit orders share the same bind prefix and prefetch spacing, even in natural order.
  # Only the legacy default interleaves each wave's allocations and prefetches.
  reorder = bool(prefetch_order)
  bodies: dict[str, str] = {}
  for t in templates.values():
    if bodies.setdefault(t.symbol, t.body) != t.body:
      raise CaptureError("input_error", f"conflicting sealed definitions of {t.symbol}")

  args: list[str] = []
  outputs: dict[str, tuple[str, str]] = {}
  total_l2 = 0
  for idx, w in enumerate(waves):
    t = templates[w.slot]
    total_l2 += t.contract.l2_spm_bytes
    for i, name in enumerate(t.names):
      if (i < t.output and w.input_from is not None) or (i == t.output and w.wave_id in producers):
        continue
      gname = f"w{idx}_{name}"
      args.append(f"%{gname} : !nest.global_memref<{t.types[i]}>")
      if i == t.output:
        outputs[w.wave_id] = (gname, name)

  first = templates[waves[0].slot].contract
  lines = [
    "builtin.module {",
    *bodies.values(),
    f"  nest.context @{context_name}({', '.join(args)}) placement = 1 "
    f"resource_contract = #nest.context_resources<l2_mode = {first.l2_mode}, "
    f"allowed_profiles = {list(first.allowed_profiles)}, "
    f"logical_tasks = {len(waves)}, l2_spm_bytes = {max(total_l2, 65536)}, "
    f"requested_contexts_per_tile = {max(w.ctx for w in waves) + 1}> {{",
  ]

  def prefetch(index: int) -> None:
    wave = waves[index]
    if wave.input_from is None:
      for i in range(templates[wave.slot].output):
        lines.append(
          f"    %pw{index}v{i} = nest.dma.prefetch.async %gw{index}v{i} into %sw{index}v{i}"
          f' : !nest.event<"pw{index}v{i}">'
        )

  for idx, w in enumerate(waves):
    t = templates[w.slot]
    for i, view in enumerate(t.views):
      if (i < t.output and w.input_from is not None) or (i == t.output and w.wave_id in producers):
        continue
      rank = len(view.dims)
      lines.append(
        f"    %gw{idx}v{i} = nest.subview %w{idx}_{t.names[i]} offsets = {[0] * rank} "
        f"sizes = {list(view.dims)} strides = {[1] * rank} : !nest.global_view<{t.types[i]}>"
      )
    for i, view in enumerate(t.views):
      if i < t.output and w.input_from is not None:
        continue
      access = f'role = "{view.role}"'
      if i == t.output and w.wave_id in producers:
        access = 'role = "inout" sharing = "context-local"'
      lines.append(
        f'    %sw{idx}v{i} = nest.alloc slot = "sw{idx}v{i}" {access} '
        f'shape = {list(view.dims)} dtype = "{view.dtype}" alignment = {view.alignment} '
        f": !nest.l2_buffer<{t.types[i]}>"
      )
    if not reorder:
      prefetch(idx)
  if reorder:
    for name in prefetch_order:
      prefetch(indices[name])

  lines.append("    %tasks = nest.task.range from = 0 to = 1 : !nest.task_range")
  waits: list[str] = []
  priming: list[str] = []
  for idx, w in enumerate(waves):
    t = templates[w.slot]
    slots = [f"%sw{idx}v{i}" for i in range(len(t.views))]
    deps = [f"%pw{idx}v{i}" for i in range(t.output)]
    if w.input_from is not None:
      src = indices[w.input_from]
      slots[0] = f"%sw{src}v{templates[waves[src].slot].output}"
      deps = [f"%rdy_w{src}"]
    deps.extend(f"%done_w{indices[name]}" for name in w.dependencies)
    if w.warmup:
      priming.append(f"%done_w{idx}")
    else:
      deps.extend(done for done in priming if done not in deps)
    lines.append(
      f"    %done_w{idx}, %rel_w{idx}, %rdy_w{idx} = nest.dispatch.tasks.async @{t.symbol} "
      f"l1_mode = {t.l1_mode} context = {w.ctx} tasks(%tasks) globals() "
      f"bindings({', '.join(slots)}) ins({', '.join(slots[:-1])}) outs({slots[-1]}) "
      "signal_policy { input_released = #nest.aggregate<all_tasks>, "
      f"output_ready = #nest.aggregate<all_tasks> }} depends_on({', '.join(deps)}) "
      f': (!nest.event<"done_w{idx}">, !nest.event<"rel_w{idx}">, !nest.event<"rdy_w{idx}">)'
    )
    if w.input_from is None:
      for i in range(t.output):
        lines.append(f"    nest.release {slots[i]} depends_on(%pw{idx}v{i}, %rel_w{idx})")
    else:
      lines.append(f"    nest.release {slots[0]} depends_on(%rdy_w{indices[w.input_from]}, %rel_w{idx})")
    if w.wave_id not in producers:
      i = t.output
      lines.append(
        f"    %st_w{idx}v{i} = nest.dma.store.async {slots[i]} into %gw{idx}v{i} "
        f'depends_on(%rdy_w{idx}) : !nest.event<"st_w{idx}v{i}">'
      )
      lines.append(f"    nest.release {slots[i]} depends_on(%st_w{idx}v{i})")
      waits.append(f"%st_w{idx}v{i}")
    waits.append(f"%done_w{idx}")
  lines.extend((f"    nest.await {', '.join(waits)}", "    nest.return", "  }", "}", ""))
  return "\n".join(lines), outputs


def _build_wave_hbm_bindings(
  waves: list[WaveSpec],
  releases_by_slot: dict[str, ProgramRelease],
  sealed_by_slot: dict[str, _Sealed],
  *,
  base_iova: int = 0x400000,
) -> tuple[dict[str, GlobalBinding], dict[str, bytes]]:
  """Relocate external views in dispatch order. Intermediate C never gets an HBM address."""
  templates, _, producers = _plan(waves, sealed_by_slot)
  if releases_by_slot.keys() != templates.keys() or type(base_iova) is not int or base_iova % 0x1000:
    raise CaptureError("input_error", "expected matching releases and a page-aligned HBM base")
  for release in releases_by_slot.values():
    for slot, image in release.packages.items():
      if base_iova < release.scenario["slots"][slot]["hbm_iova"] + len(image.text):
        raise CaptureError("input_error", "wave HBM base must be above the PROGRAM sources")
  cursor = base_iova
  bindings: dict[str, GlobalBinding] = {}
  inputs: dict[str, bytes] = {}
  for idx, w in enumerate(waves):
    t = templates[w.slot]
    rel = releases_by_slot[w.slot]
    for i, name in enumerate(t.names):
      orig = rel.bindings.get(name)
      if (
        orig is None
        or orig.name != name
        or orig.size_bytes != t.views[i].bytes
        or orig.permissions != ("r" if i < t.output else "w")
      ):
        raise CaptureError("input_error", f"{w.wave_id}/{name}: incompatible release binding")
      if (i < t.output and w.input_from is not None) or (i == t.output and w.wave_id in producers):
        continue
      gname = f"w{idx}_{name}"
      bindings[gname] = replace(orig, name=gname, base_iova=cursor)
      cursor += ((orig.size_bytes + 0xFFF) // 0x1000) * 0x1000
      if i < t.output:
        inputs[gname] = w.case.inputs[_input_name(w, name)]
  if cursor > HardwareConfig().hbm_capacity_bytes:
    raise CaptureError("input_error", "wave bindings exceed HBM capacity")
  return bindings, inputs
