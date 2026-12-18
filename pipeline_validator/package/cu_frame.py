"""CU-only program checks shared by the W5 seal and the read-only package Loader."""

from __future__ import annotations

import hashlib
import json
from functools import lru_cache
from typing import Any

import yaml

from ..config import HardwareConfig
from ..execution_ir import ExecGroupActionOp, ExecTileGroupTask, ExecTileRoleBinding, launch_descriptors
from .binding_ir import (
  REPO,
  H,
  PackageError,
  _fields,
  _hex64,
  _linked_slot,
  _view,
  canonical,
  parse_strict,
  slot_program_id_map,
)
from .cu_lifetime import V4FrameLifetime
from .cu_operand import v4_operand_group, v4_operand_plan
from .cu_operation import last_use_plan
from .cu_policy_contract import (
  QUAD_TARGET,
  R5_SCHEMA,
  TARGETS,
  V4_SCHEMA,
  V4_TARGETS,
  policy_capacity,
  project_v4_source_locks,
  quad_profile,
  require_r5_interface,
  require_v4_interface,
)
from .cu_progress import R5_SELECTION_VERSION, R5_VERSION, V4_VERSION, audit_cu_progress, report_digest
from .cu_selection import selection_node


@lru_cache(maxsize=1)
def _rules() -> dict:
  return yaml.safe_load((H / "protocol/w5_cu_package.contract.yaml").read_bytes())


def quad_execution() -> tuple[bytes, bytes]:
  """Authenticate the R4 extension of the v2 projection before W5, W1 or ABI use."""
  protocol = H / "protocol"
  raw = (protocol / "cu_exec_quad.json").read_bytes()
  seal = (protocol / "CU_PROTOCOL_FREEZE.v4.json").read_bytes()
  freeze = parse_strict(seal.decode())
  candidate = freeze.get("candidate") if isinstance(freeze, dict) else None
  candidate = candidate if isinstance(candidate, dict) else {}
  document = parse_strict(raw.decode())
  subject = hashlib.sha256((json.dumps(candidate, sort_keys=True, indent=2) + "\n").encode()).digest()
  profile = quad_profile()
  if (
    freeze["schema"] != "cn_cu_g1_freeze/v1"
    or freeze.get("candidate_sha256") != subject.hex()
    or candidate.get("schema") != "cn_cu_g1_candidate/v1"
    or candidate.get("review_revision") != 4
    or candidate.get("extends_seal_sha256") != profile["extends_seal_sha256"]
    or document
    != {
      "schema": "cn_cu_exec_quad/v1",
      "target": QUAD_TARGET,
      "t002_candidate_sha256": subject.hex(),
      "t002_seal_sha256": hashlib.sha256(seal).hexdigest(),
      "projection_sha256": hashlib.sha256((protocol / "cu_exec_multi.json").read_bytes()).hexdigest(),
    }
  ):
    raise PackageError("CU_TARGET", QUAD_TARGET, "quad execution requires the R4-bound v2 projection")
  for path in (
    H / f"configs/{QUAD_TARGET}.yaml",
    protocol / "cu_quad_v1.json",
    protocol / "w3_vme_mode_tables_v1.json",
    *(H / rel for rel in profile["extends"].values()),
  ):
    key = path.relative_to(REPO).as_posix()
    if hashlib.sha256(path.read_bytes()).hexdigest() != candidate["members"].get(key):
      raise PackageError("CU_TARGET", str(path), "not a member of the accepted quad profile")
  return raw, subject


def target_fingerprint(config: dict) -> dict[str, Any]:
  name = config.get("name")
  if (
    not isinstance(name, str)
    or name not in TARGETS
    or canonical(config) != canonical(yaml.safe_load((H / f"configs/{name}.yaml").read_bytes()))
  ):
    raise PackageError("CU_TARGET", "$.target", "an independent canonical CU configuration is required")
  if name == QUAD_TARGET:
    quad_execution()
  p = config["capabilities"]
  sizes = p["block_geometry"]
  params = json.loads((H / "configs/params.d/upstream_coralnpu.json").read_bytes())["params"]
  return {
    "target_name": name,
    "capabilities_sha256": config["capabilities_sha256"],
    "context_count": p["context_count"],
    "tensor_input_bytes": sizes["operand_element_bytes"],
    "tensor_output_bytes": sizes["operand_element_bytes"],
    "accumulator_bytes": sizes["accumulator_bytes"],
    "rvv_vlen": next(x["value"] for x in params if x["name"] == "rvv_vlen_bits"),
  }


