"""Read-only W7 functional prerequisites, not a performance or D-service verdict.

The launch and close witnesses authenticated by the caller each own an exact id -> row map.
The former pins the four batch identifiers, setup_sha256 and the runs (path -> nonce) below;
the latter repeats those fields and pins *every* member, relative to functional/<id>.
Setup is the canonical digest of the member map excluding run/. Build, packages and the
package-root-only scenario copy are inputs, not captures. Only trusted code chooses a reader.
"""

from __future__ import annotations

import ctypes
import hashlib
import os
from pathlib import Path
from typing import Any

import yaml

from hardware.coral_nexus.verification import cu_gates
from hardware.coral_nexus.verification.checkers import cu_regrade as replay
from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError, fail, read_pair
from hardware.coral_nexus.verification.checkers.cu_gate_files_v2 import (
  digest,
  fields,
  hex_id,
  json_object,
  resolve,
  sha,
)
from hardware.coral_nexus.verification.checkers.cu_multi_check import check_multi
from hardware.coral_nexus.verification.checkers.cu_quota_check import check_quota
from hardware.coral_nexus.verification.checkers.rvv_at06_check import grade_fused_rvv, grade_pure_rvv
from pipeline_validator.config import HardwareConfig, SimConfig
from pipeline_validator.cosim import abi
from pipeline_validator.cosim.cu_capture import capture_inputs
from pipeline_validator.cosim.cu_exec_abi import CuExecError, verify_exec_receipt
from pipeline_validator.cosim.cu_execution import compile_cu
from pipeline_validator.cosim.cu_tasks import binding_inputs, check_task_events
from pipeline_validator.cosim.native_vme_dual import check_overlap, check_retirements
from pipeline_validator.cosim.program_prepare import load_program_release
from pipeline_validator.cosim.run import (
  REPO_ROOT,
  CosimInputError,
  trusted_setup_for,
  trusted_vme_setup_for,
)
from pipeline_validator.package import PackageError, load_text, package_hash, seal, verify_image
from pipeline_validator.package.binding_ir import canonical
from pipeline_validator.package.cu_progress import report_digest
from pipeline_validator.package.slot_freeze import freeze_digest

_H = Path(__file__).resolve().parents[2]
_MATRIX = _H / "verification/matrix/cu_functional.yaml"
_MATRIX_SHA = "e86ed46cf2321ffa9aae366ea4785b36189a6ad690d3097b1c732e59999dd2c5"
_POLICY = "ctx0/2-missing_policy/abi"
_ROTATION = ("base", "hold", "skew", "skew_hold")
_PURE = (
  "pure_single_stream",
  "pure_dual_stream",
  "pure_dual_mixed_tail",
  "pure_ctrl_add",
  "pure_ctrl_add_tail",
  "pure_ctrl_packing",
  "pure_ctrl_packing_tail",
  "pure_ctrl_pow_tail",
)
_FUSED = ("fused_single", "fused_dual", "fused_drain_base", "fused_drain_hold")
_NEGATIVE = {
  "pair": {"n2_task": "CU_RANGE", "n2_phase": "CU_RANGE"},
  "dual_chain": {
    "peer_phase": "CU_RANGE",
    "future_submit": "CU_WAIT_BEFORE_PRODUCER",
    "future_end": "CU_WAIT_BEFORE_PRODUCER",
    "nested_phase": "CU_PHASE_ORDER",
  },
}
_ORDER = ("PASS", "INCOMPLETE", "FAIL", "input_error")


def _pairs(controls: tuple[str, ...] | list[str]) -> list[str]:
  return [f"{name}/{mode}" for name in controls for mode in ("normal", "passive")]


def _directed_runs(row: dict) -> list[str]:
  if row["kind"] == "legacy_run":
    return ["native"]
  doc = replay._read_scenario(REPO_ROOT / row["scenario"])
  if row["gate"] == "terminal":
    return _pairs([f"{doc['inject']['mode']}/{doc['case']}"])
  controls = [f"{mode}/base" for mode in doc["modes"]]
  for i, item in enumerate(doc.get("inject", [])):
    kind = item["kind"]
    if kind == "missing_policy":
      continue  # No DUT window: an unattached ABI handle is refused before the first drive.
    suffixes = {
      "overlap": ("-read", "-consume" if row["id"] == "pipeline3" else "-write"),
      "out_of_range": ("-frame_offset", "-l2_offset", "-length"),
    }.get(kind, ("",))
    controls.extend(f"{item['mode']}/{i}-{kind}{suffix}" for suffix in suffixes)
  if row["gate"] in ("N3", "N4"):
    controls.extend(("dual/hold", "dual/reversed"))
  if row["gate"] == "N3":
    controls.extend(("dual/cancel0", "dual/cancel1"))
  return _pairs(controls) + ([_POLICY] if row["id"] == "affine" else [])


