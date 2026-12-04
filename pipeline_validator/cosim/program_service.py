"""PROGRAM-channel install/read/invalidate service (C024 / W1-02).

Group-side program service per W1 plan §8.2:
- INSTALL header (G2T) arms one install record for an ALREADY-REGISTERED immutable image
  (C014-schema validated metadata: program_id/version/package_hash/epoch + real text bytes).
- The Tile drives segment fetches with PROGRAM_READ_REQ (T2G); the service answers
  PROGRAM_READ_RESP (G2T) with real chunk bytes on the service data channel and the
  `hbm_chunk_len` on the wire.
- Install completion is ONLY the Tile's PROGRAM_INSTALL_ACK (installed_len + measured_hash);
  the service verifies both against the registered image and never fabricates completion.
- PROGRAM_READY records the Tile-local handle; PROGRAM_INVALIDATE -> INVALIDATE_ACK.

Host prepare validates packages, then registers immutable image identities and uploads their linked
text to HBM. Each ProgramService serves one Tile's ordered PROGRAM channel, independently of data DMA.
"""

from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass
from typing import Any

from ..execution_ir import GlobalBinding
from ..memory.allocator import AllocationHandle, MemoryInvariantError
from ..memory.byte_store import ByteStore
from ..memory.hbm_region import HBMRegion
from ..package.binding_ir import PackageError
from ..package.vme_policy import decode_policy_words
from .abi import TrustedProgramSetup, VmeSetup
from .tile_port import BoundaryMessage

CHUNK_BYTES = 64


class ProgramServiceError(RuntimeError):
  def __init__(self, code: str, detail: str = "") -> None:
    super().__init__(f"{code}: {detail}" if detail else code)
    self.code = code
    self.detail = detail


@dataclass(frozen=True)
class ProgramImage:
  """Immutable validated program image metadata (C014 schema fields + real text bytes)."""

  program_id: int
  version: int
  package_hash: bytes  # 32 bytes
  program_epoch: int
  text: bytes
  vme_policy_words: tuple[int, ...] = ()
  # Sealed text-relative asm-block intervals from binding_manifest.kernel.native_entry.
  # The install projects these; a caller may never substitute its own ranges.
  asm_ranges: tuple[tuple[int, int], ...] = ()

  def __post_init__(self) -> None:
    for name, val in (("program_id", self.program_id), ("version", self.version)):
      if isinstance(val, bool) or not isinstance(val, int) or val < 1:
        raise TypeError(f"ProgramImage.{name} must be a positive int")
    if not isinstance(self.package_hash, bytes) or len(self.package_hash) != 32:
      raise TypeError("ProgramImage.package_hash must be 32 bytes")
    if (
      isinstance(self.program_epoch, bool)
      or not isinstance(self.program_epoch, int)
      or self.program_epoch < 0
    ):
      raise TypeError("ProgramImage.program_epoch must be a non-negative int")
    if not isinstance(self.text, bytes) or not self.text:
      raise TypeError("ProgramImage.text must be non-empty bytes")
    if not isinstance(self.vme_policy_words, tuple) or not all(
      type(w) is int for w in self.vme_policy_words
    ):
      raise TypeError("ProgramImage.vme_policy_words must be a tuple of ints")
    if isinstance(self.asm_ranges, memoryview):
      object.__setattr__(self, "asm_ranges", tuple(tuple(r) for r in self.asm_ranges))
    if not isinstance(self.asm_ranges, tuple):
      raise TypeError("ProgramImage.asm_ranges must be a tuple of (begin, end) pairs")
    prev_end = 0
    for interval in self.asm_ranges:
      if not isinstance(interval, tuple) or len(interval) != 2:
        raise ValueError("each asm range must be a (begin, end) tuple")
      begin, end = interval
      if type(begin) is not int or type(end) is not int or begin < 0 or begin >= end:
        raise ValueError(f"invalid asm range {interval!r}")
      if begin % 4 or end % 4:
        raise ValueError("asm ranges must be 4-byte aligned (instruction boundaries)")
      if end > len(self.text) or begin < prev_end:
        raise ValueError("asm ranges must be ordered, non-overlapping and inside the image text")
      prev_end = end


