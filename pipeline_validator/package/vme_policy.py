"""Loader-side VME mode/transition/chain policy compiler for the C039->C045 install chain.

Consumes the existing C014/C037 `cn_package/v1` binding manifest (never inventing a new
package schema) together with the sealed C012/C020 mode-table definitions
(`protocol/w3_vme_mode_tables_v1.json`) and optional separately-sealed template tables
(for future C048 tail templates), validates all static C012/F1..F8 bounds, and lowers the
policy into the deterministic 64-bit setup word stream consumed by `vme_policy_store.sv`.
"""

from __future__ import annotations

import hashlib
import json
import struct
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .binding_ir import ABI_PATH, PackageError, kernel_registration, mode_tables

# -----------------------------------------------------------------------------
# Hardware container limits & setup-word opcodes (mirror vme_policy_store.sv)
# -----------------------------------------------------------------------------
MAX_MODES = 8
MAX_CHAINS = 8
MAX_TILES = 16

STATE_NONE = 0
STATE_CLEARED = 1
STATE_MODE_BASE = 2

POL_OP_HEADER = 0x01
POL_OP_MODE = 0x02
POL_OP_TRANS = 0x03
POL_OP_CHAIN = 0x04
POL_OP_COMMIT = 0x05

DRAIN_VTMV_VT = 1 << 0
DRAIN_VFNCVTBF16 = 1 << 1
DRAIN_VSE16 = 1 << 2
DEFAULT_DRAIN_WHITELIST = DRAIN_VTMV_VT | DRAIN_VFNCVTBF16 | DRAIN_VSE16

SEED_VTZERO = 1 << 0
SEED_VTMV_TV = 1 << 1
SEED_VTLE = 1 << 2
SEED_METHOD_BITS: dict[str, int] = {"vtzero": SEED_VTZERO, "vtmv": SEED_VTMV_TV, "tile_load": SEED_VTLE}

_ABI_CACHE: dict[str, Any] | None = None


def _abi() -> dict[str, Any]:
  global _ABI_CACHE
  if _ABI_CACHE is None:
    _ABI_CACHE = json.loads(ABI_PATH.read_text())
  return _ABI_CACHE


def _sealed_tables() -> dict[str, Any]:
  """The sealed table set is the contract's union (C012 reference/tail + the C048 templates)."""
  return mode_tables()


def _limit_val(node: Any) -> Any:
  if isinstance(node, dict):
    for key in ("value", "values", "lmul"):
      if key in node:
        return node[key]
  return node


def mtype_value(tm: int, tk: int, mtwiden: int) -> int:
  """Upstream Zvt MtypeValue encoding: tm[23:10] | tk[7:5] | mtwiden[1:0]."""
  return ((tm & 0x3FFF) << 10) | ((tk & 0x7) << 5) | (mtwiden & 0x3)


@dataclass(frozen=True)
class ModeEntry:
  index: int
  name: str
  tm: int
  tk: int
  mtwiden: int
  mtype: int
  vtype: int
  enabled: bool


@dataclass(frozen=True)
class TransitionEntry:
  from_state: int
  to_state: int
  restore: bool


@dataclass(frozen=True)
class ChainEntry:
  index: int
  chain_id: int
  dst_tile_mask: int
  allow_first: bool
  allow_continue: bool
  allow_final: bool
  allow_single_first_final: bool
  seed_method_mask: int