def requirements() -> dict:
  """Registration floor. No caller-selected gate, configuration, AT mapping or control subset."""
  if sha(_MATRIX) != _MATRIX_SHA:
    raise CaptureError("input_error", "unreviewed v1 functional matrix")
  directed = yaml.safe_load(_MATRIX.read_bytes())["rows"]
  directed.append(
    {
      "id": "asymmetric",
      "gate": "N3",
      "target": "cu_c2_n3",
      "kind": "cu_run",
      "scenario": "hardware/coral_nexus/verification/scenarios/cu_asymmetric_onetile.yaml",
      "at": ["AT-02", "AT-07"],
    }
  )
  rows = {}
  for row in directed:
    name = row["id"]
    if name in _NEGATIVE:
      row["at"].append("AT-02a")
      row["predispatch"] = dict(_NEGATIVE[name])
    rows[name] = row | {"scenario_sha256": sha(REPO_ROOT / row["scenario"]), "runs": _directed_runs(row)}
  for name, at, n, runs in (
    ("quota", "AT-02a", 3, ["normal", "passive"]),
    ("quota_r5", "AT-02a", 3, ["normal", "passive"]),
    ("am_rotation", "AT-02b", 2, _pairs(_ROTATION)),
    ("rvv_pure", "AT-06", 2, _pairs(_PURE)),
    ("rvv_fused", "AT-06", 2, _pairs(_FUSED)),
  ):
    rows[name] = {"id": name, "kind": name, "target": f"cu_c2_n{n}", "at": [at], "runs": runs}
  at_rows: dict[str, list[str]] = {}
  for name, row in rows.items():
    for at in row["at"]:
      at_rows.setdefault(at, []).append(name)
  return {"schema": "cn_cu_functional/v2", "rows": rows, "at": at_rows}


def _roster(value: object, expected: set[str], label: str) -> dict:
  if not isinstance(value, dict) or value.keys() - expected:
    raise CaptureError("input_error", f"unknown {label}")
  if missing := expected - value.keys():
    raise CaptureError("INCOMPLETE", f"missing {label}: {sorted(missing)}")
  return value


def _enroll(spec: dict, row: object, identity: dict, used: set[str]) -> dict:
  obj = fields(row, {*identity, "setup_sha256", "runs"}, "functional enrollment")
  if any(obj[key] != val for key, val in identity.items()):
    raise CaptureError("input_error", "functional batch, subject, registration or launch mismatch")
  hex_id(obj["setup_sha256"], "functional setup")
  runs = _roster(obj["runs"], set(spec["runs"]), "functional run")
  for key in spec["runs"]:
    nonce = hex_id(runs[key], "functional nonce", 32)
    if nonce in used:
      raise CaptureError("input_error", f"{key}: reused functional session nonce")
    used.add(nonce)
  return obj


def _members(root: Path, spec: dict, enrolled: dict, submitted: object, seen: set[tuple[int, int]]) -> Path:
  row = fields(submitted, {*enrolled, "members"}, "functional submission")
  _roster(row["runs"], set(spec["runs"]), "submitted run")
  if any(row[key] != val for key, val in enrolled.items()):
    raise CaptureError("input_error", "submission differs from signed functional enrollment")
  members = row["members"]
  if not isinstance(members, dict):
    raise CaptureError("input_error", "invalid member map")
  if not members:
    raise CaptureError("INCOMPLETE", "missing functional members")
  rel = f"functional/{spec['id']}"
  base = root / rel
  pins = {}
  for name, value in members.items():
    if not isinstance(name, str) or name.split("/")[0] not in ("run", "packages", "build", "scenario.yaml"):
      raise CaptureError("input_error", "unexpected functional member")
    path = resolve(root, f"{rel}/{name}")
    if sha(path) != hex_id(value, "member pin"):
      raise CaptureError("input_error", f"changed functional member: {name}")
    if not name.startswith("run/"):
      pins[name] = value
      continue
    if name.endswith(("/normal/manifest.json", "/passive/manifest.json")):
      session = name.removeprefix("run/").removesuffix("/manifest.json")
      if session not in enrolled["runs"]:
        raise CaptureError("input_error", f"unenrolled functional session: {name}")
    st = path.stat()
    key = (st.st_dev, st.st_ino)
    if key in seen:
      raise CaptureError("input_error", f"aliased functional raw member: {name}")
    seen.add(key)

  # Walk independently: a valid hash of a selected subset must not let a reader open unpinned data.
  def unreadable(exc: OSError) -> None:
    raise exc

  for directory, dirs, files in os.walk(base, onerror=unreadable):
    here = Path(directory)
    if any((here / d).is_symlink() for d in dirs):
      raise CaptureError("input_error", "symlinked functional directory")
    for file in files:
      name = (here / file).relative_to(base).as_posix()
      if name not in members:
        raise CaptureError("INCOMPLETE", f"no signed member pin: {name}")
  if digest(pins) != enrolled["setup_sha256"]:
    raise CaptureError("input_error", "functional setup changed since enrollment")
  for key, nonce in enrolled["runs"].items():
    if key == "native":  # A has no UUID field. External launch/close own the entire case directory.
      continue
    if key == _POLICY:
      _predrive(base, nonce, enrolled["setup_sha256"])
      continue
    manifest = json_object(base / "run" / key / "manifest.json")
    if manifest.get("nonce") != nonce or manifest.get("mode") != Path(key).name:
      raise CaptureError("input_error", f"{key}: manifest not bound to enrolled session and mode")
  return base


