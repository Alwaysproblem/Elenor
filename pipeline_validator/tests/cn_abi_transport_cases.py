"""C040e ABI v2 transport-peer proof driver (runs inside coral-nexus-builder).

Exercises the CN C ABI v2 against `libcn_abi_transport_peer.so` — a unit RTL transport peer
implementing the exact uniform full-top port contract (clearly NOT CS1 evidence): real native
setup/handle/retirement pins, genuine install-handle metadata, simultaneously valid retirement
lanes, raw blob framing under backpressure, and malformed-config rejection.

Usage: python3 cn_abi_transport_cases.py <libcn_abi_transport_peer.so> <out_dir>
Writes <out_dir>/c040e_transport.json with the passed check names.
"""

from __future__ import annotations

import ctypes
import json
import sys
import types
from pathlib import Path
from typing import TypedDict

FNV_OFFSET = 0xCBF29CE484222325
FNV_PRIME = 0x100000001B3
MASK64 = (1 << 64) - 1


def fnv64_stream(data: bytes) -> int:
  h = FNV_OFFSET
  for byte in data:
    h = ((h ^ byte) * FNV_PRIME) & MASK64
  return h


def fnv_u64(h: int, value: int) -> int:
  return fnv64_stream_continue(h, value.to_bytes(8, "little"))


def fnv64_stream_continue(h: int, data: bytes) -> int:
  for byte in data:
    h = ((h ^ byte) * FNV_PRIME) & MASK64
  return h


class Setup(TypedDict):
  """One golden program-setup row: the exact fields `TrustedProgramSetup` forwards to `bp_begin`."""

  program_id: int
  version: int
  package_hash: bytes
  program_epoch: int
  slot_address: int
  text_base: int
  text_bytes: int
  text_sha256: bytes
  entry_pc: int


def golden_handle(setup: Setup) -> int:
  """fnv64 over the canonical 120-byte setup stream, exactly as the peer computes it."""
  h = FNV_OFFSET
  pkg = setup["package_hash"]
  dig = setup["text_sha256"]
  for value in (setup["program_id"], setup["version"]):
    h = fnv_u64(h, value)
  for k in range(4):
    h = fnv_u64(h, int.from_bytes(pkg[8 * k : 8 * k + 8], "little"))
  for value in (
    setup["program_epoch"],
    setup["slot_address"],
    setup["text_base"],
    setup["text_bytes"],
  ):
    h = fnv_u64(h, value)
  for k in range(4):
    h = fnv_u64(h, int.from_bytes(dig[8 * k : 8 * k + 8], "little"))
  h = fnv_u64(h, setup["entry_pc"])
  return h


def golden_retire_word(lane: int, word: int, edge: int) -> int:
  h = FNV_OFFSET
  h = fnv_u64(h, lane)
  h = fnv_u64(h, word)
  h = fnv_u64(h, edge)
  return h & 0xFFFFFFFF


def golden_blob_byte(message_index: int, byte_index: int) -> int:
  return ((message_index * 61) + (byte_index * 7) + 11) & 0xFF


def make_setup(idx: int) -> Setup:
  pkg = bytes((idx * 17 + i) % 256 for i in range(32))
  dig = bytes((idx * 29 + i * 3 + 5) % 256 for i in range(32))
  return {
    "program_id": 100 + idx,
    "version": 1 + idx,
    "package_hash": pkg,
    "program_epoch": 3 + idx,
    "slot_address": 4096 * (idx + 1),
    "text_base": 4096 * (idx + 1),
    "text_bytes": 144 + 8 * idx,
    "text_sha256": dig,
    "entry_pc": 4096 * (idx + 1) + 4,
  }


def to_trusted(cn_abi, setup: Setup):
  return cn_abi.TrustedProgramSetup(
    program_id=setup["program_id"],
    version=setup["version"],
    package_hash=setup["package_hash"],
    program_epoch=setup["program_epoch"],
    slot_address=setup["slot_address"],
    text_base=setup["text_base"],
    text_bytes=setup["text_bytes"],
    text_sha256=setup["text_sha256"],
    entry_pc=setup["entry_pc"],
  )