@dataclass(frozen=True)
class VmePolicyPayload:
  """Immutable compiled per-program-slot policy ready for the C039 install setup chain."""

  is_vme: bool
  mode_table_name: str
  allow_interblock_vset: bool
  modes: tuple[ModeEntry, ...]
  transitions: tuple[TransitionEntry, ...]
  chains: tuple[ChainEntry, ...]
  drain_whitelist_mask: int
  wait_event_mask: int
  seed_method_mask: int

  def to_setup_words(self) -> tuple[int, ...]:
    """Encode into deterministic 64-bit setup words matching `vme_policy_store.sv`."""
    words: list[int] = []
    hdr = (
      (POL_OP_HEADER << 56)
      | ((1 if self.is_vme else 0) << 55)
      | ((1 if self.allow_interblock_vset else 0) << 54)
      | ((len(self.modes) & 0xFF) << 40)
      | ((len(self.chains) & 0xFF) << 32)
      | ((self.drain_whitelist_mask & 0xFF) << 24)
      | ((self.wait_event_mask & 0xFFFF) << 8)
      | (self.seed_method_mask & 0xFF)
    )
    words.append(hdr)
    if self.is_vme:
      for m in self.modes:
        w = (
          (POL_OP_MODE << 56)
          | ((m.index & 0xF) << 52)
          | ((1 if m.enabled else 0) << 51)
          | ((m.vtype & 0x1FF) << 42)
          | (m.mtype & 0xFFFFFF)
        )
        words.append(w)
      for t in self.transitions:
        w = (
          (POL_OP_TRANS << 56)
          | ((t.from_state & 0xFF) << 48)
          | ((t.to_state & 0xFF) << 40)
          | ((1 if t.restore else 0) << 39)
        )
        words.append(w)
      for c in self.chains:
        w = (
          (POL_OP_CHAIN << 56)
          | ((c.index & 0xFF) << 48)
          | ((c.chain_id & 0xFF) << 40)
          | ((c.dst_tile_mask & 0xFFFF) << 24)
          | ((1 if c.allow_first else 0) << 23)
          | ((1 if c.allow_continue else 0) << 22)
          | ((1 if c.allow_final else 0) << 21)
          | ((1 if c.allow_single_first_final else 0) << 20)
          | ((c.seed_method_mask & 0xF) << 16)
        )
        words.append(w)
    words.append(POL_OP_COMMIT << 56)
    return tuple(words)

  def policy_sha256(self) -> str:
    raw = b"".join(struct.pack("<Q", w) for w in self.to_setup_words())
    return hashlib.sha256(raw).hexdigest()


