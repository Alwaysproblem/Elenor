"""T043-P W5 inputs for one Program: control template, assembly call layer and binding.

`sources` is a pure function of the plan geometry. It reads and writes nothing; the caller places
the three texts in an isolated hardware/coral_nexus copy and runs the ordinary cn package build.
"""

from __future__ import annotations

import yaml

from hardware.coral_nexus.verification.checkers.cu_peak_plan import PROGRAMS, Program
from pipeline_validator.package.cu_policy_contract import OPERATION_SCHEMA, R5_SCHEMA

# Frame of cu_short_tail/cu_matmul_pure: each operand owns one 1024-byte L1 Arena round.
_ROUND = 1024
_A, _B, _Y = 0, _ROUND, 2 * _ROUND
_L2_BYTES = 4096
# Event ordinals: A in, B in, phase, one per chain, then the single Y move.
_PHASE, _FIRST_CHAIN = 2, 3
_INCLUDES = ("cu_fuse.inc", "cu_multi.inc", "cu_pure_id.inc", "cu_fused3_integer.inc", "cu_peak.inc")
_OPERANDS = (("a", "A", "r"), ("b", "B", "r"), ("y", "Y", "w"))


def sources(program: Program) -> dict[str, str]:
  """The .S call layer, the .mlir control plane and the cn_binding/v1 binding, keyed by H path."""
  if program not in PROGRAMS:
    raise ValueError("program outside the physical calibration roster")
  name = program.name
  return {
    f"kernels/library/cu/{name}.S": _assembly(program),
    f"kernels/library/cu/{name}.mlir": _template(program),
    f"kernels/bindings/{name}.yaml": _binding(program),
  }


def _assembly(p: Program) -> str:
  lines = [
    f"/* {p.name}: {p.chains} x {p.m}x{p.tn}x{p.k}, {p.mode}. */",
    *(f'#include "{inc}"' for inc in _INCLUDES),
    "",
    f"CU_PEAK {p.name}, {p.n}, {p.chains}, {int(p.r5)}, {p.m}, {p.tk}",
  ]
  return "\n".join((*lines, ""))


