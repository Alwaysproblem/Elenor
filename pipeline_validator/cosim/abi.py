"""ctypes bindings for the eight-entry CN C ABI v2 (C025 / W1-03, C040e).

Wraps `libcn_cosim_stub.so` (unit stub), `libcn_ctrl_endpoint_unit.so` (C040a control unit),
`libcn_abi_transport_peer.so` (C040e ABI transport peer) or `libcn_cosim.so` (C040 real Tile top):
  bp_abi_info / bp_begin / bp_layout / bp_drive / bp_tick / bp_collect / bp_status / bp_destroy

Invariants:
- Preallocates fixed-capacity `CnSlot`, `CnSlotLayout`, per-slot input buffers, and `CnCollect`
  output buffer at `begin()`/`layout()` time so steady-state ticks perform zero C buffer
  allocations or whole-capacity copies. The collect buffer is sized for the C ring's worst case
  (256 records x (24-byte descriptor + 136 payload bytes) + 8 header bytes).
- Verifies `bp_abi_info()` 128-hex identity against `sha256(cn_protocol_v1.yaml) ++
  sha256(cn_layout.json)` and cross-checks `bp_layout` slot capacities against `cn_layout.json`
  (`payload_words` + `header_words`).
- ABI v2 typed records: every collect record carries kind (G2T acceptance receipt / T2G wire
  beat / native retirement) and metadata kind (none / PROGRAM_INSTALL_ACK local handle /
  retirement edge ordinal). Trusted setups are a counted `CnProgramSetup` array deep-copied by
  `bp_begin`; values originate in the Loader-verified package/ELF, never in wire or blob data.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import struct
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .tile_port import CuLastUseReceipt, TaskKey

REPO = Path(__file__).resolve().parents[2]
DEFAULT_STUB = REPO / "out/coral_nexus/cache/cn_abi_stub/libcn_cosim_stub.so"
PROTOCOL_YAML = REPO / "hardware/coral_nexus/protocol/cn_protocol_v1.yaml"
LAYOUT_JSON = REPO / "hardware/coral_nexus/protocol/generated/cn_layout.json"

CN_ABI_VERSION = 2
CN_OK = 0
CN_ERR_ARGS = 1
CN_ERR_STATE = 2
CN_ERR_RANGE = 3
CN_ERR_ABI = 4
CN_ERR_FATAL_DUT = 5
CN_EP_NONE = 0
CN_EP_PAYLOAD_READY_MISMATCH = 1
CN_EP_SIDEBAND_MISMATCH = 2
CN_EP_RETIRE_LANE_RANGE = 3

CN_REC_G2T_ACCEPT = 1
CN_REC_T2G_BEAT = 2
CN_REC_RETIRE = 3

CN_META_NONE = 0
CN_META_INSTALL_HANDLE = 1
CN_META_RETIRE_EDGE = 2

# ---- independent CN VME execution extension (cn_vme.h; CN_VME_NATIVE) ----
CN_VME_ABI_VERSION = 1
CN_VME_CAPABILITY = 0x314D5643
CN_VME_MAX_POLICY_WORDS = 256
CN_VME_MAX_ASM_RANGES = 8
CN_VME_MAX_RESULT_LANES = 4
CN_REC_VME_RESULT = 4
CN_META_VME_RESULT_EDGE = 3
CN_VME_RESULT_WORDS = 32
CN_VME_RESULT_BYTES = 128
CN_EP_VME_RESULT_RANGE = 5
CN_EP_VME_SNAPSHOT_COLLISION = 6

CN_STUB_FLAG_CORRUPT_T2G = 0x01
CN_STUB_FLAG_EMIT_MEM_REQ = 0x02
CN_STUB_FLAG_GLITCH_PAYLOAD = 0x04
CN_STUB_FLAG_LIFECYCLE = 0x08
CN_STUB_FLAG_FAIL_HOLD = 0x10
CN_STUB_FLAG_INPUT_RELEASED = 0x20
CN_STUB_FLAG_FAIL_FINAL = 0x40
CN_STUB_FLAG_SEQ_FLIP = 0x80
CN_STUB_FLAG_KNOWN_MASK = 0xFF
CN_STUB_MAX_LIFECYCLE_TILES = 4

# Build-target bounds mirrored from cn_abi.h defaults (the C side re-validates everything).
CN_MAX_SETUPS = 8
CN_SETUP_PROG_ID_MAX = (1 << 8) - 1  # C030 PROG_ID_W
CN_SETUP_EPOCH_MAX = (1 << 32) - 1  # C030 EPOCH_W
CN_SETUP_ADDR_MAX = (1 << 32) - 1  # C030 ADDR_W
CN_SETUP_SLOT_BYTES = 4096

# The C collect ring is exactly 256 records; every record serializes a 24-byte descriptor plus
# at most 136 payload bytes. The wrapper's buffer holds the worst case, so a user that matches
# the documented collect discipline can never hit CN_ERR_RANGE on capacity.
CN_MAX_COLLECT_RECORDS = 256
CN_COLLECT_BUFFER_BYTES = 8 + CN_MAX_COLLECT_RECORDS * (24 + 136)

CN_RETIRE_WORD_NAMES = (
  "ctx_slot",
  "ctx_generation",
  "op_seq",
  "subop_id",
  "pc",
  "instruction",
  "raw_debug_idx",
  "scalar_data_low32",
  "trap",
  "flags_valid",
  "fflags",
  "vxsat",
  "replace_fflags",
  "replace_vxsat",
  "commits_frm",
  "frm_value",
)
CN_RETIRE_PAYLOAD_BYTES = 64


class CnAbiError(RuntimeError):
  def __init__(self, code: str, detail: str = "") -> None:
    super().__init__(f"{code}: {detail}" if detail else code)
    self.code = code
    self.detail = detail


class CnProgramSetup(ctypes.Structure):
  _fields_ = [
    ("program_id", ctypes.c_uint64),
    ("version", ctypes.c_uint64),
    ("package_hash", ctypes.c_uint8 * 32),
    ("program_epoch", ctypes.c_uint64),
    ("slot_address", ctypes.c_uint64),
    ("text_base", ctypes.c_uint64),
    ("text_bytes", ctypes.c_uint64),
    ("text_sha256", ctypes.c_uint8 * 32),
    ("entry_pc", ctypes.c_uint64),
  ]


class CnBeginCfg(ctypes.Structure):
  _fields_ = [
    ("abi_version", ctypes.c_uint32),
    ("tile_count", ctypes.c_uint32),
    ("ready_seed", ctypes.c_uint32),
    ("inject_fatal_at_tick", ctypes.c_int32),
    ("inject_abort_at_tick", ctypes.c_int32),
    ("trace", ctypes.c_uint8),
    ("stub_flags", ctypes.c_uint8),
    ("cfg_reserved", ctypes.c_uint16),
    ("tile_id", ctypes.c_uint32),
    ("setup_count", ctypes.c_uint32),
    ("cfg_reserved2", ctypes.c_uint32),
    ("setups", ctypes.POINTER(CnProgramSetup)),
  ]


class CnSlot(ctypes.Structure):
  _fields_ = [
    ("slot_id", ctypes.c_uint32),
    ("bytes", ctypes.POINTER(ctypes.c_uint8)),
    ("len", ctypes.c_uint32),
  ]


class CnIoVec(ctypes.Structure):
  _fields_ = [("slots", ctypes.POINTER(CnSlot)), ("slot_count", ctypes.c_uint32)]


class CnCollect(ctypes.Structure):
  _fields_ = [("buf", ctypes.POINTER(ctypes.c_uint8)), ("buf_len", ctypes.c_uint32)]


class CnSlotLayout(ctypes.Structure):
  _fields_ = [("slot_id", ctypes.c_uint32), ("offset", ctypes.c_uint32), ("len", ctypes.c_uint32)]


class CnStatus(ctypes.Structure):
  _fields_ = [
    ("abi_version", ctypes.c_uint32),
    ("fatal_code", ctypes.c_uint32),
    ("proto_err", ctypes.c_uint32),
    ("message_seq_gap_seen", ctypes.c_uint32),
    ("accepted_but_unreturned_credit", ctypes.c_uint32),
    ("setup_committed", ctypes.c_uint32),
    ("setup_total", ctypes.c_uint32),
    ("reserved", ctypes.c_uint32),
    ("tick_count", ctypes.c_uint64),
    ("posedge_count", ctypes.c_uint64),
    ("drive_count", ctypes.c_uint64),
    ("collect_count", ctypes.c_uint64),
    ("accepted_beats", ctypes.c_uint64),
    ("returned_beats", ctypes.c_uint64),
    ("staged_pending", ctypes.c_uint64),
    ("retire_records", ctypes.c_uint64),
  ]


class CnVmeRange(ctypes.Structure):
  _fields_ = [("begin", ctypes.c_uint64), ("end", ctypes.c_uint64)]


CN_V4_ABI_VERSION = 4


class CnV4LastUseReceiptV1(ctypes.Structure):
  _fields_ = [
    ("schema_version", ctypes.c_uint64),
    ("launch_generation", ctypes.c_uint64),
    ("root_launch_generation", ctypes.c_uint64),
    ("dispatch_ordinal", ctypes.c_uint64),
    ("task_id", ctypes.c_uint64),
    ("context_handle", ctypes.c_uint64),
    ("tile_id", ctypes.c_uint64),
    ("ctx_slot", ctypes.c_uint64),
    ("ctx_generation", ctypes.c_uint64),
    ("program_epoch", ctypes.c_uint64),
    ("frame_generation", ctypes.c_uint64),
    ("phase_generation", ctypes.c_uint64),
    ("ticket_key", ctypes.c_uint64),
    ("release_seq", ctypes.c_uint64),
    ("granted_pairs", ctypes.c_uint64),
    ("released_pairs", ctypes.c_uint64),
    ("released_terminal_credits", ctypes.c_uint64),
    ("edge_ordinal", ctypes.c_uint64),
  ]


assert ctypes.sizeof(CnV4LastUseReceiptV1) == 144


class CnV4EchoCountersV1(ctypes.Structure):
  _fields_ = [
    ("stale_cancels", ctypes.c_uint64),
    ("stale_retires", ctypes.c_uint64),
    ("stale_mem_rsps", ctypes.c_uint64),
    ("reset_req_rejects", ctypes.c_uint64),
    ("wire_ev_refused", ctypes.c_uint64),
    ("cancel_faults", ctypes.c_uint64),
    ("inv_epoch_mask", ctypes.c_uint64),
    ("reserved0", ctypes.c_uint64),
  ]


assert ctypes.sizeof(CnV4EchoCountersV1) == 64


class CnV4FramePlaceV1(ctypes.Structure):
  _fields_ = [
    ("valid", ctypes.c_uint32),
    ("ctx_slot", ctypes.c_uint32),
    ("ctx_generation", ctypes.c_uint64),
    ("arena_generation", ctypes.c_uint64),
    ("bank_base", ctypes.c_uint32 * 4),
    ("bank_bytes", ctypes.c_uint32 * 4),
    ("reserved0", ctypes.c_uint64),
  ]


assert ctypes.sizeof(CnV4FramePlaceV1) == 64


class CnVmeSetup(ctypes.Structure):
  _fields_ = [
    ("abi_version", ctypes.c_uint32),
    ("reserved0", ctypes.c_uint32),
    ("program_id", ctypes.c_uint64),
    ("version", ctypes.c_uint64),
    ("package_hash", ctypes.c_uint8 * 32),
    ("program_epoch", ctypes.c_uint64),
    ("slot_address", ctypes.c_uint64),
    ("text_base", ctypes.c_uint64),
    ("text_bytes", ctypes.c_uint64),
    ("text_sha256", ctypes.c_uint8 * 32),
    ("entry_pc", ctypes.c_uint64),
    ("policy_words", ctypes.POINTER(ctypes.c_uint64)),
    ("policy_word_count", ctypes.c_uint32),
    ("asm_range_count", ctypes.c_uint32),
    ("asm_ranges", ctypes.POINTER(CnVmeRange)),
  ]


class CnVmeStatus(ctypes.Structure):
  _fields_ = [
    ("abi_version", ctypes.c_uint32),
    ("capability", ctypes.c_uint32),
    ("setup_total", ctypes.c_uint32),
    ("setup_attached", ctypes.c_uint32),
    ("policy_streams_complete", ctypes.c_uint32),
    ("range_streams_complete", ctypes.c_uint32),
    ("policy_active", ctypes.c_uint32),
    ("ranges_active", ctypes.c_uint32),
    ("results_observed", ctypes.c_uint32),
    ("reserved", ctypes.c_uint32),
    ("policy_words_handshaken", ctypes.c_uint64),
    ("range_beats_handshaken", ctypes.c_uint64),
    ("tick_count", ctypes.c_uint64),
  ]


@dataclass(frozen=True)
class TrustedProgramSetup:
  """One Loader-verified trusted setup for `bp_begin`: full identity, placement, digest, entry.

  Every value originates in a verified package/ELF, never in wire or blob traffic. The C ABI
  re-validates all of these bounds at `bp_begin` and fails closed; this Python-side check only
  fails earlier and louder.
  """

  program_id: int
  version: int
  package_hash: bytes
  program_epoch: int
  slot_address: int
  text_base: int
  text_bytes: int
  text_sha256: bytes
  entry_pc: int

  def __post_init__(self) -> None:
    for name in (
      "program_id",
      "version",
      "program_epoch",
      "slot_address",
      "text_base",
      "text_bytes",
      "entry_pc",
    ):
      value = getattr(self, name)
      if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise TypeError(f"TrustedProgramSetup.{name} must be a non-negative int, got {value!r}")
    if isinstance(self.package_hash, memoryview):
      object.__setattr__(self, "package_hash", self.package_hash.tobytes())
    if isinstance(self.text_sha256, memoryview):
      object.__setattr__(self, "text_sha256", self.text_sha256.tobytes())
    if not isinstance(self.package_hash, bytes) or len(self.package_hash) != 32:
      raise ValueError("package_hash must be 32 bytes")
    if not isinstance(self.text_sha256, bytes) or len(self.text_sha256) != 32:
      raise ValueError("text_sha256 must be 32 bytes")
    if not 1 <= self.program_id <= CN_SETUP_PROG_ID_MAX:
      raise ValueError(f"program_id {self.program_id} does not fit the target PROG_ID container")
    if self.program_epoch > CN_SETUP_EPOCH_MAX:
      raise ValueError(f"program_epoch {self.program_epoch} does not fit the target EPOCH container")
    for name in ("text_base", "text_bytes", "entry_pc"):
      if getattr(self, name) > CN_SETUP_ADDR_MAX:
        raise ValueError(f"{name} does not fit the target ADDR container")
    if not 1 <= self.text_bytes <= CN_SETUP_SLOT_BYTES:
      raise ValueError(f"text_bytes {self.text_bytes} outside one {CN_SETUP_SLOT_BYTES}B slot")
    if self.text_base % CN_SETUP_SLOT_BYTES != 0:
      raise ValueError(f"text_base {self.text_base:#x} is not slot-aligned")
    if self.slot_address != self.text_base:
      raise ValueError("slot_address must equal the pre-linked text_base")
    if not self.text_base <= self.entry_pc < self.text_base + self.text_bytes:
      raise ValueError("entry_pc must lie inside the verified text")

  def to_c(self) -> CnProgramSetup:
    c = CnProgramSetup()
    c.program_id = self.program_id
    c.version = self.version
    for i, b in enumerate(self.package_hash):
      c.package_hash[i] = b
    c.program_epoch = self.program_epoch
    c.slot_address = self.slot_address
    c.text_base = self.text_base
    c.text_bytes = self.text_bytes
    for i, b in enumerate(self.text_sha256):
      c.text_sha256[i] = b
    c.entry_pc = self.entry_pc
    return c


@dataclass(frozen=True)
class CollectedRecord:
  """One typed ABI v2 collect record. `data` carries the T2G beat bytes or the 64-byte native
  retirement lane payload; a G2T acceptance receipt carries no trailing bytes."""

  slot_id: int
  kind: int
  byte_len: int
  metadata_kind: int
  metadata_value: int
  data: bytes

  @property
  def is_t2g(self) -> bool:
    return self.kind == CN_REC_T2G_BEAT

  @property
  def wire_bytes(self) -> bytes:
    return self.data


@dataclass(frozen=True)
class NativeRetirement:
  """One native retirement lane decoded structurally from its 64-byte collect payload.

  Transport-level decode only: the values are whatever the lane exported at the accepting edge,
  in the frozen 16-word order; no arithmetic is performed on them here.
  """

  lane: int
  edge_ordinal: int  # the accepting edge ordinal (DUT posedge_count after that edge)
  words: tuple[int, ...]  # 16 u32 words in the frozen order

  def __post_init__(self) -> None:
    if len(self.words) != 16:
      raise ValueError(f"a native retirement lane is exactly 16 u32 words, got {len(self.words)}")

  def field(self, name: str) -> int:
    return self.words[CN_RETIRE_WORD_NAMES.index(name)]

  @classmethod
  def parse(cls, record: CollectedRecord) -> NativeRetirement:
    if record.kind != CN_REC_RETIRE:
      raise CnAbiError("NOT_A_RETIREMENT", f"kind={record.kind}")
    if record.byte_len != CN_RETIRE_PAYLOAD_BYTES or len(record.data) != CN_RETIRE_PAYLOAD_BYTES:
      raise CnAbiError("RETIRE_PAYLOAD_CORRUPT", f"byte_len={record.byte_len}")
    if record.metadata_kind != CN_META_RETIRE_EDGE:
      raise CnAbiError("RETIRE_METADATA_MISSING", f"metadata_kind={record.metadata_kind}")
    words = struct.unpack("<16I", record.data)
    return cls(lane=record.slot_id, edge_ordinal=record.metadata_value, words=words)


@dataclass(frozen=True)
class VmeSetup:
  """One identity-bound CN_VME_NATIVE carrier pair: policy words + asm ranges.

  All identity/placement fields repeat the v2 trusted setup exactly; the C ABI re-verifies the
  five-tuple AND text placement against the already-counted v2 table and refuses a partial
  attach. Ranges are text-relative half-open BYTE intervals, strictly increasing and
  non-overlapping.
  """

  program_id: int
  version: int
  package_hash: bytes
  program_epoch: int
  slot_address: int
  text_base: int
  text_bytes: int
  text_sha256: bytes
  entry_pc: int
  policy_words: tuple[int, ...]
  asm_ranges: tuple[tuple[int, int], ...]

  def __post_init__(self) -> None:
    for name in (
      "program_id",
      "version",
      "program_epoch",
      "slot_address",
      "text_base",
      "text_bytes",
      "entry_pc",
    ):
      val = getattr(self, name)
      if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        raise TypeError(f"VmeSetup.{name} must be a non-negative int, got {val!r}")
    if not isinstance(self.package_hash, bytes) or len(self.package_hash) != 32:
      raise ValueError("VmeSetup.package_hash must be 32 bytes")
    if not isinstance(self.text_sha256, bytes) or len(self.text_sha256) != 32:
      raise ValueError("VmeSetup.text_sha256 must be 32 bytes")
    if (
      not isinstance(self.policy_words, tuple)
      or not self.policy_words
      or len(self.policy_words) > CN_VME_MAX_POLICY_WORDS
      or not all(type(w) is int and 0 <= w < (1 << 64) for w in self.policy_words)
    ):
      raise ValueError("VmeSetup.policy_words must be a non-empty bounded tuple of 64-bit ints")
    if (
      not isinstance(self.asm_ranges, tuple)
      or not self.asm_ranges
      or len(self.asm_ranges) > CN_VME_MAX_ASM_RANGES
    ):
      raise ValueError("VmeSetup.asm_ranges must be a non-empty tuple of at most 8 intervals")
    prev_end = 0
    for interval in self.asm_ranges:
      if not isinstance(interval, tuple) or len(interval) != 2:
        raise ValueError("each asm range must be a (begin, end) tuple")
      begin, end = interval
      if type(begin) is not int or type(end) is not int or begin < 0 or begin >= end:
        raise ValueError(f"invalid asm range {interval!r}")
      if begin % 4 or end % 4:
        raise ValueError("asm ranges must be 4-byte aligned (instruction boundaries)")
      if end > self.text_bytes or begin < prev_end:
        raise ValueError("asm ranges must be ordered, non-overlapping and inside the program text")
      prev_end = end


@dataclass(frozen=True)
class VmeTaskResult:
  """One task-level twin-ledger snapshot latched by the DUT (CN_REC_VME_RESULT).

  `vme_flags`/`rvv_flags` are the DUT's own per-Task ledgers; `flags_valid` is true only when
  the DUT marks the snapshot valid AND the VME ledger valid. `package_hash` is enriched by the
  backend from the attach-time verified setup whose DUT-observed four-tuple matches exactly; the
  transport decoder leaves it empty and never guesses.
  """

  ctx_slot: int
  ctx_generation: int
  program_id: int
  program_version: int
  program_epoch: int
  slot_address: int
  package_hash: bytes
  vme_flags: int
  rvv_flags: int
  flags_valid: bool
  vme_valid: bool
  task_key: TaskKey | None
  edge_ordinal: int

  @classmethod
  def from_record(cls, record: CollectedRecord) -> VmeTaskResult:
    if record.kind != CN_REC_VME_RESULT:
      raise CnAbiError("NOT_A_VME_RESULT", f"kind={record.kind}")
    if record.byte_len != CN_VME_RESULT_BYTES or len(record.data) != CN_VME_RESULT_BYTES:
      raise CnAbiError("VME_RESULT_PAYLOAD_CORRUPT", f"byte_len={record.byte_len}")
    if record.metadata_kind != CN_META_VME_RESULT_EDGE:
      raise CnAbiError("VME_RESULT_METADATA_MISSING", f"metadata_kind={record.metadata_kind}")
    w = struct.unpack("<32I", record.data)

    def u64(index: int) -> int:
      return int(w[index]) | (int(w[index + 1]) << 32)

    task_key = None
    if w[5]:
      task_key = TaskKey(
        launch_generation=u64(14),
        root_launch_generation=u64(16),
        dispatch_ordinal=u64(18),
        task_id=u64(20),
        context_handle=u64(22),
      )
    return cls(
      ctx_slot=int(w[0]),
      ctx_generation=int(w[1]),
      program_id=u64(6),
      program_version=u64(12),
      program_epoch=u64(8),
      slot_address=u64(10),
      package_hash=b"",
      vme_flags=int(w[3]),
      rvv_flags=int(w[4]),
      flags_valid=bool(w[2] and w[26]),
      vme_valid=bool(w[26]),
      task_key=task_key,
      edge_ordinal=record.metadata_value,
    )


def expected_abi_hash(protocol_path: Path = PROTOCOL_YAML, layout_path: Path = LAYOUT_JSON) -> str:
  """Compute the 128-hex ABI identity `sha256(cn_protocol_v1.yaml) ++ sha256(cn_layout.json)`."""
  return (
    hashlib.sha256(protocol_path.read_bytes()).hexdigest()
    + hashlib.sha256(layout_path.read_bytes()).hexdigest()
  )


def expected_slot_geometries(layout_path: Path = LAYOUT_JSON) -> list[dict[str, Any]]:
  """Compute expected per-(channel, dir) slot geometries directly from `cn_layout.json`."""
  doc = json.loads(layout_path.read_text())
  word_bytes = int(doc["container"]["word_bytes"])
  header_words = int(doc["header_words"])
  channels = [str(c) for c in doc["channels"]]
  dirs = [str(d) for d in doc["dirs"]]
  out: list[dict[str, Any]] = []
  offset = 0
  slot_id = 0
  for ch_idx, ch_name in enumerate(channels):
    for dir_name in ("G2T", "T2G"):
      dir_idx = dirs.index(dir_name)
      msgs = [
        m
        for m in doc["messages"]
        if int(m["channel_index"]) == ch_idx
        and int(m["dir_index"]) == dir_idx
        and not m.get("host_only", False)
      ]
      max_pwords = max((int(m["payload_words"]) for m in msgs), default=0)
      length = (header_words + max_pwords) * word_bytes
      out.append(
        {
          "slot_id": slot_id,
          "channel": ch_name,
          "channel_index": ch_idx,
          "dir": dir_name,
          "dir_index": dir_idx,
          "offset": offset,
          "len": length,
        }
      )
      offset += length
      slot_id += 1
  return out


def parse_collect_buffer(raw: bytes | memoryview) -> list[CollectedRecord]:
  """Decode the binary `bp_collect` buffer into typed ABI v2 `CollectedRecord` entries."""
  mv = memoryview(raw)
  if len(mv) < 8:
    raise CnAbiError("COLLECT_CORRUPT", f"header shorter than 8 bytes ({len(mv)})")
  count, total_bytes = struct.unpack_from("<II", mv, 0)
  if total_bytes > len(mv):
    raise CnAbiError("COLLECT_CORRUPT", f"total_bytes {total_bytes} > buffer {len(mv)}")
  cursor = 8
  records: list[CollectedRecord] = []
  for _ in range(count):
    if cursor + 24 > total_bytes:
      raise CnAbiError("COLLECT_CORRUPT", "truncated record descriptor")
    slot_id, kind, byte_len, metadata_kind, metadata_value = struct.unpack_from("<IIIIQ", mv, cursor)
    cursor += 24
    if kind not in (CN_REC_G2T_ACCEPT, CN_REC_T2G_BEAT, CN_REC_RETIRE, CN_REC_VME_RESULT):
      raise CnAbiError("COLLECT_CORRUPT", f"unknown record kind {kind}")
    if kind == CN_REC_G2T_ACCEPT:
      data = b""
    else:
      if cursor + byte_len > total_bytes:
        raise CnAbiError("COLLECT_CORRUPT", "truncated record payload")
      data = bytes(mv[cursor : cursor + byte_len])
      cursor += byte_len
    records.append(
      CollectedRecord(
        slot_id=int(slot_id),
        kind=int(kind),
        byte_len=int(byte_len),
        metadata_kind=int(metadata_kind),
        metadata_value=int(metadata_value),
        data=data,
      )
    )
  return records


def load(so_path: Path | str = DEFAULT_STUB, *, verify_hash: bool = True) -> CnAbi:
  path = Path(so_path)
  if not path.is_file():
    raise CnAbiError("LIBRARY_MISSING", str(path))
  try:
    lib = ctypes.CDLL(str(path))
  except OSError as exc:
    raise CnAbiError("HOST_GLIBC_TOO_OLD", str(exc)) from exc
  wrapper = CnAbi(lib, path)
  if verify_hash:
    got = wrapper.abi_info()
    exp = expected_abi_hash()
    if got != exp:
      raise CnAbiError("ABI_HASH_MISMATCH", f"{got} != {exp}")
  return wrapper


class CnAbi:
  """Preallocated ctypes wrapper over the 8 authoritative C ABI functions."""

  def __init__(
    self, lib: ctypes.CDLL, path: Path, *, collect_capacity: int = CN_COLLECT_BUFFER_BYTES
  ) -> None:
    self._lib = lib
    self.path = path
    self._sim: ctypes.c_void_p | None = None
    self._collect_capacity = collect_capacity
    self._collect_buf = (ctypes.c_uint8 * collect_capacity)()
    self._collect_struct = CnCollect(
      buf=ctypes.cast(self._collect_buf, ctypes.POINTER(ctypes.c_uint8)), buf_len=collect_capacity
    )
    self._slot_specs: list[dict[str, Any]] = expected_slot_geometries()
    n_slots = len(self._slot_specs)
    self._drive_slots = (CnSlot * n_slots)()
    self._drive_Staging = [(ctypes.c_uint8 * int(spec["len"]))() for spec in self._slot_specs]
    self._iov = CnIoVec(slots=self._drive_slots, slot_count=0)

    lib.bp_abi_info.restype = ctypes.c_uint32
    lib.bp_abi_info.argtypes = [ctypes.c_uint8 * 129]
    lib.bp_begin.restype = ctypes.c_void_p
    lib.bp_begin.argtypes = [ctypes.POINTER(CnBeginCfg)]
    lib.bp_layout.restype = ctypes.c_int
    lib.bp_layout.argtypes = [ctypes.c_void_p, ctypes.POINTER(CnSlotLayout), ctypes.c_uint32]
    lib.bp_drive.restype = ctypes.c_int
    lib.bp_drive.argtypes = [ctypes.c_void_p, ctypes.POINTER(CnIoVec)]
    lib.bp_tick.restype = ctypes.c_int
    lib.bp_tick.argtypes = [ctypes.c_void_p]
    lib.bp_collect.restype = ctypes.c_int
    lib.bp_collect.argtypes = [ctypes.c_void_p, ctypes.POINTER(CnCollect)]
    lib.bp_status.restype = ctypes.c_int
    lib.bp_status.argtypes = [ctypes.c_void_p, ctypes.POINTER(CnStatus)]
    lib.bp_destroy.restype = None
    lib.bp_destroy.argtypes = [ctypes.c_void_p]
    # The CN VME extension is negotiated, never assumed: a v2-only library may not export it.
    self._vme_abi_info = getattr(lib, "bp_vme_abi_info", None)
    self._vme_attach = getattr(lib, "bp_vme_attach", None)
    self._vme_status = getattr(lib, "bp_vme_status", None)
    self._v4_lu_pop = getattr(lib, "bp_cu_v4_last_use_pop_v1", None)
    if self._v4_lu_pop is not None:
      self._v4_lu_pop.restype = ctypes.c_int
      self._v4_lu_pop.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(CnV4LastUseReceiptV1),
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32),
      ]
    self._v4_echo_counters = getattr(lib, "bp_cu_v4_echo_counters_v1", None)
    if self._v4_echo_counters is not None:
      self._v4_echo_counters.restype = ctypes.c_int
      self._v4_echo_counters.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(CnV4EchoCountersV1),
        ctypes.c_uint32,
      ]
    self._v4_frame_place = getattr(lib, "bp_cu_v4_frame_place_v1", None)
    if self._v4_frame_place is not None:
      self._v4_frame_place.restype = ctypes.c_int
      self._v4_frame_place.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.POINTER(CnV4FramePlaceV1),
        ctypes.c_uint32,
      ]
    if self._vme_abi_info is not None:
      self._vme_abi_info.restype = ctypes.c_uint32
      self._vme_abi_info.argtypes = [ctypes.c_uint8 * 129]
    if self._vme_attach is not None:
      self._vme_attach.restype = ctypes.c_int
      self._vme_attach.argtypes = [ctypes.c_void_p, ctypes.POINTER(CnVmeSetup), ctypes.c_uint32]
    if self._vme_status is not None:
      self._vme_status.restype = ctypes.c_int
      self._vme_status.argtypes = [ctypes.c_void_p, ctypes.POINTER(CnVmeStatus)]
    # The dedicated N1 execution provider extension (negotiated, never
    # assumed): present only in libcn_cosim_cu_exec_n1.so builds.
    self._cu_exec_drive = getattr(lib, "bp_cu_exec_drive_v1", None)
    if self._cu_exec_drive is not None:
      self._cu_exec_drive.restype = ctypes.c_int
      self._cu_exec_drive.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(CnIoVec),
        ctypes.c_uint32,
      ]

  def abi_info(self) -> str:
    buf = (ctypes.c_uint8 * 129)()
    ver = self._lib.bp_abi_info(buf)
    if ver != CN_ABI_VERSION:
      raise CnAbiError("ABI_VERSION_MISMATCH", str(ver))
    if buf[128] != 0:
      raise CnAbiError("ABI_HASH_UNTERMINATED")
    return bytes(buf[:128]).decode("ascii")

  def begin(
    self, cfg: CnBeginCfg, setups: tuple[TrustedProgramSetup, ...] | list[TrustedProgramSetup] = ()
  ) -> None:
    """Start one session. The counted setup array is deep-copied by `bp_begin`; this wrapper only
    keeps it alive for the duration of the call."""
    if self._sim is not None:
      raise CnAbiError("ALREADY_BEGUN")
    if len(setups) > CN_MAX_SETUPS:
      raise CnAbiError("SETUP_TABLE_OVERFLOW", f"{len(setups)} > {CN_MAX_SETUPS}")
    keys = [(s.program_id, s.version, s.program_epoch, s.package_hash) for s in setups]
    if len(set(keys)) != len(keys):
      raise CnAbiError("SETUP_DUPLICATE_KEY", "the trusted-setup table keys by the full identity")
    array = (CnProgramSetup * max(len(setups), 1))()
    for i, setup in enumerate(setups):
      array[i] = setup.to_c()
    cfg.abi_version = CN_ABI_VERSION
    cfg.setup_count = len(setups)
    cfg.setups = (
      ctypes.cast(array, ctypes.POINTER(CnProgramSetup)) if setups else ctypes.POINTER(CnProgramSetup)()
    )
    handle = self._lib.bp_begin(ctypes.byref(cfg))
    if not handle:
      raise CnAbiError("BEGIN_FAILED")
    self._sim = ctypes.c_void_p(handle)

  def layout_raw(self, count: int) -> tuple[int, list[tuple[int, int, int]]]:
    if self._sim is None:
      raise CnAbiError("NOT_BEGUN")
    arr = (CnSlotLayout * max(count, 1))()
    rc = int(self._lib.bp_layout(self._sim, arr, count))
    if rc != CN_OK:
      return rc, []
    return rc, [(int(arr[i].slot_id), int(arr[i].offset), int(arr[i].len)) for i in range(count)]

  def layout(self) -> list[dict[str, Any]]:
    """Query `bp_layout` and verify every slot matches `cn_layout.json`."""
    count = len(self._slot_specs)
    rc, rows = self.layout_raw(count)
    if rc != CN_OK:
      raise CnAbiError("LAYOUT_FAILED", str(rc))
    for spec, (sid, off, length) in zip(self._slot_specs, rows):
      if (sid, off, length) != (spec["slot_id"], spec["offset"], spec["len"]):
        raise CnAbiError(
          "LAYOUT_MISMATCH",
          f"slot {sid}: got ({off}, {length}) != expected ({spec['offset']}, {spec['len']})",
        )
    return list(self._slot_specs)

  def _stage_drive(self, items: list[tuple[int, bytes | memoryview]]) -> bool:
    if self._sim is None:
      raise CnAbiError("NOT_BEGUN")
    if len(items) > len(self._slot_specs):
      return False
    for idx, (slot_id, data) in enumerate(items):
      mv = memoryview(data)
      n = len(mv)
      if 0 <= slot_id < len(self._drive_Staging) and n <= len(self._drive_Staging[slot_id]):
        stage = self._drive_Staging[slot_id]
        if n > 0:
          ctypes.memmove(stage, mv.tobytes(), n)
        self._drive_slots[idx].slot_id = slot_id
        self._drive_slots[idx].bytes = ctypes.cast(stage, ctypes.POINTER(ctypes.c_uint8))
        self._drive_slots[idx].len = n
      else:
        # Out-of-range slot or oversize frame: pass raw pointer so C ABI returns CN_ERR_ARGS/RANGE.
        raw_bytes = mv.tobytes()
        tmp = (ctypes.c_uint8 * max(n, 1)).from_buffer_copy(raw_bytes or b"\x00")
        self._drive_slots[idx].slot_id = slot_id
        self._drive_slots[idx].bytes = ctypes.cast(tmp, ctypes.POINTER(ctypes.c_uint8))
        self._drive_slots[idx].len = n
    self._iov.slot_count = len(items)
    return True

  def drive(self, items: list[tuple[int, bytes | memoryview]]) -> int:
    """Execute legacy P0 without granting access to the separate exec namespace."""
    if not self._stage_drive(items):
      return CN_ERR_ARGS
    return int(self._lib.bp_drive(self._sim, ctypes.byref(self._iov)))

  def exec_drive(self, items: list[tuple[int, bytes | memoryview]]) -> int:
    """The exec-qualified P0 over a bp_cu_exec_bind_v1 session: identical
    staging to `drive`, routed through bp_cu_exec_drive_v1 (whose C-side
    pre-scan refuses a wrong BIND identity or an unqualified FINAL with zero
    side effect before anything reaches the DUT)."""
    if self._cu_exec_drive is None:
      raise CnAbiError("EXEC_EXTENSION_UNAVAILABLE")
    if not self._stage_drive(items):
      return CN_ERR_ARGS
    return int(self._cu_exec_drive(self._sim, 1, ctypes.byref(self._iov), ctypes.sizeof(CnIoVec)))

  def tick(self) -> int:
    if self._sim is None:
      raise CnAbiError("NOT_BEGUN")
    return int(self._lib.bp_tick(self._sim))

  def collect_raw(self, buf_len: int) -> tuple[int, bytes]:
    if self._sim is None:
      raise CnAbiError("NOT_BEGUN")
    if buf_len <= self._collect_capacity:
      col = CnCollect(buf=ctypes.cast(self._collect_buf, ctypes.POINTER(ctypes.c_uint8)), buf_len=buf_len)
      rc = int(self._lib.bp_collect(self._sim, ctypes.byref(col)))
      if rc != CN_OK:
        return rc, b""
      total = struct.unpack_from("<I", memoryview(self._collect_buf), 4)[0]
      return rc, bytes(memoryview(self._collect_buf)[:total])
    big = (ctypes.c_uint8 * buf_len)()
    col = CnCollect(buf=ctypes.cast(big, ctypes.POINTER(ctypes.c_uint8)), buf_len=buf_len)
    rc = int(self._lib.bp_collect(self._sim, ctypes.byref(col)))
    if rc != CN_OK:
      return rc, b""
    total = struct.unpack_from("<I", memoryview(big), 4)[0]
    return rc, bytes(memoryview(big)[:total])

  def collect(self) -> tuple[int, list[CollectedRecord]]:
    if self._sim is None:
      raise CnAbiError("NOT_BEGUN")
    rc = int(self._lib.bp_collect(self._sim, ctypes.byref(self._collect_struct)))
    if rc != CN_OK:
      return rc, []
    return rc, parse_collect_buffer(memoryview(self._collect_buf))

  def status(self) -> CnStatus:
    if self._sim is None:
      raise CnAbiError("NOT_BEGUN")
    st = CnStatus()
    rc = int(self._lib.bp_status(self._sim, ctypes.byref(st)))
    if rc != CN_OK:
      raise CnAbiError("STATUS_FAILED", str(rc))
    return st

  # ---- independent CN VME execution extension (cn_vme.h) -------------------
  def vme_abi_info(self) -> str:
    """Negotiate the extension. Raises VME_EXTENSION_UNAVAILABLE on a v2-only library."""
    if self._vme_abi_info is None:
      raise CnAbiError("VME_EXTENSION_UNAVAILABLE", "library does not export bp_vme_abi_info")
    buf = (ctypes.c_uint8 * 129)()
    ver = int(self._vme_abi_info(buf))
    if ver != CN_VME_ABI_VERSION:
      raise CnAbiError("VME_EXTENSION_UNAVAILABLE", f"extension version {ver}")
    if buf[128] != 0:
      raise CnAbiError("ABI_HASH_UNTERMINATED")
    got = bytes(buf[:128]).decode("ascii")
    exp = expected_abi_hash()
    if got != exp:
      raise CnAbiError("ABI_HASH_MISMATCH", f"{got} != {exp}")
    return got

  def vme_attach(self, setups: Sequence[VmeSetup]) -> None:
    """Bind identity-matched policy/range carriers; must precede the first bp_tick."""
    if self._sim is None:
      raise CnAbiError("NOT_BEGUN")
    if self._vme_attach is None:
      raise CnAbiError("VME_EXTENSION_UNAVAILABLE", "library does not export bp_vme_attach")
    # A v2-only build still exports the stub symbols; negotiation is the authority.
    self.vme_abi_info()
    if len(setups) > CN_MAX_SETUPS:
      raise CnAbiError("VME_SETUP_INVALID", f"{len(setups)} > {CN_MAX_SETUPS}")
    array = (CnVmeSetup * max(len(setups), 1))()
    keep_words: list[Any] = []
    keep_ranges: list[Any] = []
    for i, setup in enumerate(setups):
      words = (ctypes.c_uint64 * len(setup.policy_words))(*setup.policy_words)
      ranges = (CnVmeRange * len(setup.asm_ranges))()
      for j, (begin, end) in enumerate(setup.asm_ranges):
        ranges[j].begin = begin
        ranges[j].end = end
      keep_words.append(words)
      keep_ranges.append(ranges)
      c = array[i]
      c.abi_version = CN_VME_ABI_VERSION
      c.reserved0 = 0
      c.program_id = setup.program_id
      c.version = setup.version
      for k, byte in enumerate(setup.package_hash):
        c.package_hash[k] = byte
      c.program_epoch = setup.program_epoch
      c.slot_address = setup.slot_address
      c.text_base = setup.text_base
      c.text_bytes = setup.text_bytes
      for k, byte in enumerate(setup.text_sha256):
        c.text_sha256[k] = byte
      c.entry_pc = setup.entry_pc
      c.policy_words = ctypes.cast(words, ctypes.POINTER(ctypes.c_uint64))
      c.policy_word_count = len(setup.policy_words)
      c.asm_range_count = len(setup.asm_ranges)
      c.asm_ranges = ctypes.cast(ranges, ctypes.POINTER(CnVmeRange))
    ptr = ctypes.cast(array, ctypes.POINTER(CnVmeSetup)) if setups else ctypes.POINTER(CnVmeSetup)()
    rc = int(self._vme_attach(self._sim, ptr, len(setups)))
    if rc == CN_OK:
      return
    if rc == CN_ERR_ABI:
      raise CnAbiError("VME_SETUP_MISMATCH", "carrier identity/placement does not match a counted v2 setup")
    if rc == CN_ERR_STATE:
      raise CnAbiError("VME_ATTACH_AFTER_TICK", "bp_vme_attach must precede the first bp_tick")
    if rc == CN_ERR_ARGS:
      raise CnAbiError("VME_SETUP_INVALID", "malformed policy word stream or asm range table")
    raise CnAbiError("VME_ATTACH_FAILED", f"rc={rc}")

  def vme_status(self) -> CnVmeStatus:
    if self._sim is None:
      raise CnAbiError("NOT_BEGUN")
    if self._vme_status is None:
      raise CnAbiError("VME_EXTENSION_UNAVAILABLE", "library does not export bp_vme_status")
    st = CnVmeStatus()
    rc = int(self._vme_status(self._sim, ctypes.byref(st)))
    if rc != CN_OK:
      raise CnAbiError("VME_STATUS_FAILED", str(rc))
    return st

  def pop_v4_last_use(self) -> CuLastUseReceipt | None:
    """Pop one P1-committed V4 MATRIX_LAST_USE receipt, or None when empty / non-V4."""
    if self._sim is None or self._v4_lu_pop is None:
      return None
    raw = CnV4LastUseReceiptV1()
    valid = ctypes.c_uint32(0)
    rc = int(
      self._v4_lu_pop(
        self._sim,
        CN_V4_ABI_VERSION,
        ctypes.byref(raw),
        ctypes.sizeof(CnV4LastUseReceiptV1),
        ctypes.byref(valid),
      )
    )
    if rc == CN_ERR_STATE:
      return None
    if rc != CN_OK:
      raise CnAbiError("V4_LAST_USE_POP_FAILED", f"rc={rc}")
    if valid.value == 0:
      return None
    return CuLastUseReceipt(
      schema_version=int(raw.schema_version),
      task_key=TaskKey(
        launch_generation=int(raw.launch_generation),
        root_launch_generation=int(raw.root_launch_generation),
        dispatch_ordinal=int(raw.dispatch_ordinal),
        task_id=int(raw.task_id),
        context_handle=int(raw.context_handle),
      ),
      tile_id=int(raw.tile_id),
      ctx_slot=int(raw.ctx_slot),
      ctx_generation=int(raw.ctx_generation),
      program_epoch=int(raw.program_epoch),
      frame_generation=int(raw.frame_generation),
      phase_generation=int(raw.phase_generation),
      ticket_key=int(raw.ticket_key),
      release_seq=int(raw.release_seq),
      granted_pairs=int(raw.granted_pairs),
      released_pairs=int(raw.released_pairs),
      released_terminal_credits=int(raw.released_terminal_credits),
      edge_ordinal=int(raw.edge_ordinal),
    )

  def v4_echo_counters(self) -> dict[str, int] | None:
    """Read-only snapshot of V4-16 hardware late-echo drop/reject counters and inv_epoch_mask."""
    if self._sim is None or self._v4_echo_counters is None:
      return None
    raw = CnV4EchoCountersV1()
    rc = int(
      self._v4_echo_counters(
        self._sim, CN_V4_ABI_VERSION, ctypes.byref(raw), ctypes.sizeof(CnV4EchoCountersV1)
      )
    )
    if rc == CN_ERR_STATE:
      return None
    if rc != CN_OK:
      raise CnAbiError("V4_ECHO_COUNTERS_FAILED", f"rc={rc}")
    return {
      "stale_cancels": int(raw.stale_cancels),
      "stale_retires": int(raw.stale_retires),
      "stale_mem_rsps": int(raw.stale_mem_rsps),
      "reset_req_rejects": int(raw.reset_req_rejects),
      "wire_ev_refused": int(raw.wire_ev_refused),
      "cancel_faults": int(raw.cancel_faults),
      "inv_epoch_mask": int(raw.inv_epoch_mask),
    }

  def v4_frame_place(self, ctx_slot: int) -> dict[str, Any] | None:
    """Read-only snapshot of RTL physical Frame bank_base/bank_bytes for `ctx_slot`."""
    if self._sim is None or self._v4_frame_place is None:
      return None
    raw = CnV4FramePlaceV1()
    rc = int(
      self._v4_frame_place(
        self._sim, CN_V4_ABI_VERSION, int(ctx_slot), ctypes.byref(raw), ctypes.sizeof(CnV4FramePlaceV1)
      )
    )
    if rc == CN_ERR_STATE:
      return None
    if rc != CN_OK:
      raise CnAbiError("V4_FRAME_PLACE_FAILED", f"rc={rc}")
    return {
      "valid": bool(raw.valid),
      "ctx_slot": int(raw.ctx_slot),
      "ctx_generation": int(raw.ctx_generation),
      "arena_generation": int(raw.arena_generation),
      "bank_base": [int(raw.bank_base[b]) for b in range(4)],
      "bank_bytes": [int(raw.bank_bytes[b]) for b in range(4)],
    }

  def destroy(self) -> None:
    if self._sim is not None:
      self._lib.bp_destroy(self._sim)
      self._sim = None

  def __del__(self) -> None:
    self.destroy()


def build_meta(cache_dir: Path = DEFAULT_STUB.parent) -> dict[str, object]:
  return json.loads((cache_dir / "build_meta.json").read_text())  # type: ignore[no-any-return]
