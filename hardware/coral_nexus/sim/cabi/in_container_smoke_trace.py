#!/usr/bin/env python3
"""In-container traced replay of the C040e positive smoke.

Invokes the exact production CLI path (`pipeline_validator.cli.main` with the smoke
arguments) inside the xdsl-enabled cosim venv, with RtlTileBackend.send / pop_inbound
monkeypatched to log every boundary frame (channel, type, seq, payload_words, first
payload words). When the run faults, the frames immediately before the fault expose
the exact bytes the install service rejected.

Runs inside `coral-nexus-builder:c002` with the venv python; argv: repo_root out_dir
followed by the exact cosim CLI arguments.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path


def _jsonable(v):
  if isinstance(v, bool):
    return v
  if isinstance(v, int):
    return hex(v)
  if isinstance(v, (bytes, bytearray)):
    return "bytes:" + bytes(v).hex()[:64]
  if isinstance(v, (list, tuple)):
    return [_jsonable(x) for x in v]
  return str(v) if not isinstance(v, str) else v


def main() -> int:
  repo_root = Path(sys.argv[1])
  out_dir = Path(sys.argv[2])
  sys.path.insert(0, str(repo_root))

  from pipeline_validator.cosim.rtl_backend import RtlTileBackend

  log: list[dict[str, object]] = []

  orig_send = RtlTileBackend.send

  def traced_send(self, msg):
    header = orig_send(self, msg)
    words = [int.from_bytes(header[i * 8 : (i + 1) * 8], "little") for i in range(len(header) // 8)]
    log.append(
      {
        "dir": "G2T",
        "channel": msg.channel,
        "type": msg.message_type,
        "seq": int(msg.message_seq),
        "word1_pwords": words[1] if len(words) > 1 else None,
        "nwords_header": len(words),
        "blob_len": len(msg.payload) if msg.payload else 0,
        "payload_head": [hex(w) for w in words[4:8]],
        "fields": {k: _jsonable(v) for k, v in sorted(msg.fields.items())},
      }
    )
    return header

  orig_pop = RtlTileBackend.pop_inbound

  def traced_pop(self):
    msg = orig_pop(self)
    if msg is not None:
      log.append(
        {
          "dir": "T2G",
          "channel": msg.channel,
          "type": msg.message_type,
          "seq": int(msg.message_seq),
          "blob_len": len(msg.payload) if msg.payload else 0,
          "fields": {k: _jsonable(v) for k, v in sorted(msg.fields.items())},
        }
      )
    return msg

  RtlTileBackend.send = traced_send  # type: ignore[method-assign]
  RtlTileBackend.pop_inbound = traced_pop  # type: ignore[method-assign]

  orig_step = RtlTileBackend.step

  def traced_step(self, cycle, *, freeze_new_work=False):
    orig_step(self, cycle, freeze_new_work=freeze_new_work)
    while self.poll_retirement():
      ret = self.pop_retirement()
      if ret is not None:
        log.append(
          {
            "dir": "RETIRE",
            "lane": ret.lane,
            "edge": ret.edge_ordinal,
            "words": [hex(w) for w in ret.words],
          }
        )

  RtlTileBackend.step = traced_step  # type: ignore[method-assign]

  sys.argv = ["pipeline_validator", *sys.argv[3:]]
  from pipeline_validator.cli import main as cli_main

  rc = 1
  error = None
  try:
    rc = int(cli_main())
  except SystemExit as exc:
    rc = int(exc.code or 0)
  except Exception:
    import traceback

    error = traceback.format_exc()
  out_dir.mkdir(parents=True, exist_ok=True)
  (out_dir / "smoke_trace.json").write_text(
    json.dumps({"rc": rc, "error": error, "frames": log}, indent=2) + "\n"
  )
  print(f"trace written: rc={rc} frames={len(log)}")
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
