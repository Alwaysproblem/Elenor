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
witness   the real `cn package` for the two FLAGSCLR target builds into
          out/coral_nexus/C041/packages/witness/flags_clear/{c1,c2}; with the release documents
          present it also verifies identity, provenance, x + 7 goldens and cross-target refusal.
          --receipt writes the publication hashes the G1 reopen records.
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

import scalar_kernel_build as skb  # noqa: E402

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
WITNESS_ROOT = {
  target: Path("out/coral_nexus/C041/packages/witness/flags_clear") / target for target in TARGETS
}
BINDING = {
  "c1": HERE / "nativescalar/bindings/scalar_ctl_v1.c1.yaml",
  "c2": H / "kernels/bindings/scalar_ctl_v1.yaml",
}
WITNESS_DIR = HERE / "nativescalar/isa"
WITNESS_BINDING = {
  "c1": WITNESS_DIR / "nativescalar_flags_clear.c1.yaml",
  "c2": WITNESS_DIR / "nativescalar_flags_clear.c2.yaml",
}
RELEASE = {
  "c1": HERE / "scenarios/nativescalar_c1_release.yaml",
  "c2": H / "verification/scenarios/t58_cold_warm.yaml",
}
WITNESS_RELEASE = {
  "c1": HERE / "scenarios/nativescalar_flags_clear_c1_release.yaml",
  "c2": HERE / "scenarios/nativescalar_flags_clear_c2_release.yaml",
}
SCENES = {target: HERE / f"scenarios/nativescalar_{target}.yaml" for target in TARGETS}
REFUSAL_SCENES = {
  "c1": HERE / "scenarios/nativescalar_c1_refuses_c2_release.yaml",
  "c2": HERE / "scenarios/nativescalar_c2_refuses_c1_release.yaml",
}
SEALED_KERNEL = H / "kernels/library/scalar_ctl_v1"


class Witness(TypedDict):
  name: str
  kernel_id: str
  case: str
  frozen_subset: bool
  straight_line: bool
  buildable: bool


# `frozen_subset`: the image uses only instructions and Frame rules the frozen C038 audit accepts.
# `straight_line`: every linked word retires once, so the linked word count is the retire count.
# `buildable`: the authorized C041 G1 reopen registered the identity and scalar_kernel_build selects
# its authentic source and proves its instruction/Frame/control-flow contract.
WITNESSES: tuple[Witness, ...] = (
  {
    "name": "nativescalar_flags_clear",
    "kernel_id": "K-SCALAR-FLAGSCLR",
    "case": "flags_clear_slot_a",
    "frozen_subset": True,
    "straight_line": True,
    "buildable": True,
  },
  {
    "name": "nativescalar_fetch_redirect",
    "kernel_id": "K-SCALAR-REDIRECT",
    "case": "oldfetch_redirect_slot_a",
    "frozen_subset": False,
    "straight_line": False,
    "buildable": True,
  },
  {
    "name": "nativescalar_isa_subset",
    "kernel_id": "K-SCALAR-ISA",
    "case": "isa_subset_slot_a",
    "frozen_subset": False,
    "straight_line": True,
    "buildable": True,
  },
)
WITNESS_NAMES = ("flags_clear", "fetch_redirect", "isa_subset")
WITNESS_CHOICES = (*WITNESS_NAMES, "all")
WITNESS_SPECS: dict[str, dict[str, Any]] = {
  "flags_clear": {
    "stem": "nativescalar_flags_clear",
    "label": "FLAGSCLR",
    "kernel_id": "K-SCALAR-FLAGSCLR",
    "instruction_words": 41,
    "cases": {"c1": "flags_clear_slot_a", "c2": "ab_flags_clear_dual_context"},
    "golden_out": tuple(range(8, 16)),
    "golden_desc": "x + 7",
  },
  "fetch_redirect": {
    "stem": "nativescalar_fetch_redirect",
    "label": "REDIRECT",
    "kernel_id": "K-SCALAR-REDIRECT",
    "instruction_words": 72,
    "not_taken_retire_count": 39,
    "cases": {"c1": "oldfetch_redirect_slot_a", "c2": "ab_oldfetch_redirect"},
    "golden_out": tuple(range(8, 16)),
    "golden_desc": "x + 7",
  },
  "isa_subset": {
    "stem": "nativescalar_isa_subset",
    "label": "ISA",
    "kernel_id": "K-SCALAR-ISA",
    "instruction_words": 86,
    "cases": {"c1": "isa_subset_slot_a", "c2": "ab_isa_subset"},
    "golden_out": tuple(skb.ISA_GOLDEN_VALUES),
    "golden_desc": "C021 selftest classes",
  },
}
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


