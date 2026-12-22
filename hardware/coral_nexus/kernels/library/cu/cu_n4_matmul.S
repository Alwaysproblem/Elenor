/* Ex2 (cu_n4_matmul): Full-width 16x32x32 BF16 matmul (2 chains x 16x16x32) under policy v4.
 *
 * Frame map: A 0:1024 ([32,16] K-major), B 1024:2048 (B0 1024:1024, B1 2048:1024), Y 3072:1024
 * (Y0 3072:512, Y1 3584:512), zero scratch (reserved = 4096 B).
 *
 * A is moved ONCE (action 0) and loaded ONCE per TK2 pair into shared VRF double buffers
 * (even: v8/v12, odd: v10/v14) consumed by both Chain 0 (B0: v16/v20, v18/v22) and Chain 1
 * (B1: v24/v28, v26/v30). All 16 TK2 pairs per chain run full width (tn=16, no tail reduction)
 * in strict monotonic K order, then drain directly to Y0/Y1 with zero identity post-op.
 */
#include "cu_n4_common.inc"

.macro EX2_STEP_ODD
  CU_V4_LOAD_TK2 t0,v8,v12
  CU_V4_LOAD_TK2 t1,v16,v20
  CU_V4_SELECT 2
  VTFMM_ALT 0,10,18
  CU_V4_LOAD_TK2 a1,v24,v28
  CU_V4_SELECT 3
  VTFMM_ALT 0,10,26
.endm

.macro EX2_STEP_EVEN
  CU_V4_LOAD_TK2 t0,v10,v14
  CU_V4_LOAD_TK2 t1,v18,v22
  CU_V4_SELECT 2
  VTFMM_ALT 0,8,16
  CU_V4_LOAD_TK2 a1,v26,v30
  CU_V4_SELECT 3
  VTFMM_ALT 0,8,24
.endm

CU_V4_ENTRY cu_n4_matmul
  CU_V4_MOVE_SYNC 0
  CU_V4_MOVE_SYNC 1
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
.Lk_ex2:
  EX2_STEP_ODD
  EX2_STEP_EVEN
  addi t3,t3,-1
  bne t3,x0,.Lk_ex2

  /* Pair 15 (full width tn=16 on both chains, no tail reduction). */
  CU_V4_SELECT 2
  VTFMM_ALT 0,10,18
  CU_V4_SELECT 3
  VTFMM_ALT 0,10,26

  CN_SIGNAL_PHASE 0
  CU_V4_DRAIN_CHAIN 0,4,3072
  CU_V4_DRAIN_CHAIN 1,5,3584
  CN_WAIT 3
  CN_WAIT 4
  CU_V4_FINISH 5
