#!/usr/bin/env python3
"""In-container diagnosis of the C040e smoke install-time STREAM_PROTOCOL_ERROR.

Drives the real oneTile through the same RtlTileBackend machinery as the smoke,
but logs every G2T frame words (type / payload_words / seq / first payload words)
per channel and every T2G frame received, so the exact frame whose shape trips
the install service's validation is visible.

Runs inside `coral-nexus-builder:c002`; argv: repo_root so_path out_dir.
"""
from __future__ import annotations

import json
import sys
import types
from pathlib import Path


def _bootstrap_cosim_package(repo_root: Path) -> None:
  """Load pipeline_validator.cosim * without triggering pipeline_validator/__init__.py (xdsl)."""
  pv_pkg = types.ModuleType("pipeline_validator")
  pv_pkg.__path__ = [str(repo_root / "pipeline_validator")]
  sys.modules["pipeline_validator"] = pv_pkg
  cosim_pkg = types.ModuleType("pipeline_validator.cosim")
  cosim_pkg.__path__ = [str(repo_root / "pipeline_validator/cosim")]
  sys.modules["pipeline_validator.cosim"] = cosim_pkg


def main() -> int:
  repo_root = Path(sys.argv[1])
  so_path = Path(sys.argv[2])
  out_dir = Path(sys.argv[3])
  _bootstrap_cosim_package(repo_root)
  import pipeline_validator.cosim.abi as cn_abi
  from pipeline_validator.cosim import wire
  from pipeline_validator.cosim.rtl_backend import RtlTileBackend
  from pipeline_validator.cosim.tile_port import BoundaryMessage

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
        "word0": words[0] if words else None,
        "word1_pwords": words[1] if len(words) > 1 else None,
        "word2_seq": words[2] if len(words) > 2 else None,
        "word3_rsvd": words[3] if len(words) > 3 else None,
        "nwords": len(words),
        "payload4_8": [hex(w) for w in words[4:9]],
      }
    )
    return header

  RtlTileBackend.send = traced_send  # type: ignore[method-assign]

  # Reproduce the smoke's trusted setup: slot A (text_base 0x0), 144-byte text.
  import hashlib

  try:
    text = bytes.fromhex("")  # content does not matter for protocol shape
    # exact C038 text would be needed for digest pass; here we only want to know
    # which frame shape faults, so any bytes are fine - the digest fault would be
    # a LATER, different fault code (FC_INVALID_DESCRIPTOR at ST_HASH).
    text = bytes(144)
    setup = cn_abi.TrustedProgramSetup(
      program_id=1,
      version=1,
      package_hash=bytes(32),
      program_epoch=0,
      slot_address=0,
      text_base=0,
      text_bytes=144,
      text_sha256=hashlib.sha256(text).digest(),
      entry_pc=0,
    )
    backend = RtlTileBackend(0, library=so_path, setups=[setup], is_unit_stub=False)
    outcome = "clean"
    error = None
    try:
      for cycle in range(200):
        backend.step(cycle)
        if cycle == 5:
          # PROGRAM_INSTALL exactly as program_service drives it
          fields = {
            "program_id": 1,
            "version": 1,
            "epoch": 0,
            "slot": 0,
            "text_base": 0,
            "text_len": 144,
            "text_digest": int.from_bytes(hashlib.sha256(text).digest(), "little") & wire.MASK64,
          }
          try:
            backend.send(
              BoundaryMessage(
                message_type="PROGRAM_INSTALL",
                channel="PROGRAM",
                direction="G2T",
                fields=fields,
                message_seq=0,
              )
            )
          except Exception as exc:
            log.append({"dir": "send-error", "error": str(exc)})
    except Exception as exc:
      outcome = "raised"
      error = f"{type(exc).__name__}: {exc}"
    st = backend.abi.status()
    result = {
      "outcome": outcome,
      "error": error,
      "status": {
        "fatal_code": int(st.fatal_code),
        "proto_err": int(st.proto_err),
        "posedge_count": int(st.posedge_count),
        "message_seq_gap_seen": int(st.message_seq_gap_seen),
      },
      "frames": log,
    }
    backend.close()
  except Exception as exc:
    import traceback

    result = {
      "outcome": "harness-error",
      "error": f"{type(exc).__name__}: {exc}",
      "trace": traceback.format_exc(),
    }
  out_dir.mkdir(parents=True, exist_ok=True)
  (out_dir / "install_diag.json").write_text(json.dumps(result, indent=2) + "\n")
  print(json.dumps({k: result[k] for k in ("outcome", "error")}, indent=1))
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