def _witness_default_root(wkey: str, target: str) -> Path:
  return Path("out/coral_nexus/C041/packages/witness") / wkey / target


def _witness_root_for(wkey: str, target: str, args: argparse.Namespace) -> Path:
  given = getattr(args, f"witness_{target}_root", None)
  if given:
    choice = getattr(args, "witness", None)
    if choice == "all":
      return Path(given) / wkey
    if choice is None:
      return Path(given) if wkey == "flags_clear" else _witness_default_root(wkey, target)
    return Path(given) if wkey == choice else _witness_default_root(wkey, target)
  return _witness_default_root(wkey, target)


def _witness_root(target: str, args: argparse.Namespace) -> Path:
  return _witness_root_for("flags_clear", target, args)


def _witness_binding_path(wkey: str, target: str) -> Path:
  return WITNESS_DIR / f"nativescalar_{wkey}.{target}.yaml"


def _witness_release_path(wkey: str, target: str) -> Path:
  return HERE / f"scenarios/nativescalar_{wkey}_{target}_release.yaml"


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
  except OSError as exc:
    return None, f"RELEASE_UNREADABLE:{exc.filename or release_path}"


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
  return cmd_verify(report, args, witnesses=False)


def _verify_witness_bindings(report: Report, wkey: str = "flags_clear") -> None:
  spec = WITNESS_SPECS[wkey]
  label, kernel_id = spec["label"], spec["kernel_id"]
  sealed = _yaml(_witness_binding_path(wkey, "c2"))
  c1 = _yaml(_witness_binding_path(wkey, "c1"))
  expected = copy.deepcopy(sealed)
  expected["target"]["context_count"] = 1
  drift = _differences(c1, expected)
  report.check(
    not drift,
    f"the C1 {label} binding differs from the C2 binding only in target.context_count",
    f"differing fields {drift}",
  )
  for target in TARGETS:
    binding = _yaml(_witness_binding_path(wkey, target))
    try:
      kernel = skb.kernel_spec(binding)
      code = None
    except skb.MeasureError as exc:
      kernel, code = None, exc.code
    report.check(
      code is None
      and kernel is not None
      and (kernel["kernel_id"], kernel["kernel_version"]) == (kernel_id, 1),
      f"{target}: the {label} binding selects the registered source",
      f"got {code}",
    )
    report.check(
      binding["target"]["context_count"] == _yaml(CONFIG[target])["constraints"]["context_count"],
      f"{target}: the {label} binding context_count equals the config's",
    )


