/* Variant B (cu_c2_n1) dense_steady worker: two 16x16x256 output blocks (131,072
 * useful MACs per Task, shared A[256,16] x B[2,256,16] -> Y[2,16,16]) run sequentially
 * on the single VME instance with exact IEEE-754 identity post-pass (Y == C). */
#include "cu_fuse.inc"
#include "cu_pure_id.inc"

.macro N1_DRAIN_C c_off
  li t1,\c_off
  add t1,a0,t1
  li t0,0
  li t3,16
.Ln1dr\@:
  CN_VSET_E16_M2 0
  li t4,VME_MTYPE_FP32_MAC
  li t5,VME_VTYPE_FP32_MAC
  MSETMTYPE t4,t5
  li t2,16
  MSETTN x0,t2
  VTMV_V_T 4,RX_T0
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v24,v4
  vse16.v v24,(t1)
  addi t1,t1,32
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Ln1dr\@
  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,0
  CN_WAIT 3
.endm

CU_BEGIN cu_dense_k256_n1
  /* Block 0: A @ +0 (8192 B), B0 @ +8192 (8192 B), 128 TK2 pairs -> C0 @ +25600 */
  CU_SEED
  mv t0,a0
  li t1,8192
  add t1,a0,t1
  CU_MAC_LOOP 128
  N1_DRAIN_C 25600

  /* Block 1: A @ +0 (8192 B), B1 @ +16384 (8192 B), 128 TK2 pairs -> C1 @ +26112 */
  CU_SEED
  mv t0,a0
  li t1,16384
  add t1,a0,t1
  CU_MAC_LOOP 128
  CN_SIGNAL_PHASE 0
  N1_DRAIN_C 26112

  CU_IDENTITY_STRIPES c=25600, wide=26624, zero=27648, y=24576, stripes=64
  CU_FINISH 4