def cu_kernel(package: dict) -> dict | None:
  rows = package["binding_manifest"]["kernels"]
  return rows[0] if rows and rows[0].get("entry_class") == "cu_frame" else None


def validate_entry(entry: dict, path: str, base: dict, image: dict) -> None:
  spec = _rules()
  _fields(entry, spec["entry_fields"], path)
  if (
    any(not isinstance(entry[k], str) or not entry[k].strip() for k in ("kernel_id", "source_node"))
    or type(entry["kernel_version"]) is not int
    or entry["kernel_version"] < 1
  ):
    raise PackageError("CU_PROGRAM_IDENTITY", path)
  if entry["kernel_id"] in {r["id"] for r in base["supported_kernels"]}:
    raise PackageError("CU_CLASS_MIXING", path, "cannot relabel a legacy kernel identity")
  for side in ("ins", "outs"):
    if not isinstance(entry[side], list) or not entry[side]:
      raise PackageError("MISSING_VIEWS", path + "." + side)
    for idx, v in enumerate(entry[side]):
      _view(v, f"{path}.{side}[{idx}]", base)
      if (
        v["alias"] is not None or v["dtype"] != "bf16" or v["permission"] != ("r" if side == "ins" else "w")
      ):
        raise PackageError(
          "CU_VIEW", path + "." + side, "BF16 external input/output capabilities must be disjoint"
        )
  _linked_slot(entry, path, base["scalar"], image)
  _fields(entry["cu_progress"], spec["progress"]["fields"], path + ".cu_progress")
  _hex64(entry["cu_progress"]["sha256"], path + ".cu_progress.sha256")
  if not isinstance(entry["cu_progress"]["version"], str):
    raise PackageError("CU_PROGRESS_VERSION", path)
  validate_frame_envelope(entry["frame_envelope"], path)
  if not isinstance(entry["setup_policy"], dict):
    raise PackageError("CU_FRAME_ENVELOPE_MISMATCH", path)
  if len(canonical(entry["setup_policy"])) > policy_capacity():
    raise PackageError("CU_POLICY_CAPACITY", path + ".setup_policy", "cannot fit the T002 envelope")


def validate_frame_envelope(env: dict, path: str) -> None:
  spec = _rules()
  _fields(env, spec["frame_envelope"]["fields"], path + ".frame_envelope")
  if (
    type(env["reserved_bytes"]) is not int
    or env["reserved_bytes"] < 1
    or not isinstance(env["regions"], list)
    or not env["regions"]
  ):
    raise PackageError("CU_FRAME_ENVELOPE_MISMATCH", path)
  names = set()
  end = 0
  for r in env["regions"]:
    _fields(r, spec["frame_envelope"]["region_fields"], path + ".regions")
    if (
      not isinstance(r["name"], str)
      or not r["name"]
      or r["name"] in names
      or r["kind"] not in spec["frame_envelope"]["kinds"]
      or type(r["offset"]) is not int
      or r["offset"] < end
      or type(r["size_bytes"]) is not int
      or r["size_bytes"] < 1
    ):
      raise PackageError("CU_FRAME_ENVELOPE_MISMATCH", path)
    names.add(r["name"])
    end = r["offset"] + r["size_bytes"]
  if end > env["reserved_bytes"]:
    raise PackageError("CU_FRAME_ENVELOPE_MISMATCH", path)


def frame_epochs(env: dict, views: list[dict]) -> list[dict]:
  """Resolve v3 views against disjoint compiled regions, without changing the layout."""
  inputs = []
  for view in views:
    start = view["offset"]
    end = start + view["byte_length"]
    for region in env["regions"]:
      if region["offset"] <= start and end <= region["offset"] + region["size_bytes"]:
        if region["kind"] == "input":
          inputs.append(view)
        break
    else:
      raise PackageError("CU_VIEW_RANGE", "$.setup_policy.views", "not inside one compiled region")

  # The first writable permission admits inbound MOVE, not ordinary stores.
  # A later writable window over those bytes denotes a separate scratch use.
  # Read-only aliases may share input, but none may straddle the conversion.
  epochs = []
  for view in inputs:
    begin = view["pc_begin"]
    if not view["writable"] or not begin:
      continue
    start = view["offset"]
    end = start + view["byte_length"]
    aliases = [
      other
      for other in inputs
      if other is not view and start < other["offset"] + other["byte_length"] and other["offset"] < end
    ]
    if not any(v["writable"] and v["pc_begin"] < begin for v in aliases):
      continue
    if any(
      v["pc_begin"] < begin < v["pc_end"] or (v["writable"] and v["pc_begin"] >= begin)
      for v in aliases
    ):
      raise PackageError("CU_FRAME_REUSE", "$.setup_policy.views", "ambiguous input/scratch lifetimes")
    epochs.append(view)
  return sorted(epochs, key=lambda v: (v["pc_begin"], v["offset"]))


