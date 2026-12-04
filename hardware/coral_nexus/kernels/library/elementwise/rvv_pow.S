/* K-RVV-POW / rvv_pow: BF16 elementwise square x*x, full tile N=8 (C049 / W5-03).
 *
 * Equation (binding-sealed, identical full/tail): Y[i] = narrow_rne(X[i] * X[i]), exponent fixed
 * at 2. widen(X) = raw bit expansion (lhu/slli/sw, exact, no flags) staged in scratch; the
 * product is a real vector vfmul.vv (RNE, one rounding, unfused — no FMA anywhere); the tail is
 * the explicit vfncvtbf16.f.f.w RNE narrow. The pinned OF cell (0x7F00 -> square -> +Inf, OF|NX,
 * 0x7F80) is produced by this exact path. frm untouched (RNE default), fflags never read.
 *
 * Frame map: in0 X +0x000 (16 B), out Y +0x400 (16 B), scratch +0x800 (32 B).
 * Scratch use: [0x000,0x020) widen(X) as 8 FP32 words -> vle32.v v4 (initialized-before-read).
 *
 * Helper chain: mfe_submit/wait 0 (X), input consumption, signal_phase 0, compute + vse16.v,
 * mfe_submit/wait 1 (Y, exact 16 B), signal_phase 1, task_ret 0 (last instruction).
 * Clobbers: t0, t1, t2, t3, t4, v4, v5, v24.
 */
#include "cn_csrs.inc"
#include "c049_rvv.inc"

  .section .text._start,"ax",@progbits
  .option norvc
  .globl rvv_pow
  .type rvv_pow, @function
rvv_pow:

  CN_MFE_SUBMIT 0
  CN_WAIT 0

  addi t0, a0, 0            /* X */
  li t2, 2048
  add t2, a0, t2            /* scratch */
  vsetivli zero, 8, e32, m2, ta, ma

  /* consume X: scratch[4i] = widen(X[i]) (exact bit expansion, no flags) */
  li t3, 8
1:
  lhu t4, 0(t0)
  slli t4, t4, 16
  sw t4, 0(t2)
  addi t0, t0, 2
  addi t2, t2, 4
  addi t3, t3, -1
  bne t3, x0, 1b
  addi t2, t2, -32
  vle32.v v4, (t2)          /* v4:v5 = widen(X) */

  CN_SIGNAL_PHASE 0         /* input_released */

  /* compute: real vector FP32 square (RNE, unfused), then the explicit RNE narrow */
  vfmul.vv v4, v4, v4
  vsetivli zero, 8, e16, m1, ta, ma
  vfncvtbf16.f.f.w v24, v4
  li t1, 1024
  add t1, a0, t1            /* Y */
  vse16.v v24, (t1)

  CN_MFE_SUBMIT 1
  CN_WAIT 1
  CN_SIGNAL_PHASE 1
  CN_TASK_RET

  .size rvv_pow, . - rvv_pow

/* The family link scripts keep ENTRY(_start); _start is a symbol alias at offset 0. */
  .globl _start
  .set _start, rvv_pow