def validate_mode_table_static(
  table: Mapping[str, Any], *, path: str = "$.mode_table"
) -> tuple[tuple[ModeEntry, ...], tuple[TransitionEntry, ...], bool]:
  """Static C012/F8 validation of a per-kernel mode/transition table.

  Raises ``PackageError`` on any out-of-bounds field, disabled-mode enablement,
  missing ``restore: true`` on ``CLEARED -> mode``, duplicate, or unreachable mode.
  """
  abi = _abi()
  limits = abi["mode_table_schema"]["limits"]
  tk_max = {int(k): int(_limit_val(v)) for k, v in limits["tk_max_by_mtwiden"].items()}
  tm_max = int(_limit_val(limits["tm_max"]))
  mtwiden_ok = {int(x) for x in _limit_val(limits["mtwiden_values"])}
  disabled_mtwiden = {int(x) for x in _limit_val(limits["disabled_mtwiden"])}
  lmul_by_sew = {int(k): int(_limit_val(v)) for k, v in limits["vtype_lmul_by_sew"].items()}

  raw_modes = table.get("modes")
  if not isinstance(raw_modes, Sequence) or not raw_modes:
    raise PackageError("MODE_TABLE_EMPTY", f"{path}.modes")
  if len(raw_modes) > MAX_MODES:
    raise PackageError("MODE_TABLE_TOO_LARGE", f"{path}.modes", f"{len(raw_modes)} > {MAX_MODES}")

  seen_names: set[str] = set()
  name_to_state: dict[str, int] = {"NONE": STATE_NONE, "CLEARED": STATE_CLEARED}
  enabled_names: set[str] = set()
  modes: list[ModeEntry] = []

  for idx, m in enumerate(raw_modes):
    mpath = f"{path}.modes[{idx}]"
    if not isinstance(m, Mapping):
      raise PackageError("WRONG_TYPE", mpath)
    name = m.get("name")
    if not isinstance(name, str) or not name:
      raise PackageError("MODE_FIELD_MISSING", f"{mpath}.name")
    if name in ("NONE", "CLEARED"):
      raise PackageError("CLEARED_IS_NOT_A_MODE", f"{mpath}.name", name)
    if name in seen_names:
      raise PackageError("MODE_DUPLICATE", f"{mpath}.name", name)
    seen_names.add(name)

    for key in ("tm", "tk", "mtwiden", "mtype", "vtype"):
      if key not in m or type(m[key]) is not int:
        raise PackageError("MODE_FIELD_MISSING", f"{mpath}.{key}")
    tm, tk, mtwiden, mtype, vtype = (
      int(m["tm"]),
      int(m["tk"]),
      int(m["mtwiden"]),
      int(m["mtype"]),
      int(m["vtype"]),
    )
    enabled = bool(m.get("enabled", True))
    if "enabled" in m and type(m["enabled"]) is not bool:
      raise PackageError("WRONG_TYPE", f"{mpath}.enabled")

    if mtype != mtype_value(tm, tk, mtwiden):
      raise PackageError(
        "MTYPE_MISMATCH",
        f"{mpath}.mtype",
        f"{mtype} != MtypeValue({tm}, {tk}, {mtwiden}) = {mtype_value(tm, tk, mtwiden)}",
      )
    if mtwiden not in mtwiden_ok:
      raise PackageError("MTWIDEN_OUT_OF_BOUNDS", f"{mpath}.mtwiden", str(mtwiden))
    kmax = tk_max.get(mtwiden)
    if kmax is not None and (tk < 0 or tk > kmax):
      raise PackageError("TK_ABOVE_CLAMP", f"{mpath}.tk", f"{tk} > {kmax}")
    if tm < 0 or tm > tm_max:
      raise PackageError("TM_ABOVE_CLAMP", f"{mpath}.tm", f"{tm} > {tm_max}")
    if enabled and mtwiden in disabled_mtwiden:
      raise PackageError("DISABLED_MTWIDEN_ENABLED", f"{mpath}.mtwiden", f"mtwiden={mtwiden} disabled")
    if vtype < 0 or (vtype >> 9) != 0:
      raise PackageError("VTYPE_RESERVED_BITS", f"{mpath}.vtype", f"{vtype:#x}")
    if enabled and mtwiden != 0:
      sew = (vtype >> 3) & 0x7
      derived = lmul_by_sew.get(sew)
      if derived is None or (vtype & 0x7) != derived:
        raise PackageError("VTYPE_LMUL_NOT_DERIVED", f"{mpath}.vtype", f"{vtype:#x}")

    name_to_state[name] = STATE_MODE_BASE + idx
    if enabled:
      enabled_names.add(name)
    modes.append(
      ModeEntry(
        index=idx, name=name, tm=tm, tk=tk, mtwiden=mtwiden, mtype=mtype, vtype=vtype, enabled=enabled
      )
    )

  raw_trans = table.get("transitions")
  if not isinstance(raw_trans, Sequence) or not raw_trans:
    raise PackageError("TRANSITIONS_EMPTY", f"{path}.transitions")

  seen_edges: set[tuple[str, str]] = set()
  transitions: list[TransitionEntry] = []
  allow_interblock_vset = False
  adj: dict[str, set[str]] = {}

  for tidx, t in enumerate(raw_trans):
    tpath = f"{path}.transitions[{tidx}]"
    if not isinstance(t, Mapping):
      raise PackageError("WRONG_TYPE", tpath)
    src = t.get("from")
    dst = t.get("to")
    if not isinstance(src, str) or (src not in enabled_names and src not in ("NONE", "CLEARED")):
      raise PackageError("TRANSITION_UNKNOWN_MODE", f"{tpath}.from", repr(src))
    if not isinstance(dst, str) or (dst not in enabled_names and dst not in ("NONE", "CLEARED")):
      raise PackageError("TRANSITION_UNKNOWN_MODE", f"{tpath}.to", repr(dst))
    edge = (src, dst)
    if edge in seen_edges:
      raise PackageError("TRANSITION_DUPLICATE", tpath, f"{src} -> {dst}")
    seen_edges.add(edge)
    restore = bool(t.get("restore", False))
    if src == "CLEARED" and dst != "CLEARED" and t.get("restore") is not True:
      raise PackageError("RESTORE_PREAMBLE_NOT_REQUIRED", tpath, f"CLEARED -> {dst} needs restore: true")
    if dst == "CLEARED":
      allow_interblock_vset = True
    adj.setdefault(src, set()).add(dst)
    transitions.append(
      TransitionEntry(from_state=name_to_state[src], to_state=name_to_state[dst], restore=restore)
    )

  # Reachability check: every enabled mode must be reachable from NONE.
  reach: set[str] = {"NONE"}
  frontier = ["NONE"]
  while frontier:
    cur = frontier.pop()
    for nxt in adj.get(cur, ()):
      if nxt not in reach:
        reach.add(nxt)
        frontier.append(nxt)
  unreachable = sorted(enabled_names - reach)
  if unreachable:
    raise PackageError("MODE_UNREACHABLE", f"{path}.modes", ", ".join(unreachable))

  return tuple(modes), tuple(transitions), allow_interblock_vset