def _template(p: Program) -> str:
  """Single-Task control plane: whole-buffer direct moves of A, B, Y, plus the legacy scratch."""
  rows = p.shapes
  kinds = [f"{r}x{c}xbf16" for r, c in rows]
  extents = [f"[{r}, {c}]" for r, c in rows]
  allocs = [
    f'    %{name} = tile.alloc shape = {extent} dtype = "bf16" alignment = 32 : !tile.l1_buffer<{kind}>'
    for name, extent, kind in zip(("a", "b", "y"), extents, kinds, strict=True)
  ]
  if not p.r5:
    allocs.append(allocs[2].replace("%y = ", "%c = ", 1))
    allocs.extend(
      f'    %{name} = tile.alloc shape = [8] dtype = "i32" alignment = 32 : !tile.l1_buffer<8xi32>'
      for name in ("wide", "zero")
    )
  lines = [
    "builtin.module {",
    f"  tile.program @{p.name}(%task : !nest.task, %aa : !nest.l2_buffer<{kinds[0]}>,",
    f"      %bb : !nest.l2_buffer<{kinds[1]}>, %yy : !nest.l2_buffer<{kinds[2]}>)",
    "      resource_contract = #tile.resources<allowed_profiles = [0],",
    f"        tile_l1_spm_bytes_per_context = {len(allocs) * _ROUND}> {{",
    f"    %av = tile.subview %aa offsets = [0, 0] sizes = {extents[0]} strides = [1, 1]",
    f"      : !nest.l2_view<{kinds[0]}>",
    f"    %bv = tile.subview %bb offsets = [0, 0] sizes = {extents[1]} strides = [1, 1]",
    f"      : !nest.l2_view<{kinds[1]}>",
    f"    %yv = tile.subview %yy offsets = [0, 0] sizes = {extents[2]} strides = [1, 1]",
    f"      : !nest.l2_view<{kinds[2]}>",
    *allocs,
    '    %ea = tile.load.async %av into %a : !tile.event<"load_a">',
    "    tile.await %ea",
    '    %eb = tile.load.async %bv into %b : !tile.event<"load_b">',
    "    tile.await %eb",
    "    tile.signal input_released(%task)",
    '    %ey = tile.store.async %y into %yv : !tile.event<"store_y">',
    "    tile.await %ey",
    "    tile.signal output_ready(%task)",
    "    tile.return",
    "  }",
    f"  nest.context @cu_peak(%A : !nest.global_memref<{kinds[0]}>,",
    f"      %B : !nest.global_memref<{kinds[1]}>, %Y : !nest.global_memref<{kinds[2]}>) placement = 1",
    "      resource_contract = #nest.context_resources<l2_mode = 0, allowed_profiles = [0],",
    f"        logical_tasks = 1, l2_spm_bytes = {_L2_BYTES}, requested_contexts_per_tile = 1> {{",
    f"    %ga = nest.subview %A offsets = [0, 0] sizes = {extents[0]} strides = [1, 1]",
    f"      : !nest.global_view<{kinds[0]}>",
    f"    %gb = nest.subview %B offsets = [0, 0] sizes = {extents[1]} strides = [1, 1]",
    f"      : !nest.global_view<{kinds[1]}>",
    f"    %gy = nest.subview %Y offsets = [0, 0] sizes = {extents[2]} strides = [1, 1]",
    f"      : !nest.global_view<{kinds[2]}>",
    f'    %a = nest.alloc slot = "a" role = "in" shape = {extents[0]} dtype = "bf16" alignment = 256',
    f"      : !nest.l2_buffer<{kinds[0]}>",
    f'    %b = nest.alloc slot = "b" role = "in" shape = {extents[1]} dtype = "bf16" alignment = 256',
    f"      : !nest.l2_buffer<{kinds[1]}>",
    f'    %y = nest.alloc slot = "y" role = "out" shape = {extents[2]} dtype = "bf16" alignment = 256',
    f"      : !nest.l2_buffer<{kinds[2]}>",
    '    %pa = nest.dma.prefetch.async %ga into %a : !nest.event<"prefetch_a">',
    '    %pb = nest.dma.prefetch.async %gb into %b : !nest.event<"prefetch_b">',
    "    %tasks = nest.task.range from = 0 to = 1 : !nest.task_range",
    f"    %done, %released, %ready = nest.dispatch.tasks.async @{p.name} l1_mode = 0",
    "      tasks(%tasks) globals() bindings(%a, %b, %y) ins(%a, %b) outs(%y)",
    "      signal_policy { input_released = #nest.aggregate<all_tasks>,",
    "        output_ready = #nest.aggregate<all_tasks> }",
    '      depends_on(%pa, %pb) : (!nest.event<"done">, !nest.event<"released">, !nest.event<"ready">)',
    "    nest.release %a depends_on(%pa, %released)",
    "    nest.release %b depends_on(%pb, %released)",
    '    %stored = nest.dma.store.async %y into %gy depends_on(%ready) : !nest.event<"stored">',
    "    nest.release %y depends_on(%stored)",
    "    nest.await %stored, %done",
    "    nest.return",
    "  }",
    "}",
  ]
  return "\n".join((*lines, ""))


def _move(binding: int, direction: str, frame_offset: int, byte_length: int, event: int) -> dict:
  return {
    "kind": "move",
    "carrier": "static_index",
    "binding": binding,
    "direction": direction,
    "l2_offset": 0,
    "frame_offset": frame_offset,
    "byte_length": byte_length,
    "event": event,
  }


def _views(p: Program) -> list[dict]:
  return [
    {
      "handle": handle,
      "external": external,
      "actual_view": f"l1:{index}",
      "shape": list(dims),
      "dtype": "bf16",
      "layout": "contiguous",
      "permission": access,
      "alias": None,
    }
    for index, ((handle, external, access), dims) in enumerate(zip(_OPERANDS, p.shapes, strict=True))
  ]


