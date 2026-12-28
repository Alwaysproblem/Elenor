"""Card V4-27: Streaming §6 derived trace, disasm, Perfetto, SQL audit & Ex5-512 builder.

Derives human- and machine-verifiable artifacts strictly from raw V4-25 / V4-26 captures
without modifying immutable upstream bundles or `verify_ex5_matmul_add_matmul`:
- Transparent `.jsonl` and `.jsonl.gz` streaming with 1-based decompressed line tracking.
- Dynamic 4-profile capture classification (`v4_dual_slot`, `v4_single_slot`,
  `v4_multi_program_ab`, `legacy_cs1_nonfused`) keyed by exact `elf_sha256`.
- Disassembly via pinned `llvm-objdump -d | zvt_disasm.py` (0 `<unknown>`, 100% `.text`,
  Nexus/CU CSR friendly names) + executed-PC machine-word verification against `retirements.jsonl`
  and `uce_issue.jsonl`.
- Full-window Chrome-JSON Perfetto traces (`1 us = 1 DUT posedge`) implementing Plan §6.1 tracks,
  exact Plan §6.3 `CU.L` / `CU.M` / `CU.D` thread-scoped aggregate points (`args.instance`,
  `args.scope_key`, policy-derived `args.block`), numeric-only `ph="C"` counters, no fake
  Group-cycle conversion, and edge-atomic split-volume chunking (`R2-C1`).
- Independent Perfetto SQL cross-check via pinned `trace_processor_shell` (verbatim Plan §6.3
  Q1/Q2/Q3 + multiset + track-binding + counter + bounds + bookmark + lease-overlap checks).
- Standalone streaming `build_ex5_512_table` (512 elements + `file:line` + oracle + VRF/PRELOAD)
  and deterministic wrong-transpose / elided-RNE first-difference localization.
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
import re
import struct
import subprocess
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hardware.coral_nexus.verification.checkers.cu_edges_check import uint
from hardware.coral_nexus.verification.checkers.cu_v4_example_check import (
  _extract_elf32_text,
  _load_zvt_disasm,
)
from hardware.coral_nexus.verification.oracle.cu_v4_example_inputs import evaluate_example_oracle
from pipeline_validator.cosim.abi import CN_RETIRE_WORD_NAMES
from pipeline_validator.cosim.run import REPO_ROOT

DEFAULT_TRACE_PROCESSOR_BIN = REPO_ROOT / "examples/artifacts/tools/trace_processor_shell"
DEFAULT_OBJDUMP_BIN = (
  REPO_ROOT / "out/coral_nexus/cache/toolchain/extracted/toolchain_coralnpu_v2/bin/llvm-objdump"
)
DEFAULT_MAX_EVENTS_PER_VOLUME = 250_000
_FRAME_CPU_BASE = 0x10000
_RE_OBJ_WORD = re.compile(r"^\s*([0-9a-f]+):\s+([0-9a-f]{8})\s+(.*)$")
_SYSTEM_OPCODE = 0x73
_CSR_FUNCT3 = frozenset({1, 2, 3, 5, 6, 7})
_RET_IDX = {name: i for i, name in enumerate(CN_RETIRE_WORD_NAMES)}
_V4_STALL_NAMES = (
  "no_parent",
  "missing_row",
  "am_or_seed_busy",
  "issue_backpressure",
  "rs_or_rob_full",
  "return_backpressure",
  "vrf_or_lsu_wait",
  "bank_conflict",
  "mfe_wait",
  "credit_wait",
)


class DerivedTraceError(RuntimeError):
  """Structured failure carrying verdict classification (`FAIL`, `INCOMPLETE`, `input_error`)."""

  def __init__(self, verdict: str, message: str) -> None:
    super().__init__(message)
    self.verdict = verdict


def sha256_bytes(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
  h = hashlib.sha256()
  with path.open("rb") as fh:
    for chunk in iter(lambda: fh.read(1 << 20), b""):
      h.update(chunk)
  return h.hexdigest()


def resolve_stream_path(base_dir: Path, filename: str) -> tuple[Path | None, str | None]:
  """Locate plain `.jsonl` or gzip-compressed `.jsonl.gz` stream file."""
  plain = base_dir / filename
  if plain.is_file():
    return plain, None
  gz = base_dir / f"{filename}.gz"
  if gz.is_file():
    return gz, "gzip"
  return None, None


def iter_jsonl_lines(path: Path) -> Iterator[tuple[int, str]]:
  """Stream `(1_based_line_no, stripped_line)` transparently from `.jsonl` or `.jsonl.gz`."""
  if path.suffix == ".gz":
    with gzip.open(path, "rt", encoding="utf-8") as fh:
      for lineno, line in enumerate(fh, 1):
        s = line.rstrip("\r\n")
        if s:
          yield lineno, s
  else:
    with path.open("r", encoding="utf-8") as fh:
      for lineno, line in enumerate(fh, 1):
        s = line.rstrip("\r\n")
        if s:
          yield lineno, s


def parse_hex_or_int(val: Any, default: int = 0) -> int:
  if val is None or isinstance(val, bool):
    return default
  if isinstance(val, int):
    return val
  s = str(val).strip()
  if not s:
    return default
  return int(s, 16) if s.startswith(("0x", "0X")) else int(s)


def _owner_pair_from_obj(owner: Any) -> tuple[int, int] | None:
  if not isinstance(owner, Mapping):
    return None
  ctx = owner.get("ctx_slot")
  gen = owner.get("ctx_generation")
  if ctx is None or gen is None:
    return None
  return (int(ctx), parse_hex_or_int(gen))


def _resolve_owner_pair(
  raw_pair: tuple[int, int] | None,
  known_owners: set[tuple[int, int]],
  owners_lo16: Mapping[tuple[int, int], tuple[int, int]],
) -> tuple[int, int] | None:
  if raw_pair is None:
    return None
  if raw_pair in known_owners:
    return raw_pair
  ctx, gen = raw_pair
  if gen < (1 << 16):
    hit16 = owners_lo16.get((ctx, gen & 0xFFFF))
    if hit16 == (-1, -1):
      raise DerivedTraceError("FAIL", f"ambiguous 16-bit owner generation alias {(ctx, gen)}")
    return hit16
  if gen < (1 << 32):
    cands32 = [o for o in known_owners if o[0] == ctx and (o[1] & 0xFFFFFFFF) == gen]
    return cands32[0] if len(cands32) == 1 else None
  return None


# ---------------------------------------------------------------------------
# 1. Hash-Pinned ELF & Policy Index + Dynamic 4-Profile Detection (B2 + R2-C2)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ElfIndexEntry:
  sha256: str
  elf_path: Path
  slot_name: str  # "A" or "B" or stem
  release_dir: Path
  policy_path: Path | None
  is_dual_slot_release: bool


def _find_policy_for_slot(slot_dir: Path) -> Path | None:
  for name in ("setup_policy.json", "policy.json", "package.json", "compiled.json"):
    p = slot_dir / name
    if p.is_file():
      return p
  return None


def load_policy_from_path(path: Path | None) -> dict[str, Any] | None:
  if path is None or not path.is_file():
    return None
  obj = json.loads(path.read_text(encoding="utf-8"))
  if isinstance(obj, Mapping):
    if "actions" in obj and "views" in obj:
      return dict(obj)
    for k in ("setup_policy", "policy", "cu_setup_policy"):
      sub = obj.get(k)
      if isinstance(sub, Mapping) and "actions" in sub:
        return dict(sub)
    bm = obj.get("binding_manifest")
    if isinstance(bm, Mapping):
      kernels = bm.get("kernels")
      if isinstance(kernels, Sequence) and kernels and isinstance(kernels[0], Mapping):
        sp = kernels[0].get("setup_policy") or kernels[0].get("cu_setup_policy")
        if isinstance(sp, Mapping) and "actions" in sp:
          out = dict(sp)
          if "frame_envelope" in kernels[0] and "frame_envelope" not in out:
            out["_frame_envelope"] = kernels[0]["frame_envelope"]
          return out
  return None


def build_elf_index(search_roots: Sequence[Path]) -> dict[str, ElfIndexEntry]:
  """Index every `image.elf` under `search_roots` by exact SHA-256."""
  index: dict[str, ElfIndexEntry] = {}
  for root in search_roots:
    if not root.is_dir():
      continue
    for elf_path in sorted(root.rglob("image.elf")):
      if elf_path.is_symlink() or not elf_path.is_file():
        continue
      digest = sha256_file(elf_path)
      if digest in index:
        continue
      slot_dir = elf_path.parent
      slot_name = slot_dir.name
      rel_dir = slot_dir.parent
      is_dual = (rel_dir / "A/image.elf").is_file() and (rel_dir / "B/image.elf").is_file()
      pol_p = _find_policy_for_slot(slot_dir)
      index[digest] = ElfIndexEntry(
        sha256=digest,
        elf_path=elf_path,
        slot_name=slot_name,
        release_dir=rel_dir,
        policy_path=pol_p,
        is_dual_slot_release=is_dual,
      )
  return index


@dataclass
class CaptureProfile:
  kind: str  # "v4_dual_slot" | "v4_single_slot" | "v4_multi_program_ab" | "legacy_cs1_nonfused"
  instances: int
  has_v4_probes: bool
  slots: dict[str, ElfIndexEntry]  # slot label ("A", "B") -> resolved ElfIndexEntry
  policies_by_slot: dict[str, dict[str, Any]]
  run_id: str
  last_edge: int


def detect_capture_profile(
  capture_dir: Path, elf_index: Mapping[str, ElfIndexEntry], *, default_instances: int = 4
) -> CaptureProfile:
  """Dynamically classify capture profile from `manifest.json`, `window.json`, and `elf_index`."""
  passive = capture_dir / "passive"
  man_p = passive / "manifest.json"
  win_p = passive / "window.json"
  if not man_p.is_file() or not win_p.is_file():
    raise DerivedTraceError("INCOMPLETE", f"missing manifest.json or window.json in {passive}")
  man = json.loads(man_p.read_text(encoding="utf-8"))
  win = json.loads(win_p.read_text(encoding="utf-8"))
  run_id = sha256_file(man_p)

  # Determine last_edge cleanly (supports both standard window.json and cancel services.json)
  last_edge = 0
  st0 = win.get("status", {}).get("0") if isinstance(win.get("status"), Mapping) else None
  if isinstance(st0, Mapping) and "posedge_count" in st0:
    last_edge = uint(dict(st0), "posedge_count", 32)
  elif (passive / "services.json").is_file():
    svc = json.loads((passive / "services.json").read_text(encoding="utf-8"))
    we = svc.get("window_edges")
    if isinstance(we, Mapping) and "total_posedges" in we:
      last_edge = int(we["total_posedges"])

  probe_dir = passive / "probe"
  stall_p, _ = resolve_stream_path(probe_dir, "stall_and_am.jsonl") if probe_dir.is_dir() else (None, None)
  edges_p, _ = resolve_stream_path(passive, "edges.jsonl")
  has_v4_probes = stall_p is not None and edges_p is not None

  scen = man.get("scenario")
  scen_prov = scen.get("provider_kind") if isinstance(scen, Mapping) else ""
  prov = str(man.get("provider_kind") or scen_prov or "")
  instances = default_instances
  if stall_p is not None:
    for _ln, raw in iter_jsonl_lines(stall_p):
      hdr = json.loads(raw)
      if isinstance(hdr, Mapping) and isinstance(hdr.get("instances"), int) and hdr["instances"] > 0:
        instances = int(hdr["instances"])
      break
  elif isinstance(man.get("instances"), int) and man["instances"] > 0:
    instances = int(man["instances"])
  elif prov == "legacy_vme" or not has_v4_probes:
    instances = 1
  else:
    req_p = probe_dir / "request.json"
    if req_p.is_file():
      req = json.loads(req_p.read_text(encoding="utf-8"))
      if isinstance(req.get("instances"), int) and req["instances"] > 0:
        instances = int(req["instances"])
    elif edges_p is not None:
      inst_set: set[int] = set()
      first_e: int | None = None
      for lineno, raw in iter_jsonl_lines(edges_p):
        if lineno == 1:
          continue
        obj = json.loads(raw)
        if "instance" not in obj:
          break
        e = int(obj["edge"])
        if first_e is None:
          first_e = e
        elif e != first_e:
          break
        inst_set.add(int(obj["instance"]))
      if inst_set:
        instances = len(inst_set)

  elf_shas = man.get("elf_sha256")
  slots: dict[str, ElfIndexEntry] = {}
  policies: dict[str, dict[str, Any]] = {}
  if isinstance(elf_shas, Mapping):
    for label, digest in sorted(elf_shas.items()):
      if not isinstance(digest, str):
        continue
      entry = elf_index.get(digest)
      if entry is not None:
        slots[str(label)] = entry
        pol = load_policy_from_path(entry.policy_path)
        if pol is not None:
          policies[str(label)] = pol
  elif isinstance(man.get("cancel_point"), str) and isinstance(man.get("instances"), int):
    # V4-16 continuous cancel+reset+reuse captures pin their ELF pair in sibling `_cancel_pkgs/`.
    cp_alias = {"during_matrix_last_use_hold": "lu_hold", "w6_backpressure": "w6_bp"}
    cp_str = str(man["cancel_point"])
    cp_key = f"v4_25_n{int(man['instances'])}_{cp_alias.get(cp_str, cp_str)}"
    pkg_base = capture_dir.parent.parent / "_cancel_pkgs" / cp_key
    rel_dirs_c = sorted(pkg_base.glob("rel_*")) if pkg_base.is_dir() else []
    if rel_dirs_c:
      for sl in ("A", "B"):
        ep = rel_dirs_c[0] / sl / "image.elf"
        if ep.is_file():
          digest = sha256_file(ep)
          entry = elf_index.get(digest)
          if entry is not None:
            slots[sl] = entry
            pol = load_policy_from_path(entry.policy_path)
            if pol is not None:
              policies[sl] = pol

  # If single-slot manifest points to a dual-slot package release, also inspect sibling slot B for disasm
  # ONLY when manifest explicitly declared B; never fabricate B for single-slot captures (R2-C2).
  if prov == "legacy_vme" or not has_v4_probes:
    kind = "legacy_cs1_nonfused"
  elif len(slots) == 1:
    kind = "v4_single_slot"
  elif len(slots) >= 2:
    rel_dirs = {e.release_dir for e in slots.values()}
    kind = "v4_dual_slot" if len(rel_dirs) == 1 else "v4_multi_program_ab"
  else:
    kind = "v4_dual_slot"

  return CaptureProfile(
    kind=kind,
    instances=instances,
    has_v4_probes=has_v4_probes,
    slots=slots,
    policies_by_slot=policies,
    run_id=run_id,
    last_edge=last_edge,
  )


def policy_chain_block_map(policy: Mapping[str, Any] | None) -> dict[int, tuple[int, int, int]]:
  """Map `chain_id -> (phase_id, logical_slot, block_pos)` deterministically from policy actions."""
  if not isinstance(policy, Mapping):
    return {}
  actions = policy.get("actions")
  if not isinstance(actions, Sequence):
    return {}
  raw_chains = policy.get("chains")
  chains_meta: Sequence[Any] = raw_chains if isinstance(raw_chains, Sequence) else ()
  grouped: dict[tuple[int, int], list[int]] = defaultdict(list)
  ch_ord = 0
  for act in actions:
    if not isinstance(act, Mapping) or act.get("kind") != "chain":
      continue
    ch = int(act["chain"]) if "chain" in act else ch_ord
    c_meta = chains_meta[ch] if 0 <= ch < len(chains_meta) and isinstance(chains_meta[ch], Mapping) else {}
    ph = int(act.get("phase", c_meta.get("phase", 0)))
    lslot = int(act.get("logical_slot", 0))
    grouped[(ph, lslot)].append(ch)
    ch_ord += 1
  out: dict[int, tuple[int, int, int]] = {}
  for (ph, lslot), ch_list in grouped.items():
    for bpos, ch in enumerate(ch_list):
      out[ch] = (ph, lslot, bpos)
  return out


def _policy_chain_bank_map(policy: Mapping[str, Any] | None) -> dict[int, int]:
  if not isinstance(policy, Mapping):
    return {}
  out: dict[int, int] = {}
  ch_ord = 0
  for act in policy.get("actions", ()):
    if isinstance(act, Mapping) and act.get("kind") == "chain":
      ch = int(act["chain"]) if "chain" in act else ch_ord
      out[ch] = int(act.get("am_bank", act.get("bank", 0)))
      ch_ord += 1
  return out


def _policy_op_to_chain_map(policy: Mapping[str, Any] | None) -> dict[int, int]:
  """Map E2 `operation` index -> `chain_id` when policy carries explicit operation entries."""
  if not isinstance(policy, Mapping):
    return {}
  out: dict[int, int] = {}
  ops = policy.get("operations")
  if isinstance(ops, Sequence):
    for idx, op in enumerate(ops):
      if isinstance(op, Mapping) and "chain" in op:
        out[idx] = int(op["chain"])
  return out


# ---------------------------------------------------------------------------
# 2. Disassembly Generation & Executed-PC Word Proof
# ---------------------------------------------------------------------------
def disassemble_elf_zero_unknown(elf_path: Path, *, objdump_bin: Path | None = None) -> dict[str, Any]:
  """Disassemble one ELF32 image with `llvm-objdump -d | zvt_disasm.py` verifying 0 `<unknown>`."""
  tool = DEFAULT_OBJDUMP_BIN if objdump_bin is None else objdump_bin
  if not tool.is_file():
    raise DerivedTraceError("INCOMPLETE", f"pinned llvm-objdump not found: {tool}")
  if not elf_path.is_file():
    raise DerivedTraceError("INCOMPLETE", f"missing slot ELF: {elf_path}")
  zvt = _load_zvt_disasm()
  csr_map: dict[int, str] = zvt.nexus_csr_names()

  elf_bytes = elf_path.read_bytes()
  elf_sha = sha256_bytes(elf_bytes)
  text_base, text_bytes = _extract_elf32_text(elf_bytes)
  if len(text_bytes) == 0 or len(text_bytes) % 4 != 0:
    raise DerivedTraceError("FAIL", f"{elf_path}: invalid .text length {len(text_bytes)}")

  proc = subprocess.run([str(tool), "-d", str(elf_path)], check=False, capture_output=True, text=True)
  if proc.returncode != 0:
    raise DerivedTraceError("FAIL", f"{elf_path}: llvm-objdump rc={proc.returncode}: {proc.stderr.strip()}")
  raw_disasm = zvt.complete(proc.stdout)
  # Normalize llvm-objdump's ELF path banner so disasm bytes are 100% path-independent across mount points!
  norm_lines = [
    re.sub(r"^.+:\s+file format\s+(.+)$", r"image.elf:\tfile format \1", ln)
    for ln in raw_disasm.splitlines()
  ]
  disasm = "\n".join(norm_lines) + ("\n" if raw_disasm.endswith("\n") else "")
  if "<unknown>" in disasm:
    bad = [ln for ln in disasm.splitlines() if "<unknown>" in ln]
    raise DerivedTraceError("FAIL", f"{elf_path}: disassembly has {len(bad)} <unknown>: {bad[:2]}")

  by_addr: dict[int, tuple[int, str]] = {}
  for line in disasm.splitlines():
    m = _RE_OBJ_WORD.match(line)
    if m is not None:
      by_addr[int(m.group(1), 16)] = (int(m.group(2), 16), m.group(3))

  n_words = len(text_bytes) // 4
  words_by_addr: dict[int, int] = {}
  nexus_csr_count = 0
  for idx in range(n_words):
    addr = text_base + 4 * idx
    word = struct.unpack_from("<I", text_bytes, 4 * idx)[0]
    words_by_addr[addr] = word
    obs = by_addr.get(addr)
    if obs is None:
      raise DerivedTraceError("FAIL", f"{elf_path}: .text addr 0x{addr:x} missing from disassembly")
    obs_word, obs_rest = obs
    if obs_word != word:
      raise DerivedTraceError(
        "FAIL", f"{elf_path}: .text word mismatch at 0x{addr:x}: 0x{obs_word:08x} != 0x{word:08x}"
      )
    if (word & 0x7F) == _SYSTEM_OPCODE and ((word >> 12) & 0x7) in _CSR_FUNCT3:
      csr_addr = (word >> 20) & 0xFFF
      friendly = csr_map.get(csr_addr)
      if friendly is not None:
        nexus_csr_count += 1
        if friendly not in obs_rest:
          raise DerivedTraceError(
            "FAIL", f"{elf_path}: CSR 0x{csr_addr:03x} missing friendly name {friendly!r} at 0x{addr:x}"
          )

  return {
    "elf_sha256": elf_sha,
    "text_base": text_base,
    "text_size_bytes": len(text_bytes),
    "text_words": n_words,
    "nexus_csr_insns": nexus_csr_count,
    "unknown_count": 0,
    "words_by_addr": words_by_addr,
    "disasm_text": disasm,
  }


def generate_and_verify_disasm(
  capture_dir: Path,
  profile: CaptureProfile,
  out_disasm_path: Path,
  *,
  objdump_bin: Path | None = None,
  disasm_cache: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
  """Disassemble all slots of a capture and verify EVERY retired/issued PC & word."""
  passive = capture_dir / "passive"
  slot_disasms: dict[str, dict[str, Any]] = {}
  for slot_lbl, entry in sorted(profile.slots.items()):
    cached = disasm_cache.get(entry.sha256) if disasm_cache is not None else None
    if cached is None:
      cached = disassemble_elf_zero_unknown(entry.elf_path, objdump_bin=objdump_bin)
      if disasm_cache is not None:
        disasm_cache[entry.sha256] = cached
    slot_disasms[slot_lbl] = cached

  # Stream retirements.jsonl and uce_issue.jsonl(.gz) to map executed (ctx, gen) -> actual slot(s)
  # and verify every (pc, insn_word), full owner task_key, and op_seq against the owner's slot ELF!
  man_p = passive / "manifest.json"
  man_doc = json.loads(man_p.read_text(encoding="utf-8")) if man_p.is_file() else {}
  is_cancel_run = isinstance(man_doc.get("cancel_point"), str)
  admitted_tk_by_owner: dict[tuple[int, int], tuple[int, ...]] = {}
  admitted_lo32: dict[tuple[int, int], tuple[int, int]] = {}
  for adm in man_doc.get("admissions") or ():
    if not isinstance(adm, Mapping) or not isinstance(adm.get("owner"), Mapping):
      continue
    ow_d = adm["owner"]
    pair = _owner_pair_from_obj(ow_d)
    tk_d = ow_d.get("task_key")
    if pair is not None and isinstance(tk_d, Mapping):
      admitted_tk_by_owner[pair] = (
        parse_hex_or_int(ow_d.get("tile_id", 0)),
        parse_hex_or_int(tk_d.get("launch_generation", 0)),
        parse_hex_or_int(tk_d.get("root_launch_generation", 0)),
        parse_hex_or_int(tk_d.get("dispatch_ordinal", 0)),
        parse_hex_or_int(tk_d.get("task_id", 0)),
        parse_hex_or_int(tk_d.get("context_handle", 0)),
      )
      k32 = (pair[0], pair[1] & 0xFFFFFFFF)
      if k32 in admitted_lo32 and admitted_lo32[k32] != pair:
        raise DerivedTraceError(
          "FAIL", f"{capture_dir}: ambiguous 32-bit ctx_generation alias on ctx {pair[0]}"
        )
      admitted_lo32[k32] = pair
  # Explicit admitted slot hint per context when manifest specifies slots_by_context / g2_slots.
  declared_slot_by_ctx: dict[int, str] = {}
  for smap_key in ("slots_by_context", "g2_slots"):
    smap = man_doc.get(smap_key)
    if isinstance(smap, Mapping):
      for ck, sv in smap.items():
        if str(sv) in slot_disasms:
          declared_slot_by_ctx[int(ck)] = str(sv)

  retired_pcs_by_ctx: dict[tuple[int, int], set[int]] = defaultdict(set)
  issued_pcs_by_ctx: dict[tuple[int, int], set[int]] = defaultdict(set)
  executed_slots_by_ctx: dict[tuple[int, int], set[str]] = defaultdict(set)
  pinned_slot_by_owner: dict[tuple[int, int], str] = {}
  retired_ops_by_owner: dict[tuple[tuple[int, int], int], tuple[int, int]] = {}
  issued_ops_by_owner: dict[tuple[tuple[int, int], int], tuple[int, int, int]] = {}
  mismatched_pcs: list[dict[str, Any]] = []

  def _match_pc_word(pc: int, word: int, allowed_slots: Sequence[str] | None = None) -> list[str]:
    hits: list[str] = []
    for sl, d in slot_disasms.items():
      if allowed_slots is not None and sl not in allowed_slots:
        continue
      w = d["words_by_addr"].get(pc)
      if w is not None and w == word:
        hits.append(sl)
    return hits

  ret_p, _ = resolve_stream_path(passive, "retirements.jsonl")
  if ret_p is not None:
    i_ctx = _RET_IDX["ctx_slot"]
    i_gen = _RET_IDX["ctx_generation"]
    i_op = _RET_IDX["op_seq"]
    i_pc = _RET_IDX["pc"]
    i_ins = _RET_IDX["instruction"]
    for _ln, raw in iter_jsonl_lines(ret_p):
      obj = json.loads(raw)
      words = obj.get("words")
      if not isinstance(words, list) or len(words) < 6:
        continue
      ctx = int(words[i_ctx])
      gen = int(words[i_gen])
      op_seq = int(words[i_op])
      pc = int(words[i_pc])
      ins = int(words[i_ins])
      ow_full = admitted_lo32.get((ctx, gen), (ctx, gen))
      retired_pcs_by_ctx[ow_full].add(pc)
      retired_ops_by_owner[(ow_full, op_seq)] = (pc, ins)
      allowed = (
        [pinned_slot_by_owner[ow_full]]
        if ow_full in pinned_slot_by_owner
        else ([declared_slot_by_ctx[ctx]] if ctx in declared_slot_by_ctx else None)
      )
      hits = _match_pc_word(pc, ins, allowed)
      if not hits:
        if len(mismatched_pcs) < 8:
          mismatched_pcs.append(
            {"source": "retirements", "ctx": ctx, "gen": gen, "pc": hex(pc), "word": hex(ins)}
          )
      else:
        if len(hits) == 1 and ow_full not in pinned_slot_by_owner:
          pinned_slot_by_owner[ow_full] = hits[0]
        for h in hits:
          executed_slots_by_ctx[ow_full].add(h)

  uce_p, _ = (
    resolve_stream_path(passive / "probe", "uce_issue.jsonl")
    if (passive / "probe").is_dir()
    else (None, None)
  )
  if uce_p is not None:
    prev_seq_by_owner: dict[tuple[int, int], int] = {}
    for ln, raw in iter_jsonl_lines(uce_p):
      if ln == 1:
        continue
      obj = json.loads(raw)
      if obj.get("event") == "end" or obj.get("complete") is True:
        continue
      stage = obj.get("stage")
      if stage != "issue":
        continue
      ow_obj = obj.get("owner")
      ow = _owner_pair_from_obj(ow_obj)
      if ow is None:
        if len(mismatched_pcs) < 8:
          mismatched_pcs.append({"source": "uce_issue", "error": "missing_owner", "line": ln})
        continue
      if (
        admitted_tk_by_owner and isinstance(ow_obj, Mapping) and isinstance(ow_obj.get("task_key"), Mapping)
      ):
        tk_d = ow_obj["task_key"]
        got_tk = (
          parse_hex_or_int(ow_obj.get("tile_id", 0)),
          parse_hex_or_int(tk_d.get("launch_generation", 0)),
          parse_hex_or_int(tk_d.get("root_launch_generation", 0)),
          parse_hex_or_int(tk_d.get("dispatch_ordinal", 0)),
          parse_hex_or_int(tk_d.get("task_id", 0)),
          parse_hex_or_int(tk_d.get("context_handle", 0)),
        )
        exp_tk = admitted_tk_by_owner.get(ow)
        if exp_tk is None or got_tk != exp_tk:
          if len(mismatched_pcs) < 8:
            mismatched_pcs.append(
              {
                "source": "uce_issue",
                "error": "task_key_mismatch",
                "owner": ow,
                "got": got_tk,
                "exp": exp_tk,
              }
            )
          continue
      pc = parse_hex_or_int(obj.get("pc"))
      ins = parse_hex_or_int(obj.get("insn_word"))
      op_seq = int(obj["op_seq"])
      edge_i = int(obj["edge"])
      prev_s = prev_seq_by_owner.get(ow)
      if (ow, op_seq) in issued_ops_by_owner or (prev_s is not None and op_seq <= prev_s):
        if len(mismatched_pcs) < 8:
          mismatched_pcs.append(
            {"source": "uce_issue", "error": "op_seq_duplicate_or_order", "owner": ow, "op_seq": op_seq}
          )
      prev_seq_by_owner[ow] = op_seq
      issued_ops_by_owner[(ow, op_seq)] = (edge_i, pc, ins)
      issued_pcs_by_ctx[ow].add(pc)
      allowed = (
        [pinned_slot_by_owner[ow]]
        if ow in pinned_slot_by_owner
        else ([declared_slot_by_ctx[ow[0]]] if ow[0] in declared_slot_by_ctx else None)
      )
      hits = _match_pc_word(pc, ins, allowed)
      if not hits:
        if len(mismatched_pcs) < 8:
          mismatched_pcs.append(
            {"source": "uce_issue", "ctx": ow[0], "gen": ow[1], "pc": hex(pc), "word": hex(ins)}
          )
      else:
        if len(hits) == 1 and ow not in pinned_slot_by_owner:
          pinned_slot_by_owner[ow] = hits[0]
        for h in hits:
          executed_slots_by_ctx[ow].add(h)
    # On non-cancel captures with retirements.jsonl, verify 1-to-1 issue <-> retire op_seq/pc/word parity.
    if (not is_cancel_run) and retired_ops_by_owner and issued_ops_by_owner:
      if set(issued_ops_by_owner) != set(retired_ops_by_owner):
        if len(mismatched_pcs) < 8:
          mismatched_pcs.append(
            {
              "source": "uce_issue",
              "error": "issue_retire_op_seq_mismatch",
              "issued": len(issued_ops_by_owner),
              "retired": len(retired_ops_by_owner),
            }
          )
      else:
        for ok_seq, (_ed, ipc, iins) in issued_ops_by_owner.items():
          rpc, rins = retired_ops_by_owner[ok_seq]
          if (ipc, iins) != (rpc, rins):
            if len(mismatched_pcs) < 8:
              mismatched_pcs.append(
                {
                  "source": "uce_issue",
                  "error": "issue_retire_pc_word_mismatch",
                  "owner": ok_seq[0],
                  "op_seq": ok_seq[1],
                }
              )
            break

  if mismatched_pcs:
    raise DerivedTraceError(
      "FAIL", f"{capture_dir}: executed PC/word mismatch against slot ELFs: {mismatched_pcs[:3]}"
    )

  # Resolve canonical executed slot per context (when both A & B have identical text_base=0 on legacy/multi,
  # disambiguate via executed set; on v4_dual_slot text_base_A != text_base_B so len(hits) == 1!)
  executed_slot_union: set[str] = set()
  ctx_slot_map: dict[str, list[str]] = {}
  for (ctx, gen), sls in sorted(executed_slots_by_ctx.items()):
    ctx_slot_map[f"ctx{ctx}_gen{gen}"] = sorted(sls)
    executed_slot_union.update(sls)

  # Render human-readable .disasm.txt with explicit executed/unexecuted slot markers
  lines: list[str] = [
    "# Coral Nexus V4-27 Verified Disassembly (llvm-objdump -d | zvt_disasm.py)",
    f"# capture_profile: {profile.kind}",
    f"# run_id: {profile.run_id}",
    f"# instances: {profile.instances}",
    f"# last_edge: {profile.last_edge}",
    "# unknown_count: 0",
    "# mismatched_pcs: 0",
    f"# executed_slots_by_owner: {json.dumps(ctx_slot_map, sort_keys=True)}",
    "",
  ]
  slot_summaries: dict[str, Any] = {}
  declared_slots = sorted(slot_disasms.keys())
  for sl in declared_slots:
    d = slot_disasms[sl]
    executed = sl in executed_slot_union
    status = "EXECUTED_IN_THIS_RUN" if executed else "NOT_EXECUTED_IN_THIS_RUN"
    lines.extend(
      [
        "=" * 78,
        f"SLOT {sl} | STATUS: {status}",
        f"  elf_sha256: {d['elf_sha256']}",
        f"  text_base: 0x{d['text_base']:x} | text_words: {d['text_words']} | "
        f"nexus_csr_insns: {d['nexus_csr_insns']} | unknown_count: 0",
        "=" * 78,
        d["disasm_text"].rstrip("\n"),
        "",
      ]
    )
    slot_summaries[sl] = {
      "status": status,
      "executed": executed,
      "elf_sha256": d["elf_sha256"],
      "text_base": d["text_base"],
      "text_words": d["text_words"],
      "nexus_csr_insns": d["nexus_csr_insns"],
      "unknown_count": 0,
    }
  if profile.kind == "v4_single_slot" and "B" not in slot_disasms:
    lines.extend(["=" * 78, "SLOT B | STATUS: NOT_DECLARED_IN_SINGLE_SLOT_CAPTURE", "=" * 78, ""])
    slot_summaries["B"] = {"status": "NOT_DECLARED_IN_SINGLE_SLOT_CAPTURE", "executed": False}

  out_disasm_path.parent.mkdir(parents=True, exist_ok=True)
  out_disasm_path.write_text("\n".join(lines), encoding="utf-8")

  return {
    "profile_kind": profile.kind,
    "unknown_count": 0,
    "mismatched_pcs": 0,
    "executed_slots_by_owner": ctx_slot_map,
    "retired_unique_pcs": {
      f"ctx{c}_gen{g}": len(pcs) for (c, g), pcs in sorted(retired_pcs_by_ctx.items())
    },
    "issued_unique_pcs": {f"ctx{c}_gen{g}": len(pcs) for (c, g), pcs in sorted(issued_pcs_by_ctx.items())},
    "slots": slot_summaries,
    "disasm_sha256": sha256_file(out_disasm_path),
  }


def verify_disasm_file_against_slots(
  disasm_path: Path,
  capture_dir: Path,
  profile: CaptureProfile,
  *,
  objdump_bin: Path | None = None,
  disasm_cache: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
  """Independently re-verify an existing `.disasm.txt` against actual slot ELFs & executed PCs."""
  if not disasm_path.is_file():
    raise DerivedTraceError("INCOMPLETE", f"missing disasm file: {disasm_path.name}")
  actual_text = disasm_path.read_text(encoding="utf-8")
  if "<unknown>" in actual_text:
    raise DerivedTraceError("FAIL", f"disasm file contains forbidden <unknown>: {disasm_path.name}")

  # Recompute canonical disassembly into an in-memory comparison via temp path or direct recompute
  import tempfile

  with tempfile.TemporaryDirectory(prefix="v4_disasm_chk_") as td:
    tmp_p = Path(td) / "recomputed.disasm.txt"
    info = generate_and_verify_disasm(
      capture_dir, profile, tmp_p, objdump_bin=objdump_bin, disasm_cache=disasm_cache
    )
    expected_text = tmp_p.read_text(encoding="utf-8")
  if actual_text != expected_text:
    raise DerivedTraceError(
      "FAIL", f"disasm file content tampered vs ELF recomputation: {disasm_path.name}"
    )
  return info


# ---------------------------------------------------------------------------
# 3. Unified N=1..4 Streaming Raw Extractor (B4)
# ---------------------------------------------------------------------------
def _parse_stall_bits(raw: Any) -> list[str]:
  if isinstance(raw, list):
    return [str(x) for x in raw]
  if isinstance(raw, (int, str)):
    val = parse_hex_or_int(raw, 0)
    if val:
      return [name for i, name in enumerate(_V4_STALL_NAMES) if (val >> i) & 1]
  return []


def _extract_owners_and_slots(
  capture_dir: Path, profile: CaptureProfile, disasm_info: Mapping[str, Any]
) -> tuple[set[tuple[int, int]], dict[tuple[int, int], tuple[int, int]], dict[tuple[int, int], str]]:
  passive = capture_dir / "passive"
  win = json.loads((passive / "window.json").read_text(encoding="utf-8"))
  owners: set[tuple[int, int]] = set()
  for adm in win.get("admissions", ()):
    ow = _owner_pair_from_obj(adm.get("owner"))
    if ow is not None:
      owners.add(ow)
  # Also gather owners from services.json for continuous cancel/reuse runs (Gen1 + Gen2!)
  svc_p = passive / "services.json"
  if svc_p.is_file():
    svc = json.loads(svc_p.read_text(encoding="utf-8"))
    for k in ("gen1_owners", "gen2_owners"):
      gmap = svc.get(k)
      if isinstance(gmap, Mapping):
        for _ck, gv in gmap.items():
          if isinstance(gv, Mapping) and "ctx_slot" in gv and "ctx_generation" in gv:
            owners.add((int(gv["ctx_slot"]), int(gv["ctx_generation"])))
  if not owners:
    for ok_str in disasm_info.get("executed_slots_by_owner", {}):
      m = re.match(r"^ctx(\d+)_gen(\d+)$", str(ok_str))
      if m:
        owners.add((int(m.group(1)), int(m.group(2))))

  owners_lo16: dict[tuple[int, int], tuple[int, int]] = {}
  for c, g in sorted(owners):
    k16 = (c, g & 0xFFFF)
    if k16 in owners_lo16 and owners_lo16[k16] != (c, g):
      owners_lo16[k16] = (-1, -1)
    else:
      owners_lo16[k16] = (c, g)
  slot_by_owner: dict[tuple[int, int], str] = {}
  exec_map = disasm_info.get("executed_slots_by_owner", {})
  for c, g in sorted(owners):
    ok = f"ctx{c}_gen{g}"
    sls = exec_map.get(ok) or []
    if sls:
      slot_by_owner[(c, g)] = str(sls[0])
    elif "A" in profile.slots and (c == 0 or "B" not in profile.slots):
      slot_by_owner[(c, g)] = "A"
    elif "B" in profile.slots:
      slot_by_owner[(c, g)] = "B"
    elif profile.slots:
      slot_by_owner[(c, g)] = sorted(profile.slots.keys())[0]
  return owners, owners_lo16, slot_by_owner


def extract_raw_capture_facts(
  capture_dir: Path, profile: CaptureProfile, disasm_info: Mapping[str, Any], *, rel_prefix: str
) -> dict[str, Any]:
  """Stream raw capture files into canonical physical facts, aggregate L/M/D, and tracks."""
  passive = capture_dir / "passive"
  probe_dir = passive / "probe"
  owners, owners_lo16, slot_by_owner = _extract_owners_and_slots(capture_dir, profile, disasm_info)
  block_map_by_slot: dict[str, dict[int, tuple[int, int, int]]] = {
    sl: policy_chain_block_map(pol) for sl, pol in profile.policies_by_slot.items()
  }
  op_to_chain_by_slot: dict[str, dict[int, int]] = {
    sl: _policy_op_to_chain_map(pol) for sl, pol in profile.policies_by_slot.items()
  }
  bank_map_by_slot: dict[str, dict[int, int]] = {
    sl: _policy_chain_bank_map(pol) for sl, pol in profile.policies_by_slot.items()
  }

  # File inventory (for trace.txt & bookmark raw_sha256)
  raw_file_info: dict[str, dict[str, Any]] = {}

  def _reg_file(p: Path | None, comp: str | None = None) -> tuple[str, str] | tuple[None, None]:
    if p is None or not p.is_file():
      return None, None
    rel = f"{rel_prefix}/{p.relative_to(capture_dir).as_posix()}"
    if rel not in raw_file_info:
      raw_file_info[rel] = {
        "relpath": rel,
        "bytes": p.stat().st_size,
        "sha256": sha256_file(p),
        "compressed": comp,
      }
    return rel, str(raw_file_info[rel]["sha256"])

  # 1. W1 budget stream: phase grants, MATRIX_LAST_USE, numeric counters, Group cycles (edge=None!)
  grants: list[dict[str, Any]] = []
  open_grants: dict[tuple[int, int], list[dict[str, Any]]] = defaultdict(list)
  w1_dut_events: list[dict[str, Any]] = []
  w1_counters: list[dict[str, Any]] = []
  group_cycle_milestones: list[dict[str, Any]] = []
  last_use_milestones: list[dict[str, Any]] = []

  w1_p, w1_comp = resolve_stream_path(probe_dir, "w1_budget.jsonl") if probe_dir.is_dir() else (None, None)
  w1_rel, w1_sha = _reg_file(w1_p, w1_comp)
  if w1_p is not None:
    for ln, raw in iter_jsonl_lines(w1_p):
      if ln == 1:
        continue
      obj = json.loads(raw)
      if obj.get("event") == "end" or obj.get("trailer") is True or "event_kind" not in obj:
        continue
      ek = str(obj.get("event_kind", ""))
      edge = obj.get("edge")
      ow = _resolve_owner_pair(_owner_pair_from_obj(obj.get("owner")), owners, owners_lo16)
      if edge is None:
        # Group-clock event (Plan §6.2 item 6: NEVER fabricate DUT edge!)
        group_cycle_milestones.append(
          {
            "event_kind": ek,
            "host_cycle": obj.get("host_cycle"),
            "owner": f"ctx{ow[0]}_gen{ow[1]}" if ow else None,
            "reserved_pairs": obj.get("reserved_pairs"),
            "free_pairs": obj.get("free_pairs"),
            "reserved_terminals": obj.get("reserved_terminals"),
            "free_terminals": obj.get("free_terminals"),
            "raw_file": w1_rel,
            "raw_line": ln,
            "raw_sha256": w1_sha,
            "compressed": w1_comp,
          }
        )
        continue
      e_int = int(edge)
      if e_int < 1 or (profile.last_edge > 0 and e_int > profile.last_edge):
        continue
      # Numeric-only W1 counters (B4: zero string args on ph="C"!)
      rp = obj.get("reserved_pairs")
      fp = obj.get("free_pairs")
      rt = obj.get("reserved_terminals")
      ft = obj.get("free_terminals")
      if isinstance(rp, int) and isinstance(fp, int) and isinstance(rt, int) and isinstance(ft, int):
        w1_counters.append(
          {
            "edge": e_int,
            "reserved_pairs": rp,
            "free_pairs": fp,
            "reserved_terminals": rt,
            "free_terminals": ft,
          }
        )
      gmask = parse_hex_or_int(obj.get("phase_grant_mask"), 0)
      pgen = parse_hex_or_int(obj.get("phase_generation"), 0)
      w1_dut_events.append(
        {
          "edge": e_int,
          "event_kind": ek,
          "owner": ow,
          "phase_grant_mask": gmask,
          "phase_generation": pgen,
          "last_use_locked": int(obj.get("last_use_locked", 0) or 0),
          "link_beat": obj.get("link_beat"),
          "raw_file": w1_rel,
          "raw_line": ln,
          "raw_sha256": w1_sha,
          "compressed": w1_comp,
        }
      )
      if ek == "tile_phase_open" and ow is not None:
        rec = {
          "owner": ow,
          "t_open": e_int,
          "t_rel": profile.last_edge,
          "grant_mask": gmask if gmask else (1 if profile.instances == 1 else 0),
          "phase_generation": pgen,
          "raw_line_open": ln,
        }
        open_grants[ow].append(rec)
        grants.append(rec)
      elif ek == "tile_phase_release" and ow is not None:
        if open_grants[ow]:
          rec = open_grants[ow].pop(0)
          rec["t_rel"] = e_int
          if gmask and rec["grant_mask"] == 0:
            rec["grant_mask"] = gmask
          if pgen and rec["phase_generation"] == 0:
            rec["phase_generation"] = pgen
      elif ek == "tile_matrix_last_use_commit" and ow is not None:
        last_use_milestones.append(
          {
            "edge": e_int,
            "owner": f"ctx{ow[0]}_gen{ow[1]}",
            "ctx_slot": ow[0],
            "reserved_pairs": rp,
            "free_pairs": fp,
            "raw_file": w1_rel,
            "raw_line": ln,
            "raw_sha256": w1_sha,
            "compressed": w1_comp,
          }
        )

  # 2. Stream edges.jsonl(.gz) to enrich grant phase_generation, grant_mask, E2 tag->chain,
  #    and verify per-edge L/M/D cross-checks on N>=2.
  edges_p, edges_comp = resolve_stream_path(passive, "edges.jsonl")
  edges_rel, edges_sha = _reg_file(edges_p, edges_comp)
  # Per-(edge, inst) quick maps only for active L / compute / D edges (sparse -> tiny memory!)
  edges_l_chains: dict[tuple[int, int], list[tuple[int, int, int]]] = defaultdict(list)  # (ch, pg, ln)
  edges_m_info: dict[tuple[int, int], list[tuple[int, int, int]]] = defaultdict(
    list
  )  # (tag, valid_lanes, ln)
  edges_d_info: dict[tuple[int, int], list[tuple[int, int, int]]] = defaultdict(list)  # (ch, bank, ln)
  edges_inst_owner_pg: dict[tuple[int, int], tuple[tuple[int, int], int]] = {}
  e2_tag_to_chain: dict[int, int] = {}
  e2_tag_to_op: dict[int, tuple[tuple[int, int], int]] = {}
  e2_events: list[dict[str, Any]] = []
  end_retire_by_owner_chain: dict[tuple[tuple[int, int], int], tuple[int, int]] = {}

  # Pre-index exact UCE e2_accept full (ctx_slot, ctx_generation) owners by (edge, parent_tag) (BLOCKER-2)
  uce_e2_owner_by_edge_tag: dict[tuple[int, int], tuple[int, int]] = {}
  uce_pre_p, _uce_pre_comp = (
    resolve_stream_path(probe_dir, "uce_issue.jsonl") if probe_dir.is_dir() else (None, None)
  )
  if uce_pre_p is not None:
    for ln_u, raw_u in iter_jsonl_lines(uce_pre_p):
      if ln_u == 1 or '"e2_accept"' not in raw_u:
        continue
      obj_u = json.loads(raw_u)
      if obj_u.get("stage") != "e2_accept" or "edge" not in obj_u:
        continue
      ow_u = _resolve_owner_pair(_owner_pair_from_obj(obj_u.get("owner")), owners, owners_lo16)
      if ow_u is not None and obj_u.get("parent_tag") is not None:
        uce_e2_owner_by_edge_tag[(int(obj_u["edge"]), parse_hex_or_int(obj_u["parent_tag"], 0))] = ow_u

  if edges_p is not None:
    for ln, raw in iter_jsonl_lines(edges_p):
      if ln == 1:
        continue
      obj = json.loads(raw)
      if obj.get("event") == "end" or "instance" not in obj:
        continue
      e = int(obj["edge"])
      inst = int(obj["instance"])
      ow_raw = _owner_pair_from_obj(obj.get("owner"))
      ow = _resolve_owner_pair(ow_raw, owners, owners_lo16)
      pg = obj.get("phase_generation")
      if ow is not None and isinstance(pg, int):
        edges_inst_owner_pg[(e, inst)] = (ow, pg)
        # Backfill phase_generation / grant_mask on grants that had 0 in w1_budget
        for g in grants:
          if g["owner"] == ow and g["t_open"] <= e <= g["t_rel"]:
            if g["phase_generation"] == 0 and pg > 0:
              g["phase_generation"] = pg
            g["grant_mask"] |= 1 << inst
      if inst == 0:
        for fe in obj.get("frontend") or ():
          st = fe.get("stage")
          if st == "e2":
            tag = int(fe["tag"])
            f_ctx = int(fe["ctx_slot"])
            f_ow = uce_e2_owner_by_edge_tag.get((e, tag))
            if f_ow is None:
              active_g = {
                g["owner"] for g in grants if g["owner"][0] == f_ctx and g["t_open"] <= e <= g["t_rel"]
              }
              if len(active_g) == 1:
                f_ow = next(iter(active_g))
            if f_ow is None:
              ctx_ows = [o for o in owners if o[0] == f_ctx]
              if len(ctx_ows) == 1:
                f_ow = ctx_ows[0]
            if f_ow is None:
              raise DerivedTraceError(
                "FAIL",
                f"edges.jsonl line {ln}: unresolved live owner generation for E2 tag 0x{tag:x} "
                f"ctx {f_ctx} at edge {e}",
              )
            op_idx = int(fe.get("operation", -1))
            e2_tag_to_op[tag] = (f_ow, op_idx)
            sl = slot_by_owner.get(f_ow, "A")
            ch_hit = op_to_chain_by_slot.get(sl, {}).get(op_idx)
            if ch_hit is not None:
              e2_tag_to_chain[tag] = ch_hit
            e2_events.append(
              {
                "edge": e,
                "ctx_slot": f_ctx,
                "owner": f_ow,
                "pc": int(fe.get("pc", 0)),
                "tag": tag,
                "operation": op_idx,
                "instance_mask": int(fe.get("instance_mask", 0)),
                "am_bank": int(fe.get("am_bank", 0)),
                "raw_line": ln,
              }
            )
        ps_raw = obj.get("phase_signal")
        ps_list = [ps_raw] if isinstance(ps_raw, Mapping) else (ps_raw if isinstance(ps_raw, list) else ())
        for ps in ps_list:
          if isinstance(ps, Mapping) and ps.get("stage") == "phase_open":
            p_ow = _resolve_owner_pair(
              (int(ps.get("ctx_slot", 0)), int(ps.get("ctx_generation", 0))), owners, owners_lo16
            )
            p_mask = int(ps.get("mapping", 0))
            p_pg = int(ps.get("phase_generation", 0))
            if p_ow is not None:
              matched = False
              for g in grants:
                if g["owner"] == p_ow and abs(g["t_open"] - e) <= 2:
                  if p_mask:
                    g["grant_mask"] = p_mask
                  if p_pg:
                    g["phase_generation"] = p_pg
                  matched = True
                  break
              if not matched and p_mask:
                grants.append(
                  {
                    "owner": p_ow,
                    "t_open": e,
                    "t_rel": profile.last_edge,
                    "grant_mask": p_mask,
                    "phase_generation": p_pg,
                    "raw_line_open": ln,
                  }
                )
      for item in obj.get("L") or ():
        if int(item.get("valid_bytes", 0)) > 0:
          edges_l_chains[(e, inst)].append(
            (int(item["block"]), int(item.get("phase_generation", pg or 0)), ln)
          )
      for op_it in obj.get("operand") or ():
        if op_it.get("stage") in ("consume", "release") and isinstance(op_it.get("tag"), int):
          e2_tag_to_chain[int(op_it["tag"])] = int(op_it["block"])
      for comp in obj.get("compute") or ():
        vl = int(comp.get("valid_lanes", 0))
        if vl > 0:
          edges_m_info[(e, inst)].append((int(comp.get("tag", 0)), vl, ln))
      for dr in obj.get("D") or ():
        if dr.get("logical_chain") is not None:
          edges_d_info[(e, inst)].append(
            (int(dr["logical_chain"]), int(dr.get("am_bank", dr.get("bank", 0))), ln)
          )
      for ch_st in obj.get("chains") or ():
        if isinstance(ch_st, Mapping) and int(ch_st.get("end", 0)) == 1 and ow is not None:
          lch = int(ch_st["logical_chain"])
          end_retire_by_owner_chain.setdefault((ow, lch), (e, ln))

  def _find_grant(edge: int, inst: int) -> dict[str, Any] | None:
    for g in grants:
      if g["t_open"] <= edge <= g["t_rel"] and ((g["grant_mask"] >> inst) & 1):
        return g
    return None

  def _block_pos_for(ow: tuple[int, int], ch: int) -> int:
    sl = slot_by_owner.get(ow, "A")
    bm = block_map_by_slot.get(sl, {})
    if ch in bm:
      return bm[ch][2]
    # Fallback when policy has no explicit actions (e.g., synthetic unit test)
    return ch

  # 3. Stream stall_and_am.jsonl(.gz) joined with edges.jsonl -> exact aggregate CU.L, CU.M, CU.D!
  stall_p, stall_comp = (
    resolve_stream_path(probe_dir, "stall_and_am.jsonl") if probe_dir.is_dir() else (None, None)
  )
  stall_rel, stall_sha = _reg_file(stall_p, stall_comp)

  # Key: (edge, inst, kind, block_pos) -> aggregate record
  agg_lmd: dict[tuple[int, int, str, int], dict[str, Any]] = {}
  diag_zero_events: list[dict[str, Any]] = []
  stall_spans_by_inst: dict[int, list[tuple[int, int, str]]] = defaultdict(list)
  stall_bits_by_edge_inst: dict[tuple[int, int], set[str]] = defaultdict(set)
  stall_hist_by_inst: dict[int, Counter[str]] = defaultdict(Counter)
  stall_records_by_inst: Counter[int] = Counter()
  stall_distinct_edges_by_inst: dict[int, set[int]] = defaultdict(set)
  stall_bit_distinct_edges_by_inst: dict[int, dict[str, set[int]]] = defaultdict(lambda: defaultdict(set))

  if stall_p is not None:
    for ln, raw in iter_jsonl_lines(stall_p):
      if ln == 1:
        continue
      obj = json.loads(raw)
      if obj.get("event") == "end" or obj.get("trailer") is True or "edge" not in obj:
        continue
      e = int(obj["edge"])
      if e < 1 or (profile.last_edge > 0 and e > profile.last_edge):
        continue
      inst = int(obj["instance"])
      sdk = str(obj.get("source_delivery_kind", ""))
      sbits = _parse_stall_bits(obj.get("stall_bits"))
      if sbits:
        stall_records_by_inst[inst] += 1
        stall_distinct_edges_by_inst[inst].add(e)
        for sb in sbits:
          stall_hist_by_inst[inst][sb] += 1
          stall_bits_by_edge_inst[(e, inst)].add(sb)
          stall_bit_distinct_edges_by_inst[inst][sb].add(e)

      diag_z = int(obj.get("diag_zero_or_cancel", 0) or 0)
      if sdk == "diag_zero_or_cancel" or diag_z != 0:
        diag_zero_events.append({"edge": e, "instance": inst, "sdk": sdk, "raw_line": ln})
        continue
      if sdk in ("preload_fill", "stall_only", ""):
        continue

      # Resolve owner & phase_generation
      ow = _resolve_owner_pair(_owner_pair_from_obj(obj.get("owner")), owners, owners_lo16)
      ag = _find_grant(e, inst)
      e_ow_pg = edges_inst_owner_pg.get((e, inst))
      if ow is None and ag is not None:
        ow = ag["owner"]
      if ow is None and e_ow_pg is not None:
        ow = e_ow_pg[0]
      if ow is None:
        continue
      pgen = 0
      if e_ow_pg is not None and e_ow_pg[0] == ow and e_ow_pg[1] > 0:
        pgen = e_ow_pg[1]
      elif ag is not None and ag["owner"] == ow and ag["phase_generation"] > 0:
        pgen = int(ag["phase_generation"])
      scope_key = f"{profile.run_id}|tile=0|owner=ctx{ow[0]}_gen{ow[1]}|phase={pgen}|inst={inst}"

      if sdk == "preload_l_write":
        ch_raw = obj.get("chain")
        el_list = edges_l_chains.get((e, inst), ())
        if profile.instances > 1 and not el_list:
          continue
        ch = int(ch_raw) if ch_raw is not None else (el_list[0][0] if el_list else 0)
        bpos = _block_pos_for(ow, ch)
        k = (e, inst, "CU.L", bpos)
        agg_l = agg_lmd.get(k)
        if agg_l is None:
          agg_lmd[k] = {
            "name": "CU.L",
            "edge": e,
            "instance": inst,
            "scope_key": scope_key,
            "block": bpos,
            "chain": ch,
            "owner": f"ctx{ow[0]}_gen{ow[1]}",
            "phase_generation": pgen,
            "operand_group": int(obj["operand_group"]) if obj.get("operand_group") is not None else -1,
            "group_generation": str(obj.get("group_generation", "0x0")),
            "word_count": 1,
            "raw_file": stall_rel,
            "raw_lines": [ln],
            "raw_sha256": stall_sha,
            "compressed": stall_comp,
          }
        else:
          agg_l["word_count"] += 1
          if len(agg_l["raw_lines"]) < 8:
            agg_l["raw_lines"].append(ln)

      elif sdk in ("preload_mac", "vrf_mac"):
        eff = int(obj.get("effective_work", 0) or 0)
        amask = parse_hex_or_int(obj.get("active_mask"), 0)
        if eff <= 0 or amask == 0:
          diag_zero_events.append({"edge": e, "instance": inst, "sdk": sdk, "raw_line": ln})
          continue
        em_list = edges_m_info.get((e, inst), ())
        if profile.instances > 1 and not em_list:
          continue
        ch_raw = obj.get("chain")
        if ch_raw is not None:
          ch = int(ch_raw)
        else:
          ch = 0
          for m_tag, _vl, _mln in em_list:
            if m_tag in e2_tag_to_chain:
              ch = e2_tag_to_chain[m_tag]
              break
        bpos = _block_pos_for(ow, ch)
        sl = slot_by_owner.get(ow, "A")
        bank = int(obj["bank"]) if obj.get("bank") is not None else bank_map_by_slot.get(sl, {}).get(ch, 0)
        k = (e, inst, "CU.M", bpos)
        agg_m = agg_lmd.get(k)
        if agg_m is None:
          agg_lmd[k] = {
            "name": "CU.M",
            "edge": e,
            "instance": inst,
            "scope_key": scope_key,
            "block": bpos,
            "chain": ch,
            "owner": f"ctx{ow[0]}_gen{ow[1]}",
            "phase_generation": pgen,
            "am_bank": bank,
            "source_kind": sdk,
            "effective_work": eff,
            "pe_beats": max(1, len(em_list)),
            "active_mask_hex": hex(amask),
            "raw_file": stall_rel,
            "raw_lines": [ln],
            "raw_sha256": stall_sha,
            "compressed": stall_comp,
          }
        else:
          agg_m["effective_work"] += eff
          if len(agg_m["raw_lines"]) < 8:
            agg_m["raw_lines"].append(ln)

      elif sdk == "am_drain":
        ed_list = edges_d_info.get((e, inst), ())
        if profile.instances > 1 and not ed_list:
          continue
        if obj.get("chain") is not None:
          ch = int(obj["chain"])
        elif ed_list:
          ch = ed_list[0][0]
        else:
          ch = 0
        bank = int(obj["bank"]) if obj.get("bank") is not None else (ed_list[0][1] if ed_list else 0)
        bpos = _block_pos_for(ow, ch)
        k = (e, inst, "CU.D", bpos)
        agg_d = agg_lmd.get(k)
        if agg_d is None:
          agg_lmd[k] = {
            "name": "CU.D",
            "edge": e,
            "instance": inst,
            "scope_key": scope_key,
            "block": bpos,
            "chain": ch,
            "owner": f"ctx{ow[0]}_gen{ow[1]}",
            "phase_generation": pgen,
            "am_bank": bank,
            "drain_words": 1,
            "raw_file": stall_rel,
            "raw_lines": [ln],
            "raw_sha256": stall_sha,
            "compressed": stall_comp,
          }
        else:
          agg_d["drain_words"] += 1
          if len(agg_d["raw_lines"]) < 8:
            agg_d["raw_lines"].append(ln)

  # Build strictly non-overlapping coalesced stall spans per physical instance
  stall_by_inst_sorted: dict[int, list[tuple[int, str]]] = defaultdict(list)
  for (e, inst), bset in sorted(stall_bits_by_edge_inst.items()):
    stall_by_inst_sorted[inst].append((e, ",".join(sorted(bset))))
  for inst, items in stall_by_inst_sorted.items():
    cur_s0, cur_s1, cur_lbl = items[0][0], items[0][0], items[0][1]
    for e, lbl in items[1:]:
      if lbl == cur_lbl and e == cur_s1 + 1:
        cur_s1 = e
      else:
        stall_spans_by_inst[inst].append((cur_s0, cur_s1, cur_lbl))
        cur_s0, cur_s1, cur_lbl = e, e, lbl
    stall_spans_by_inst[inst].append((cur_s0, cur_s1, cur_lbl))

  # 4. Compute independent raw-stream truth sets for Plan §6.3 SQL & bookmarks
  m_insts_by_edge: dict[int, set[int]] = defaultdict(set)
  lmd_by_scope_edge: dict[tuple[str, int], set[tuple[str, int]]] = defaultdict(set)
  lmd_by_edge_inst_blk: dict[tuple[int, int], set[tuple[str, int]]] = defaultdict(set)
  raw_lmd_multiset: list[tuple[str, int, int, str, int]] = []
  for agg_v in agg_lmd.values():
    r_name = str(agg_v["name"])
    r_edge = int(agg_v["edge"])
    r_inst = int(agg_v["instance"])
    r_scope = str(agg_v["scope_key"])
    r_blk = int(agg_v["block"])
    raw_lmd_multiset.append((r_name, r_edge, r_inst, r_scope, r_blk))
    if r_name == "CU.M":
      m_insts_by_edge[r_edge].add(r_inst)
    lmd_by_scope_edge[(r_scope, r_edge)].add((r_name, r_blk))
    lmd_by_edge_inst_blk[(r_edge, r_inst)].add((r_name, r_blk))
  raw_lmd_multiset.sort()

  raw_four_mac_edges = sorted(e for e, insts in m_insts_by_edge.items() if len(insts) == 4)
  concurrent_active_vme_dist: dict[str, int] = {str(k): 0 for k in range(1, max(4, profile.instances) + 1)}
  for insts in m_insts_by_edge.values():
    if insts:
      k_str = str(len(insts))
      concurrent_active_vme_dist[k_str] = concurrent_active_vme_dist.get(k_str, 0) + 1
  raw_triple_lmd = sorted(
    (scope, e)
    for (scope, e), pairs in lmd_by_scope_edge.items()
    if ("CU.L", 2) in pairs and ("CU.M", 1) in pairs and ("CU.D", 0) in pairs
  )

  # Counter-evidence #1: full-grant window edges where < 4 instances have effective CU.M
  raw_partial_grant_samples: list[dict[str, Any]] = []
  if profile.instances == 4 and len(grants) >= 2:
    # Find edges where union of active grant masks == 0xF
    all_edges_m = sorted(m_insts_by_edge.keys())
    for e in all_edges_m:
      umask = 0
      for g in grants:
        if g["t_open"] <= e <= g["t_rel"]:
          umask |= int(g["grant_mask"])
      if umask == 0xF and len(m_insts_by_edge[e]) < 4:
        missing = sorted({0, 1, 2, 3} - m_insts_by_edge[e])
        raw_partial_grant_samples.append(
          {
            "edge": e,
            "active_mac_instances": sorted(m_insts_by_edge[e]),
            "missing_instances": missing,
            "missing_stall_bits": {
              str(i): sorted(stall_bits_by_edge_inst.get((e, i), ())) for i in missing
            },
            "raw_file": stall_rel,
            "raw_sha256": stall_sha,
            "compressed": stall_comp,
          }
        )
        if len(raw_partial_grant_samples) >= 4:
          break

  # Counter-evidence #2: adjacent-edge LM / MD stitched-only pairs & wrong-instance pairs
  lm_only_by_inst: dict[int, set[int]] = defaultdict(set)
  md_only_by_inst: dict[int, set[int]] = defaultdict(set)
  l_by_edge: dict[int, set[int]] = defaultdict(set)
  md_by_edge: dict[int, set[int]] = defaultdict(set)
  for (e, inst), pairs in lmd_by_edge_inst_blk.items():
    has_l2 = ("CU.L", 2) in pairs
    has_m1 = ("CU.M", 1) in pairs
    has_d0 = ("CU.D", 0) in pairs
    if has_l2:
      l_by_edge[e].add(inst)
    if has_m1 and has_d0:
      md_by_edge[e].add(inst)
    if not (has_l2 and has_m1 and has_d0):
      if has_l2 and has_m1:
        lm_only_by_inst[inst].add(e)
      if has_m1 and has_d0:
        md_only_by_inst[inst].add(e)

  raw_lmd_stitched_only: list[dict[str, Any]] = []
  for inst in range(profile.instances):
    lm_s = sorted(lm_only_by_inst[inst])
    md_s = sorted(md_only_by_inst[inst])
    if not lm_s or not md_s:
      continue
    best_pair: tuple[int, int, int] | None = None
    for e_lm in lm_s:
      for e_md in md_s:
        gap = abs(e_lm - e_md)
        if best_pair is None or gap < best_pair[0]:
          best_pair = (gap, e_lm, e_md)
    if best_pair is not None:
      raw_lmd_stitched_only.append(
        {"instance": inst, "lm_edge": best_pair[1], "md_edge": best_pair[2], "edge_gap": best_pair[0]}
      )
  raw_lmd_wrong_inst: list[dict[str, Any]] = []
  for e in sorted(set(l_by_edge) & set(md_by_edge)):
    if not (l_by_edge[e] & md_by_edge[e]):
      raw_lmd_wrong_inst.append(
        {"edge": e, "l2_instances": sorted(l_by_edge[e]), "md_instances": sorted(md_by_edge[e])}
      )
      if len(raw_lmd_wrong_inst) >= 4:
        break

  # 5. Stream MFE / W6, RVV falu_uop, W4 payload (bounded summary + spans), UCE, retirements, boundary
  mfe_events: list[dict[str, Any]] = []
  mfe_out_moves: dict[tuple[tuple[int, int], str], dict[str, Any]] = {}
  mfe_in_moves: dict[tuple[tuple[int, int], str], dict[str, Any]] = {}
  mfe_p, mfe_comp = resolve_stream_path(probe_dir, "mfe_w6.jsonl") if probe_dir.is_dir() else (None, None)
  mfe_rel, mfe_sha = _reg_file(mfe_p, mfe_comp)
  if mfe_p is not None:
    for ln, raw in iter_jsonl_lines(mfe_p):
      if ln == 1:
        continue
      obj = json.loads(raw)
      if obj.get("event") == "end" or obj.get("trailer") is True or "edge" not in obj:
        continue
      e = int(obj["edge"])
      if e < 1 or (profile.last_edge > 0 and e > profile.last_edge):
        continue
      ow = _resolve_owner_pair(_owner_pair_from_obj(obj.get("owner")), owners, owners_lo16)
      if ow is None:
        continue
      ek = str(obj.get("event_kind", ""))
      direction = str(obj.get("direction", ""))
      txn = str(obj.get("txn_id", "0x0"))
      mfe_events.append(
        {
          "edge": e,
          "owner": ow,
          "event_kind": ek,
          "direction": direction,
          "txn_id": txn,
          "byte_length": int(obj.get("byte_length", 0) or 0),
          "frame_offset": parse_hex_or_int(obj.get("frame_offset"), 0),
          "l2_offset": parse_hex_or_int(obj.get("l2_offset"), 0),
          "raw_line": ln,
        }
      )
      tmap = mfe_out_moves if direction == "outbound" else mfe_in_moves
      if ek == "submit":
        tmap[(ow, txn)] = {
          "owner": ow,
          "txn_id": txn,
          "direction": direction,
          "submit": e,
          "submit_line": ln,
          "local_close": None,
          "remote_ack": None,
          "remote_ack_line": None,
          "wait_release": None,
          "wait_release_line": None,
          "frame_offset": parse_hex_or_int(obj.get("frame_offset"), 0),
          "byte_length": int(obj.get("byte_length", 0) or 0),
        }
      elif ek == "local_close" and (ow, txn) in tmap:
        tmap[(ow, txn)]["local_close"] = e
      elif ek == "remote_write_ack" and int(obj.get("remote_ack", 1)) == 1 and (ow, txn) in tmap:
        tmap[(ow, txn)]["remote_ack"] = e
        tmap[(ow, txn)]["remote_ack_line"] = ln
      elif ek == "wait_release":
        # Match most recent outbound/inbound move for this owner lacking wait_release
        for mv in reversed(list(mfe_out_moves.values())):
          if mv["owner"] == ow and mv["remote_ack"] is not None and mv["wait_release"] is None:
            mv["wait_release"] = e
            mv["wait_release_line"] = ln
            break

  # RVV falu_uop 1-to-1 spans
  rvv_spans: list[dict[str, Any]] = []
  rvv_p, rvv_comp = (
    resolve_stream_path(probe_dir, "rvv_falu_uop.jsonl") if probe_dir.is_dir() else (None, None)
  )
  _reg_file(rvv_p, rvv_comp)
  if rvv_p is not None:
    pending_rvv: dict[tuple[int, ...], tuple[int, int, int, int]] = {}
    for ln, raw in iter_jsonl_lines(rvv_p):
      if ln == 1:
        continue
      obj = json.loads(raw)
      if obj.get("event") == "end":
        continue
      ev = obj.get("event")
      e = int(obj["edge"])
      key = (
        int(obj["ctx_slot"]),
        int(obj["ctx_generation"]),
        int(obj["op_seq"]),
        int(obj["rob_entry"]),
        int(obj["uop_idx"]),
        int(obj["uop_type"]),
      )
      if ev == "issue":
        pending_rvv[key] = (e, int(obj["unit"]), int(obj["active_byte_mask"]), ln)
      elif ev == "return":
        iss = pending_rvv.pop(key, None)
        if iss is not None:
          rvv_spans.append(
            {
              "ctx_slot": key[0],
              "ctx_generation": key[1],
              "op_seq": key[2],
              "uop_type": key[5],
              "start": iss[0],
              "end": e,
              "unit": iss[1],
              "abm_hex": hex(iss[2]),
              "raw_line": iss[3],
            }
          )

  # W4 payload paired spans + in-place bank_write / store_visible / bank_read_deliver details (R29/R23)
  w4_spans: list[dict[str, Any]] = []
  last_visible_store_by_owner: dict[tuple[int, int], tuple[int, int]] = {}
  w4_p, w4_comp = resolve_stream_path(probe_dir, "w4_payload.jsonl") if probe_dir.is_dir() else (None, None)
  w4_rel, w4_sha = _reg_file(w4_p, w4_comp)
  if w4_p is not None:
    w4_pend: dict[tuple[tuple[int, int], str, str], tuple[int, bool, int, str, str, int, int]] = {}
    w4_aux: dict[tuple[tuple[int, int], int], dict[str, Any]] = {}
    for ln, raw in iter_jsonl_lines(w4_p):
      if ln == 1:
        continue
      obj = json.loads(raw)
      if obj.get("event") == "end" or obj.get("trailer") is True or "edge" not in obj:
        continue
      pk = str(obj.get("path_kind", ""))
      if pk not in (
        "vec_req",
        "vec_rsp",
        "scalar_req",
        "scalar_rsp",
        "bank_write",
        "store_visible",
        "bank_read_issue",
        "bank_read_deliver",
      ):
        continue
      e = int(obj["edge"])
      if e < 1 or (profile.last_edge > 0 and e > profile.last_edge):
        continue
      ow = _resolve_owner_pair(_owner_pair_from_obj(obj.get("owner")), owners, owners_lo16)
      if ow is None:
        continue
      req_s = str(obj.get("req_id", ""))
      req_i = parse_hex_or_int(req_s, -1)
      if pk in ("bank_write", "store_visible", "bank_read_issue", "bank_read_deliver"):
        if req_i >= 0:
          parent_req_i = req_i >> 16
          akey = (ow, parent_req_i)
          aent = w4_aux.setdefault(akey, {})
          if pk == "bank_write":
            aent["bank"] = obj.get("bank")
            aent["bank_addr_hex"] = hex(int(obj.get("addr", 0)))
            aent["bank_write_edge"] = e
            aent["bank_write_line"] = ln
          elif pk == "store_visible":
            aent["store_visible_edge"] = e
            aent["store_visible_line"] = ln
            prev_vs = last_visible_store_by_owner.get(ow)
            if prev_vs is None or e >= prev_vs[0]:
              last_visible_store_by_owner[ow] = (e, ln)
          elif pk == "bank_read_issue":
            aent["bank"] = obj.get("bank")
            aent["bank_addr_hex"] = hex(int(obj.get("addr", 0)))
            aent["bank_read_issue_edge"] = e
          elif pk == "bank_read_deliver":
            aent["bank_read_deliver_edge"] = e
            aent["bank_read_deliver_line"] = ln
        continue
      chan = "vec" if pk.startswith("vec_") else "scalar"
      rk = (ow, chan, req_s)
      if pk.endswith("_req"):
        be_hex = str(obj.get("byte_enable", "0x0"))
        bm_hex = str(obj.get("byte_mask", "0x0"))
        is_w = parse_hex_or_int(be_hex, 0) != 0
        w4_pend[rk] = (e, is_w, int(obj.get("addr", 0)), be_hex, bm_hex, ln, req_i)
      else:
        lat = w4_pend.pop(rk, None)
        if lat is not None:
          req_e, is_w, addr, be_hex, bm_hex, req_ln, p_req_i = lat
          aux = w4_aux.pop((ow, p_req_i >> 8), {}) if p_req_i >= 0 else {}
          if is_w and int(obj.get("visible", 0)) == 1 and "store_visible_edge" not in aux:
            prev_vs = last_visible_store_by_owner.get(ow)
            if prev_vs is None or e >= prev_vs[0]:
              last_visible_store_by_owner[ow] = (e, ln)
          span_rec: dict[str, Any] = {
            "owner": ow,
            "channel": chan,
            "is_write": is_w,
            "start": req_e,
            "end": e,
            "addr_hex": hex(addr),
            "byte_enable_hex": be_hex,
            "byte_mask_hex": bm_hex,
            "producer_kind": str(obj.get("producer_kind", "")),
            "raw_line": req_ln,
          }
          for ak in (
            "bank",
            "bank_addr_hex",
            "bank_write_edge",
            "store_visible_edge",
            "bank_read_deliver_edge",
          ):
            if ak in aux and aux[ak] is not None:
              span_rec[ak] = aux[ak]
          w4_spans.append(span_rec)

  # Boundary milestones & R19 exact full-TaskKey -> (ctx_slot, ctx_generation) binding
  def _tk_tuple_from_mapping(m: Mapping[str, Any]) -> tuple[int, int, int, int, int] | None:
    req_k = ("launch_generation", "root_launch_generation", "dispatch_ordinal", "task_id", "context_handle")
    if all(k in m for k in req_k):
      return (
        parse_hex_or_int(m["launch_generation"], 0),
        parse_hex_or_int(m["root_launch_generation"], 0),
        parse_hex_or_int(m["dispatch_ordinal"], 0),
        parse_hex_or_int(m["task_id"], 0),
        parse_hex_or_int(m["context_handle"], 0),
      )
    return None

  tk_to_owner: dict[tuple[int, int, int, int, int], tuple[int, int]] = {}
  man_p = passive / "manifest.json"
  man_obj = json.loads(man_p.read_text(encoding="utf-8")) if man_p.is_file() else {}
  win_p_early = passive / "window.json"
  win_obj_early = json.loads(win_p_early.read_text(encoding="utf-8")) if win_p_early.is_file() else {}
  for src_doc in (man_obj, win_obj_early):
    for adm in src_doc.get("admissions") or ():
      if not isinstance(adm, Mapping):
        continue
      ow_adm = _owner_pair_from_obj(adm.get("owner"))
      ow_raw_m = adm.get("owner")
      ow_map: Mapping[str, Any] = ow_raw_m if isinstance(ow_raw_m, Mapping) else {}
      tk_map = (
        ow_map.get("task_key") if isinstance(ow_map.get("task_key"), Mapping) else adm.get("task_key")
      )
      tk_t = _tk_tuple_from_mapping(tk_map) if isinstance(tk_map, Mapping) else None
      if ow_adm is not None and tk_t is not None:
        prev_ow = tk_to_owner.get(tk_t)
        if prev_ow is not None and prev_ow != ow_adm:
          raise DerivedTraceError("FAIL", f"ambiguous TaskKey {tk_t} mapped to both {prev_ow} and {ow_adm}")
        tk_to_owner[tk_t] = ow_adm

  boundary_events: list[dict[str, Any]] = []
  output_ready_by_owner: dict[tuple[int, int], int] = {}
  task_lifecycle_by_owner: dict[tuple[int, int], dict[str, Any]] = {}
  first_admit_edge: int | None = None
  bnd_p = passive / "boundary.json"
  bnd_rel, bnd_sha = _reg_file(bnd_p)
  if bnd_p.is_file():
    bnd = json.loads(bnd_p.read_text(encoding="utf-8"))
    msgs = list(bnd.get("messages", ()))
    # Pass 1: enrich tk_to_owner from TASK_COMMIT / TASK_COMMIT_FINAL with explicit ctx_slot/gen
    for msg in msgs:
      mtype = str(msg.get("type", ""))
      fields = msg.get("fields") or {}
      if not isinstance(fields, Mapping):
        continue
      if mtype in ("TASK_COMMIT", "TASK_COMMIT_FINAL") and "ctx_slot" in fields:
        tk_t = _tk_tuple_from_mapping(fields)
        ow_m = _resolve_owner_pair(
          (parse_hex_or_int(fields["ctx_slot"], 0), parse_hex_or_int(fields.get("ctx_generation", 0), 0)),
          owners,
          owners_lo16,
        )
        if ow_m is None:
          ow_m = (
            parse_hex_or_int(fields["ctx_slot"], 0),
            parse_hex_or_int(fields.get("ctx_generation", 0), 0),
          )
        if tk_t is not None:
          prev_ow = tk_to_owner.get(tk_t)
          if prev_ow is not None and prev_ow != ow_m:
            raise DerivedTraceError(
              "FAIL",
              f"boundary {mtype} TaskKey {tk_t} owner {ow_m} conflicts with manifest owner {prev_ow}",
            )
          tk_to_owner[tk_t] = ow_m

    # Pass 2: record boundary events with exact owner + enforce R19 output_ready attribution
    for idx_m, msg in enumerate(msgs):
      mtype = str(msg.get("type", ""))
      e = int(msg.get("edge", 0))
      if e < 1 or (profile.last_edge > 0 and e > profile.last_edge):
        continue
      fields = msg.get("fields") or {}
      tk_t = _tk_tuple_from_mapping(fields) if isinstance(fields, Mapping) else None
      msg_ow: tuple[int, int] | None = None
      if tk_t is not None and tk_t in tk_to_owner:
        msg_ow = tk_to_owner[tk_t]
      elif isinstance(fields, Mapping) and "ctx_slot" in fields:
        raw_ow = (
          parse_hex_or_int(fields["ctx_slot"], 0),
          parse_hex_or_int(fields.get("ctx_generation", 0), 0),
        )
        msg_ow = _resolve_owner_pair(raw_ow, owners, owners_lo16) or raw_ow

      if mtype in (
        "TASK_PLAN",
        "TASK_COMMIT",
        "TASK_COMMIT_FINAL",
        "PHASE_SIGNAL",
        "RETIRE_READY",
        "RETIRE",
        "TASK_COMPLETION",
      ):
        b_ent: dict[str, Any] = {
          "edge": e,
          "type": mtype,
          "fields": fields,
          "msg_index": idx_m,
          "owner": f"ctx{msg_ow[0]}_gen{msg_ow[1]}" if msg_ow is not None else "",
          "dispatch_ordinal": tk_t[2]
          if tk_t is not None
          else (
            parse_hex_or_int(fields.get("dispatch_ordinal"), -1) if isinstance(fields, Mapping) else -1
          ),
        }
        boundary_events.append(b_ent)
      if msg_ow is not None:
        lc = task_lifecycle_by_owner.setdefault(
          msg_ow,
          {
            "owner": f"ctx{msg_ow[0]}_gen{msg_ow[1]}",
            "task_key": list(tk_t) if tk_t is not None else None,
            "enqueue_edge": None,
            "task_commit_edge": None,
            "task_commit_final_edge": None,
            "remote_ack_edge": None,
            "output_ready_edge": None,
            "retire_edge": None,
          },
        )
        if mtype == "TASK_PLAN" and lc["enqueue_edge"] is None:
          lc["enqueue_edge"] = e
        elif mtype == "TASK_COMMIT":
          lc["task_commit_edge"] = e
        elif mtype == "TASK_COMMIT_FINAL":
          lc["task_commit_final_edge"] = e
        elif mtype == "RETIRE":
          lc["retire_edge"] = e

      if mtype == "TASK_COMMIT_FINAL" and first_admit_edge is None:
        first_admit_edge = e
      if mtype == "PHASE_SIGNAL" and (
        fields.get("direction") == "output_ready" or int(fields.get("phase", -1)) == 1
      ):
        if msg_ow is None:
          if tk_to_owner or len(owners) > 1:
            raise DerivedTraceError(
              "FAIL",
              f"R19: unmapped output_ready PHASE_SIGNAL at edge {e} (task_key={tk_t}, fields={fields})",
            )
          if len(owners) == 1:
            msg_ow = next(iter(owners))
        if msg_ow is not None:
          if msg_ow in output_ready_by_owner:
            raise DerivedTraceError(
              "FAIL",
              f"R19: duplicate output_ready publish for owner {msg_ow}: "
              f"prior={output_ready_by_owner[msg_ow]}, duplicate={e}",
            )
          output_ready_by_owner[msg_ow] = e
          if msg_ow in task_lifecycle_by_owner:
            task_lifecycle_by_owner[msg_ow]["output_ready_edge"] = e

  # Enrich task_lifecycle with final outbound MFE remote_ack per owner
  for mv in mfe_out_moves.values():
    ow_m = mv["owner"]
    ra = mv.get("remote_ack")
    if isinstance(ra, int):
      lc = task_lifecycle_by_owner.setdefault(
        ow_m,
        {
          "owner": f"ctx{ow_m[0]}_gen{ow_m[1]}",
          "task_key": None,
          "enqueue_edge": None,
          "task_commit_edge": None,
          "task_commit_final_edge": None,
          "remote_ack_edge": None,
          "output_ready_edge": output_ready_by_owner.get(ow_m),
          "retire_edge": None,
        },
      )
      if lc["remote_ack_edge"] is None or ra > int(lc["remote_ack_edge"]):
        lc["remote_ack_edge"] = ra

  # UCE issue, return & coalesced lane==0 stall spans (R29) + Retirements
  uce_issues_by_ctx: dict[int, list[dict[str, Any]]] = defaultdict(list)
  uce_returns_by_ctx: dict[int, list[dict[str, Any]]] = defaultdict(list)
  uce_stall_l0_raw: dict[int, list[tuple[int, int, str, int]]] = defaultdict(list)
  uce_p, uce_comp = (
    resolve_stream_path(probe_dir, "uce_issue.jsonl") if probe_dir.is_dir() else (None, None)
  )
  _reg_file(uce_p, uce_comp)
  if uce_p is not None:
    for ln, raw in iter_jsonl_lines(uce_p):
      if ln == 1:
        continue
      obj = json.loads(raw)
      if obj.get("event") == "end" or obj.get("trailer") is True or "edge" not in obj:
        continue
      st = str(obj.get("stage", ""))
      if st not in ("issue", "return", "stall"):
        continue
      e = int(obj["edge"])
      if e < 1 or (profile.last_edge > 0 and e > profile.last_edge):
        continue
      ow = _owner_pair_from_obj(obj.get("owner"))
      if ow is None:
        continue
      if st == "issue":
        uce_issues_by_ctx[ow[0]].append(
          {
            "edge": e,
            "ctx": ow[0],
            "gen": ow[1],
            "op_seq": int(obj.get("op_seq", 0)),
            "pc_hex": str(obj.get("pc", "0x0")),
            "word_hex": str(obj.get("insn_word", "0x0")),
            "raw_line": ln,
          }
        )
      elif st == "return":
        uce_returns_by_ctx[ow[0]].append(
          {
            "edge": e,
            "ctx": ow[0],
            "gen": ow[1],
            "op_seq": int(obj.get("op_seq", 0)),
            "parent_tag": str(obj.get("parent_tag") or ""),
            "return_source": str(obj.get("return_source") or ""),
            "raw_line": ln,
          }
        )
      elif st == "stall" and int(obj.get("lane", -1)) == 0:
        uce_stall_l0_raw[ow[0]].append((e, ow[1], str(obj.get("pc", "0x0")), int(obj.get("op_seq", 0))))

  uce_stall_spans_by_ctx: dict[int, list[dict[str, Any]]] = defaultdict(list)
  for ctx_i, srows in uce_stall_l0_raw.items():
    srows.sort(key=lambda x: (x[0], x[1], x[3]))
    # Deduplicate same-edge lane 0 stalls and coalesce contiguous edges with same (gen, pc)
    dedup: list[tuple[int, int, str, int]] = []
    for item in srows:
      if not dedup or dedup[-1][0] != item[0]:
        dedup.append(item)
    cur_s0, cur_gen, cur_pc, cur_seq = dedup[0]
    cur_s1 = cur_s0
    for e_i, g_i, pc_i, seq_i in dedup[1:]:
      if g_i == cur_gen and pc_i == cur_pc and e_i == cur_s1 + 1:
        cur_s1 = e_i
      else:
        uce_stall_spans_by_ctx[ctx_i].append(
          {
            "start": cur_s0,
            "end": cur_s1,
            "ctx": ctx_i,
            "gen": cur_gen,
            "pc_hex": cur_pc,
            "op_seq": cur_seq,
          }
        )
        cur_s0, cur_s1, cur_gen, cur_pc, cur_seq = e_i, e_i, g_i, pc_i, seq_i
    uce_stall_spans_by_ctx[ctx_i].append(
      {"start": cur_s0, "end": cur_s1, "ctx": ctx_i, "gen": cur_gen, "pc_hex": cur_pc, "op_seq": cur_seq}
    )

  retires_by_ctx: dict[int, list[dict[str, Any]]] = defaultdict(list)
  ret_p, ret_comp = resolve_stream_path(passive, "retirements.jsonl")
  _reg_file(ret_p, ret_comp)
  if ret_p is not None:
    i_ctx = _RET_IDX["ctx_slot"]
    i_gen = _RET_IDX["ctx_generation"]
    i_seq = _RET_IDX["op_seq"]
    i_pc = _RET_IDX["pc"]
    i_ins = _RET_IDX["instruction"]
    for ln, raw in iter_jsonl_lines(ret_p):
      obj = json.loads(raw)
      words = obj.get("words")
      if not isinstance(words, list) or len(words) < 6:
        continue
      e = int(obj["edge_ordinal"])
      if e < 1 or (profile.last_edge > 0 and e > profile.last_edge):
        continue
      ctx = int(words[i_ctx])
      retires_by_ctx[ctx].append(
        {
          "edge": e,
          "ctx": ctx,
          "gen": int(words[i_gen]),
          "op_seq": int(words[i_seq]),
          "pc_hex": hex(int(words[i_pc])),
          "word_hex": hex(int(words[i_ins])),
          "raw_line": ln,
        }
      )

  # Services.json (cancel anchors) & window.json (dual-ledger VME/RVV flags per owner)
  svc_p = passive / "services.json"
  svc_rel, svc_sha = _reg_file(svc_p)
  svc_obj = json.loads(svc_p.read_text(encoding="utf-8")) if svc_p.is_file() else {}
  win_p = passive / "window.json"
  win_obj = json.loads(win_p.read_text(encoding="utf-8")) if win_p.is_file() else {}
  flags_val = (
    win_obj.get("flags") if isinstance(win_obj, Mapping) and "flags" in win_obj else svc_obj.get("flags")
  )
  cancel_anchors = svc_obj.get("cancel_reuse_anchors") if isinstance(svc_obj, Mapping) else None
  late_echoes = svc_obj.get("late_echoes") if isinstance(svc_obj, Mapping) else None

  # Outputs & flags summary + inputs_sha256 & warm-prime window metadata (R29/R30)
  output_files: list[dict[str, Any]] = []
  for bin_p in sorted(passive.glob("*.bin")):
    b_rel, b_sha = _reg_file(bin_p)
    output_files.append(
      {"name": bin_p.name, "relpath": b_rel, "bytes": bin_p.stat().st_size, "sha256": b_sha}
    )
  inputs_sha_map: dict[str, Any] = {}
  if isinstance(man_obj.get("inputs_sha256"), Mapping):
    inputs_sha_map = dict(man_obj["inputs_sha256"])
  elif isinstance(svc_obj.get("inputs_sha256"), Mapping):
    inputs_sha_map = dict(svc_obj["inputs_sha256"])
  rep_p = capture_dir / "report.json"
  rep_obj = json.loads(rep_p.read_text(encoding="utf-8")) if rep_p.is_file() else {}
  if not inputs_sha_map and isinstance(rep_obj.get("inputs_sha256"), Mapping):
    inputs_sha_map = dict(rep_obj["inputs_sha256"])
  warm_excl = rep_obj.get("warm_prime_excluded_range") or svc_obj.get("warm_prime_excluded_range")
  meas_win = rep_obj.get("measured_main_window") or svc_obj.get("measured_main_window")
  steady_iv = rep_obj.get("steady_interval") or svc_obj.get("steady_interval")
  if task_lifecycle_by_owner:
    is_warm_prime = (passive / "prime_p0.bin").is_file()
    if is_warm_prime and warm_excl is None:
      lc_p = task_lifecycle_by_owner.get((0, 0))
      if lc_p is not None:
        p_lo = lc_p.get("task_commit_edge") or lc_p.get("enqueue_edge") or 1
        p_hi = lc_p.get("retire_edge") or lc_p.get("output_ready_edge")
        if isinstance(p_lo, int) and isinstance(p_hi, int):
          warm_excl = [p_lo, p_hi]
    meas_ows = [ow for ow in sorted(task_lifecycle_by_owner) if not (is_warm_prime and ow == (0, 0))]
    if meas_ows:
      starts = [
        task_lifecycle_by_owner[ow].get("task_commit_edge")
        or task_lifecycle_by_owner[ow].get("task_commit_final_edge")
        or task_lifecycle_by_owner[ow].get("enqueue_edge")
        for ow in meas_ows
      ]
      ends = [
        task_lifecycle_by_owner[ow].get("retire_edge")
        or task_lifecycle_by_owner[ow].get("output_ready_edge")
        for ow in meas_ows
      ]
      s_vals = [x for x in starts if isinstance(x, int)]
      e_vals = [x for x in ends if isinstance(x, int)]
      if meas_win is None and s_vals and e_vals:
        meas_win = [min(s_vals), max(e_vals)]
      if steady_iv is None and s_vals and e_vals:
        c0_ows = [ow for ow in meas_ows if ow[0] == 0]
        c1_ows = [ow for ow in meas_ows if ow[0] == 1]
        if c0_ows and c1_ows:
          c0_s = [
            x
            for ow in c0_ows
            if isinstance(
              x := (
                task_lifecycle_by_owner[ow].get("task_commit_edge")
                or task_lifecycle_by_owner[ow].get("task_commit_final_edge")
                or task_lifecycle_by_owner[ow].get("enqueue_edge")
              ),
              int,
            )
          ]
          c1_s = [
            x
            for ow in c1_ows
            if isinstance(
              x := (
                task_lifecycle_by_owner[ow].get("task_commit_edge")
                or task_lifecycle_by_owner[ow].get("task_commit_final_edge")
                or task_lifecycle_by_owner[ow].get("enqueue_edge")
              ),
              int,
            )
          ]
          c0_e = [
            x
            for ow in c0_ows
            if isinstance(
              x := (
                task_lifecycle_by_owner[ow].get("retire_edge")
                or task_lifecycle_by_owner[ow].get("output_ready_edge")
              ),
              int,
            )
          ]
          c1_e = [
            x
            for ow in c1_ows
            if isinstance(
              x := (
                task_lifecycle_by_owner[ow].get("retire_edge")
                or task_lifecycle_by_owner[ow].get("output_ready_edge")
              ),
              int,
            )
          ]
          if c0_s and c1_s and c0_e and c1_e:
            lo_st = max(min(c0_s), min(c1_s))
            hi_st = min(max(c0_e), max(c1_e))
            if lo_st <= hi_st:
              steady_iv = [lo_st, hi_st]
        if steady_iv is None and meas_win is not None:
          steady_iv = list(meas_win)
  window_summary: dict[str, Any] = {
    "warm_prime_excluded_range": warm_excl,
    "measured_main_window": meas_win,
    "steady_interval": steady_iv,
  }

  return {
    "run_id": profile.run_id,
    "instances": profile.instances,
    "last_edge": profile.last_edge,
    "owners": sorted(owners),
    "slot_by_owner": {f"ctx{c}_gen{g}": s for (c, g), s in sorted(slot_by_owner.items())},
    "grants": grants,
    "w1_dut_events": w1_dut_events,
    "w1_counters": w1_counters,
    "group_cycle_milestones": group_cycle_milestones,
    "last_use_milestones": last_use_milestones,
    "agg_lmd": agg_lmd,
    "diag_zero_events": diag_zero_events,
    "stall_spans_by_inst": dict(stall_spans_by_inst),
    "stall_hist_by_inst": {str(i): dict(c) for i, c in sorted(stall_hist_by_inst.items())},
    "stall_stats_by_inst": {
      str(i): {
        "records": int(stall_records_by_inst.get(i, 0)),
        "stall_union_edges": len(stall_distinct_edges_by_inst.get(i, set())),
        "distinct_edges_by_bit": {
          sb: len(eset) for sb, eset in sorted(stall_bit_distinct_edges_by_inst.get(i, {}).items())
        },
        "raw_records_by_bit": dict(sorted(stall_hist_by_inst.get(i, {}).items())),
      }
      for i in sorted(set(stall_hist_by_inst) | set(stall_distinct_edges_by_inst))
    },
    "concurrent_active_vme_dist": concurrent_active_vme_dist,
    "task_lifecycle": [v for _k, v in sorted(task_lifecycle_by_owner.items())],
    "window_summary": window_summary,
    "inputs_sha256": inputs_sha_map,
    "raw_lmd_multiset": raw_lmd_multiset,
    "raw_four_mac_edges": raw_four_mac_edges,
    "raw_partial_grant_samples": raw_partial_grant_samples,
    "raw_triple_lmd": raw_triple_lmd,
    "raw_lmd_stitched_only": raw_lmd_stitched_only,
    "raw_lmd_wrong_inst": raw_lmd_wrong_inst,
    "mfe_events": mfe_events,
    "mfe_out_moves": list(mfe_out_moves.values()),
    "mfe_in_moves": list(mfe_in_moves.values()),
    "rvv_spans": rvv_spans,
    "w4_spans": w4_spans,
    "last_visible_store_by_owner": {
      f"ctx{c}_gen{g}": {
        "edge": v[0],
        "raw_line": v[1],
        "raw_file": w4_rel,
        "raw_sha256": w4_sha,
        "compressed": w4_comp,
      }
      for (c, g), v in sorted(last_visible_store_by_owner.items())
    },
    "end_retire_by_owner_chain": {
      f"ctx{ow[0]}_gen{ow[1]}_ch{ch}": {
        "edge": v[0],
        "raw_line": v[1],
        "raw_file": edges_rel,
        "raw_sha256": edges_sha,
        "compressed": edges_comp,
      }
      for (ow, ch), v in sorted(end_retire_by_owner_chain.items())
    },
    "boundary_events": boundary_events,
    "output_ready_by_owner": {f"ctx{c}_gen{g}": e for (c, g), e in sorted(output_ready_by_owner.items())},
    "first_admit_edge": first_admit_edge,
    "e2_events": e2_events,
    "uce_issues_by_ctx": dict(uce_issues_by_ctx),
    "uce_returns_by_ctx": dict(uce_returns_by_ctx),
    "uce_stall_spans_by_ctx": dict(uce_stall_spans_by_ctx),
    "retires_by_ctx": dict(retires_by_ctx),
    "cancel_anchors": cancel_anchors,
    "late_echoes": late_echoes,
    "services_meta": {
      "relpath": svc_rel,
      "sha256": svc_sha,
      "same_dut_continuous": svc_obj.get("same_dut_continuous"),
      "port_reset_called": svc_obj.get("port_reset_called"),
      "flags": flags_val,
      "faults": svc_obj.get("faults"),
    },
    "boundary_meta": {"relpath": bnd_rel, "sha256": bnd_sha},
    "mfe_meta": {"relpath": mfe_rel, "sha256": mfe_sha, "compressed": mfe_comp},
    "stall_meta": {"relpath": stall_rel, "sha256": stall_sha, "compressed": stall_comp},
    "edges_meta": {"relpath": edges_rel, "sha256": edges_sha, "compressed": edges_comp},
    "output_files": output_files,
    "raw_file_info": raw_file_info,
  }


# ---------------------------------------------------------------------------
# 4. Edge-Atomic Perfetto Chrome-JSON Emitter (Plan §6.1, §6.2, §6.3, R2-C1)
# ---------------------------------------------------------------------------
def _metadata_events(
  instances: int,
  *,
  include_vme: bool,
  w4_vec_lanes: int = 1,
  w4_scalar_lanes: int = 1,
  rvv_ctx0_lanes: int = 1,
  rvv_ctx1_lanes: int = 1,
) -> list[dict[str, Any]]:
  meta: list[dict[str, Any]] = [
    {"ph": "M", "pid": 10, "tid": 0, "name": "process_name", "args": {"name": "Bookmarks"}},
    {"ph": "M", "pid": 10, "tid": 0, "name": "process_sort_index", "args": {"sort_index": 1}},
    {"ph": "M", "pid": 10, "tid": 0, "name": "thread_name", "args": {"name": "Bookmarks"}},
    {"ph": "M", "pid": 20, "tid": 0, "name": "process_name", "args": {"name": "Task / ctx0,ctx1"}},
    {"ph": "M", "pid": 20, "tid": 0, "name": "process_sort_index", "args": {"sort_index": 2}},
    {
      "ph": "M",
      "pid": 20,
      "tid": 0,
      "name": "thread_name",
      "args": {"name": "Task ctx0 (W1/phase/retire)"},
    },
    {
      "ph": "M",
      "pid": 20,
      "tid": 1,
      "name": "thread_name",
      "args": {"name": "Task ctx1 (W1/phase/retire)"},
    },
    {"ph": "M", "pid": 20, "tid": 2, "name": "thread_name", "args": {"name": "Boundary / Reset"}},
    {"ph": "M", "pid": 30, "tid": 0, "name": "process_name", "args": {"name": "UCE / ctx0,ctx1"}},
    {"ph": "M", "pid": 30, "tid": 0, "name": "process_sort_index", "args": {"sort_index": 3}},
    {"ph": "M", "pid": 30, "tid": 0, "name": "thread_name", "args": {"name": "UCE ctx0 issue/E2"}},
    {"ph": "M", "pid": 30, "tid": 1, "name": "thread_name", "args": {"name": "UCE ctx0 retire"}},
    {"ph": "M", "pid": 30, "tid": 2, "name": "thread_name", "args": {"name": "UCE ctx1 issue/E2"}},
    {"ph": "M", "pid": 30, "tid": 3, "name": "thread_name", "args": {"name": "UCE ctx1 retire"}},
    {"ph": "M", "pid": 30, "tid": 4, "name": "thread_name", "args": {"name": "UCE ctx0 stall (lane0)"}},
    {"ph": "M", "pid": 30, "tid": 5, "name": "thread_name", "args": {"name": "UCE ctx1 stall (lane0)"}},
  ]
  if include_vme:
    for i in range(instances):
      pid = 40 + i
      meta.extend(
        [
          {
            "ph": "M",
            "pid": pid,
            "tid": 0,
            "name": "process_name",
            "args": {"name": f"VME {i} (Physical Instance {i})"},
          },
          {"ph": "M", "pid": pid, "tid": 0, "name": "process_sort_index", "args": {"sort_index": 10 + i}},
          {"ph": "M", "pid": pid, "tid": 0, "name": "thread_name", "args": {"name": f"VME {i} / lease"}},
          {"ph": "M", "pid": pid, "tid": 1, "name": "thread_name", "args": {"name": f"VME {i} / L"}},
          {"ph": "M", "pid": pid, "tid": 2, "name": "thread_name", "args": {"name": f"VME {i} / M"}},
          {"ph": "M", "pid": pid, "tid": 3, "name": "thread_name", "args": {"name": f"VME {i} / D"}},
          {"ph": "M", "pid": pid, "tid": 4, "name": "thread_name", "args": {"name": f"VME {i} / wait"}},
        ]
      )
    meta.extend(
      [
        {"ph": "M", "pid": 50, "tid": 0, "name": "process_name", "args": {"name": "Frame / W4"}},
        {"ph": "M", "pid": 50, "tid": 0, "name": "process_sort_index", "args": {"sort_index": 20}},
      ]
    )
    for k in range(max(1, w4_vec_lanes)):
      meta.append(
        {"ph": "M", "pid": 50, "tid": k, "name": "thread_name", "args": {"name": f"W4 vec lane {k}"}}
      )
    for k in range(max(1, w4_scalar_lanes)):
      meta.append(
        {
          "ph": "M",
          "pid": 50,
          "tid": 100 + k,
          "name": "thread_name",
          "args": {"name": f"W4 scalar lane {k}"},
        }
      )
    meta.extend(
      [
        {"ph": "M", "pid": 60, "tid": 0, "name": "process_name", "args": {"name": "RVV / ctx0,ctx1"}},
        {"ph": "M", "pid": 60, "tid": 0, "name": "process_sort_index", "args": {"sort_index": 21}},
      ]
    )
    for k in range(max(1, rvv_ctx0_lanes)):
      meta.append(
        {"ph": "M", "pid": 60, "tid": k, "name": "thread_name", "args": {"name": f"RVV ctx0 lane {k}"}}
      )
    for k in range(max(1, rvv_ctx1_lanes)):
      meta.append(
        {
          "ph": "M",
          "pid": 60,
          "tid": 100 + k,
          "name": "thread_name",
          "args": {"name": f"RVV ctx1 lane {k}"},
        }
      )
    meta.extend(
      [
        {"ph": "M", "pid": 70, "tid": 0, "name": "process_name", "args": {"name": "MFE / W6"}},
        {"ph": "M", "pid": 70, "tid": 0, "name": "process_sort_index", "args": {"sort_index": 22}},
        {"ph": "M", "pid": 70, "tid": 0, "name": "thread_name", "args": {"name": "MFE ctx0 inbound"}},
        {"ph": "M", "pid": 70, "tid": 1, "name": "thread_name", "args": {"name": "MFE ctx0 outbound"}},
        {"ph": "M", "pid": 70, "tid": 2, "name": "thread_name", "args": {"name": "MFE ctx1 inbound"}},
        {"ph": "M", "pid": 70, "tid": 3, "name": "thread_name", "args": {"name": "MFE ctx1 outbound"}},
        {"ph": "M", "pid": 70, "tid": 4, "name": "thread_name", "args": {"name": "W6 WAIT/terminal"}},
      ]
    )
  return meta


def emit_perfetto_traces(
  facts: Mapping[str, Any],
  bookmarks_for_run: Sequence[Mapping[str, Any]],
  out_dir: Path,
  stem: str,
  *,
  include_vme: bool = True,
  max_events_per_volume: int = DEFAULT_MAX_EVENTS_PER_VOLUME,
) -> list[dict[str, Any]]:
  """Emit full-window Chrome-JSON Perfetto trace(s) with edge-atomic split-volume chunking."""
  instances = int(facts["instances"])
  last_edge = max(1, int(facts["last_edge"]))
  by_edge: dict[int, list[dict[str, Any]]] = defaultdict(list)

  w4_lane_ends: dict[str, list[int]] = {"vec": [], "scalar": []}
  rvv_lane_ends: dict[int, list[int]] = {0: [], 1: []}

  def _add(edge: int, ev: dict[str, Any]) -> None:
    clamped = max(1, min(edge, last_edge))
    by_edge[clamped].append(ev)

  # 1. Bookmarks (pid=10, tid=0, global instant markers searchable by exact name)
  for bm in bookmarks_for_run:
    be = bm.get("edge")
    if isinstance(be, int) and 1 <= be <= last_edge:
      _add(
        be,
        {
          "ph": "i",
          "s": "g",
          "pid": 10,
          "tid": 0,
          "ts": be,
          "name": str(bm["bookmark"]),
          "args": {
            "family": str(bm.get("family", "")),
            "kind": str(bm.get("kind", "positive")),
            "edge": be,
            "summary": str(bm.get("summary", "")),
            "raw_file": str(bm.get("raw_file", "")),
            "raw_line": int(bm.get("raw_line", 0) or 0),
          },
        },
      )

  # 2. Task / W1 DUT events + strictly numeric ph="C" counters (B4: ZERO strings on ph="C"!)
  for w in facts["w1_dut_events"]:
    ow = w["owner"]
    tid = 0 if (ow is None or ow[0] == 0) else 1
    _add(
      int(w["edge"]),
      {
        "ph": "i",
        "s": "t",
        "pid": 20,
        "tid": tid,
        "ts": int(w["edge"]),
        "name": f"W1.{w['event_kind']}",
        "args": {
          "owner": f"ctx{ow[0]}_gen{ow[1]}" if ow else "tile",
          "phase_grant_mask": hex(int(w["phase_grant_mask"])),
          "phase_generation": int(w["phase_generation"]),
          "last_use_locked": int(w["last_use_locked"]),
        },
      },
    )
  for c in facts["w1_counters"]:
    _add(
      int(c["edge"]),
      {
        "ph": "C",
        "pid": 20,
        "ts": int(c["edge"]),
        "name": "W1.pairs",
        "args": {"reserved_pairs": int(c["reserved_pairs"]), "free_pairs": int(c["free_pairs"])},
      },
    )
    _add(
      int(c["edge"]),
      {
        "ph": "C",
        "pid": 20,
        "ts": int(c["edge"]),
        "name": "W1.terminals",
        "args": {
          "reserved_terminals": int(c["reserved_terminals"]),
          "free_terminals": int(c["free_terminals"]),
        },
      },
    )

  # Boundary & cancel/7-phase RESET milestones (pid=20, tid=2; R19 owner & dispatch_ordinal args)
  for b in facts["boundary_events"]:
    b_args: dict[str, Any] = {"msg_index": int(b["msg_index"])}
    if b.get("owner"):
      b_args["owner"] = str(b["owner"])
    if isinstance(b.get("dispatch_ordinal"), int) and int(b["dispatch_ordinal"]) >= 0:
      b_args["dispatch_ordinal"] = int(b["dispatch_ordinal"])
    if b.get("type") == "PHASE_SIGNAL" and isinstance(b.get("fields"), Mapping):
      b_dir = b["fields"].get("direction")
      if b_dir is not None:
        b_args["direction"] = str(b_dir)
    _add(
      int(b["edge"]),
      {
        "ph": "i",
        "s": "t",
        "pid": 20,
        "tid": 2,
        "ts": int(b["edge"]),
        "name": f"BND.{b['type']}",
        "args": b_args,
      },
    )
  ca = facts.get("cancel_anchors")
  if isinstance(ca, Mapping):
    for ak, av in ca.items():
      if isinstance(av, int) and 1 <= av <= last_edge:
        _add(
          av,
          {
            "ph": "i",
            "s": "t",
            "pid": 20,
            "tid": 2,
            "ts": av,
            "name": f"CANCEL.{ak}",
            "args": {"edge": av},
          },
        )
      elif ak == "reset_phases" and isinstance(av, Mapping):
        for pk, pv in av.items():
          if isinstance(pv, int) and 1 <= pv <= last_edge:
            _add(
              pv,
              {
                "ph": "i",
                "s": "t",
                "pid": 20,
                "tid": 2,
                "ts": pv,
                "name": f"RESET.{pk}",
                "args": {"edge": pv},
              },
            )

  # 3. UCE / ctx0,ctx1 (issue/return/E2, retire, and coalesced lane==0 stall spans; R29)
  for ctx in (0, 1):
    iss_tid = 0 if ctx == 0 else 2
    ret_tid = 1 if ctx == 0 else 3
    stl_tid = 4 if ctx == 0 else 5
    for u in facts["uce_issues_by_ctx"].get(ctx, ()):
      _add(
        int(u["edge"]),
        {
          "ph": "i",
          "s": "t",
          "pid": 30,
          "tid": iss_tid,
          "ts": int(u["edge"]),
          "name": "UCE.issue",
          "args": {
            "owner": f"ctx{ctx}_gen{int(u['gen'])}",
            "op_seq": int(u["op_seq"]),
            "pc": str(u["pc_hex"]),
            "word": str(u["word_hex"]),
          },
        },
      )
    for ur in facts.get("uce_returns_by_ctx", {}).get(ctx, ()):
      _add(
        int(ur["edge"]),
        {
          "ph": "i",
          "s": "t",
          "pid": 30,
          "tid": iss_tid,
          "ts": int(ur["edge"]),
          "name": "UCE.return",
          "args": {
            "owner": f"ctx{ctx}_gen{int(ur['gen'])}",
            "op_seq": int(ur["op_seq"]),
            "tag": str(ur.get("parent_tag", "")),
            "return_source": str(ur.get("return_source", "")),
          },
        },
      )
    for us in facts.get("uce_stall_spans_by_ctx", {}).get(ctx, ()):
      s0 = int(us["start"])
      s1 = int(us["end"])
      _add(
        s0,
        {
          "ph": "X",
          "pid": 30,
          "tid": stl_tid,
          "ts": s0,
          "dur": max(1, s1 - s0 + 1),
          "name": "UCE.stall_l0",
          "args": {
            "owner": f"ctx{ctx}_gen{int(us['gen'])}",
            "op_seq": int(us["op_seq"]),
            "pc": str(us["pc_hex"]),
          },
        },
      )
    rets = facts["retires_by_ctx"].get(ctx, ())
    for r in rets:
      r_e = int(r["edge"])
      # Adjacent retirement segment rule: point on exact retirement edge (never substitute retire for issue)
      _add(
        r_e,
        {
          "ph": "i",
          "s": "t",
          "pid": 30,
          "tid": ret_tid,
          "ts": r_e,
          "name": "UCE.retire",
          "args": {
            "owner": f"ctx{ctx}_gen{int(r['gen'])}",
            "op_seq": int(r["op_seq"]),
            "pc": str(r["pc_hex"]),
            "word": str(r["word_hex"]),
          },
        },
      )
  for e2 in facts["e2_events"]:
    iss_tid = 0 if int(e2["ctx_slot"]) == 0 else 2
    e2_ow = e2.get("owner")
    _add(
      int(e2["edge"]),
      {
        "ph": "i",
        "s": "t",
        "pid": 30,
        "tid": iss_tid,
        "ts": int(e2["edge"]),
        "name": "UCE.E2",
        "args": {
          "owner": f"ctx{e2_ow[0]}_gen{e2_ow[1]}" if e2_ow else f"ctx{int(e2['ctx_slot'])}_gen0",
          "tag": str(e2["tag"]),
          "pc": hex(int(e2["pc"])),
          "operation": int(e2["operation"]),
          "instance_mask": hex(int(e2["instance_mask"])),
        },
      },
    )

  # 4. Physical VME i tracks: lease, CU.L, CU.M, CU.D, wait
  if include_vme:
    # Lease spans per physical instance (sorted & trimmed if adjacent on same boundary)
    leases_by_inst: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for g in facts["grants"]:
      gm = int(g["grant_mask"])
      t0 = max(1, int(g["t_open"]))
      t1 = min(last_edge, int(g["t_rel"]))
      if t1 < t0:
        continue
      for i in range(instances):
        if (gm >> i) & 1:
          leases_by_inst[i].append(
            {"start": t0, "end": t1, "owner": g["owner"], "phase_generation": int(g["phase_generation"])}
          )
    for i, ivs in leases_by_inst.items():
      ivs.sort(key=lambda x: (x["start"], x["end"]))
      for j, iv in enumerate(ivs):
        s0, s1 = iv["start"], iv["end"]
        if j + 1 < len(ivs) and s1 >= ivs[j + 1]["start"]:
          s1 = ivs[j + 1]["start"] - 1
        ow = iv["owner"]
        if s1 < s0:
          _add(
            s0,
            {
              "ph": "i",
              "s": "t",
              "pid": 40 + i,
              "tid": 0,
              "ts": s0,
              "name": f"lease ctx{ow[0]}_gen{ow[1]} p{iv['phase_generation']}",
              "args": {"instance": i, "owner": f"ctx{ow[0]}_gen{ow[1]}", "phase": iv["phase_generation"]},
            },
          )
        else:
          _add(
            s0,
            {
              "ph": "X",
              "pid": 40 + i,
              "tid": 0,
              "ts": s0,
              "dur": s1 - s0 + 1,
              "name": f"lease ctx{ow[0]}_gen{ow[1]} p{iv['phase_generation']}",
              "args": {"instance": i, "owner": f"ctx{ow[0]}_gen{ow[1]}", "phase": iv["phase_generation"]},
            },
          )

    # Aggregate CU.L, CU.M, CU.D thread-scoped instant points (EXACT Plan §6.3 contract!)
    tid_for_kind = {"CU.L": 1, "CU.M": 2, "CU.D": 3}
    for rec in facts["agg_lmd"].values():
      name = str(rec["name"])
      inst = int(rec["instance"])
      e = int(rec["edge"])
      args: dict[str, Any] = {
        "instance": inst,
        "scope_key": str(rec["scope_key"]),
        "block": int(rec["block"]),
        "chain": int(rec["chain"]),
        "owner": str(rec["owner"]),
        "phase_generation": int(rec["phase_generation"]),
        "raw_file": str(rec.get("raw_file") or ""),
        "raw_lines": ",".join(str(x) for x in rec.get("raw_lines", ())),
      }
      if name == "CU.L":
        args["operand_group"] = int(rec["operand_group"])
        args["group_generation"] = str(rec["group_generation"])
        args["word_count"] = int(rec["word_count"])
      elif name == "CU.M":
        args["am_bank"] = int(rec["am_bank"])
        args["source_kind"] = str(rec["source_kind"])
        args["effective_work"] = int(rec["effective_work"])
        args["pe_beats"] = int(rec["pe_beats"])
        args["active_mask_hex"] = str(rec["active_mask_hex"])
      else:
        args["am_bank"] = int(rec["am_bank"])
        args["drain_words"] = int(rec["drain_words"])
      _add(
        e,
        {
          "ph": "i",
          "s": "t",
          "pid": 40 + inst,
          "tid": tid_for_kind[name],
          "ts": e,
          "name": name,
          "args": args,
        },
      )

    # Diagnostic zero-mask / cancelled records (NEVER named CU.L/CU.M/CU.D!)
    for dz in facts["diag_zero_events"]:
      inst = int(dz["instance"])
      _add(
        int(dz["edge"]),
        {
          "ph": "i",
          "s": "t",
          "pid": 40 + inst,
          "tid": 4,
          "ts": int(dz["edge"]),
          "name": "CU.diag_zero_or_cancel",
          "args": {"instance": inst, "sdk": str(dz["sdk"]), "raw_line": int(dz["raw_line"])},
        },
      )

    # Stall spans on VME i / wait
    for inst, spans in facts["stall_spans_by_inst"].items():
      for s0, s1, slabel in spans:
        _add(
          s0,
          {
            "ph": "X",
            "pid": 40 + inst,
            "tid": 4,
            "ts": s0,
            "dur": max(1, s1 - s0 + 1),
            "name": f"wait:{slabel}",
            "args": {"instance": inst, "stall_bits": slabel},
          },
        )

    # 5. Frame / W4 (greedy non-overlapping sub-lanes per channel so Perfetto never spills slices!)
    for sp in sorted(facts["w4_spans"], key=lambda x: (int(x["start"]), int(x["end"]))):
      ch = str(sp["channel"])
      s0 = int(sp["start"])
      dur = max(1, int(sp["end"]) - s0 + 1)
      s1_excl = s0 + dur
      ends = w4_lane_ends[ch]
      lane = next((li for li, end_e in enumerate(ends) if end_e <= s0), None)
      if lane is None:
        lane = len(ends)
        ends.append(s1_excl)
      else:
        ends[lane] = s1_excl
      if lane >= 100:
        raise DerivedTraceError("FAIL", f"W4 {ch} sub-lane count exceeded 100 tid partition")
      tid = (0 if ch == "vec" else 100) + lane
      op_lbl = "W" if sp["is_write"] else "R"
      ow = sp["owner"]
      w4_args: dict[str, Any] = {
        "owner": f"ctx{ow[0]}_gen{ow[1]}",
        "addr": str(sp["addr_hex"]),
        "byte_enable": str(sp["byte_enable_hex"]),
        "byte_mask": str(sp["byte_mask_hex"]),
        "producer_kind": str(sp["producer_kind"]),
      }
      for ak in (
        "bank",
        "bank_addr_hex",
        "bank_write_edge",
        "store_visible_edge",
        "bank_read_deliver_edge",
      ):
        if ak in sp and sp[ak] is not None:
          w4_args[ak] = sp[ak]
      _add(
        s0,
        {
          "ph": "X",
          "pid": 50,
          "tid": tid,
          "ts": s0,
          "dur": dur,
          "name": f"W4.{ch}.{op_lbl}",
          "args": w4_args,
        },
      )

    # 6. RVV / ctx0,ctx1 (greedy non-overlapping sub-lanes per context; tid<100 ctx0, tid>=100 ctx1)
    for rv in sorted(facts["rvv_spans"], key=lambda x: (int(x["start"]), int(x["end"]))):
      ctx_i = 0 if int(rv["ctx_slot"]) == 0 else 1
      s0 = int(rv["start"])
      dur = max(1, int(rv["end"]) - s0 + 1)
      s1_excl = s0 + dur
      ends = rvv_lane_ends[ctx_i]
      lane = next((li for li, end_e in enumerate(ends) if end_e <= s0), None)
      if lane is None:
        lane = len(ends)
        ends.append(s1_excl)
      else:
        ends[lane] = s1_excl
      if lane >= 100:
        raise DerivedTraceError("FAIL", f"RVV ctx{ctx_i} sub-lane count exceeded 100 tid partition")
      tid = (0 if ctx_i == 0 else 100) + lane
      _add(
        s0,
        {
          "ph": "X",
          "pid": 60,
          "tid": tid,
          "ts": s0,
          "dur": dur,
          "name": f"RVV.uop{rv['uop_type']}",
          "args": {
            "owner": f"ctx{ctx_i}_gen{int(rv['ctx_generation'])}",
            "op_seq": int(rv["op_seq"]),
            "unit": int(rv["unit"]),
            "abm": str(rv["abm_hex"]),
          },
        },
      )

    # 7. MFE / W6 (attributed by real owner & direction, NEVER physical row 0)
    for m in facts["mfe_events"]:
      ow = m["owner"]
      ek = str(m["event_kind"])
      d = str(m["direction"])
      if ek in ("wait_park", "wait_release", "terminal_alloc", "terminal_store"):
        tid = 4
      else:
        tid = (0 if ow[0] == 0 else 2) + (1 if d == "outbound" else 0)
      _add(
        int(m["edge"]),
        {
          "ph": "i",
          "s": "t",
          "pid": 70,
          "tid": tid,
          "ts": int(m["edge"]),
          "name": f"MFE.{ek}",
          "args": {
            "owner": f"ctx{ow[0]}_gen{ow[1]}",
            "direction": d,
            "txn_id": str(m["txn_id"]),
            "bytes": int(m["byte_length"]),
            "frame_offset": hex(int(m["frame_offset"])),
          },
        },
      )

  # Edge-atomic volume splitting (R2-C1: NEVER split mid-edge; duplicate ph="M" into every part!)
  meta_events = _metadata_events(
    instances,
    include_vme=include_vme,
    w4_vec_lanes=len(w4_lane_ends["vec"]),
    w4_scalar_lanes=len(w4_lane_ends["scalar"]),
    rvv_ctx0_lanes=len(rvv_lane_ends[0]),
    rvv_ctx1_lanes=len(rvv_lane_ends[1]),
  )
  sorted_edges = sorted(by_edge.keys())
  volumes_edges: list[list[int]] = []
  cur_edges: list[int] = []
  cur_count = 0
  for e in sorted_edges:
    n_ev = len(by_edge[e])
    if cur_edges and cur_count + n_ev > max_events_per_volume:
      volumes_edges.append(cur_edges)
      cur_edges = [e]
      cur_count = n_ev
    else:
      cur_edges.append(e)
      cur_count += n_ev
  if cur_edges or not volumes_edges:
    volumes_edges.append(cur_edges)

  out_dir.mkdir(parents=True, exist_ok=True)
  written: list[dict[str, Any]] = []
  single = len(volumes_edges) == 1
  vol_ranges: list[tuple[int, int]] = [
    (edge_list[0] if edge_list else 1, edge_list[-1] if edge_list else last_edge)
    for edge_list in volumes_edges
  ]
  # Cross-volume ph="X" clipping & continuation spans (R29): never let a span bleed past vol_last!
  cont_by_vol: dict[int, list[dict[str, Any]]] = defaultdict(list)
  for idx_v, edge_list in enumerate(volumes_edges):
    fname = f"{stem}.perfetto.json" if single else f"{stem}.part{idx_v:03d}.perfetto.json"
    fpath = out_dir / fname
    vol_first, vol_last = vol_ranges[idx_v]
    evs: list[dict[str, Any]] = list(meta_events)
    if cont_by_vol.get(idx_v):
      evs.extend(cont_by_vol[idx_v])
    for e in edge_list:
      for raw_ev in by_edge[e]:
        if not single and raw_ev.get("ph") == "X":
          orig_ts = int(raw_ev["ts"])
          orig_dur = int(raw_ev["dur"])
          orig_end = orig_ts + orig_dur - 1
          if orig_end > vol_last:
            clipped_dur = max(1, vol_last - orig_ts + 1)
            ev_copy = dict(raw_ev)
            ev_args = dict(raw_ev.get("args") or {})
            ev_args["clipped_end"] = 1
            ev_args["full_ts"] = orig_ts
            ev_args["full_dur"] = orig_dur
            ev_copy["dur"] = clipped_dur
            ev_copy["args"] = ev_args
            evs.append(ev_copy)
            for nxt_v in range(idx_v + 1, len(vol_ranges)):
              nf, nl = vol_ranges[nxt_v]
              if nf > orig_end:
                break
              c_ts = max(orig_ts, nf)
              c_end = min(orig_end, nl)
              if c_end >= c_ts:
                c_ev = dict(raw_ev)
                c_args = dict(raw_ev.get("args") or {})
                c_args["continuation"] = 1
                c_args["full_ts"] = orig_ts
                c_args["full_dur"] = orig_dur
                if c_end < orig_end:
                  c_args["clipped_end"] = 1
                c_ev["ts"] = c_ts
                c_ev["dur"] = c_end - c_ts + 1
                c_ev["args"] = c_args
                cont_by_vol[nxt_v].append(c_ev)
            continue
        evs.append(raw_ev)
    payload = {
      "displayTimeUnit": "ns",
      "otherData": {
        "schema": "cn_cu_v4_perfetto/v1",
        "run_id": str(facts["run_id"]),
        "dut_edge_scale": "1 us = 1 DUT posedge (ts_ns = 1000 * edge)",
        "volume_index": idx_v,
        "volume_count": len(volumes_edges),
        "first_edge": vol_first,
        "last_edge": vol_last,
        "full_dut_window": [1, last_edge],
        "volume_edge_range": [vol_first, vol_last],
      },
      "traceEvents": evs,
    }
    fpath.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    written.append(
      {
        "filename": fname,
        "path": fpath,
        "volume_index": idx_v,
        "first_edge": vol_first,
        "last_edge": vol_last,
        "event_count": len(evs) - len(meta_events),
        "bytes": fpath.stat().st_size,
        "sha256": sha256_file(fpath),
      }
    )
  return written


# ---------------------------------------------------------------------------
# 5. Independent Perfetto SQL Cross-Checker via trace_processor_shell (Plan §6.3)
# ---------------------------------------------------------------------------
def _run_tp_sql_sections(
  tp_bin: Path, trace_path: Path, queries: Sequence[tuple[str, str]]
) -> dict[str, list[dict[str, str]]]:
  """Execute multiple SQL queries in ONE `trace_processor_shell` load (8x speedup)."""
  script_parts: list[str] = []
  for tag, q in queries:
    script_parts.append(f"SELECT '__SEC_{tag}__' AS _sec_marker;\n")
    script_parts.append(q.rstrip().rstrip(";") + ";\n")
  proc = subprocess.run(
    [str(tp_bin), "-q", "/dev/stdin", str(trace_path)],
    input="".join(script_parts),
    text=True,
    capture_output=True,
    check=False,
  )
  if proc.returncode != 0:
    raise DerivedTraceError(
      "FAIL", f"trace_processor_shell failed (rc={proc.returncode}) on {trace_path}: {proc.stderr.strip()}"
    )
  # Split stdout into section blocks separated by the `_sec_marker` header/value pair.
  out: dict[str, list[dict[str, str]]] = {tag: [] for tag, _ in queries}
  cur_tag: str | None = None
  buf: list[str] = []

  def _flush() -> None:
    if cur_tag is None:
      return
    text = "\n".join(ln for ln in buf if ln.strip())
    if text:
      out[cur_tag] = list(csv.DictReader(io.StringIO(text)))

  lines = proc.stdout.splitlines()
  i = 0
  while i < len(lines):
    ln = lines[i].strip()
    if ln == '"_sec_marker"' and i + 1 < len(lines):
      nxt = lines[i + 1].strip().strip('"')
      if nxt.startswith("__SEC_") and nxt.endswith("__"):
        _flush()
        cur_tag = nxt[len("__SEC_") : -2]
        buf = []
        i += 2
        continue
    if cur_tag is not None:
      buf.append(lines[i])
    i += 1
  _flush()
  return out


def run_perfetto_sql_audit(
  trace_paths: Sequence[Path],
  facts: Mapping[str, Any],
  bookmarks_for_run: Sequence[Mapping[str, Any]],
  *,
  trace_processor_bin: Path | None = None,
  require_four_mac: bool = False,
  require_triple_instances: Sequence[int] | None = None,
  require_empty_triple: bool = False,
  include_vme: bool = True,
) -> dict[str, Any]:
  """Run verbatim Plan §6.3 SQL Q1/Q2/Q3 + multiset/track/counter/bounds/bookmark cross-checks."""
  tp_bin = DEFAULT_TRACE_PROCESSOR_BIN if trace_processor_bin is None else trace_processor_bin
  if not tp_bin.is_file():
    raise DerivedTraceError("INCOMPLETE", f"pinned trace_processor_shell not found: {tp_bin}")
  if not trace_paths:
    raise DerivedTraceError("INCOMPLETE", "no Perfetto trace volume paths provided for SQL audit")

  q1_sql = "SELECT name, value FROM stats WHERE value != 0 AND severity IN ('error', 'data_loss');\n"
  q2_sql = (
    "SELECT ts / 1000 AS edge FROM slice WHERE name = 'CU.M' "
    "GROUP BY ts HAVING COUNT(DISTINCT extract_arg(arg_set_id, 'args.instance')) = 4;\n"
  )
  q3_sql = (
    "WITH e AS (\n"
    "  SELECT ts, name, extract_arg(arg_set_id, 'args.scope_key') AS scope,\n"
    "         extract_arg(arg_set_id, 'args.block') AS block_id\n"
    "  FROM slice WHERE name IN ('CU.L', 'CU.M', 'CU.D')\n"
    ")\n"
    "SELECT scope, ts / 1000 AS edge FROM e\n"
    "WHERE (name = 'CU.L' AND block_id = 2) OR (name = 'CU.M' AND block_id = 1)\n"
    "   OR (name = 'CU.D' AND block_id = 0)\n"
    "GROUP BY scope, ts HAVING COUNT(DISTINCT name) = 3;\n"
  )
  lmd_sql = (
    "SELECT s.name AS name, s.ts / 1000 AS edge, t.name AS thread_name,\n"
    "       extract_arg(s.arg_set_id, 'args.instance') AS inst,\n"
    "       extract_arg(s.arg_set_id, 'args.scope_key') AS scope,\n"
    "       extract_arg(s.arg_set_id, 'args.block') AS blk,\n"
    "       extract_arg(s.arg_set_id, 'args.chain') AS ch,\n"
    "       extract_arg(s.arg_set_id, 'args.am_bank') AS bank,\n"
    "       extract_arg(s.arg_set_id, 'args.owner') AS owner,\n"
    "       extract_arg(s.arg_set_id, 'args.effective_work') AS eff\n"
    "FROM slice s\n"
    "LEFT JOIN thread_track tt ON s.track_id = tt.id\n"
    "LEFT JOIN thread t ON tt.utid = t.utid\n"
    "WHERE s.name IN ('CU.L', 'CU.M', 'CU.D');\n"
  )
  all_slices_sql = (
    "SELECT COALESCE(p.name, '') AS proc_name,\n"
    "       COALESCE(t.name, '') AS thread_name,\n"
    "       s.name AS name,\n"
    "       s.ts / 1000 AS edge,\n"
    "       s.dur / 1000 AS dur,\n"
    "       extract_arg(s.arg_set_id, 'args.owner') AS owner,\n"
    "       extract_arg(s.arg_set_id, 'args.op_seq') AS op_seq,\n"
    "       extract_arg(s.arg_set_id, 'args.tag') AS tag,\n"
    "       extract_arg(s.arg_set_id, 'args.direction') AS direction,\n"
    "       extract_arg(s.arg_set_id, 'args.continuation') AS continuation,\n"
    "       extract_arg(s.arg_set_id, 'args.clipped_end') AS clipped_end,\n"
    "       extract_arg(s.arg_set_id, 'args.full_ts') AS full_ts,\n"
    "       extract_arg(s.arg_set_id, 'args.full_dur') AS full_dur\n"
    "FROM slice s\n"
    "LEFT JOIN thread_track tt ON s.track_id = tt.id\n"
    "LEFT JOIN thread t ON tt.utid = t.utid\n"
    "LEFT JOIN process p ON t.upid = p.upid;\n"
  )
  bounds_sql = (
    "SELECT MIN(ts / 1000) AS min_edge, MAX(ts / 1000) AS max_edge, COUNT(*) AS slice_count FROM slice;\n"
  )
  counters_sql = (
    "SELECT ct.name AS cname, c.ts / 1000 AS edge, CAST(c.value AS INTEGER) AS val\n"
    "FROM counter c JOIN counter_track ct ON c.track_id = ct.id;\n"
  )
  lease_sql = (
    "SELECT t.name AS thread_name, s.ts / 1000 AS s_edge, (s.ts + s.dur) / 1000 AS e_edge\n"
    "FROM slice s JOIN thread_track tt ON s.track_id = tt.id JOIN thread t ON tt.utid = t.utid\n"
    "WHERE t.name LIKE 'VME % / lease' ORDER BY t.name, s.ts;\n"
  )
  aux_tracks_sql = (
    "SELECT p.name AS proc_name, t.name AS thread_name, s.name AS slice_name,\n"
    "       extract_arg(s.arg_set_id, 'args.owner') AS owner,\n"
    "       extract_arg(s.arg_set_id, 'args.direction') AS direction,\n"
    "       COUNT(*) AS cnt\n"
    "FROM slice s\n"
    "JOIN thread_track tt ON s.track_id = tt.id\n"
    "JOIN thread t ON tt.utid = t.utid\n"
    "JOIN process p ON t.upid = p.upid\n"
    "WHERE p.name IN ('Frame / W4', 'RVV / ctx0,ctx1', 'MFE / W6')\n"
    "GROUP BY p.name, t.name, s.name, owner, direction;\n"
  )

  def _norm_sql_str(v: Any) -> str:
    if v is None:
      return ""
    s = str(v)
    return "" if s == "[NULL]" else s

  def _norm_sql_int(v: Any, default: int = 0) -> int:
    s = _norm_sql_str(v)
    if not s:
      return default
    try:
      return int(float(s))
    except ValueError:
      return default

  q1_errors: list[dict[str, Any]] = []
  q2_edges: set[int] = set()
  q3_pairs: set[tuple[str, int]] = set()
  sql_lmd_multiset: list[tuple[str, int, int, str, int]] = []
  sql_lmd_rich: Counter[tuple[Any, ...]] = Counter()
  wrong_tracks: list[dict[str, Any]] = []
  wrong_aux_tracks: list[dict[str, Any]] = []
  sql_counters: Counter[tuple[str, int, int]] = Counter()
  sql_bm_seen: set[tuple[str, int]] = set()
  lease_overlaps: list[dict[str, Any]] = []
  sql_uce_multiset: Counter[tuple[str, str, int, int, str, str]] = Counter()
  sql_w4_multiset: Counter[tuple[str, int, int, str]] = Counter()
  sql_rvv_multiset: Counter[tuple[str, int, int, str, int]] = Counter()
  sql_mfe_multiset: Counter[tuple[str, int, str, str]] = Counter()
  sql_bnd_multiset: Counter[tuple[str, int, str]] = Counter()
  sql_w1_multiset: Counter[tuple[str, int, str]] = Counter()
  sql_category_counts: Counter[str] = Counter()
  clipped_origins: set[tuple[str, int, int]] = set()
  continuations: list[tuple[str, int, int, int, int]] = []
  min_edge_all: int | None = None
  max_edge_all: int | None = None
  total_slices = 0

  batch_queries = (
    ("Q1", q1_sql),
    ("Q2", q2_sql),
    ("Q3", q3_sql),
    ("LMD", lmd_sql),
    ("ALL", all_slices_sql),
    ("BOUNDS", bounds_sql),
    ("COUNTERS", counters_sql),
    ("LEASE", lease_sql),
    ("AUX", aux_tracks_sql),
  )
  for tp in trace_paths:
    if not tp.is_file():
      raise DerivedTraceError("INCOMPLETE", f"missing Perfetto trace volume: {tp.name}")
    sec = _run_tp_sql_sections(tp_bin, tp, batch_queries)
    for row in sec["Q1"]:
      q1_errors.append({"volume": tp.name, "name": row.get("name"), "value": row.get("value")})
    for row in sec["Q2"]:
      if row.get("edge"):
        q2_edges.add(int(row["edge"]))
    for row in sec["Q3"]:
      if row.get("scope") and row.get("edge"):
        q3_pairs.add((str(row["scope"]), int(row["edge"])))
    for row in sec["LMD"]:
      name = str(row["name"])
      edge = int(row["edge"])
      inst = int(row["inst"])
      scope = str(row["scope"])
      blk = int(row["blk"])
      ch = _norm_sql_int(row.get("ch"), -1)
      bank = _norm_sql_int(row.get("bank"), -1)
      owner = _norm_sql_str(row.get("owner"))
      eff = _norm_sql_int(row.get("eff"), -1)
      tname = _norm_sql_str(row.get("thread_name"))
      want_track = f"VME {inst} / {name.split('.')[1]}"
      if tname != want_track:
        if len(wrong_tracks) < 8:
          wrong_tracks.append({"name": name, "edge": edge, "inst": inst, "got": tname, "want": want_track})
      sql_lmd_multiset.append((name, edge, inst, scope, blk))
      if name == "CU.M":
        sql_lmd_rich[(name, edge, inst, scope, blk, ch, bank, owner, eff)] += 1
      elif name == "CU.D":
        sql_lmd_rich[(name, edge, inst, scope, blk, ch, bank, owner, -1)] += 1
      else:
        sql_lmd_rich[(name, edge, inst, scope, blk, ch, -1, owner, -1)] += 1
    for row in sec["ALL"]:
      pname = _norm_sql_str(row.get("proc_name"))
      tname = _norm_sql_str(row.get("thread_name"))
      sname = _norm_sql_str(row.get("name"))
      edge = _norm_sql_int(row.get("edge"), 0)
      dur = _norm_sql_int(row.get("dur"), 0)
      owner = _norm_sql_str(row.get("owner"))
      op_seq_s = _norm_sql_str(row.get("op_seq"))
      tag_s = _norm_sql_str(row.get("tag"))
      direction = _norm_sql_str(row.get("direction"))
      is_cont = _norm_sql_int(row.get("continuation"), 0) == 1
      is_clip = _norm_sql_int(row.get("clipped_end"), 0) == 1
      f_ts = _norm_sql_int(row.get("full_ts"), edge)
      f_dur = _norm_sql_int(row.get("full_dur"), dur)
      if sname and edge:
        sql_bm_seen.add((sname, edge))
      if is_clip:
        clipped_origins.add((sname, f_ts, f_dur))
      if is_cont:
        continuations.append((sname, edge, dur, f_ts, f_dur))
        sql_category_counts["continuations"] += 1
        continue
      if sname in ("CU.L", "CU.M", "CU.D"):
        sql_category_counts["VME_LMD"] += 1
      elif sname.startswith("UCE."):
        sql_category_counts["UCE"] += 1
        id_tok = tag_s if sname == "UCE.E2" else op_seq_s
        sql_uce_multiset[(tname, sname, f_ts, f_dur, owner, id_tok)] += 1
      elif sname.startswith("W4."):
        sql_category_counts["W4"] += 1
        sql_w4_multiset[(sname, f_ts, f_dur, owner)] += 1
      elif sname.startswith("RVV."):
        sql_category_counts["RVV"] += 1
        sql_rvv_multiset[(sname, f_ts, f_dur, owner, _norm_sql_int(op_seq_s, 0))] += 1
      elif sname.startswith("MFE."):
        sql_category_counts["MFE"] += 1
        sql_mfe_multiset[(sname, edge, owner, direction)] += 1
      elif sname.startswith("BND."):
        sql_category_counts["BND"] += 1
        sql_bnd_multiset[(sname, edge, owner)] += 1
      elif sname.startswith("W1."):
        sql_category_counts["W1"] += 1
        sql_w1_multiset[(sname, edge, owner)] += 1
      elif sname.startswith(("CANCEL.", "RESET.")):
        sql_category_counts["CANCEL_RESET"] += 1
      elif sname.startswith(("lease ", "wait:", "CU.diag_")):
        sql_category_counts["VME_lease_wait"] += 1
      elif pname == "" and tname == "":
        sql_category_counts["Bookmarks"] += 1
      else:
        sql_category_counts["other"] += 1
    for row in sec["BOUNDS"]:
      cnt = int(row["slice_count"]) if row.get("slice_count") else 0
      total_slices += cnt
      if cnt > 0 and row.get("min_edge") not in (None, "", "[NULL]"):
        mn = int(row["min_edge"])
        mx = int(row["max_edge"])
        min_edge_all = mn if min_edge_all is None else min(min_edge_all, mn)
        max_edge_all = mx if max_edge_all is None else max(max_edge_all, mx)
    for row in sec["COUNTERS"]:
      if row.get("cname") and row.get("edge"):
        sql_counters[(str(row["cname"]), int(row["edge"]), int(row["val"]))] += 1
    prev_lease: dict[str, int] = {}
    for row in sec["LEASE"]:
      tn = str(row["thread_name"])
      se = int(row["s_edge"])
      ee = int(row["e_edge"])
      if tn in prev_lease and se < prev_lease[tn]:
        lease_overlaps.append({"track": tn, "prev_end": prev_lease[tn], "cur_start": se})
      prev_lease[tn] = max(prev_lease.get(tn, 0), ee)
    for row in sec["AUX"]:
      pname = _norm_sql_str(row.get("proc_name"))
      tname = _norm_sql_str(row.get("thread_name"))
      sname = _norm_sql_str(row.get("slice_name"))
      owner = _norm_sql_str(row.get("owner"))
      direction = _norm_sql_str(row.get("direction"))
      bad = False
      if not tname:
        bad = True
      elif pname == "Frame / W4":
        if sname.startswith("W4.vec.") and not tname.startswith("W4 vec lane "):
          bad = True
        elif sname.startswith("W4.scalar.") and not tname.startswith("W4 scalar lane "):
          bad = True
      elif pname == "RVV / ctx0,ctx1":
        if owner.startswith("ctx0_") and not tname.startswith("RVV ctx0 lane "):
          bad = True
        elif owner.startswith("ctx1_") and not tname.startswith("RVV ctx1 lane "):
          bad = True
        elif not owner:
          bad = True
      elif pname == "MFE / W6":
        if sname in ("MFE.wait_park", "MFE.wait_release", "MFE.terminal_alloc", "MFE.terminal_store"):
          if tname != "W6 WAIT/terminal":
            bad = True
        else:
          ctx_tag = "ctx0" if owner.startswith("ctx0_") else "ctx1"
          want_mfe = f"MFE {ctx_tag} {'outbound' if direction == 'outbound' else 'inbound'}"
          if tname != want_mfe:
            bad = True
      if bad and len(wrong_aux_tracks) < 8:
        wrong_aux_tracks.append(
          {"proc": pname, "thread": tname, "slice": sname, "owner": owner, "dir": direction}
        )

  sql_lmd_multiset.sort()
  errors: list[str] = []

  # Check 1: Q1 stats empty
  if q1_errors:
    errors.append(f"SQL Q1 stats error/data_loss non-empty: {q1_errors[:5]}")

  # Check 2: Q2 exact set equality vs raw_four_mac_edges
  raw_q2 = {int(e) for e in facts["raw_four_mac_edges"]} if include_vme else set()
  if q2_edges != raw_q2:
    errors.append(
      f"SQL Q2 FOUR_MAC mismatch: sql={len(q2_edges)} vs raw={len(raw_q2)} "
      f"(sql_only={sorted(q2_edges - raw_q2)[:5]}, raw_only={sorted(raw_q2 - q2_edges)[:5]})"
    )
  if require_four_mac and not q2_edges:
    errors.append("SQL Q2 FOUR_MAC expected non-empty on designated positive, got empty")

  # Check 3: Q3 exact set equality vs raw_triple_lmd
  raw_q3 = {(str(sc), int(e)) for sc, e in facts["raw_triple_lmd"]} if include_vme else set()
  if q3_pairs != raw_q3:
    errors.append(f"SQL Q3 triple LMD mismatch: sql={len(q3_pairs)} vs raw={len(raw_q3)}")
  if require_empty_triple and q3_pairs:
    errors.append(f"SQL Q3 triple LMD expected empty on negative ablation, got {len(q3_pairs)}")
  q3_insts_seen: set[int] = set()
  for sc, _e in q3_pairs:
    m = re.search(r"\|inst=(\d+)$", sc)
    if m:
      q3_insts_seen.add(int(m.group(1)))
  if require_triple_instances is not None:
    missing_insts = sorted(set(require_triple_instances) - q3_insts_seen)
    if missing_insts:
      errors.append(
        f"SQL Q3 triple LMD missing required physical instances "
        f"{missing_insts} (saw {sorted(q3_insts_seen)})"
      )

  # Check 4: Exact CU.L / CU.M / CU.D multiset, rich semantic args (chain/bank/owner/eff) & track binding
  raw_multiset = list(facts["raw_lmd_multiset"]) if include_vme else []
  if sql_lmd_multiset != raw_multiset:
    errors.append(f"CU.L/M/D multiset mismatch: sql={len(sql_lmd_multiset)} vs raw={len(raw_multiset)}")
  exp_lmd_rich: Counter[tuple[Any, ...]] = Counter()
  if include_vme:
    for rec in facts["agg_lmd"].values():
      rn = str(rec["name"])
      re_i = int(rec["edge"])
      ri = int(rec["instance"])
      rs = str(rec["scope_key"])
      rb = int(rec["block"])
      rc = int(rec["chain"])
      ro = str(rec["owner"])
      if rn == "CU.M":
        exp_lmd_rich[(rn, re_i, ri, rs, rb, rc, int(rec["am_bank"]), ro, int(rec["effective_work"]))] += 1
      elif rn == "CU.D":
        exp_lmd_rich[(rn, re_i, ri, rs, rb, rc, int(rec["am_bank"]), ro, -1)] += 1
      else:
        exp_lmd_rich[(rn, re_i, ri, rs, rb, rc, -1, ro, -1)] += 1
  if sql_lmd_rich != exp_lmd_rich:
    errors.append(
      f"R22 CU.L/M/D semantic arg multiset mismatch (chain/bank/owner/eff): "
      f"sql={sum(sql_lmd_rich.values())} vs raw={sum(exp_lmd_rich.values())}"
    )
  if wrong_tracks:
    errors.append(f"CU.L/M/D track binding errors: {wrong_tracks[:5]}")

  # Check 5: W1 numeric counter multiset
  raw_counters: Counter[tuple[str, int, int]] = Counter()
  for c in facts["w1_counters"]:
    e = int(c["edge"])
    raw_counters[("W1.pairs reserved_pairs", e, int(c["reserved_pairs"]))] += 1
    raw_counters[("W1.pairs free_pairs", e, int(c["free_pairs"]))] += 1
    raw_counters[("W1.terminals reserved_terminals", e, int(c["reserved_terminals"]))] += 1
    raw_counters[("W1.terminals free_terminals", e, int(c["free_terminals"]))] += 1
  if sql_counters != raw_counters:
    errors.append(
      f"W1 counter multiset mismatch: sql={sum(sql_counters.values())} vs raw={sum(raw_counters.values())}"
    )

  # Check 6: Timestamp bounds [1..last_edge]
  last_edge = max(1, int(facts["last_edge"]))
  if min_edge_all is not None and (
    min_edge_all < 1 or (max_edge_all is not None and max_edge_all > last_edge)
  ):
    errors.append(f"timestamp drift outside [1..{last_edge}]: [{min_edge_all}..{max_edge_all}]")

  # Check 7: Bookmark presence in Perfetto slice table
  missing_bms: list[tuple[str, int]] = []
  for bm in bookmarks_for_run:
    be = bm.get("edge")
    if isinstance(be, int) and 1 <= be <= last_edge:
      bk = (str(bm["bookmark"]), be)
      if bk not in sql_bm_seen:
        missing_bms.append(bk)
  if missing_bms:
    errors.append(f"missing bookmark slices in Perfetto: {missing_bms[:5]}")

  # Check 8: Lease track overlap
  if lease_overlaps:
    errors.append(f"invalid overlapping lease slices: {lease_overlaps[:5]}")

  # Check 9: W4 / RVV / MFE non-empty & owner/channel-exact thread track binding
  if wrong_aux_tracks:
    errors.append(f"W4/RVV/MFE thread track binding errors: {wrong_aux_tracks[:5]}")

  # Check 10 (R22): Full non-LMD slice category multisets (UCE, W4, RVV, MFE, BND, W1) + continuations
  def _clamp(e_val: int) -> int:
    return max(1, min(e_val, last_edge))

  exp_uce: Counter[tuple[str, str, int, int, str, str]] = Counter()
  for ctx in (0, 1):
    itn = f"UCE ctx{ctx} issue/E2"
    rtn = f"UCE ctx{ctx} retire"
    stn = f"UCE ctx{ctx} stall (lane0)"
    for u in facts["uce_issues_by_ctx"].get(ctx, ()):
      exp_uce[
        (itn, "UCE.issue", _clamp(int(u["edge"])), 0, f"ctx{ctx}_gen{int(u['gen'])}", str(int(u["op_seq"])))
      ] += 1
    for ur in facts.get("uce_returns_by_ctx", {}).get(ctx, ()):
      exp_uce[
        (
          itn,
          "UCE.return",
          _clamp(int(ur["edge"])),
          0,
          f"ctx{ctx}_gen{int(ur['gen'])}",
          str(int(ur["op_seq"])),
        )
      ] += 1
    for us in facts.get("uce_stall_spans_by_ctx", {}).get(ctx, ()):
      s0 = int(us["start"])
      exp_uce[
        (
          stn,
          "UCE.stall_l0",
          _clamp(s0),
          max(1, int(us["end"]) - s0 + 1),
          f"ctx{ctx}_gen{int(us['gen'])}",
          str(int(us["op_seq"])),
        )
      ] += 1
    for r in facts["retires_by_ctx"].get(ctx, ()):
      exp_uce[
        (
          rtn,
          "UCE.retire",
          _clamp(int(r["edge"])),
          0,
          f"ctx{ctx}_gen{int(r['gen'])}",
          str(int(r["op_seq"])),
        )
      ] += 1
  for e2 in facts["e2_events"]:
    c_i = int(e2["ctx_slot"])
    e2_ow = e2.get("owner")
    ow_s = f"ctx{e2_ow[0]}_gen{e2_ow[1]}" if e2_ow else f"ctx{c_i}_gen0"
    exp_uce[(f"UCE ctx{c_i} issue/E2", "UCE.E2", _clamp(int(e2["edge"])), 0, ow_s, str(e2["tag"]))] += 1
  if sql_uce_multiset != exp_uce:
    errors.append(
      f"R22 UCE slice multiset mismatch: "
      f"sql={sum(sql_uce_multiset.values())} vs raw={sum(exp_uce.values())}"
    )

  exp_w4: Counter[tuple[str, int, int, str]] = Counter()
  exp_rvv: Counter[tuple[str, int, int, str, int]] = Counter()
  exp_mfe: Counter[tuple[str, int, str, str]] = Counter()
  if include_vme:
    for sp in facts["w4_spans"]:
      s0 = int(sp["start"])
      op_lbl = "W" if sp["is_write"] else "R"
      ow = sp["owner"]
      exp_w4[
        (
          f"W4.{sp['channel']}.{op_lbl}",
          _clamp(s0),
          max(1, int(sp["end"]) - s0 + 1),
          f"ctx{ow[0]}_gen{ow[1]}",
        )
      ] += 1
    for rv in facts["rvv_spans"]:
      s0 = int(rv["start"])
      ctx_i = 0 if int(rv["ctx_slot"]) == 0 else 1
      exp_rvv[
        (
          f"RVV.uop{rv['uop_type']}",
          _clamp(s0),
          max(1, int(rv["end"]) - s0 + 1),
          f"ctx{ctx_i}_gen{int(rv['ctx_generation'])}",
          int(rv["op_seq"]),
        )
      ] += 1
    for m in facts["mfe_events"]:
      ow = m["owner"]
      exp_mfe[
        (f"MFE.{m['event_kind']}", _clamp(int(m["edge"])), f"ctx{ow[0]}_gen{ow[1]}", str(m["direction"]))
      ] += 1
  if sql_w4_multiset != exp_w4:
    errors.append(
      f"R22 W4 slice multiset mismatch: sql={sum(sql_w4_multiset.values())} vs raw={sum(exp_w4.values())}"
    )
  if sql_rvv_multiset != exp_rvv:
    errors.append(
      f"R22 RVV slice multiset mismatch: "
      f"sql={sum(sql_rvv_multiset.values())} vs raw={sum(exp_rvv.values())}"
    )
  if sql_mfe_multiset != exp_mfe:
    errors.append(
      f"R22 MFE slice multiset mismatch: "
      f"sql={sum(sql_mfe_multiset.values())} vs raw={sum(exp_mfe.values())}"
    )

  exp_bnd: Counter[tuple[str, int, str]] = Counter()
  for b in facts["boundary_events"]:
    exp_bnd[(f"BND.{b['type']}", _clamp(int(b["edge"])), str(b.get("owner") or ""))] += 1
  if sql_bnd_multiset != exp_bnd:
    errors.append(
      f"R22 BND slice multiset mismatch: "
      f"sql={sum(sql_bnd_multiset.values())} vs raw={sum(exp_bnd.values())}"
    )

  exp_w1: Counter[tuple[str, int, str]] = Counter()
  for w in facts["w1_dut_events"]:
    ow = w["owner"]
    exp_w1[
      (f"W1.{w['event_kind']}", _clamp(int(w["edge"])), f"ctx{ow[0]}_gen{ow[1]}" if ow else "tile")
    ] += 1
  if sql_w1_multiset != exp_w1:
    errors.append(
      f"R22 W1 slice multiset mismatch: sql={sum(sql_w1_multiset.values())} vs raw={sum(exp_w1.values())}"
    )

  for c_name, c_edge, c_dur, c_fts, c_fdur in continuations:
    if c_dur < 1 or c_fts >= c_edge or (c_name, c_fts, c_fdur) not in clipped_origins:
      errors.append(
        f"R29 orphan continuation slice ({c_name}@{c_edge}, full={c_fts}+{c_fdur}) without clipped origin"
      )
      break

  if sql_category_counts.get("other", 0) > 0:
    errors.append(f"R22 unexpected unclassified slices in Perfetto: {sql_category_counts['other']}")

  # Exact Bookmarks & VME_lease_wait count checks (zero unaccounted slices in total_slices!)
  exp_bm_count = len(
    [b for b in bookmarks_for_run if isinstance(b.get("edge"), int) and 1 <= b["edge"] <= last_edge]
  )
  if sql_category_counts.get("Bookmarks", 0) != exp_bm_count:
    errors.append(
      f"R22 Bookmark slice count mismatch: "
      f"sql={sql_category_counts.get('Bookmarks', 0)} vs expected={exp_bm_count}"
    )
  exp_lease_wait = 0
  if include_vme:
    for g in facts["grants"]:
      gm = int(g["grant_mask"])
      t0 = max(1, int(g["t_open"]))
      t1 = min(last_edge, int(g["t_rel"]))
      if t1 >= t0:
        for i_inst in range(int(facts["instances"])):
          if (gm >> i_inst) & 1:
            exp_lease_wait += 1
    exp_lease_wait += len(facts["diag_zero_events"])
    for spans in facts["stall_spans_by_inst"].values():
      exp_lease_wait += len(spans)
  if sql_category_counts.get("VME_lease_wait", 0) != exp_lease_wait:
    errors.append(
      f"R22 VME_lease_wait slice count mismatch: "
      f"sql={sql_category_counts.get('VME_lease_wait', 0)} vs expected={exp_lease_wait}"
    )
  if total_slices != sum(sql_category_counts.values()):
    errors.append(
      f"R22 total_slices mismatch: sql={total_slices} vs category_sum={sum(sql_category_counts.values())}"
    )

  verdict = "PASS" if not errors else "FAIL"
  return {
    "schema": "cn_cu_v4_sql_audit/v1",
    "verdict": verdict,
    "volumes": [tp.name for tp in trace_paths],
    "q1_stats_errors": q1_errors,
    "q2_four_mac_edges_count": len(q2_edges),
    "q2_four_mac_sample_edges": sorted(q2_edges)[:8],
    "q3_triple_lmd_count": len(q3_pairs),
    "q3_triple_lmd_instances": sorted(q3_insts_seen),
    "q3_triple_lmd_samples": [{"scope": sc, "edge": e} for sc, e in sorted(q3_pairs)[:8]],
    "lmd_multiset_count": len(sql_lmd_multiset),
    "wrong_track_count": len(wrong_tracks),
    "w1_counter_samples": sum(sql_counters.values()),
    "total_slices": total_slices,
    "category_counts": dict(sorted(sql_category_counts.items())),
    "slice_edge_bounds": [min_edge_all, max_edge_all],
    "last_edge": last_edge,
    "bookmarks_checked": len([b for b in bookmarks_for_run if isinstance(b.get("edge"), int)]),
    "lease_overlap_count": len(lease_overlaps),
    "errors": errors,
  }


# ---------------------------------------------------------------------------
# 6. Human-Readable Text Timeline (`*.trace.txt`)
# ---------------------------------------------------------------------------
def write_trace_txt(
  out_path: Path,
  *,
  run_label: str,
  profile: CaptureProfile,
  disasm_info: Mapping[str, Any],
  facts: Mapping[str, Any],
  sql_audit: Mapping[str, Any],
  bookmarks_for_run: Sequence[Mapping[str, Any]],
) -> str:
  lines: list[str] = [
    f"# Coral Nexus V4-27 Text Timeline: {run_label}",
    f"capture_profile: {profile.kind}",
    f"run_id: {profile.run_id}",
    f"instances: {profile.instances}",
    f"dut_window_edges: [1 .. {profile.last_edge}]",
    f"v4_probes: {'present' if profile.has_v4_probes else 'N/A (legacy_vme cs1_c2)'}",
    f"first_error: {facts['services_meta'].get('faults') or 'NONE'}",
    f"sql_audit_verdict: {sql_audit['verdict']}",
    "",
    "## 1. Executed vs Undeclared/Unexecuted Slots",
    f"executed_slots_by_owner: {json.dumps(disasm_info['executed_slots_by_owner'], sort_keys=True)}",
  ]
  for sl, sm in sorted(disasm_info["slots"].items()):
    lines.append(f"  slot {sl}: {sm['status']} | elf_sha256={sm.get('elf_sha256', 'N/A')}")
  lines.extend(
    [
      "",
      "## 2. Measured Concurrency & Key Hardware Edges",
      (
        f"  FOUR_MAC edges (Q2): {sql_audit['q2_four_mac_edges_count']} "
        f"(samples={sql_audit['q2_four_mac_sample_edges']})"
      ),
      (
        f"  Triple L/M/D edges (Q3): {sql_audit['q3_triple_lmd_count']} "
        f"across instances={sql_audit['q3_triple_lmd_instances']}"
      ),
      f"  Total CU.L/M/D aggregate beats: {sql_audit['lmd_multiset_count']}",
      (
        f"  Concurrent active VME distribution (effective CU.M per edge): "
        f"{json.dumps(facts.get('concurrent_active_vme_dist', {}), sort_keys=True)}"
      ),
      f"  First admission boundary edge: {facts['first_admit_edge']}",
      f"  OUTPUT_READY edges by owner: {json.dumps(facts['output_ready_by_owner'], sort_keys=True)}",
      (
        "  Window summary (warm/measured/steady): "
        f"{json.dumps(facts.get('window_summary', {}), sort_keys=True)}"
      ),
      f"  MATRIX_LAST_USE commits: {len(facts['last_use_milestones'])}",
    ]
  )
  for lu in facts["last_use_milestones"]:
    lines.append(
      f"    edge={lu['edge']} owner={lu['owner']} "
      f"reserved_pairs={lu['reserved_pairs']} free_pairs={lu['free_pairs']}"
    )
  lines.extend(["", "## 2.1 Per-TaskKey Lifecycle (Enqueue -> Commit -> ACK -> OUTPUT_READY -> Retire)"])
  if facts.get("task_lifecycle"):
    for lc in facts["task_lifecycle"]:
      lines.append(
        f"  owner={lc['owner']} task_key={lc.get('task_key')} "
        f"enqueue={lc.get('enqueue_edge')} commit={lc.get('task_commit_edge')} "
        f"commit_final={lc.get('task_commit_final_edge')} remote_ack={lc.get('remote_ack_edge')} "
        f"output_ready={lc.get('output_ready_edge')} retire={lc.get('retire_edge')}"
      )
  else:
    lines.append("  (none)")
  lines.extend(["", "## 3. Phase Grants"])
  for g in facts["grants"]:
    ow = g["owner"]
    lines.append(
      f"  owner=ctx{ow[0]}_gen{ow[1]} phase_gen={g['phase_generation']} "
      f"mask={hex(g['grant_mask'])} edges=[{g['t_open']}..{g['t_rel']}]"
    )
  lines.extend(["", "## 4. Stall / Bubble Histogram by Physical Instance (Records vs Distinct Edges)"])
  if facts.get("stall_stats_by_inst"):
    for inst_s, st in sorted(facts["stall_stats_by_inst"].items()):
      lines.append(
        f"  VME {inst_s}: records={st['records']} stall_union_edges={st['stall_union_edges']} "
        f"distinct_edges_by_bit={json.dumps(st['distinct_edges_by_bit'], sort_keys=True)} "
        f"raw_records_by_bit={json.dumps(st['raw_records_by_bit'], sort_keys=True)}"
      )
  elif facts["stall_hist_by_inst"]:
    for inst_s, hist in sorted(facts["stall_hist_by_inst"].items()):
      lines.append(f"  VME {inst_s}: {json.dumps(hist, sort_keys=True)}")
  else:
    lines.append("  (none)")
  lines.extend(["", "## 5. Group-Clock Milestones (Separate Clock Domain; Never Converted to DUT Edges)"])
  if facts["group_cycle_milestones"]:
    for gm in facts["group_cycle_milestones"][:24]:
      lines.append(
        f"  host_cycle={gm['host_cycle']} kind={gm['event_kind']} owner={gm['owner']} "
        f"pairs=({gm['reserved_pairs']}/{gm['free_pairs']}) line={gm['raw_file']}:{gm['raw_line']}"
      )
  else:
    lines.append("  (none)")
  lines.extend(["", "## 6. Inputs, Outputs & Twin-Ledger Flags"])
  if facts.get("inputs_sha256"):
    lines.append(f"  inputs_sha256: {json.dumps(facts['inputs_sha256'], sort_keys=True)}")
  for of in facts["output_files"]:
    lines.append(f"  output {of['name']}: bytes={of['bytes']} sha256={of['sha256']} ({of['relpath']})")
  lines.append(f"  flags: {json.dumps(facts['services_meta'].get('flags'), sort_keys=True)}")
  lines.extend(["", "## 7. Bookmarks & Raw File:Line Pointers"])
  for bm in bookmarks_for_run:
    lines.append(
      f"  [{bm['kind']}] {bm['bookmark']} edge={bm.get('edge')} track={bm.get('track')} "
      f"raw={bm.get('raw_file')}:{bm.get('raw_line')}[{bm.get('line_index', 0)}] ({bm.get('summary')})"
    )
  lines.extend(["", "## 8. Raw Evidence Index"])
  for rel, info in sorted(facts["raw_file_info"].items()):
    lines.append(f"  {rel} | bytes={info['bytes']} | sha256={info['sha256']}")

  out_path.parent.mkdir(parents=True, exist_ok=True)
  out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
  return sha256_file(out_path)


# ---------------------------------------------------------------------------
# 7. Standalone Streaming Ex5 512-Element Table & First-Diff Counterexamples (B5 + B6)
# ---------------------------------------------------------------------------
def _bf16_rtz_from_fp32_bits(fp32_u32: int) -> int:
  """Deliberately wrong rounding (RTZ truncation instead of RNE) for Ex5 counterexample."""
  return (fp32_u32 >> 16) & 0xFFFF


def build_ex5_512_table(
  capture_dir: Path,
  profile: CaptureProfile,
  disasm_info: Mapping[str, Any],
  inputs_by_ctx: Mapping[int, Mapping[str, bytes]],
  *,
  rel_prefix: str,
  stage2_preload: bool = False,
  require_pe_ab: bool = False,
) -> dict[str, Any]:
  """Standalone Ex5 512-element trace table (NEVER mutates `verify_ex5_matmul_add_matmul`).

  Traces ALL 512 `(m, k)` elements for every active context (`ctx0`, `ctx1` on dual/slot_swap)
  from `C, D -> RVV Add (rvv_falu_uop) -> T -> scalar lhu/sh -> TK -> Stage-2 C2/C3 -> Y`
  with exact 1-based `raw_file:raw_line` + `raw_sha256` and hardware-vs-oracle match.
  """
  passive = capture_dir / "passive"
  probe_dir = passive / "probe"
  owners, owners_lo16, slot_by_owner = _extract_owners_and_slots(capture_dir, profile, disasm_info)

  w4_p, w4_comp = resolve_stream_path(probe_dir, "w4_payload.jsonl")
  w1_p, _w1_comp = resolve_stream_path(probe_dir, "w1_budget.jsonl")
  rvv_p, rvv_comp = resolve_stream_path(probe_dir, "rvv_falu_uop.jsonl")
  edges_p, edges_comp = resolve_stream_path(passive, "edges.jsonl")
  if w4_p is None or w1_p is None or rvv_p is None or edges_p is None:
    raise DerivedTraceError("INCOMPLETE", f"Ex5 capture missing required raw streams: {capture_dir}")

  w4_rel = f"{rel_prefix}/{w4_p.relative_to(capture_dir).as_posix()}"
  w4_sha = sha256_file(w4_p)
  rvv_rel = f"{rel_prefix}/{rvv_p.relative_to(capture_dir).as_posix()}"
  rvv_sha = sha256_file(rvv_p)
  edges_rel = f"{rel_prefix}/{edges_p.relative_to(capture_dir).as_posix()}"
  edges_sha = sha256_file(edges_p)

  # 1. Phase boundaries from w1_budget.jsonl
  rel0_edge: dict[tuple[int, int], int] = {}
  open1_edge: dict[tuple[int, int], int] = {}
  ph_opens: dict[tuple[int, int], list[int]] = defaultdict(list)
  ph_rels: dict[tuple[int, int], list[int]] = defaultdict(list)
  for ln, raw in iter_jsonl_lines(w1_p):
    if ln == 1:
      continue
    obj = json.loads(raw)
    if obj.get("event") == "end" or obj.get("trailer") is True or obj.get("edge") is None:
      continue
    ow = _resolve_owner_pair(_owner_pair_from_obj(obj.get("owner")), owners, owners_lo16)
    if ow is None:
      continue
    ek = str(obj.get("event_kind", ""))
    if ek == "tile_phase_open":
      ph_opens[ow].append(int(obj["edge"]))
    elif ek == "tile_phase_release":
      ph_rels[ow].append(int(obj["edge"]))
  for ow in owners:
    if len(ph_rels[ow]) < 1 or len(ph_opens[ow]) < 2:
      raise DerivedTraceError("FAIL", f"Ex5 owner {ow}: incomplete 2-phase boundaries")
    rel0_edge[ow] = ph_rels[ow][0]
    open1_edge[ow] = ph_opens[ow][1]

  # 2. Classify Frame offsets per slot from setup_policy bindings/actions & frame_envelope
  slot_offs: dict[str, dict[str, Any]] = {}
  for sl, pol in profile.policies_by_slot.items():
    offs: dict[str, Any] = {}
    bindings = pol.get("bindings", ())
    bname_by_idx = {i: str(b.get("name", "")) for i, b in enumerate(bindings) if isinstance(b, Mapping)}
    for act in pol.get("actions", ()):
      if isinstance(act, Mapping) and act.get("kind") == "move":
        bname = bname_by_idx.get(int(act.get("binding", -1)), "")
        if bname in ("A", "B", "D", "W", "Y") and bname not in offs:
          offs[bname] = int(act["frame_offset"])
    scratch_1024: list[int] = []
    fe = pol.get("_frame_envelope")
    if isinstance(fe, Mapping):
      for reg in fe.get("regions", ()):
        if (
          isinstance(reg, Mapping)
          and int(reg.get("size_bytes", 0)) == 1024
          and str(reg.get("kind", "")) == "scratch"
        ):
          ro = int(reg["offset"])
          if ro not in scratch_1024:
            scratch_1024.append(ro)
    offs["_scratch"] = scratch_1024
    slot_offs[sl] = offs

  # Pass 1 on w4_payload to classify C, T, TK scratch offsets by phase-separated roles
  c_cands: dict[str, set[int]] = defaultdict(set)
  t_vw: dict[str, set[int]] = defaultdict(set)
  t_sr: dict[str, set[int]] = defaultdict(set)
  tk_sw: dict[str, set[int]] = defaultdict(set)
  for ln, raw in iter_jsonl_lines(w4_p):
    if ln == 1:
      continue
    obj = json.loads(raw)
    if obj.get("event") == "end" or obj.get("trailer") is True or "path_kind" not in obj:
      continue
    pk = str(obj.get("path_kind", ""))
    if pk not in ("vec_req", "scalar_req"):
      continue
    ow = _resolve_owner_pair(_owner_pair_from_obj(obj.get("owner")), owners, owners_lo16)
    if ow is None:
      continue
    addr = int(obj["addr"])
    if addr < _FRAME_CPU_BASE:
      continue
    foff = addr - _FRAME_CPU_BASE
    sl = slot_by_owner[ow]
    s1024: list[int] = slot_offs[sl]["_scratch"]  # type: ignore[assignment]
    reg_o = next((o for o in s1024 if o <= foff < o + 1024), None)
    if reg_o is None:
      continue
    e = int(obj["edge"])
    be = parse_hex_or_int(obj.get("byte_enable"), 0)
    bm = parse_hex_or_int(obj.get("byte_mask"), 0)
    is_w = be != 0
    r0, o1 = rel0_edge[ow], open1_edge[ow]
    if pk == "vec_req" and is_w and e < r0:
      c_cands[sl].add(reg_o)
    elif pk == "vec_req" and is_w and r0 < e < o1:
      t_vw[sl].add(reg_o)
    elif pk == "scalar_req" and (not is_w) and bm.bit_count() == 2 and r0 < e < o1:
      t_sr[sl].add(reg_o)
    elif pk == "scalar_req" and is_w and be.bit_count() == 2 and r0 < e < o1:
      tk_sw[sl].add(reg_o)

  for sl, offs in slot_offs.items():
    if sl not in c_cands:
      continue
    offs["C"] = next(iter(c_cands[sl]))
    offs["T"] = next(iter(t_vw[sl] & t_sr[sl]))
    offs["TK"] = next(iter(tk_sw[sl]))

  # 3. RVV FMA add uops in (rel0, open1): FALU_FMA bitmask == 0x1, FP32 sew == 2 (128 uops x 4 = 512 elems)
  fma_uops_by_owner: dict[tuple[int, int], list[dict[str, Any]]] = defaultdict(list)
  pend_f: dict[tuple[int, ...], tuple[int, int, int]] = {}
  for ln, raw in iter_jsonl_lines(rvv_p):
    if ln == 1:
      continue
    obj = json.loads(raw)
    if obj.get("event") == "end":
      continue
    ut = int(obj["uop_type"])
    sew = int(obj.get("sew", -1))
    if ut != 1 or sew != 2:  # FALU_FMA == 0x1, FP32 sew == 2 (`vfadd.vv`)
      continue
    key = (
      int(obj["ctx_slot"]),
      int(obj["ctx_generation"]),
      int(obj["op_seq"]),
      int(obj["rob_entry"]),
      int(obj["uop_idx"]),
    )
    e = int(obj["edge"])
    if obj["event"] == "issue":
      pend_f[key] = (e, int(obj["active_byte_mask"]), ln)
    elif obj["event"] == "return":
      iss = pend_f.pop(key, None)
      if iss is not None:
        ow = _resolve_owner_pair((key[0], key[1]), owners, owners_lo16)
        if ow is not None and rel0_edge[ow] < iss[0] and e < open1_edge[ow]:
          n_elems = iss[1].bit_count() // (1 << sew)
          fma_uops_by_owner[ow].append(
            {
              "op_seq": key[2],
              "uop_idx": key[4],
              "issue_edge": iss[0],
              "ret_edge": e,
              "elems": n_elems,
              "raw_line": iss[2],
            }
          )

  # Map 512 elements (0..511) in exact program order (op_seq, uop_idx) -> covering vfadd.vv uop
  fma_by_elem: dict[tuple[int, int], list[dict[str, Any]]] = {}
  for ow in owners:
    uops = sorted(fma_uops_by_owner[ow], key=lambda x: (int(x["op_seq"]), int(x["uop_idx"])))
    mapped: list[dict[str, Any]] = []
    for u in uops:
      mapped.extend([u] * int(u["elems"]))
    if len(mapped) != 512:
      raise DerivedTraceError(
        "FAIL", f"Ex5 owner {ow}: expected 512 RVV FMA add elements, got {len(mapped)}"
      )
    fma_by_elem[ow] = mapped

  # 4. Stage-2 C2/C3 per-element (pe_block, strip) compute beats + parent-first navigation edge (R04/R23)
  stage2_first: dict[tuple[tuple[int, int], int, int], tuple[int, int]] = {}
  stage2_parent_tag: dict[tuple[tuple[int, int], int, int], int] = {}
  # Key: (owner, chain, kpair, pe_block, strip) -> (edge, ln, c_idx, valid_lanes, a_words, tag)
  stage2_elem_beats: dict[
    tuple[tuple[int, int], int, int, int, int], tuple[int, int, int, int, list[int] | None, int]
  ] = {}
  e2_kord: dict[tuple[tuple[int, int], int], tuple[int, int]] = {}
  ch_tag_order: dict[tuple[tuple[int, int], int], dict[int, int]] = defaultdict(dict)
  for ln, raw in iter_jsonl_lines(edges_p):
    if ln == 1:
      continue
    obj = json.loads(raw)
    if obj.get("event") == "end" or "instance" not in obj:
      continue
    e = int(obj["edge"])
    ow = _resolve_owner_pair(_owner_pair_from_obj(obj.get("owner")), owners, owners_lo16)
    if ow is None or e < open1_edge[ow]:
      continue
    for op_it in obj.get("operand") or ():
      if op_it.get("stage") == "consume" and isinstance(op_it.get("tag"), int):
        ch = int(op_it["block"])
        if ch in (2, 3):
          tag = int(op_it["tag"])
          tmap = ch_tag_order[(ow, ch)]
          if tag not in tmap:
            tmap[tag] = len(tmap)
          e2_kord[(ow, tag)] = (ch, tmap[tag])
    for c_idx, comp in enumerate(obj.get("compute") or ()):
      vl = int(comp.get("valid_lanes", 0))
      if vl <= 0:
        continue
      tag = int(comp.get("tag", 0))
      hit = e2_kord.get((ow, tag))
      if hit is None:
        chains_row = obj.get("chains") or ()
        active_chs = [
          int(c["logical_chain"])
          for c in chains_row
          if isinstance(c, Mapping) and c.get("logical_chain") in (2, 3)
        ]
        if active_chs:
          ch = active_chs[0]
          tmap = ch_tag_order[(ow, ch)]
          if tag not in tmap:
            tmap[tag] = len(tmap)
          hit = (ch, tmap[tag])
          e2_kord[(ow, tag)] = hit
      if hit is not None:
        ch, kpair = hit
        if 0 <= kpair < 16:
          stage2_first.setdefault((ow, ch, kpair), (e, ln))
          stage2_parent_tag.setdefault((ow, ch, kpair), tag)
          if "pe_block" in comp and "strip" in comp:
            pb = int(comp["pe_block"])
            st = int(comp["strip"])
            a_raw = comp.get("a")
            a_words = [int(x) for x in a_raw] if isinstance(a_raw, list) and len(a_raw) >= 2 else None
            stage2_elem_beats.setdefault((ow, ch, kpair, pb, st), (e, ln, c_idx, vl, a_words, tag))

  # 4b. Cross-check & enrich Stage-2 PE a/b from stall_and_am.jsonl (R04: covers VRF & PRELOAD!)
  stall_p2, _stall_c2 = resolve_stream_path(probe_dir, "stall_and_am.jsonl")
  stall_pe_a: dict[tuple[tuple[int, int], int, int, int, int], tuple[list[int], int, int]] = {}
  stall_pe_b: dict[tuple[tuple[int, int], int, int, int, int], tuple[list[int], int, int]] = {}
  if stall_p2 is not None:
    for ln, raw in iter_jsonl_lines(stall_p2):
      if ln == 1:
        continue
      obj = json.loads(raw)
      if obj.get("event") == "end" or obj.get("trailer") is True or "edge" not in obj:
        continue
      sdk = str(obj.get("source_delivery_kind", ""))
      if sdk not in ("preload_mac", "vrf_mac"):
        continue
      a_raw = obj.get("pe_a")
      b_raw = obj.get("pe_b")
      if not (isinstance(a_raw, list) and len(a_raw) >= 2):
        continue
      e = int(obj["edge"])
      ow = _resolve_owner_pair(_owner_pair_from_obj(obj.get("owner")), owners, owners_lo16)
      if ow is None or e < open1_edge[ow]:
        continue
      ptag = parse_hex_or_int(obj.get("parent_tag"), -1)
      hit = e2_kord.get((ow, ptag)) if ptag >= 0 else None
      if hit is None:
        continue
      ch, kpair = hit
      pb = int(obj["pe_block"]) if obj.get("pe_block") is not None else -1
      st = int(obj["pe_strip"]) if obj.get("pe_strip") is not None else -1
      if 0 <= kpair < 16 and pb >= 0 and st >= 0:
        stall_pe_a[(ow, ch, kpair, pb, st)] = ([int(x) for x in a_raw[:2]], e, ln)
        if isinstance(b_raw, list) and len(b_raw) >= 8:
          stall_pe_b[(ow, ch, kpair, pb, st)] = ([int(x) for x in b_raw[:8]], e, ln)

  # 5. Pass 2 on w4_payload: collect req, bank_write, store_visible, bank_read_deliver, rsp (R23)
  c_wr: dict[tuple[int, int], list[dict[str, Any] | None]] = {o: [None] * 512 for o in owners}
  d_rd: dict[tuple[int, int], list[dict[str, Any] | None]] = {o: [None] * 512 for o in owners}
  t_wr: dict[tuple[int, int], list[dict[str, Any] | None]] = {o: [None] * 512 for o in owners}
  t_rd: dict[tuple[int, int], list[dict[str, Any] | None]] = {o: [None] * 512 for o in owners}
  tk_wr: dict[tuple[int, int], list[dict[str, Any] | None]] = {o: [None] * 512 for o in owners}
  tk_rd: dict[tuple[int, int], list[list[dict[str, Any]]]] = {o: [[] for _ in range(512)] for o in owners}
  y_wr: dict[tuple[int, int], list[dict[str, Any] | None]] = {o: [None] * 512 for o in owners}

  def _mk_rec(
    val_u16: int,
    *,
    r_edge: int,
    r_line: int,
    rsp_e: int,
    rsp_ln: int,
    aux_map: Mapping[str, Any],
  ) -> dict[str, Any]:
    vis_e = aux_map.get("store_visible_edge")
    vis_ln = aux_map.get("store_visible_line")
    return {
      "val": val_u16,
      "req_edge": r_edge,
      "req_line": r_line,
      "rsp_edge": rsp_e,
      "rsp_line": rsp_ln,
      "bank": aux_map.get("bank"),
      "bank_addr_hex": aux_map.get("bank_addr_hex"),
      "bank_write_edge": aux_map.get("bank_write_edge"),
      "bank_write_line": aux_map.get("bank_write_line"),
      "vis_edge": int(vis_e) if vis_e is not None else rsp_e,
      "vis_line": int(vis_ln) if vis_ln is not None else rsp_ln,
      "vis_source": "store_visible" if vis_e is not None else "rsp_conservative_bound",
      "deliver_edge": aux_map.get("bank_read_deliver_edge"),
      "deliver_line": aux_map.get("bank_read_deliver_line"),
    }

  pend_w4: dict[tuple[tuple[int, int], str, str], tuple[int, int, bool, int, int, bytes, int]] = {}
  w4_aux2: dict[tuple[tuple[int, int], int], dict[str, Any]] = {}
  for ln, raw in iter_jsonl_lines(w4_p):
    if ln == 1:
      continue
    obj = json.loads(raw)
    if obj.get("event") == "end" or obj.get("trailer") is True or "path_kind" not in obj:
      continue
    pk = str(obj.get("path_kind", ""))
    if pk not in (
      "vec_req",
      "vec_rsp",
      "scalar_req",
      "scalar_rsp",
      "bank_write",
      "store_visible",
      "bank_read_issue",
      "bank_read_deliver",
    ):
      continue
    ow = _resolve_owner_pair(_owner_pair_from_obj(obj.get("owner")), owners, owners_lo16)
    if ow is None:
      continue
    req_s = str(obj.get("req_id", ""))
    req_i = parse_hex_or_int(req_s, -1)
    e = int(obj["edge"])
    if pk in ("bank_write", "store_visible", "bank_read_issue", "bank_read_deliver"):
      if req_i >= 0:
        aent = w4_aux2.setdefault((ow, req_i >> 16), {})
        if pk == "bank_write":
          aent["bank"] = obj.get("bank")
          aent["bank_addr_hex"] = hex(int(obj.get("addr", 0)))
          aent["bank_write_edge"] = e
          aent["bank_write_line"] = ln
          bw_phex = str(obj.get("payload_hex", ""))
          aent["bank_write_bytes"] = bytes.fromhex(bw_phex) if bw_phex else b""
          aent["bank_write_be"] = parse_hex_or_int(obj.get("byte_enable"), 0)
        elif pk == "store_visible":
          aent["store_visible_edge"] = e
          aent["store_visible_line"] = ln
        elif pk == "bank_read_issue":
          aent["bank"] = obj.get("bank")
          aent["bank_addr_hex"] = hex(int(obj.get("addr", 0)))
          aent["bank_read_issue_edge"] = e
          aent["bank_read_issue_line"] = ln
        elif pk == "bank_read_deliver":
          aent["bank_read_deliver_edge"] = e
          aent["bank_read_deliver_line"] = ln
      continue
    chan = "vec" if pk.startswith("vec_") else "scalar"
    rk = (ow, chan, req_s)
    if pk.endswith("_req"):
      be = parse_hex_or_int(obj.get("byte_enable"), 0)
      bm = parse_hex_or_int(obj.get("byte_mask"), 0)
      is_w = be != 0
      mask = be if is_w else bm
      phex = str(obj.get("payload_hex", ""))
      wb = bytes.fromhex(phex) if (is_w and phex) else b""
      pend_w4[rk] = (e, ln, is_w, int(obj["addr"]), mask, wb, req_i)
      continue
    lat = pend_w4.pop(rk, None)
    if lat is None:
      continue
    req_e, req_ln, is_w, addr, mask, wb, p_req_i = lat
    aux = w4_aux2.pop((ow, p_req_i >> 8), {}) if p_req_i >= 0 else {}
    if addr < _FRAME_CPU_BASE:
      continue
    foff = addr - _FRAME_CPU_BASE
    offs = slot_offs[slot_by_owner[ow]]
    phex = str(obj.get("payload_hex", ""))
    pay_bytes = wb if is_w else (bytes.fromhex(phex) if phex else b"")
    # R04: Verify bank_write active bytes match req write payload (catches bank_write payload tamper!)
    if is_w and wb and aux.get("bank_write_bytes"):
      bw_bytes: bytes = aux["bank_write_bytes"]
      bw_be = int(aux.get("bank_write_be", 0))
      lane_base = addr & 31
      for j_b in range(len(wb)):
        if (mask >> j_b) & 1:
          lo = lane_base + j_b
          if lo < len(bw_bytes):
            if ((bw_be >> lo) & 1) == 0 or bw_bytes[lo] != wb[j_b]:
              raise DerivedTraceError(
                "FAIL",
                f"Ex5 owner {ow}: W4 bank_write line {aux.get('bank_write_line')} payload mismatch "
                f"at addr={hex(addr)} byte={j_b} (req=0x{wb[j_b]:02x} vs bank_write=0x{bw_bytes[lo]:02x})",
              )

    if chan == "scalar":
      if mask.bit_count() == 2 and len(pay_bytes) >= 2:
        val = int.from_bytes(pay_bytes[:2], "little")
        rec_s = _mk_rec(val, r_edge=req_e, r_line=req_ln, rsp_e=e, rsp_ln=ln, aux_map=aux)
        if not is_w and offs["D"] <= foff < offs["D"] + 1024:
          d_rd[ow][(foff - offs["D"]) // 2] = rec_s
        elif not is_w and offs["T"] <= foff < offs["T"] + 1024:
          t_rd[ow][(foff - offs["T"]) // 2] = rec_s
        elif is_w and offs["TK"] <= foff < offs["TK"] + 1024:
          tk_wr[ow][(foff - offs["TK"]) // 2] = rec_s
      continue
    for b in range(0, 32, 2):
      if ((mask >> b) & 0x3) != 0x3 or b + 2 > len(pay_bytes):
        continue
      boff = foff + b
      val = int.from_bytes(pay_bytes[b : b + 2], "little")
      rec_v = _mk_rec(val, r_edge=req_e, r_line=req_ln, rsp_e=e, rsp_ln=ln, aux_map=aux)
      if is_w and offs["C"] <= boff < offs["C"] + 1024:
        c_wr[ow][(boff - offs["C"]) // 2] = rec_v
      elif not is_w and offs["D"] <= boff < offs["D"] + 1024:
        d_rd[ow][(boff - offs["D"]) // 2] = rec_v
      elif is_w and offs["T"] <= boff < offs["T"] + 1024:
        t_wr[ow][(boff - offs["T"]) // 2] = rec_v
      elif not is_w and offs["TK"] <= boff < offs["TK"] + 1024:
        tk_rd[ow][(boff - offs["TK"]) // 2].append(rec_v)
      elif is_w and offs["Y"] <= boff < offs["Y"] + 1024:
        y_wr[ow][(boff - offs["Y"]) // 2] = rec_v

  # 6. Independent oracle & assemble ALL 512 elements per owner!
  def _extract_elem_pe(
    ow_arg: tuple[int, int],
    ch_i: int,
    m_arg: int,
    k_arg: int,
    exp_t_val: int,
  ) -> dict[str, Any]:
    kpair_a = k_arg >> 1
    k_half_a = k_arg & 1
    pe_blk_la = 2 * (m_arg >> 3)
    pe_blk_ra = pe_blk_la + 1
    pe_strip_a = (m_arg >> 1) & 3
    row_in_a = m_arg & 1
    b_l = stage2_elem_beats.get((ow_arg, ch_i, kpair_a, pe_blk_la, pe_strip_a))
    b_r = stage2_elem_beats.get((ow_arg, ch_i, kpair_a, pe_blk_ra, pe_strip_a))
    if b_l is None:
      raise DerivedTraceError(
        "FAIL",
        f"Ex5 owner {ow_arg} (m={m_arg}, k={k_arg}) chain {ch_i}: "
        f"missing covering PE beat (pe_block={pe_blk_la}, strip={pe_strip_a})",
      )
    s_l = stall_pe_a.get((ow_arg, ch_i, kpair_a, pe_blk_la, pe_strip_a))
    s_r = stall_pe_a.get((ow_arg, ch_i, kpair_a, pe_blk_ra, pe_strip_a))
    a_hex: str | None = None
    a_match: bool | None = None
    a_src: str | None = None
    # Check BOTH edges.jsonl compute[].a (PRELOAD) AND stall_and_am.jsonl pe_a (VRF+PRELOAD)
    for src_lbl, aw_l, aw_r in (
      ("edges", b_l[4], b_r[4] if b_r is not None else None),
      ("stall_and_am", s_l[0] if s_l is not None else None, s_r[0] if s_r is not None else None),
    ):
      if aw_l is None:
        continue
      got_u16 = (aw_l[row_in_a] >> (16 * k_half_a)) & 0xFFFF
      if got_u16 != exp_t_val:
        raise DerivedTraceError(
          "FAIL",
          f"Ex5 owner {ow_arg} (m={m_arg}, k={k_arg}) chain {ch_i} ({src_lbl}): "
          f"PE a[{row_in_a}]=0x{got_u16:04x} != TK 0x{exp_t_val:04x}",
        )
      if aw_r is not None:
        got_r = (aw_r[row_in_a] >> (16 * k_half_a)) & 0xFFFF
        if got_r != exp_t_val:
          raise DerivedTraceError(
            "FAIL",
            f"Ex5 owner {ow_arg} (m={m_arg}, k={k_arg}) chain {ch_i} ({src_lbl}) pe_block={pe_blk_ra}: "
            f"PE a[{row_in_a}]=0x{got_r:04x} != TK 0x{exp_t_val:04x}",
          )
      a_hex = f"0x{got_u16:04x}"
      a_match = True
      a_src = src_lbl if a_src is None else f"{a_src}+{src_lbl}"
    if a_hex is None and require_pe_ab:
      raise DerivedTraceError(
        "INCOMPLETE",
        f"Ex5 owner {ow_arg} (m={m_arg}, k={k_arg}) chain {ch_i}: "
        f"missing required PE a/b payload on beat {b_l[1]}",
      )
    return {
      "parent_tag": hex(b_l[5]),
      "pe_block": pe_blk_la,
      "pe_block_right": pe_blk_ra,
      "strip": pe_strip_a,
      "row_in_strip": row_in_a,
      "edge": b_l[0],
      "line": b_l[1],
      "compute_idx": b_l[2],
      "valid_lanes": b_l[3],
      "pe_a_hex": a_hex,
      "pe_a_source": a_src,
      "pe_a_matches_tk": a_match,
    }

  bookmark_coords = ((0, 0), (15, 31), (0, 15), (0, 16), (3, 19))
  tables_by_owner: dict[str, list[dict[str, Any]]] = {}
  bookmarks_by_owner: dict[str, dict[str, dict[str, Any]]] = {}

  oracle_bundle = evaluate_example_oracle(
    "cu_n4_matmul_add_matmul", {ow[0]: inputs_by_ctx[ow[0]] for ow in owners if ow[0] in inputs_by_ctx}
  )
  for ow in sorted(owners):
    ctx = ow[0]
    if ctx not in oracle_bundle.intermediates_by_ctx:
      raise DerivedTraceError("INCOMPLETE", f"Ex5 oracle inputs missing for ctx {ctx}")
    inter = oracle_bundle.intermediates_by_ctx[ctx]
    exp_c = struct.unpack("<512H", inter["C"])
    exp_d = struct.unpack("<512H", inter["D"])
    exp_t = struct.unpack("<512H", inter["T"])
    exp_y = struct.unpack("<512H", inter["Y"])
    if require_pe_ab:
      w_raw = inputs_by_ctx[ctx].get("W")
      if not isinstance(w_raw, (bytes, bytearray)) or len(w_raw) != 2048:
        raise DerivedTraceError(
          "INCOMPLETE", f"Ex5 owner {ow}: missing 2048B W input for PE B verification"
        )
      exp_w = struct.unpack("<1024H", w_raw)
      for ch_w in (2, 3):
        for kp_w in range(16):
          for pb_w in range(4):
            n_base = (ch_w - 2) * 16 + (pb_w % 2) * 8
            exp_pb = [
              exp_w[(2 * kp_w) * 32 + n_base + j] | (exp_w[(2 * kp_w + 1) * 32 + n_base + j] << 16)
              for j in range(8)
            ]
            for st_w in range(4):
              sb_hit = stall_pe_b.get((ow, ch_w, kp_w, pb_w, st_w))
              if sb_hit is None:
                raise DerivedTraceError(
                  "INCOMPLETE",
                  f"Ex5 owner {ow}: missing required stall_and_am pe_b for "
                  f"chain={ch_w} kpair={kp_w} pe_block={pb_w} strip={st_w}",
                )
              if sb_hit[0] != exp_pb:
                raise DerivedTraceError(
                  "FAIL",
                  f"Ex5 owner {ow}: stall_and_am pe_b mismatch for "
                  f"chain={ch_w} kpair={kp_w} pe_block={pb_w} strip={st_w}",
                )

    rows: list[dict[str, Any]] = []
    bms: dict[str, dict[str, Any]] = {}
    for m_r in range(16):
      for k_c in range(32):
        b_blk = k_c >> 4
        n_c = k_c & 15
        elem_phys = 256 * b_blk + 16 * m_r + n_c
        tk_idx = 16 * k_c + m_r
        log_idx = 32 * m_r + k_c
        kpair = k_c >> 1

        cw = c_wr[ow][elem_phys]
        dr = d_rd[ow][elem_phys]
        tw = t_wr[ow][elem_phys]
        tr = t_rd[ow][elem_phys]
        tkw = tk_wr[ow][tk_idx]
        tkr = tk_rd[ow][tk_idx]
        yw = y_wr[ow][elem_phys]
        if cw is None or dr is None or tw is None or tr is None or tkw is None or not tkr or yw is None:
          raise DerivedTraceError("FAIL", f"Ex5 owner {ow} (m={m_r}, k={k_c}): missing W4 element witness")
        if (
          cw["val"] != exp_c[log_idx]
          or dr["val"] != exp_d[log_idx]
          or tw["val"] != exp_t[log_idx]
          or tr["val"] != exp_t[log_idx]
          or tkw["val"] != exp_t[log_idx]
          or any(r["val"] != exp_t[log_idx] for r in tkr)
          or yw["val"] != exp_y[log_idx]
        ):
          raise DerivedTraceError("FAIL", f"Ex5 owner {ow} (m={m_r}, k={k_c}): hardware hex != oracle")

        fma_rec = fma_by_elem[ow][elem_phys]
        if not (cw["vis_edge"] <= int(fma_rec["ret_edge"]) <= tw["vis_edge"]):
          raise DerivedTraceError(
            "FAIL",
            f"Ex5 owner {ow} (m={m_r}, k={k_c}): RVV Add causal order violated "
            f"(C@{cw['vis_edge']}, add_ret@{fma_rec['ret_edge']}, T@{tw['vis_edge']})",
          )
        c2_info = stage2_first.get((ow, 2, kpair))
        c3_info = stage2_first.get((ow, 3, kpair))
        if c2_info is None or c3_info is None:
          raise DerivedTraceError(
            "FAIL", f"Ex5 owner {ow} (m={m_r}, k={k_c}): missing Stage-2 C2/C3 compute"
          )

        c2_pe = _extract_elem_pe(ow, 2, m_r, k_c, exp_t[log_idx])
        c3_pe = _extract_elem_pe(ow, 3, m_r, k_c, exp_t[log_idx])

        entry = {
          "m": m_r,
          "k": k_c,
          "c_hw_hex": f"0x{cw['val']:04x}",
          "c_oracle_hex": f"0x{exp_c[log_idx]:04x}",
          "d_hw_hex": f"0x{dr['val']:04x}",
          "d_oracle_hex": f"0x{exp_d[log_idx]:04x}",
          "t_hw_hex": f"0x{tw['val']:04x}",
          "t_oracle_hex": f"0x{exp_t[log_idx]:04x}",
          "tk_hw_hex": f"0x{tkw['val']:04x}",
          "y_hw_hex": f"0x{yw['val']:04x}",
          "y_oracle_hex": f"0x{exp_y[log_idx]:04x}",
          "c_req_edge": cw["req_edge"],
          "c_bank_write_edge": cw["bank_write_edge"],
          "c_bank": cw["bank"],
          "c_bank_addr_hex": cw["bank_addr_hex"],
          "c_vis_edge": cw["vis_edge"],
          "c_vis_line": cw["vis_line"],
          "c_vis_source": cw["vis_source"],
          "c_rsp_edge": cw["rsp_edge"],
          "c_rsp_line": cw["rsp_line"],
          "d_req_edge": dr["req_edge"],
          "d_read_deliver_edge": dr["deliver_edge"],
          "d_read_edge": dr["rsp_edge"],
          "d_read_line": dr["rsp_line"],
          "add_issue_edge": int(fma_rec["issue_edge"]),
          "add_ret_edge": int(fma_rec["ret_edge"]),
          "add_raw_line": int(fma_rec["raw_line"]),
          "t_req_edge": tw["req_edge"],
          "t_bank_write_edge": tw["bank_write_edge"],
          "t_vis_edge": tw["vis_edge"],
          "t_vis_line": tw["vis_line"],
          "t_vis_source": tw["vis_source"],
          "t_rsp_edge": tw["rsp_edge"],
          "t_rsp_line": tw["rsp_line"],
          "lhu_req_edge": tr["req_edge"],
          "lhu_read_deliver_edge": tr["deliver_edge"],
          "lhu_rsp_edge": tr["rsp_edge"],
          "lhu_rsp_line": tr["rsp_line"],
          "sh_req_edge": tkw["req_edge"],
          "sh_bank_write_edge": tkw["bank_write_edge"],
          "sh_bank": tkw["bank"],
          "sh_bank_addr_hex": tkw["bank_addr_hex"],
          "sh_vis_edge": tkw["vis_edge"],
          "sh_vis_line": tkw["vis_line"],
          "sh_vis_source": tkw["vis_source"],
          "sh_rsp_edge": tkw["rsp_edge"],
          "sh_rsp_line": tkw["rsp_line"],
          "tk_read_deliver_edges": [r["deliver_edge"] for r in tkr],
          "tk_read_rsp_edges": [r["rsp_edge"] for r in tkr],
          "tk_read_rsp_lines": [r["rsp_line"] for r in tkr],
          "c2_parent_first_edge": c2_info[0],
          "c2_parent_first_line": c2_info[1],
          "c2_compute_first_edge": c2_info[0],
          "c2_compute_line": c2_info[1],
          "c2_elem_pe": c2_pe,
          "c3_parent_first_edge": c3_info[0],
          "c3_parent_first_line": c3_info[1],
          "c3_compute_first_edge": c3_info[0],
          "c3_compute_line": c3_info[1],
          "c3_elem_pe": c3_pe,
          "y_req_edge": yw["req_edge"],
          "y_bank_write_edge": yw["bank_write_edge"],
          "y_vis_edge": yw["vis_edge"],
          "y_vis_line": yw["vis_line"],
          "y_vis_source": yw["vis_source"],
          "y_rsp_edge": yw["rsp_edge"],
          "y_rsp_line": yw["rsp_line"],
          "oracle_match": True,
        }
        rows.append(entry)
        if (m_r, k_c) in bookmark_coords:
          bms[f"({m_r},{k_c})"] = entry
    okey = f"ctx{ow[0]}_gen{ow[1]}"
    tables_by_owner[okey] = rows
    bookmarks_by_owner[okey] = bms

  return {
    "schema": "cn_cu_v4_ex5_512_table/v1",
    "stage2_preload": stage2_preload,
    "element_count_per_owner": 512,
    "sources": {
      "w4_payload": {"relpath": w4_rel, "sha256": w4_sha, "compressed": w4_comp},
      "rvv_falu_uop": {"relpath": rvv_rel, "sha256": rvv_sha, "compressed": rvv_comp},
      "edges": {"relpath": edges_rel, "sha256": edges_sha, "compressed": edges_comp},
    },
    "bookmarks": bookmarks_by_owner,
    "tables": tables_by_owner,
  }


def build_ex5_first_diff_counterexamples(
  inputs_by_ctx: Mapping[int, Mapping[str, bytes]],
) -> dict[str, Any]:
  """Deterministic Ex5 numerical first-difference localization for wrong-transpose & wrong-rounding (B5)."""
  from hardware.coral_nexus.verification.oracle.bitwise_vme_matmul import vtfmm_tile

  oracle_bundle = evaluate_example_oracle("cu_n4_matmul_add_matmul", inputs_by_ctx)
  results: dict[str, Any] = {}
  for ctx in sorted(inputs_by_ctx):
    in_map = inputs_by_ctx[ctx]
    inter = oracle_bundle.intermediates_by_ctx[ctx]
    t_vals = struct.unpack("<512H", inter["T"])
    y_vals = struct.unpack("<512H", inter["Y"])
    w_log = struct.unpack("<1024H", in_map["W"])

    # 1. Wrong transpose counterexample: feed row-major T[m, k] directly where TK[k, m] is expected!
    tk_correct = [t_vals[32 * m + k] for k in range(32) for m in range(16)]
    tk_wrong = list(t_vals)  # untransposed flat sequence
    first_tk_diff = None
    for idx in range(512):
      if tk_correct[idx] != tk_wrong[idx]:
        k_c, m_r = divmod(idx, 16)
        first_tk_diff = {
          "tk_index": idx,
          "m": m_r,
          "k": k_c,
          "correct_tk_hex": f"0x{tk_correct[idx]:04x}",
          "wrong_untransposed_hex": f"0x{tk_wrong[idx]:04x}",
        }
        break

    # Compute Stage-2 Y with untransposed TK to localize first differing Y[m, n]
    y_wrong_tr: list[int] = [0] * 512
    for blk in (0, 1):
      acc: tuple[tuple[int, ...], ...] = ((0,) * 16,) * 16
      for kp in range(16):
        a_step = [[tk_wrong[(2 * kp + t) * 16 + m] for t in range(2)] for m in range(16)]
        b_step = [[w_log[32 * (2 * kp + t) + 16 * blk + n] for t in range(2)] for n in range(16)]
        acc = vtfmm_tile(acc, a_step, b_step, tn=16).tile
      from hardware.coral_nexus.verification.oracle.bitwise_rvv_fp32 import vfncvtbf16_f_f_w

      narrow = vfncvtbf16_f_f_w([word for row in acc for word in row]).lanes
      for m_r in range(16):
        for n_c in range(16):
          y_wrong_tr[32 * m_r + 16 * blk + n_c] = narrow[16 * m_r + n_c]

    first_y_tr_diff = None
    for m_r in range(16):
      for n_c in range(32):
        idx = 32 * m_r + n_c
        if y_vals[idx] != y_wrong_tr[idx]:
          first_y_tr_diff = {
            "m": m_r,
            "n": n_c,
            "oracle_y_hex": f"0x{y_vals[idx]:04x}",
            "wrong_transpose_y_hex": f"0x{y_wrong_tr[idx]:04x}",
          }
          break
      if first_y_tr_diff is not None:
        break

    # 2. Wrong rounding (RTZ truncation OR skipped Stage-1 BF16 RNE narrow) across C -> T -> Y
    a_log = struct.unpack("<512H", in_map["A"])
    b_log = struct.unpack("<1024H", in_map["B"])
    d_log = struct.unpack("<512H", in_map["D"])
    c_vals = struct.unpack("<512H", inter["C"])
    from hardware.coral_nexus.verification.oracle.bitwise_rvv_fp32 import vfadd_vv, vfncvtbf16_f_f_w

    c_fp32 = [0] * 512
    c_rtz = [0] * 512
    for blk in (0, 1):
      acc = ((0,) * 16,) * 16
      for kp in range(16):
        a_step = [[a_log[32 * m + 2 * kp + t] for t in range(2)] for m in range(16)]
        b_step = [[b_log[32 * (2 * kp + t) + 16 * blk + n] for t in range(2)] for n in range(16)]
        acc = vtfmm_tile(acc, a_step, b_step, tn=16).tile
      for m_r in range(16):
        for n_c in range(16):
          idx = 32 * m_r + 16 * blk + n_c
          c_fp32[idx] = acc[m_r][n_c]
          c_rtz[idx] = _bf16_rtz_from_fp32_bits(acc[m_r][n_c])

    first_c_rtz_diff = None
    for m_r in range(16):
      for k_c in range(32):
        idx = 32 * m_r + k_c
        if c_vals[idx] != c_rtz[idx]:
          first_c_rtz_diff = {
            "stage": "stage1_C",
            "m": m_r,
            "k": k_c,
            "oracle_rne_hex": f"0x{c_vals[idx]:04x}",
            "wrong_rtz_hex": f"0x{c_rtz[idx]:04x}",
            "raw_fp32_hex": f"0x{c_fp32[idx]:08x}",
          }
          break
      if first_c_rtz_diff is not None:
        break

    # Elided Stage-1 BF16 narrow: T_elided = RNE(C_fp32 + D_fp32) vs T_oracle = RNE(C_bf16 + D_fp32)
    t_elided_fp32 = vfadd_vv(c_fp32, [v << 16 for v in d_log]).lanes
    t_elided_bf16 = vfncvtbf16_f_f_w(t_elided_fp32).lanes
    first_t_elided_diff = None
    for m_r in range(16):
      for k_c in range(32):
        idx = 32 * m_r + k_c
        if t_vals[idx] != t_elided_bf16[idx]:
          first_t_elided_diff = {
            "stage": "stage1_T_elided_narrow",
            "m": m_r,
            "k": k_c,
            "oracle_t_hex": f"0x{t_vals[idx]:04x}",
            "elided_narrow_t_hex": f"0x{t_elided_bf16[idx]:04x}",
          }
          break
      if first_t_elided_diff is not None:
        break

    y_wrong_rtz: list[int] = [0] * 512
    for blk in (0, 1):
      acc = ((0,) * 16,) * 16
      for kp in range(16):
        a_step = [[tk_correct[(2 * kp + t) * 16 + m] for t in range(2)] for m in range(16)]
        b_step = [[w_log[32 * (2 * kp + t) + 16 * blk + n] for t in range(2)] for n in range(16)]
        acc = vtfmm_tile(acc, a_step, b_step, tn=16).tile
      for m_r in range(16):
        for n_c in range(16):
          y_wrong_rtz[32 * m_r + 16 * blk + n_c] = _bf16_rtz_from_fp32_bits(acc[m_r][n_c])

    first_y_rne_diff = None
    for m_r in range(16):
      for n_c in range(32):
        idx = 32 * m_r + n_c
        if y_vals[idx] != y_wrong_rtz[idx]:
          first_y_rne_diff = {
            "stage": "stage2_Y",
            "m": m_r,
            "n": n_c,
            "oracle_rne_y_hex": f"0x{y_vals[idx]:04x}",
            "wrong_rtz_y_hex": f"0x{y_wrong_rtz[idx]:04x}",
          }
          break
      if first_y_rne_diff is not None:
        break

    # 3. Skipped-Add counterexample (T_no_add = C instead of C + D)
    first_skip_add_diff = None
    for m_r in range(16):
      for k_c in range(32):
        idx = 32 * m_r + k_c
        if t_vals[idx] != c_vals[idx]:
          first_skip_add_diff = {
            "m": m_r,
            "k": k_c,
            "oracle_t_hex": f"0x{t_vals[idx]:04x}",
            "skipped_add_c_hex": f"0x{c_vals[idx]:04x}",
            "d_hex": f"0x{d_log[idx]:04x}",
          }
          break
      if first_skip_add_diff is not None:
        break

    first_rounding_diff = first_y_rne_diff or first_c_rtz_diff or first_t_elided_diff
    if first_tk_diff is None or first_y_tr_diff is None or first_skip_add_diff is None:
      raise DerivedTraceError(
        "FAIL", f"Ex5 ctx{ctx}: failed to localize transpose/skip-add counterexample diff"
      )
    results[f"ctx{ctx}"] = {
      "wrong_transpose": {"first_tk_diff": first_tk_diff, "first_y_diff": first_y_tr_diff},
      "skipped_add": first_skip_add_diff,
      "wrong_rounding": {
        "primary_first_diff": first_rounding_diff,
        "note": (
          "critical_rne_vs_rtz_witness_localized"
          if first_rounding_diff is not None
          else "all_512_elements_exact_bf16_on_this_ctx_see_ctx1_critical_rounding_witness"
        ),
        "stage1_c_rtz_diff": first_c_rtz_diff,
        "stage1_t_elided_narrow_diff": first_t_elided_diff,
        "stage2_y_rtz_diff": first_y_rne_diff,
      },
    }
  if len(inputs_by_ctx) >= 2 and not any(
    r["wrong_rounding"]["primary_first_diff"] is not None for r in results.values()
  ):
    raise DerivedTraceError(
      "FAIL", "Ex5 dual: neither context produced a rounding RNE-vs-RTZ counterexample"
    )
  return {"schema": "cn_cu_v4_ex5_counterexamples/v1", "contexts": results}


__all__ = [
  "DEFAULT_MAX_EVENTS_PER_VOLUME",
  "DEFAULT_OBJDUMP_BIN",
  "DEFAULT_TRACE_PROCESSOR_BIN",
  "CaptureProfile",
  "DerivedTraceError",
  "ElfIndexEntry",
  "build_elf_index",
  "build_ex5_512_table",
  "build_ex5_first_diff_counterexamples",
  "detect_capture_profile",
  "disassemble_elf_zero_unknown",
  "emit_perfetto_traces",
  "extract_raw_capture_facts",
  "generate_and_verify_disasm",
  "iter_jsonl_lines",
  "policy_chain_block_map",
  "resolve_stream_path",
  "run_perfetto_sql_audit",
  "sha256_bytes",
  "sha256_file",
  "verify_disasm_file_against_slots",
  "write_trace_txt",
]
