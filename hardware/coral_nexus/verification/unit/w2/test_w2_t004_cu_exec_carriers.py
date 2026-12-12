"""Narrow tests for the T004 CU exec N1 carrier artifacts (no Bazel, seconds).

Checks the generator contract end to end against the allocator and the checked-in
corpus, plus staleness negatives: a hand-edited or drifted artifact must fail
``check`` (never pass silently), exactly like the other generated consumers.
"""

from __future__ import annotations

import importlib.util
import sys
import tempfile
from pathlib import Path

import pytest

H = Path(__file__).resolve().parents[3]
SPEC = importlib.util.spec_from_file_location(
    "t004_cu_exec_carriers", H / "verification/unit/w2/t004_cu_exec_carriers.py"
)
gen = importlib.util.module_from_spec(SPEC)
sys.modules.setdefault("t004_cu_exec_carriers", gen)
SPEC.loader.exec_module(gen)


def test_svh_declares_exactly_the_agreed_localparams():
  text = gen.SVH.read_text()
  for name, addr in {
    "CU_CSR_ACTION_SUBMIT": 0x7d4,
    "CU_CSR_PARAM_L2_OFFSET": 0x7d5,
    "CU_CSR_PARAM_FRAME_OFFSET": 0x7d6,
    "CU_CSR_PARAM_LENGTH": 0x7d7,
    "CU_CSR_PARAM_TOKEN": 0x7d8,
    "CU_CSR_CHAIN_END": 0x7d9,
  }.items():
    assert f"localparam logic [11:0] {name} = 12'h{addr:03x};" in text
  for name, value in {
    "CU_FP32_MTYPE": 0x00004021,
    "CU_FP32_VTYPE": 0x000000D2,
    "CU_BF16_TK2_MTYPE": 0x00004042,
    "CU_BF16_TK2_VTYPE": 0x000001C9,
  }.items():
    import re

    assert re.search(rf"localparam logic \[31:0\] {name}\s+= 32'h{value:08x};", text), name
  # Module-scope include: no package, no timescale, self-contained.
  body = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("//"))
  assert "package" not in body and "timescale" not in body and "`include" not in body
  assert body.count("localparam") == 10


def test_scala_params_pin_addresses_forms_and_modes():
  text = gen.SCALA.read_text()
  assert "Seq(0x7d4, 0x7d5, 0x7d6, 0x7d7, 0x7d8, 0x7d9)" in text
  assert "Seq(true, false, false, false, false, true)" in text
  for word in ("0x00004021", "0x000000d2", "0x00004042", "0x000001c9"):
    assert word in text


def test_check_passes_on_the_committed_artifacts():
  assert gen.check_all() == []


def _with_tmp_copy(path: Path, mutate):
  tmp = Path(tempfile.mkdtemp()) / path.name
  tmp.write_text(path.read_text())
  data = tmp.read_text()
  tmp.write_text(mutate(data))
  return tmp


def test_check_fails_on_hand_edited_svh():
  real = gen.SVH
  gen.SVH = _with_tmp_copy(real, lambda t: t.replace("12'h7d4", "12'h7c8"))
  try:
    errors = gen.check_all()
  finally:
    gen.SVH = real
  assert errors and "stale" in errors[0]


def test_check_fails_on_hand_edited_scala():
  real = gen.SCALA
  gen.SCALA = _with_tmp_copy(real, lambda t: t.replace("val count: Int = 6", "val count: Int = 5"))
  try:
    errors = gen.check_all()
  finally:
    gen.SCALA = real
  assert errors


def test_disabled_reference_mode_is_refused():
  import json

  modes = {"reference": {"modes": [
    {"name": "FP32-MAC", "mtype": 16417, "vtype": 210, "enabled": True},
    {"name": "BF16-MAC-TK2", "mtype": 16450, "vtype": 457, "enabled": False},
  ]}}
  original = gen.MODE_TABLES.read_bytes()
  gen.MODE_TABLES.write_text(json.dumps(modes))
  try:
    with pytest.raises(gen.RenderError) as ei:
      gen.reference_modes()
    assert ei.value.args[0] == "MODE_DISABLED"
  finally:
    gen.MODE_TABLES.write_bytes(original)


def test_positive_vectors_reencode_bit_exactly():
  gen.carrier_allocation()  # raises on any drift (allocation or word mismatch)
