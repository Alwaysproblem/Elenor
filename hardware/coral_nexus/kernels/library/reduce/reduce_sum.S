/* K-RVV-REDUCE-SUM / reduce_sum: BF16 sum reduction to one BF16, full tile N=8 (C049 / W5-03).
 *
 * Equation (binding-sealed, identical full/tail): Y[0] = narrow_rne(foldl(fadd_rne, +0.0, X[0:N]))
 * — a strictly ascending left fold with exactly one fadd rounding per element, seeded with +0.0.
 * widen(X[i]) = raw bit expansion (lhu/slli/sw, exact, no flags); the accumulator is a real RVV
 * FP32 vfadd.vv at avl=1 (one vfadd.vv witness per ascending element, in order); the result is
 * the explicit vfncvtbf16.f.f.w RNE narrow. No scalar FP instruction anywhere.
 * frm untouched (RNE default), fflags never read.
 *
 * Frame map: in0 X +0x000 (16 B), out Y +0x400 (2 B: a single BF16), scratch +0x800.
 * Scratch (64 B allocated; no same-address reuse across the split scalar and vector LSUs — every
 * staging slot is written once by the scalar loop and read once by its vle32.v):
 *   window 0 [0x000,0x020): the N widen(X[i]) words, slot i at 4*i, each touched once;
 *   window 1 [0x020,0x024): the +0.0 accumulator seed word (sw x0, read once by vle32.v).
 *
 * Helper chain: mfe_submit/wait 0 (X), input consumption (the staging loop), signal_phase 0,
 * the ordered fold, narrow + vse16.v (2 B), mfe_submit/wait 1 (Y, exact 2 B), signal_phase 1,
 * task_ret 0 (last instruction).
 * Clobbers: t0, t1, t2, t3, t4, t5, v4, v5, v6, v7, v24.
 */
#include "cn_csrs.inc"
#include "c049_rvv.inc"

  .section .text._start,"ax",@progbits
  .option norvc
  .globl reduce_sum
  .type reduce_sum, @function
reduce_sum:

  CN_MFE_SUBMIT 0
  CN_WAIT 0

  addi t0, a0, 0            /* X */
  li t2, 2048
  add t2, a0, t2            /* scratch window 0 */
  sw x0, 32(t2)             /* +0.0 seed word in window 1 */

  /* consume X: each slot 4*i receives widen(X[i]) exactly once */
  vsetivli zero, 8, e32, m2, ta, ma
  li t3, 8
1:
  lhu t4, 0(t0)
  slli t4, t4, 16
  sw t4, 0(t2)
  addi t0, t0, 2
  addi t2, t2, 4
  addi t3, t3, -1
  bne t3, x0, 1b
  addi t2, t2, -32          /* back to slot 0 */

  CN_SIGNAL_PHASE 0         /* input_released: no X Frame byte is read after this */

  /* seed the accumulator from window 1, then fold ascending with one vfadd.vv per element */
  addi t5, t2, 32
  vsetivli zero, 1, e32, m2, ta, ma
  vle32.v v6, (t5)          /* v6 lane 0 = +0.0 */
  li t3, 8
2:
  vle32.v v4, (t2)          /* widen(X[i]) from its own slot */
  vfadd.vv v6, v6, v4       /* acc = acc + X[i] (one rounding per ascending step) */
  addi t2, t2, 4
  addi t3, t3, -1
  bne t3, x0, 2b

  /* explicit RNE narrow of the fold result, then the exact 2-byte store */
  vsetivli zero, 1, e16, m1, ta, ma
  vfncvtbf16.f.f.w v24, v6
  li t1, 1024
  add t1, a0, t1            /* Y */
  vse16.v v24, (t1)

  CN_MFE_SUBMIT 1
  CN_WAIT 1
  CN_SIGNAL_PHASE 1
  CN_TASK_RET

  .size reduce_sum, . - reduce_sum

/* The family link scripts keep ENTRY(_start); _start is a symbol alias at offset 0. */
  .globl _start
  .set _start, reduce_sum