def _predrive(base: Path, nonce: str, setup: str) -> None:
  """v1 has just a report for this refusal. Require the witness's actual ABI status buffers."""
  path = base / "run" / f"{_POLICY}.json"
  event = fields(json_object(path), {"nonce", "setup_sha256", "calls"}, "unattached ABI transcript")
  if event["nonce"] != nonce or event["setup_sha256"] != setup:
    raise CaptureError("input_error", "wrong missing-policy session")
  calls = event["calls"]
  if not isinstance(calls, list) or len(calls) != 4:
    raise CaptureError("INCOMPLETE", "missing bind/status/drive/status observations")
  before = calls[1]
  if not isinstance(before, list) or len(before) != 2:
    raise CaptureError("INCOMPLETE", "missing initial ABI status")
  raw = bytes.fromhex(hex_id(before[1], "CnStatus", 2 * ctypes.sizeof(abi.CnStatus)))
  baseline = abi.CnStatus(abi_version=abi.CN_ABI_VERSION, setup_total=2)
  expected = [
    ["bp_cu_exec_bind_v1", abi.CN_OK],
    ["bp_status", before[1]],
    ["bp_cu_exec_drive_v1", [], abi.CN_ERR_STATE],
    ["bp_status", before[1]],
  ]
  if canonical(calls) != canonical(expected) or raw != bytes(baseline):
    fail("unattached policy was not cleanly refused before drive")


def _native_owners(case: str, report: dict, oracle: Any) -> dict[tuple[int, int], tuple[dict, Any]]:
  """The v1 reader has already resolved C047. Neither macs nor an optional expectation is evidence."""
  if case == "matmul_kblock_tail":
    snapshots = [report["observed_flags"]]
    roles = {0: oracle[case]}
  else:
    snapshots = report["vme_results"]
    roles = {role.context: role for role in oracle.roles}
  return {(s["ctx_slot"], s["ctx_generation"]): (s, roles[s["ctx_slot"]]) for s in snapshots}