def check_v4_frame_views(env: dict, views: list[dict]) -> V4FrameLifetime:
  """Verify v4 views cover compiled regions with zero unallocated padding gaps and legal reuse."""
  reserved = env["reserved_bytes"]
  regions = sorted(env["regions"], key=lambda r: int(r["offset"]))
  for idx, view in enumerate(views):
    off = view.get("offset")
    blen = view.get("byte_length")
    if type(off) is not int or type(blen) is not int or off < 0 or blen < 1 or off > reserved - blen:
      raise PackageError("CU_VIEW_RANGE", f"$.setup_policy.views[{idx}]", "view outside reserved Frame")
    end = off + blen
    cursor = off
    for region in regions:
      r_lo = int(region["offset"])
      r_hi = r_lo + int(region["size_bytes"])
      if r_hi <= cursor:
        continue
      if r_lo > cursor:
        break
      cursor = min(r_hi, end)
      if cursor == end:
        break
    if cursor != end:
      raise PackageError(
        "CU_VIEW_RANGE",
        f"$.setup_policy.views[{idx}]",
        f"view [{off},{end}) touches unallocated Frame padding at {cursor}",
      )
  return V4FrameLifetime(env, views, reserved)


def derive_cu_frame(role: ExecTileRoleBinding) -> dict:
  layout = role.tile_program.layout
  if layout is None:
    raise PackageError("CU_FRAME_ENVELOPE_MISMATCH", "$.frame_envelope", "no compiled Frame")
  try:
    desc = launch_descriptors(role)
  except ValueError as exc:
    raise PackageError("CU_MOVE_UNBOUND", "$.control_plane", str(exc)) from exc
  kinds = {
    (d["frame_offset"], d["bytes"]): ("input" if d["direction"] == "l2_to_frame" else "output")
    for d in desc
  }
  rows = [
    {
      "name": b.buffer_id,
      "kind": kinds.get((b.arena_offset, b.logical_bytes), "scratch"),
      "offset": b.arena_offset,
      "size_bytes": b.logical_bytes,
    }
    for b in sorted(layout.buffer_layouts, key=lambda b: (b.arena_offset, b.buffer_id))
  ]
  return {"reserved_bytes": layout.reserved_bytes, "regions": rows}


def cu_dma_bindings(task: ExecTileGroupTask) -> dict[str, tuple[str, int, str]]:
  """Full external views, keyed by actual L2 slot, before or after Context relocation."""
  global_map = {}
  for action in task.actions:
    if action.op in (ExecGroupActionOp.DMA_PREFETCH, ExecGroupActionOp.DMA_STORE):
      transfer = action.args[1]
      inbound = action.op == ExecGroupActionOp.DMA_PREFETCH
      glob, local = (transfer.src, transfer.dst) if inbound else (transfer.dst, transfer.src)
      if (
        glob.space != "global"
        or local.space != "l2"
        or not glob.base.startswith("global:")
        or local.base in global_map
        or any(glob.offsets)
        or any(local.offsets)
        or any(v != 1 for v in (*glob.strides, *local.strides))
      ):
        raise PackageError("CU_MOVE_UNBOUND", "$.control_plane", "unsupported external transfer")
      global_map[local.base] = (glob.base[7:], transfer.bytes, "r" if inbound else "w")
  return global_map


