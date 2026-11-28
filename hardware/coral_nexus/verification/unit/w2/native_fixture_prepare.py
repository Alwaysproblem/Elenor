"""C041 native scalar fixture preparation (W2-05): sealed packages, pins, refusals, witness kernels.

Host side, conda env ``elenor-validator``, run from the repository root:

  python hardware/coral_nexus/verification/unit/w2/native_fixture_prepare.py binding
  python hardware/coral_nexus/verification/unit/w2/native_fixture_prepare.py packages
  python hardware/coral_nexus/verification/unit/w2/native_fixture_prepare.py verify [--c1-root DIR]
      [--c2-root DIR]
  python hardware/coral_nexus/verification/unit/w2/native_fixture_prepare.py diagnose [--assemble]

binding   the committed C1 binding must equal the sealed C038 binding in every field but
          target.context_count (the one authored difference), so the C1 packages are a real second
          build of the sealed source and never a relabelled C2 package.
packages  the real `cn package` for cs1_c1 and cs1_c2 into the stable scene roots. Each --out must
          be fresh; the command refuses a root that already holds anything.
verify    (1) each scene's `release` receipt equals what its package root holds, (2) the read-only
          Loader accepts each release under its own target and refuses it under the other
          (TARGET_MISMATCH), also after the release's own hashes are replaced by the other build's,
          (3) the linked images are byte-identical across the two builds, (4) the freezes differ only
          in the context-dependent fields, (5) every scene parses with the production native plan
          validator and every control plane compiles against its case bindings.
diagnose  the frozen C038 builder's refusals for the C041 witness kernels: kernel identity
          (BAD_BINDING), the sealed kernel registry as the read-only Loader applies it, and with
          --assemble the decode refusals of the real linked words. Nothing is sealed or relaxed.

Exit codes: 0 every check holds, 1 a check failed, 3 a prerequisite is missing.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, TypedDict

import yaml

HERE = Path(__file__).resolve().parent
H = HERE.parents[2]
REPO = H.parents[1]
for path in (REPO, H / "scripts" / "lib"):
  if str(path) not in sys.path:
    sys.path.insert(0, str(path))

from pipeline_validator.compiler import compile_program  # noqa: E402
from pipeline_validator.config import HardwareConfig, SimConfig  # noqa: E402
from pipeline_validator.cosim.native_scalar_plan import NativeCase, parse_native_plan  # noqa: E402
from pipeline_validator.cosim.program_prepare import load_program_release  # noqa: E402
from pipeline_validator.cosim.run import CosimInputError, load_cs1_target  # noqa: E402
from pipeline_validator.execution_ir import ExecTileGroupTask  # noqa: E402
from pipeline_validator.loader import load_program  # noqa: E402
from pipeline_validator.package import PackageError  # noqa: E402
from pipeline_validator.package.slot_freeze import freeze_digest  # noqa: E402
from pipeline_validator.workload_ir import load_workload_ir  # noqa: E402

TARGETS = ("c1", "c2")
SLOTS = ("A", "B")
SEALED_INSTRUCTIONS = 36  # K-SCALAR-ADD7: 36 words, straight-line, retired once each
CONFIG = {target: H / "configs" / f"cs1_{target}.yaml" for target in TARGETS}
ROOT = {target: Path("out/coral_nexus/C041/packages") / target for target in TARGETS}
BINDING = {
  "c1": HERE / "nativescalar/bindings/scalar_ctl_v1.c1.yaml",
  "c2": H / "kernels/bindings/scalar_ctl_v1.yaml",
}
RELEASE = {
  "c1": HERE / "scenarios/nativescalar_c1_release.yaml",
  "c2": H / "verification/scenarios/t58_cold_warm.yaml",
}
SCENES = {target: HERE / f"scenarios/nativescalar_{target}.yaml" for target in TARGETS}
REFUSAL_SCENES = {
  "c1": HERE / "scenarios/nativescalar_c1_refuses_c2_release.yaml",
  "c2": HERE / "scenarios/nativescalar_c2_refuses_c1_release.yaml",
}
SEALED_KERNEL = H / "kernels/library/scalar_ctl_v1"
WITNESS_DIR = HERE / "nativescalar/isa"


class Witness(TypedDict):
  name: str
  kernel_id: str
  case: str
  frozen_subset: bool
  straight_line: bool


# `frozen_subset`: the image uses only instructions and Frame rules the frozen C038 audit accepts.
# `straight_line`: every linked word retires once, so the linked word count is the retire count.
WITNESSES: tuple[Witness, ...] = (
  {
    "name": "nativescalar_flags_clear",
    "kernel_id": "K-SCALAR-FLAGSCLR",
    "case": "flags_clear_slot_a",
    "frozen_subset": True,
    "straight_line": True,
  },
  {
    "name": "nativescalar_fetch_redirect",
    "kernel_id": "K-SCALAR-REDIRECT",
    "case": "oldfetch_redirect_slot_a",
    "frozen_subset": False,
    "straight_line": False,
  },
  {
    "name": "nativescalar_isa_subset",
    "kernel_id": "K-SCALAR-ISA",
    "case": "isa_subset_slot_a",
    "frozen_subset": False,
    "straight_line": True,
  },
)
# The only freeze fields that may differ between the C1 and the C2 build of one sealed source.
CONTEXT_DEPENDENT_FREEZE_FIELDS = frozenset(
  {
    "bank_capacity.context_count",
    "bank_capacity.per_bank_bytes_striped",
    "bank_capacity.user_bytes_left_per_bank",
    "bank_capacity.worst_case_bytes_on_one_bank",
    "packages.A.package_hash",
    "packages.B.package_hash",
  }
)


class Report:
  """Ordered checks; every line is printed and a failed check sets the exit code."""

  def __init__(self) -> None:
    self.failures = 0
    self.skipped = 0
    self.lines: list[str] = []

  def check(self, ok: bool, what: str, detail: str = "") -> bool:
    self.lines.append(f"[{'ok' if ok else 'FAIL'}] {what}" + (f": {detail}" if detail else ""))
    if not ok:
      self.failures += 1
    return ok

  def note(self, text: str) -> None:
    self.lines.append(f"       {text}")

  def skip(self, what: str, detail: str) -> None:
    self.skipped += 1
    self.lines.append(f"[skip] {what}: {detail}")

  def exit_code(self) -> int:
    return 1 if self.failures else (3 if self.skipped else 0)


def _sha(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


def _yaml(path: Path) -> dict[str, Any]:
  doc = yaml.safe_load(Path(path).read_text())
  if not isinstance(doc, dict):
    raise SystemExit(f"{path}: not a mapping")
  return doc


def _rel(path: Path) -> str:
  return str(Path(path).resolve().relative_to(REPO))


def _flat(value: Any, prefix: str = "") -> dict[str, Any]:
  if isinstance(value, dict):
    out: dict[str, Any] = {}
    for key, item in value.items():
      out.update(_flat(item, f"{prefix}{key}."))
    return out
  return {prefix[:-1]: value}


def _differences(left: Any, right: Any) -> list[str]:
  first, second = _flat(left), _flat(right)
  return sorted(key for key in set(first) | set(second) if first.get(key) != second.get(key))


def _root(target: str, args: argparse.Namespace) -> Path:
  given = getattr(args, f"{target}_root", None)
  return Path(given) if given else ROOT[target]


def _fresh(out: Path) -> bool:
  return not (out.exists() and any(out.iterdir()))


def _receipt(root: Path, packages: dict[str, Any]) -> dict[str, Any]:
  """The receipt the native capture stage compares a scene's `release` block against."""
  return {
    "freeze_sha256": _sha((root / "slot_freeze.json").read_bytes()),
    "package_hash": {slot: packages[slot].package_hash for slot in SLOTS},
    "image_sha256": {slot: packages[slot].view["image"]["bytes_sha256"] for slot in SLOTS},
  }


