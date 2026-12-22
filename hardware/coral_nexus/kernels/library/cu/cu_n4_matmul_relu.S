/* Ex4 (cu_n4_matmul_relu): Full-width 16x32x32 BF16 matmul + 64x8 RVV ReLU fusion under policy v4.
 *
 * Frame map (Plan §5.2, reserved = 6,144 B):
 *   A 0:1024 ([32,16] K-major), B 1024:2048 (B0 1024:1024, B1 2048:1024),
 *   Y 3072:1024 (Y0 3072:512, Y1 3584:512),
 *   C scratch 4096:1024 (C0 4096:512, C1 4608:512, never published to L2),
 *   zero scratch 5120:32 (8 x +0.0 FP32 words, initialized before CU_V4_OPEN_DUAL_CHAINS so
 *   zero scalar stores follow CN_WAIT 3/4 and MATRIX_LAST_USE triggers cleanly).
 *
 * Computes Y = N(fmax(W(N(M(A, B))), +0.0)):
 *   1. Dual-chain full-width (tn=16) shared-A matmul (16,384 MACs/ctx) drained as BF16 to C.
 *   2. CN_WAIT 3; CN_WAIT 4 settles both chains and fires MATRIX_LAST_USE before RVV ReLU.
 *   3. 64 stripes x 8 BF16 elements (16 iterations x 4 unrolled):
 *      vle16.v -> vzext.vf2 -> vsll.vi 16 -> vfmax.vv(+0.0) -> vfncvtbf16.f.f.w -> vse16.v to Y.
 *   4. Single outbound MOVE Y 3072:1024 -> L2 Y, CN_WAIT 5, OUTPUT_READY, TASK_RET.
 */
#include "cu_n4_common.inc"

.macro EX4_STEP_ODD
  CU_V4_LOAD_TK2 t0,v8,v12
  CU_V4_LOAD_TK2 t1,v16,v20
  CU_V4_SELECT 2
  VTFMM_ALT 0,10,18
  CU_V4_LOAD_TK2 a1,v24,v28
  CU_V4_SELECT 3
  VTFMM_ALT 0,10,26
.endm

.macro EX4_STEP_EVEN
  CU_V4_LOAD_TK2 t0,v10,v14
  CU_V4_LOAD_TK2 t1,v18,v22
  CU_V4_SELECT 2
  VTFMM_ALT 0,8,16
  CU_V4_LOAD_TK2 a1,v26,v30
  CU_V4_SELECT 3
  VTFMM_ALT 0,8,24
.endm

.macro EX4_RELU_STRIPE
  vsetivli zero,8,e16,m1,ta,ma
  vle16.v v2,(t3)
  vsetivli zero,8,e32,m2,ta,ma
  vzext.vf2 v4,v2
  vsll.vi v6,v4,16
  vfmax.vv v10,v6,v8
  vsetivli zero,8,e16,m1,ta,ma
  vfncvtbf16.f.f.w v24,v10
  vse16.v v24,(t1)
  addi t3,t3,16
  addi t1,t1,16
.endm

CU_V4_ENTRY cu_n4_matmul_relu
  CU_V4_MOVE_SYNC 0
  CU_V4_MOVE_SYNC 1

  /* Initialize +0.0 FP32 scratch before matrix phase so MATRIX_LAST_USE sees lsu_outstanding == 0. */
  CU_V4_ADD_A0 t2,5120
  CN_ZERO_SCRATCH_32 t2

  CU_V4_OPEN_DUAL_CHAINS 2,3,4,0,1

  CU_V4_ADD_A0 t0,0
  CU_V4_ADD_A0 t1,1024
  CU_V4_ADD_A0 a1,2048

  /* Pair 0: load shared A once + B0/B1 into Even buffers, issue both chains, then prime Pair 1. */
  CU_V4_LOAD_TK2 t0,v8,v12
  CU_V4_LOAD_TK2 t1,v16,v20
  CU_V4_SELECT 2
  VTFMM_ALT 0,8,16
  CU_V4_LOAD_TK2 a1,v24,v28
  CU_V4_SELECT 3
  VTFMM_ALT 0,8,24

  CU_V4_LOAD_TK2 t0,v10,v14
  CU_V4_LOAD_TK2 t1,v18,v22
  CU_V4_LOAD_TK2 a1,v26,v30

  /* Pairs 1..14 (7 odd/even iterations = 14 TK2 pairs per chain; Pair 15 ends resident in Odd). */
  li t3,7
.Lk_ex4:
  EX4_STEP_ODD
  EX4_STEP_EVEN
  addi t3,t3,-1
  bne t3,x0,.Lk_ex4

  /* Pair 15 (full width tn=16 on both chains, no tail reduction). */
  CU_V4_SELECT 2
  VTFMM_ALT 0,10,18
  CU_V4_SELECT 3
  VTFMM_ALT 0,10,26

  CN_SIGNAL_PHASE 0
  CU_V4_DRAIN_CHAIN 0,4,4096
  CU_V4_DRAIN_CHAIN 1,5,4608
  CN_WAIT 3
  CN_WAIT 4

  /* Post-MATRIX_LAST_USE serial RVV ReLU: 64 stripes x 8 BF16 elements (C 4096 -> Y 3072). */
  CU_V4_ADD_A0 t2,5120
  vsetivli zero,8,e32,m2,ta,ma
  vle32.v v8,(t2)
  CU_V4_ADD_A0 t3,4096
  CU_V4_ADD_A0 t1,3072
  li t0,16
.Lrelu_ex4:
  .rept 4
    EX4_RELU_STRIPE
  .endr
  addi t0,t0,-1
  bne t0,x0,.Lrelu_ex4

  CU_V4_FINISH 5
