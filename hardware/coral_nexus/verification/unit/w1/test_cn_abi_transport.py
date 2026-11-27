"""C040e ABI v2 transport-peer proof (`cn unit --suite w1` layer).

Builds `libcn_abi_transport_peer.so` (unit RTL implementing the exact uniform full-top port
contract — clearly NOT CS1 evidence) and runs the in-container golden driver:

- malformed session configuration and trusted-setup table faults fail closed at `bp_begin`;
- the setup handshake advances only on the actual P1 handshake (deterministic stall pattern)
  and PROGRAM-channel input never reaches the pins before the counted table completes;
- PROGRAM_INSTALL_ACK frames echo their setup exactly and carry the ACTUAL install handle as
  typed metadata matching the fnv64 golden model, per-frame and in per-link sequence order;
- native retirement lanes are simultaneously valid on even edges (lane 3 on decade edges) with
  self-checking fnv64 content keyed by their own metadata edge ordinal;
- MEM_REQ WRITE blobs reassemble byte-exact under MEMORY capacity 1 with real T2G backpressure
  (multi-beat, final-beat zero padding, header-only message_seq);
- G2T blob segmentation, payload validation negatives, credit conservation, exactly one posedge
  per tick.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

W1 = Path(__file__).resolve().parent
H = W1.parents[2]
REPO = W1.parents[4]
BUILDER = H / "sim/cabi/build_cn_abi_transport_peer.sh"
DRIVER = REPO / "pipeline_validator/tests/cn_abi_transport_cases.py"
IMAGE = json.loads((H / "env/image.lock").read_text())["tag"]

HAVE_DOCKER = shutil.which("docker") is not None and (
  subprocess.run(["docker", "info"], capture_output=True).returncode == 0
)


@pytest.fixture(scope="module")
def transport_evidence(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
  if not HAVE_DOCKER:
    pytest.skip("docker unavailable")
  work = tmp_path_factory.mktemp("cn_abi_transport")
  build = work / "build"
  proc = subprocess.run(
    ["bash", str(BUILDER), "--out", str(build)],
    capture_output=True,
    text=True,
    check=False,
  )
  if proc.returncode != 0:
    pytest.fail(f"transport peer build failed:\n{proc.stdout[-1500:]}\n{proc.stderr[-1500:]}")
  library = build / "libcn_abi_transport_peer.so"
  meta = json.loads((build / "build_meta.json").read_text())
  assert meta["top"] == "cn_abi_transport_peer"
  assert meta["library_sha256"] == hashlib.sha256(library.read_bytes()).hexdigest()

  out_dir = work / "out"
  out_dir.mkdir()
  run = subprocess.run(
    [
      "docker", "run", "--rm", "--network=none",
      "-v", f"{REPO}:/repo:ro",
      "-v", f"{build}:/peer:ro",
      "-v", f"{out_dir}:/out",
      IMAGE,
      "python3", "/repo/pipeline_validator/tests/cn_abi_transport_cases.py",
      "/peer/libcn_abi_transport_peer.so", "/out",
    ],
    capture_output=True,
    text=True,
    check=False,
  )
  if run.returncode != 0:
    pytest.fail(f"transport cases driver failed:\n{run.stdout[-2000:]}\n{run.stderr[-2000:]}")
  return json.loads((out_dir / "c040e_transport.json").read_text())


def test_transport_peer_all_checks_pass(transport_evidence: dict[str, Any]) -> None:
  checks = set(transport_evidence["checks"])
  required = {
    "abi_hash_len_128",
    "abi_version_is_2",
    "malformed_session_begins",
    "malformed_short_beat_fails_run",
    "short_beat_proto_err_is_t2g_beat_range",
    "ticks_before_injection_succeeded",
    "zero_config_accepted",
    "ready_seed_rejected_on_real_target",
    "nonzero_tile_id_rejected",
    "stub_flags_rejected_on_real_target",
    "trace_rejected",
    "inject_fatal_rejected",
    "inject_abort_rejected",
    "nonzero_reserved_rejected",
    "duplicate_setup_identity_rejected",
    "zero_text_bytes_rejected",
    "entry_outside_text_rejected",
    "slot_address_mismatch_rejected",
    "zero_program_id_rejected",
    "setup_count_overflow_rejected",
    "setup_fires_only_on_real_handshake",
    "setup_total_reported",
    "two_install_acks_received",
    "ack0_echoes_program_id",
    "ack0_echoes_package_hash",
    "ack0_echoes_measured_hash",
    "ack0_has_typed_install_handle",
    "ack0_handle_matches_fnv_golden",
    "ack1_handle_matches_fnv_golden",
    "handles_are_per_frame_not_constant",
    "ack0_per_link_seq_in_order",
    "credits_conserved_after_installs",
    "program_input_waits_for_setup_completion",
    "exactly_one_posedge_per_tick",
    "retirements_observed",
    "retirements_only_on_even_edges",
    "lane3_retires_on_decade_edges",
    "simultaneously_valid_lanes_observed",
    "retire_words_match_fnv_golden",
    "credits_conserved_during_retirements",
    "two_mem_req_write_blobs_reassembled",
    "blob0_len64",
    "blob1_len40",
    "blob0_payload_byte_exact",
    "blob1_payload_byte_exact",
    "blobs_are_writes",
    "blob_message_seq_on_headers_only",
    "credits_conserved_capacity1_blob",
    "credits_conserved_g2t_blob",
    "g2t_blob_beats_accepted",
    "header_only_payload_rejected",
    "mem_rsp_over_linebytes_rejected",
    "program_read_resp_chunk_mismatch_rejected",
  }
  missing = required - checks
  assert not missing, f"missing verified checks: {sorted(missing)}"
  assert transport_evidence["passed"] == len(checks)
