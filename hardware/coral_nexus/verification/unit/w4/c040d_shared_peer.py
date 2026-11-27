"""Test transport only: the C040d shared-L1 bench FIFOs call the actual C023 MemoryService.

One real HBM region and one real byte store back two independent service
ledgers: the MFE external leg (``mfe`` endpoint) and the C031 cache/outbridge
external leg (``l2`` endpoint). Separate ledgers keep the two requesters'
independently allocated wire transaction ids from colliding while both still
move the same HBM bytes. No L1 execution, expected-data model, simulated
completion timer or response fabrication lives here. Every compiled
bench/mutant gets its own endpoints, service state and durable transcript.
"""

from __future__ import annotations

import json
import os
import selectors
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

from pipeline_validator.cosim.memory_service import MEM_OP_READ, MEM_OP_WRITE, MemoryService, MemRequest
from pipeline_validator.execution_ir import GlobalBinding
from pipeline_validator.memory.byte_store import ByteStore
from pipeline_validator.memory.hbm_region import HBMRegion

BASE = 0x100000
SIZE = 4096
# (binding_id, generation) -> (name, base, permissions, seed salt)
BINDINGS = {(21, 1): ("c040d_src", BASE, "r", 0), (22, 1): ("c040d_dst", BASE + SIZE, "rw", 5)}
ENDPOINTS = ("mfe", "l2")


