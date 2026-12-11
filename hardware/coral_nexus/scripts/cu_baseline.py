"""T001: admit and grade the legacy N=1 control. This entry cannot run CU candidates."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

import yaml

H = Path(__file__).resolve().parents[1]
ROOT = H.parents[1]
MATRIX = H / "verification/matrix/cu_prereg.yaml"
CONFIG = H / "configs/cs1_c2.yaml"
sys.path[:0] = [str(ROOT), str(H / "verification/oracle")]
from vme_dual_context_scenarios import load_dual_case  # noqa: E402

from pipeline_validator.cosim.native_vme import grade_output  # noqa: E402


def digest(path: Path) -> str:
  with path.open("rb") as f:
    return hashlib.file_digest(f, "sha256").hexdigest()


def load(path: Path) -> dict[str, Any]:
  return json.loads(path.read_text())


def require(ok: bool, message: str) -> None:
  if not ok:
    raise ValueError(message)


def preflight(attempt: Path) -> dict[str, Any]:
  matrix = yaml.safe_load(MATRIX.read_text())
  require(digest(attempt / "prereg.yaml") == digest(MATRIX), "registration changed since preparation")
  base = matrix["base_run"]
  cfg = yaml.safe_load(CONFIG.read_text())
  meta = load(attempt / "build/build_meta.json")
  require(
    load(attempt / "env/environment_checks.json")["pass"] is True
    and load(attempt / "sources/sources_report.json")["pass"] is True,
    "environment or sources failed",
  )
  require(
    matrix["requirements_sha256"]
    == digest(ROOT / "design/coral_nexus_tile/Coral_Nexus_Tile_Compute_Utilization_Requirements.md"),
    "CU requirements changed",
  )
  require(
    matrix["legacy_perf_contract_sha256"]
    == digest(H / "verification/contracts/perf_gates_contract_v1.yaml"),
    "legacy performance contract changed",
  )
  require(
    base["config_sha256"] == digest(CONFIG)
    and cfg["constraints"]["vme_instances"] == cfg["constraints"]["tile_count"] == 1,
    "not legacy oneTile N=1",
  )
  require(
    (
      meta["target"],
      meta["bazel_target"],
      meta["context_count"],
      meta["vme_native"],
      meta["constraints_sha256"],
    )
    == ("cs1_c2", "//sim/cabi:libcn_cosim_vme_c2.so", 2, True, cfg["fingerprints"]["constraints_sha256"])
    and "mutation" not in meta,
    "wrong native library target",
  )
  require(meta["library_sha256"] == digest(attempt / "build/libcn_cosim.so"), "library hash mismatch")
  mm = attempt / "build/work/materialize_manifest.json"
  require(
    meta["materialize_manifest_sha256"] == digest(mm)
    and load(mm)["work_tree_digest"] == load(attempt / "current_materialization.json")["work_tree_digest"],
    "stale materialized RTL",
  )
  wheel_dir = ROOT / "out/coral_nexus/cache/cosim_wheels"
  require(
    {p.name: digest(p) for p in wheel_dir.glob("*.whl")} == base["wheels"], "offline wheel set changed"
  )
  source = ROOT / base["scenario"]
  oracle = ROOT / base["oracle"]
  require(
    oracle.is_file() and digest(oracle) == base["oracle_sha256"], "missing or changed independent oracle"
  )
  require(digest(source) == base["scenario_sha256"], "baseline template changed")
  expected = yaml.safe_load(source.read_text())
  expected["package_root"] = str((attempt / "packages").relative_to(ROOT))
  scenario = yaml.safe_load((attempt / "scenario.yaml").read_text())
  require(scenario.get("oracle_scenario") == base["oracle"], "missing or substituted registered oracle")
  require(scenario["max_cycles"] == base["budget_group_cycles"], "stale run budget")
  require(
    scenario == expected
    and scenario["modes"] == base["modes"]
    and scenario["oracle_scenario"] == base["oracle"],
    "scenario differs from registered control",
  )
  return base


def grade(attempt: Path, *, artifacts: Path | None = None) -> dict[str, Any]:
  dest = attempt if artifacts is None else artifacts
  base = preflight(attempt)
  case = load_dual_case(ROOT / base["oracle"])
  release = attempt / "packages" / case.package_dir / "release.yaml"
  slots = yaml.safe_load(release.read_text())
  package = slots["slots"][case.launch_slot]["package_hash"]
  slot = load(release.parent / slots["slot_freeze"])["packages"][case.launch_slot]
  text_base = load(release.parent / slots["slots"][case.launch_slot]["package"])["image"]["link_layout"][
    "text_base"
  ]
  pins = {
    "library_sha256": load(attempt / "build/build_meta.json")["library_sha256"],
    "release_sha256": digest(release),
    "config_sha256": base["config_sha256"],
    "scenario_sha256": digest(attempt / "scenario.yaml"),
    "oracle_sha256": base["oracle_sha256"],
    "package_hash": package,
    "image_sha256": digest(release.parent / case.launch_slot / "image.elf"),
  }
  modes = load(attempt / "run/cs1_manifest.json")
  require(modes["pass"] is True and set(modes["modes"]) == set(base["modes"]), "three-mode verdict missing")
  summaries = {}
  negatives = {}
  trace = []
  inp = dest / "oracle-inputs"
  inp.mkdir(exist_ok=True)
  for role in case.roles:
    for name, data in role.input_bytes.items():
      (inp / f"ctx{role.context}-{name}.bin").write_bytes(data)
  for mode in base["modes"]:
    rd = attempt / "run" / mode
    end = load(rd / "run_end.json")
    report = load(rd / "report.json")
    manifest = load(rd / "manifest.json")
    require(
      modes["modes"][mode] == {"exit_code": 0, "sha256": digest(rd / "run_end.json")}
      and end["controlled_completion"] is True
      and end["verdict"] == report["verdict"] == "PASS",
      f"{mode}: run verdict",
    )
    require(
      end["report_sha256"] == digest(rd / "report.json")
      and end["manifest_sha256"] == digest(rd / "manifest.json"),
      f"{mode}: broken run seal",
    )
    require(
      manifest["mode"] == report["mode"] == mode
      and manifest["backend"] == "rtl"
      and manifest["rtl_tile_mask"] == 1
      and manifest["target"] == "cs1_c2",
      f"{mode}: target or role substitution",
    )
    for key, pin in pins.items():
      require(manifest[key] == pin, f"{mode}: {key} mismatch")
    require(
      report["seq_closed"] is True
      and report["credit_ok"] is True
      and not any(
        report[k]
        for k in ("unclosed", "residual_pending", "sequencer_faulted", "fault_records", "failures")
      ),
      f"{mode}: unfinished work",
    )
    owners = {a["ctx_slot"]: a for a in report["accepted_tasks"]}
    results = {r["ctx_slot"]: r for r in report["vme_results"]}
    contexts = {0, 1} if mode == "dual" else {int(mode[-1])}
    rows = {r["context"]: r for r in manifest["roles"]}
    require(
      set(owners) == set(results) == set(rows) == contexts
      and set(manifest["contexts"]) == set(report["contexts"]) == contexts
      and len(manifest["roles"])
      == len(report["accepted_tasks"])
      == len(report["vme_results"])
      == len(contexts),
      f"{mode}: owner set",
    )
    require(digest(rd / "retirements.jsonl") == report["retirements_sha256"], f"{mode}: retirement digest")
    spans: dict[int, list[int]] = {c: [] for c in contexts}
    for line in (rd / "retirements.jsonl").read_text().splitlines():
      rec = json.loads(line)
      w = rec["words"]
      c = w[0]
      edge = rec["edge_ordinal"]
      require(
        c in owners and rec["tile"] == 0 and w[1] == owners[c]["ctx_generation"] and not w[8],
        f"{mode}: bad retirement",
      )
      spans[c].append(edge)
      if mode == "dual":
        trace.append(
          {
            "name": f"retire pc=0x{w[4]:x}",
            "ph": "i",
            "s": "t",
            "pid": 1,
            "tid": c,
            "ts": edge,
            "args": {"op_seq": w[2], "physical_lane": rec["lane"]},
          }
        )
    details = {}
    for c in sorted(contexts):
      role = case.roles[c]
      flags = (role.vme_flags_delta, role.rvv_flags_delta)
      snap = results[c]
      require(
        (snap["program_id"], snap["version"], snap["slot_address"])
        == (slot["program_id"], slot["version"], text_base),
        f"{mode}: result slot mismatch",
      )
      require(
        snap["ctx_generation"] == owners[c]["ctx_generation"]
        and snap["task_key"] == owners[c]["task_key"]
        and snap["package_hash"] == package
        and snap["flags_valid"]
        and snap["vme_valid"],
        f"{mode}: misattributed flags",
      )
      observed = (snap["vme"], snap["rvv"])
      raw = (rd / f"output_ctx{c}.bin").read_bytes()
      require(
        not grade_output(role.expected_output_bytes, raw, flags, observed),
        f"{mode}: ctx{c} numeric/flags mismatch",
      )
      require(
        rows[c]["inputs"] == {k: hashlib.sha256(v).hexdigest() for k, v in role.input_bytes.items()},
        f"{mode}: input bytes mismatch",
      )
      rr = report["roles"][f"ctx{c}"]
      life = report["overlap"]["effective_lifetimes"][f"ctx{c}"]
      require(
        life["completion_status"] == "DONE"
        and rr["vtfmm"] == role.vtfmm_steps
        and len(spans[c]) == rr["retirements"],
        f"{mode}: terminal/retire mismatch",
      )
      details[f"ctx{c}"] = {
        "retirements": len(spans[c]),
        "retire_edges": [min(spans[c]), max(spans[c])],
        "output_bytes": len(raw),
        "output_sha256": hashlib.sha256(raw).hexdigest(),
        "flags_vme_rvv": observed,
        "group_lifetime": life,
      }
      if mode == "dual":
        # Change only the expected output label; keep observed bytes, owner and both flags unchanged.
        errors = grade_output(case.roles[1 - c].expected_output_bytes, raw, flags, observed)
        require(any(error.startswith("byte ") for error in errors), "swapped expected labels survived")
        negatives[f"ctx{c}"] = {
          "expected_label": f"ctx{1 - c}",
          "actual_sha256": hashlib.sha256(raw).hexdigest(),
          "errors": errors,
        }
    if mode == "dual":
      require(
        max(min(s) for s in spans.values()) <= min(max(s) for s in spans.values())
        and report["overlap"]["lifetimes_overlapped"] is True,
        "dual overlap absent",
      )
    summaries[mode] = {"group_cycles": report["cycles"], "roles": details}
  derived = dest / "derived"
  derived.mkdir(exist_ok=True)
  (derived / "dual-retire.perfetto.json").write_text(
    json.dumps({"traceEvents": trace, "displayTimeUnit": "us"})
  )
  return {
    "schema": "cn_cu_baseline/v1",
    "modes": summaries,
    "swapped_output_label_rejected": negatives,
    "prereg_sha256": digest(MATRIX),
    "hardware_work_tree_digest": load(attempt / "current_materialization.json")["work_tree_digest"],
    "candidate_measurements": False,
    "axis": "Perfetto timestamps are DUT rising-edge ordinals, not wall time; retirement events only.",
  }


if __name__ == "__main__":
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("action", choices=("preflight", "grade"))
  parser.add_argument("attempt", type=Path)
  args = parser.parse_args()
  try:
    result = (preflight if args.action == "preflight" else grade)(args.attempt.resolve())
  except (OSError, KeyError, ValueError) as exc:
    parser.exit(1, f"T001 rejected: {exc}\n")
  print(json.dumps(result, indent=2, sort_keys=True))
