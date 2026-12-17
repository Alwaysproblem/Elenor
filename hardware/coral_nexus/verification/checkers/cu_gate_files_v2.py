"""Strict evidence references for the read-only v2 gate; never resolve a command supplied by a run."""

from __future__ import annotations

import hashlib
import re
import stat
from pathlib import Path, PurePosixPath
from typing import Any

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from pipeline_validator.cosim.cu_capture import file_sha256
from pipeline_validator.package import PackageError, parse_strict
from pipeline_validator.package.binding_ir import canonical


def json_object(path: Path) -> dict[str, Any]:
  try:
    value = parse_strict(path.read_text(encoding="utf-8"))
  except OSError as exc:
    raise CaptureError("INCOMPLETE", f"unreadable evidence: {path.name}") from exc
  except (PackageError, ValueError, RecursionError) as exc:
    raise CaptureError("input_error", f"invalid JSON: {path.name}") from exc
  if not isinstance(value, dict):
    raise CaptureError("input_error", f"expected object: {path.name}")
  return value


def sha(path: Path) -> str:
  try:
    return file_sha256(path)
  except OSError as exc:
    raise CaptureError("INCOMPLETE", f"missing evidence: {path.name}") from exc


def digest(value: object) -> str:
  try:
    return hashlib.sha256(canonical(value)).hexdigest()
  except (PackageError, TypeError, RecursionError) as exc:
    raise CaptureError("input_error", "non-canonical evidence value") from exc


def fields(obj: object, expected: set[str], label: str) -> dict[str, Any]:
  if not isinstance(obj, dict) or obj.keys() != expected:
    raise CaptureError("input_error", f"missing or unknown {label} fields")
  return obj


def hex_id(value: object, label: str, size: int = 64) -> str:
  if not (
    isinstance(value, str) and len(value) == size and value.strip("0") and re.fullmatch("[a-f0-9]+", value)
  ):
    raise CaptureError("input_error", f"invalid {label}")
  return value


def resolve(root: Path, rel: str) -> Path:
  if not isinstance(rel, str) or not rel or "\\" in rel or "\x00" in rel:
    raise CaptureError("input_error", "invalid evidence path")
  relative = PurePosixPath(rel)
  if relative.is_absolute() or not relative.parts or str(relative) != rel or ".." in relative.parts:
    raise CaptureError("input_error", f"not a canonical relative path: {rel!r}")
  path = root
  try:
    for part in relative.parts:
      path /= part
      mode = path.lstat().st_mode
      if stat.S_ISLNK(mode):
        raise CaptureError("input_error", f"symlink in evidence path: {rel}")
    if not stat.S_ISREG(mode):
      raise CaptureError("input_error", f"not a regular evidence file: {rel}")
  except OSError as exc:
    raise CaptureError("INCOMPLETE", f"missing evidence: {rel}") from exc
  return path


def ref(root: Path, obj: object) -> Path:
  token = fields(obj, {"path", "sha256"}, "reference")
  pin = hex_id(token["sha256"], "evidence digest")
  path = resolve(root, token["path"])
  if sha(path) != pin:
    raise CaptureError("input_error", f"digest mismatch: {token['path']}")
  return path


def diagnostic_digests(folder: Path, names: set[str], label: str) -> dict[str, str]:
  """Hash exactly the expected pair, including any explicitly requested diagnostic streams."""
  if any((p / "incomplete.json").exists() for p in (folder, folder / "normal", folder / "passive")):
    raise CaptureError("INCOMPLETE", f"incomplete {label} capture")
  hashes = {}
  seen: set[tuple[int, int]] = set()
  for name in sorted(names):
    file = resolve(folder, name)
    info = file.stat()
    identity = (info.st_dev, info.st_ino)
    if identity in seen:
      raise CaptureError("input_error", f"aliased raw sample: {name}")
    seen.add(identity)
    hashes[name] = sha(file)
  for file in folder.rglob("*"):
    if file.is_symlink() or (not file.is_dir() and file.relative_to(folder).as_posix() not in hashes):
      raise CaptureError("input_error", f"unexpected file or probe in {label} pair")
  return hashes
