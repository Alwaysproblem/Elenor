/* K-RVV-RECURRENCE / recurrence_kv: gated KV-cache state FMA recurrence, full T=8, N=8 (C051).
 *
 * Equation (binding-sealed, identical full/tail):
 *   Y[t,i] = narrow_rne(recurrence_fma_rne(s_init_f32, B[0:t+1,i], X[0:t+1,i]))
 *   S_{-1}[i] = +0.0 (FP32); S_t[i] = fma_rne(widen(B[t,i]), S_{t-1}[i], widen(X[t,i]));
 *   Y[t,i] = narrow_rne(S_t[i]), for t = 0..7, i = 0..7.
 *
 * Frame map: in0 X +0x000 (128 B), in1 B +0x400 (128 B), out Y +0x800 (128 B),
 *            scratch +0xC00 (544 B: S_X [0..256), S_B [256..512), S_INIT [512..544)).
 * T-56: straight-line helper lifecycle + bounded backward loops (zero helpers in loops).
 */
#include "cn_csrs.inc"
#include "c049_rvv.inc"

  .section .text._start,"ax",@progbits
  .option norvc
  .globl recurrence_kv
  .type recurrence_kv, @function
recurrence_kv:

  CN_MFE_SUBMIT 0
  CN_WAIT 0
  CN_MFE_SUBMIT 1
  CN_WAIT 1

  li t2, 3072
  add t2, a0, t2            /* scratch base */

  /* Stage widen(X[0:8, 0:8]) -> S_X [0..256) */
  addi t0, a0, 0
  addi t5, t2, 0
  li t3, 64
1:
  lhu t4, 0(t0)
  slli t4, t4, 16
  sw t4, 0(t5)
  addi t0, t0, 2
  addi t5, t5, 4
  addi t3, t3, -1
  bne t3, x0, 1b

  /* Stage widen(B[0:8, 0:8]) -> S_B [256..512) */
  li t0, 1024
  add t0, a0, t0
  addi t5, t2, 256
  li t3, 64
2:
  lhu t4, 0(t0)
  slli t4, t4, 16
  sw t4, 0(t5)
  addi t0, t0, 2
  addi t5, t5, 4
  addi t3, t3, -1
  bne t3, x0, 2b

  /* Initialize S_INIT [512..544) = +0.0 (FP32) */
  addi t5, t2, 512
  CN_ZERO_SCRATCH_32 t5

  CN_SIGNAL_PHASE 0         /* input_released: no X/B Frame byte read after this */

  /* Seed S_{-1} = +0.0 in v12:v13, then 4 ping-pong pairs = 8 FMA recurrence steps */
  vsetivli zero, 8, e32, m2, ta, ma
  vle32.v v12, (t5)
  addi t0, t2, 0            /* S_X cursor */
  addi t6, t2, 256          /* S_B cursor */
  li t1, 2048
  add t1, a0, t1            /* Y cursor */
  li t3, 4
3:
  /* Even step 2k: v4 = fma_rne(B[2k], v12, X[2k]) */
  vsetivli zero, 8, e32, m2, ta, ma
  vle32.v v4, (t0)
  vle32.v v8, (t6)
  vfmacc.vv v4, v8, v12
  vsetivli zero, 8, e16, m1, ta, ma
  vfncvtbf16.f.f.w v24, v4
  vse16.v v24, (t1)
  addi t0, t0, 32
  addi t6, t6, 32
  addi t1, t1, 16

  /* Odd step 2k+1: v12 = fma_rne(B[2k+1], v4, X[2k+1]) */
  vsetivli zero, 8, e32, m2, ta, ma
  vle32.v v12, (t0)
  vle32.v v8, (t6)
  vfmacc.vv v12, v8, v4
  vsetivli zero, 8, e16, m1, ta, ma
  vfncvtbf16.f.f.w v24, v12
  vse16.v v24, (t1)
  addi t0, t0, 32
  addi t6, t6, 32
  addi t1, t1, 16

  addi t3, t3, -1
  bne t3, x0, 3b

  CN_MFE_SUBMIT 2
  CN_WAIT 2
  CN_SIGNAL_PHASE 1
  CN_TASK_RET

  .size recurrence_kv, . - recurrence_kv

  .globl _start
  .set _start, recurrence_kv