def _load(release_path: Path, root: Path, config: Path) -> tuple[Any, str | None]:
  """`(release, None)` when the Loader accepts, `(None, error code)` when it refuses."""
  try:
    return load_program_release(release_path, root, config_path=config), None
  except PackageError as exc:
    return None, str(exc.code)


# ---------------------------------------------------------------------------------------------------
# binding
# ---------------------------------------------------------------------------------------------------
def cmd_binding(report: Report, args: argparse.Namespace) -> int:
  del args
  sealed, c1 = _yaml(BINDING["c2"]), _yaml(BINDING["c1"])
  report.check(sealed["target"]["context_count"] == 2, "the sealed binding is the C2 build input")
  expected = copy.deepcopy(sealed)
  expected["target"]["context_count"] = 1
  drift = _differences(c1, expected)
  report.check(
    not drift,
    "the C1 binding differs from the sealed binding only in target.context_count",
    f"differing fields {drift}",
  )
  for target in TARGETS:
    binding = _yaml(BINDING[target])["target"]["context_count"]
    stated = _yaml(CONFIG[target])["constraints"]["context_count"]
    report.check(
      binding == stated, f"{target}: binding context_count equals the config's", f"{binding} vs {stated}"
    )
  return report.exit_code()


# ---------------------------------------------------------------------------------------------------
# packages
# ---------------------------------------------------------------------------------------------------
def cmd_packages(report: Report, args: argparse.Namespace) -> int:
  cmd_binding(report, args)
  if report.failures:
    return 1
  for target in TARGETS:
    root = _root(target, args)
    if not report.check(_fresh(root), f"{target}: --out is fresh", f"{root} already holds a build"):
      continue
    root.parent.mkdir(parents=True, exist_ok=True)
    log = root.parent / "logs" / f"package-{target}-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    command = [
      "bash",
      _rel(H / "scripts/cn.sh"),
      "package",
      "--binding",
      _rel(BINDING[target]),
      "--config",
      _rel(CONFIG[target]),
      "--out",
      str(root),
    ]
    proc = subprocess.run(command, cwd=REPO, capture_output=True, text=True, check=False)
    log.write_text(f"$ {' '.join(command)}\nexit {proc.returncode}\n{proc.stdout}{proc.stderr}")
    report.check(proc.returncode == 0, f"{target}: cn package", f"exit {proc.returncode}, log {log}")
  if report.failures:
    return 1
  return cmd_verify(report, args)


