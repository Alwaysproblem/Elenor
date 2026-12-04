/* K-RVV-RELU / rvv_relu: BF16 elementwise ReLU, full tile N=8 (C049 / W5-03).
 *
 * Equation (binding-sealed, identical full/tail): Y[i] = narrow_rne(maxNum(X[i], +0.0)).
 * widen(X) = raw bit expansion (lhu/slli/sw, exact, no flags) staged in scratch; the max is a
 * real vector vfmax.vv against a +0.0 FP32 vector captured from the explicitly zeroed scratch
 * window (vle32.v of sw-x0 words). C047 fminmax_s semantics: qNaN -> +0.0; sNaN -> NV flag and
 * +0.0; -0.0 -> +0.0; x < +0 -> +0.0; x >= +0 -> x (including +Inf and +subnormal). The tail is
 * the explicit vfncvtbf16.f.f.w RNE narrow. frm untouched (RNE default), fflags never read.
 *
 * Frame map: in0 X +0x000 (16 B), out Y +0x400 (16 B), scratch +0x800.
 * Scratch (64 B: TWO disjoint 32-byte windows, no same-address reuse across the split scalar and
 * vector LSUs):
 *   window 0 [0x000,0x020): CN_ZERO_SCRATCH_32 -> vle32.v v6 = +0.0 vector (one RAW handoff);
 *   window 1 [0x020,0x040): widen(X) as 8 FP32 words -> vle32.v v4 (one RAW handoff).
 *
 * Helper chain: mfe_submit/wait 0 (X), input consumption, signal_phase 0 (input_released),
 * compute + vse16.v, mfe_submit/wait 1 (Y, exact 16 B), signal_phase 1, task_ret 0 (last
 * instruction). The vse16.v is adjacent to mfe_submit 1 (settled-store gate; no nop/fence).
 * Clobbers: t0, t1, t2, t3, t4, v4, v5, v6, v7, v24.
 */
#include "cn_csrs.inc"
#include "c049_rvv.inc"

  .section .text._start,"ax",@progbits
  .option norvc
  .globl rvv_relu
  .type rvv_relu, @function
rvv_relu:

  CN_MFE_SUBMIT 0
  CN_WAIT 0

  li t2, 2048
  add t2, a0, t2            /* scratch window 0 */
  CN_ZERO_SCRATCH_32 t2     /* +0.0 FP32 words; every window-0 byte initialized */

  /* capture the +0.0 vector from window 0 */
  vsetivli zero, 8, e32, m2, ta, ma
  vle32.v v6, (t2)          /* v6:v7 = +0.0 vector */

  /* consume X into window 1 (disjoint): scratch[32+4i] = widen(X[i]) */
  addi t2, t2, 32
  addi t0, a0, 0            /* X */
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
  vle32.v v4, (t2)          /* v4:v5 = widen(X) from window 1 */

  CN_SIGNAL_PHASE 0         /* input_released: no X Frame byte is read after this */

  /* compute: real vector maxNum against +0.0 (NV on sNaN), then the explicit RNE narrow */
  vfmax.vv v4, v4, v6
  vsetivli zero, 8, e16, m1, ta, ma
  vfncvtbf16.f.f.w v24, v4
  li t1, 1024
  add t1, a0, t1            /* Y */
  vse16.v v24, (t1)

  CN_MFE_SUBMIT 1
  CN_WAIT 1
  CN_SIGNAL_PHASE 1
  CN_TASK_RET

  .size rvv_relu, . - rvv_relu

/* The family link scripts keep ENTRY(_start); _start is a symbol alias at offset 0. */
  .globl _start
  .set _start, rvv_relu