def seed_byte(binding_offset: int, salt: int) -> int:
  """The seeded HBM byte at a binding offset (host cycle-0 seed, mirrored by the bench)."""
  return (binding_offset * 17 + (binding_offset // 64) * 13 + 3 + salt) & 255


def make_services() -> dict[str, MemoryService]:
  store = ByteStore()
  hbm = HBMRegion(byte_store=store)
  services = {name: MemoryService(hbm, store) for name in ENDPOINTS}
  for (_bid, generation), (name, base, permissions, salt) in BINDINGS.items():
    hbm.bind_external(GlobalBinding(name, base, SIZE, permissions))
    store.seed_hbm(base, bytes(seed_byte(i, salt) for i in range(SIZE)))
    for service in services.values():
      service.register_binding(name, base, SIZE, permissions, generation=generation)
  return services


class Peer:
  """One bench endpoint: R (read), W (write), T (terminal ack), D (assert closed)."""

  def __init__(self, service: MemoryService) -> None:
    self.service = service
    self.requests: list[dict[str, int]] = []
    self.writes: list[dict[str, int | str]] = []
    self.terminals: list[dict[str, int]] = []
    self.done = False

  def _submit(self, rest: list[str], kind: str) -> tuple[int, int, bytes | None]:
    expected = 12 if kind == "W" else 11
    if len(rest) != expected:
      raise ValueError(f"{kind} MEM_REQ must carry the exact transport field count")
    txn, sid, count, bid, bgen, off, length, ctx, cgen, arena, scope = (int(word, 16) for word in rest[:11])
    try:
      name, _base, _permissions, _salt = BINDINGS[(bid, bgen)]
    except KeyError as exc:
      raise ValueError(f"unknown binding {bid}:{bgen}") from exc
    payload = None
    if kind == "W":
      # The bench prints the payload zero-padded; to_bytes rejects any nonzero
      # byte beyond the length field.
      payload = int(rest[11], 16).to_bytes(length, "little")
    response = self.service.submit_mem_req(
      MemRequest(
        tile_id=0,
        ctx_slot=ctx,
        ctx_generation=cgen,
        txn_id=txn,
        slice_id=sid,
        slice_count=count,
        arena_alloc_gen=arena,
        binding_name=name,
        binding_generation=bgen,
        binding_offset=off,
        scope_epoch=scope,
        mem_op=MEM_OP_READ if kind == "R" else MEM_OP_WRITE,
        length=length,
        payload=payload,
      )
    )
    self.requests.append(
      {
        "txn": txn,
        "op": MEM_OP_READ if kind == "R" else MEM_OP_WRITE,
        "offset": off,
        "length": length,
        "ctx": ctx,
        "generation": cgen,
        "binding": bid,
        "binding_generation": bgen,
        "arena": arena,
        "scope": scope,
      }
    )
    if kind == "W":
      assert payload is not None
      self.writes.append({"txn": txn, "offset": off, "length": length, "bytes": payload.hex()})
    return response.status, response.visibility, response.data

  def transact(self, line: str) -> str:
    words = line.split()
    kind, rest = words[0], words[1:]
    if kind == "R":
      status, _visibility, data = self._submit(rest, kind)
      if data is None:
        raise ValueError("MemoryService read returned no bytes")
      return f"{status:x} {int.from_bytes(data, 'little'):0128x}\n"
    if kind == "W":
      status, visibility, _data = self._submit(rest, kind)
      return f"{status:x} {visibility:x}\n"
    if kind == "T":
      txn, sid, count, final = [int(word, 16) for word in rest]
      self.service.terminal_ack(txn, sid, count, ("COMPLETED", "ISOLATED", "FAULTED")[final])
      self.terminals.append({"txn": txn, "final": final})
      return "0\n"
    if kind == "D":
      self.service.assert_closed()
      self.done = True
      return "0\n"
    raise ValueError(f"unknown RTL service command {kind!r}")


@contextmanager
def serve(evidence: Path, labels: Sequence[str]) -> Iterator[None]:
  selector = selectors.DefaultSelector()
  streams: dict[str, tuple[int, int]] = {}
  peers: dict[str, Peer] = {}
  # Both endpoints of one bench label move the same HBM bytes.
  ledgers: dict[str, dict[str, MemoryService]] = {}
  buffers: dict[str, bytes] = {}
  errors: dict[str, str] = {}
  stop = threading.Event()
  for label in labels:
    for endpoint in ENDPOINTS:
      name = f"{label}.{endpoint}"
      request_path, response_path = (evidence / f"{name}.{suffix}" for suffix in ("req", "rsp"))
      os.mkfifo(request_path)
      os.mkfifo(response_path)
      request_fd = os.open(request_path, os.O_RDWR | os.O_NONBLOCK)
      response_fd = os.open(response_path, os.O_RDWR | os.O_NONBLOCK)
      streams[name] = (request_fd, response_fd)
      buffers[name] = b""
      selector.register(request_fd, selectors.EVENT_READ, name)

  def run() -> None:
    while not stop.is_set():
      for key, _events in selector.select(0.1):
        name = key.data
        request_fd, response_fd = streams[name]
        buffers[name] += os.read(request_fd, 65536)
        while b"\n" in buffers[name]:
          raw, buffers[name] = buffers[name].split(b"\n", 1)
          if not raw:
            continue
          if name not in peers:
            label, endpoint = name.rsplit(".", 1)
            if label not in ledgers:
              ledgers[label] = make_services()
            peers[name] = Peer(ledgers[label][endpoint])
          peer = peers[name]
          line = raw.decode()
          try:
            answer = peer.transact(line)
          except Exception as exc:
            errors[name] = f"{type(exc).__name__}: {exc}"
            answer = "ffffffff 0\n"
          with (evidence / f"{name}.service.log").open("a") as log:
            log.write(f"> {line}\n< {answer}")
          os.write(response_fd, answer.encode())

  thread = threading.Thread(target=run, name="c040d-shared-service", daemon=True)
  thread.start()
  try:
    yield
  finally:
    stop.set()
    thread.join(timeout=5)
    selector.close()
    for request_fd, response_fd in streams.values():
      os.close(request_fd)
      os.close(response_fd)
    report = {
      name: {
        "done": peer.done,
        "requests": peer.requests,
        "writes": peer.writes,
        "terminals": peer.terminals,
        "service": peer.service.snapshot(),
        "error": errors.get(name),
      }
      for name, peer in peers.items()
    }
    (evidence / "memory-service.json").write_text(json.dumps(report, indent=2) + "\n")
    if thread.is_alive():
      raise RuntimeError("MemoryService peer failed to shut down")
