/* Pre-registered `dual_contention` pure 16x16x32 BF16 matmul on pool_control (cu_c2_n2)
 * and Variant C (cu_c2_n3). Uses exact IEEE-754 identity post-pass (Y == C) matching
 * w5_matmul_dual.yaml bit-for-bit on both lcg_ctx0 and dyadic_ctx1. */
#include "cu_fuse.inc"
#include "cu_multi.inc"
#include "cu_pure_id.inc"

CU_OPEN cu_matmul_pure_v2
  mv t0,a0
  li t1,1024
  add t1,a0,t1
  li t3,16
.Lmp2:
  CU_LOAD_TK2 t0,v8,v12
  CU_LOAD_TK2 t1,v16,v20
  CU_SELECT 1
  VTFMM_ALT 0,8,16
  addi t3,t3,-1
  bne t3,x0,.Lmp2
  CN_SIGNAL_PHASE 0
  CU_CLOSE 0,2,3072
  CN_WAIT 3
  CU_IDENTITY_STRIPES c=3072, wide=4096, zero=5120, y=2048, stripes=32
  CU_FINISH 4
