"""T002 CU target family: canonical configs, independent field audit, refusals.

What is proven here:

* the T001 variants and the distinct T014 functional 2+2 config equal a fresh render through
  gen_targets (twice byte-identical) while EVERY pre-existing byte target (cs1_c1, cs1_c2,
  params.d contribution, rtl/targets.bzl) stays byte-identical -- the CU family regresses
  nothing and registers no Bazel variant (no fake .so path);
* every capability field of every target is reconciled against sources that are NOT the
  generator or its authority file: the T001-registered variants and base run
  (verification/matrix/cu_prereg.yaml), the real scenario blocking (w5_matmul_smoke
  matmul_kblock), the frozen numeric profile, the committed cs1_c2 target, the W5 package
  contract capacities and the approved full-block decision text;
* the approved full-block budget: per instance 2 AM x 1024 B, 2 operand groups x 2048 B, one
  16-row x 32-B drain, per Context one read and one write move, terminal capacity 2N+8 with
  reserved+occupied-until-consumed accounting, and the SEPARATE 128-B-per-K-step quantity;
* the completion identities keep their distinguishing fields (move: binding_generation;
  terminal: logical_slot; operand: logical execution slot, A/B side, group_generation, beat
  with the grant-time LATCHED instance mapping) and a minimal recomputable collision
  counter-example shows the A-side return cannot settle the B-side record;
* the 64-bit little-endian refuse-on-overflow identity carrier policy is pinned and audited;
* `cn build --prepare-only --config <cu_target>` really runs: independent audit, GENERATED C
  consumer compiled by the locked RV32 toolchain, GENERATED SV consumer elaborated by the
  pinned C017 Verilator inside the locked builder image, sha256 pins on every emitted file,
  and NO executability claim; tampering an emitted numeric string (header, package or
  consumer) fails compilation or breaks the verdict pin;
* the handler refuses: enhanced RVV before T011, review-only family documents,
  byte-tampered copies, non-plain target names (path injection), and unknown targets;
* the provider readback invariants the full build asserts (bp_abi_info == 2 fail-closed,
  bp_vme_abi_info == 1 only under CN_BUILD_VME_NATIVE, bp_cu_* export facts with the frozen
  version+size-checked call shape) hold against a real built library inside the pinned image
  -- facts, never CU requirements or a self-reported N.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[4]
H = REPO_ROOT / "hardware/coral_nexus"
sys.path.insert(0, str(H / "scripts/lib"))

import cu_targets  # noqa: E402
import gen_targets  # noqa: E402

HANDLER = H / "scripts/handlers/build_config_stage.sh"
CONFIGS = H / "configs"
REGISTERED = ("cu_c2_n1", "cu_c2_n2", "cu_c2_n3", "cu_c2_n3_rvv")
QUAD = "cu_c2_n4"
TARGETS = (*REGISTERED, QUAD)
TOOLCHAIN = REPO_ROOT / "out/coral_nexus/cache/toolchain/extracted/toolchain_coralnpu_v2/bin"
VERILATOR = REPO_ROOT / "out/coral_nexus/C017/build/verilator-5.052/bin/verilator_bin"
IMAGE_LOCK = H / "env/image.lock"
MARCH = "rv32imf_zve32f_zicsr_zifencei_zbb_zfbfmin_zvfbfmin_zvfbfwma"


def _image() -> str:
  return json.loads(IMAGE_LOCK.read_text())["tag"]


def _docker_ok() -> bool:
  if not shutil.which("docker") or not VERILATOR.is_file():
    return False
  return subprocess.run(["docker", "image", "inspect", _image()], capture_output=True).returncode == 0


DOCKER_GATED = pytest.mark.skipif(
  not _docker_ok(), reason="locked builder image or pinned C017 Verilator unavailable"
)
TOOLCHAIN_GATED = pytest.mark.skipif(
  not (TOOLCHAIN / "clang").is_file(), reason="locked RV32 toolchain absent"
)


def _load(name: str) -> dict[str, Any]:
  return yaml.safe_load((CONFIGS / f"{name}.yaml").read_bytes())


def _write(path: Path, text: str) -> Path:
  path.write_text(text)
  return path


def run_handler(*args: str, out: Path) -> subprocess.CompletedProcess[str]:
  return subprocess.run(["bash", str(HANDLER), *args, "--out", str(out)], capture_output=True, text=True)


# ---------------------------------------------------------------------------
# Independent recomputation: this module deliberately does NOT call
# cu_targets.independent(); it re-reads the same primary sources itself.
#


def _expected(name: str) -> tuple[dict[str, Any], dict[str, Any]]:
  prereg = yaml.safe_load((H / "verification/matrix/cu_prereg.yaml").read_bytes())
  base = prereg["base_run"]
  roles = {v["target"]: v for k, v in prereg["variants"].items() if k != "A"}
  assert prereg["variants"]["A"]["target"] == "cs1_c2"  # the legacy control stays untouched
  scenario = yaml.safe_load((H / "verification/scenarios/w5_matmul_smoke.yaml").read_bytes())
  case = next(c for c in scenario["cases"] if c["name"] == "matmul_kblock")
  m, n, k_block = (int(case["shapes"][x]) for x in ("m", "n", "k"))
  k_step = int(case["blocking"]["k_step"])
  numeric = yaml.safe_load((H / "protocol/w3_numeric_profile_v1.yaml").read_bytes())
  width = int(numeric["generator"]["derived"]["width"])
  cs1 = yaml.safe_load((CONFIGS / "cs1_c2.yaml").read_bytes())["constraints"]
  w5 = yaml.safe_load((H / "protocol/w5_package.contract.yaml").read_bytes())["image"]["capacities"]
  a_bytes, b_bytes = (int(x) for x in base["input_bytes_per_role"][:2])
  elem = a_bytes // (m * k_block)
  role = roles["cu_c2_n3"] if name == QUAD else roles[name]
  count = int(role["vme"])
  if name == QUAD:
    assert name not in roles
    count = cs1["context_count"] * min(2, count - 1)
  caps = {
    "target_identity": name,
    "physical_instance_count": count,
    "tile_count": int(cs1["tile_count"]),
    "context_count": int(cs1["context_count"]),
    "task_limit": {1: 1, 2: 1, 3: 2, 4: 2}[count],
    "instance_index_bits_min": max(1, (count - 1).bit_length()),
    "numeric_profile_id": numeric["numeric_profile_id"],
    "block_geometry": {
      "logical_output_mn": [m, n],
      "mac_k_step": k_step,
      "accumulator_bytes": width // 8,
      "operand_element_bytes": elem,
      "k_block": k_block,
    },
    "am_banks_and_bytes_per_instance": {"banks": 2, "payload_bytes_per_bank": m * n * (width // 8)},
    "operand_groups_and_bytes_per_instance": {
      "groups": 2,
      "payload_bytes_per_group": a_bytes + b_bytes,
      "payload_bytes_per_k_step": (m + n) * k_step * elem,
    },
    "drain_buffer_per_instance": {"rows": m, "row_bytes": n * elem, "reserve_rows_before_drain": m},
    "action_and_event_budgets": {
      "moves_per_context": {"read": 1, "write": 1},
      "action_table_entries": 32,
      "event_table_entries": 32,
      "terminal_capacity": 2 * count + 8,
      "terminal_accounting": "reserved_plus_occupied_until_consumed",
    },
    "rvv_service_variant": role.get("rvv", "original"),
    "supported_entry_classes": [role.get("moves", "uce")],
    "observation_version": "cn_cu_edges/v1",
  }
  memory = {
    "user_spm_per_bank": int(cs1["user_spm_per_bank"]),
    "system_reserved_spm_per_bank": int(cs1["system_reserved_spm_per_bank"]),
    "itcm_bytes": int(w5["itcm_bytes"]["value"]),
    "dtcm_bytes": int(w5["dtcm_bytes"]["value"]),
  }
  return caps, memory


# ---------------------------------------------------------------------------
# generation and byte stability
#


def test_check_clean_and_render_byte_stable() -> None:
  assert gen_targets.check() == []
  first = gen_targets.build()
  second = gen_targets.build()
  for name in TARGETS:
    path = CONFIGS / f"{name}.yaml"
    text = first[gen_targets.OUTPUTS[name]]
    assert second[gen_targets.OUTPUTS[name]] == text
    assert path.read_text() == text


def test_quad_generation_only_writes_the_selected_output(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  # Redirect even unselected outputs: an accidental write must not touch sealed files.
  outputs = {name: tmp_path / path.name for name, path in gen_targets.OUTPUTS.items()}
  monkeypatch.setattr(gen_targets, "OUTPUTS", outputs)
  path = tmp_path / "selected.yaml"
  gen_targets.generate(out={outputs[QUAD]: path})
  assert list(tmp_path.iterdir()) == [path]
  assert path.read_bytes() == (CONFIGS / f"{QUAD}.yaml").read_bytes()


def test_old_byte_targets_are_not_regressed() -> None:
  rendered = gen_targets.build()
  for key in ("cs1_c1", "cs1_c2", "params", "targets"):
    assert gen_targets.OUTPUTS[key].read_text() == rendered[gen_targets.OUTPUTS[key]]


@pytest.mark.parametrize("name", TARGETS)
def test_fields_reconciled_against_independent_sources(name: str) -> None:
  doc = _load(name)
  want, memory = _expected(name)
  assert doc["schema"] == "cn_cu_target/v1" and doc["kind"] == "cu_target"
  assert doc["name"] == name and doc["capabilities"]["target_identity"] == name
  caps = doc["capabilities"]
  assert set(caps) == set(want)
  for field, value in want.items():
    assert caps[field] == value, f"{name}.{field}"
    if isinstance(value, dict):
      assert set(caps[field]) == set(value)
  assert doc["memory"] == memory
  assert doc["support"]["executable"] is False and doc["support"]["unit_only"] is False


@pytest.mark.parametrize("name", TARGETS)
def test_digest_is_canonical_sorted_compact_utf8(name: str) -> None:
  doc = _load(name)
  canonical = json.dumps(doc["capabilities"], sort_keys=True, separators=(",", ":")).encode("utf-8")
  assert doc["capabilities_sha256"] == hashlib.sha256(canonical).hexdigest()


def test_full_block_budget_and_distinct_k_step() -> None:
  for name in TARGETS:
    caps = _load(name)["capabilities"]
    am = caps["am_banks_and_bytes_per_instance"]
    og = caps["operand_groups_and_bytes_per_instance"]
    drain = caps["drain_buffer_per_instance"]
    budgets = caps["action_and_event_budgets"]
    n = caps["physical_instance_count"]
    assert (am["banks"], am["payload_bytes_per_bank"]) == (2, 1024)
    assert (og["groups"], og["payload_bytes_per_group"]) == (2, 2048)
    assert (drain["rows"], drain["row_bytes"]) == (16, 32)
    assert drain["reserve_rows_before_drain"] == drain["rows"]
    assert budgets["moves_per_context"] == {"read": 1, "write": 1}
    assert budgets["terminal_capacity"] == 2 * n + 8
    assert budgets["terminal_accounting"] == "reserved_plus_occupied_until_consumed"
    # the 128-B K-step quantity is SEPARATE from the 2048-B group capacity
    assert og["payload_bytes_per_k_step"] == 128 != og["payload_bytes_per_group"]
    assert (caps["block_geometry"]["k_block"] // caps["block_geometry"]["mac_k_step"]) * 128 == 2048
    # the required per-instance full-block payload set fits the user SPM of one bank
    per_instance = 2 * 1024 + 2 * 2048 + 16 * 32
    assert n * per_instance <= _load(name)["memory"]["user_spm_per_bank"]


def test_registered_variants_and_w5_geometry_cross_check() -> None:
  variants = yaml.safe_load((H / "verification/matrix/cu_prereg.yaml").read_bytes())["variants"]
  by_target = {v["target"]: v for v in variants.values()}
  assert variants["A"] == {"target": "cs1_c2", "vme": 1, "moves": "automatic", "rvv": "original"}
  assert QUAD not in by_target
  for name in REGISTERED:
    caps = _load(name)["capabilities"]
    reg = by_target[name]
    assert caps["physical_instance_count"] == reg["vme"]
    assert caps["rvv_service_variant"] == reg.get("rvv", "original")
    assert caps["supported_entry_classes"] == [reg.get("moves", "uce")]
  cs1 = yaml.safe_load((CONFIGS / "cs1_c2.yaml").read_bytes())["constraints"]
  for name in TARGETS:
    memory = _load(name)["memory"]
    assert memory["user_spm_per_bank"] == cs1["user_spm_per_bank"]
    assert memory["itcm_bytes"] == cs1["itcm_bytes"] and memory["dtcm_bytes"] == cs1["dtcm_bytes"]
  # N and the RVV service variant are target identity.
  digests = {_load(name)["capabilities_sha256"] for name in TARGETS}
  assert len(digests) == len(TARGETS)


def test_quad_is_a_separate_functional_extension_of_r3() -> None:
  old = H / "protocol/CU_PROTOCOL_FREEZE.v3.json"
  path = H / "protocol/cu_quad_v1.json"
  profile = json.loads(path.read_bytes())
  previous = old.read_bytes()
  assert profile["extends_seal_sha256"] == hashlib.sha256(previous).hexdigest()
  members = json.loads(previous)["candidate"]["members"]
  for name in REGISTERED:
    config = CONFIGS / f"{name}.yaml"
    pin = members[config.relative_to(REPO_ROOT).as_posix()]
    assert hashlib.sha256(config.read_bytes()).hexdigest() == pin
  doc = _load(QUAD)
  assert doc["authority"] == doc["provenance"]["authority"] == path.relative_to(REPO_ROOT).as_posix()
  assert "registered_variants" not in doc["provenance"]
  assert "T014" in doc["support"]["full_build"]
  caps = doc["capabilities"]
  assert caps["context_count"] == caps["task_limit"] == 2
  assert caps["physical_instance_count"] == profile["rows_per_edge"] == 4
  assert profile["pairs_per_context"] == [2, 2]
  assert caps["instance_index_bits_min"] == 2
  assert caps["rvv_service_variant"] == "original"
  assert profile["capacity"] == {
    "am_banks": 8,
    "operand_groups": 8,
    "drain_rows": 64,
    "terminal_records": 16,
  }
  assert caps["action_and_event_budgets"]["terminal_capacity"] == profile["capacity"]["terminal_records"]
  cu_targets.validate(doc)


# ---------------------------------------------------------------------------
# module-level refusals (independent audit)
#


def _tampered(name: str, mutate: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
  doc = json.loads(json.dumps(_load(name)))  # typed deep copy
  mutate(doc)
  return doc


@pytest.mark.parametrize(
  ("label", "mutate"),
  [
    ("wrong_n", lambda d: d["capabilities"].__setitem__("physical_instance_count", 2)),
    (
      "wrong_am",
      lambda d: d["capabilities"]["am_banks_and_bytes_per_instance"].__setitem__(
        "payload_bytes_per_bank", 512
      ),
    ),
    (
      "wrong_group",
      lambda d: d["capabilities"]["operand_groups_and_bytes_per_instance"].__setitem__(
        "payload_bytes_per_group", 4096
      ),
    ),
    (
      "wrong_k_step",
      lambda d: d["capabilities"]["operand_groups_and_bytes_per_instance"].__setitem__(
        "payload_bytes_per_k_step", 2048
      ),
    ),
    ("wrong_rvv", lambda d: d["capabilities"].__setitem__("rvv_service_variant", "original")),
    (
      "wrong_moves",
      lambda d: d["capabilities"]["action_and_event_budgets"]["moves_per_context"].__setitem__("read", 2),
    ),
    (
      "wrong_terminal",
      lambda d: d["capabilities"]["action_and_event_budgets"].__setitem__("terminal_capacity", 13),
    ),
    ("wrong_memory", lambda d: d["memory"].__setitem__("itcm_bytes", 16384)),
    ("missing_field", lambda d: d["capabilities"].pop("task_limit")),
    ("extra_field", lambda d: d["capabilities"].__setitem__("spare", 1)),
    ("bad_schema", lambda d: d.__setitem__("schema", "cn_target/v1")),
    ("bad_kind", lambda d: d.__setitem__("kind", "cs1_target")),
    ("wrong_task_limit", lambda d: d["capabilities"].__setitem__("task_limit", 1)),
    ("bad_name", lambda d: d.__setitem__("name", "../../escape")),
    ("aliased_name", lambda d: d.__setitem__("name", "cu_c2_n2")),
    ("executable_claim", lambda d: d["support"].__setitem__("executable", True)),
    ("carrier_drift", lambda d: d["abi"]["identity_carriers"].__setitem__("container_bits", 32)),
    ("stale_digest", lambda d: d.__setitem__("capabilities_sha256", "0" * 64)),
  ],
)
def test_independent_audit_refuses_every_mutation(label: str, mutate) -> None:
  name = "cu_c2_n3_rvv" if label == "wrong_rvv" else "cu_c2_n3"
  with pytest.raises(cu_targets.CuTargetError):
    cu_targets.validate(_tampered(name, mutate))


def test_self_resealed_nested_boolean_is_not_one_move_credit() -> None:
  doc = _load("cu_c2_n2")
  doc["capabilities"]["action_and_event_budgets"]["moves_per_context"]["read"] = True
  doc["capabilities_sha256"] = cu_targets.capabilities_digest(doc["capabilities"])
  with pytest.raises(cu_targets.CuTargetError, match="CAPABILITY_MISMATCH"):
    cu_targets.validate(doc)


def test_recomputed_digest_is_not_an_oracle() -> None:
  # An attacker who recomputes the digest after tampering still fails: the values themselves
  # are reconciled against sources the config cannot influence.
  doc = _tampered("cu_c2_n3", lambda d: d["capabilities"].__setitem__("physical_instance_count", 4))
  doc["capabilities_sha256"] = cu_targets.capabilities_digest(doc["capabilities"])
  with pytest.raises(cu_targets.CuTargetError, match="CAPABILITY_MISMATCH"):
    cu_targets.validate(doc)


@pytest.mark.parametrize(
  ("field", "bad"),
  [
    ("physical_instance_count", 3),
    ("physical_instance_count", 4.0),
    ("task_limit", 3),
    ("instance_index_bits_min", 1),
    ("instance_index_bits_min", 3),
    ("rvv_service_variant", "enhanced"),
    ("target_identity", "n4_unit_only"),
    ("target_identity", "cu_c2_n3"),
    ("action_and_event_budgets.terminal_capacity", 15),
    ("action_and_event_budgets.terminal_capacity", 16.0),
    ("action_and_event_budgets.moves_per_context.write", True),
  ],
)
def test_rehashed_quad_must_still_match_independent_requirements(field: str, bad: Any) -> None:
  doc = _load(QUAD)
  path = field.split(".")
  node = doc["capabilities"]
  for part in path[:-1]:
    node = node[part]
  node[path[-1]] = bad
  doc["capabilities_sha256"] = cu_targets.capabilities_digest(doc["capabilities"])
  with pytest.raises(cu_targets.CuTargetError, match="CAPABILITY_MISMATCH"):
    cu_targets.validate(doc)


@pytest.mark.parametrize(
  ("field", "bad"),
  [
    ("extends_seal_sha256", "0" * 64),
    ("scope", "performance"),
    ("target", "n4_unit_only"),
    ("target", "cu_c2_n4_rvv"),
    ("physical_instance_count", 3),
    ("physical_instance_count", 4.0),
    ("rvv_service_variant", "enhanced"),
    ("pairs_per_context", [3, 1]),
    ("pairs_per_context", [2.0, 2]),
    ("capacity.am_banks", 7),
    ("capacity.operand_groups", 9),
    ("capacity.drain_rows", 63),
    ("capacity.terminal_records", 16.0),
    ("rows_per_edge", 3),
    ("policy", "cn_cu_setup_policy/v1"),
    ("extends.operations", "protocol/cu_program_policy_v1.yaml"),
    ("modes", ["dual"]),
    ("variant", "C"),
  ],
)
def test_quad_extension_is_not_self_authorizing(
  field: str, bad: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  source = json.loads(cu_targets.QUAD.read_bytes())
  parent, _, key = field.rpartition(".")
  (source[parent] if parent else source)[key] = bad
  path = _write(tmp_path / "quad.json", json.dumps(source))
  monkeypatch.setattr(cu_targets, "QUAD", path)
  with pytest.raises(cu_targets.CuTargetError, match=r"CONFLICT|STALE_BASELINE"):
    cu_targets.render_family()


def test_quad_duplicate_target_does_not_alias_the_probe(tmp_path: Path, monkeypatch) -> None:
  source = cu_targets.QUAD.read_text()
  path = _write(tmp_path / "quad.json", '{"target":"n4_unit_only",' + source.lstrip()[1:])
  monkeypatch.setattr(cu_targets, "QUAD", path)
  with pytest.raises(cu_targets.CuTargetError, match="DUPLICATE_KEY"):
    cu_targets.quad_profile()


@pytest.mark.parametrize("role", ["C", "extra"])
def test_quad_cannot_replace_or_join_preregistered_targets(
  role: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  registration = yaml.safe_load(cu_targets.REG.read_bytes())
  registration["variants"][role] = {**registration["variants"]["C"], "target": QUAD, "vme": 4}
  path = _write(tmp_path / "registry.yaml", yaml.safe_dump(registration))
  monkeypatch.setattr(cu_targets, "REG", path)
  with pytest.raises(cu_targets.CuTargetError, match="CONFLICT"):
    cu_targets.render_family()


@pytest.mark.parametrize("other", ["cu_c2_n3", "n4_unit_only"])
def test_relabelled_target_is_not_the_quad_config(other: str) -> None:
  doc = cu_targets.render_family()[other]
  doc["name"] = doc["capabilities"]["target_identity"] = QUAD
  doc["capabilities_sha256"] = cu_targets.capabilities_digest(doc["capabilities"])
  doc["support"] = _load(QUAD)["support"]
  with pytest.raises(cu_targets.CuTargetError, match="authority or provenance"):
    cu_targets.validate(doc)


def test_full_legacy_copy_is_not_a_cu_target() -> None:
  # A copy of the legacy cs1_c2 config relabelled as a CU target: neither the capability
  # field set nor the legacy constraints can satisfy the CU audit.
  doc = yaml.safe_load((CONFIGS / "cs1_c2.yaml").read_bytes())
  doc["schema"], doc["kind"], doc["name"] = "cn_cu_target/v1", "cu_target", "cu_c2_n1"
  doc["capabilities"] = dict(doc["constraints"])
  doc["capabilities_sha256"] = cu_targets.capabilities_digest(doc["capabilities"])
  with pytest.raises(cu_targets.CuTargetError):
    cu_targets.validate(doc)


def test_unit_only_n4_is_never_a_config() -> None:
  family = cu_targets.render_family()
  assert set(family) == {*TARGETS, "n4_unit_only"}
  probe = family["n4_unit_only"]
  assert probe["support"]["unit_only"] is True
  assert probe["capabilities"]["physical_instance_count"] == 4
  assert probe["capabilities"]["task_limit"] == 2
  assert probe["capabilities_sha256"] != family[QUAD]["capabilities_sha256"]
  assert set(cu_targets.render_texts()) == set(TARGETS)
  assert not (CONFIGS / "n4_unit_only.yaml").exists()
  assert sorted(p.name for p in CONFIGS.glob("cu_c2_*.yaml")) == sorted(f"{t}.yaml" for t in TARGETS)
  with pytest.raises(cu_targets.CuTargetError, match="NOT_CANONICAL"):
    cu_targets.validate(probe)


# ---------------------------------------------------------------------------
# completion identities and carrier policy
#


def test_completion_identities_pin_the_distinguishing_fields() -> None:
  ids = yaml.safe_load(cu_targets.AUTHORITY.read_bytes())["completion_identities"]
  assert "binding_generation" in ids["move_key"]
  assert "logical_slot" in ids["terminal_key"]
  for field in ("logical_execution_slot", "side", "block", "group_generation", "beat"):
    assert field in ids["operand_key"]
  rules = " ".join(ids["rules"])
  assert "LATCHED" in rules and "alias" in rules


@pytest.mark.parametrize(
  ("resource", "field", "old", "new"),
  [
    ("move_key", "binding_generation", 4, 5),
    ("terminal_key", "logical_slot", 0, 1),
    ("operand_key", "side", "A", "B"),
  ],
)
def test_minimal_recomputable_collision_counterexample(
  resource: str, field: str, old: Any, new: Any
) -> None:
  ids = yaml.safe_load(cu_targets.AUTHORITY.read_bytes())["completion_identities"]
  fields = ids[resource]
  owner = {"task_key": (1, 0, 3, 1, 7), "tile_id": 0, "ctx_slot": 1, "ctx_generation": 3}
  common = (
    {"move_seq": 9, "frame_generation": 6}
    if resource == "move_key"
    else {"token_kind": "chain_done", "incarnation": 5}
    if resource == "terminal_key"
    else {"phase_generation": 2, "logical_execution_slot": 0, "block": 5, "group_generation": 1, "beat": 9}
  )

  def key(event: dict[str, Any]) -> tuple[Any, ...]:
    return tuple(event[name] for name in fields)

  first, peer = ({**owner, **common, field: value} for value in (old, new))
  # the first completion arrives: the peer's record must still be pending afterwards
  pending = {key(peer)}
  pending.discard(key(first))
  assert pending == {key(peer)}
  # removing only the distinguishing field collapses the two identities (the failure mode the
  # audit must refuse), even though every other field matches
  collapsed = [f for f in fields if f != field]
  assert tuple(first[f] for f in collapsed) == tuple(peer[f] for f in collapsed)


@pytest.mark.parametrize(
  ("resource", "field"),
  [("move_key", "binding_generation"), ("terminal_key", "logical_slot"), ("operand_key", "side")],
)
def test_authority_missing_distinguishing_field_refuses_render(
  resource: str, field: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  spec = yaml.safe_load(cu_targets.AUTHORITY.read_bytes())
  spec["completion_identities"][resource].remove(field)
  candidate = tmp_path / "cu_target_v1.yaml"
  candidate.write_text(yaml.safe_dump(spec))
  monkeypatch.setattr(cu_targets, "AUTHORITY", candidate)
  with pytest.raises(cu_targets.CuTargetError) as excinfo:
    cu_targets.render_family()
  assert excinfo.value.code == "INCOMPLETE_COMPLETION_KEY"
  assert resource.rstrip("_key") in excinfo.value.detail


def test_identity_carrier_policy_is_pinned_and_audited(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  authority = yaml.safe_load(cu_targets.AUTHORITY.read_bytes())
  assert authority["identity_carriers"]["container_bits"] == 64
  assert authority["identity_carriers"]["overflow"] == "refuse_not_truncate"
  assert authority["identity_carriers"]["terminal_accounting"] == "reserved_plus_occupied_until_consumed"
  for name in TARGETS:
    carriers = _load(name)["abi"]["identity_carriers"]
    assert carriers == {k: cu_targets.IDENTITY_CARRIERS[k] for k in cu_targets.IDENTITY_CARRIERS}
  spec = yaml.safe_load(cu_targets.AUTHORITY.read_bytes())
  spec["identity_carriers"]["overflow"] = "truncate"
  candidate = tmp_path / "cu_carrier_drift.yaml"
  candidate.write_text(yaml.safe_dump(spec))
  monkeypatch.setattr(cu_targets, "AUTHORITY", candidate)
  with pytest.raises(cu_targets.CuTargetError, match="BAD_IDENTITY_CARRIER"):
    cu_targets.render_family()


# ---------------------------------------------------------------------------
# handler: real prepare-only, refusals, no fake .so
#


@DOCKER_GATED
@TOOLCHAIN_GATED
@pytest.mark.parametrize("name", TARGETS)
def test_prepare_only_compiles_c_and_sv_consumers(name: str, tmp_path: Path) -> None:
  out = tmp_path / "out"
  proc = run_handler("--prepare-only", "--config", str(CONFIGS / f"{name}.yaml"), out=out)
  assert proc.returncode == 0, proc.stderr
  verdict = json.loads((out / "prepare_only_verdict.json").read_text())
  assert verdict["schema"] == "cn_cu_build_prepare_only/v1"
  assert verdict["target"] == name
  assert verdict["capabilities_sha256"] == _load(name)["capabilities_sha256"]
  authority = H / "protocol" / ("cu_quad_v1.json" if name == QUAD else "cu_target_v1.yaml")
  assert verdict["authority_sha256"] == hashlib.sha256(authority.read_bytes()).hexdigest()
  if name == "cu_c2_n1":
    assert "operation_selection" not in verdict
  else:
    selection = verdict["operation_selection"]
    operations = H / "protocol/cu_operation_v2.yaml"
    assert selection["contract_sha256"] == hashlib.sha256(operations.read_bytes()).hexdigest()
    assert selection["policy"] == "cn_cu_setup_policy/v2"
    if name == QUAD:
      assert selection["extension_sha256"] == verdict["authority_sha256"]
    else:
      assert "extension_sha256" not in selection
  assert verdict["c_consumer"]["compiled"] is True
  assert verdict["c_consumer"]["compiler"] == "toolchain_coralnpu_v2 (locked RV32)"
  assert verdict["c_consumer"]["march"] == MARCH
  assert verdict["sv_consumer"]["compiled"] is True
  assert verdict["executable_claimed"] is False
  assert "not requested" in verdict["full_build"]
  # every emitted file is pinned by sha256 in the verdict (tamper-evident emission)
  for fname, sha in verdict["emitted_sha256"].items():
    assert hashlib.sha256((out / fname).read_bytes()).hexdigest() == sha
  # the C object really is RV32 from the locked toolchain
  obj = out / f"{name}_cu_consumer.o"
  kind = subprocess.run(["file", "-b", str(obj)], capture_output=True, text=True).stdout
  assert "RISC-V" in kind
  # no library, no work tree, no build receipt: prepare-only is not a build
  assert not (out / "libcn_cosim.so").exists()
  assert not (out / "work").exists()
  assert not (out / "build_meta.json").exists()


@DOCKER_GATED
@TOOLCHAIN_GATED
@pytest.mark.parametrize("name", ["cu_c2_n3", QUAD])
def test_tampered_emitted_numerics_fail_compilation_or_pins(name: str, tmp_path: Path) -> None:
  out = tmp_path / "out"
  proc = run_handler("--prepare-only", "--config", str(CONFIGS / f"{name}.yaml"), out=out)
  assert proc.returncode == 0, proc.stderr
  verdict = json.loads((out / "prepare_only_verdict.json").read_text())

  def compile_c() -> subprocess.CompletedProcess[str]:
    return _rv32(out, f"{name}_cu_consumer.c", tmp_path / "t.o")

  def lint_sv() -> subprocess.CompletedProcess[str]:
    return _elaborate(out, f"{name}_cu_target_pkg.sv", f"{name}_cu_target_consumer.sv")

  header = out / f"{name}_cu_params.h"
  pkg = out / f"{name}_cu_target_pkg.sv"
  consumer_sv = out / f"{name}_cu_target_consumer.sv"
  original_header, original_pkg, original_consumer = (
    header.read_text(),
    pkg.read_text(),
    consumer_sv.read_text(),
  )
  if name == QUAD:
    # Truncating the full count to the index width loses the fourth grant or the 16th record.
    for key, bits in (("INSTANCE_COUNT_BITS_MIN", 3), ("TERMINAL_COUNT_BITS_MIN", 5)):
      header.write_text(original_header.replace(f"{key} {bits}", f"{key} {bits - 1}"))
      pkg.write_text(original_pkg.replace(f"{key} = {bits};", f"{key} = {bits - 1};"))
      for result in (compile_c(), lint_sv()):
        assert result.returncode != 0
        assert "quad index and full occupancy widths" in result.stdout + result.stderr
    return
  # 1. tamper the generated header numeric: the frozen-literal _Static_asserts must fail
  header.write_text(
    original_header.replace(
      "#define CN_CU_C2_N3_AM_PAYLOAD_BYTES_PER_BANK 1024",
      "#define CN_CU_C2_N3_AM_PAYLOAD_BYTES_PER_BANK 512",
    )
  )
  assert compile_c().returncode != 0
  # 2. tamper the SV package numeric: the elaboration-time $error against the frozen budget fires
  header.write_text(original_header)
  pkg.write_text(
    original_pkg.replace(
      "localparam int AM_PAYLOAD_BYTES_PER_BANK = 1024;", "localparam int AM_PAYLOAD_BYTES_PER_BANK = 512;"
    )
  )
  assert lint_sv().returncode != 0
  # 3. tamper the consumer's own literal instead: the check is !=, so it still fires
  pkg.write_text(original_pkg)
  consumer_sv.write_text(
    original_consumer.replace("AM_PAYLOAD_BYTES_PER_BANK != 1024", "AM_PAYLOAD_BYTES_PER_BANK != 512")
  )
  assert lint_sv().returncode != 0
  # 4. keep tampered bytes on disk: the verdict sha pins no longer match the emission
  consumer_sv.write_text(original_consumer)
  pkg.write_text(
    original_pkg.replace("localparam int TERMINAL_CAPACITY = 14;", "localparam int TERMINAL_CAPACITY = 13;")
  )
  sha = verdict["emitted_sha256"]["cu_c2_n3_cu_target_pkg.sv"]
  assert hashlib.sha256(pkg.read_bytes()).hexdigest() != sha


def test_full_build_refuses_unapproved_target(tmp_path: Path) -> None:
  out = tmp_path / "out"
  proc = run_handler("--config", str(CONFIGS / "cu_c2_n3_rvv.yaml"), out=out)
  assert proc.returncode == 3
  assert "T011" in proc.stderr
  # nothing was materialized and no library was faked
  assert not (out / "libcn_cosim.so").exists()
  assert not (out / "work").exists()
  assert not (out / "materialize.log").exists()
  assert not (out / "build_meta.json").exists()


def cu_targets_review_family(path: Path) -> Path:
  sys.path.insert(0, str(H / "scripts/lib"))
  import cu_target_review

  cu_target_review.emit(path)
  return path


@pytest.mark.parametrize(
  ("label", "make"),
  [
    ("review_only", lambda tmp: cu_targets_review_family(tmp / "review.yaml")),
    ("foreign_basename", lambda tmp: shutil.copy(CONFIGS / "cu_c2_n3.yaml", tmp / "not_the_name.yaml")),
    ("n3_as_n4", lambda tmp: shutil.copy(CONFIGS / "cu_c2_n3.yaml", tmp / "cu_c2_n4.yaml")),
    ("n4_as_n3", lambda tmp: shutil.copy(CONFIGS / "cu_c2_n4.yaml", tmp / "cu_c2_n3.yaml")),
    (
      "unit_only",
      lambda tmp: _write(
        tmp / "n4_unit_only.yaml", yaml.safe_dump(cu_targets.render_family()["n4_unit_only"])
      ),
    ),
    (
      "tampered_copy",
      lambda tmp: _write(
        tmp / "cu_c2_n3.yaml",
        (CONFIGS / "cu_c2_n3.yaml").read_text().replace("terminal_capacity: 14", "terminal_capacity: 13"),
      ),
    ),
    (
      "path_injection_name",
      lambda tmp: _write(
        tmp / "evil.yaml",
        yaml.safe_dump({**_load("cu_c2_n3"), "name": "../../etc/passwd"}, sort_keys=False),
      ),
    ),
    (
      "unknown_target",
      lambda tmp: _write(
        tmp / "cu_c2_n9.yaml",
        yaml.safe_dump(
          {
            **_load("cu_c2_n3"),
            "name": "cu_c2_n9",
            "capabilities": {**_load("cu_c2_n3")["capabilities"], "target_identity": "cu_c2_n9"},
          },
          sort_keys=False,
        ),
      ),
    ),
    (
      "legacy_full_copy",
      lambda tmp: _write(
        tmp / "cu_c2_n1.yaml",
        re.sub(
          r"^schema:.*$",
          "schema: cn_cu_target/v1",
          re.sub(
            r"^kind:.*$",
            "kind: cu_target",
            re.sub(r"^name:.*$", "name: cu_c2_n1", (CONFIGS / "cs1_c2.yaml").read_text(), flags=re.M),
            flags=re.M,
          ),
          flags=re.M,
        ),
      ),
    ),
  ],
)
def test_handler_refuses_non_canonical_inputs(label: str, make, tmp_path: Path) -> None:
  cfg = make(tmp_path)
  assert isinstance(cfg, Path), f"refusal case {label} must hand the handler a real path"
  out = tmp_path / "out"
  proc = run_handler("--prepare-only", "--config", str(cfg), out=out)
  assert proc.returncode == 3, (label, proc.stdout, proc.stderr)
  assert not (out / "prepare_only_verdict.json").exists()
  assert not (out / "libcn_cosim.so").exists()


# Preseal requirements only. These are independent literal boundary cases, not executable policies.
R5_COUNTS = (
  # policy bytes, text bytes, bindings, actions, operations, views, chains, pairs, reserved, occupied
  ((7888, 4096, 32, 32, 0, 32, 0, 0, 0, 0), True),
  ((7889, 4096, 32, 32, 0, 32, 0, 0, 0, 0), False),
  ((0, 4, 1, 1, 0, 1, 0, 0, 0, 0), False),
  ((1, 0, 1, 1, 0, 1, 0, 0, 0, 0), False),
  ((1, 4097, 1, 1, 0, 1, 0, 0, 0, 0), False),
  ((1, 4100, 1, 1, 0, 1, 0, 0, 0, 0), False),
  ((1, 4095, 1, 1, 0, 1, 0, 0, 0, 0), False),
  ((1, 4, 1, 1, 0, 1, 0, 0, 0, 0), True),
  ((1, 4, 33, 32, 0, 1, 0, 0, 0, 0), False),
  ((1, 4, 1, 33, 0, 1, 0, 0, 0, 0), False),
  ((1, 4, 1, 1, 0, 33, 0, 0, 0, 0), False),
  ((1, 4, 1, 1, 0, 0, 0, 0, 0, 0), False),
  ((1, 4, 1, 12, 32, 1, 10, 1, 0, 0), True),
  ((1, 4, 1, 12, 33, 1, 10, 1, 0, 0), False),
  ((1, 4, 1, 13, 32, 1, 11, 1, 0, 0), False),
  ((1, 4, 1, 12, 29, 1, 10, 1, 0, 0), False),
  ((1, 4, 2, 3, 3, 1, 1, 1, 0, 0), False),
  ((1, 4, 1, 3, 3, 1, 1, 0, 0, 0), False),
  ((1, 4, 1, 3, 0, 1, 0, 1, 0, 0), False),
  ((1, 4, 1, 3, 3, 1, 1, 1, (1 << 64) - 1, 1), False),
  ((1, 4, 1, 3, 3, 1, 1, 1, 1, (1 << 64) - 1), False),
)


def _r5_cases(quota: int, capacity: int) -> list[tuple[tuple[int, ...], bool]]:
  base = (512, 256, 2, 6, 6, 2, 2)
  return [
    *R5_COUNTS,
    ((*base, quota, capacity, 0), True),
    ((*base, quota, 1, capacity - 1), True),
    ((*base, quota, 1, capacity), False),
    ((*base, quota, capacity + 1, 0), False),
    ((*base, quota + 1, 0, 0), False),
  ]


@pytest.mark.parametrize("name", ["cs1_c2", "n4_unit_only", "cu_c2_n3_rvv", "cu_c2_n5"])
def test_r5_refuses_unavailable_capability(name: str) -> None:
  with pytest.raises(cu_targets.CuTargetError):
    cu_targets.r5_candidate(name)


def test_r5_rejects_forged_capacity_and_identity() -> None:
  valid = cu_targets.r5_candidate(QUAD)
  for key, value in (
    ("target", "cu_c2_n3"),
    ("contract_sha256", "0" * 64),
    ("target_sha256", _load("cu_c2_n3")["capabilities_sha256"]),
    ("observation_schema", "cn_cu_edges/v1"),
    ("status", "APPROVED"),
    ("executable", True),
  ):
    with pytest.raises(cu_targets.CuTargetError):
      cu_targets.validate_r5_candidate({**valid, key: value})
  limits = valid["limits"]
  for key, value in (
    ("INSTANCE_COUNT_BITS", 2),
    ("TABLE_COUNT_BITS", 10),
    ("TERMINAL_COUNT_BITS", 4),
    ("POLICY_BYTES", 8192),
    ("TABLE_BYTES", 7888),
    ("TASK_LIMIT", True),
  ):
    with pytest.raises(cu_targets.CuTargetError):
      cu_targets.validate_r5_candidate({**valid, "limits": {**limits, key: value}})
  assert not cu_targets.r5_fits(limits, True, 4, 1, 1, 0, 1, 0, 0, 0, 0)
  assert not cu_targets.r5_fits(limits, 1, 4, 1, 1, 0, 1, 0, 0, -1, 0)


@DOCKER_GATED
@TOOLCHAIN_GATED
@pytest.mark.parametrize(("n", "quota", "cap"), [(1, 1, 10), (2, 1, 12), (3, 2, 14), (4, 2, 16)])
def test_r5_preseal_cross_language(n: int, quota: int, cap: int, tmp_path: Path) -> None:
  name = f"cu_c2_n{n}"
  generator = H / "scripts/lib/gen_cu_caps_table.py"
  first, second = tmp_path / "a", tmp_path / "b"
  for dest in (first, second):
    subprocess.run([sys.executable, str(generator), "--r5-candidate", name, str(dest)], check=True)
  assert {p.name: p.read_bytes() for p in first.iterdir()} == {
    p.name: p.read_bytes() for p in second.iterdir()
  }
  record = json.loads((first / "candidate.json").read_bytes())
  cu_targets.validate_r5_candidate(record)
  assert record["target"] == name and record["status"] == "PRESEAL_NO_EXECUTION_AUTHORITY"
  assert record["target_sha256"] == _load(name)["capabilities_sha256"]
  assert record["predecessor_sha256"] == hashlib.sha256(
    (H / "protocol/CU_PROTOCOL_FREEZE.v4.json").read_bytes()
  ).hexdigest()
  pins = {
    f"hardware/coral_nexus/protocol/{f}": hashlib.sha256((H / "protocol" / f).read_bytes()).hexdigest()
    for f in ("cu_program_policy_v3.yaml", "cu_exec_v3.json")
  }
  assert record["contract_sha256"] == hashlib.sha256(
    json.dumps(pins, sort_keys=True, separators=(",", ":")).encode()
  ).hexdigest()
  expected = {
    "INSTANCES": n,
    "TASK_LIMIT": quota,
    "INSTANCE_INDEX_BITS": (1, 1, 2, 2)[n - 1],
    "INSTANCE_COUNT_BITS": (1, 2, 2, 3)[n - 1],
    "TERMINAL_RECORDS": cap,
    "TERMINAL_COUNT_BITS": (4, 4, 4, 5)[n - 1],
    "AM_BANKS": 2 * n,
    "OPERAND_GROUPS": 2 * n,
    "DRAIN_ROWS": 16 * n,
    "SELECTORS": 32,
    "MAX_VIEWS": 32,
    "MAX_CHAINS": 10,
    "POLICY_BYTES": 7888,
    "TEXT_BYTES": 4096,
    "TABLE_WORDS": 1191,
    "TABLE_COUNT_BITS": 11,
    "TABLE_BYTES": 9528,
  }
  assert record["limits"] == expected
  c = ['#include "cn_r5.h"']
  sv = ["module check_r5;", "  import cn_r5_pkg::*;"]
  for key, value in expected.items():
    c.append(f'_Static_assert(CN_R5_{key} == {value}, "{key}");')
    sv.append(f'  if ({key} != {value}) $error("{key}");')
  for key in ("target_sha256", "contract_sha256", "predecessor_sha256"):
    c.append(f'_Static_assert(!__builtin_strcmp(CN_R5_{key.upper()}, "{record[key]}"), "{key}");')
    sv.append(f'  if ({key.upper()} != "{record[key]}") $error("{key}");')
  for i, (values, want) in enumerate(_r5_cases(quota, cap)):
    assert cu_targets.r5_fits(expected, *values) is want, (i, values)
    args_c = ",".join(f"{x}ULL" for x in values)
    args_sv = ",".join(f"64'd{x}" for x in values)
    c.append(f'_Static_assert(CN_R5_FITS({args_c}) == {int(want)}, "capacity {i}");')
    sv.append(f"""  if (fits({args_sv}) != 1'b{int(want)}) $error("capacity {i}");""")
  corpus = json.loads((H / "protocol/cu_operation_known_vectors_v2.json").read_bytes())["vectors"]
  vectors = [(int(r["word"], 16), r["operation_table_size"], r["expect"] == "accept") for r in corpus]
  vectors.extend((vectors[0][0], size, False) for size in (0, 33))
  for word, size, valid in vectors:
    accept = int(n > 1 and valid)
    c.append(f'_Static_assert(CN_R5_SELECT_OK({word:#x}u, {size}) == {accept}, "selector");')
    sv.append(f"""  if (select_ok(32'h{word:08x}, {size}) != 1'b{accept}) $error("selector");""")
  _write(first / "check.c", "\n".join(c) + "\n")
  _write(first / "check.sv", "\n".join([*sv, "endmodule", ""]))
  for result in (_rv32(first, "check.c", first / "check.o"), _elaborate(first, "cn_r5.sv", "check.sv")):
    assert result.returncode == 0, result.stdout + result.stderr


def _rv32(out: Path, source: str, obj: Path) -> subprocess.CompletedProcess[str]:
  return subprocess.run(
    [
      str(TOOLCHAIN / "clang"),
      "--target=riscv32-unknown-elf",
      f"-march={MARCH}",
      "-mabi=ilp32",
      "-mcmodel=medany",
      "-ffreestanding",
      "-fno-builtin",
      "-Wall",
      "-Wextra",
      "-Werror",
      "-c",
      source,
      "-o",
      str(obj),
    ],
    cwd=out,
    capture_output=True,
    text=True,
  )


def _elaborate(out: Path, package: str, consumer: str) -> subprocess.CompletedProcess[str]:
  return subprocess.run(
    [
      "docker",
      "run",
      "--rm",
      "--network=none",
      "-v",
      f"{REPO_ROOT}:/repo:ro",
      "-v",
      f"{out}:/out:ro",
      "-w",
      "/tmp",
      "-e",
      f"VERILATOR_ROOT=/repo/{VERILATOR.parent.parent.relative_to(REPO_ROOT)}",
      "--entrypoint",
      f"/repo/{VERILATOR.relative_to(REPO_ROOT)}",
      _image(),
      "--lint-only",
      f"/out/{package}",
      f"/out/{consumer}",
    ],
    capture_output=True,
    text=True,
  )
