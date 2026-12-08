/* K-RVV-SCAN-TAIL / scan_prefix_tail: bounded in-order prefix-sum scan, tail T=16, N=5 (C051).
 *
 * Equation (binding-sealed, identical full/tail, no reassociation):
 *   Y[t,i] = narrow_rne(scan_add_rne(s_init_f32, X[0:t+1,i]))
 *
 * Frame map: in0 X +0x000 (160 B), out Y +0x400 (160 B),
 *            scratch +0x800 (544 B: 16x32 B S_X, 32 B S_INIT).
 */
#include "cn_csrs.inc"
#include "c049_rvv.inc"

  .section .text._start,"ax",@progbits
  .option norvc
  .globl scan_prefix_tail
  .type scan_prefix_tail, @function
scan_prefix_tail:

  CN_MFE_SUBMIT 0
  CN_WAIT 0

  li t2, 2048
  add t2, a0, t2            /* scratch base */

  /* Stage widen(X[0:16, 0:5]) -> 16x32 B stripes in S_X [0..512) */
  addi t0, a0, 0
  addi t5, t2, 0
  li t3, 16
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

  /* Initialize S_INIT [512..544) = +0.0 (FP32) */
  addi t5, t2, 512
  CN_ZERO_SCRATCH_32 t5

  CN_SIGNAL_PHASE 0         /* input_released */

  /* Seed S_{-1} = +0.0 in v12:v13, then 16 strictly in-order prefix-sum steps at avl=5 */
  vsetivli zero, 5, e32, m2, ta, ma
  vle32.v v12, (t5)
  addi t0, t2, 0            /* S_X cursor */
  li t1, 1024
  add t1, a0, t1            /* Y cursor */
  li t3, 16
2:
  vsetivli zero, 5, e32, m2, ta, ma
  vle32.v v4, (t0)
  vfadd.vv v12, v12, v4
  vsetivli zero, 5, e16, m1, ta, ma
  vfncvtbf16.f.f.w v24, v12
  vse16.v v24, (t1)
  addi t0, t0, 32
  addi t1, t1, 10
  addi t3, t3, -1
  bne t3, x0, 2b

  CN_MFE_SUBMIT 1
  CN_WAIT 1
  CN_SIGNAL_PHASE 1
  CN_TASK_RET

  .size scan_prefix_tail, . - scan_prefix_tail

  .globl _start
  .set _start, scan_prefix_tail
