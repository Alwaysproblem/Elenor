/* K-RVV-SOFTMAX-ONLINE / softmax_online: windowed online BF16 softmax, full N=16 (state_window=8) (C050).
 *
 * Equation (binding-sealed, identical full/tail):
 *   Y[i] = narrow_rne(exp_approx(X[i] - online_max(X[0:N])) / online_sum(X[0:N]))
 *
 * Frame map: in0 X +0x000 (32 B), out Y +0x400 (32 B), scratch +0x800 (896 B).
 * Processes two bounded state_window=8 chunks (W0: 0..7, W1: 8..15) with explicit running
 * max/sum rescaling d <- d * exp_approx(m_prev - m_new) + d_loc before the two-window output pass.
 */
#include "cn_csrs.inc"
#include "c049_rvv.inc"
#include "c050_rvv.inc"

  .section .text._start,"ax",@progbits
  .option norvc
  .globl softmax_online
  .type softmax_online, @function
softmax_online:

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

  /* Initial online state: m_run (v12) = -inf, d_run (v14) = +0.0. */
  addi t5, t2, 576
  vle32.v v12, (t5)
  addi t5, t2, 608
  vle32.v v14, (t5)

  /* Window 0 (state_window = 8, indices 0..7): local max -> online rescale -> local sum. */
  addi t5, t2, 576
  vle32.v v16, (t5)
  addi t0, t2, 0
  li t3, 8
2:
  vle32.v v4, (t0)
  vfmax.vv v16, v16, v4
  addi t0, t0, 32
  addi t3, t3, -1
  bne t3, x0, 2b

  vfmax.vv v18, v12, v16    /* v18 = m_w0 = maxNum(m_0, m_loc0) */
  vfsub.vv v6, v12, v18
  CN_EXP_APPROX v6, v6, v8, v10, t6
  vfmul.vv v14, v14, v8

  addi t5, t2, 608
  vle32.v v20, (t5)
  addi t0, t2, 0
  li t3, 8
3:
  vle32.v v4, (t0)
  vfsub.vv v6, v4, v18
  CN_EXP_APPROX v6, v6, v8, v10, t6
  vfadd.vv v20, v20, v8
  addi t0, t0, 32
  addi t3, t3, -1
  bne t3, x0, 3b
  vfadd.vv v14, v14, v20    /* v14 = d_w0 */

  /* Window 1 (state_window = 8, indices 8..15): local max -> online rescale -> local sum. */
  addi t5, t2, 576
  vle32.v v16, (t5)
  addi t0, t2, 256
  li t3, 8
4:
  vle32.v v4, (t0)
  vfmax.vv v16, v16, v4
  addi t0, t0, 32
  addi t3, t3, -1
  bne t3, x0, 4b

  vfmax.vv v12, v18, v16    /* v12 = m_final = maxNum(m_w0, m_loc1) */
  vfsub.vv v6, v18, v12
  CN_EXP_APPROX v6, v6, v8, v10, t6
  vfmul.vv v14, v14, v8     /* d_w0 * exp_approx(m_w0 - m_final) */

  addi t5, t2, 608
  vle32.v v20, (t5)
  addi t0, t2, 256
  li t3, 8
5:
  vle32.v v4, (t0)
  vfsub.vv v6, v4, v12
  CN_EXP_APPROX v6, v6, v8, v10, t6
  vfadd.vv v20, v20, v8
  addi t0, t0, 32
  addi t3, t3, -1
  bne t3, x0, 5b
  vfadd.vv v14, v14, v20    /* v14 = d_final */

  /* Output pass: SIMD normalize, RNE narrow, exact Y stores (window 0 + window 1). */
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

  .size softmax_online, . - softmax_online

  .globl _start
  .set _start, softmax_online
