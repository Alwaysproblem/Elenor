/* K-RVV-RECURRENCE-TAIL / recurrence_kv_tail: gated KV-cache state FMA recurrence, tail T=8, N=5 (C051).
 *
 * Equation (binding-sealed, identical full/tail):
 *   Y[t,i] = narrow_rne(recurrence_fma_rne(s_init_f32, B[0:t+1,i], X[0:t+1,i]))
 *
 * Frame map: in0 X +0x000 (80 B), in1 B +0x400 (80 B), out Y +0x800 (80 B),
 *            scratch +0xC00 (544 B: 8x32 B S_X, 8x32 B S_B, 32 B S_INIT).
 * Each staging loop reads exact 5 BF16 (10 B) per row and initializes all 32 B of each stripe.
 */
#include "cn_csrs.inc"
#include "c049_rvv.inc"

  .section .text._start,"ax",@progbits
  .option norvc
  .globl recurrence_kv_tail
  .type recurrence_kv_tail, @function
recurrence_kv_tail:

  CN_MFE_SUBMIT 0
  CN_WAIT 0
  CN_MFE_SUBMIT 1
  CN_WAIT 1

  li t2, 3072
  add t2, a0, t2            /* scratch base */

  /* Stage widen(X[0:8, 0:5]) -> 8x32 B stripes in S_X [0..256) */
  addi t0, a0, 0
  addi t5, t2, 0
  li t3, 8
1:
  lhu t4, 0(t0)
  slli t4, t4, 16
  sw t4, 0(t5)
  lhu t4, 2(t0)
  slli t4, t4, 16
  sw t4, 4(t5)
  lhu t4, 4(t0)
  slli t4, t4, 16
  sw t4, 8(t5)
  lhu t4, 6(t0)
  slli t4, t4, 16
  sw t4, 12(t5)
  lhu t4, 8(t0)
  slli t4, t4, 16
  sw t4, 16(t5)
  sw x0, 20(t5)
  sw x0, 24(t5)
  sw x0, 28(t5)
  addi t0, t0, 10
  addi t5, t5, 32
  addi t3, t3, -1
  bne t3, x0, 1b

  /* Stage widen(B[0:8, 0:5]) -> 8x32 B stripes in S_B [256..512) */
  li t0, 1024
  add t0, a0, t0
  addi t5, t2, 256
  li t3, 8
2:
  lhu t4, 0(t0)
  slli t4, t4, 16
  sw t4, 0(t5)
  lhu t4, 2(t0)
  slli t4, t4, 16
  sw t4, 4(t5)
  lhu t4, 4(t0)
  slli t4, t4, 16
  sw t4, 8(t5)
  lhu t4, 6(t0)
  slli t4, t4, 16
  sw t4, 12(t5)
  lhu t4, 8(t0)
  slli t4, t4, 16
  sw t4, 16(t5)
  sw x0, 20(t5)
  sw x0, 24(t5)
  sw x0, 28(t5)
  addi t0, t0, 10
  addi t5, t5, 32
  addi t3, t3, -1
  bne t3, x0, 2b

  /* Initialize S_INIT [512..544) = +0.0 (FP32) */
  addi t5, t2, 512
  CN_ZERO_SCRATCH_32 t5

  CN_SIGNAL_PHASE 0         /* input_released */

  /* Seed S_{-1} = +0.0 in v12:v13, then 4 ping-pong pairs = 8 FMA steps at avl=5 */
  vsetivli zero, 5, e32, m2, ta, ma
  vle32.v v12, (t5)
  addi t0, t2, 0
  addi t6, t2, 256
  li t1, 2048
  add t1, a0, t1            /* Y cursor */
  li t3, 4
3:
  /* Even step 2k */
  vsetivli zero, 5, e32, m2, ta, ma
  vle32.v v4, (t0)
  vle32.v v8, (t6)
  vfmacc.vv v4, v8, v12
  vsetivli zero, 5, e16, m1, ta, ma
  vfncvtbf16.f.f.w v24, v4
  vse16.v v24, (t1)
  addi t0, t0, 32
  addi t6, t6, 32
  addi t1, t1, 10

  /* Odd step 2k+1 */
  vsetivli zero, 5, e32, m2, ta, ma
  vle32.v v12, (t0)
  vle32.v v8, (t6)
  vfmacc.vv v12, v8, v4
  vsetivli zero, 5, e16, m1, ta, ma
  vfncvtbf16.f.f.w v24, v12
  vse16.v v24, (t1)
  addi t0, t0, 32
  addi t6, t6, 32
  addi t1, t1, 10

  addi t3, t3, -1
  bne t3, x0, 3b

  CN_MFE_SUBMIT 2
  CN_WAIT 2
  CN_SIGNAL_PHASE 1
  CN_TASK_RET

  .size recurrence_kv_tail, . - recurrence_kv_tail

  .globl _start
  .set _start, recurrence_kv_tail
