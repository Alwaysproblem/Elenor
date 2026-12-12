"""Bind a multi execution receipt to the current materializer inputs, not just filenames."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from .sources_tool import MANIFEST_SCHEMA, load_yaml_limited, parse_series


def source_receipt(root: Path, manifest: dict[str, Any]) -> str:
  """Check the lock and complete source inventory, then hash the exact inputs.

  This does not visit Bazel output directories, nor require the submodule or
  a writable checkout during cosimulation. Upstream content is bound via the
  archive digest that the materializer verifies before applying the overlay.
  """
  lock_rel = "hardware/coral_nexus/env/sources.lock"
  lock = json.loads((root / lock_rel).read_bytes())
  archive = next(row["archive_sha256"] for row in lock["sources"] if row["name"] == "coralnpu")
  overlay = root / lock["overlay"]
  series = root / lock["patches"]["series"]
  entries = load_yaml_limited(overlay)["entries"]
  patches = parse_series(series)
  if not isinstance(manifest, dict):
    raise ValueError("expected a materialization manifest object")
  tree = manifest.get("work_tree_digest", "")
  if (
    manifest.get("schema") != MANIFEST_SCHEMA
    or manifest.get("lock") != lock_rel
    or manifest.get("sources") != {"coralnpu": {"archive_sha256": archive}}
    or manifest.get("overlay_applied") != sorted(f"{e['source']}:{e['dst']}" for e in entries)
    or manifest.get("patches_applied") != sorted(f"{source}:{path}" for source, path in patches)
    or not isinstance(tree, str)
    or len(tree) != 64
    or any(c not in "0123456789abcdef" for c in tree)
  ):
    raise ValueError("materialization does not cover the current locked CU sources")
  paths = [root / lock_rel, overlay, series]
  paths.extend(root / entry["src"] for entry in entries)
  paths.extend(series.parent / path for _, path in patches)
  digest = hashlib.sha256(bytes.fromhex(tree))
  for path in paths:
    digest.update(path.relative_to(root).as_posix().encode() + b"\0")
    with path.open("rb") as stream:
      digest.update(hashlib.file_digest(stream, "sha256").digest())
  return digest.hexdigest()
