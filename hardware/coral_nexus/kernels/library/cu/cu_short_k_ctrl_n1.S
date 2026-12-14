/* Diagnostic-only CU short-K fixed-overhead control on cu_c2_n1 (M=16, N=16, K=6,
 * 3 TK2 steps). NOT short_tail 12x11x5 (which requires c048_tm12 TK1 in R5). */
#include "cu_fuse.inc"
#include "cu_pure_id.inc"

CU_BEGIN cu_short_k_ctrl_n1
  CU_SEED
  mv t0,a0
  li t1,1024
  add t1,a0,t1
  CU_MAC_LOOP 3
  CN_SIGNAL_PHASE 0
  li t1,3072
  add t1,a0,t1
  li t0,0
  li t3,16
.Lsk1dr:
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
  bne t3,x0,.Lsk1dr
  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,0
  CN_WAIT 3
  CU_IDENTITY_STRIPES c=3072, wide=4096, zero=5120, y=2048, stripes=32
  CU_FINISH 4
