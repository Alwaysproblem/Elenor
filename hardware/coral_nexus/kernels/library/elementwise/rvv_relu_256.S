/* K-RVV-RELU / rvv_relu_256: 256-element BF16 ReLU (non-fused Variant A stage 2 for
 * 16x16 matmul blocks). Equation: Y[i] = narrow_rne(maxNum(X[i], +0.0)).
 *
 * Frame map: in0 X +0 (512 B), out Y +1024 (512 B), scratch +2048 (1056 B:
 *   window 0 [+2048, +2080) = +0.0 FP32 vector, window 1 [+2080, +3104) = 256 FP32 widen(X)).
 */
#include "cn_csrs.inc"
#include "c049_rvv.inc"

  .section .text._start,"ax",@progbits
  .option norvc
  .globl rvv_relu_256
  .type rvv_relu_256, @function
rvv_relu_256:
  CN_MFE_SUBMIT 0
  CN_WAIT 0

  li t2, 2048
  add t2, a0, t2
  CN_ZERO_SCRATCH_32 t2
  vsetivli zero, 8, e32, m2, ta, ma
  vle32.v v6, (t2)

  addi t2, t2, 32
  addi t0, a0, 0
  li t3, 256
1:
  lhu t4, 0(t0)
  slli t4, t4, 16
  sw t4, 0(t2)
  addi t0, t0, 2
  addi t2, t2, 4
  addi t3, t3, -1
  bne t3, x0, 1b

  CN_SIGNAL_PHASE 0

  li t0, 2080
  add t0, a0, t0
  li t1, 1024
  add t1, a0, t1
  li t3, 32
2:
  vsetivli zero, 8, e32, m2, ta, ma
  vle32.v v4, (t0)
  vfmax.vv v4, v4, v6
  vsetivli zero, 8, e16, m1, ta, ma
  vfncvtbf16.f.f.w v24, v4
  vse16.v v24, (t1)
  addi t0, t0, 32
  addi t1, t1, 16
  addi t3, t3, -1
  bne t3, x0, 2b

  CN_MFE_SUBMIT 1
  CN_WAIT 1
  CN_SIGNAL_PHASE 1
  CN_TASK_RET

  .size rvv_relu_256, . - rvv_relu_256

  .globl _start
  .set _start, rvv_relu_256
