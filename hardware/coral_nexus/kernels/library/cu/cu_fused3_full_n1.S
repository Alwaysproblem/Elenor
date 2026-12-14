/* Pre-registered `fused` workload (cu_prereg.yaml) on Variant B (cu_c2_n1):
 * 3 full-mask 16x16x32 BF16 matmul blocks + fused in-Frame RVV ReLU in 1 Task.
 * Produces bit-identical 1536 B Y as Variant C (cu_fused3_full_n3) and non-fused A. */
#include "cu_fuse.inc"
#include "cu_multi.inc"

.macro F3_DRAIN_N1 c_off
  li t1,\c_off
  add t1,a0,t1
  li t0,0
  li t3,16
.Lf3dr\@:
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
  bne t3,x0,.Lf3dr\@
  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,0
  CN_WAIT 3
.endm

CU_BEGIN cu_fused3_full_n1
  /* Block 0: A0 @ +0, B0 @ +3072 -> C0 @ +8192 */
  CU_SEED
  mv t0,a0
  li t1,3072
  add t1,a0,t1
  CU_MAC_LOOP 16
  F3_DRAIN_N1 8192

  /* Block 1: A1 @ +1024, B1 @ +4096 -> C1 @ +8704 */
  CU_SEED
  li t0,1024
  add t0,a0,t0
  li t1,4096
  add t1,a0,t1
  CU_MAC_LOOP 16
  F3_DRAIN_N1 8704

  /* Block 2: A2 @ +2048, B2 @ +5120 -> C2 @ +9216 */
  CU_SEED
  li t0,2048
  add t0,a0,t0
  li t1,5120
  add t1,a0,t1
  CU_MAC_LOOP 16
  CN_SIGNAL_PHASE 0
  F3_DRAIN_N1 9216

  CU_RELU_STRIPES c=8192, wide=10240, zero=11264, y=6144, stripes=96
  CU_FINISH 4