def _compile_payload(
  package: Mapping[str, Any],
  *,
  custom_mode_tables: Mapping[str, Mapping[str, Any]] | None = None,
  chain_dst_masks: Mapping[int, int] | None = None,
  drain_whitelist_mask: int = DEFAULT_DRAIN_WHITELIST,
) -> VmePolicyPayload:
  """Compile a verified `cn_package/v1` dict into its policy payload (no pin verification).

  Supports both the frozen C012 tables (`reference`, `tail`) and separately-sealed
  custom template tables passed via `custom_mode_tables` (never a global whitelist).
  """
  kernels = package["binding_manifest"]["kernels"]
  if not kernels:
    raise PackageError("EMPTY_MANIFEST", "$.binding_manifest.kernels")
  entry = kernels[0]
  mode_table_name = "none" if entry.get("entry_class") == "cu_frame" else str(entry["mode_table"])

  # Scalar kernels carry no VME mode table: emit non-VME policy (fail-closed on VME ops).
  if mode_table_name == "none":
    return VmePolicyPayload(
      is_vme=False,
      mode_table_name="none",
      allow_interblock_vset=False,
      modes=(),
      transitions=(),
      chains=(),
      drain_whitelist_mask=0,
      wait_event_mask=0,
      seed_method_mask=0,
    )

  table_obj: Mapping[str, Any] | None = None
  if custom_mode_tables is not None and mode_table_name in custom_mode_tables:
    table_obj = custom_mode_tables[mode_table_name]
  else:
    sealed = _sealed_tables()
    if mode_table_name in sealed and isinstance(sealed[mode_table_name], Mapping):
      table_obj = sealed[mode_table_name]
  if table_obj is None:
    raise PackageError("MODE_TABLE_UNKNOWN", "$.binding_manifest.kernels[0].mode_table", mode_table_name)

  modes, transitions, allow_interblock_vset = validate_mode_table_static(
    table_obj, path=f"$.mode_tables.{mode_table_name}"
  )

  # Seed method declared in binding_manifest.initial
  initial_method = entry["initial"]["method"]
  if initial_method not in SEED_METHOD_BITS:
    raise PackageError("BAD_INITIAL", "$.binding_manifest.kernels[0].initial.method", repr(initial_method))
  seed_mask = SEED_METHOD_BITS[initial_method]

  # Chains declared in binding_manifest.region.chains
  region = entry["region"]
  raw_chains = region["chains"]
  if len(raw_chains) > MAX_CHAINS:
    raise PackageError(
      "CHAIN_TABLE_TOO_LARGE",
      "$.binding_manifest.kernels[0].region.chains",
      f"{len(raw_chains)} > {MAX_CHAINS}",
    )
  abi_kinds = set(_abi()["declaration"]["kinds"])
  chains: list[ChainEntry] = []
  seen_cids: set[int] = set()
  for idx, ch in enumerate(raw_chains):
    cpath = f"$.binding_manifest.kernels[0].region.chains[{idx}]"
    cid = ch["id"]
    if type(cid) is not int or cid < 0 or cid > 255:
      raise PackageError("BAD_CHAIN_ID", f"{cpath}.id", repr(cid))
    if cid in seen_cids:
      raise PackageError("DUPLICATE_CHAIN_ID", f"{cpath}.id", str(cid))
    seen_cids.add(cid)

    steps = list(ch["steps"])
    if any(s not in abi_kinds for s in steps):
      raise PackageError("UNKNOWN_KIND", f"{cpath}.steps", repr(steps))
    if not steps or steps[0] != "CHAIN_FIRST":
      raise PackageError("CONTINUE_WITHOUT_FIRST", f"{cpath}.steps")
    if steps.count("CHAIN_FIRST") != 1:
      raise PackageError("DUPLICATE_FIRST", f"{cpath}.steps")
    if steps.count("CHAIN_FINAL") != 1:
      raise PackageError("END_WITH_OPEN_CHAIN", f"{cpath}.steps")
    if steps[-1] != "CHAIN_FINAL":
      raise PackageError("ACCUMULATE_AFTER_FINAL", f"{cpath}.steps")

    # Destination tile group mask: default maps chain_id to mt{cid} (1 << (cid % MAX_TILES))
    # unless explicitly overridden by caller/template binding.
    if chain_dst_masks is not None and cid in chain_dst_masks:
      dst_mask = int(chain_dst_masks[cid]) & ((1 << MAX_TILES) - 1)
    else:
      dst_mask = 1 << (cid % MAX_TILES)
    if dst_mask == 0:
      raise PackageError("EMPTY_CHAIN_DST_MASK", f"{cpath}.id", str(cid))

    has_continue = "CHAIN_CONTINUE" in steps
    allow_single = len(steps) == 2 and steps[0] == "CHAIN_FIRST" and steps[1] == "CHAIN_FINAL"
    chains.append(
      ChainEntry(
        index=idx,
        chain_id=cid,
        dst_tile_mask=dst_mask,
        allow_first=True,
        allow_continue=has_continue,
        allow_final=True,
        allow_single_first_final=allow_single or not has_continue,
        seed_method_mask=seed_mask,
      )
    )

  # Wait/completion event whitelist derived from declared binding_manifest.events
  events = entry["events"]
  wait_event_mask = 0
  for eidx, _ename in enumerate(sorted(events.keys())):
    if eidx < 16:
      wait_event_mask |= 1 << eidx

  payload = VmePolicyPayload(
    is_vme=True,
    mode_table_name=mode_table_name,
    allow_interblock_vset=allow_interblock_vset,
    modes=modes,
    transitions=transitions,
    chains=tuple(chains),
    drain_whitelist_mask=drain_whitelist_mask & 0xFF,
    wait_event_mask=wait_event_mask & 0xFFFF,
    seed_method_mask=seed_mask,
  )
  return payload