def _legacy(base: Path, spec: dict, library: Path, oracle: Any) -> None:
  run = base / "run"
  manifest = json_object(run / "manifest.json")
  case = "matmul_kblock_tail" if spec["id"] == "legacy_tail" else "matmul_kblock"
  if manifest.get("case") != case or manifest.get("mode", case) != spec["sealed_case"]:
    raise CaptureError("input_error", "wrong legacy case or scheduled Context")
  folder = base / "packages" / case
  config = _H / "configs/cs1_c2.yaml"
  meta = json_object(library.parent / "build_meta.json")
  if (
    meta.get("vme_native") is not True
    or meta.get("bazel_target") != "//sim/cabi:libcn_cosim_vme_c2.so"
    or meta.get("constraints_sha256")
    != yaml.safe_load(config.read_bytes())["fingerprints"]["constraints_sha256"]
    or manifest.get("library_sha256") != meta["library_sha256"]
  ):
    raise CaptureError("input_error", "wrong native C2 build")
  release = load_program_release(folder / "release.yaml", folder, config_path=config)
  image = release.packages["A"]
  setup = trusted_vme_setup_for(image)
  pins = {
    "slot": "A",
    "package_hash": image.package_hash,
    "policy_sha256": setup.policy_sha256,
    "release_sha256": sha(folder / "release.yaml"),
    "image_sha256": image.view["image"]["bytes_sha256"],
  }
  if any(manifest.get(k) != v for k, v in pins.items()):
    raise CaptureError("input_error", "legacy seal differs from independently loaded image")
  # v1 checks the observed terminal snapshots against C047. Also require their raw owner-local
  # retirement deltas, executable bytes, sequence and overlap, not a digest of an arbitrary stream.
  owners = _native_owners(case, json_object(run / "report.json"), oracle)
  records = replay._read_retirements(run / "retirements.jsonl")
  stats, errors = check_retirements(records, owners, image.text, setup.text_base)
  _, overlap_errors = check_overlap(stats, [k[0] for k in owners])
  if errors or overlap_errors or set(stats) != {k[0] for k in owners}:
    fail("missing, serialized or wrong-owner native retirements")
  seq = dict.fromkeys(owners, 0)
  flags = dict.fromkeys(owners, 0)
  previous = (0, -1)
  for _, record in records:
    key = record.field("ctx_slot"), record.field("ctx_generation")
    if (record.edge_ordinal, record.lane) <= previous:
      fail("unordered or duplicated native retirement")
    previous = record.edge_ordinal, record.lane
    if record.field("op_seq") != seq[key] or record.field("replace_fflags"):
      fail("legacy retirement order or flag replacement")
    seq[key] += 1
    if record.field("flags_valid"):
      flags[key] |= record.field("fflags")
  for key, (snap, role) in owners.items():
    ctx = key[0]
    observed = {
      k: snap[k] for k in ("program_id", "version", "program_epoch", "slot_address", "package_hash")
    }
    if canonical(observed) != canonical(
      {
        "program_id": setup.program_id,
        "version": setup.version,
        "program_epoch": setup.program_epoch,
        "slot_address": setup.slot_address,
        "package_hash": image.package_hash,
      }
    ):
      fail("legacy flags attached to a different program, slot or generation")
    if (
      flags[key] != (role.vme_flags_delta | role.rvv_flags_delta) or stats[ctx]["vtfmm"] != role.vtfmm_steps
    ):
      fail("legacy flags or VTFMM count differs from C047")


def _directed(base: Path, spec: dict, library: Path) -> dict:
  scenario = base / "scenario.yaml"
  # Recipe and all its controls are immutable. The repository-relative package root is the sole
  # relocation allowed by the directed v1 schedule and W6 plan parsers.
  if not base.is_absolute() or not base.is_relative_to(REPO_ROOT):
    raise CaptureError("input_error", "directed replay requires a repository-relative package tree")
  source = replay._read_scenario(REPO_ROOT / spec["scenario"])
  where = source["inject"] if spec["gate"] == "terminal" else source
  where["package_root"] = (base / "packages").relative_to(REPO_ROOT).as_posix()
  if not replay.same_json(source, replay._read_scenario(scenario)):
    raise CaptureError("input_error", "wrong directed recipe, target or controls")
  row = {
    "id": spec["id"],
    "configuration": spec["gate"],
    "kind": spec["kind"],
    "run": {"path": "run", "sha256": sha(base / "run/run_end.json")},
    "scenario": {"path": scenario.name, "sha256": sha(scenario)},
  }
  contracts = cu_gates._contracts()
  if spec["kind"] == "legacy_run":
    oracle_cache: dict[Any, Any] = {}
    result = cu_gates._eval_legacy_row(spec["id"], "A", row, base, contracts, [], oracle_cache)
  else:
    row["library"] = {"path": "build/libcn_cosim.so", "sha256": sha(library)}
    result = cu_gates._eval_cu_row(spec["id"], spec["gate"], row, base, contracts, [])
  if result["verdict"] != "PASS":
    raise CaptureError(result["verdict"], "; ".join(result["reasons"]))
  if spec["kind"] == "legacy_run":
    oracle_path = (REPO_ROOT / source["oracle_scenario"]).resolve()
    family = "single" if spec["id"] == "legacy_tail" else "dual"
    _legacy(base, spec, library, oracle_cache[family, oracle_path, sha(oracle_path)])
  else:
    facts = result["facts"]
    if facts["target"] != spec["target"] or result["grade"] != "E2":
      raise CaptureError("input_error", "wrong physical target or ungraded directed case")
    controls = {*facts["baseline_cases"], *facts["perturbed_cases"]}
    if controls != {key.rsplit("/", 1)[0] for key in spec["runs"]}:
      raise CaptureError("input_error", "directed controls differ from enrollment")
    witness = {"pipeline3": "pipeline", "dual_chain": "dual_chain"}.get(spec["id"])
    if witness and facts["witnesses"]["ctx0/base"]["witness"] != witness:
      fail("N3 plan did not show its required physical witness")
  if spec["id"] in _NEGATIVE:
    result["predispatch"] = _predispatch(base / "packages" / source["case"], spec)
  return result


