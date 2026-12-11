"""Independent machine-word witnesses for the cu_frame progress verifier."""

from __future__ import annotations

import json
import struct

import pytest

from pipeline_validator.package.binding_ir import H, PackageError
from pipeline_validator.package.cu_progress import audit_cu_progress

C = {
  **{
    r["name"]: r["address"]
    for r in json.loads((H / "protocol/generated/cn_layout.json").read_bytes())["csr"]
  },
  **{
    k: int(v, 16)
    for k, v in json.loads((H / "protocol/cu_carriers_known_vectors_v1.json").read_bytes())[
      "expected_addresses"
    ].items()
  },
}


def csr(name, arg, reg=False):
  return C["nexus." + name] << 20 | arg << 15 | (1 if reg else 5) << 12 | 0x73


def addi(rd, rs, imm):
  return ((imm & 4095) << 20) | (rs << 15) | (rd << 7) | 0x13


def audit(words, *, dynamic=False, stack=False):
  policy = {
    "frame_bytes": 4,
    "bindings": [
      {"name": "x", "access": "r", "byte_length": 2},
      {"name": "y", "access": "w", "byte_length": 2},
    ],
    "actions": [
      {
        "kind": "move",
        "event": 0,
        "carrier": "dynamic_range" if dynamic else "static_index",
        "direction": "l2_to_frame",
        "binding": 0,
        "frame_offset": 0,
        "l2_offset": 0,
        "byte_length": 2,
      },
      {
        "kind": "move",
        "event": 1,
        "carrier": "static_index",
        "direction": "frame_to_l2",
        "binding": 1,
        "frame_offset": 2,
        "l2_offset": 0,
        "byte_length": 2,
      },
    ],
    "events": [{"after": []}, {"after": [0]}],
  }
  env = {
    "reserved_bytes": 4,
    "regions": [
      {"name": "x", "kind": "input", "offset": 0, "size_bytes": 2},
      {"name": "y", "kind": "output", "offset": 2, "size_bytes": 2},
    ],
  }
  if stack:
    env["reserved_bytes"] = policy["frame_bytes"] = 8
    env["regions"].append({"name": "stack", "kind": "scratch", "offset": 4, "size_bytes": 4})
  return audit_cu_progress(
    struct.pack("<" + "I" * len(words), *words), entry_offset=0, policy=policy, frame_envelope=env
  )


def copy_program():
  # lhu t0,0(a0); sh t0,2(a0). No path/opcode-name comparison against the implementation.
  return [
    csr("cu.action.submit", 0),
    csr("event.wait", 0),
    0x00055283,
    0x00551123,
    csr("phase.signal", 0),
    csr("cu.action.submit", 1),
    csr("event.wait", 1),
    csr("phase.signal", 1),
    csr("task.ret", 0),
  ]


def test_wait_requires_prior_autonomous_producer():
  words = copy_program()
  verified = audit(words)
  assert verified["event_incarnations"] == {"0": 1, "1": 1}
  words[0], words[1] = words[1], words[0]
  with pytest.raises(PackageError, match="CU_WAIT_BEFORE_PRODUCER"):
    audit(words)


def test_irreducible_branch_cannot_hide_a_submit():
  with pytest.raises(PackageError, match="CU_UNPROVED_CONTROL_FLOW"):
    audit([0x00029463, *copy_program()])  # bne t0,x0,+8: producer may be skipped


def test_dynamic_staging_checks_source_origin_completeness_and_range():
  params = [
    csr("cu.param.l2_offset", 0, True),
    csr("cu.param.frame_offset", 0, True),
    csr("cu.param.token", 0, True),
    csr("cu.param.length", 6, True),
  ]
  words = copy_program()
  assert audit([addi(6, 0, 2), *params, *words], dynamic=True)["dynamic_sources"]
  for regs, staging, code in [
    ([], params, "CU_PARAM_SOURCE_UNKNOWN"),
    ([addi(6, 0, 2)], params[:-1], "CU_PARAM_INCOMPLETE"),
    ([addi(6, 0, 4)], params, "CU_DYNAMIC_RANGE"),
  ]:
    with pytest.raises(PackageError, match=code):
      audit([*regs, *staging, *words], dynamic=True)


