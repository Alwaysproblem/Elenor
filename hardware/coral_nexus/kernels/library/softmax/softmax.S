/* K-RVV-SOFTMAX / softmax: numerically stable BF16 softmax, full N=16 (two 8-lane windows) (C050).
 *
 * Equation (binding-sealed, identical full/tail):
 *   Y[i] = narrow_rne(exp_approx(X[i] - foldl(maxNum, -inf, X[0:N])) /
 *                     foldl(fadd_rne, +0.0, exp_approx(X[0:N] - foldl(maxNum, -inf, X[0:N]))))
 *
 * Frame map: in0 X +0x000 (32 B), out Y +0x400 (32 B), scratch +0x800 (896 B):
 *   [0..512)   S_Xrep[0..15]: each widen(X[i]) broadcast across 8 f32 words (written once)
 *   [512..576) S_Xvec[0..1]:  packed 8-lane f32 windows of widen(X) (written once)
 *   [576..608) K_NEGINF:      0xff800000 x 8
 *   [608..640) K_ZERO:        0x00000000 x 8
 *   [640..832) K_EXP:         6 x 32 B constant stripes for CN_EXP_APPROX
 */
#include "cn_csrs.inc"
#include "c049_rvv.inc"
#include "c050_rvv.inc"

  .section .text._start,"ax",@progbits
  .option norvc
  .globl softmax
  .type softmax, @function
softmax:

  CN_MFE_SUBMIT 0
  CN_WAIT 0

  addi t0, a0, 0            /* X */
  li t2, 2048
  add t2, a0, t2            /* scratch base */
  addi t5, t2, 0            /* S_Xrep cursor */
  addi t1, t2, 512          /* S_Xvec cursor */
  li t3, 16
1:
  lhu t4, 0(t0)
  slli t4, t4, 16
  sw t4, 0(t1)
  CN_FILL_STRIPE_32 t4, t5
  addi t0, t0, 2
  addi t1, t1, 4
  addi t3, t3, -1
  bne t3, x0, 1b

  /* Stage read-only broadcast constants (each word written once before phase 0). */
  addi t5, t2, 576
  li t4, 0xff800000         /* -inf */
  CN_FILL_STRIPE_32 t4, t5
  CN_FILL_STRIPE_32 x0, t5  /* +0.0 */
  li t4, 0xc1a00000         /* -20.0 (z_floor) */
  CN_FILL_STRIPE_32 t4, t5
  li t4, 0x3c800000         /* 1/64 (scale) */
  CN_FILL_STRIPE_32 t4, t5
  li t4, 0x3d2aaaab         /* 1/24 (c4) */
  CN_FILL_STRIPE_32 t4, t5
  li t4, 0x3e2aaaab         /* 1/6  (c3) */
  CN_FILL_STRIPE_32 t4, t5
  li t4, 0x3f000000         /* 1/2  (c2) */
  CN_FILL_STRIPE_32 t4, t5
  li t4, 0x3f800000         /* 1.0  (c1, c0) */
  CN_FILL_STRIPE_32 t4, t5

  CN_SIGNAL_PHASE 0         /* input_released */

  addi t6, t2, 640          /* kexp_base */
  vsetivli zero, 8, e32, m2, ta, ma

  /* Pass 1: ascending maxNum reduction -> v12 = [max]*8 */
  addi t5, t2, 576
  vle32.v v12, (t5)
  addi t0, t2, 0
  li t3, 16
2:
  vle32.v v4, (t0)
  vfmax.vv v12, v12, v4
  addi t0, t0, 32
  addi t3, t3, -1
  bne t3, x0, 2b

  /* Pass 2: ascending sum of exp_approx(X[i] - max) -> v14 = [sum]*8 */
  addi t5, t2, 608
  vle32.v v14, (t5)
  addi t0, t2, 0
  li t3, 16
3:
  vle32.v v4, (t0)
  vfsub.vv v6, v4, v12
  CN_EXP_APPROX v6, v6, v8, v10, t6
  vfadd.vv v14, v14, v8
  addi t0, t0, 32
  addi t3, t3, -1
  bne t3, x0, 3b

  /* Pass 3: SIMD normalize, RNE narrow, and exact Y stores (window 0 + window 1). */
  li t1, 1024
  add t1, a0, t1            /* Y */

  addi t5, t2, 512          /* S_Xvec[0] */
  vle32.v v4, (t5)
  vfsub.vv v6, v4, v12
  CN_EXP_APPROX v6, v6, v8, v10, t6
  vfdiv.vv v8, v8, v14
  vsetivli zero, 8, e16, m1, ta, ma
  vfncvtbf16.f.f.w v24, v8
  vse16.v v24, (t1)

  vsetivli zero, 8, e32, m2, ta, ma
  addi t5, t2, 544          /* S_Xvec[1] */
  vle32.v v4, (t5)
  vfsub.vv v6, v4, v12
  CN_EXP_APPROX v6, v6, v8, v10, t6
  vfdiv.vv v8, v8, v14
  vsetivli zero, 8, e16, m1, ta, ma
  vfncvtbf16.f.f.w v24, v8
  addi t1, t1, 16
  vse16.v v24, (t1)

  CN_MFE_SUBMIT 1
  CN_WAIT 1
  CN_SIGNAL_PHASE 1
  CN_TASK_RET

  .size softmax, . - softmax

  .globl _start
  .set _start, softmax