def _change_program(pkg: dict, image: bytes, freeze: dict, audit: dict, defect: str) -> bytes:
  """Keep both WAIT producers in the actual linked program and renew every affected seal."""
  (kernel,) = pkg["binding_manifest"]["kernels"]
  policy = kernel["setup_policy"]
  actions = policy["actions"]
  phase = next(i for i, a in enumerate(actions) if a["kind"] == "phase")
  if defect in ("n2_task", "n2_phase"):
    actions[phase]["instances"] = 2
    if defect == "n2_task":
      policy["task_pairs"] = 2
    return image
  first, second = (i for i, a in enumerate(actions) if a["kind"] == "chain")
  if defect == "peer_phase":
    policy["events"][actions[first]["event"]]["after"] = [{"ctx_slot": 1, "event": actions[phase]["event"]}]
    return image
  sites = {(s["csr"], s["operand"]): s["pc"] for s in audit["helper_sites"]}
  original = bytes(verify_image(pkg, image))
  code = bytearray(original)
  submit = "nexus.cu.action.submit"
  if defect == "nested_phase":
    dst, src = sites[submit, second], sites[submit, phase]
    code[dst : dst + 4] = code[src : src + 4]
  else:
    chain = first if defect == "future_submit" else second
    dst = sites[submit, first] if chain == first else sites["nexus.cu.chain.end", 1]
    src = sites["nexus.event.wait", actions[chain]["event"]]
    if not sites["nexus.event.wait", actions[phase]["event"]] < dst < src:
      fail("missing legal producer-before-WAIT control")
    code[dst : dst + 4], code[src : src + 4] = code[src : src + 4], code[dst : dst + 4]
  if original == code or len(original) != len(code):
    fail("ineffective deadlock control")
  mutated = image.replace(original, code, 1)
  pin = hashlib.sha256(mutated).hexdigest()
  link = kernel["linked_slot"]
  pkg["image"]["bytes_sha256"] = link["image_sha256"] = pin
  next(row for row in freeze["slots"] if row["name"] == link["slot"])["image_sha256"] = pin
  freeze["packages"][link["slot"]]["image_sha256"] = pin
  link["freeze_sha256"] = freeze_digest(freeze)
  return mutated


def _predispatch(folder: Path, spec: dict) -> dict:
  config = _H / f"configs/{spec['target']}.yaml"
  release = load_program_release(folder / "release.yaml", folder, config_path=config)
  outcomes = {}
  for slot, verified in release.packages.items():
    side = folder / slot
    audit = json_object(side / "cu_progress.json")
    if report_digest(audit) != verified.view["binding_manifest"]["kernels"][0]["cu_progress"]["sha256"]:
      raise CaptureError("input_error", "deadlock sites differ from sealed linked program")
    original = (side / "image.elf").read_bytes()
    compiled = (side / "compiled_program.json").read_text(encoding="utf-8")
    for defect, code in _NEGATIVE[spec["id"]].items():
      pkg = verified.to_dict()
      freeze = json_object(folder / "slot_freeze.json")
      image = _change_program(pkg, original, freeze, audit, defect)
      pkg["package_hash"] = package_hash(pkg)
      freeze["packages"][slot]["package_hash"] = pkg["package_hash"]
      args: dict[str, Any] = {
        "compiled_text": compiled,
        "image_bytes": image,
        "target": yaml.safe_load(config.read_bytes()),
        "hw": HardwareConfig(),
        "sim": SimConfig(fidelity="runtime"),
        "actual_bindings": release.bindings,
        "slot_freeze": freeze,
      }
      for stage in ("seal", "loader"):
        try:
          if stage == "seal":
            seal(pkg, **args)
          else:
            load_text(canonical(pkg).decode(), **args)
        except PackageError as exc:
          site = {"n2_task": "task_pairs", "n2_phase": ".instances", "peer_phase": "events.after"}
          if exc.code != code or site.get(defect, "") not in str(exc):
            fail(f"{slot}/{defect}: wrong {stage} refusal: {exc}")
        else:
          fail(f"{slot}/{defect}: {stage} accepted illegal quota or self-wait")
      outcomes[f"{slot}/{defect}"] = code
  return outcomes


def _pair(dest: Path, n: int, identity: dict, cases: dict) -> tuple[list[dict], dict, dict]:
  normal, passive = dest / "normal", dest / "passive"
  rows, window = read_pair(normal, passive, instances=n)
  for path in (normal, passive):
    manifest = json_object(path / "manifest.json")
    expected = identity | {
      "mode": path.name,
      "nonce": manifest["nonce"],
      "admissions": window["admissions"],
    }
    if not replay.same_json(manifest, expected):
      raise CaptureError("input_error", "raw owner, schedule or program mismatch")
  if sha(normal / "services.json") != sha(passive / "services.json"):
    fail("observation changed the service transcript")
  services = json_object(passive / "services.json")
  if services["faults"]:
    fail("fault in successful functional run")
  replay.grade_results(dest, window, cases, multi=True)
  owners = {(a["owner"]["ctx_slot"], a["owner"]["ctx_generation"]): a for a in window["admissions"]}
  check_task_events(services["events" if n == 3 else "task_events"], owners)
  return rows, window, services


