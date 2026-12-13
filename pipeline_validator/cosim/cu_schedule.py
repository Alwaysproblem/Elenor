"""Replicate a Loader-verified CU role, not its executable or its storage, across Contexts."""

from __future__ import annotations

from dataclasses import replace

from ..execution_ir import ExecTileGroupTask, GlobalBinding
from .native_vme_dual import collect_dispatches, dispatch_symbol, sealed_context_name, split_sealed_module
from .run import CosimInputError


def global_name(ctx: int, name: str) -> str:
  # Keep Context 0's original release binding. The second Context gets the same
  # private addresses in its single-pin control and in the dual schedule.
  return name if ctx == 0 else f"ctx{ctx}_{name}"


def private_bindings(
  originals: dict[str, GlobalBinding], text_end: int, contexts: tuple[int, ...]
) -> dict[str, GlobalBinding]:
  """Relocate a whole binding set, preserving relative offsets and alignment after all image ranges."""
  high = max(text_end, max(b.base_iova + b.size_bytes for b in originals.values()))
  stride = 1 << (high - 1).bit_length()
  result: dict[str, GlobalBinding] = {}
  for ctx in contexts:
    for key, binding in originals.items():
      name = global_name(ctx, key)
      if name in result or (ctx and name in originals):
        raise CosimInputError(f"duplicate CU global binding {name}")
      result[name] = (
        binding if not ctx else replace(binding, name=name, base_iova=binding.base_iova + ctx * stride)
      )
  return result


def build_schedule(
  source: str,
  task: ExecTileGroupTask,
  kernel: dict,
  contexts: tuple[int, ...],
  *,
  layout: tuple[int, ...] | None = None,
) -> str:
  """Replace only nest.context. Each dispatch has its own DMA, releases and completion events.

  The CU Loader already proves full, contiguous direct views. Derive every type,
  permission, placement and binding position from those views. The caller must
  recompile and check the relocated roles against the sealed tile program.
  An optional fixed layout keeps L2 offsets stable when varying active pins or
  dispatch order. Inactive stripes have no DMA, dispatch, or writable binding.
  """
  if layout is None:
    layout = contexts
  elif not set(contexts) <= set(layout) or len(set(layout)) != len(layout):
    raise CosimInputError("invalid CU private layout")
  dispatches = collect_dispatches(task)
  contract = task.resource_contract
  if len(dispatches) != 1 or contract is None or contract.logical_tasks != 1 or contract.l2_cache:
    raise CosimInputError("CU schedule requires one private, single-Task template")
  _, req, role = dispatches[0]
  domain = role.task_domain
  if role.context_id is not None or domain is None or domain.to_task != domain.from_task + 1:
    raise CosimInputError("expected one unpinned CU dispatch")
  buffers = {b.slot: b for b in task.l2_buffers}
  policy = kernel["setup_policy"]["bindings"]
  views = [buffers[slot] for slot in role.actuals]
  ins = [i for i, b in enumerate(views) if b.role == "in"]
  outs = [i for i, b in enumerate(views) if b.role == "out"]
  if (
    not ins
    or not outs
    or len(ins) + len(outs) != len(views)
    or any(b.sharing != "private" for b in views)
  ):
    raise CosimInputError("the CU schedule needs disjoint, private inputs and outputs")
  types = ["x".join((*map(str, b.dims), b.dtype)) for b in views]
  args = ", ".join(
    f"%{global_name(c, v['name'])} : !nest.global_memref<{t}>"
    for c in layout
    if c in contexts
    for v, t in zip(policy, types, strict=True)
  )
  symbol = dispatch_symbol(source)
  lines = [
    split_sealed_module(source),
    f"  nest.context @{sealed_context_name(source)}({args}) placement = {role.tile_mask} "
    f"resource_contract = #nest.context_resources<l2_mode = {contract.l2_mode}, "
    f"allowed_profiles = {list(contract.allowed_profiles)}, logical_tasks = {len(contexts)}, "
    f"l2_spm_bytes = {len(layout) * contract.l2_spm_bytes}, "
    f"requested_contexts_per_tile = {max(layout) + 1}> {{",
  ]

  def prefetch(c: int) -> None:
    for i in ins:
      lines.append(
        f'    %p{c}v{i} = nest.dma.prefetch.async %g{c}v{i} into %s{c}v{i} : !nest.event<"p{c}v{i}">'
      )

  # A dispatch becomes eligible on its own last input DMA. If the request
  # order differs from placement, declare the views first so the earlier
  # request can issue its prefetch first, without changing either address.
  reorder = contexts != tuple(c for c in layout if c in contexts)
  for c in layout:
    for i, view in enumerate(views if c in contexts else ()):
      rank = len(view.dims)
      lines.append(
        f"    %g{c}v{i} = nest.subview %{global_name(c, policy[i]['name'])} offsets = {[0] * rank} "
        f"sizes = {list(view.dims)} strides = {[1] * rank} : !nest.global_view<{types[i]}>"
      )
    for i, view in enumerate(views):
      access = view.role if c in contexts else "in"
      lines.append(
        f'    %s{c}v{i} = nest.alloc slot = "s{c}v{i}" role = "{access}" shape = {list(view.dims)} '
        f'dtype = "{view.dtype}" alignment = {view.alignment} : !nest.l2_buffer<{types[i]}>'
      )
    if not reorder and c in contexts:
      prefetch(c)
  if reorder:
    for c in contexts:
      prefetch(c)
  lines.append(
    f"    %tasks = nest.task.range from = {domain.from_task} to = {domain.to_task} : !nest.task_range"
  )
  for c in contexts:
    slots = [f"%s{c}v{i}" for i in range(len(views))]
    lines.append(
      f"    %done{c}, %released{c}, %ready{c} = nest.dispatch.tasks.async @{symbol} "
      f"l1_mode = {req.requested_l1_mode} context = {c} tasks(%tasks) globals() "
      f"bindings({', '.join(slots)}) ins({', '.join(slots[i] for i in ins)}) "
      f"outs({', '.join(slots[i] for i in outs)}) "
      "signal_policy { input_released = #nest.aggregate<all_tasks>, "
      f"output_ready = #nest.aggregate<all_tasks> }} depends_on({', '.join(f'%p{c}v{i}' for i in ins)}) "
      f': (!nest.event<"done{c}">, !nest.event<"released{c}">, !nest.event<"ready{c}">)'
    )
  wait = []
  for c in layout:
    if c not in contexts:
      lines.extend(f"    nest.release %s{c}v{i}" for i in range(len(views)))
      continue
    for i in ins:
      lines.append(f"    nest.release %s{c}v{i} depends_on(%p{c}v{i}, %released{c})")
    for i in outs:
      lines.append(
        f"    %stored{c}v{i} = nest.dma.store.async %s{c}v{i} into %g{c}v{i} "
        f'depends_on(%ready{c}) : !nest.event<"stored{c}v{i}">'
      )
      lines.append(f"    nest.release %s{c}v{i} depends_on(%stored{c}v{i})")
      wait.append(f"%stored{c}v{i}")
    wait.append(f"%done{c}")
  lines.extend((f"    nest.await {', '.join(wait)}", "    nest.return", "  }", "}", ""))
  return "\n".join(lines)
