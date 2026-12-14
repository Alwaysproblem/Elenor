/* Variant C (cu_c2_n3) 2-VME-instance dense_steady worker: two 16x16x256 output
 * blocks (131,072 MACs) executing simultaneously across logical slots 0 and 1
 * (two distinct physical VME instances!) with shared A[256,16] loaded once per K pair. */
#include "cu_fuse.inc"
#include "cu_multi.inc"
#include "cu_pure_id.inc"

CU_OPEN cu_dense_k256_pair_n3,4
  mv t0,a0             /* A: +0 (8192 B, shared across slots 0 & 1) */
  li t1,8192
  add t1,a0,t1         /* B0: +8192 (8192 B) -> slot 0 */
  li a1,16384
  add a1,a0,a1         /* B1: +16384 (8192 B) -> slot 1 */
  li t3,128
.Lk256p:
  CU_LOAD_TK2 t0,v8,v12
  CU_LOAD_TK2 t1,v16,v20
  CU_SELECT 2
  VTFMM_ALT 0,8,16
  CU_LOAD_TK2 a1,v24,v28
  CU_SELECT 3
  VTFMM_ALT 0,8,24
  addi t3,t3,-1
  bne t3,x0,.Lk256p
  CN_SIGNAL_PHASE 0

  CU_CLOSE 0,4,25600
  CU_CLOSE 1,5,26112
  CN_WAIT 3
  CN_WAIT 4
  CU_IDENTITY_STRIPES c=25600, wide=26624, zero=27648, y=24576, stripes=64
  CU_FINISH 5
