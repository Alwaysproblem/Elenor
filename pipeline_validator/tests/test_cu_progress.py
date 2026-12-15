"""Independent machine-word witnesses for the cu_frame progress verifier."""

from __future__ import annotations

import json
import struct
import subprocess
from copy import deepcopy

import pytest
import yaml

from pipeline_validator.cosim.program_prepare import load_program_release
from pipeline_validator.package.binding_ir import H, PackageError
from pipeline_validator.package.cu_progress import Value, audit_cu_progress
from pipeline_validator.package.cu_values import OutputProof
from pipeline_validator.package.instruction_coverage import decode_form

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


@pytest.fixture(scope="module")
def linked_values(tmp_path_factory):
  root = tmp_path_factory.mktemp("cu-values")
  programs = {}
  for name, n in (
    ("cu_matmul_pure", 3),
    ("cu_dual_full", 3),
    ("cu_fuse_inplace", 1),
    ("cu_affine_frame", 1),
    ("cu_range_select", 1),
    ("cu_recycle_input", 1),
    ("cu_preload_tail_n3", 3),
  ):
    config = H / f"configs/cu_c2_n{n}.yaml"
    binding = H / f"kernels/bindings/{name}_v3.yaml"
    dest = root / name
    subprocess.run(
      [H / "scripts/cn.sh", "package", "--binding", binding, "--config", config, "--out", dest], check=True
    )
    release = load_program_release(dest / "release.yaml", dest, config_path=config)
    image = release.packages["B"]
    kernel = image.to_dict()["binding_manifest"]["kernels"][0]
    words = [word for (word,) in struct.iter_unpack("<I", image.text)]
    target = yaml.safe_load(config.read_bytes())
    programs[name] = words, kernel["setup_policy"], kernel["frame_envelope"], target
  return programs


def _values(program):
  words, policy, frame, target = program
  return audit_cu_progress(
    struct.pack(f"<{len(words)}I", *words),
    entry_offset=0,
    policy=policy,
    frame_envelope=frame,
    target=target,
  )


