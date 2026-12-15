"""Extract the exact per-reservation guard used by the production interval fold."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path


def project(source: bytes) -> bytes:
  # The leaf has no parameters, includes, clock, or environment specializations.
  start = b"module cu_interval_guard("
  if source.count(start) != 1 or not re.search(rb"\bcu_interval_guard\s+u_guard\s*\(", source):
    raise ValueError("expected a unique production guard and its instance")
  begin = source.index(start)
  end = source.index(b"endmodule", begin) + len(b"endmodule")
  body = source[begin:end]
  if b"`" in body or body.count(b"module ") != 1:
    raise ValueError("guard must be self-contained")
  return body + b"\n"


if __name__ == "__main__":
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("source", type=Path)
  parser.add_argument("out", type=Path)
  args = parser.parse_args()
  raw = args.source.read_bytes()
  leaf = project(raw)
  with args.out.open("xb") as stream:
    stream.write(leaf)
  print(json.dumps({
    "source_sha256": hashlib.sha256(raw).hexdigest(),
    "projected_sha256": hashlib.sha256(leaf).hexdigest(),
  }))
