"""T043-N: separate N=1 physical-mask sidecar. Strict v1 framing, own schema, one instance."""

from __future__ import annotations

import ctypes
import os
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hardware.coral_nexus.scripts.lib.cu_exec_multi_sources import source_receipt
from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError, _pair_stream
from hardware.coral_nexus.verification.checkers.cu_gate_files_v2 import json_object
from pipeline_validator.cosim.abi import CN_OK, CnAbi
from pipeline_validator.cosim.cu_capture import file_sha256
from pipeline_validator.cosim.run import REPO_ROOT

if TYPE_CHECKING:
  from hardware.coral_nexus.verification.checkers.cu_workload_run import PreparedRow

N1_PE_SCHEMA = "cn_cu_n1_pe/v1"
N1_PE_FILE = "n1_pe.jsonl"


def n1_pe_bound(item: PreparedRow) -> bool:
  """An unselected profile is inert. An invalid selection cannot fall back to the default."""
  scenario = item.identity["scenario"]
  if "n1_pe_schema" not in scenario:
    return False
  row = item.row
  caps = item.target["capabilities"]
  if (
    scenario["n1_pe_schema"] != N1_PE_SCHEMA
    or not row.cu
    or row.target != "cu_c2_n1"
    or row.provider not in ("cu_c2_n1", "cu_exec_r5_n1")
    or scenario.get("target") != row.target
    or item.target["name"] != row.target
    or scenario.get("provider") != row.provider
    or type(caps["physical_instance_count"]) is not int
    or caps["physical_instance_count"] != 1
    or caps["rvv_service_variant"] != "original"
    or item.identity["threshold_registration_sha256"] is not None
    or "rvv_trial" in scenario
    or "measurement" in item.identity
  ):
    raise CaptureError("input_error", "N1 PE observation requires a non-candidate original N1 CU row")
  return True


def with_n1_pe(prepared: PreparedRow) -> PreparedRow:
  """Opt in and authenticate both providers during preparation, also for offline replay."""
  scenario = prepared.identity["scenario"]
  item = prepared
  if "n1_pe_schema" not in scenario:
    item = replace(
      prepared, identity=prepared.identity | {"scenario": scenario | {"n1_pe_schema": N1_PE_SCHEMA}}
    )
  n1_pe_bound(item)
  row = item.row
  # The baseline v1 ABI also accepts earlier N1 builds. Those have no mask observer;
  # neither a claimed extension file nor a matching target name can upgrade them.
  lib = item.library.parent
  meta = json_object(lib / "build_meta.json")
  observer = meta["provider_readback"]["symbols"].get("bp_cu_n1_pe_open_v1")
  if not isinstance(observer, dict) or observer.get("exported") is not True:
    raise CaptureError("INCOMPLETE", "legacy N1 library lacks a physical-mask observer")
  if row.provider == row.target:
    try:
      source = source_receipt(REPO_ROOT, json_object(lib / "work/materialize_manifest.json"))
    except ValueError as exc:
      raise CaptureError("input_error", "invalid N1 materialization") from exc
    if meta.get("cu_source_sha256") != source:
      raise CaptureError("input_error", "N1 observer build differs from the current sources")
  return item


def open_n1_pe(abi: CnAbi, passive: Path) -> None:
  """The open v1 handle must independently agree with the on-disk passive run digest."""
  opener = getattr(abi._lib, "bp_cu_n1_pe_open_v1", None)
  if opener is None:
    raise CaptureError("INCOMPLETE", "no native N1 PE provider")
  opener.restype = ctypes.c_int
  opener.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_uint8)]
  run = file_sha256(passive / "manifest.json")
  identity = (ctypes.c_uint8 * 32).from_buffer_copy(bytes.fromhex(run))
  if opener(abi._sim, os.fsencode(passive / N1_PE_FILE), identity) != CN_OK:
    raise CaptureError("INCOMPLETE", "N1 PE sidecar refused before P0")


def iter_n1_pe_rows(passive: Path, window: dict[str, Any]) -> Iterator[dict[str, Any]]:
  """Validate the sidecar of an already authenticated passive run, as iter_pair_rows does for v1.

  It shares the run identity, the v1 request and the independent window with ``edges.jsonl`` and
  keeps its own schema with exactly one instance. Consume through EOF before using any observation.
  """
  yield from _pair_stream(passive, window, instances=1, filename=N1_PE_FILE, schema=N1_PE_SCHEMA)