def compile_vme_policy(
  package: Mapping[str, Any],
  *,
  custom_mode_tables: Mapping[str, Mapping[str, Any]] | None = None,
  chain_dst_masks: Mapping[int, int] | None = None,
  drain_whitelist_mask: int = DEFAULT_DRAIN_WHITELIST,
) -> VmePolicyPayload:
  """The production entry: compile the payload, then require the sealed policy pin to match it.

  binding_manifest.vme.policy_pin (C048 reopen): a vme_frame kernel's package identity binds the
  ACTUAL policy content; the pinned stream must be the stream these sealed inputs compile to.
  """
  payload = _compile_payload(
    package,
    custom_mode_tables=custom_mode_tables,
    chain_dst_masks=chain_dst_masks,
    drain_whitelist_mask=drain_whitelist_mask,
  )
  entry = package["binding_manifest"]["kernels"][0]
  registration = kernel_registration(str(entry.get("kernel_id", "")))
  if (registration or {}).get("launch_rule") == "vme_frame":
    pin = entry.get("policy_pin")
    if not isinstance(pin, dict) or pin.get("policy_sha256") != payload.policy_sha256():
      raise PackageError(
        "POLICY_PIN_MISMATCH",
        "$.binding_manifest.kernels[0].policy_pin.policy_sha256",
        "the pinned policy is not the policy these sealed inputs compile to",
      )
  return payload