def cmd_witness(report: Report, args: argparse.Namespace) -> int:
  """Build target-specific witness packages into their canonical witness roots."""
  choice = getattr(args, "witness", None) or "flags_clear"
  selected = WITNESS_NAMES if choice == "all" else (choice,)
  for wkey in selected:
    _verify_witness_bindings(report, wkey)
  if report.failures:
    return 1
  all_commands: dict[str, dict[str, list[str]]] = {}
  all_receipts: dict[str, dict[str, Any]] = {}
  for wkey in selected:
    spec = WITNESS_SPECS[wkey]
    label = spec["label"]
    roots = {target: _witness_root_for(wkey, target, args) for target in TARGETS}
    commands: dict[str, list[str]] = {}
    for target in TARGETS:
      root = roots[target]
      if not report.check(
        _fresh(root), f"{wkey} {target}: --out is fresh", f"{root} already holds a build"
      ):
        continue
      root.parent.mkdir(parents=True, exist_ok=True)
      stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
      prefix = "flags" if wkey == "flags_clear" else wkey
      log = root.parent / "logs" / f"{prefix}-package-{target}-{stamp}.log"
      log.parent.mkdir(parents=True, exist_ok=True)
      command = [
        "bash",
        _rel(H / "scripts/cn.sh"),
        "package",
        "--binding",
        _rel(_witness_binding_path(wkey, target)),
        "--config",
        _rel(CONFIG[target]),
        "--out",
        str(root),
      ]
      commands[target] = command
      proc = subprocess.run(command, cwd=REPO, capture_output=True, text=True, check=False)
      log.write_text(f"$ {' '.join(command)}\nexit {proc.returncode}\n{proc.stdout}{proc.stderr}")
      report.check(
        proc.returncode == 0, f"{target}: cn package {label}", f"exit {proc.returncode}, log {log}"
      )
    if report.failures:
      return 1
    all_commands[wkey] = commands
    all_receipts[wkey] = {target: _witness_receipt(roots[target]) for target in TARGETS}
    unpinned = [target for target in TARGETS if not _witness_release_path(wkey, target).is_file()]
    if unpinned:
      report.note(
        f"{wkey}: release pins not present for "
        + ", ".join(unpinned)
        + "; author the per-target release documents"
      )
    else:
      _verify_witnesses(report, roots, wkey)
  if args.receipt:
    path = Path(args.receipt)
    path.parent.mkdir(parents=True, exist_ok=True)
    if selected == ("flags_clear",):
      payload: dict[str, Any] = {
        "schema": "cn_c041_flags_release_receipt/v1",
        "commands": [" ".join(cmd) for cmd in all_commands["flags_clear"].values()],
        "targets": all_receipts["flags_clear"],
        "release_scenarios": {
          target: _rel(_witness_release_path("flags_clear", target)) for target in TARGETS
        },
      }
    elif len(selected) == 1:
      only = selected[0]
      payload = {
        "schema": "cn_c041_witness_release_receipt/v1",
        "witness": only,
        "commands": [" ".join(cmd) for cmd in all_commands[only].values()],
        "targets": all_receipts[only],
        "release_scenarios": {target: _rel(_witness_release_path(only, target)) for target in TARGETS},
      }
    else:
      payload = {
        "schema": "cn_c041_witness_release_receipt/v1",
        "witnesses": {
          wkey: {
            "commands": [" ".join(cmd) for cmd in all_commands[wkey].values()],
            "targets": all_receipts[wkey],
            "release_scenarios": {
              target: _rel(_witness_release_path(wkey, target)) for target in TARGETS
            },
          }
          for wkey in selected
        },
      }
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    report.note(f"receipt: {_rel(path)}")
  _verify_scenes(report)
  return report.exit_code()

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


FLAGSCLR = skb.KERNEL_SOURCES["nativescalar_flags_clear"]
FLAGSCLR_TEXT = 4 * FLAGSCLR["retire_count"]
FLAGSCLR_CASES = {"c1": "flags_clear_slot_a", "c2": "ab_flags_clear_dual_context"}


def _source_digest_for(stem: str) -> str:
  """The exact provenance map the builder writes: the committed source and both committed link scripts."""
  entry = skb.KERNEL_SOURCES[stem]
  files = {entry["source"].name: _sha(entry["source"].read_bytes())}
  for slot in SLOTS:
    script = entry["link_scripts"] / f"slot_{slot.lower()}.ld"
    files[script.name] = _sha(script.read_bytes())
  return _sha(json.dumps(files, sort_keys=True).encode())


def _flags_source_digest() -> str:
  return _source_digest_for("nativescalar_flags_clear")


def _witness_receipt(root: Path) -> dict[str, Any]:
  """The publication identity of one witness package root, from its own sealed freeze."""
  freeze_path = root / "slot_freeze.json"
  freeze = json.loads(freeze_path.read_text())
  packages = freeze["packages"]
  return {
    "root": _rel(root),
    "kernel": freeze["kernel"],
    "kernel_id": freeze["kernel_id"],
    "kernel_version": freeze["kernel_version"],
    "freeze_sha256": freeze_digest(freeze),
    "slot_freeze_sha256": _sha(freeze_path.read_bytes()),
    "package_hash": {slot: packages[slot]["package_hash"] for slot in SLOTS},
    "image_sha256": {slot: packages[slot]["image_sha256"] for slot in SLOTS},
    "text_bytes": {row["name"]: row["text_bytes"] for row in freeze["slots"]},
  }