@dataclass(frozen=True)
class TrustedVmeProgramSetup:
  """Reusable trusted C039 + C045 setup adapter payload for a Loader-verified program image.

  Binds the C039 `install_service` trusted setup identity/digest/placement to the exact
  Loader-compiled `vme_policy_store` 64-bit setup word stream under the same
  `(program_id, version, package_hash, program_epoch, slot_address)` 5-tuple.
  Fails closed if `vme_policy_words` is missing, malformed, or out of container bounds.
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
  vme_policy_words: tuple[int, ...]
  asm_ranges: tuple[tuple[int, int], ...] = ()

  def __post_init__(self) -> None:
    _ = self.to_c039_setup()
    if not isinstance(self.vme_policy_words, tuple) or not self.vme_policy_words:
      raise ValueError("TrustedVmeProgramSetup.vme_policy_words must be a non-empty tuple of ints")
    if not all(type(w) is int and 0 <= w < (1 << 64) for w in self.vme_policy_words):
      raise ValueError("TrustedVmeProgramSetup.vme_policy_words must contain 64-bit unsigned ints")
    try:
      _ = decode_policy_words(self.vme_policy_words)
    except (PackageError, ValueError) as exc:
      raise ValueError(f"malformed vme_policy_words: {exc}") from exc
    # `()` is accepted only so the legacy C045 unit adapter can still be constructed; the
    # native oneTile path requires a real sealed range table (to_native_setup fails closed).
    if isinstance(self.asm_ranges, memoryview):
      object.__setattr__(self, "asm_ranges", tuple(tuple(r) for r in self.asm_ranges))
    if not isinstance(self.asm_ranges, tuple):
      raise TypeError("TrustedVmeProgramSetup.asm_ranges must be a tuple of (begin, end) pairs")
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

  @property
  def is_vme(self) -> bool:
    return bool(decode_policy_words(self.vme_policy_words)["is_vme"])

  @property
  def policy_sha256(self) -> str:
    raw = b"".join(struct.pack("<Q", w) for w in self.vme_policy_words)
    return hashlib.sha256(raw).hexdigest()

  def to_c039_setup(self) -> TrustedProgramSetup:
    """Export the exact C ABI v2 trusted setup beat for `install_service` / `bp_begin`."""
    return TrustedProgramSetup(
      program_id=self.program_id,
      version=self.version,
      package_hash=self.package_hash,
      program_epoch=self.program_epoch,
      slot_address=self.slot_address,
      text_base=self.text_base,
      text_bytes=self.text_bytes,
      text_sha256=self.text_sha256,
      entry_pc=self.entry_pc,
    )

  def to_native_setup(self) -> VmeSetup:
    """Export the independent CN_VME_NATIVE carrier pair bound to the same v2 identity.

    A native oneTile launch must carry the sealed asm-block interval table; an empty table is
    not "no ranges", it is an unproven template and is refused before the Tile is touched.
    """
    if not self.asm_ranges:
      raise ValueError(
        "VME_RANGE_INVALID: CN_VME_NATIVE requires a non-empty sealed asm_ranges table"
      )
    return VmeSetup(
      program_id=self.program_id,
      version=self.version,
      package_hash=self.package_hash,
      program_epoch=self.program_epoch,
      slot_address=self.slot_address,
      text_base=self.text_base,
      text_bytes=self.text_bytes,
      text_sha256=self.text_sha256,
      entry_pc=self.entry_pc,
      policy_words=self.vme_policy_words,
      asm_ranges=self.asm_ranges,
    )

  def to_adapter_payload(self) -> dict[str, Any]:
    """Serialize the identity-bound C039 setup + C045 policy stream for `vme_program_policy_adapter`."""
    return {
      "program_id": self.program_id,
      "version": self.version,
      "package_hash": self.package_hash,
      "program_epoch": self.program_epoch,
      "slot_address": self.slot_address,
      "text_base": self.text_base,
      "text_bytes": self.text_bytes,
      "text_sha256": self.text_sha256,
      "entry_pc": self.entry_pc,
      "is_vme": self.is_vme,
      "policy_sha256": self.policy_sha256,
      "vme_policy_words": self.vme_policy_words,
      "asm_ranges": self.asm_ranges,
    }


@dataclass
class _InstallRecord:
  image: ProgramImage
  slot: int
  acked: bool = False
  ready_handle: int | None = None
  bytes_served: int = 0
  invalidating: bool = False


class ProgramService:
  """Serves PROGRAM channel traffic against registered immutable images."""

  def __init__(self, *, chunk_bytes: int = CHUNK_BYTES, hbm: HBMRegion | None = None) -> None:
    if isinstance(chunk_bytes, bool) or not isinstance(chunk_bytes, int) or chunk_bytes <= 0:
      raise ValueError("chunk_bytes must be a positive int")
    self.chunk_bytes = chunk_bytes
    self.hbm = hbm if hbm is not None else HBMRegion(byte_store=ByteStore())
    if self.hbm.byte_store is None:
      raise ValueError("PROGRAM reads require byte-backed HBM")
    self._sources: dict[tuple[int, int], AllocationHandle] = {}
    self._next_iova = self.hbm.base_iova
    self._epochs: dict[tuple[int, int], int] = {}
    self._images: dict[tuple[int, int], ProgramImage] = {}
    self._installs: dict[tuple[int, int, int, bytes], _InstallRecord] = {}
    self.stats = {
      "images_registered": 0,
      "installs_armed": 0,
      "chunks_served": 0,
      "text_bytes_served": 0,
      "install_acks": 0,
      "ready": 0,
      "invalidates": 0,
      "rejects": 0,
      "policy_setups_emitted": 0,
    }
  def _key3(self, f: dict) -> tuple[int, int, bytes]:
    pkg = f.get("package_hash")
    if isinstance(pkg, memoryview):
      pkg = pkg.tobytes()
    if not isinstance(pkg, bytes) or len(pkg) != 32:
      raise ProgramServiceError("BAD_PACKAGE_HASH", repr(pkg)[:60])
    return (int(f["program_id"]), int(f["version"]), pkg)

  def _key4(self, f: dict) -> tuple[int, int, int, bytes]:
    pid, ver, pkg = self._key3(f)
    return (pid, ver, int(f["program_epoch"]), pkg)

  def _lookup_image(self, program_id: int, version: int, package_hash: bytes) -> ProgramImage | None:
    image = self._images.get((program_id, version))
    return image if image is not None and image.package_hash == package_hash else None

  def register_image(self, image: ProgramImage, *, hbm_iova: int | None = None) -> None:
    key = (image.program_id, image.version)
    existing = self._images.get(key)
    if existing is not None:
      if existing == image and (hbm_iova is None or hbm_iova == self._sources[key].base_address):
        return
      raise ProgramServiceError("IMAGE_IDENTITY_CONFLICT", f"program {image.program_id} v{image.version}")
    base = self._next_iova if hbm_iova is None else hbm_iova
    handle = self.hbm.bind_external(GlobalBinding(f"program:{key[0]}:{key[1]}", base, len(image.text), "r"))
    assert self.hbm.byte_store is not None
    self.hbm.byte_store.seed_hbm(base, image.text, cycle=0)
    self._sources[key] = handle
    self._next_iova = max(self._next_iova, base + len(image.text))
    self._epochs[key] = image.program_epoch
    self._images[key] = image
    self.stats["images_registered"] += 1

  def handle_install(self, msg: BoundaryMessage) -> None:
    """PROGRAM_INSTALL (G2T): arm one install for a registered image. No completion implied."""
    if msg.message_type != "PROGRAM_INSTALL":
      raise ProgramServiceError("BAD_PROGRAM_MESSAGE", msg.message_type)
    image = self._lookup_image(*self._key3(msg.fields))
    if image is None:
      self.stats["rejects"] += 1
      raise ProgramServiceError("UNKNOWN_IMAGE", f"program {msg.fields.get('program_id')} not registered")
    if int(msg.fields["program_epoch"]) != self._epochs[(image.program_id, image.version)]:
      self.stats["rejects"] += 1
      raise ProgramServiceError("EPOCH_MISMATCH", str(msg.fields["program_epoch"]))
    key = self._key4(msg.fields)
    if key in self._installs:
      self.stats["rejects"] += 1
      raise ProgramServiceError("INSTALL_ALREADY_ARMED", f"program {image.program_id}")
    slot = int(msg.fields["slot"])
    if any(rec.slot == slot for rec in self._installs.values()):
      raise ProgramServiceError("SLOT_OCCUPIED", str(slot))
    self._installs[key] = _InstallRecord(image=image, slot=slot)
    self.stats["installs_armed"] += 1

  def handle_read_req(self, msg: BoundaryMessage) -> tuple[BoundaryMessage, bytes]:
    """PROGRAM_READ_REQ (T2G) -> (PROGRAM_READ_RESP, real chunk bytes on the data channel)."""
    if msg.message_type != "PROGRAM_READ_REQ":
      raise ProgramServiceError("BAD_PROGRAM_MESSAGE", msg.message_type)
    image = self._lookup_image(*self._key3(msg.fields))
    if image is None:
      self.stats["rejects"] += 1
      raise ProgramServiceError("UNKNOWN_IMAGE", f"program {msg.fields.get('program_id')} not registered")
    rec = self._installs.get(self._key4(msg.fields))
    if rec is None:
      self.stats["rejects"] += 1
      raise ProgramServiceError("READ_WITHOUT_INSTALL", f"program {image.program_id}")
    if rec.acked or rec.invalidating:
      raise ProgramServiceError("READ_AFTER_INSTALL", f"program {image.program_id}")
    offset = rec.bytes_served  # v5 wire has no offset: the ordered request consumes the next chunk.
    size = min(len(image.text) - offset, self.chunk_bytes)
    if size <= 0:
      raise ProgramServiceError("READ_PAST_IMAGE", f"offset {offset} len {len(image.text)}")
    assert self.hbm.byte_store is not None
    try:
      (segment,) = self.hbm.resolve(self._sources[(image.program_id, image.version)], offset, size, "r")
      chunk = self.hbm.byte_store.read_hbm(segment.address, size)
    except MemoryInvariantError as exc:
      raise ProgramServiceError("PROGRAM_SOURCE_UNAVAILABLE", str(exc)) from exc
    rec.bytes_served += len(chunk)
    self.stats["chunks_served"] += 1
    self.stats["text_bytes_served"] += len(chunk)
    resp = BoundaryMessage(
      message_type="PROGRAM_READ_RESP",
      channel="PROGRAM",
      direction="G2T",
      fields={**msg.fields, "hbm_chunk_len": len(chunk)},
      message_seq=0,
    )
    _ = resp.pack_wire()
    return resp, chunk

  def handle_install_ack(self, msg: BoundaryMessage) -> None:
    """PROGRAM_INSTALL_ACK (T2G): the ONLY install completion; verify len + measured hash."""
    if msg.message_type != "PROGRAM_INSTALL_ACK":
      raise ProgramServiceError("BAD_PROGRAM_MESSAGE", msg.message_type)
    rec = self._installs.get(self._key4(msg.fields))
    if rec is None:
      self.stats["rejects"] += 1
      raise ProgramServiceError("ACK_WITHOUT_INSTALL", str(msg.fields.get("program_id")))
    if rec.acked:
      self.stats["rejects"] += 1
      raise ProgramServiceError("DUPLICATE_INSTALL_ACK", f"program {rec.image.program_id}")
    installed_len = int(msg.fields["installed_len"])
    measured = msg.fields.get("measured_hash")
    if isinstance(measured, memoryview):
      measured = measured.tobytes()
    if installed_len != len(rec.image.text):
      raise ProgramServiceError("INSTALL_LEN_MISMATCH", f"{installed_len} != {len(rec.image.text)}")
    if measured != hashlib.sha256(rec.image.text).digest():
      raise ProgramServiceError("INSTALL_HASH_MISMATCH", f"program {rec.image.program_id}")
    if rec.bytes_served != installed_len or rec.invalidating:
      raise ProgramServiceError("INCOMPLETE_INSTALL", f"served {rec.bytes_served} bytes")
    rec.acked = True
    self.stats["install_acks"] += 1

  def handle_ready(self, msg: BoundaryMessage) -> int:
    """PROGRAM_READY (G2T): authorize the Tile-local handle after the verified ACK."""
    if msg.message_type != "PROGRAM_READY":
      raise ProgramServiceError("BAD_PROGRAM_MESSAGE", msg.message_type)
    rec = self._installs.get(self._key4(msg.fields))
    if rec is None or not rec.acked or rec.invalidating:
      self.stats["rejects"] += 1
      raise ProgramServiceError("READY_WITHOUT_ACK", str(msg.fields.get("program_id")))
    if rec.ready_handle is not None:
      raise ProgramServiceError("DUPLICATE_READY", str(rec.ready_handle))
    rec.ready_handle = int(msg.fields["local_handle"])
    self.stats["ready"] += 1
    return rec.ready_handle

  def handle_invalidate(self, msg: BoundaryMessage) -> None:
    """Serialize invalidation. Keep the occupied record until the real Tile ACK."""
    if msg.message_type != "PROGRAM_INVALIDATE":
      raise ProgramServiceError("BAD_PROGRAM_MESSAGE", msg.message_type)
    rec = self._installs.get(self._key4(msg.fields))
    if rec is None:
      self.stats["rejects"] += 1
      raise ProgramServiceError("INVALIDATE_WITHOUT_INSTALL", str(msg.fields.get("program_id")))
    if rec.invalidating:
      raise ProgramServiceError("DUPLICATE_INVALIDATE", str(rec.slot))
    rec.invalidating = True

  def handle_invalidate_ack(self, msg: BoundaryMessage) -> None:
    key = self._key4(msg.fields)
    rec = self._installs.get(key)
    if msg.message_type != "INVALIDATE_ACK" or rec is None or not rec.invalidating:
      raise ProgramServiceError("UNEXPECTED_INVALIDATE_ACK")
    self._drop_record(key)
    self.stats["invalidates"] += 1

  def _drop_record(self, key: tuple[int, int, int, bytes]) -> None:
    del self._installs[key]
    self._epochs[(key[0], key[1])] = key[2] + 1

  def abort_install(self, msg: BoundaryMessage) -> None:
    key = self._key4(msg.fields)
    rec = self._installs.get(key)
    if rec is None or rec.acked:
      raise ProgramServiceError("NO_PENDING_INSTALL")
    self._drop_record(key)

  def reset(self) -> None:
    """Drop Tile transaction state; preserve immutable host registrations and uploaded HBM bytes."""
    for key in list(self._installs):
      self._drop_record(key)

  def install_complete(self, program_id: int, version: int, package_hash: bytes) -> bool:
    img = self._lookup_image(program_id, version, package_hash)
    if img is None:
      return False
    rec = self._installs.get((program_id, version, self._epochs[(program_id, version)], package_hash))
    return rec is not None and rec.acked and not rec.invalidating

  def trusted_vme_setup(
    self,
    program_id: int,
    version: int,
    package_hash: bytes,
    *,
    slot_address: int,
    text_base: int | None = None,
    entry_pc: int | None = None,
    epoch: int | None = None,
  ) -> TrustedVmeProgramSetup:
    """Build a trusted C039 + C045 setup adapter payload from a registered Loader-verified image."""
    image = self._lookup_image(program_id, version, package_hash)
    if image is None:
      self.stats["rejects"] += 1
      raise ProgramServiceError("UNKNOWN_IMAGE", f"program {program_id} v{version} not registered")
    expected_epoch = self._epochs[(image.program_id, image.version)]
    use_epoch = expected_epoch if epoch is None else epoch
    if use_epoch != expected_epoch:
      self.stats["rejects"] += 1
      raise ProgramServiceError("EPOCH_MISMATCH", f"{use_epoch} != {expected_epoch}")
    if not image.vme_policy_words:
      self.stats["rejects"] += 1
      raise ProgramServiceError("MISSING_VME_POLICY", f"program {image.program_id} has no sealed policy")
    base = slot_address if text_base is None else text_base
    entry = base if entry_pc is None else entry_pc
    try:
      setup = TrustedVmeProgramSetup(
        program_id=image.program_id,
        version=image.version,
        package_hash=image.package_hash,
        program_epoch=use_epoch,
        slot_address=slot_address,
        text_base=base,
        text_bytes=len(image.text),
        text_sha256=hashlib.sha256(image.text).digest(),
        entry_pc=entry,
        vme_policy_words=image.vme_policy_words,
        asm_ranges=image.asm_ranges,
      )
    except ValueError as exc:
      self.stats["rejects"] += 1
      raise ProgramServiceError("MALFORMED_VME_POLICY", str(exc)) from exc
    self.stats["policy_setups_emitted"] += 1
    return setup

  def policy_words_for_install(self, msg: BoundaryMessage) -> tuple[int, ...]:
    """Transport reader: return verified `vme_policy_words` for a live armed PROGRAM install."""
    if msg.message_type not in ("PROGRAM_INSTALL", "PROGRAM_READY"):
      raise ProgramServiceError("BAD_PROGRAM_MESSAGE", msg.message_type)
    rec = self._installs.get(self._key4(msg.fields))
    if rec is None or rec.invalidating:
      self.stats["rejects"] += 1
      raise ProgramServiceError("UNKNOWN_INSTALL", str(msg.fields.get("program_id")))
    if not rec.image.vme_policy_words:
      self.stats["rejects"] += 1
      raise ProgramServiceError(
        "MISSING_VME_POLICY", f"program {rec.image.program_id} has no sealed policy"
      )
    try:
      _ = decode_policy_words(rec.image.vme_policy_words)
    except (PackageError, ValueError) as exc:
      self.stats["rejects"] += 1
      raise ProgramServiceError("MALFORMED_VME_POLICY", str(exc)) from exc
    return rec.image.vme_policy_words

  def snapshot(self) -> dict:
    return {
      "stats": dict(self.stats),
      "installs": {
        f"p{pid}:v{version}:e{epoch}": {
          "slot": rec.slot,
          "epoch": epoch,
          "package_hash": rec.image.package_hash.hex(),
          "invalidating": rec.invalidating,
          "acked": rec.acked,
          "ready_handle": rec.ready_handle,
          "bytes_served": rec.bytes_served,
          "image_bytes": len(rec.image.text),
          "policy_word_count": len(rec.image.vme_policy_words),
        }
        for (pid, version, epoch, _hash), rec in self._installs.items()
      },
    }