@pytest.mark.parametrize(("count", "stride", "base"), [(2, 32, 0), (3, 64, 8), (5, 32, 0)])
def test_selected_move_proves_every_input_and_frame_interval(linked_values, count, stride, base):
  program = deepcopy(linked_values["cu_range_select"])
  words, policy, env, _ = program
  choice = policy["outputs"][0]["value"]
  move = policy["actions"][1]
  width = choice["slice_bytes"]
  choice["offsets"] = [base + i * stride for i in range(count)]
  extent = choice["offsets"][-1] + width
  policy["bindings"][1]["byte_length"] = extent
  move.update(l2_offset=base, frame_offset=1024 + base, byte_length=extent - base)
  policy["views"][1]["byte_length"] = extent
  env["regions"][1]["size_bytes"] = extent
  shift = next(i for i, w in enumerate(words) if decode_form(w) == "slli")
  words[shift] = (words[shift] & ~(31 << 20)) | ((stride.bit_length() - 1) << 20)
  if base:
    rd = (words[shift] >> 7) & 31
    words.insert(shift + 1, addi(rd, rd, base))
    for view in policy["views"]:
      view["pc_end"] += 4
  report = _values(program)
  selected = report["selection"]
  assert report["version"] == "cn_cu_progress_audit/v6"
  assert selected["schema"] == "cn_cu_selection/v1"
  assert (selected["selector_binding"], selected["selector_offset"]) == (0, 2)
  assert decode_form(words[selected["load_seq"] - 1]) == "lhu"
  assert words[selected["submit_seq"] - 1] == csr("cu.action.submit", 1)
  assert len(selected["cases"]) == count and "submissions" not in report
  for off, delta in zip(choice["offsets"], selected["cases"], strict=True):
    path = report | delta
    seed, read, write = path["submissions"]
    assert seed["seq"] < selected["load_seq"] < read["seq"] == selected["submit_seq"] < write["seq"]
    assert (read["l2_offset"], read["frame_offset"], read["length"]) == (off, 1024 + off, width)
    assert path["settled_l2_outputs"] == {"Y": [[0, width]]}
    (delivery,) = path["deliveries"]
    (run,) = delivery["runs"]
    assert path["value_nodes"][run["node"]]["op"] == "binding_select"
    assert (run["first_lane"], run["byte_length"]) == (off // 2, width)
    assert delivery["submit_seq"] == write["seq"] < delivery["wait_seq"]


@pytest.mark.parametrize(
  ("defect", "code"),
  [
    ("no_wait", "CU_MOVE_IN_FLIGHT"),
    ("wrong_halfword", "CU_PARAM_SOURCE_UNKNOWN"),
    ("static_instead", "CU_SELECTION_SOURCE"),
    ("parameter_missing", "CU_PARAM_INCOMPLETE"),
    ("wrong_token", "CU_DYNAMIC_RANGE"),
    ("zero_length", "CU_DYNAMIC_RANGE"),
    ("wrap_u16", "CU_OVERFLOW"),
    ("wrong_mapping", "CU_SELECTION_MAPPING"),
    ("unbounded_suffix", "CU_SELECTION_DOMAIN"),
    ("second_outside", "CU_DYNAMIC_RANGE"),
    ("second_uninitialized", "CU_UNINITIALIZED_READ"),
    ("cross_frame_before_move", "CU_SELECTION_DOMAIN"),
    ("output_hole", "CU_OUTPUT_ORDER"),
    ("stale_parameter", "CU_PARAM_INCOMPLETE"),
  ],
)
def test_selected_move_rejects_bad_provenance_or_any_unproved_path(linked_values, defect, code):
  program = deepcopy(linked_values["cu_range_select"])
  words, policy, _, _ = program
  load = next(i for i, w in enumerate(words) if decode_form(w) == "lhu")
  shift = next(i for i, w in enumerate(words) if decode_form(w) == "slli")
  vle = next(i for i, w in enumerate(words) if decode_form(w) == "vle16.v")
  submit = words.index(csr("cu.action.submit", 1))
  if defect == "no_wait":
    words[load - 1], words[load] = words[load], words[load - 1]
  elif defect == "wrong_halfword":
    words[load] &= ~(4095 << 20)
  elif defect == "static_instead":
    words[shift] = addi((words[shift] >> 7) & 31, 0, 0)
  elif defect == "parameter_missing":
    words[submit - 1] = addi(0, 0, 0)
  elif defect == "wrong_token":
    words[submit - 1] = csr("cu.param.token", 0, True)
  elif defect == "zero_length":
    words[submit - 2] = csr("cu.param.length", 0, True)
  elif defect == "wrap_u16":
    words[shift] = (words[shift] & ~(31 << 20)) | (17 << 20)
  elif defect == "wrong_mapping":
    policy["outputs"][0]["value"]["offsets"][1] = 16
  elif defect == "unbounded_suffix":
    # The only declared choice is correct, but the hardware still admits index 1.
    policy["outputs"][0]["value"]["offsets"].pop()
  elif defect == "second_outside":
    policy["actions"][1]["byte_length"] -= 2
  elif defect == "second_uninitialized":
    # Index zero works; the exact same VLE on path one reads the unmoved first half.
    words[vle - 1] = addi((words[vle] >> 15) & 31, 10, 1024)
  elif defect == "cross_frame_before_move":
    # Keep the real selector and ADD. Accessing the selected address before
    # its rejecting MOVE would let an invalid index touch the Frame.
    start = words.index(csr("event.wait", 1)) + 1
    words[submit : vle + 1] = words[start : vle + 1] + words[submit:start]
  elif defect == "output_hole":
    policy["actions"][2]["byte_length"] -= 2
  else:
    words[submit - 1] = words[submit - 2]
  with pytest.raises(PackageError) as rejected:
    _values(program)
  assert rejected.value.code == code


def test_direct_drain_delivers_every_distinct_row_after_its_wait(linked_values):
  report = _values(linked_values["cu_matmul_pure"])
  (delivery,) = report["deliveries"]
  (chain,) = report["output_chains"]
  assert chain["wait_seq"] < delivery["submit_seq"] < delivery["wait_seq"]
  assert report["effective_forms"]["vse16.v"] == 16
  assert "vfmax.vv" not in report["effective_forms"] and "vfadd.vv" not in report["effective_forms"]
  versions = report["value_versions"]
  rows = []
  for run in delivery["runs"]:
    assert run["l2_offset"] == run["first_lane"] * 2 == len(rows) * 32
    assert run["byte_length"] == 32 and run["store_seq"] < chain["wait_seq"]
    producer = versions[str(run["version"])]
    assert report["value_nodes"][producer["node"]]["op"] == "narrow_rne"
    (drain,) = producer["in"]
    row = versions[str(drain)]
    assert row["seed_seq"] == chain["seed_seq"]
    rows.append(row["row"])
  assert rows == list(range(16))


@pytest.mark.parametrize(
  ("fault", "code"),
  [
    ("duplicate", "CU_OPERATION_DRAIN"),
    ("no_store", "CU_CHAIN_ORDER"),
    ("before_wait", "CU_CHAIN_NOT_CLOSED"),
    ("early_ready", "CU_PHASE_ORDER"),
    ("missing_tail", "CU_OUTPUT_ORDER|CU_DATA_PROVENANCE"),
    ("wrong_occurrence", "CU_OUTPUT_ORDER"),
    ("second_move", "CU_OUTPUT_ORDER"),
    ("rewrite_in_flight", "CU_MOVE_IN_FLIGHT"),
  ],
)
def test_direct_publication_has_no_identity_bypass(linked_values, fault, code):
  program = deepcopy(linked_values["cu_matmul_pure"])
  words, policy, _, _ = program
  wait = words.index(csr("event.wait", 3))
  submit = words.index(csr("cu.action.submit", 4))
  ack = words.index(csr("event.wait", 4))
  ready = words.index(csr("phase.signal", 1))
  if fault == "duplicate":
    words[words.index(addi(5, 5, 1))] = addi(5, 5, 0)
  elif fault == "no_store":
    words[next(i for i, w in enumerate(words) if decode_form(w) == "vse16.v")] = addi(0, 0, 0)
  elif fault == "before_wait":
    words[wait], words[submit] = words[submit], words[wait]
  elif fault == "early_ready":
    words[ack], words[ready] = words[ready], words[ack]
  elif fault == "missing_tail":
    policy["actions"][4]["byte_length"] -= 2
  elif fault == "wrong_occurrence":
    policy["outputs"][0]["value"]["in"][0]["occurrence"] += 1
  elif fault == "second_move":
    words[ready:ready] = [words[submit], words[ack]]
  else:
    # t1 points just beyond Y after the final row. A halfword store into its last lane
    # must be refused while that very version is pinned as an outbound source.
    imm = (-2) & 4095
    words.insert(ack, ((imm >> 5) << 25) | (6 << 15) | (1 << 12) | ((imm & 31) << 7) | 0x23)
  with pytest.raises(PackageError, match=code):
    _values(program)


@pytest.mark.parametrize("fault", ["sign", "skip", "add", "cross_chain", "swapped_lanes", "wrong_order"])
def test_permuted_rows_and_lookalike_postprocessing_do_not_prove_relu(linked_values, fault):
  program = deepcopy(linked_values["cu_dual_full"])
  words, policy, _, _ = program
  outputs = policy["outputs"]
  vmax = next(i for i, w in enumerate(words) if decode_form(w) == "vfmax.vv")
  if fault == "sign":
    outputs[0]["value"]["in"][0]["in"][1]["bits"] = 1 << 31
  elif fault == "skip":
    words[vmax] = addi(0, 0, 0)
  elif fault == "add":
    affine = linked_values["cu_affine_frame"][0]
    add = next(w for w in affine if decode_form(w) == "vfadd.vv")
    words[vmax] = (words[vmax] & ((1 << 26) - 1)) | (add & (63 << 26))
  elif fault == "cross_chain":
    outputs[0]["value"], outputs[1]["value"] = outputs[1]["value"], outputs[0]["value"]
  elif fault == "swapped_lanes":
    a, b = [i for i, w in enumerate(words) if decode_form(w) == "lhu"][:2]
    words[a], words[b] = words[b], words[a]
  else:
    outputs[1]["value"]["in"][0]["in"].reverse()
  with pytest.raises(PackageError, match="CU_OUTPUT_ORDER|CU_DATA_PROVENANCE"):
    _values(program)


def test_inplace_requires_c16_not_a_repeated_post_stripe(linked_values):
  program = deepcopy(linked_values["cu_fuse_inplace"])
  report = _values(program)
  (chain,) = report["output_chains"]
  (move,) = report["deliveries"]
  assert all(chain["wait_seq"] < run["store_seq"] < move["submit_seq"] for run in move["runs"])
  words = program[0]
  # Leave the full set of opcodes and the ReLU intact; advance the FP32 stripe by
  # zero instead of 32. Coverage of the destination does not prove its source.
  advance = words.index(addi(5, 5, 32))
  words[advance] = addi(5, 5, 0)
  with pytest.raises(PackageError, match="CU_OUTPUT_ORDER"):
    _values(program)


@pytest.mark.parametrize("fault", ["bias", "reverse_ops", "reuse_first_input"])
def test_vector_proof_checks_the_actual_linked_computation_per_slice(linked_values, fault):
  program = deepcopy(linked_values["cu_affine_frame"])
  words = program[0]
  if fault == "bias":
    i = next(i for i, w in enumerate(words) if decode_form(w) == "lui" and w >> 12 == 0x3F800)
    words[i] ^= 1 << 12
  elif fault == "reverse_ops":
    mul = next(i for i, w in enumerate(words) if decode_form(w) == "vfmul.vv")
    words[mul], words[mul + 1] = words[mul + 1], words[mul]
  else:
    # Second dynamic MOVE: change only its L2 parameter source to x0.
    positions = [i for i, w in enumerate(words) if w == csr("cu.param.l2_offset", 31, True)]
    words[positions[2]] = csr("cu.param.l2_offset", 0, True)
  with pytest.raises(PackageError, match="CU_OUTPUT_ORDER"):
    _values(program)


def test_late_ack_does_not_settle_a_reused_event_or_relabel_prior_bytes(linked_values):
  _, policy, _, _ = deepcopy(linked_values["cu_affine_frame"])
  policy["outputs"][0]["value"] = {
    "op": "copy",
    "in": [{"op": "binding_in", "binding": 0, "offset": 0, "byte_length": 32, "dtype": "bf16"}],
  }
  proof = OutputProof(policy)
  # Two disjoint dynamic subranges share a token, not a delivered version.
  for occurrence in (1, 2):
    off = 16 * (occurrence - 1)
    seq = 10 * occurrence
    source = proof.ingress(0, occurrence, off, off, seq, 4)
    frame = 1024 + off
    value = Value("data", writer=seq + 1, term=source.shift(-512))
    proof.submit(1, occurrence, frame, off, 16, iter([(frame, frame + 16, value)]), 12, seq + 2)
    if occurrence == 2:
      with pytest.raises(PackageError, match="stale"):
        proof.delivered(1, 1, 16, seq + 3)
      with pytest.raises(PackageError, match="not settled"):
        proof.publish(20)
    proof.delivered(1, occurrence, 16, seq + 4)
  proof.publish(20)
  assert [(m["l2_offset"], m["runs"][0]["version"]) for m in proof.deliveries] == [(0, 10), (16, 20)]


@pytest.mark.parametrize("ahead", [2, 3])
def test_preload_can_overlap_one_future_slice_but_not_block_its_own_consumer(linked_values, ahead):
  # Unroll the linked K-pair body into several fills followed by their consumers.
  # Same VRF names, different operand groups; only the preloaded copies can survive.
  program = deepcopy(linked_values["cu_matmul_pure"])
  words, policy, _, _ = program
  _, mac, drain = policy["operations"]
  first = next(i for i, w in enumerate(words) if decode_form(w) == "vle16.v")
  select = mac["pc_begin"] // 4 - 1
  after = words.index(csr("phase.signal", 0))
  load_a, load_b = words[first : first + 4], words[first + 4 : select]
  step = words[select : select + 2]
  body = load_a * ahead + load_b * ahead + step * ahead
  delta = 4 * (len(body) - (after - first))
  words[first:after] = body
  split = 4 * (first + ahead * len(load_a))
  end = split + 4 * ahead * len(load_b)
  mac.update(pc_begin=end + 4, pc_end=end + 8 * ahead)
  drain["pc_begin"] += delta
  drain["pc_end"] += delta
  for view in policy["views"]:
    view["pc_end"] = len(words) * 4
  policy["chains"][0].update(
    source="preload", k=2 * ahead, slice_k=2, a_view=0, b_view=1, a_offset=0, b_offset=0,
    a_stride=32, b_stride=32, load_a_begin=first * 4, load_a_end=split, load_b_begin=split, load_b_end=end,
  )
  if ahead == 3:
    with pytest.raises(PackageError, match="CU_OPERAND_GROUP_BUSY"):
      _values(program)
    return
  first_slice, second = _values(program)["operand_slices"]
  assert second["last_load_seq"] < first_slice["first_mac_seq"] < second["first_mac_seq"]
  assert [first_slice["operand_group"], second["operand_group"]] == [0, 1]
  assert first_slice["bank"] == second["bank"]


def test_recycled_frame_uses_byte_intersections_not_names_or_view_order(linked_values):
  program = deepcopy(linked_values["cu_recycle_input"])
  _, policy, frame, _ = program
  # The two extra aliases grant no write rights and overlap one another.
  # A read of the adjacent row still belongs to X, not to the scratch epoch.
  source, scratch, dest = policy["views"]
  alias = dict(source, pc_begin=4, offset=8, byte_length=24, writable=False)
  policy["views"] = [scratch, alias, dest, dict(alias, offset=4), source]
  frame["regions"][0]["name"] = "x_and_scratch"
  report = _values(program)
  (epoch,) = report["frame_reuse"]["ranges"]
  assert (epoch["offset"], epoch["byte_length"], epoch["pc_begin"], epoch["pc_end"]) == (0, 32, 24, 32)
  for key, seq in (("prior_reads", 6), ("stores", 7), ("reads", 8)):
    assert epoch[key] == [{"seq": seq, "offset": 0, "byte_length": 32}]
  (delivery,) = report["deliveries"]
  assert [(r["first_lane"], r["byte_length"]) for r in delivery["runs"]] == [(16, 32), (0, 32)]
  assert report["settled_l2_outputs"] == {"Y": [[0, 64]]}


@pytest.mark.parametrize(
  ("defect", "code"),
  [
    ("read_before_store", "CU_UNINITIALIZED_READ"),
    ("partial_write", "CU_UNINITIALIZED_READ"),
    ("old_view", "CU_FRAME_STORE"),
    ("old_alias", "CU_FRAME_REUSE"),
    ("other_writer", "CU_FRAME_REUSE"),
    ("not_settled", "CU_MOVE_IN_FLIGHT"),
    ("outside", "CU_VIEW_RANGE"),
    ("closed", "CU_VIEW_ACCESS"),
    ("scalar", "CU_FRAME_REUSE"),
    ("backedge", "CU_FRAME_REUSE"),
    ("wrong_old_value", "CU_OUTPUT_ORDER"),
  ],
)
def test_recycle_does_not_inherit_input_or_extend_permissions(linked_values, defect, code):
  program = deepcopy(linked_values["cu_recycle_input"])
  words, policy, _, _ = program
  prior, scratch, dest = policy["views"]
  if defect == "read_before_store":
    words[6], words[7] = words[7], words[6]
  elif defect == "partial_write":
    # Write 15 lanes, then load 16. The unwritten last two bytes formerly
    # held initialized input; a partial store must not preserve that value.
    words[6:7] = [(words[2] & ~(31 << 15)) | (15 << 15), words[6], words[2]]
    scratch["pc_end"] += 8
    dest["pc_begin"] += 8
    dest["pc_end"] += 8
  elif defect == "old_view":
    policy["views"] = [dict(prior, pc_end=scratch["pc_end"]), dest]
  elif defect == "old_alias":
    policy["views"].append(dict(prior, offset=30, byte_length=4, pc_end=28, writable=False))
  elif defect == "other_writer":
    policy["views"].append(dict(scratch, offset=16, byte_length=8))
  elif defect == "not_settled":
    prior["pc_end"] = scratch["pc_begin"] = 4
  elif defect == "outside":
    scratch["byte_length"] = 66
  elif defect == "closed":
    scratch["pc_end"] = 28
  elif defect == "scalar":
    words[5] = copy_program()[2]
  elif defect == "backedge":
    # Countdown includes the last X0 read, VSE, and reload. Header is
    # outside the scratch epoch: the second iteration would relabel Y.
    disp = (-16) & 8191
    branch = (
      ((disp >> 12) << 31) | (((disp >> 5) & 63) << 25) | (28 << 15) | (1 << 12)
      | (((disp >> 1) & 15) << 8) | (((disp >> 11) & 1) << 7) | 0x63
    )
    words[5:8] = [addi(28, 0, 2), *words[5:8], addi(28, 28, -1), branch]
    prior["pc_end"] = scratch["pc_begin"] = 28
    scratch["pc_end"] = 48
    dest["pc_begin"] += 12
    dest["pc_end"] += 12
  else:
    # Send the retained X0 register to both destinations, not the reloaded X1.
    words[10] = (words[10] & ~(31 << 7)) | (words[11] & (31 << 7))
  with pytest.raises(PackageError) as rejected:
    _values(program)
  assert rejected.value.code == code, rejected.value


@pytest.mark.parametrize("partial", [False, True])
def test_waited_preload_cannot_be_reissued_before_the_readers(linked_values, partial):
  program = deepcopy(linked_values["cu_preload_tail_n3"])
  words, policy, _, _ = program
  if partial:
    policy["actions"][0]["byte_length"] -= 2
    code = "CU_OPERAND_SOURCE"
  else:
    words[words.index(csr("event.wait", 0)) + 1] = csr("cu.action.submit", 0)
    code = "CU_OPERAND_REFILL"
  with pytest.raises(PackageError) as rejected:
    _values(program)
  assert rejected.value.code == code, rejected.value