# ---------------------------------------------------------------------------------------------------
# verify
# ---------------------------------------------------------------------------------------------------
def _verify_receipts(report: Report, roots: dict[str, Path]) -> dict[str, Any]:
  releases: dict[str, Any] = {}
  for target in TARGETS:
    release, code = _load(RELEASE[target], roots[target], CONFIG[target])
    if not report.check(code is None, f"{target}: the Loader accepts its own release", code or ""):
      continue
    releases[target] = release
    pinned = _yaml(SCENES[target]).get("release")
    receipt = _receipt(roots[target], release.packages)
    report.check(
      pinned == receipt,
      f"{target}: the scene `release` equals the package root's receipt",
      f"scene {pinned} != root {receipt}" if pinned != receipt else "",
    )
    freeze = json.loads((roots[target] / "slot_freeze.json").read_text())
    release_pin = _yaml(RELEASE[target]).get("release", {})
    report.check(
      release_pin.get("freeze_sha256") == freeze_digest(freeze),
      f"{target}: the release scenario pins the canonical freeze digest",
    )
    report.check(
      release_pin.get("image_sha256")
      == {slot: release.packages[slot].view["image"]["bytes_sha256"] for slot in SLOTS},
      f"{target}: the release scenario pins both image digests",
    )
  return releases


def _verify_refusals(report: Report, roots: dict[str, Path]) -> None:
  other = {"c1": "c2", "c2": "c1"}
  for target in TARGETS:
    _, code = _load(RELEASE[other[target]], roots[other[target]], CONFIG[target])
    report.check(
      code == "TARGET_MISMATCH", f"the {target} target refuses the {other[target]} release", f"got {code}"
    )
  # Rehashing never helps: the C1 release carrying the C2 package hashes and pointing at the C2 build
  # is still refused under cs1_c1, because the Loader compares each package's target fingerprint first.
  rehashed, c2 = _yaml(RELEASE["c1"]), _yaml(RELEASE["c2"])
  rehashed["release"] = c2["release"]
  for slot in SLOTS:
    rehashed["slots"][slot]["package_hash"] = c2["slots"][slot]["package_hash"]
  with tempfile.TemporaryDirectory() as tmp:
    path = Path(tmp) / "nativescalar_c1_release.rehashed.yaml"
    path.write_text(yaml.safe_dump(rehashed, sort_keys=False))
    _, code = _load(path, roots["c2"], CONFIG["c1"])
    report.check(code == "TARGET_MISMATCH", "a rehashed C1 release cannot feed C2 packages", f"got {code}")


