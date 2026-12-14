/* Pre-registered `fused` workload (cu_prereg.yaml) on Variant C (cu_c2_n3):
 * 3 full-mask 16x16x32 BF16 matmul blocks (last_tn=(16,16,16), 24,576 MACs)
 * using the R3 triple-overlap pipeline + fused in-Frame RVV ReLU in 1 Task. */
#include "cu_fuse.inc"
#include "cu_multi.inc"

.macro F3_PAIR op
  CU_LOAD_TK2 a1,v8,v12
  CU_LOAD_TK2 a2,v16,v20
  CU_SELECT \op
  VTFMM_ALT 0,8,16
.endm

.macro F3_K op, pairs
  li t3,\pairs
.Lf3k\@:
  F3_PAIR \op
  addi t3,t3,-1
  bne t3,x0,.Lf3k\@
.endm

CU_OPEN cu_fused3_full_n3
  mv a1,a0
  li a2,3072
  add a2,a0,a2

  CU_SUBMIT 4
  F3_K 1,8
  CN_WAIT 4
  CU_SUBMIT 5
  F3_K 1,7
  CN_WAIT 5

  CU_SUBMIT 6
  CU_ACC_MODE
  CU_SELECT 3
  VTZERO 0
  CU_TK2_MODE 16
  vle16.v v8,(a1)
  addi t2,a1,32
  vle16.v v12,(t2)
  CU_SUBMIT 7
  addi a1,a1,64
  CU_LOAD_TK2 a2,v16,v20
  CU_SELECT 1
  VTFMM_ALT 0,8,16
  CN_WAIT 7
  CU_SUBMIT 8

  CU_LOAD_TK2 a1,v8,v12
  CU_LOAD_TK2 a2,v16,v20
  CU_LOAD_TK2 a1,v10,v14
  CU_LOAD_TK2 a2,v18,v22
  CN_WAIT 8
  CN_SIGNAL_PHASE 0
  mv a3,a0
  li a4,3072
  add a4,a0,a4

  li t1,8192
  add t1,a0,t1
  li t0,0
  CU_ACC_MODE
  CU_SELECT 2
  VTMV_V_T 4,RX_T0
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v24,v4
  vse16.v v24,(t1)
  addi t1,t1,32
  addi t0,t0,1

  CU_TK2_MODE 16
  CU_LOAD_TK2 a3,v0,v4
  vle16.v v24,(a4)
  addi t2,a4,32
  CU_SELECT 4
  VTFMM_ALT 0,8,16
  vle16.v v28,(t2)
  addi a4,a4,64
  CU_SELECT 4
  VTFMM_ALT 0,10,18

  li t3,15
.Lf3drain0:
  CU_ACC_MODE
  CU_SELECT 2
  VTMV_V_T 8,RX_T0
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v16,v8
  vse16.v v16,(t1)
  addi t1,t1,32
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Lf3drain0
  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,0
  CN_WAIT 3

  CU_SUBMIT 9
  CU_ACC_MODE
  CU_SELECT 6
  VTZERO 0
  CU_TK2_MODE 16
  CU_SELECT 7
  VTFMM_ALT 0,0,24

  F3_K 4,14
  CU_CLOSE 1,5,8704
  CN_WAIT 6

  mv a1,a3
  mv a2,a4
  CU_TK2_MODE 16
  F3_K 7,15
  CU_CLOSE 2,8,9216
  CN_WAIT 9

  CU_RELU_STRIPES c=8192, wide=10240, zero=11264, y=6144, stripes=96
  CU_FINISH 10
