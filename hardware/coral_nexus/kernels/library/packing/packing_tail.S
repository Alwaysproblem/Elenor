/* K-RVV-PACKING-TAIL / packing_tail: BF16 [N,2] -> [2,N] contiguous transpose, tail tile N=5 of
 * VLMAX 8 (C049 / W5-03).
 *
 * Same sealed equation and code path as packing (Y[c,i] = narrow_rne(widen(X[i,c]))); the
 * differences are the tile constant (N=5), the descriptor byte counts, and the tail mask.
 *
 * REAL MASK (not VL shortening): v0 is loaded with `vle16.v v0` at avl=1 from the 16-bit mask
 * word 0x001F staged in initialized scratch (lanes 0..4 active). Both the narrow and the row
 * stores carry vm=v0.t, and every staged column window is filled to a full 32 B with the
 * sentinel 0x7F810000 (FP32 sNaN) in lanes N..7 — a dropped mask would convert the sentinel
 * (NV flag) and write out-of-window lanes, so the error is measurable. Lanes 0..4 hold the exact
 * logical X bytes read at X + 4i / X + 4i + 2; no Frame guard byte is read.
 *
 * Frame map: in0 X +0x000 (20 B), out Y +0x400 (20 B), scratch +0x800.
 * Scratch (96 B allocated; three disjoint windows, each written once by a scalar loop and read
 * once): W0 [0x000,0x020) col-0 words; W1 [0x020,0x040) col-1 words; mask word [0x040,0x042).
 * Clobbers: t0, t1, t2, t3, t4, t5, v0, v4, v5, v6, v7, v24, v25.
 */
#include "cn_csrs.inc"
#include "c049_rvv.inc"

  .section .text._start,"ax",@progbits
  .option norvc
  .globl packing_tail
  .type packing_tail, @function
packing_tail:

  CN_MFE_SUBMIT 0
  CN_WAIT 0

  addi t0, a0, 0            /* X */
  li t2, 2048
  add t2, a0, t2            /* scratch base = W0 */
  addi t5, t2, 32           /* W1 */

  /* stage the 16-bit lane mask and load it into v0 (lanes 0..4 active) */
  li t4, 31                 /* 0x001F */
  sh t4, 64(t2)
  addi t1, t2, 64
  vsetivli zero, 1, e16, m1, ta, ma
  vle16.v v0, (t1)

  /* W0: widen(X[:,0]) for rows 0..4, then 3 sNaN sentinel words (lanes 5..7) */
  vsetivli zero, 8, e32, m2, ta, ma
  li t3, 5
1:
  lhu t4, 0(t0)
  slli t4, t4, 16
  sw t4, 0(t2)
  addi t0, t0, 4
  addi t2, t2, 4
  addi t3, t3, -1
  bne t3, x0, 1b
  li t4, 0x7F810000         /* FP32 sNaN sentinel */
  li t3, 3
3:
  sw t4, 0(t2)
  addi t2, t2, 4
  addi t3, t3, -1
  bne t3, x0, 3b
  addi t2, t2, -32
  vle32.v v4, (t2)          /* v4:v5 = widen(X[:,0]) + sentinels */

  /* W1: widen(X[:,1]) for rows 0..4, then 3 sNaN sentinel words */
  addi t0, a0, 2
  li t3, 5
2:
  lhu t4, 0(t0)
  slli t4, t4, 16
  sw t4, 0(t5)
  addi t0, t0, 4
  addi t5, t5, 4
  addi t3, t3, -1
  bne t3, x0, 2b
  li t4, 0x7F810000
  li t3, 3
4:
  sw t4, 0(t5)
  addi t5, t5, 4
  addi t3, t3, -1
  bne t3, x0, 4b
  addi t5, t5, -32
  vle32.v v6, (t5)          /* v6:v7 = widen(X[:,1]) + sentinels */

  CN_SIGNAL_PHASE 0         /* input_released: no X Frame byte is read after this */

  /* identity roundtrip under the REAL v0 mask: masked narrow + masked row stores */
  vsetivli zero, 8, e16, m1, ta, ma
  vfncvtbf16.f.f.w v24, v4, v0.t
  vfncvtbf16.f.f.w v25, v6, v0.t
  li t1, 1024
  add t1, a0, t1            /* Y row 0 */
  vse16.v v24, (t1), v0.t   /* exactly 5 logical elements = 10 B */
  li t4, 10                 /* 2N bytes = row stride */
  add t4, t1, t4
  vse16.v v25, (t4), v0.t   /* Y row 1 */

  CN_MFE_SUBMIT 1
  CN_WAIT 1
  CN_SIGNAL_PHASE 1
  CN_TASK_RET

  .size packing_tail, . - packing_tail

  .globl _start
  .set _start, packing_tail
