"""Focused tests for the CN CU capability/setup negotiation (T002, cu_setup_v1).

Three layers, matching the contract:
- pure envelope/contract tests: the byte layout, the pinned known vector, the
  digest chain and the reject-name matrix are checked against
  protocol/cu_setup_v1.json INDEPENDENTLY of any library;
- canonicalization pins: the one canonical JSON rule is byte-pinned (including
  the non-ASCII escaping behaviour shared with the cu_target side);
- receiver tests against the REAL built CU transport library
  (//sim/cabi:libcn_cosim_cu_c2.so via CN_BUILD_CU_TRANSPORT=1). They are
  skipped when the library is not built — they are never simulated.

These tests never stand in for oneTile execution evidence: staging grants
nothing, and no DUT output is claimed here.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import struct
from pathlib import Path

import pytest

from pipeline_validator.cosim import abi as cn_abi, cu_abi as cu

REPO = Path(__file__).resolve().parents[2]
CONTRACT = json.loads(cu.CONTRACT_JSON.read_text())
KV = CONTRACT["known_vector"]
FIELDS = {f["name"]: f for f in CONTRACT["envelope"]["fields"]}


def vector_identity() -> cu.CuSetupIdentity:
  ts = KV["trusted_setup"]
  return cu.CuSetupIdentity(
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


def _n1_doc():
  import yaml

  return yaml.safe_load((REPO / "hardware/coral_nexus/configs/cu_c2_n1.yaml").read_text())


def vector_envelope() -> cu.CuSetupEnvelope:
  return cu.CuSetupEnvelope(
    identity=vector_identity(),
    body=KV["policy_body_canonical"].encode(),
    target_caps_sha256=bytes.fromhex(KV["target_caps_sha256_hex"]),
  )


# ---------------------------------------------------------------------------
# pure: byte layout + pinned known vector (independent oracle reconstruction)
# ---------------------------------------------------------------------------


def test_contract_layout_offsets_are_dense_and_consistent():
  off = 0
  for f in CONTRACT["envelope"]["fields"]:
    assert f["offset"] == off, f["name"]
    off += f["size"] if f["size"] is not None else 0
  assert CONTRACT["envelope"]["header_bytes"] == off == 304
  assert cu.CN_CU_ENVELOPE_HEADER_BYTES == off


def test_known_vector_reconstructed_independently_matches():
  body = KV["policy_body_canonical"].encode()
  ident = vector_identity()
  raw = struct.pack("<4sIIHH", b"CNCU", 1, 304 + len(body), 1, 0)
  raw += struct.pack("<QQ", ident.program_id, ident.program_version)
  raw += ident.package_hash
  raw += struct.pack("<QQQQ", ident.program_epoch, ident.slot_address, ident.text_base, ident.text_bytes)
  raw += ident.text_sha256
  raw += struct.pack("<Q", ident.entry_pc)
  raw += bytes.fromhex(KV["library_identity_sha256_hex"])
  raw += bytes.fromhex(KV["provider_caps_sha256_hex"])
  raw += bytes.fromhex(KV["target_caps_sha256_hex"])
  raw += bytes.fromhex(KV["policy_sha256_hex"])
  raw += struct.pack("<II", len(body), 0)
  raw += body
  assert raw.hex() == KV["envelope_hex"]
  assert hashlib.sha256(raw).hexdigest() == KV["envelope_sha256_hex"]
  assert len(raw) == KV["envelope_total_bytes"]


def test_builder_output_matches_known_vector():
  assert vector_envelope().pack().hex() == KV["envelope_hex"]


def test_digest_chain_is_independently_derived():
  assert cu.expected_library_identity() == bytes.fromhex(KV["library_identity_sha256_hex"])
  assert cu.expected_provider_caps_digest() == bytes.fromhex(KV["provider_caps_sha256_hex"])
  body = KV["policy_body_canonical"].encode()
  assert hashlib.sha256(body).hexdigest() == KV["policy_sha256_hex"]
  policy = json.loads(body)
  assert policy["schema"] == "cn_cu_setup_policy/v1"
  # the policy binds the target requirements digest (Python-validated only;
  # the C receiver never parses the body)
  assert policy["target_sha256"] == KV["target_caps_sha256_hex"]


def test_provider_caps_file_matches_vector_digest():
  caps = json.loads(cu.CAPS_JSON_C2.read_text())
  assert cu.sha256_hex(cu.canonical_bytes(caps)) == KV["provider_caps_sha256_hex"]
  assert set(caps) == set(CONTRACT["provider_caps"]["keys"])
  assert caps["cu_execute_grant"] == 0
  assert caps["supported_entry_classes"] == ["cu_capability_setup"]


def test_reject_matrix_names_match_module():
  matrix = {r["reason"] for r in CONTRACT["reject_matrix"]}
  assert matrix == set(cu.REJECT_NAMES.values())
  codes = {r["code"] for r in CONTRACT["reject_matrix"]}
  assert codes == set(cu.REJECT_NAMES.keys())


# ---------------------------------------------------------------------------
# pure: canonicalization pins
# ---------------------------------------------------------------------------


def test_canonical_rule_is_sorted_compact_and_ascii_escaped():
  # the authority rule (protocol/cu_target_v1.yaml): json.dumps(sort_keys,
  # separators=(",",":")) with default ensure_ascii=True
  assert cu.canonical_bytes({"b": 1, "a": 2}) == b'{"a":2,"b":1}'
  assert cu.canonical_bytes({"k": "é"}) == b'{"k":"\\u00e9"}'
  assert cu.canonical_bytes({"n": [1, {"z": 0, "a": 1}]}) == b'{"n":[1,{"a":1,"z":0}]}'


def test_envelope_builder_rejects_noncanonical_and_malformed():
  ident = vector_identity()
  with pytest.raises(cu.CnCuError, match="BODY_NOT_CANONICAL"):
    cu.CuSetupEnvelope(identity=ident, body=b'{"a": 1}', target_caps_sha256=bytes(32))
  with pytest.raises(json.JSONDecodeError):
    cu.CuSetupEnvelope(identity=ident, body=b"not json", target_caps_sha256=bytes(32))
  with pytest.raises(cu.CnCuError, match="CLASS_UNKNOWN"):
    cu.CuSetupEnvelope(
      identity=ident, body=KV["policy_body_canonical"].encode(), entry_class=9, target_caps_sha256=bytes(32)
    )
  with pytest.raises(cu.CnCuError, match="TARGET_CAPS_FIELD"):
    cu.CuSetupEnvelope(
      identity=ident, body=KV["policy_body_canonical"].encode(), target_caps_sha256=bytes(31)
    )
  with pytest.raises(cu.CnCuError, match="LIBRARY_IDENTITY_FIELD"):
    cu.CuSetupEnvelope(
      identity=ident,
      body=KV["policy_body_canonical"].encode(),
      target_caps_sha256=bytes(32),
      expected_library_identity=bytes(63),
    )


def test_pending_execute_class_is_buildable_only_to_prove_rejection():
  # class 2 ("uce") can be BUILT; only the receiver must refuse it
  env = cu.CuSetupEnvelope(
    identity=vector_identity(),
    body=KV["policy_body_canonical"].encode(),
    entry_class=cu.CN_CU_CLASS_UCE_EXECUTE,
    target_caps_sha256=bytes.fromhex(KV["target_caps_sha256_hex"]),
  )
  assert struct.unpack_from("<H", env.pack(), FIELDS["entry_class"]["offset"])[0] == 2


def test_commitment_constructor_enforces_policy_target_binding():
  ident = vector_identity()
  doc = _n1_doc()
  caps = cu.canonical_bytes(doc["capabilities"])
  policy = KV["policy_body_canonical"].encode()  # bound to cu_c2_n1 by the vector
  commit = cu.CuTrustedCommit(
    identity=ident,
    target_name="cu_c2_n1",
    target_capabilities=caps,
    policy=policy,
    target=doc,
    expected_policy_sha256=KV["policy_sha256_hex"],
  )
  assert commit.target_caps_sha256 == bytes.fromhex(KV["target_caps_sha256_hex"])
  # missing required independent digest: refused (no self-hash fallback)
  with pytest.raises(TypeError):
    cu.CuTrustedCommit(
      identity=ident, target_name="cu_c2_n1", target_capabilities=caps, policy=policy, target=doc
    )
  # target doc whose capabilities differ from the supplied bytes: refused
  # (policy is bound to the substituted caps so the earlier identity check
  # passes and the doc/caps consistency check is what fires)
  other_caps = cu.canonical_bytes({"other": True})
  other_policy = cu.canonical_bytes(
    {
      "actions": [],
      "bindings": [],
      "events": [{"after": []}],
      "frame_bytes": 64,
      "schema": "cn_cu_setup_policy/v1",
      "target_sha256": cu.sha256_hex(other_caps),
      "task_pairs": 0,
    }
  )
  with pytest.raises(cu.CnCuError, match="TARGET_CAPS_MISMATCH"):
    cu.CuTrustedCommit(
      identity=ident,
      target_name="cu_c2_n1",
      target_capabilities=other_caps,
      policy=other_policy,
      target=doc,
      expected_policy_sha256=cu.sha256_hex(other_policy),
    )
  # policy bound to a different target: refused before the validator runs
  with pytest.raises(cu.CnCuError, match="POLICY_TARGET_MISMATCH"):
    cu.CuTrustedCommit(
      identity=ident,
      target_name="cu_c2_n1",
      target_capabilities=caps,
      policy=cu.canonical_bytes(
        {
          "actions": [],
          "bindings": [],
          "events": [{"after": []}],
          "frame_bytes": 64,
          "schema": "cn_cu_setup_policy/v1",
          "target_sha256": cu.sha256_hex(cu.canonical_bytes({"other": True})),
          "task_pairs": 0,
        }
      ),
      target=doc,
      expected_policy_sha256=cu.sha256_hex(policy),
    )
  # non-canonical caps bytes: refused
  with pytest.raises(cu.CnCuError, match="COMMIT_NOT_CANONICAL"):
    cu.CuTrustedCommit(
      identity=ident,
      target_name="cu_c2_n1",
      target_capabilities=caps + b" ",
      policy=policy,
      target=doc,
      expected_policy_sha256=cu.sha256_hex(policy),
    )
  # name/doc disagreement: refused
  with pytest.raises(cu.CnCuError, match="TARGET_NAME_MISMATCH"):
    cu.CuTrustedCommit(
      identity=ident,
      target_name="cu_c2_n3",
      target_capabilities=caps,
      policy=policy,
      target=doc,
      expected_policy_sha256=cu.sha256_hex(policy),
    )


def test_provider_caps_from_struct_maps_the_contract_shape():
  caps_file = json.loads(cu.CAPS_JSON_C2.read_text())
  struct_like = cu.CnCuCaps()
  struct_like.context_count = caps_file["context_count"]
  struct_like.cu_execute_grant = caps_file["cu_execute_grant"]
  struct_like.cu_transport_version = caps_file["cu_transport_version"]
  struct_like.envelope_max_bytes = caps_file["envelope_max_bytes"]
  struct_like.max_envelopes = caps_file["max_envelopes"]
  struct_like.numeric_profile_id = caps_file["numeric_profile_id"].encode()
  struct_like.physical_instance_count = caps_file["physical_instance_count"]
  struct_like.session_abi_version = caps_file["session_abi_version"]
  struct_like.supported_entry_class_mask = 0x2
  struct_like.tile_count = caps_file["tile_count"]
  struct_like.vme_ext_version = caps_file["vme_ext_version"]
  assert cu.provider_caps_from_struct(struct_like) == caps_file
  assert (
    hashlib.sha256(cu.canonical_bytes(cu.provider_caps_from_struct(struct_like))).hexdigest()
    == KV["provider_caps_sha256_hex"]
  )


# ---------------------------------------------------------------------------
# receiver tests (real library only; skipped when not built)
# ---------------------------------------------------------------------------

cu_library = cu.find_cu_library()
requires_lib = pytest.mark.skipif(cu_library is None, reason="CU transport library not built")


def _fresh(library: Path, *, arm: bool = True):
  session = cn_abi.load(library)
  cfg = cn_abi.CnBeginCfg()
  cfg.abi_version = cn_abi.CN_ABI_VERSION
  cfg.tile_count = 1
  cfg.ready_seed = 0
  cfg.inject_fatal_at_tick = -1
  cfg.inject_abort_at_tick = -1
  ident = vector_identity()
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
  session.begin(cfg, [setup])
  transport = cu.CuTransport(session)
  if arm:
    transport.set_transport_only()
  return session, transport


@requires_lib
def test_cannot_arm_or_bind_over_an_existing_pre_edge_drive():
  from pipeline_validator.cosim import wire

  session, transport = _fresh(cu_library, arm=False)
  try:
    commit, _ = _commit_and_envelope()
    plan = wire.pack(
      "TASK_PLAN",
      {
        "launch_generation": 1,
        "root_launch_generation": 1,
        "dispatch_ordinal": 0,
        "task_id": 1,
        "context_handle": 0,
        "txn_id": 1,
        "pool_epoch": 0,
        "pool_version": 0,
      },
    )
    assert session.drive([(0, plan)]) == cu.CN_OK
    assert int(session.status().tick_count) == 0
    with pytest.raises(cu.CnCuError, match="CU_ARM_REFUSED"):
      transport.set_transport_only()
    with pytest.raises(cu.CnCuError, match="TRANSPORT_ONLY"):
      transport.bind_commits([commit])
    facts = transport.status()
    assert facts.commitments_bound == facts.envelope_committed == facts.transport_only_armed == 0
  finally:
    session.destroy()


def _commit_and_envelope():
  ident = vector_identity()
  doc = _n1_doc()
  caps = cu.canonical_bytes(doc["capabilities"])
  policy = KV["policy_body_canonical"].encode()
  commit = cu.CuTrustedCommit(
    identity=ident,
    target_name="cu_c2_n1",
    target_capabilities=caps,
    policy=policy,
    target=doc,
    expected_policy_sha256=KV["policy_sha256_hex"],
  )
  env = cu.CuSetupEnvelope(identity=ident, body=policy, target_caps_sha256=commit.target_caps_sha256)
  return commit, env


def test_v2_only_stub_library_reports_no_capability():
  if not cn_abi.DEFAULT_STUB.is_file():
    pytest.skip("stub library not built")
  try:
    session = cn_abi.load(cn_abi.DEFAULT_STUB, verify_hash=False)
  except cn_abi.CnAbiError as exc:
    pytest.skip(f"container-built library cannot load on this host: {exc}")
  with pytest.raises(cu.CnCuError, match="CU_EXTENSION_UNAVAILABLE"):
    cu.CuTransport(session).caps()


@requires_lib
def test_negotiation_identity_and_caps_chain():
  session = cn_abi.load(cu_library)
  t = cu.CuTransport(session)
  caps, identity = t.negotiate()
  assert identity == cu.sha256_hex(cu.PROTOCOL_YAML.read_bytes()) + cu.sha256_hex(
    cu.CONTRACT_JSON.read_bytes()
  )
  assert int(caps.cu_execute_grant) == 0
  assert int(caps.context_count) == 2
  assert int(caps.physical_instance_count) == 1
  assert int(caps.supported_entry_class_mask) == 2
  assert bytes(caps.provider_caps_sha256) == bytes.fromhex(KV["provider_caps_sha256_hex"])
  session.destroy()


@requires_lib
def test_version_size_canaries_write_nothing():
  session = cn_abi.load(cu_library)
  t = cu.CuTransport(session)
  with pytest.raises(cu.CnCuError, match="CU_OUTPUT_TOO_SMALL"):
    t.caps(out_caps_bytes=ctypes.sizeof(cu.CnCuCaps) - 1)
  with pytest.raises(cu.CnCuError, match="CU_OUTPUT_TOO_SMALL"):
    t.caps(out_hash_bytes=64)
  with pytest.raises(cu.CnCuError, match="CU_VERSION_MISMATCH"):
    t.caps(expected_abi_version=2)
  session.destroy()


@requires_lib
def test_positive_vector_replay_and_dut_anchor():
  s, t = _fresh(cu_library)
  try:
    commit, env = _commit_and_envelope()
    t.bind_commits([commit])
    t.attach([env])
    facts = cu.CuTransport.status_facts(t.status())
    assert facts["envelope_committed"] == 1
    assert facts["commitments_bound"] == 1
    assert facts["committed"][0]["execution_granted"] == 0
    assert facts["committed"][0]["policy_sha256"] == KV["policy_sha256_hex"]
    assert facts["committed"][0]["target_caps_sha256"] == KV["target_caps_sha256_hex"]
    assert facts["committed"][0]["provider_caps_sha256"] == KV["provider_caps_sha256_hex"]
    assert facts["transport_only_armed"] == 1  # mandatory guard armed by bind
    assert facts["envelope_active"] == 0  # DUT slot facts absent pre-install
    assert facts["v2_setup_handshaken"] == 0
    for _ in range(64):
      assert s.drive([]) == cu.CN_OK
      rc = s.tick()
      assert rc in (cu.CN_OK, cn_abi.CN_ERR_FATAL_DUT)
      s.collect()
      if int(s.status().setup_committed) >= 1:
        break
    facts = cu.CuTransport.status_facts(t.status())
    assert facts["v2_setup_handshaken"] >= 1  # handshake mirror (not readiness)
    # without an installed matching program the slot facts stay absent:
    # active requires the REAL resident/ready slot, never a host count
    assert facts["committed"][0]["slot_identity_match"] == 0
    assert facts["committed"][0]["envelope_active"] == 0
    assert facts["committed"][0]["execution_granted"] == 0  # still no grant
  finally:
    s.destroy()


def test_typed_commit_constructor_runs_the_validator():
  """The ordinary bind API refuses a re-sealed invalid policy (typed mode)."""
  import yaml

  doc = yaml.safe_load((REPO / "hardware/coral_nexus/configs/cu_c2_n3.yaml").read_text())
  caps = cu.canonical_bytes(doc["capabilities"])
  policy = {
    "actions": [
      {
        "binding": 0,
        "byte_length": 32,
        "carrier": "static_index",
        "direction": "l2_to_frame",
        "event": 0,
        "frame_offset": 0,
        "kind": "move",
        "l2_offset": 0,
      }
    ],
    "bindings": [{"access": "r", "byte_length": 64, "name": "X"}],
    "events": [{"after": []}],
    "frame_bytes": 64,
    "schema": "cn_cu_setup_policy/v1",
    "target_sha256": hashlib.sha256(caps).hexdigest(),
    "task_pairs": 0,
  }
  good = cu.CuTrustedCommit(
    identity=vector_identity(),
    target_name="cu_c2_n3",
    target_capabilities=caps,
    policy=cu.canonical_bytes(policy),
    target=doc,
    expected_policy_sha256=cu.sha256_hex(cu.canonical_bytes(policy)),
  )
  assert good.policy_sha256 == hashlib.sha256(cu.canonical_bytes(policy)).digest()
  # range violation re-sealed through the SAME constructor: refused
  bad = dict(policy)
  bad["actions"] = [dict(policy["actions"][0], byte_length=1 << 20)]
  with pytest.raises(cu.CnCuError, match="POLICY_TYPED_INVALID"):
    cu.CuTrustedCommit(
      identity=vector_identity(),
      target_name="cu_c2_n3",
      target_capabilities=caps,
      policy=cu.canonical_bytes(bad),
      target=doc,
      expected_policy_sha256=cu.sha256_hex(cu.canonical_bytes(bad)),
    )
  # tampered target doc (not the independently generated one): refused
  # (the constructor's own doc/caps consistency fires before the validator)
  with pytest.raises(cu.CnCuError, match=r"TARGET_CAPS_MISMATCH|POLICY_TYPED_INVALID"):
    cu.CuTrustedCommit(
      identity=vector_identity(),
      target_name="cu_c2_n3",
      target_capabilities=caps,
      policy=cu.canonical_bytes(policy),
      target={**doc, "name": "cu_c2_n3", "capabilities": dict(doc["capabilities"], tile_count=4)},
      expected_policy_sha256=cu.sha256_hex(cu.canonical_bytes(policy)),
    )


@requires_lib
@pytest.mark.parametrize(
  "name,mutate,expect",
  [
    ("truncated", lambda b: b[:-1], "TRUNCATED"),
    ("version", lambda b: b[:4] + struct.pack("<I", 2) + b[8:], "VERSION"),
    ("class_pending", lambda b: b[:12] + struct.pack("<H", 2) + b[14:], "CLASS_EXECUTE_PENDING"),
    ("class_unknown", lambda b: b[:12] + struct.pack("<H", 9) + b[14:], "CLASS_UNSUPPORTED"),
    ("class_above_mask_width", lambda b: b[:12] + struct.pack("<H", 33) + b[14:], "CLASS_UNSUPPORTED"),
    ("magic", lambda b: b"XNCU" + b[4:], "MAGIC"),
    ("flags", lambda b: b[:14] + struct.pack("<H", 1) + b[16:], "FLAGS"),
    ("library_digest", lambda b: b[:136] + bytes([b[136] ^ 1]) + b[137:], "LIBRARY_DIGEST"),
    ("provider_caps", lambda b: b[:200] + bytes([b[200] ^ 1]) + b[201:], "PROVIDER_CAPS_DIGEST"),
    ("target_unbound", lambda b: b[:232] + bytes([b[232] ^ 1]) + b[233:], "TARGET_UNBOUND"),
    ("body_digest", lambda b: b[:264] + bytes([b[264] ^ 1]) + b[265:], "BODY_DIGEST"),
    ("slot", lambda b: b[:72] + struct.pack("<Q", 0x2000) + b[80:], "SLOT"),
    ("generation", lambda b: b[:64] + struct.pack("<Q", 6) + b[72:], "GENERATION"),
    ("identity", lambda b: b[:16] + struct.pack("<Q", 99) + b[24:], "IDENTITY"),
    ("placement", lambda b: b[:88] + struct.pack("<Q", 65) + b[96:], "PLACEMENT"),
  ],
)
def test_reject_matrix_zero_side_effect(name, mutate, expect):
  s, t = _fresh(cu_library)
  try:
    commit, env = _commit_and_envelope()
    t.bind_commits([commit])
    before = cu.CuTransport.status_facts(t.status())
    v2_before = s.status()

    class Mutated:
      def pack(self):
        return mutate(env.pack())

    with pytest.raises(cu.CnCuError) as ei:
      t.attach([Mutated()])
    assert expect in str(ei.value)
    after = cu.CuTransport.status_facts(t.status())
    v2_after = s.status()
    assert before["commitments_bound"] == after["commitments_bound"]
    assert after["envelope_committed"] == 0
    assert after["commitments_bound"] == 1
    assert int(v2_before.tick_count) == int(v2_after.tick_count) == 0
    assert int(v2_before.posedge_count) == int(v2_after.posedge_count)
    assert int(v2_before.setup_committed) == int(v2_after.setup_committed)
  finally:
    s.destroy()


@requires_lib
def test_attach_without_bind_is_unbound():
  s, t = _fresh(cu_library)
  try:
    _, env = _commit_and_envelope()
    with pytest.raises(cu.CnCuError, match="COMMIT_UNBOUND"):
      t.attach([env])
  finally:
    s.destroy()


@requires_lib
def test_atomic_table_reject_leaves_nothing_committed():
  s, t = _fresh(cu_library)
  try:
    commit, env = _commit_and_envelope()
    t.bind_commits([commit])
    good = env.pack()
    bad = good[:264] + bytes([good[264] ^ 1]) + good[265:]

    class Raw:
      def __init__(self, b):
        self._b = b

      def pack(self):
        return self._b

    with pytest.raises(cu.CnCuError, match="BODY_DIGEST"):
      t.attach([Raw(good), Raw(bad)])
    assert cu.CuTransport.status_facts(t.status())["envelope_committed"] == 0
  finally:
    s.destroy()


@requires_lib
def test_state_rejects_second_attach_and_after_tick():
  s, t = _fresh(cu_library)
  try:
    commit, env = _commit_and_envelope()
    t.bind_commits([commit])
    t.attach([env])
    with pytest.raises(cu.CnCuError, match="CU_ATTACH_STATE"):
      t.attach([env])
  finally:
    s.destroy()
  s, t = _fresh(cu_library)
  try:
    commit, env = _commit_and_envelope()
    t.bind_commits([commit])
    s.drive([])
    s.tick()
    s.collect()
    with pytest.raises(cu.CnCuError, match="CU_ATTACH_STATE"):
      t.attach([env])
  finally:
    s.destroy()


@requires_lib
def test_bind_rehash_refuses_lying_digest():
  s, t = _fresh(cu_library)
  try:
    commit, _ = _commit_and_envelope()
    ident = vector_identity()
    lying = cu.CnCuTrustedCommitC()
    lying.abi_version = cu.CN_CU_ABI_VERSION
    lying.program_id = ident.program_id
    lying.program_version = ident.program_version
    lying.package_hash = (ctypes.c_uint8 * 32).from_buffer_copy(ident.package_hash)
    lying.program_epoch = ident.program_epoch
    lying.slot_address = ident.slot_address
    lying.target_name = b"lying"
    tgt = (ctypes.c_uint8 * len(commit.target_capabilities)).from_buffer_copy(commit.target_capabilities)
    pol = (ctypes.c_uint8 * len(commit.policy)).from_buffer_copy(commit.policy)
    lying.target_capabilities_json = ctypes.cast(tgt, ctypes.POINTER(ctypes.c_uint8))
    lying.target_capabilities_bytes = len(commit.target_capabilities)
    lying.target_caps_sha256 = (ctypes.c_uint8 * 32)()  # zero: a lie
    lying.policy_json = ctypes.cast(pol, ctypes.POINTER(ctypes.c_uint8))
    lying.policy_bytes = len(commit.policy)
    lying.policy_sha256 = (ctypes.c_uint8 * 32).from_buffer_copy(commit.policy_sha256)
    rc = int(
      t._bind(s._sim, cu.CN_CU_ABI_VERSION, ctypes.sizeof(cu.CnCuTrustedCommitC), ctypes.byref(lying), 1)
    )
    assert rc == cu.CN_ERR_ABI
    assert cu.CuTransport.status_facts(t.status())["commitments_bound"] == 0
  finally:
    s.destroy()


def test_decode_identity129_matches_c_layout():
  """Regression: the identity decode must yield EXACTLY the 128 hex chars the
  C side writes (byte 128 is the NUL terminator, never part of the identity)."""
  import ctypes

  exp = KV["library_identity_sha256_hex"]
  assert len(exp) == 128
  buf = (ctypes.c_uint8 * 129)()
  for i, ch in enumerate(exp.encode()):
    buf[i] = ch
  buf[128] = 0  # NUL terminator
  assert cu.decode_identity129(buf) == exp
  # unterminated buffer: refused
  buf[128] = 0x41
  with pytest.raises(cu.CnCuError, match="CU_HASH_UNTERMINATED"):
    cu.decode_identity129(buf)
  # non-hex content: refused
  buf[0] = ord("z")
  buf[128] = 0
  with pytest.raises(cu.CnCuError, match="CU_HASH_MALFORMED"):
    cu.decode_identity129(buf)