def check_cu_launch(entry: dict, task: Any) -> ExecTileRoleBinding:
  from .seal import check_vme_launch

  if not isinstance(task, ExecTileGroupTask) or len(task.role_bindings) != 1:
    raise PackageError("CU_FRAME_ENVELOPE_MISMATCH", "$.control_plane")
  role = next(iter(task.role_bindings.values()))
  env = derive_cu_frame(role)
  p = entry["setup_policy"]
  if canonical(env) != canonical(entry["frame_envelope"]) or env["reserved_bytes"] != p.get("frame_bytes"):
    raise PackageError("CU_FRAME_ENVELOPE_MISMATCH", "$.frame_envelope", "not the compiled Frame")
  if p.get("schema") == R5_SCHEMA:
    frame_epochs(env, p["views"])
  elif p.get("schema") == V4_SCHEMA:
    check_v4_frame_views(env, p["views"])
  scratch = [
    {"name": r["name"], "bytes": r["size_bytes"]} for r in env["regions"] if r["kind"] == "scratch"
  ]
  check_vme_launch(
    {**entry, "scratch": scratch}, task, code="CU_MOVE_UNBOUND"
  )  # validated direct views, not a VME policy
  desc = launch_descriptors(role)
  by_handle = {d["handle"]: d for d in desc}
  global_map = cu_dma_bindings(task)
  views = [*entry["ins"], *entry["outs"]]
  expected = []
  for v in views:
    if v["handle"] not in global_map:
      raise PackageError("CU_MOVE_UNBOUND", "$.setup_policy.bindings")
    name, size, access = global_map[v["handle"]]
    d = by_handle[v["handle"]]
    if d["bytes"] != size or access != v["permission"]:
      raise PackageError("CU_MOVE_UNBOUND", "$.setup_policy.bindings")
    expected.append({"name": name, "access": access, "byte_length": size})
  if canonical(expected) != canonical(p.get("bindings")):
    raise PackageError("CU_MOVE_UNBOUND", "$.setup_policy.bindings")
  if p.get("schema") in (R5_SCHEMA, V4_SCHEMA):
    if entry["kernel_version"] >= 1 << 64:
      raise PackageError("CU_PROGRAM_IDENTITY", "$.kernel_version", "does not fit the version carrier")
    for output in p["outputs"]:
      view = views[output["binding"]]
      if output["dtype"] != view["dtype"] or (
        output["byte_length"] == expected[output["binding"]]["byte_length"]
        and output["shape"] != view["shape"]
      ):
        raise PackageError("CU_OUTPUT_BINDING", "$.setup_policy.outputs", "not the compiled output")
  moves = set()
  for row in p["actions"]:
    if row["kind"] != "move":
      continue
    idx = row["binding"]
    d = by_handle[views[idx]["handle"]]
    moves.add(idx)
    if (
      row["direction"] != d["direction"]
      or row["frame_offset"] < d["frame_offset"]
      or row["frame_offset"] + row["byte_length"] > d["frame_offset"] + d["bytes"]
      or row["l2_offset"] < d["slot_offset"]
      or row["l2_offset"] + row["byte_length"] > d["slot_offset"] + d["bytes"]
      or (row["l2_offset"] | row["frame_offset"] | row["byte_length"]) & 1
    ):
      raise PackageError(
        "CU_MOVE_RANGE", "$.setup_policy.actions", "outside the matched compiled L2/Frame operand"
      )
  if moves != set(range(len(views))):
    raise PackageError("CU_MOVE_UNBOUND", "$.setup_policy.actions", "unrepresented view")
  return role


def _check_r5_measurements(entry: dict, freeze: dict, mem: dict, contexts: int) -> None:
  """Recompute the builder's bank claims from the validated layout and device, not its log."""
  if (
    freeze.get("kernel_id") != entry["kernel_id"]
    or type(freeze.get("kernel_version")) is not int
    or freeze["kernel_version"] != entry["kernel_version"]
  ):
    raise PackageError("CU_PROGRAM_IDENTITY", "$.slot_freeze")
  env = entry["frame_envelope"]
  hw = HardwareConfig()
  banks = hw.tile_l1_banks
  reserved = env["reserved_bytes"]
  worst = reserved * contexts
  user = mem["user_spm_per_bank"]
  system = mem["system_reserved_spm_per_bank"]
  expected = {
    "banks": banks,
    "bytes_per_bank": user + system,
    "user_bytes_per_bank": user,
    "system_reserved_bytes_per_bank": system,
    "context_count": contexts,
    "stripe_round_bytes": banks * hw.cache_line_bytes,
    "frame_live_bytes_per_context": max(r["offset"] + r["size_bytes"] for r in env["regions"]),
    "frame_reservation_bytes_per_context": reserved,
    "per_bank_bytes_striped": worst // banks,
    "worst_case_bytes_on_one_bank": worst,
    "user_bytes_left_per_bank": user - worst,
  }
  actual = freeze.get("bank_capacity")
  if not isinstance(actual, dict) or any(
    type(actual.get(key)) is not int or actual[key] != value for key, value in expected.items()
  ):
    raise PackageError("CU_FRAME_RESOURCE", "$.slot_freeze.bank_capacity")