def test_unsupported_memory_base_or_control_return_never_proves_progress():
  for index, word, code in [
    (2, 0x00005283, "CU_FRAME_ADDRESS"),
    (2, 0x00015283, "CU_FRAME_ADDRESS"),
    (8, 0x00008067, "CU_UNPROVED_INSTRUCTION"),
    (8, csr("task.ret", 1), "CU_TERMINATOR"),
  ]:
    words = copy_program()
    words[index] = word
    with pytest.raises(PackageError, match=code):
      audit(words)


def test_frame_stack_must_be_initialized_bounded_and_balanced():
  # sw x0,0(sp); lhu t0,0(sp) exercise allocated storage, not only SP bookkeeping.
  prologue = [
    addi(2, 10, 8),
    addi(2, 2, -4),
    (2 << 15) | (2 << 12) | 0x23,
    (2 << 15) | (5 << 12) | (5 << 7) | 3,
  ]
  assert audit([*prologue, addi(2, 2, 4), *copy_program()], stack=True)["stack_bytes"] == 4
  with pytest.raises(PackageError, match="CU_TERMINATOR"):
    audit([*prologue, *copy_program()], stack=True)
  with pytest.raises(PackageError, match="CU_STACK_UNKNOWN"):
    audit([addi(2, 10, 2), *copy_program()], stack=True)


def test_no_output_store_after_last_egress_move():
  words = copy_program()
  with pytest.raises(PackageError, match="CU_OUTPUT_ORDER"):
    audit([*words[:-2], words[3], *words[-2:]])


@pytest.mark.parametrize("duplicate", [False, True])
def test_static_output_coverage_is_per_binding_not_the_union_across_outputs(duplicate):
  # Both outputs use the same numeric offsets in different bindings. Commit in reverse
  # order and interleave the two: coverage of the intact output must not fill the other's hole.
  submit = lambda n: [csr("cu.action.submit", n), csr("event.wait", n)]
  actions = [
    {
      "kind": "move",
      "event": 0,
      "binding": 0,
      "carrier": "static_index",
      "direction": "l2_to_frame",
      "l2_offset": 0,
      "frame_offset": 0,
      "byte_length": 2,
    }
  ]
  for event, (binding, frame, dest) in enumerate(
    ((1, 6, 2), (2, 10, 2), (1, 4, 0), (2, 8, 2 if duplicate else 0)), 1
  ):
    actions.append(
      {
        **actions[0],
        "event": event,
        "binding": binding,
        "direction": "frame_to_l2",
        "frame_offset": frame,
        "l2_offset": dest,
      }
    )
  policy = {
    "actions": actions,
    "events": [{"after": []} for _ in actions],
    "bindings": [
      {"name": n, "access": a, "byte_length": s}
      for n, a, s in (("x", "r", 2), ("y", "w", 4), ("z", "w", 4))
    ],
  }
  env = {
    "regions": [
      {"name": n, "kind": k, "offset": o, "size_bytes": s}
      for n, k, o, s in (("x", "input", 0, 2), ("y", "output", 4, 4), ("z", "output", 8, 4))
    ]
  }
  words = [*submit(0), csr("phase.signal", 0)]
  words.extend((10 << 15) | (2 << 12) | (offset << 7) | 0x23 for offset in (4, 8))  # sw zero,off(a0)
  for event in range(1, 5):
    words.extend(submit(event))
  words.extend([csr("phase.signal", 1), csr("task.ret", 0)])
  text = struct.pack(f"<{len(words)}I", *words)
  if duplicate:
    with pytest.raises(PackageError, match=r"CU_L2_OUTPUT_INCOMPLETE.*z"):
      audit_cu_progress(text, entry_offset=0, policy=policy, frame_envelope=env)
  else:
    result = audit_cu_progress(text, entry_offset=0, policy=policy, frame_envelope=env)
    assert result["settled_l2_outputs"] == {"y": [[0, 4]], "z": [[0, 4]]}