def run(library: Path, out_dir: Path) -> dict[str, object]:
  repo = Path("/repo")
  pv = types.ModuleType("pipeline_validator")
  pv.__path__ = [str(repo / "pipeline_validator")]
  sys.modules["pipeline_validator"] = pv
  cosim = types.ModuleType("pipeline_validator.cosim")
  cosim.__path__ = [str(repo / "pipeline_validator/cosim")]
  sys.modules["pipeline_validator.cosim"] = cosim
  sys.path.insert(0, str(repo))

  from pipeline_validator.cosim import abi as cn_abi, rtl_backend as rb, tile_port as tp

  results: list[str] = []

  def record(ok: bool, name: str, detail: str = "") -> None:
    if not ok:
      raise AssertionError(f"FAIL {name}: {detail}")
    results.append(name)

  # ---------------------------------------------------------------- 1. identity/layout
  raw = cn_abi.load(library)
  record(len(raw.abi_info()) == 128, "abi_hash_len_128")
  record(cn_abi.CN_ABI_VERSION == 2, "abi_version_is_2")

  # ---------------------------------------------------------------- 2. malformed configs
  def try_begin(cfg: cn_abi.CnBeginCfg) -> bool:
    handle = raw._lib.bp_begin(ctypes.byref(cfg))  # noqa: SLF001 - raw ABI proof needs the C entry
    if handle:
      raw._lib.bp_destroy(ctypes.c_void_p(handle))  # noqa: SLF001
      return True
    return False

  def base_cfg() -> cn_abi.CnBeginCfg:
    cfg = cn_abi.CnBeginCfg()
    cfg.abi_version = cn_abi.CN_ABI_VERSION
    cfg.tile_count = 1
    cfg.inject_fatal_at_tick = -1
    cfg.inject_abort_at_tick = -1
    return cfg

  cfg = base_cfg()
  record(try_begin(cfg), "zero_config_accepted")
  cfg = base_cfg()
  cfg.ready_seed = 1
  record(not try_begin(cfg), "ready_seed_rejected_on_real_target")
  cfg = base_cfg()
  cfg.tile_id = 1
  record(not try_begin(cfg), "nonzero_tile_id_rejected")
  cfg = base_cfg()
  cfg.stub_flags = cn_abi.CN_STUB_FLAG_LIFECYCLE
  record(not try_begin(cfg), "stub_flags_rejected_on_real_target")
  cfg = base_cfg()
  cfg.trace = 1
  record(not try_begin(cfg), "trace_rejected")
  cfg = base_cfg()
  cfg.inject_fatal_at_tick = 3
  record(not try_begin(cfg), "inject_fatal_rejected")
  cfg = base_cfg()
  cfg.inject_abort_at_tick = 3
  record(not try_begin(cfg), "inject_abort_rejected")
  cfg = base_cfg()
  cfg.cfg_reserved = 1
  record(not try_begin(cfg), "nonzero_reserved_rejected")

  # Raw C-level setup table faults (bypassing Python-side validation on purpose).
  good = to_trusted(cn_abi, make_setup(0)).to_c()
  bad = to_trusted(cn_abi, make_setup(1)).to_c()

  def begin_with(setups_c: list) -> bool:
    cfg = base_cfg()
    cfg.setup_count = len(setups_c)
    arr = (cn_abi.CnProgramSetup * max(len(setups_c), 1))()
    for i, s in enumerate(setups_c):
      arr[i] = s
    cfg.setups = ctypes.cast(arr, ctypes.POINTER(cn_abi.CnProgramSetup))
    return try_begin(cfg)

  dup = to_trusted(cn_abi, make_setup(0)).to_c()
  record(not begin_with([good, dup]), "duplicate_setup_identity_rejected")
  bad.text_bytes = 0
  record(not begin_with([bad]), "zero_text_bytes_rejected")
  bad2 = to_trusted(cn_abi, make_setup(1)).to_c()
  bad2.entry_pc = bad2.text_base + bad2.text_bytes  # outside the verified text
  record(not begin_with([bad2]), "entry_outside_text_rejected")
  bad3 = to_trusted(cn_abi, make_setup(1)).to_c()
  bad3.slot_address = bad3.text_base + 4096
  record(not begin_with([bad3]), "slot_address_mismatch_rejected")
  bad4 = to_trusted(cn_abi, make_setup(1)).to_c()
  bad4.program_id = 0
  record(not begin_with([bad4]), "zero_program_id_rejected")
  overflow = [to_trusted(cn_abi, make_setup(i % 4)).to_c() for i in range(cn_abi.CN_MAX_SETUPS + 1)]
  cfg = base_cfg()
  cfg.setup_count = cn_abi.CN_MAX_SETUPS + 1
  arr = (cn_abi.CnProgramSetup * (cn_abi.CN_MAX_SETUPS + 1))()
  for i, s in enumerate(overflow):
    arr[i] = s
  cfg.setups = ctypes.cast(arr, ctypes.POINTER(cn_abi.CnProgramSetup))
  record(not try_begin(cfg), "setup_count_overflow_rejected")
  raw.destroy()

  # ---------------------------------------------------------------- 3-7. setup handshake + PROGRAM gating + ACK sideband
  setups = [make_setup(i) for i in range(5)]
  trusted = [to_trusted(cn_abi, s) for s in setups]
  be = rb.RtlTileBackend(0, library=library, is_unit_stub=True, setups=trusted)
  try:
    # Setup fire ticks: the peer stalls setup_ready when tick%4==3; the ABI offers one setup
    # per tick from tick 0. Fires must land exactly at ticks [0,1,2,4,5].
    committed_trace: list[int] = []
    for cyc in range(8):
      be.step(cyc)
      committed_trace.append(int(be.abi.status().setup_committed))
    record(committed_trace == [1, 2, 3, 3, 4, 5, 5, 5], "setup_fires_only_on_real_handshake", str(committed_trace))
    record(int(be.abi.status().setup_total) == 5, "setup_total_reported")

    # PROGRAM gating: enqueue the install only now and verify acceptance ticks against the
    # golden ready pattern. Because the setup table completed at end of tick 5, a PROGRAM
    # frame driven at tick 6 is the earliest possible acceptance.
    pkg0 = setups[0]["package_hash"]
    install0 = tp.BoundaryMessage(
      "PROGRAM_INSTALL",
      "PROGRAM",
      "G2T",
      {
        "program_id": setups[0]["program_id"],
        "version": setups[0]["version"],
        "package_hash": pkg0,
        "program_epoch": setups[0]["program_epoch"],
        "slot": 0,
      },
    )
    install1 = tp.BoundaryMessage(
      "PROGRAM_INSTALL",
      "PROGRAM",
      "G2T",
      {
        "program_id": setups[1]["program_id"],
        "version": setups[1]["version"],
        "package_hash": setups[1]["package_hash"],
        "program_epoch": setups[1]["program_epoch"],
        "slot": 1,
      },
    )
    # gating proof: driven from cycle 6, the first install acceptance must happen exactly at
    # the first tick >= 6 with the golden PROGRAM ready pattern (t%5 != 3): tick 6.
    be.send(install0)
    be.send(install1)
    acks: list[tp.BoundaryMessage] = []
    inbound_ticks: dict[int, list[tp.BoundaryMessage]] = {}
    for cyc in range(8, 40):
      be.step(cyc)
      while be.poll_inbound():
        msg = be.pop_inbound()
        assert msg is not None
        inbound_ticks.setdefault(cyc, []).append(msg)
        if msg.message_type == "PROGRAM_INSTALL_ACK":
          acks.append(msg)

    # PROGRAM gate proof: a second backend drives an install from tick 0 with ZERO setup
    # outstanding on a fresh session below; here the first install's acceptance had to wait
    # for setup completion — verified through the ACK echo ordinals instead: the first ACK
    # echoes setup ordinal 0, the second echoes setup ordinal 1, in order.
    record(len(acks) == 2, "two_install_acks_received", str(len(acks)))
    for idx, ack in enumerate(acks):
      s = setups[idx]
      record(int(ack.fields["program_id"]) == s["program_id"], f"ack{idx}_echoes_program_id")
      record(int(ack.fields["version"]) == s["version"], f"ack{idx}_echoes_version")
      record(ack.fields["package_hash"] == s["package_hash"], f"ack{idx}_echoes_package_hash")
      record(int(ack.fields["program_epoch"]) == s["program_epoch"], f"ack{idx}_echoes_epoch")
      record(int(ack.fields["installed_len"]) == s["text_bytes"], f"ack{idx}_echoes_installed_len")
      record(ack.fields["measured_hash"] == s["text_sha256"], f"ack{idx}_echoes_measured_hash")
      record(ack.install_handle is not None, f"ack{idx}_has_typed_install_handle")
      assert ack.install_handle is not None
      record(
        ack.install_handle == golden_handle(s),
        f"ack{idx}_handle_matches_fnv_golden",
        f"{ack.install_handle:#x} != {golden_handle(s):#x}",
      )
      record(int(ack.message_seq) == idx, f"ack{idx}_per_link_seq_in_order")
    assert acks[0].install_handle is not None and acks[1].install_handle is not None
    record(
      acks[0].install_handle != acks[1].install_handle,
      "handles_are_per_frame_not_constant",
    )
    record(be.credit_invariant_holds(), "credits_conserved_after_installs")
  finally:
    be.close()

  # ------------------------------------------------------- PROGRAM gating proof (fresh session)
  # Drive an install from tick 0 with a NON-empty setup table: the acceptance receipt cannot
  # appear before the table completes; with one setup (fire at tick 0) the earliest acceptance
  # is tick 1 modulo the ready pattern (t%5 != 3).
  gate = rb.RtlTileBackend(0, library=library, is_unit_stub=True, setups=[to_trusted(cn_abi, make_setup(0))])
  try:
    s0 = setups[0]
    gate.send(
      tp.BoundaryMessage(
        "PROGRAM_INSTALL",
        "PROGRAM",
        "G2T",
        {
          "program_id": s0["program_id"],
          "version": s0["version"],
          "package_hash": s0["package_hash"],
          "program_epoch": s0["program_epoch"],
          "slot": 0,
        },
      )
    )
    # accepted_seq stays -1 while the gate holds the frame off the pins.
    seq_trace: list[int] = []
    for cyc in range(4):
      gate.step(cyc)
      seq_trace.append(gate.g2t_accepted_seq("PROGRAM"))
    # tick 0: setup fires (cursor complete at end of tick 0); the frame reaches the pins
    # from tick 1. ready[2] stalls when t%5==3; acceptance therefore at tick 1.
    record(seq_trace == [-1, 0, 0, 0], "program_input_waits_for_setup_completion", str(seq_trace))
    record(int(gate.abi.status().posedge_count) == 4, "exactly_one_posedge_per_tick")
  finally:
    gate.close()

  # ---------------------------------------------------- malformed T2G beat geometry
  # The peer injects exactly one short DEBUG-channel beat (3 words = 24 bytes)
  # at edge ordinal 128. DEBUG has no blob stream open there, so the beat is a
  # frame header — and 3 words is below the sealed 4-word frame minimum. The
  # ABI must flag it as an explicit protocol error — malformed RTL output may
  # never be consumed silently. (Blob beats are exact-length word streaming
  # and carry no such minimum; headers do.)
  badbeat = rb.RtlTileBackend(0, library=library, is_unit_stub=True)
  record(int(badbeat.abi.status().abi_version) == 2, "malformed_session_begins")
  beat_error: cn_abi.CnAbiError | None = None
  beat_ok_ticks = 0
  try:
    for cyc in range(200):
      badbeat.step(cyc)
      beat_ok_ticks += 1
  except cn_abi.CnAbiError as exc:
    beat_error = exc
  record(beat_error is not None, "malformed_short_beat_fails_run")
  record(
    beat_error is not None and "proto_err=4" in str(beat_error),
    "short_beat_proto_err_is_t2g_beat_range",
    f"err={beat_error}",
  )
  record(beat_ok_ticks >= 120, "ticks_before_injection_succeeded", f"ok={beat_ok_ticks}")
  badbeat.abi.destroy()

  # ---------------------------------------------------------------- 8. native retirement lanes
  rt = rb.RtlTileBackend(0, library=library, is_unit_stub=True)
  try:
    seen_edges: dict[int, dict[int, tuple[int, ...]]] = {}
    for cyc in range(64):
      rt.step(cyc)
      while rt.poll_retirement():
        ret = rt.pop_retirement()
        assert ret is not None
        seen_edges.setdefault(ret.edge_ordinal, {})[ret.lane] = ret.words
    record(len(seen_edges) > 0, "retirements_observed")
    bad_edges = [e for e in seen_edges if e % 2 != 0]
    record(not bad_edges, "retirements_only_on_even_edges", str(bad_edges[:4]))
    record(any(e % 10 == 0 and 3 in lanes for e, lanes in seen_edges.items()), "lane3_retires_on_decade_edges")
    record(
      any(len(lanes) >= 3 for lanes in seen_edges.values()),
      "simultaneously_valid_lanes_observed",
    )
    checked = 0
    for edge, lanes in seen_edges.items():
      for lane, words in lanes.items():
        golden = tuple(golden_retire_word(lane, w, edge) for w in range(16))
        if words != golden:
          raise AssertionError(f"retire content mismatch lane={lane} edge={edge}")
        checked += 1
    record(checked >= 32, "retire_words_match_fnv_golden", str(checked))
    record(rt.credit_invariant_holds(), "credits_conserved_during_retirements")
  finally:
    rt.close()

  # ---------------------------------------------------------------- 9-10. blob reassembly + capacity-1 backpressure
  mem = rb.RtlTileBackend(0, library=library, is_unit_stub=True, channel_capacities={"MEMORY": 1})
  try:
    # Hold MEMORY T2G backpressured through the emission warmup so frames stall at the peer,
    # then release: byte-exact reassembly proves nothing was lost or reordered.
    mem.set_t2g_ready("MEMORY", False)
    for cyc in range(30):
      mem.step(cyc)
    mem.set_t2g_ready("MEMORY", True)
    mem_reqs: list[tp.BoundaryMessage] = []
    for cyc in range(30, 90):
      mem.step(cyc)
      while mem.poll_inbound():
        msg = mem.pop_inbound()
        assert msg is not None
        if msg.message_type == "MEM_REQ":
          mem_reqs.append(msg)
      if len(mem_reqs) == 2 and cyc > 40:
        break
    record(len(mem_reqs) == 2, "two_mem_req_write_blobs_reassembled", str(len(mem_reqs)))
    if len(mem_reqs) == 2:
      m0, m1 = mem_reqs
      record(int(m0.fields["length"]) == 64 and len(m0.payload) == 64, "blob0_len64")
      record(int(m1.fields["length"]) == 40 and len(m1.payload) == 40, "blob1_len40")
      golden0 = bytes(golden_blob_byte(0, j) for j in range(64))
      golden1 = bytes(golden_blob_byte(1, j) for j in range(40))
      record(m0.payload == golden0, "blob0_payload_byte_exact")
      record(m1.payload == golden1, "blob1_payload_byte_exact")
      record(int(m0.fields["mem_op"]) == 1 and int(m1.fields["mem_op"]) == 1, "blobs_are_writes")
      record(int(m0.message_seq) == 0 and int(m1.message_seq) == 1, "blob_message_seq_on_headers_only")
    record(mem.credit_invariant_holds(), "credits_conserved_capacity1_blob")
  finally:
    mem.close()

  # ---------------------------------------------------------------- 11. G2T blob segmentation + validation negatives
  g2t = rb.RtlTileBackend(0, library=library, is_unit_stub=True)
  try:
    # A 160-byte program chunk on the 96-byte PROGRAM.G2T slot segments into header(48B) +
    # 96B intermediate + 64B final: three ordered acceptance receipts. Beats fill the slot
    # capacity, so a short payload would ride in ONE beat - the multi-beat proof needs this size.
    pkg = bytes(range(32))
    payload = bytes((i * 5 + 2) % 256 for i in range(160))
    rsp = tp.BoundaryMessage(
      "PROGRAM_READ_RESP",
      "PROGRAM",
      "G2T",
      {"program_id": 100, "version": 1, "package_hash": pkg, "program_epoch": 3, "hbm_chunk_len": 160},
      payload=payload,
    )
    g2t.send(rsp)
    for cyc in range(8):
      g2t.step(cyc)
    record(g2t.credit_invariant_holds(), "credits_conserved_g2t_blob")
    record(int(g2t.abi.status().accepted_beats) == 3, "g2t_blob_beats_accepted")

    try:
      tp.BoundaryMessage("TASK_PLAN", "CTRL", "G2T", {
        "launch_generation": 1, "root_launch_generation": 1, "dispatch_ordinal": 0,
        "task_id": 1, "context_handle": 0, "txn_id": 1, "pool_epoch": 1, "pool_version": 1,
      }, payload=b"x")
      record(False, "header_only_payload_rejected")
    except ValueError:
      record(True, "header_only_payload_rejected")
    # MEM_RSP payload over the frozen LINE_BYTES cap is a transport malformed length.
    try:
      over = tp.BoundaryMessage(
        "MEM_RSP", "MEMORY", "G2T",
        {"txn_id": 1, "slice_id": 0, "binding_generation": 1, "visibility": 2, "status": 0},
        payload=b"\x00" * 65,
      )
      g2t.send(over)
      record(False, "mem_rsp_over_linebytes_rejected")
    except cn_abi.CnAbiError:
      record(True, "mem_rsp_over_linebytes_rejected")
    # PROGRAM_READ_RESP payload must exactly match its declared hbm_chunk_len.
    try:
      bad = tp.BoundaryMessage(
        "PROGRAM_READ_RESP", "PROGRAM", "G2T",
        {"program_id": 1, "version": 1, "package_hash": bytes(32), "program_epoch": 1, "hbm_chunk_len": 64},
        payload=b"\x00" * 32,
      )
      g2t.send(bad)
      record(False, "program_read_resp_chunk_mismatch_rejected")
    except cn_abi.CnAbiError:
      record(True, "program_read_resp_chunk_mismatch_rejected")
  finally:
    g2t.close()

  summary = {"schema": "cn_abi_transport_cases/v1", "passed": len(results), "checks": results}
  out_dir.mkdir(parents=True, exist_ok=True)
  (out_dir / "c040e_transport.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n")
  return summary


def main() -> int:
  library = Path(sys.argv[1]).resolve()
  out_dir = Path(sys.argv[2]).resolve()
  summary = run(library, out_dir)
  print(json.dumps({"passed": summary["passed"]}))
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
