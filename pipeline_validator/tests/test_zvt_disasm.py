"""Zvt mnemonics that neither pinned ``llvm-objdump`` prints: ``scripts/zvt_disasm.py``."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

H = Path(__file__).resolve().parents[2] / "hardware/coral_nexus"
sys.path.insert(0, str(H / "scripts"))

import zvt_disasm  # noqa: E402

# (word, mnemonic). Every one of the 21 Zvt instructions of the upstream LLVM patch
# (coralnpu-compiler llvm-project-0001-add-zvt-support.patch) appears at least once. The words are the
# macro bodies of kernels/library/vme_zvt.inc as linked into the sealed kernels, encodings that
# upstream's own tests comment with the same mnemonic (vme_test_bench.py, vme_rvvi_mtype_retire_test.S,
# vme_load_store_test.cc), and field-width edges: vd of vtmv.v.t is the whole 5-bit [11:7] field, so
# 0x43F2E857 is v16, not an unknown word. The None rows are near misses: one fixed field off, a
# standard vector load that happens to carry the tile width, an ordinary vsetivli / ret.
_CASES = (
  (0x84737057, "msetmtype t1, t2"),
  (0x85EEF057, "msetmtype t4, t5"),
  (0x88037FD7, "msettn t6, t1"),
  (0x8803FFD7, "msettn t6, t2"),
  (0x881776D7, "msettm a3, a4"),
  (0x882877D7, "msettk a5, a6"),
  (0x8940F057, "msetmtypei 1, 2, 0"),
  (0x8841F057, "msetmtypei 3, 0, 0"),
  (0x43E06057, "vtzero mt0"),
  (0x43E06C57, "vtzero mt12"),
  (0x43C06057, "vtdiscard"),
  (0x43F2E257, "vtmv.v.t v4, t0"),
  (0x43F2E857, "vtmv.v.t v16, t0"),
  (0x43FFEFD7, "vtmv.v.t v31, t6"),
  (0x5E82E057, "vtmv.t.v t0, v8"),
  (0xF28810F7, "vtfmm.alt.tvv mt0, v8, v16"),
  (0xF2881077, "vtfmm.tvv mt0, v8, v16"),
  (0xF2880077, "vtmmu.tvv mt0, v8, v16"),
  (0xF28800F7, "vtmms.tvv mt0, v8, v16"),
  (0x12557007, "vtle8 t0, (a0)"),
  (0x32557007, "vtle16 t0, (a0)"),
  (0x52557007, "vtle32 t0, (a0)"),
  (0x72557007, "vtle64 t0, (a0)"),
  (0x12557027, "vtse8 t0, (a0)"),
  (0x32557027, "vtse16 t0, (a0)"),
  (0x52557027, "vtse32 t0, (a0)"),
  (0x72557027, "vtse64 t0, (a0)"),
  (0x86737057, None),
  (0x8473705F, None),
  (0x84737857, None),
  (0x44 << 25 | 3 << 20 | 6 << 15 | 7 << 12 | 31 << 7 | 0x57, None),
  (0x88507057, None),
  (0x43E07057, None),
  (0x47E06057, None),
  (0x43D06057, None),
  (0xF08810F7, None),
  (0xFA8810F7, None),
  (0xF28850F7, None),
  (0x02051407, None),
  (0x16557007, None),
  (0xCD147057, None),
  (0x00008067, None),
)


@pytest.mark.parametrize(("word", "mnemonic"), _CASES)
def test_zvt_mnemonic(word: int, mnemonic: str | None) -> None:
  assert zvt_disasm.zvt_mnemonic(word) == mnemonic


def test_complete_rewrites_only_known_unknown_lines() -> None:
  text = (
    "       10: 84737057     \t<unknown>\n"
    "       14: 01000313     \tli\tt1, 0x10\n"
    "       f8: 43f2e857     \t<unknown>\n"
    "       fc: 01234567     \t<unknown>\n"
  )
  done = (
    "       10: 84737057     \tmsetmtype t1, t2\n"
    "       14: 01000313     \tli\tt1, 0x10\n"
    "       f8: 43f2e857     \tvtmv.v.t v16, t0\n"
    "       fc: 01234567     \t<unknown>\n"
  )
  assert zvt_disasm.complete(text) == done
