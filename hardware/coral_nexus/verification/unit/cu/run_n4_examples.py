"""Plan §9.1 formal N=4 examples orchestrator & collector (`prepare`, `run`, `verify`).

Strict separation of concerns (Plan §9.1 L420):
- Holds ZERO DUT algorithm and ZERO oracle math (enforced by static AST test).
- `prepare` validates the external witness/sources/builds/packages and emits versioned
  `cn_cu_v4_onetile/v1` scenario plans ONLY (never self-signs).
- `run` executes planned scenarios through real `cn.sh cosim`, recording every command, argv,
  raw exit code, log SHA-256, failure, and unrun row (disambiguating `rc==1` `CAPTURE_NOT_EVALUATED`
  from real `CAPTURE_FAIL` per CONCERN-2).
- `verify` invokes `cu_v4_examples_verifier.verify_v4_examples_and_matrix` (100% pure offline Python,
  zero `dlopen`, zero Docker, supporting `--readonly --out-receipt --compare-receipt`) and exits with
  Plan §9.3 composite code (`0=PASS, 1=FAIL, 2=INCOMPLETE, 3=input_error`).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[5]
if str(REPO) not in sys.path:
  sys.path.insert(0, str(REPO))

from hardware.coral_nexus.verification.checkers.cu_v4_examples_verifier import (  # noqa: E402
  VerifierError,
  load_and_verify_witness,
  prepare_v4_examples,
  verify_v4_examples_and_matrix,
)

CN_SCRIPT = REPO / "hardware/coral_nexus/scripts/cn.sh"
DEFAULT_CFG = REPO / "hardware/coral_nexus/configs/cu_c2_n4.yaml"


def classify_cosim_capture(rc: int, run_dir: Path) -> str:
  """Disambiguate `cn cosim` exit codes for oracle-free `cn_cu_v4_onetile/v1` scenarios."""
  has_inc = (run_dir / "incomplete.json").is_file()
  has_end = (run_dir / "run_end.json").is_file()
  rep_p = run_dir / "report.json"
  if rc == 0 or has_end:
    return "UNEXPECTED_PASS"
  if rc == 3:
    return "INPUT_ERROR"
  if rc == 2 or has_inc:
    return "INCOMPLETE"
  if rc == 1 and rep_p.is_file():
    try:
      rep = json.loads(rep_p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
      return "CAPTURE_FAIL"
    if isinstance(rep, dict) and rep.get("verdict") == "NOT_EVALUATED":
      return "CAPTURE_NOT_EVALUATED"
  return "CAPTURE_FAIL"


def _run_cosim_batch(
  root: Path, witness_path: Path, witness_sha256: str, *, config: Path, library: Path
) -> int:
  witness, w_sha = load_and_verify_witness(witness_path, witness_sha256, root)
  prep_p = root / "plans/prepare_manifest.json"
  if not prep_p.is_file():
    raise VerifierError("INCOMPLETE", f"missing prepare_manifest.json: run `prepare` first ({prep_p})")
  prep = json.loads(prep_p.read_text(encoding="utf-8"))
  if prep.get("witness_sha256") != w_sha:
    raise VerifierError("input_error", "prepare_manifest.json witness_sha256 mismatch")

  logs_dir = root / "gates/logs"
  logs_dir.mkdir(parents=True, exist_ok=True)
  records: list[dict[str, Any]] = []
  any_bad = False

  for ex_name, ex_cfg in sorted(witness["examples"].items()):
    for mode_key in ex_cfg["modes"]:
      plan_p = root / "plans" / ex_name / f"{mode_key}.yaml"
      run_dir = root / "runs" / ex_name / mode_key
      log_p = logs_dir / f"cosim_{ex_name}_{mode_key}.log"
      if not plan_p.is_file():
        records.append(
          {
            "example": ex_name,
            "mode": mode_key,
            "status": "UNRUN_MISSING_PLAN",
            "exit_code": None,
            "argv": None,
          }
        )
        any_bad = True
        continue
      argv = [
        str(CN_SCRIPT),
        "cosim",
        "--scenario",
        str(plan_p),
        "--backend",
        "rtl",
        "--rtl-tile-mask",
        "0x1",
        "--config",
        str(config),
        "--library",
        str(library),
        "--out",
        str(run_dir),
      ]
      proc = subprocess.run(argv, cwd=REPO, capture_output=True, text=True, check=False)
      combined = f"$ {' '.join(argv)}\n--- STDOUT ---\n{proc.stdout}\n--- STDERR ---\n{proc.stderr}\n"
      log_p.write_text(combined, encoding="utf-8")
      status = classify_cosim_capture(proc.returncode, run_dir)
      if status != "CAPTURE_NOT_EVALUATED":
        any_bad = True
      records.append(
        {
          "example": ex_name,
          "mode": mode_key,
          "argv": argv,
          "exit_code": proc.returncode,
          "status": status,
          "run_dir": f"runs/{ex_name}/{mode_key}",
          "log_path": f"gates/logs/{log_p.name}",
          "log_sha256": hashlib.sha256(combined.encode("utf-8")).hexdigest(),
        }
      )

  ledger = {
    "schema": "cn_cu_v4_examples_commands/v1",
    "witness_sha256": w_sha,
    "total_planned": len(records),
    "captured_not_evaluated": sum(1 for r in records if r["status"] == "CAPTURE_NOT_EVALUATED"),
    "failures_or_incomplete": sum(1 for r in records if r["status"] != "CAPTURE_NOT_EVALUATED"),
    "commands": records,
  }
  ledger_p = root / "gates/examples_commands.json"
  ledger_p.parent.mkdir(parents=True, exist_ok=True)
  ledger_p.write_text(json.dumps(ledger, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  sys.stdout.write(json.dumps(ledger, indent=2, sort_keys=True) + "\n")
  return 1 if any_bad else 0


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  sub = parser.add_subparsers(dest="cmd", required=True)

  for name in ("prepare", "run", "verify"):
    sp = sub.add_parser(name)
    sp.add_argument("--root", type=Path, required=True)
    sp.add_argument("--witness", type=Path, required=True)
    sp.add_argument("--witness-sha256", required=True)
    if name == "prepare":
      sp.add_argument(
        "--skip-disasm", action="store_true", help="skip llvm-objdump check in host unit tests"
      )
    if name == "run":
      sp.add_argument("--config", type=Path, default=DEFAULT_CFG)
      sp.add_argument("--library", type=Path, default=None)
    if name == "verify":
      sp.add_argument("--readonly", action="store_true", help="zero-write offline replay mode")
      sp.add_argument("--out-receipt", type=Path, default=None)
      sp.add_argument("--compare-receipt", action="store_true")

  args = parser.parse_args(argv)
  try:
    if args.cmd == "prepare":
      rep = prepare_v4_examples(
        args.root, args.witness, args.witness_sha256, check_disasm=not args.skip_disasm
      )
      sys.stdout.write(
        json.dumps({"state": rep["state"], "witness_sha256": rep["witness_sha256"]}, indent=2) + "\n"
      )
      return 0
    if args.cmd == "run":
      lib = args.library if args.library is not None else (args.root / "build/libcn_cosim.so")
      return _run_cosim_batch(args.root, args.witness, args.witness_sha256, config=args.config, library=lib)
    if args.cmd == "verify":
      receipt, rc = verify_v4_examples_and_matrix(
        args.root,
        args.witness,
        args.witness_sha256,
        readonly=args.readonly,
        out_receipt=args.out_receipt,
        compare_receipt=args.compare_receipt,
      )
      sys.stdout.write(
        json.dumps(
          {
            "verdict": receipt["verdict"],
            "exit_code": receipt["exit_code"],
            "counts": receipt["counts"],
            "errors": receipt["errors"][:10],
          },
          indent=2,
          sort_keys=True,
        )
        + "\n"
      )
      return rc
  except VerifierError as exc:
    sys.stderr.write(f"run_n4_examples [{exc.verdict}]: {exc}\n")
    return exc.exit_code
  return 3


if __name__ == "__main__":
  raise SystemExit(main())