def _r5_rows(p: Program) -> tuple[list[dict], list[dict], list[dict]]:
  """Three legacy Frame views, one vrf-source chain per block and one settled L2 block per chain."""
  block = 2 * p.m * p.tn
  chain = {
    "phase": 0,
    "source": "vrf",
    "family": "c048_tm12" if p.mode == "BF16-TAIL" else "reference",
    "m": p.m,
    "n": p.tn,
    "k": p.k,
    "m_mask": (1 << p.m) - 1,
    "n_mask": (1 << p.tn) - 1,
  }
  views = [
    {"offset": offset, "byte_length": length, "readable": True, "writable": True}
    for offset, length in zip((_A, _B, _Y), (2 * rows * cols for rows, cols in p.shapes), strict=True)
  ]
  outputs = [
    {
      "binding": 2,
      "l2_offset": c * block,
      "byte_length": block,
      "dtype": "bf16",
      "layout": "contiguous_row_major",
      "shape": [p.m, p.tn],
      "value": {"op": "narrow_rne", "in": [{"op": "chain_acc", "chain": c, "occurrence": 0}]},
    }
    for c in range(p.chains)
  ]
  return views, [chain.copy() for _ in range(p.chains)], outputs


def program_policy(p: Program) -> dict:
  """The authored rows, before W5 adds instruction offsets and Frame reservations."""
  a_bytes, b_bytes, y_bytes = (2 * rows * cols for rows, cols in p.shapes)
  chains, out = p.chains, _FIRST_CHAIN + p.chains
  acc = "FP32-TAIL" if p.mode == "BF16-TAIL" else "FP32-MAC"
  actions = [
    _move(0, "l2_to_frame", _A, a_bytes, 0),
    _move(1, "l2_to_frame", _B, b_bytes, 1),
    {"kind": "phase", "instances": chains, "event": _PHASE},
    *({"kind": "chain", "logical_slot": c, "bank": 0, "event": _FIRST_CHAIN + c} for c in range(chains)),
    _move(2, "frame_to_l2", _Y, y_bytes, out),
  ]
  events: list[dict] = [
    *({"after": []} for _ in range(_FIRST_CHAIN)),
    *({"after": [_PHASE]} for _ in range(chains)),
    {"after": list(range(_FIRST_CHAIN, out))},
  ]
  policy: dict = {"task_pairs": chains, "actions": actions, "events": events}
  if p.r5 or p.n > 1:
    policy["schema"] = R5_SCHEMA if p.r5 else OPERATION_SCHEMA
    group = {} if p.r5 else {"operand_group": 0}
    policy["operations"] = [
      {"chain": c, "step": step, "mode": mode, **group}
      for step, mode in (("seed", acc), ("mac", p.mode), ("drain", acc))
      for c in range(chains)
    ]
  if p.r5:
    policy["views"], policy["chains"], policy["outputs"] = _r5_rows(p)
  return policy


def _binding(p: Program) -> str:
  views = _views(p)
  kernel_id = f"K-CU-PEAK-{p.kind.upper()}-" + (f"PAIR-N{p.n}" if p.chains == 2 else f"N{p.n}")
  return yaml.safe_dump(
    {
      "schema": "cn_binding/v1",
      "kernel": p.name,
      "assembly": p.name,
      "layout": ["A", "B"],
      "numeric_profile_id": "w3_bf16_fp32_rod_v1",
      "target": p.target,
      "patch_mask": [],
      "manifest_kernel": {
        "entry_class": "cu_frame",
        "kernel_id": kernel_id,
        "kernel_version": 1,
        "source_node": p.name.removeprefix("cu_"),
        "ins": views[:2],
        "outs": views[2:],
        "setup_policy": program_policy(p),
      },
    },
    sort_keys=False,
  )
