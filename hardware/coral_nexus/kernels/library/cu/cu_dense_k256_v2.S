/* Variant pool_control (cu_c2_n2) and C 1-pair worker (cu_c2_n3): two 16x16x256
 * output blocks (131,072 useful MACs) on one granted VME instance using both AM banks
 * (bank 0 and bank 1) and shared A[256,16] loaded once per K pair for both blocks! */
#include "cu_fuse.inc"
#include "cu_multi.inc"
#include "cu_pure_id.inc"

CU_OPEN cu_dense_k256_v2,4
  mv t0,a0             /* A: +0 (8192 B, shared across both blocks) */
  li t1,8192
  add t1,a0,t1         /* B0: +8192 (8192 B) */
  li a1,16384
  add a1,a0,a1         /* B1: +16384 (8192 B) */
  li t3,128
.Lk256:
  CU_LOAD_TK2 t0,v8,v12
  CU_LOAD_TK2 t1,v16,v20
  CU_SELECT 2
  VTFMM_ALT 0,8,16
  CU_LOAD_TK2 a1,v24,v28
  CU_SELECT 3
  VTFMM_ALT 0,8,24
  addi t3,t3,-1
  bne t3,x0,.Lk256
  CN_SIGNAL_PHASE 0

  CU_CLOSE 0,4,25600
  CU_CLOSE 1,5,26112
  CN_WAIT 3
  CN_WAIT 4
  CU_IDENTITY_STRIPES c=25600, wide=26624, zero=27648, y=24576, stripes=64
  CU_FINISH 5
