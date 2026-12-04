/* K-RVV-PACKING / packing: BF16 [N,2] -> [2,N] contiguous transpose, full tile N=8 (C049 / W5-03).
 *
 * Equation (binding-sealed, identical full/tail): Y[c,i] = narrow_rne(widen(X[i,c])) — the exact
 * identity roundtrip per element plus a pure layout transpose. widen = raw bit expansion
 * (lhu/slli/sw, exact, no flags); the narrow is an explicit masked vfncvtbf16.f.f.w (RNE, no
 * flags for exactly-representable values) and the stores are masked vse16.v.
 *
 * REAL MASK EVIDENCE (Main requirement, not VL shortening): the lane predicate lives in v0, built
 * from a 16-bit mask word staged in explicitly initialized scratch and loaded with `vle16.v v0`
 * at avl=1 (reads exactly 2 initialized scratch bytes). The mask value is 0x00FF here (all 8 lanes
 * active) and 0x001F in the tail image (lanes 0..4). Both masked ops (narrow and store) carry
 * vm=v0.t. Every staged column window is filled to the full 32 B: in the tail image lanes N..7
 * receive the sentinel 0x7F810000 (an FP32 sNaN), so a silently dropped mask (vm forced to 1)
 * would convert the sentinel and raise NV (and write out-of-window lanes) and is detected; lanes
 * 0..N-1 always hold the logical X bytes.
 *
 * Frame map: in0 X +0x000 (32 B), out Y +0x400 (32 B), scratch +0x800.
 * Scratch (96 B allocated; THREE disjoint windows, no same-address reuse across the split scalar
 * and vector LSUs — each is written once by a scalar loop and read once by vle16.v/vle32.v):
 *   W0 [0x000,0x020) widen(X[:,0]) words (X[i,0] at X + 4i);
 *   W1 [0x020,0x040) widen(X[:,1]) words (X[i,1] at X + 4i + 2);
 *   mask word [0x040,0x042).
 *
 * Helper chain: mfe_submit/wait 0 (X), mask + all input consumption, signal_phase 0,
 * masked narrow + masked row stores (row 0 at Y + 0, row 1 at Y + 2N), mfe_submit/wait 1 (Y,
 * exact 32 B), signal_phase 1, task_ret 0 (last instruction).
 * Clobbers: t0, t1, t2, t3, t4, t5, v0, v4, v5, v6, v7, v24, v25.
 */
#include "cn_csrs.inc"
#include "c049_rvv.inc"

  .section .text._start,"ax",@progbits
  .option norvc
  .globl packing
  .type packing, @function
packing:

  CN_MFE_SUBMIT 0
  CN_WAIT 0

  addi t0, a0, 0            /* X */
  li t2, 2048
  add t2, a0, t2            /* scratch base = W0 */
  addi t5, t2, 32           /* W1 */

  /* stage the 16-bit lane mask and load it into v0 (avl=1 reads exactly 2 scratch bytes) */
  li t4, 255                /* 0x00FF: all 8 lanes active */
  sh t4, 64(t2)
  addi t1, t2, 64
  vsetivli zero, 1, e16, m1, ta, ma
  vle16.v v0, (t1)

  /* W0: widen(X[:,0]) words */
  vsetivli zero, 8, e32, m2, ta, ma
  li t3, 8
1:
  lhu t4, 0(t0)
  slli t4, t4, 16
  sw t4, 0(t2)
  addi t0, t0, 4
  addi t2, t2, 4
  addi t3, t3, -1
  bne t3, x0, 1b
  addi t2, t2, -32
  vle32.v v4, (t2)          /* v4:v5 = widen(X[:,0]) */

  /* W1: widen(X[:,1]) words */
  addi t0, a0, 2
  li t3, 8
2:
  lhu t4, 0(t0)
  slli t4, t4, 16
  sw t4, 0(t5)
  addi t0, t0, 4
  addi t5, t5, 4
  addi t3, t3, -1
  bne t3, x0, 2b
  addi t5, t5, -32
  vle32.v v6, (t5)          /* v6:v7 = widen(X[:,1]) */

  CN_SIGNAL_PHASE 0         /* input_released: no X Frame byte is read after this */

  /* identity roundtrip under the REAL v0 mask: masked narrow + masked row stores */
  vsetivli zero, 8, e16, m1, ta, ma
  vfncvtbf16.f.f.w v24, v4, v0.t
  vfncvtbf16.f.f.w v25, v6, v0.t
  li t1, 1024
  add t1, a0, t1            /* Y row 0 */
  vse16.v v24, (t1), v0.t   /* exactly N logical elements */
  li t4, 16                 /* 2N bytes = row stride */
  add t4, t1, t4
  vse16.v v25, (t4), v0.t   /* Y row 1 */

  CN_MFE_SUBMIT 1
  CN_WAIT 1
  CN_SIGNAL_PHASE 1
  CN_TASK_RET

  .size packing, . - packing

/* The family link scripts keep ENTRY(_start); _start is a symbol alias at offset 0. */
  .globl _start
  .set _start, packing