def policy_payload_for(package: Mapping[str, Any]) -> VmePolicyPayload:
  """The ONE payload compiler the build and the C014 consumer call: it derives the payload from
  the package's real kernel entry and accepts NO registry override; pin verification is the
  production ``compile_vme_policy``'s step, which returns this same payload once the pin matches."""
  return _compile_payload(package)


def decode_policy_words(words: Sequence[int]) -> dict[str, Any]:
  """Decode a 64-bit setup word stream back into structured fields for round-trip verification."""
  if not words:
    raise ValueError("empty policy word stream")
  hdr = words[0]
  if ((hdr >> 56) & 0xFF) != POL_OP_HEADER:
    raise ValueError(f"expected POL_OP_HEADER, got {(hdr >> 56) & 0xFF:#x}")
  out: dict[str, Any] = {
    "is_vme": bool((hdr >> 55) & 1),
    "allow_interblock_vset": bool((hdr >> 54) & 1),
    "mode_count": (hdr >> 40) & 0xFF,
    "chain_count": (hdr >> 32) & 0xFF,
    "drain_whitelist_mask": (hdr >> 24) & 0xFF,
    "wait_event_mask": (hdr >> 8) & 0xFFFF,
    "seed_method_mask": hdr & 0xFF,
    "modes": [],
    "transitions": [],
    "chains": [],
    "committed": False,
  }
  for w in words[1:]:
    op = (w >> 56) & 0xFF
    if op == POL_OP_MODE:
      mtype = w & 0xFFFFFF
      out["modes"].append(
        {
          "index": (w >> 52) & 0xF,
          "enabled": bool((w >> 51) & 1),
          "vtype": (w >> 42) & 0x1FF,
          "mtype": mtype,
          "tm": (mtype >> 10) & 0x3FFF,
          "tk": (mtype >> 5) & 0x7,
          "mtwiden": mtype & 0x3,
        }
      )
    elif op == POL_OP_TRANS:
      out["transitions"].append(
        {"from_state": (w >> 48) & 0xFF, "to_state": (w >> 40) & 0xFF, "restore": bool((w >> 39) & 1)}
      )
    elif op == POL_OP_CHAIN:
      out["chains"].append(
        {
          "index": (w >> 48) & 0xFF,
          "chain_id": (w >> 40) & 0xFF,
          "dst_tile_mask": (w >> 24) & 0xFFFF,
          "allow_first": bool((w >> 23) & 1),
          "allow_continue": bool((w >> 22) & 1),
          "allow_final": bool((w >> 21) & 1),
          "allow_single_first_final": bool((w >> 20) & 1),
          "seed_method_mask": (w >> 16) & 0xF,
        }
      )
    elif op == POL_OP_COMMIT:
      out["committed"] = True
    else:
      raise ValueError(f"unknown policy opcode {op:#x}")
  return out
