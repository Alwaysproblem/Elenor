/* Fixed-N ablation cell: serial (single operand group 0/0/0, single L1 input
 * half +0/+3072, strictly serialized AM usage across R3 single-phase slot
 * keepalive). Identical 3-block inputs/oracle/Y as cu_pipeline3. */
#include "cu_fuse.inc"
#include "cu_multi.inc"

.macro SER_PAIR op, tail_tn
  CU_LOAD_TK2 a1,v8,v12
  CU_LOAD_TK2 a2,v16,v20
  .ifnb \tail_tn
    CN_VSET_E16_M2 0
    CU_TK2_MODE \tail_tn
  .endif
  CU_SELECT \op
  VTFMM_ALT 0,8,16
.endm

.macro SER_K op, pairs
  li t3,\pairs
.Lsk\@:
  SER_PAIR \op
  addi t3,t3,-1
  bne t3,x0,.Lsk\@
.endm

.macro SER_DRAIN_ALL row, c
  li t1,\c
  add t1,a0,t1
  li t0,0
  li t3,16
.Lsdr\@:
  CU_ACC_MODE
  CU_SELECT \row
  VTMV_V_T 4,RX_T0
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v24,v4
  vse16.v v24,(t1)
  addi t1,t1,32
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Lsdr\@
.endm

CU_OPEN cu_ablation_serial
  /* Block 0: group 0, last_tn=16. Drain all 16 rows before starting Block 1 moves. */
  mv a1,a0
  li a2,3072
  add a2,a0,a2
  SER_K 1,16
  SER_DRAIN_ALL 2,8192

  /* Strictly serial move + slot-keepalive handoff: wait A1/B1, open C1 only to
   * keep the R3 phase slot alive across CHAIN_END 0, wait C0, THEN seed C1. */
  CU_SUBMIT 4
  CU_SUBMIT 5
  CN_WAIT 4
  CN_WAIT 5
  CU_SUBMIT 6
  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,0
  CN_WAIT 3

  /* Block 1: group 0, last_tn=12. Seed and compute strictly after C0 WAIT. */
  CU_ACC_MODE
  CU_SELECT 3
  VTZERO 0
  CU_TK2_MODE 16
  mv a1,a0
  li a2,3072
  add a2,a0,a2
  SER_K 4,15
  SER_PAIR 4,12
  SER_DRAIN_ALL 5,8704

  /* Strictly serial move + slot-keepalive handoff to C2. */
  CU_SUBMIT 7
  CU_SUBMIT 8
  CN_WAIT 7
  CN_WAIT 8
  CN_SIGNAL_PHASE 0
  CU_SUBMIT 9
  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,1
  CN_WAIT 6

  /* Block 2: group 0, last_tn=8. Seed and compute strictly after C1 WAIT. */
  CU_ACC_MODE
  CU_SELECT 6
  VTZERO 0
  CU_TK2_MODE 16
  mv a1,a0
  li a2,3072
  add a2,a0,a2
  SER_K 7,15
  SER_PAIR 7,8
  CU_CLOSE 2,8,9216
  CN_WAIT 9

  CU_RELU_STRIPES c=8192, wide=10240, zero=11264, y=6144, stripes=96
  CU_FINISH 10