def _quota(base: Path, library: Path, r5: bool) -> dict:
  from hardware.coral_nexus.verification.checkers import test_cu_quota as quota

  folder = base / "packages" / ("cu_dual_full_v3" if r5 else "cu_dual_chain")
  pin = sha(library.parent / "build_meta.json") if r5 else None
  program, cases, _, identity = quota._schedule(folder, library, pin)
  dest = base / "run"
  rows, window, services = _pair(dest, 3, identity, cases)
  if services["residual"] or services["observer_errors"]:
    fail("quota service did not close")
  private = services["private_l2"]
  bindings = {
    (a["owner"]["ctx_slot"], a["owner"]["ctx_generation"], b["binding_id"], b["binding_generation"])
    for a in window["admissions"]
    for b in a["bindings"]
  }
  if (
    {(b["ctx_slot"], b["ctx_generation"], b["binding_id"], b["generation"]) for b in private} != bindings
    or len({b["backing_id"] for b in private if b["backing_id"] and b["allocation_id"]}) != len(private)
    or len(bindings) != len(private)
    or len(bindings) != len(program.bindings)
  ):
    fail("quota Task bindings missing or aliased")
  return check_quota(rows, window, services, program, dest / "passive")


def _rotation(base: Path, library: Path) -> dict:
  from hardware.coral_nexus.verification.checkers import test_cu_am_rotation as am

  folder = base / "packages/cu_pipeline3"
  program, cases, inputs, kernel, progress = am._schedule(folder, library)
  reports: dict[str, dict] = {}
  held = set()
  summary = {}
  for name in _ROTATION:
    skew = name.startswith("skew")
    ref = "skew" if skew else "base"
    inject = replay.quad_hold(reports[ref]) if name.endswith("hold") else {}
    scenario = {
      "case": "at02b",
      "name": name,
      "instances": 2,
      "pins": [0, 1],
      "inject": inject,
      "a2_defer_cycles": am._DEFER if skew else 0,
      "schedule_sha256": program.program.source_hash,
      "oracle_source": sha(_H / "verification/oracle/cu_scenarios.py"),
    }
    identity = capture_inputs(library, am.CONFIG, folder, 0, inputs, scenario, am.ORACLE)
    dest = base / "run" / name
    rows, window, services = _pair(dest, 2, identity, cases)
    if services["unclosed"] or services["residual_pending"]:
      fail("AM rotation services did not close")
    replay.check_admissions(program, am.PINS, window, services, multi=True)
    replay.check_delay_services(inject, services)
    result = check_multi(
      rows,
      window,
      instances=2,
      kernels=dict.fromkeys(am.PINS, kernel),
      programs=dict.fromkeys(am.PINS, program),
      cases=cases,
      progress=dict.fromkeys(am.PINS, progress),
      external=services["requests"],
      retirements=dest / "passive/retirements.jsonl",
      injection=inject or None,
      am_rotation=True,
    )
    del rows
    report = {"witnesses": result}
    if skew and not all(
      a >= b + am._DEFER
      for a, b in zip(am._a2_latencies(report), am._a2_latencies(reports["base"]), strict=True)
    ):
      fail("missing skew of the final A2 requests")
    if inject:
      if am._delivered(report, inject) <= am._delivered(reports[ref], inject):
        fail("held drain did not delay delivery")
      held.add(result["am_rotation"]["hold"]["instance"])
    else:
      reports[name] = report
    summary[name] = {
      str(t["pipeline"]["instance"]): t["pipeline"]["|M∩D|"] for t in result["tasks"].values()
    }
    if set(summary[name]) != {"0", "1"} or not all(summary[name].values()):
      fail("missing same-instance M/D overlap")
  if held != {0, 1}:
    fail("both physical drain paths must be held independently")
  return summary


def _rvv_identity(dest: Path, identity: dict) -> None:
  # Python dict equality in the historical grader equates True with 1 and 1 with 1.0.
  for mode in ("normal", "passive"):
    manifest = json_object(dest / mode / "manifest.json")
    for key in ("mode", "admissions", "nonce"):
      del manifest[key]
    if not replay.same_json(manifest, identity):
      raise CaptureError("input_error", "wrong AT-06 campaign, controls, inputs or slot identity")