def bind_progress(
  report: dict, *, policy: dict, link: dict, control: dict, kernel_version: int, frame: dict
) -> dict:
  """Bind a linked proof to the actual slot, not a relocatable digest of identical text."""
  schema = policy.get("schema")
  if schema == V4_SCHEMA:
    seal_sha = require_v4_interface()
    if (
      report.get("version") != V4_VERSION
      or report.get("interface_seal_sha256") != seal_sha
      or report.get("policy_sha256") != report_digest(policy)
    ):
      raise PackageError("CU_PROGRESS_MISMATCH", "$.cu_progress", "not a v4 policy replay")
    return {
      **report,
      "interface_seal_sha256": seal_sha,
      "linked_slot": link,
      "program_version": kernel_version,
      "frame_sha256": report_digest(frame),
      "control_plane": control,
    }
  if schema != R5_SCHEMA:
    return report
  selected = selection_node(policy) is not None
  if (
    report["version"] != (R5_SELECTION_VERSION if selected else R5_VERSION)
    or ("selection" in report) != selected
    or report["policy_sha256"] != report_digest(policy)
  ):
    raise PackageError("CU_PROGRESS_MISMATCH", "$.cu_progress", "not a v3 policy replay")
  return {
    **report,
    "interface_seal_sha256": require_r5_interface(),
    "linked_slot": link,
    "program_version": kernel_version,
    "frame_sha256": report_digest(frame),
    "control_plane": control,
  }


def _check_v4_plan_against_report(policy: dict, report: dict) -> None:
  """Cross-check recomputed V4 operand/source-lock/last_use plans across all v7 paths."""
  op_plan = v4_operand_plan(policy)
  lu_plan = last_use_plan(policy)
  locks = project_v4_source_locks(policy)
  if report.get("source_locks") != locks or op_plan["source_locks"] != locks:
    raise PackageError(
      "CU_PROGRESS_MISMATCH", "$.cu_progress", "source_locks plan disagrees with v7 report"
    )
  paths = report.get("paths")
  if not isinstance(paths, list) or not paths:
    raise PackageError("CU_PROGRESS_MISMATCH", "$.cu_progress", "v7 report missing paths")
  lu_proof = report.get("last_use_proof")
  if (
    not isinstance(lu_proof, dict)
    or lu_proof.get("mode") != lu_plan["mode"]
    or lu_proof.get("post_cutpoint_phase_reachable") is not False
  ):
    raise PackageError("CU_PROGRESS_MISMATCH", "$.cu_progress", "last_use_proof disagrees with plan")
  if lu_plan["enable"]:
    cuts = lu_proof.get("cutpoint_seq_by_path")
    if (
      lu_proof.get("final_phase") != lu_plan["final_phase"]
      or lu_proof.get("wait_events") != list(lu_plan["wait_events"])
      or not isinstance(cuts, list)
      or len(cuts) != len(paths)
      or any(type(c) is not int or c <= 0 for c in cuts)
    ):
      raise PackageError("CU_PROGRESS_MISMATCH", "$.cu_progress", "final_matrix_wait proof incomplete")
  chain_map = {row["chain"]: row for row in op_plan["chains"]}
  for path_rep in paths:
    if not isinstance(path_rep, dict):
      raise PackageError("CU_PROGRESS_MISMATCH", "$.cu_progress", "malformed v7 path report")
    if op_plan["has_preload"]:
      slices = path_rep.get("operand_slices")
      if not isinstance(slices, list) or not slices:
        raise PackageError(
          "CU_PROGRESS_MISMATCH", "$.cu_progress", "preload v7 path missing operand_slices"
        )
      for sl in slices:
        c_plan = chain_map.get(sl.get("chain"))
        if c_plan is None or c_plan["source"] != "preload":
          raise PackageError("CU_PROGRESS_MISMATCH", "$.cu_progress", "slice references non-preload chain")
        idx = sl.get("slice_index")
        want_grp = v4_operand_group(c_plan["first_group"], idx)
        k_total = int(policy["chains"][c_plan["chain"]]["k"])
        sk = int(c_plan["slice_k"])
        if (
          sl.get("logical_slot") != c_plan["logical_slot"]
          or sl.get("bank") != c_plan["bank"]
          or sl.get("operand_group") != want_grp
          or sl.get("k_begin") != idx * sk
          or sl.get("k_end") != min((idx + 1) * sk, k_total)
        ):
          raise PackageError(
            "CU_PROGRESS_MISMATCH", "$.cu_progress", "operand slice disagrees with first_group/slice plan"
          )
    elif "operand_slices" in path_rep:
      raise PackageError(
        "CU_PROGRESS_MISMATCH", "$.cu_progress", "unexpected operand_slices on VRF-only path"
      )
  if not op_plan["has_preload"] and "operand_slices" in report:
    raise PackageError("CU_PROGRESS_MISMATCH", "$.cu_progress", "unexpected top-level operand_slices")