def _verify_images(report: Report, roots: dict[str, Path], releases: dict[str, Any]) -> None:
  for slot in SLOTS:
    c1 = (roots["c1"] / slot / "image.elf").read_bytes()
    c2 = (roots["c2"] / slot / "image.elf").read_bytes()
    report.check(c1 == c2, f"slot {slot}: the linked image is byte-identical in the C1 and the C2 build")
    report.note(
      f"slot {slot}: image sha256 {_sha(c1)}, text sha256 {_sha(releases['c1'].packages[slot].text)}"
    )
  first = json.loads((roots["c1"] / "slot_freeze.json").read_text())
  second = json.loads((roots["c2"] / "slot_freeze.json").read_text())
  drift = set(_differences(first, second))
  report.check(
    drift <= CONTEXT_DEPENDENT_FREEZE_FIELDS,
    "the C1 and C2 freezes differ only in the context-dependent fields",
    f"unexpected {sorted(drift - CONTEXT_DEPENDENT_FREEZE_FIELDS)}; actual {sorted(drift)}",
  )


def _verify_control_plane(report: Report, case: NativeCase, target: str) -> None:
  path = REPO / case.kernel_mlir
  if not report.check(path.is_file(), f"{case.name}: kernel_mlir exists", case.kernel_mlir):
    return
  bindings = case.bindings()
  hw = HardwareConfig().with_overrides(num_tiles=1)
  count = _yaml(CONFIG[target])["constraints"]["context_count"]
  sim = SimConfig(fidelity="full_memory", context_count=count)
  try:
    program = compile_program(
      load_workload_ir(str(path)), hw, sim, binding_assumptions=bindings, source_name=case.kernel_mlir
    )
    entry = load_program(program, hw, sim, actual_bindings=bindings).compiled.entry
  except Exception as exc:  # the validator refuses with ValueError subclasses: report, never hide
    report.check(
      False, f"{case.name}: the control plane compiles against the case bindings", str(exc)[:200]
    )
    return
  if not report.check(
    isinstance(entry, ExecTileGroupTask) and len(entry.role_bindings) == len(case.owners),
    f"{case.name}: one compiled role per owner",
  ):
    return
  assert isinstance(entry, ExecTileGroupTask)
  pins = {role.context_id for role in entry.role_bindings.values() if role.context_id is not None}
  owners = {owner.ctx_slot for owner in case.owners}
  report.check(
    pins <= owners,
    f"{case.name}: every pinned Context is an owner Context",
    f"pins {sorted(pins)} owners {sorted(owners)}",
  )