def _pure(base: Path, library: Path) -> dict:
  from hardware.coral_nexus.verification.checkers import test_rvv_at06 as rvv

  oracle = rvv._load_pure_oracle_cases()
  cases_by_name = {
    "pure_single_stream": {0: oracle["stream_c0"]},
    "pure_dual_stream": {0: oracle["stream_c0"], 1: oracle["stream_c1"]},
    "pure_dual_mixed_tail": {0: oracle["stream_c0"], 1: oracle["packing_tail_b"]},
    **{f"pure_ctrl_{k}": {0: v} for k, v in oracle["controls"].items()},
  }
  result = {}
  for name in _PURE:
    cases = cases_by_name[name]
    packages = {c: (base / "packages" / case.package_dir, case.launch_slot) for c, case in cases.items()}
    programs, freezes = {}, {}
    for ctx, (folder, slot) in packages.items():
      release = load_program_release(folder / "release.yaml", folder, config_path=rvv.CS1_CONFIG)
      image = release.packages[slot]
      programs[ctx] = (int(trusted_setup_for(image).text_base), bytes(image.text))
      freezes[ctx] = json_object(folder / "slot_freeze.json")
    dual = len(cases) == 2
    service = not name.startswith("pure_ctrl_")
    identity = rvv._pure_identity(
      library,
      packages,
      cases,
      {
        "case": "at06_pure",
        "name": name,
        "contexts": sorted(cases),
        "require_dual_falu": service,
        "require_distinct_dual": dual,
        "oracle_source": sha(rvv.ORACLE_DIR / "rvv_kernel_scenarios.py"),
      },
    )
    dest = base / "run" / name
    _rvv_identity(dest, identity)
    report = grade_pure_rvv(
      dest / "normal",
      dest / "passive",
      expected_cases=cases,
      programs=programs,
      expected_identity=identity,
      slot_freezes=freezes,
      require_dual_falu=service,
      require_distinct_dual=dual,
    )
    result[name] = report["output_effective_elements"]
  return result


def _fused(base: Path, library: Path) -> dict:
  from hardware.coral_nexus.verification.checkers import test_rvv_at06 as rvv

  target = yaml.safe_load(rvv.N2_CONFIG.read_bytes())
  full, short = base / "packages/cu_rvv_overlap", base / "packages/cu_rvv_overlap_short"
  oracle = rvv._fused_oracle_cases()
  result = {}
  baseline: dict = {}
  for name in _FUSED:
    dest = base / "run" / name
    pins = (0,) if name == "fused_single" else (0, 1)
    drain = name.startswith("fused_drain_")
    if drain:
      prog, programs, kernels, progress = rvv._compose_fused_dual(full, short, target)
    else:
      prog = compile_cu(full, "A", rvv.N2_CONFIG, target, 0, pins=pins)
      programs = dict.fromkeys(pins, prog)
      kernels = dict.fromkeys(pins, prog.image.to_dict()["binding_manifest"]["kernels"][0])
      progress = dict.fromkeys(pins, json_object(full / "A/cu_progress.json"))
    if any(report_digest(progress[c]) != kernels[c]["cu_progress"]["sha256"] for c in pins):
      raise CaptureError("input_error", "fused progress proof changed after sealing")
    cases = {ctx: oracle["c1_short" if drain and ctx else f"c{ctx}_full"] for ctx in pins}
    k_rows = {ctx: (16 if drain and ctx else 32, 32) for ctx in pins}
    inputs = {}
    for ctx in pins:
      inputs.update(binding_inputs(prog, {ctx: cases[ctx]}, kernels[ctx]))
    inject = {}
    if name == "fused_drain_hold":
      operand = baseline["per_context"]["1"]["first_c0_vtmv_op_seq"]
      if operand == baseline["per_context"]["0"]["first_c0_vtmv_op_seq"]:
        fail("indistinguishable drain operands")
      inject = {"kind": "hold_drain", "ctx": 1, "action": 3, "operand": operand, "hold": 64}
    scenario = {
      "case": "at06_fused",
      "name": name,
      "instances": 2,
      "pins": list(pins),
      "k_rows": {str(c): list(k) for c, k in k_rows.items()},
      "inject": inject,
      "drain_skew_defer": rvv._DRAIN_SKEW_DEFER if drain else 0,
      "schedule_sha256": prog.program.source_hash,
      "oracle_source": sha(rvv.ORACLE_DIR / "cu_scenarios.py"),
      "short_release_sha256": sha(short / "release.yaml") if drain else None,
    }
    identity = capture_inputs(library, rvv.N2_CONFIG, full, 0, inputs, scenario, rvv.CU_ORACLE)
    _rvv_identity(dest, identity)
    report = grade_fused_rvv(
      dest / "normal",
      dest / "passive",
      expected_cases=cases,
      programs=programs,
      kernels=kernels,
      progress=progress,
      expected_identity=identity,
      k_rows_by_ctx=k_rows,
      injection=inject or None,
      base_report=baseline if inject else None,
    )
    if name == "fused_drain_base":
      baseline = report
    result[name] = {c: p["overlap_count"] for c, p in report["per_context"].items()}
  return result