def certify(package: dict, target: dict, payload: bytes | memoryview, freeze: dict | None) -> None:
  entry = cu_kernel(package)
  assert entry is not None
  fp = target_fingerprint(target)
  if canonical(fp) != canonical(package["target_fingerprint"]):
    raise PackageError("CU_TARGET", "$.target_fingerprint")
  p = entry["setup_policy"]
  link = entry["linked_slot"]
  layout = package["image"]["link_layout"]
  slots = slot_program_id_map()
  idx = tuple(slots).index(link["slot"])
  n = len(slots)
  mem = target["memory"]
  # Origins are read from the measured and G1-pinned baseline, not from the supplied index.
  baseline = json.loads((H / "verification/kernel_bootstrap/kernel_measurement.json").read_bytes())
  origin = next(s for s in baseline["candidate_layouts"] if s["name"] == "A")
  geometry = {k: mem[k] for k in ("itcm_bytes", "dtcm_bytes")}
  geometry.update(
    program_slots=n,
    itcm_origin=origin["text_base"],
    dtcm_origin=origin["data_base"],
    text_bytes_per_slot=mem["itcm_bytes"] // n,
    data_bytes_per_slot=mem["dtcm_bytes"] // n,
  )
  if (
    not isinstance(freeze, dict)
    or not isinstance(freeze.get("slot_geometry"), dict)
    or any(
      type(freeze["slot_geometry"].get(k)) is not int or freeze["slot_geometry"][k] != v
      for k, v in geometry.items()
    )
    or layout["text_base"] != geometry["itcm_origin"] + idx * geometry["text_bytes_per_slot"]
    or layout["data_base"] != geometry["dtcm_origin"] + idx * geometry["data_bytes_per_slot"]
    or layout["text_bytes"] > geometry["text_bytes_per_slot"]
    or layout["data_bytes"] != 0
  ):
    raise PackageError("CU_SLOT_LAYOUT", "$.linked_slot")
  if p.get("schema") == V4_SCHEMA:
    if target.get("name") not in V4_TARGETS:
      raise PackageError("CU_TARGET", "$.target_fingerprint.target_name", "v4 requires cu_c2_n1..4")
    check_v4_frame_views(entry["frame_envelope"], p["views"])
    _check_r5_measurements(entry, freeze, mem, fp["context_count"])
  elif p.get("schema") == R5_SCHEMA:
    _check_r5_measurements(entry, freeze, mem, fp["context_count"])
  if entry["frame_envelope"]["reserved_bytes"] * fp["context_count"] > mem["user_spm_per_bank"]:
    raise PackageError("CU_FRAME_RESOURCE", "$.frame_envelope", "does not fit the target per-bank bound")
  report = audit_cu_progress(
    bytes(payload),
    entry_offset=package["image"]["entry"] - layout["text_base"],
    policy=p,
    frame_envelope=entry["frame_envelope"],
    target=target,
  )
  if p.get("schema") == V4_SCHEMA:
    _check_v4_plan_against_report(p, report)
  report = bind_progress(
    report,
    policy=p,
    link=link,
    control=package["control_plane"],
    kernel_version=entry["kernel_version"],
    frame=entry["frame_envelope"],
  )
  pin = {"version": report["version"], "sha256": report_digest(report)}
  if canonical(entry["cu_progress"]) != canonical(pin):
    raise PackageError("CU_PROGRESS_MISMATCH", "$.cu_progress", "not the linked ELF proof")
  rm = package["resource_manifest"]
  actual_scratch = sum(
    r["size_bytes"] for r in entry["frame_envelope"]["regions"] if r["kind"] == "scratch"
  )
  if (
    rm["stack_bytes"] != report["stack_bytes"]
    or rm["scratch_bytes"] != actual_scratch - report["stack_bytes"]
    or rm["bound_source"] != "static_analysis"
  ):
    raise PackageError("CU_FRAME_RESOURCE", "$.resource_manifest")