def _verify_case(report: Report, case: NativeCase, raw: dict[str, Any]) -> None:
  for mutant in case.witness.get("detects_mutants", []):
    report.check((REPO / mutant).is_file(), f"{case.name}: mutant {mutant} exists")
  if case.blocked_reason is not None:
    binding = raw.get("binding")
    if binding is not None:
      report.check((REPO / binding).is_file(), f"{case.name}: witness binding {binding} exists")
    return
  if case.expect.get("outcome") == "refused":
    report.check(
      case.expect.get("refusal_code") == "TARGET_MISMATCH" and case.max_cycles == 1,
      f"{case.name}: a refusal names TARGET_MISMATCH and never reaches a tick",
    )
    return
  for owner in case.owners:
    lanes = [
      (int.from_bytes(owner.input.data[4 * i : 4 * i + 4], "little", signed=True) + 7) % 2**32
      for i in range(len(owner.input.data) // 4)
    ]
    expected = b"".join(lane.to_bytes(4, "little") for lane in lanes)
    report.check(
      expected == owner.output.data,
      f"{case.name}: owner ctx{owner.ctx_slot} output is the sealed x + 7 of its input",
    )
  total = case.expect.get("retire_records")
  report.check(
    total == SEALED_INSTRUCTIONS * len(case.owners),
    f"{case.name}: retire_records is {SEALED_INSTRUCTIONS} per owner",
    f"got {total}",
  )
  hold = case.inject.get("hold_descriptor_completion")
  if hold is not None:
    report.check(hold["cycles"] < case.max_cycles, f"{case.name}: the hold fits the cycle budget")


def _verify_scenes(report: Report) -> None:
  for target in TARGETS:
    config = load_cs1_target(CONFIG[target])
    for scene in (SCENES[target], REFUSAL_SCENES[target]):
      document = _yaml(scene)
      try:
        plan = parse_native_plan(document, config)
      except CosimInputError as exc:
        report.check(False, f"{scene.name}: parses as cn_native_scalar_loop/v1", str(exc))
        continue
      report.check(True, f"{scene.name}: parses as cn_native_scalar_loop/v1")
      binding = plan.oracle.get("binding")
      report.check(
        isinstance(binding, str) and (REPO / binding).is_file(),
        f"{scene.name}: oracle.binding names an existing binding",
        str(binding),
      )
      raw_cases = {case["name"]: case for case in document["cases"]}
      for case in plan.cases:
        _verify_case(report, case, raw_cases[case.name])
        if case.blocked_reason is None and scene == SCENES[target]:
          _verify_control_plane(report, case, target)


def cmd_verify(report: Report, args: argparse.Namespace) -> int:
  cmd_binding(report, args)
  roots = {target: _root(target, args) for target in TARGETS}
  missing = [target for target in TARGETS if not (roots[target] / "slot_freeze.json").is_file()]
  if missing:
    for target in missing:
      report.skip(f"{target}: sealed packages at {roots[target]}", "run `packages` first")
    return report.exit_code()
  releases = _verify_receipts(report, roots)
  if len(releases) == len(TARGETS):
    _verify_refusals(report, roots)
    _verify_images(report, roots, releases)
  _verify_scenes(report)
  return report.exit_code()


# ---------------------------------------------------------------------------------------------------
# diagnose
# ---------------------------------------------------------------------------------------------------
def _decode_refusals(skb: Any, mk: Any, body: bytes, base: int) -> list[str]:
  refusals = []
  for position in range(len(body) // 4):
    word = struct.unpack_from("<I", body, 4 * position)[0]
    try:
      skb.decode(word, base + 4 * position)
    except mk.MeasureError as exc:
      refusals.append(f"{base + 4 * position:#06x}:{exc.code}")
  return refusals


def _linked_text(skb: Any, mk: Any, source: Path, config: dict[str, Any]) -> bytes:
  """The witness linked into slot A by the frozen builder's own assemble / link / image-check steps.

  The source is staged under the builder's fixed file name inside a temporary directory; nothing
  under out/ is written and no package is produced.
  """
  slots = skb.slot_table(config, skb.scalar_spec())
  with tempfile.TemporaryDirectory() as tmp:
    staged = Path(tmp) / "src"
    staged.mkdir()
    shutil.copyfile(source, staged / f"{skb.KERNEL}.S")
    for script in ("slot_a.ld", "slot_b.ld"):
      shutil.copyfile(SEALED_KERNEL / script, staged / script)
    elf_path, _, sections = skb._build_slot(slots[0], staged, Path(tmp) / "out")
    return skb.check_image(elf_path.read_bytes(), slots[0], sections)


def _registry_refusal(package: dict[str, Any], validate: Any, kernel_id: str) -> str | None:
  """Exercise the registry lookup itself, not the earlier class-specific field whitelist."""
  relabelled = copy.deepcopy(package)
  kernel = relabelled["binding_manifest"]["kernels"][0]
  kernel["kernel_id"] = kernel_id
  for scalar_only in ("linked_slot", "launch_descriptors"):
    del kernel[scalar_only]
  try:
    validate(relabelled)
  except PackageError as exc:
    return str(exc.code)
  return None


def cmd_diagnose(report: Report, args: argparse.Namespace) -> int:
  import measure_kernel as mk
  import scalar_kernel_build as skb

  from pipeline_validator.package import validate as validate_package

  if args.assemble and not mk.TOOLCHAIN.is_dir():
    report.skip("decode diagnostic", "pinned toolchain not extracted (cn env seed)")
    return report.exit_code()
  config = _yaml(CONFIG["c2"])
  sealed = _yaml(BINDING["c2"])
  descriptors, expected = skb.check_binding(sealed, config, skb.scalar_spec())
  clobber = sealed["manifest_kernel"]["clobber"]
  csrs = skb.helper_csrs()
  package_json = Path(args.package_json) if args.package_json else _root("c2", args) / "A/package.json"
  sealed_package = json.loads(package_json.read_text()) if package_json.is_file() else None
  if sealed_package is None:
    report.skip("registry diagnostic", f"no sealed package at {package_json} to relabel")
  declared = {case["name"]: case["expect"] for case in _yaml(SCENES["c1"])["cases"]}
  for witness in WITNESSES:
    name = witness["name"]
    source, binding = WITNESS_DIR / f"{name}.S", WITNESS_DIR / f"{name}.c2.yaml"
    report.check(source.is_file() and binding.is_file(), f"{name}: source and binding exist")
    try:
      skb.plan(binding, config)
      code = None
    except mk.MeasureError as exc:
      code = exc.code
    report.check(code == "BAD_BINDING", f"{name}: the frozen builder refuses the identity", f"got {code}")
    if sealed_package is not None:
      refusal = _registry_refusal(sealed_package, validate_package, witness["kernel_id"])
      report.check(
        refusal == "UNREGISTERED_KERNEL", f"{name}: registry rejects the kernel identity", f"got {refusal}"
      )
    if not args.assemble:
      continue
    try:
      body = _linked_text(skb, mk, source, config)
    except mk.MeasureError as exc:
      report.check(False, f"{name}: assembles and links into slot A", f"{exc.code}: {exc}")
      continue
    refusals = _decode_refusals(skb, mk, body, 0)
    report.note(f"{name}: {len(body)} text bytes, {len(body) // 4} words, {len(refusals)} decode refusals")
    if witness["frozen_subset"]:
      try:
        skb.audit(body, 0, descriptors, expected, csrs, clobber)
        audited = None
      except mk.MeasureError as exc:
        audited = f"{exc.code}: {exc}"
      report.check(
        not refusals and audited is None,
        f"{name}: every word decodes and the helper / Frame / clobber audit passes inside the frozen rules",
        f"decode {refusals[:4]}, audit {audited}",
      )
      report.note(f"{name}: only the kernel identity and the sealed registry refuse this image")
    else:
      report.check(bool(refusals), f"{name}: words outside the frozen decode subset", str(refusals[:6]))
    if witness["straight_line"]:
      want = int(declared[witness["case"]]["retire_records"])
      report.check(
        len(body) // 4 == want,
        f"{name}: linked word count equals the retire count the scene declares",
        f"{len(body) // 4} linked, {want} declared",
      )
  return report.exit_code()


# ---------------------------------------------------------------------------------------------------
def main() -> int:
  parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
  commands = parser.add_subparsers(dest="command", required=True)
  handlers: dict[str, Any] = {"binding": cmd_binding}
  commands.add_parser("binding")
  for name in ("packages", "verify", "diagnose"):
    sub = commands.add_parser(name)
    sub.add_argument("--c1-root", help="override the C1 package root (default: the scene root)")
    sub.add_argument("--c2-root", help="override the C2 package root (default: the scene root)")
    if name == "diagnose":
      sub.add_argument("--assemble", action="store_true", help="also link each witness and decode it")
      sub.add_argument("--package-json", help="a sealed package.json to relabel for the registry check")
    handlers[name] = {"packages": cmd_packages, "verify": cmd_verify, "diagnose": cmd_diagnose}[name]
  args = parser.parse_args()
  report = Report()
  code = handlers[args.command](report, args)
  print("\n".join(report.lines))
  print(f"native_fixture_prepare {args.command}: {report.failures} failed, {report.skipped} skipped")
  return code


if __name__ == "__main__":
  raise SystemExit(main())