def _owner_expected_output_and_retires(kernel_id: str, input_data: bytes) -> tuple[bytes, int]:
  if kernel_id == "K-SCALAR-ISA":
    return struct.pack("<8i", *skb.ISA_GOLDEN_VALUES), 86
  if kernel_id == "K-SCALAR-REDIRECT":
    lane0 = int.from_bytes(input_data[0:4], "little", signed=True)
    delta, retires = (7, 38) if lane0 == 1 else (111, 39)
  else:
    delta = 7
    retires = 41 if kernel_id == "K-SCALAR-FLAGSCLR" else SEALED_INSTRUCTIONS
  lanes = [
    (int.from_bytes(input_data[4 * i : 4 * i + 4], "little", signed=True) + delta) % 2**32
    for i in range(len(input_data) // 4)
  ]
  return b"".join(lane.to_bytes(4, "little") for lane in lanes), retires


def _verify_witness_package(
  report: Report, target: str, slot: str, package: Any, wkey: str = "flags_clear"
) -> None:
  spec = WITNESS_SPECS[wkey]
  label, stem, kernel_id = spec["label"], spec["stem"], spec["kernel_id"]
  words = spec["instruction_words"]
  text_bytes = 4 * words
  entry = package.view["binding_manifest"]["kernels"][0]
  report.check(
    (entry.get("kernel_id"), entry.get("kernel_version")) == (kernel_id, 1),
    f"{target} slot {slot}: the package is {kernel_id} v1",
    f"got {entry.get('kernel_id')} v{entry.get('kernel_version')}",
  )
  report.check(
    package.view["image"]["provenance"]["source_sha256"] == _source_digest_for(stem),
    f"{target} slot {slot}: provenance is the authentic {label} source + link scripts",
  )
  report.check(
    package.view["image"]["text_bytes"] == text_bytes and len(package.text) == text_bytes,
    f"{target} slot {slot}: text is {text_bytes} bytes ({words} words)",
    f"package {package.view['image']['text_bytes']}, loaded {len(package.text)}",
  )
  views = {view["handle"]: (side, view) for side in ("ins", "outs") for view in entry[side]}
  report.check(
    all(
      views[desc["handle"]][1]["permission"] == ("r" if desc["direction"] == "l2_to_frame" else "w")
      for desc in entry["launch_descriptors"]
    ),
    f"{target} slot {slot}: load sources are read-only and store targets writable",
  )
  add7 = ROOT[target] / slot / "image.elf"
  if add7.is_file():
    report.check(
      _sha(add7.read_bytes()) != package.view["image"]["bytes_sha256"],
      f"{target} slot {slot}: the {label} image is not the ADD7 image",
    )


def _verify_witnesses(
  report: Report, roots: dict[str, Path], wkey: str = "flags_clear"
) -> dict[str, Any]:
  """Verify one witness build and its per-target release pins. Never substitutes for the Loader."""
  spec = WITNESS_SPECS[wkey]
  label, stem, kernel_id = spec["label"], spec["stem"], spec["kernel_id"]
  text_bytes = 4 * spec["instruction_words"]
  expected_in = tuple(range(1, 9))
  expected_out = spec["golden_out"]
  missing = [target for target in TARGETS if not (roots[target] / "slot_freeze.json").is_file()]
  if missing:
    for target in missing:
      report.skip(f"{target}: sealed {label} packages at {roots[target]}", "run `witness` first")
    return {}
  receipts: dict[str, Any] = {}
  for target in TARGETS:
    scenario_path, root = _witness_release_path(wkey, target), roots[target]
    release, code = _load(scenario_path, root, CONFIG[target])
    if not report.check(code is None, f"{target}: the Loader accepts the {label} release", code or ""):
      continue
    receipt = _witness_receipt(root)
    receipts[target] = receipt
    report.check(
      (receipt["kernel"], receipt["kernel_id"], receipt["kernel_version"]) == (stem, kernel_id, 1),
      f"{target}: the freeze carries the {label} identity",
      f"got {receipt['kernel']}/{receipt['kernel_id']} v{receipt['kernel_version']}",
    )
    report.check(
      receipt["text_bytes"] == {"A": text_bytes, "B": text_bytes},
      f"{target}: both slots hold the {text_bytes}-byte {label} image",
      f"got {receipt['text_bytes']}",
    )
    freeze_doc = json.loads((root / "slot_freeze.json").read_text())
    if wkey == "fetch_redirect":
      cf = freeze_doc.get("control_flow", {})
      report.check(
        cf.get("kind") == "single_forward_beq"
        and cf.get("paths", {}).get("taken", {}).get("retire_count") == 38
        and cf.get("paths", {}).get("not_taken", {}).get("retire_count") == 39,
        f"{target}: the {label} freeze records taken=38 and not_taken=39 paths",
        f"got {cf}",
      )
    else:
      report.check(
        "control_flow" not in freeze_doc,
        f"{target}: straight-line {label} freeze omits control_flow",
      )
    scenario = _yaml(scenario_path)
    pins = scenario.get("release", {})
    report.check(
      pins.get("freeze_sha256") == receipt["freeze_sha256"],
      f"{target}: the release scenario pins the {label} freeze digest",
      ""
      if pins.get("freeze_sha256") == receipt["freeze_sha256"]
      else f"{pins.get('freeze_sha256')} != {receipt['freeze_sha256']}",
    )
    report.check(
      pins.get("image_sha256") == receipt["image_sha256"],
      f"{target}: the release scenario pins both {label} image digests",
    )
    for slot in SLOTS:
      slot_spec = scenario.get("slots", {}).get(slot, {})
      report.check(
        slot_spec.get("package") == f"{slot}/package.json"
        and slot_spec.get("package_hash") == receipt["package_hash"][slot]
        and slot_spec.get("hbm_iova") == (0x300000 if slot == "A" else 0x301000),
        f"{target} slot {slot}: the release scenario pins this exact package",
        f"got {slot_spec}",
      )
      _verify_witness_package(report, target, slot, release.packages[slot], wkey)
    for name in ("golden_input.bin", "golden_output.bin"):
      report.check(
        (root / name).is_file(), f"{target}: the {spec['golden_desc']} golden {name} is published"
      )
    if (root / "golden_input.bin").is_file() and (root / "golden_output.bin").is_file():
      golden_in = struct.unpack("<8i", (root / "golden_input.bin").read_bytes())
      golden_out = struct.unpack("<8i", (root / "golden_output.bin").read_bytes())
      report.check(
        golden_in == expected_in and golden_out == expected_out,
        f"{target}: the published goldens are {spec['golden_desc']} for 1..8",
        f"got {golden_in} -> {golden_out}",
      )
    canonical = (REPO / _witness_default_root(wkey, target)).resolve()
    if root.resolve() == canonical:
      scene = _yaml(SCENES[target])
      raw = next(case for case in scene["cases"] if case["name"] == spec["cases"][target])
      binding_path = _witness_binding_path(wkey, target)
      report.check(
        raw.get("package_root") == _rel(root) and raw.get("binding") == _rel(binding_path),
        f"{target}: the canonical scene selects this {label} build and binding",
      )
      if wkey == "flags_clear" or raw.get("status") == "ready":
        report.check(
          raw.get("status") == "ready" and "blocked_reason" not in raw,
          f"{target}: the canonical scene reports the {label} case ready",
          f"status {raw.get('status')} reason {raw.get('blocked_reason')}",
        )
        report.check(
          raw.get("release_scenario") == _rel(scenario_path),
          f"{target}: the canonical scene selects its own target release document",
          f"got {raw.get('release_scenario')}",
        )
        if wkey == "fetch_redirect":
          expected_owner_retires = [
            38 if (owner.get("input", {}).get("values_i32") or [0])[0] == 1 else 39
            for owner in raw.get("owners", [])
          ]
          actual_owner_retires = [
            owner.get("retire_records") for owner in raw.get("expect", {}).get("per_owner", [])
          ]
          report.check(
            actual_owner_retires == expected_owner_retires,
            f"{target}: every {label} owner declares its path retirements {expected_owner_retires}",
            f"got {actual_owner_retires}",
          )
        else:
          wanted_retires = skb.KERNEL_SOURCES[stem]["retire_count"]
          report.check(
            all(
              owner.get("retire_records") == wanted_retires
              for owner in raw.get("expect", {}).get("per_owner", [])
            ),
            f"{target}: every {label} owner declares {wanted_retires} retirements",
          )
      else:
        report.note(f"{target}: canonical scene case {raw['name']} status is {raw.get('status')}")
  other = {"c1": "c2", "c2": "c1"}
  for target in TARGETS:
    _, code = _load(_witness_release_path(wkey, other[target]), roots[other[target]], CONFIG[target])
    report.check(
      code == "TARGET_MISMATCH",
      f"the {target} target refuses the {other[target]} {label} release",
      f"got {code}",
    )
  if len(receipts) == len(TARGETS):
    for slot in SLOTS:
      first = (roots["c1"] / slot / "image.elf").read_bytes()
      second = (roots["c2"] / slot / "image.elf").read_bytes()
      report.check(
        first == second, f"{label} slot {slot}: the C1 and C2 linked images are byte-identical"
      )
    first = json.loads((roots["c1"] / "slot_freeze.json").read_text())
    second = json.loads((roots["c2"] / "slot_freeze.json").read_text())
    drift = set(_differences(first, second))
    report.check(
      drift <= CONTEXT_DEPENDENT_FREEZE_FIELDS,
      f"the C1 and C2 {label} freezes differ only in the context-dependent fields",
      f"unexpected {sorted(drift - CONTEXT_DEPENDENT_FREEZE_FIELDS)}; actual {sorted(drift)}",
    )
  return receipts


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
  try:
    kernel_id = skb.kernel_spec(_yaml(REPO / case.binding))["kernel_id"]
  except skb.MeasureError:
    kernel_id = skb.KERNEL_ID
  owner_retires: list[int] = []
  for owner in case.owners:
    expected, retires = _owner_expected_output_and_retires(kernel_id, owner.input.data)
    owner_retires.append(retires)
    report.check(
      expected == owner.output.data,
      f"{case.name}: owner ctx{owner.ctx_slot} output matches the {kernel_id} expectation",
    )
  total = case.expect.get("retire_records")
  per_owner = case.expect.get("per_owner") or []
  if per_owner:
    actual_per_owner = [owner.get("retire_records") for owner in per_owner]
    report.check(
      actual_per_owner == owner_retires and total == sum(owner_retires),
      f"{case.name}: retire_records matches {owner_retires} per dispatched owner",
      f"got total {total}, per-owner {actual_per_owner}",
    )
  else:
    report.check(
      total == sum(owner_retires),
      f"{case.name}: retire_records matches {sum(owner_retires)}",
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


def _selected_verify_witnesses(args: argparse.Namespace) -> tuple[str, ...]:
  choice = getattr(args, "witness", None)
  if choice == "all":
    return WITNESS_NAMES
  if choice in WITNESS_NAMES:
    return (choice,)
  if any(getattr(args, f"witness_{target}_root", None) for target in TARGETS):
    return ("flags_clear",)
  active = ["flags_clear"]
  for wkey in ("fetch_redirect", "isa_subset"):
    has_releases = all(_witness_release_path(wkey, target).is_file() for target in TARGETS)
    ready_in_scene = any(
      case.get("name") == WITNESS_SPECS[wkey]["cases"][target] and case.get("status") == "ready"
      for target in TARGETS
      for case in _yaml(SCENES[target]).get("cases", [])
    )
    if has_releases or ready_in_scene:
      active.append(wkey)
  return tuple(active)


def cmd_verify(report: Report, args: argparse.Namespace, *, witnesses: bool = True) -> int:
  cmd_binding(report, args)
  if witnesses:
    for wkey in _selected_verify_witnesses(args):
      _verify_witnesses(
        report, {target: _witness_root_for(wkey, target, args) for target in TARGETS}, wkey
      )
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
    shutil.copyfile(source, staged / source.name)
    for script in ("slot_a.ld", "slot_b.ld"):
      shutil.copyfile(SEALED_KERNEL / script, staged / script)
    elf_path, _, sections = skb._build_slot(
      slots[0], staged, Path(tmp) / "out", source_file=staged / source.name, link_scripts=staged
    )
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
    report.skip("registry diagnostic", f"no sealed ADD7 package at {package_json} to relabel")
  declared = {case["name"]: case["expect"] for case in _yaml(SCENES["c1"])["cases"]}
  for witness in WITNESSES:
    name = witness["name"]
    wkey = name.removeprefix("nativescalar_")
    label = WITNESS_SPECS[wkey]["label"]
    source, binding = WITNESS_DIR / f"{name}.S", WITNESS_DIR / f"{name}.c2.yaml"
    report.check(source.is_file() and binding.is_file(), f"{name}: source and binding exist")
    try:
      prepared = skb.plan(binding, config)
      code = None
    except mk.MeasureError as exc:
      prepared, code = None, exc.code
    if witness["buildable"]:
      report.check(
        code is None
        and prepared is not None
        and (prepared["kernel"]["kernel_id"], prepared["kernel"]["kernel_version"])
        == (witness["kernel_id"], 1),
        f"{name}: the registered builder selects its authentic identity/source",
        f"got {code}",
      )
      witness_package_path = _witness_default_root(wkey, "c2") / "A/package.json"
      witness_package = (
        json.loads(witness_package_path.read_text()) if witness_package_path.is_file() else None
      )
      if witness_package is None:
        report.skip(
          f"{name}: registry acceptance", f"no sealed {label} package at {witness_package_path}"
        )
      else:
        try:
          validate_package(witness_package)
          refusal = None
        except PackageError as exc:
          refusal = str(exc.code)
        report.check(
          refusal is None
          and witness_package["binding_manifest"]["kernels"][0]["kernel_id"] == witness["kernel_id"],
          f"{name}: the registry admits its built package",
          f"got {refusal}",
        )
    else:
      report.check(
        code == "BAD_BINDING", f"{name}: the frozen builder refuses the identity", f"got {code}"
      )
      if sealed_package is not None:
        refusal = _registry_refusal(sealed_package, validate_package, witness["kernel_id"])
        report.check(
          refusal == "UNREGISTERED_KERNEL",
          f"{name}: registry rejects the kernel identity",
          f"got {refusal}",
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
      if witness["buildable"]:
        report.note(f"{name}: the registered identity, source and build are ready")
      else:
        report.note(f"{name}: only the kernel identity and the sealed registry refuse this image")
    else:
      report.check(bool(refusals), f"{name}: words outside the frozen decode subset", str(refusals[:6]))
      if prepared is not None:
        try:
          skb.audit(
            body,
            0,
            prepared["descriptors"],
            prepared["expected"],
            csrs,
            prepared["binding"]["manifest_kernel"]["clobber"],
            allow_branch=(prepared["kernel"].get("control_flow") == "single_forward_beq"),
            allow_isa_subset=bool(prepared["kernel"].get("isa_subset")),
          )
          w_audited = None
        except mk.MeasureError as exc:
          w_audited = f"{exc.code}: {exc}"
        report.check(
          w_audited is None,
          f"{name}: passes its registered witness audit",
          str(w_audited or ""),
        )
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
  for name in ("packages", "verify", "diagnose", "witness"):
    sub = commands.add_parser(name)
    sub.add_argument("--c1-root", help="override the C1 package root (default: the scene root)")
    sub.add_argument("--c2-root", help="override the C2 package root (default: the scene root)")
    if name in ("verify", "witness"):
      sub.add_argument(
        "--witness",
        choices=WITNESS_CHOICES,
        default="flags_clear" if name == "witness" else None,
        help="witness kernel to build or verify (default: flags_clear for witness, active set for verify)",
      )
      sub.add_argument(
        "--witness-c1-root", help="override the C1 witness root (default: the witness scene root)"
      )
      sub.add_argument(
        "--witness-c2-root", help="override the C2 witness root (default: the witness scene root)"
      )
    if name == "diagnose":
      sub.add_argument("--assemble", action="store_true", help="also link each witness and decode it")
      sub.add_argument("--package-json", help="a sealed package.json to relabel for the registry check")
    if name == "witness":
      sub.add_argument("--receipt", help="write the witness release receipt JSON here")
    handlers[name] = {
      "packages": cmd_packages,
      "verify": cmd_verify,
      "diagnose": cmd_diagnose,
      "witness": cmd_witness,
    }[name]
  args = parser.parse_args()
  report = Report()
  code = handlers[args.command](report, args)
  print("\n".join(report.lines))
  print(f"native_fixture_prepare {args.command}: {report.failures} failed, {report.skipped} skipped")
  return code


if __name__ == "__main__":
  raise SystemExit(main())
