#!/usr/bin/env python3
"""In-container CU capability/setup negotiation evidence driver (T002).

Runs the REAL `bp_cu_*` receiver of a built CU transport library
(`libcn_cosim_cu_c2.so`, produced by `CN_BUILD_CU_TRANSPORT=1` over
cs1_c2.yaml) through the full negotiation, the pinned known vector, staged
future requirements and the complete reject matrix, asserting zero functional
side effect on every rejection. Never stands in for DUT execution evidence:
staging grants nothing, and the only DUT-visible anchor read back here is the
v2 trusted-setup handshake cursor.

Usage (inside coral-nexus-builder, repo mounted at /repo):
  python3 /repo/hardware/coral_nexus/sim/cabi/in_container_cu_setup_verify.py \
      --library /work/.../libcn_cosim.so --out /out \
      [--legacy-library /path/to/old_or_v2_lib.so] \
      [--targets-dir /repo/hardware/coral_nexus/configs]

Evidence: <out>/cu_setup_evidence.json (schema cn_cu_setup_evidence/v1).
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import struct
import sys
import types
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any


def _bootstrap(repo_root: Path) -> None:
  """Import pipeline_validator.cosim.* without pipeline_validator/__init__."""
  pv = types.ModuleType("pipeline_validator")
  pv.__path__ = [str(repo_root / "pipeline_validator")]
  cos = types.ModuleType("pipeline_validator.cosim")
  cos.__path__ = [str(repo_root / "pipeline_validator/cosim")]
  sys.modules["pipeline_validator"] = pv
  sys.modules["pipeline_validator.cosim"] = cos


class Result:
  def __init__(self) -> None:
    self.cases: list[dict[str, Any]] = []
    self.failures = 0

  def record(self, name: str, ok: bool, detail: dict[str, Any] | None = None) -> bool:
    row = {"name": name, "ok": bool(ok), "detail": detail or {}}
    self.cases.append(row)
    if not ok:
      self.failures += 1
      print(f"FAIL {name}: {detail}")
    else:
      print(f"ok   {name}")
    return bool(ok)


def _functional_snapshot(v2_status, cu_facts: dict[str, Any]) -> dict[str, Any]:
  """Functional state only: reject bookkeeping is diagnostics and excluded."""
  return {
    "v2": {
      "tick_count": int(v2_status.tick_count),
      "posedge_count": int(v2_status.posedge_count),
      "setup_committed": int(v2_status.setup_committed),
      "setup_total": int(v2_status.setup_total),
      "accepted_beats": int(v2_status.accepted_beats),
      "proto_err": int(v2_status.proto_err),
    },
    "cu": {
      k: cu_facts[k]
      for k in (
        "envelope_committed",
        "envelope_active",
        "commitments_bound",
        "v2_setup_handshaken",
        "execute_grant_supported",
        "committed",
        "commitments",
      )
    },
  }


class RawEnvelope:
  """Pre-packed envelope bytes (mutation fixtures) with the pack() protocol."""

  def __init__(self, packed: bytes) -> None:
    self._packed = packed

  def pack(self) -> bytes:
    return self._packed


def _flip(packed: bytes, offset: int) -> bytes:
  b = bytearray(packed)
  b[offset] ^= 1
  return bytes(b)


def _patch(packed: bytes, **kw: Any) -> bytes:
  b = bytearray(packed)
  if "version" in kw:
    struct.pack_into("<I", b, 4, kw["version"])
  if "cls" in kw:
    struct.pack_into("<H", b, 12, kw["cls"])
  if "magic" in kw:
    b[0:4] = kw["magic"]
  if "flags" in kw:
    struct.pack_into("<H", b, 14, kw["flags"])
  if "flip" in kw:
    b[kw["flip"]] ^= 1
  if "trunc" in kw:
    b = b[: len(b) - kw["trunc"]]
  return bytes(b)


def run(args: argparse.Namespace) -> int:
  repo = Path(args.repo)
  _bootstrap(repo)
  from pipeline_validator.cosim import abi as cn_abi, cu_abi as cu

  out_dir = Path(args.out)
  out_dir.mkdir(parents=True, exist_ok=True)
  res = Result()
  library = Path(args.library)
  evidence: dict[str, Any] = {
    "schema": "cn_cu_setup_evidence/v1",
    "library": str(library),
    "library_sha256": hashlib.sha256(library.read_bytes()).hexdigest(),
    "contract_sha256": hashlib.sha256(cu.CONTRACT_JSON.read_bytes()).hexdigest(),
    "repo": str(repo),
  }

  session = cn_abi.load(library)
  evidence["v2_identity"] = session.abi_info()
  transport = cu.CuTransport(session)

  # ---- (0) version+size canaries: bad outputs must write NOTHING ------------
  caps_buf = cu.CnCuCaps()
  ctypes.memset(ctypes.byref(caps_buf), 0xA5, ctypes.sizeof(caps_buf))
  hash_buf = (ctypes.c_uint8 * 129)()
  ctypes.memset(hash_buf, 0xA5, 129)
  ver = ctypes.c_uint32(0xC0FFEE)  # sentinel: failures must leave it untouched
  canary = bytes(caps_buf.provider_caps_sha256)
  rc = int(
    transport._caps(
      1,
      ctypes.byref(caps_buf),
      ctypes.sizeof(cu.CnCuCaps) - 1,
      ctypes.cast(hash_buf, ctypes.POINTER(ctypes.c_uint8)),
      129,
      ctypes.byref(ver),
    )
  )
  res.record(
    "caps_short_struct_writes_nothing",
    rc == cu.CN_ERR_RANGE and bytes(caps_buf.provider_caps_sha256) == canary and ver.value == 0xC0FFEE,
    {"rc": rc, "out_version_untouched": ver.value == 0xC0FFEE},
  )
  ctypes.memset(hash_buf, 0xA5, 129)
  rc = int(
    transport._caps(
      1, None, 0, ctypes.cast(hash_buf, ctypes.POINTER(ctypes.c_uint8)), 64, ctypes.byref(ver)
    )
  )
  res.record(
    "caps_short_hash_writes_nothing",
    rc == cu.CN_ERR_RANGE and hash_buf[0] == 0xA5 and hash_buf[128] == 0xA5 and ver.value == 0xC0FFEE,
    {"rc": rc, "out_version_untouched": ver.value == 0xC0FFEE},
  )
  res.record(
    "caps_bad_version_refused",
    int(transport._caps(2, None, 0, None, 0, ctypes.byref(ver))) == cu.CN_ERR_ABI,
  )
  res.record("caps_null_version_refused", int(transport._caps(1, None, 0, None, 0, None)) == cu.CN_ERR_ARGS)

  # ---- (1) positive negotiation ----------------------------------------------
  caps, identity = transport.negotiate()
  caps_facts = {
    "abi_version": int(caps.abi_version),
    "capability": int(caps.capability),
    "session_abi_version": int(caps.session_abi_version),
    "vme_ext_version": int(caps.vme_ext_version),
    "cu_transport_version": int(caps.cu_transport_version),
    "cu_execute_grant": int(caps.cu_execute_grant),
    "tile_count": int(caps.tile_count),
    "context_count": int(caps.context_count),
    "physical_instance_count": int(caps.physical_instance_count),
    "supported_entry_class_mask": int(caps.supported_entry_class_mask),
    "max_envelopes": int(caps.max_envelopes),
    "envelope_max_bytes": int(caps.envelope_max_bytes),
    "numeric_profile_id": caps.numeric_profile_id.decode(),
    "provider_caps_sha256": bytes(caps.provider_caps_sha256).hex(),
    "contract_sha256": bytes(caps.contract_sha256).hex(),
  }
  res.record(
    "negotiation_shape_matches_contract",
    caps_facts["context_count"] == 2
    and caps_facts["physical_instance_count"] == 1
    and caps_facts["cu_execute_grant"] == 0
    and caps_facts["supported_entry_class_mask"] == 2
    and caps_facts["vme_ext_version"] == 1
    and caps_facts["envelope_max_bytes"] == 8192,
    caps_facts,
  )
  evidence["provider_readback"] = {"identity": identity, "caps": caps_facts}

  # ---- fixtures from the pinned contract vector --------------------------------
  contract = cu.load_contract()
  kv = contract["known_vector"]
  ts = kv["trusted_setup"]
  ident = cu.CuSetupIdentity(
    program_id=ts["program_id"],
    program_version=ts["program_version"],
    package_hash=bytes([0x11] * 32),
    program_epoch=ts["program_epoch"],
    slot_address=ts["slot_address"],
    text_base=ts["text_base"],
    text_bytes=ts["text_bytes"],
    text_sha256=bytes([0x22] * 32),
    entry_pc=ts["entry_pc"],
  )
  policy_body = kv["policy_body_canonical"].encode()
  import yaml as _yaml

  n1_doc = _yaml.safe_load((repo / "hardware/coral_nexus/configs/cu_c2_n1.yaml").read_text())
  target_caps = cu.canonical_bytes(n1_doc["capabilities"])  # real cu_target
  commit = cu.CuTrustedCommit(
    identity=ident,
    target_name="cu_c2_n1",
    target_capabilities=target_caps,
    policy=policy_body,
    target=n1_doc,
    expected_policy_sha256=kv["policy_sha256_hex"],
  )
  envelope = cu.CuSetupEnvelope(
    identity=ident, body=policy_body, target_caps_sha256=commit.target_caps_sha256
  )
  res.record(
    "vector_envelope_matches_contract",
    envelope.pack().hex() == kv["envelope_hex"]
    and hashlib.sha256(envelope.pack()).hexdigest() == kv["envelope_sha256_hex"],
    {"total_bytes": kv["envelope_total_bytes"]},
  )

  def fresh_session(*, arm: bool = True):
    s = cn_abi.load(library)
    cfg = cn_abi.CnBeginCfg()
    cfg.abi_version = cn_abi.CN_ABI_VERSION
    cfg.tile_count = 1
    cfg.ready_seed = 0
    cfg.inject_fatal_at_tick = -1
    cfg.inject_abort_at_tick = -1
    setup = cn_abi.TrustedProgramSetup(
      program_id=ident.program_id,
      version=ident.program_version,
      package_hash=ident.package_hash,
      program_epoch=ident.program_epoch,
      slot_address=ident.slot_address,
      text_base=ident.text_base,
      text_bytes=ident.text_bytes,
      text_sha256=ident.text_sha256,
      entry_pc=ident.entry_pc,
    )
    s.begin(cfg, [setup])
    transport = cu.CuTransport(s)
    if arm:
      transport.set_transport_only()
    return s, transport

  # ---- (2) positive: genuine negotiation accepted, DUT-anchored readback -------
  s, t = fresh_session()
  try:
    t.bind_commits([commit])
    t.attach([envelope])
    facts = cu.CuTransport.status_facts(t.status())
    res.record(
      "vector_replay_committed",
      facts["envelope_committed"] == 1
      and facts["commitments_bound"] == 1
      and facts["committed"][0]["execution_granted"] == 0
      and facts["execute_grant_supported"] == 0
      and facts["committed"][0]["policy_sha256"] == kv["policy_sha256_hex"]
      and facts["committed"][0]["target_caps_sha256"] == kv["target_caps_sha256_hex"]
      and facts["committed"][0]["provider_caps_sha256"] == kv["provider_caps_sha256_hex"]
      and facts["envelope_active"] == 0
      and facts["v2_setup_handshaken"] == 0,
      facts,
    )
    handshaken = False
    for _ in range(64):
      if s.drive([]) != cu.CN_OK or s.tick() != cu.CN_OK:
        break
      s.collect()
      if int(s.status().setup_committed) >= 1:
        handshaken = True
        break
    facts = cu.CuTransport.status_facts(t.status())
    res.record(
      "trusted_setup_without_installed_text_stays_inactive",
      handshaken
      and facts["v2_setup_handshaken"] >= 1
      and facts["envelope_active"] == 0
      and facts["committed"][0]["slot_resident"] == 0
      and facts["committed"][0]["execution_granted"] == 0,
      {**facts, "ticks": int(s.status().tick_count)},
    )
  finally:
    s.destroy()

  # ---- (3) staged FUTURE requirements (independent target docs) -----------------
  future_docs: list[tuple[str, bytes]] = []
  for target_name in ("cu_c2_n1", "cu_c2_n2", "cu_c2_n3", "cu_c2_n3_rvv"):
    target_path = Path(args.targets_dir) / f"{target_name}.yaml"
    if not target_path.is_file():
      evidence["verdict"] = "INCOMPLETE"
      res.record(f"staged_{target_name}", False, {"missing": str(target_path)})
      continue
    target_doc = _yaml.safe_load(target_path.read_bytes())
    future_caps = cu.canonical_bytes(target_doc["capabilities"])
    future_docs.append((target_name, future_caps))
    future_policy = json.loads(policy_body)
    future_policy["target_sha256"] = target_doc["capabilities_sha256"]
    policy_bytes = cu.canonical_bytes(future_policy)
    typed_commit = cu.CuTrustedCommit(
      ident, target_name, future_caps, policy_bytes, target_doc, hashlib.sha256(policy_bytes).hexdigest()
    )
    s, t = fresh_session()
    try:
      t.bind_commits([typed_commit])
      t.attach(
        [cu.CuSetupEnvelope(ident, body=policy_bytes, target_caps_sha256=typed_commit.target_caps_sha256)]
      )
      st = t.status()
      row = st.committed[0]
      res.record(
        f"staged_{target_name}",
        st.envelope_committed == 1
        and row.execution_granted == 0
        and bytes(row.target_caps_sha256) == typed_commit.target_caps_sha256
        and bytes(row.policy_sha256) == typed_commit.policy_sha256
        and bytes(row.provider_caps_sha256) == bytes(caps.provider_caps_sha256),
        cu.CuTransport.status_facts(st),
      )
    finally:
      s.destroy()
    future_policy["actions"][0]["byte_length"] = 1 << 20
    bad_bytes = cu.canonical_bytes(future_policy)
    try:
      cu.CuTrustedCommit(
        ident, target_name, future_caps, bad_bytes, target_doc, hashlib.sha256(bad_bytes).hexdigest()
      )
    except cu.CnCuError as exc:
      res.record(
        f"refuse_resealed_range_{target_name}", exc.code == "POLICY_TYPED_INVALID", {"error": str(exc)}
      )
    else:
      res.record(f"refuse_resealed_range_{target_name}", False)
  evidence["staged_targets"] = [n for n, _ in future_docs]

  # ---- (4) reject matrix: fresh session each, zero functional side effect -------
  def base_packed(**ident_over: Any) -> bytes:
    i = ident
    if ident_over:
      i = cu.CuSetupIdentity(
        program_id=ident_over.get("program_id", ident.program_id),
        program_version=ident_over.get("program_version", ident.program_version),
        package_hash=ident_over.get("package_hash", ident.package_hash),
        program_epoch=ident_over.get("program_epoch", ident.program_epoch),
        slot_address=ident_over.get("slot_address", ident.slot_address),
        text_base=ident_over.get("text_base", ident.text_base),
        text_bytes=ident_over.get("text_bytes", ident.text_bytes),
        text_sha256=ident_over.get("text_sha256", ident.text_sha256),
        entry_pc=ident_over.get("entry_pc", ident.entry_pc),
      )
    return cu.CuSetupEnvelope(
      identity=i, body=policy_body, target_caps_sha256=commit.target_caps_sha256
    ).pack()

  def reject_case(name: str, env_like: Callable[[], Any], expect: str, *, bind: bool = True):
    s, t = fresh_session()
    try:
      if bind:
        t.bind_commits([commit])
      before = _functional_snapshot(s.status(), cu.CuTransport.status_facts(t.status()))
      detail: dict[str, Any] = {}
      ok = False
      try:
        t.attach([env_like()])
        detail = {"unexpected": "accepted"}
      except cu.CnCuError as exc:
        reason = exc.detail
        detail = {"error": str(exc)}
        ok = reason == expect
      after = _functional_snapshot(s.status(), cu.CuTransport.status_facts(t.status()))
      zero = before == after
      res.record(f"reject_{name}", ok and zero, {**detail, "zero_side_effect": zero})
    finally:
      s.destroy()

  good = base_packed()
  reject_case("truncated", lambda: RawEnvelope(_patch(good, trunc=1)), "TRUNCATED")
  reject_case("envelope_version", lambda: RawEnvelope(_patch(good, version=2)), "VERSION")
  reject_case("class_execute_pending", lambda: RawEnvelope(_patch(good, cls=2)), "CLASS_EXECUTE_PENDING")
  reject_case("class_unknown", lambda: RawEnvelope(_patch(good, cls=9)), "CLASS_UNSUPPORTED")
  for entry_class in (0, 31, 32, 33, 0xFFFF):
    reject_case(
      f"class_{entry_class}", partial(RawEnvelope, _patch(good, cls=entry_class)), "CLASS_UNSUPPORTED"
    )
  reject_case("magic", lambda: RawEnvelope(_patch(good, magic=b"XNCU")), "MAGIC")
  reject_case("flags", lambda: RawEnvelope(_patch(good, flags=1)), "FLAGS")
  reject_case("library_digest", lambda: RawEnvelope(_patch(good, flip=136)), "LIBRARY_DIGEST")
  reject_case("provider_caps_digest", lambda: RawEnvelope(_patch(good, flip=200)), "PROVIDER_CAPS_DIGEST")
  reject_case("target_unbound", lambda: RawEnvelope(_patch(good, flip=232)), "TARGET_UNBOUND")
  reject_case("body_digest", lambda: RawEnvelope(_patch(good, flip=264)), "BODY_DIGEST")
  reject_case("slot", lambda: RawEnvelope(base_packed(slot_address=0x2000)), "SLOT")
  reject_case("generation", lambda: RawEnvelope(base_packed(program_epoch=6)), "GENERATION")
  reject_case("identity", lambda: RawEnvelope(base_packed(program_id=99)), "IDENTITY")
  reject_case("placement", lambda: RawEnvelope(base_packed(text_bytes=65)), "PLACEMENT")
  reject_case("no_bind_unbound", lambda: RawEnvelope(good), "COMMIT_UNBOUND", bind=False)

  # atomicity: [good, bad] rejects the whole table
  s, t = fresh_session()
  try:
    t.bind_commits([commit])
    before = _functional_snapshot(s.status(), cu.CuTransport.status_facts(t.status()))
    detail: dict[str, Any] = {}
    ok = False
    try:
      t.attach([RawEnvelope(good), RawEnvelope(_patch(good, flip=264))])
      detail = {"unexpected": "accepted"}
    except cu.CnCuError as exc:
      detail = {"error": str(exc)}
      ok = "BODY_DIGEST" in str(exc)
    after = _functional_snapshot(s.status(), cu.CuTransport.status_facts(t.status()))
    res.record(
      "reject_atomic_table", ok and before == after, {**detail, "zero_side_effect": before == after}
    )
  finally:
    s.destroy()

  # state cases
  s, t = fresh_session()
  try:
    t.bind_commits([commit])
    t.attach([RawEnvelope(good)])
    try:
      t.attach([RawEnvelope(good)])
      res.record("reject_second_attach", False, {"unexpected": "accepted"})
    except cu.CnCuError as exc:
      res.record("reject_second_attach", "STATE" in str(exc), {"error": str(exc)})
  finally:
    s.destroy()

  s, t = fresh_session()
  try:
    t.bind_commits([commit])
    s.drive([])
    s.tick()
    s.collect()
    try:
      t.attach([RawEnvelope(good)])
      res.record("reject_attach_after_tick", False, {"unexpected": "accepted"})
    except cu.CnCuError as exc:
      res.record("reject_attach_after_tick", "STATE" in str(exc), {"error": str(exc)})
  finally:
    s.destroy()

  s, t = fresh_session()
  try:
    t.bind_commits([commit])
    try:
      t.bind_commits([commit])
      res.record("reject_second_bind", False, {"unexpected": "accepted"})
    except cu.CnCuError as exc:
      res.record("reject_second_bind", "STATE" in str(exc), {"error": str(exc)})
  finally:
    s.destroy()

  # Python commitment constructor negatives (trust hygiene before the receiver)
  s, t = fresh_session()
  try:
    try:
      cu.CuTrustedCommit(
        identity=ident,
        target_name=commit.target_name,
        target_capabilities=commit.target_capabilities,
        policy=policy_body + b" ",
        target=n1_doc,
        expected_policy_sha256=kv["policy_sha256_hex"],
      )
      res.record("bind_refuses_noncanonical_policy", False, {"unexpected": "constructed"})
    except cu.CnCuError as exc:
      res.record("bind_refuses_noncanonical_policy", "CANONICAL" in str(exc), {"error": str(exc)})
    other_target = cu.canonical_bytes({"some": "other"})
    try:
      cu.CuTrustedCommit(
        identity=ident,
        target_name="cu_c2_n1",
        target_capabilities=other_target,
        policy=policy_body,
        target=n1_doc,
        expected_policy_sha256=kv["policy_sha256_hex"],
      )
      res.record("bind_refuses_policy_target_mismatch", False, {"unexpected": "constructed"})
    except cu.CnCuError as exc:
      res.record(
        "bind_refuses_policy_target_mismatch",
        exc.code in ("TARGET_CAPS_MISMATCH", "POLICY_TARGET_MISMATCH"),
        {"error": str(exc)},
      )
  finally:
    s.destroy()

  # receiver re-hash negative: a commitment whose declared digest lies
  s, t = fresh_session()
  try:
    lying = cu.CnCuTrustedCommitC()
    lying.abi_version = cu.CN_CU_ABI_VERSION
    lying.program_id = ident.program_id
    lying.program_version = ident.program_version
    lying.package_hash = (ctypes.c_uint8 * 32).from_buffer_copy(ident.package_hash)
    lying.program_epoch = ident.program_epoch
    lying.slot_address = ident.slot_address
    lying.target_name = commit.target_name.encode("ascii")
    tgt = (ctypes.c_uint8 * len(target_caps)).from_buffer_copy(target_caps)
    pol = (ctypes.c_uint8 * len(policy_body)).from_buffer_copy(policy_body)
    lying.target_capabilities_json = ctypes.cast(tgt, ctypes.POINTER(ctypes.c_uint8))
    lying.target_capabilities_bytes = len(target_caps)
    lying.target_caps_sha256 = (ctypes.c_uint8 * 32)()  # WRONG on purpose
    lying.policy_json = ctypes.cast(pol, ctypes.POINTER(ctypes.c_uint8))
    lying.policy_bytes = len(policy_body)
    lying.policy_sha256 = (ctypes.c_uint8 * 32).from_buffer_copy(commit.policy_sha256)
    rc = int(
      t._bind(s._sim, cu.CN_CU_ABI_VERSION, ctypes.sizeof(cu.CnCuTrustedCommitC), ctypes.byref(lying), 1)
    )
    res.record(
      "bind_rehash_refuses_lying_digest",
      rc == cu.CN_ERR_ABI
      and cu.CuTransport.status_facts(t.status())["last_reject_reason"] == "COMMIT_TARGET_DIGEST"
      and cu.CuTransport.status_facts(t.status())["commitments_bound"] == 0,
      {"rc": rc},
    )
  finally:
    s.destroy()

  # ---- (5) legacy / v2-only library negative (REQUIRED input: fail closed) ---
  legacy = Path(args.legacy_library)
  if not legacy.is_file():
    evidence["verdict"] = "INCOMPLETE"
    res.record("legacy_library_reports_no_cu", False, {"missing": str(legacy)})
  else:
    try:
      legacy_session = cn_abi.load(legacy, verify_hash=False)
      try:
        cu.CuTransport(legacy_session).caps()
        res.record("legacy_library_reports_no_cu", False, {"unexpected": "capability"})
      except cu.CnCuError as exc:
        res.record(
          "legacy_library_reports_no_cu",
          "CU_EXTENSION_UNAVAILABLE" in str(exc),
          {"error": str(exc), "library": str(legacy)},
        )
      evidence["legacy_readback"] = {
        "library": str(legacy),
        "library_sha256": hashlib.sha256(legacy.read_bytes()).hexdigest(),
      }
    except (OSError, cn_abi.CnAbiError) as exc:
      # a REQUIRED input that cannot load is INCOMPLETE, never a pass
      evidence["verdict"] = "INCOMPLETE"
      res.record("legacy_library_reports_no_cu", False, {"load_error": str(exc)})

  # Identical legal CTRL bytes on a normal and a CU-bound session; only the latter must reject.
  from pipeline_validator.cosim import wire as cn_wire

  def _v2_run(with_staging: bool):
    s, t = fresh_session(arm=with_staging)
    try:
      if with_staging:
        t.bind_commits([commit])
        t.attach([envelope])
      setup_ticks = 0
      for _ in range(8):
        assert s.drive([]) == cu.CN_OK
        rc = s.tick()
        assert rc in (cu.CN_OK, 5), rc
        s.collect()
        setup_ticks += 1
        if int(s.status().setup_committed) >= 1:
          break
      plan = cn_wire.pack(
        "TASK_PLAN",
        {
          "launch_generation": 1,
          "root_launch_generation": 1,
          "dispatch_ordinal": 0,
          "task_id": 2,
          "context_handle": 0,
          "txn_id": 41,
          "pool_epoch": 0,
          "pool_version": 0,
        },
      )
      launch_refused_with = None
      launch_accepted = False
      if with_staging:
        rc_drive = s.drive([(0, plan)])
        if rc_drive == cu.CN_ERR_ARGS:
          facts = cu.CuTransport.status_facts(t.status())
          launch_refused_with = facts["last_reject_reason"]
        else:
          rc = s.tick()
          if rc in (cu.CN_OK, 5):
            s.collect()
            launch_accepted = True
      else:
        assert s.drive([(0, plan)]) == cu.CN_OK
        rc = s.tick()
        assert rc in (cu.CN_OK, 5), rc
        s.collect()
        launch_accepted = True
      st = s.status()
      return {
        "setup_ticks_equal": setup_ticks >= 1,
        "setup_ticks": setup_ticks,
        "launch_accepted": launch_accepted,
        "launch_refused_with": launch_refused_with,
        "ticks": int(st.tick_count),
        "proto_err": int(st.proto_err),
        "accepted_beats": int(st.accepted_beats),
      }
    finally:
      s.destroy()

  plain, staged_run = _v2_run(False), _v2_run(True)
  res.record(
    "launch_refused_under_staged_binding",
    plain["launch_accepted"]
    and not staged_run["launch_accepted"]
    and staged_run["launch_refused_with"] == "TRANSPORT_ONLY",
    {"plain": plain, "bound": staged_run},
  )

  # ---- (7) self-consistent tamper: recompute ALL self-reported hashes -------
  # A tampered policy body with every envelope-carried digest recomputed is
  # still rejected: the digests are compared against the SEPARATELY bound
  # commitment, never against the packet's own fields.
  tampered_policy = json.loads(policy_body.decode())
  tampered_policy["frame_bytes"] = 128
  tampered_body = cu.canonical_bytes(tampered_policy)
  assert tampered_body != policy_body
  tampered = bytearray(envelope.pack())
  tampered[304:] = tampered_body
  struct.pack_into("<I", tampered, 8, len(tampered))
  struct.pack_into("<I", tampered, 296, len(tampered_body))
  tampered[264:296] = hashlib.sha256(tampered_body).digest()
  s, t = fresh_session()
  try:
    t.bind_commits([commit])
    try:
      t.attach([RawEnvelope(bytes(tampered))])
      res.record("reject_self_consistent_tamper", False, {"unexpected": "accepted"})
    except cu.CnCuError as exc:
      res.record("reject_self_consistent_tamper", "POLICY_MISMATCH" in str(exc), {"error": str(exc)})
  finally:
    s.destroy()

  # cross-target: another REAL target's digest is equally unbound
  if len(future_docs) > 1:
    _, other_caps = future_docs[1]
    other_env = bytearray(envelope.pack())
    other_env[232:264] = hashlib.sha256(other_caps).digest()
    s, t = fresh_session()
    try:
      t.bind_commits([commit])
      try:
        t.attach([RawEnvelope(bytes(other_env))])
        res.record("reject_cross_target_digest", False, {"unexpected": "accepted"})
      except cu.CnCuError as exc:
        res.record("reject_cross_target_digest", "TARGET_UNBOUND" in str(exc), {"error": str(exc)})
    finally:
      s.destroy()
  else:
    evidence["verdict"] = "INCOMPLETE"
    res.record("reject_cross_target_digest", False, {"missing": "second independent target doc"})

  evidence["cases"] = res.cases
  evidence["failures"] = res.failures
  evidence["scope_gaps"] = contract["scope_gaps"]
  verdict = evidence.get("verdict") or ("PASS" if res.failures == 0 else "FAIL")
  evidence["verdict"] = verdict
  out_path = out_dir / "cu_setup_evidence.json"
  out_path.write_text(json.dumps(evidence, indent=2) + "\n")
  print(f"evidence: {out_path} verdict={verdict} ({res.failures} failures)")
  return 0 if verdict == "PASS" else 1


def main() -> int:
  ap = argparse.ArgumentParser(description=__doc__)
  ap.add_argument("--library", required=True)
  ap.add_argument("--out", required=True)
  ap.add_argument("--repo", default="/repo")
  ap.add_argument(
    "--legacy-library",
    required=True,
    help="REQUIRED: a v2-only/VME/legacy library for the capability-0 readback",
  )
  ap.add_argument(
    "--targets-dir", required=True, help="REQUIRED: dir with independent cu_c2_*.yaml target docs"
  )
  args = ap.parse_args()
  return run(args)


if __name__ == "__main__":
  raise SystemExit(main())