def _grade(base: Path, spec: dict, result: dict) -> dict:
  library = base / "build/libcn_cosim.so"
  meta = json_object(library.parent / "build_meta.json")
  tree = library.parent / "work/materialize_manifest.json"
  result.update(library_sha256=sha(library), build_sha256=sha(library.parent / "build_meta.json"))
  if (
    meta.get("schema") != "cn_cosim_build/v1"
    or meta.get("target") != spec["target"]
    or meta.get("library_sha256") != result["library_sha256"]
    or "mutation" in meta
    or type(meta.get("context_count")) is not int
    or meta["context_count"] != 2
    or meta.get("materialize_manifest_sha256") != sha(tree)
  ):
    raise CaptureError("input_error", "wrong functional provider, target or materialization")
  result["work_tree_digest"] = hex_id(json_object(tree)["work_tree_digest"], "materialized tree")
  if "gate" in spec:
    return _directed(base, spec, library)
  kind = spec["kind"]
  if kind in ("quota", "quota_r5"):
    return _quota(base, library, kind == "quota_r5")
  verify_exec_receipt(library, target=yaml.safe_load((_H / "configs/cu_c2_n2.yaml").read_bytes()))
  return {"am_rotation": _rotation, "rvv_pure": _pure, "rvv_fused": _fused}[kind](base, library)


def regrade(
  root: Path,
  batch: str,
  subject_sha256: str,
  registration_sha256: str,
  launch_nonce: str,
  enrollment: dict,
  submitted: dict,
) -> dict:
  """Reconstruct the enrolled roster without ever dispatching the index or opening a DUT."""
  if not __debug__:
    raise CaptureError("input_error", "optimized Python disables required source and oracle checks")
  identity = {
    "batch": hex_id(batch, "batch", 32),
    "subject_sha256": hex_id(subject_sha256, "subject"),
    "registration_sha256": hex_id(registration_sha256, "registration"),
    "launch_nonce": hex_id(launch_nonce, "launch", 32),
  }
  floor = requirements()
  rows: dict[str, dict] = {}
  errors = []
  nonces = {batch, launch_nonce}
  seen: set[tuple[int, int]] = set()
  for name, value in (("enrollment", enrollment), ("functional index", submitted)):
    if not isinstance(value, dict):
      raise CaptureError("input_error", f"invalid {name}")
    if value.keys() - floor["rows"].keys():
      errors.append(f"unknown {name} row")
  invalid = bool(errors)
  for name, spec in floor["rows"].items():
    row: dict[str, Any] = {"target": spec["target"], "verdict": "PASS", "errors": []}
    rows[name] = row
    try:
      if name not in enrollment:
        raise CaptureError("INCOMPLETE", "missing functional enrollment")
      enrolled = _enroll(spec, enrollment[name], identity, nonces)
      row.update(setup_sha256=enrolled["setup_sha256"], runs=enrolled["runs"])
      if name not in submitted:
        raise CaptureError("INCOMPLETE", "missing functional row")
      base = _members(root.absolute(), spec, enrolled, submitted[name], seen)
      row["facts"] = _grade(base, spec, row)
    except CaptureError as exc:
      row.update(verdict=exc.verdict, errors=[str(exc)])
    except (PackageError, CuExecError, CosimInputError, yaml.YAMLError) as exc:
      row.update(verdict="input_error", errors=[str(exc)])
    except AssertionError as exc:
      row.update(verdict="FAIL", errors=[f"functional invariant: {exc}"])
    except (OSError, KeyError, IndexError, AttributeError, ValueError, TypeError, StopIteration) as exc:
      row.update(verdict="INCOMPLETE", errors=[f"missing or malformed functional evidence: {exc}"])
    errors.extend(f"{name}: {e}" for e in row["errors"])
  at = {key: max((rows[k]["verdict"] for k in ids), key=_ORDER.index) for key, ids in floor["at"].items()}
  return {
    "verdict": "input_error" if invalid else max(at.values(), key=_ORDER.index),
    "rows": rows,
    "at": at,
    "errors": errors,
    "runs": sorted(nonces - {batch, launch_nonce}),
  }
