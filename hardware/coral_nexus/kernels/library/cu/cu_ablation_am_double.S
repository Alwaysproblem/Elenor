/* Fixed-N ablation cell: am_double_only (dual AM banks 0/1/0, single operand
 * group 0/0/0, single L1 input half +0/+3072). Overlaps M(C1) with D(C0) and
 * M(C2) with D(C1) across AM banks while keeping cross-block |L ∩ M| == 0. */
#include "cu_fuse.inc"
#include "cu_multi.inc"

.macro AM_PAIR op, tail_tn
  CU_LOAD_TK2 a1,v8,v12
  CU_LOAD_TK2 a2,v16,v20
  .ifnb \tail_tn
    CN_VSET_E16_M2 0
    CU_TK2_MODE \tail_tn
  .endif
  CU_SELECT \op
  VTFMM_ALT 0,8,16
.endm

.macro AM_K op, pairs
  li t3,\pairs
.Lamk\@:
  AM_PAIR \op
  addi t3,t3,-1
  bne t3,x0,.Lamk\@
.endm

.macro AM_DRAIN_ROW drain_op
  CU_ACC_MODE
  CU_SELECT \drain_op
  VTMV_V_T 4,RX_T0
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v24,v4
  vse16.v v24,(t1)
  addi t1,t1,32
  addi t0,t0,1
.endm

CU_OPEN cu_ablation_am_double
  /* C0 executes all 16 MACs on bank 0 / group 0. */
  mv a1,a0
  li a2,3072
  add a2,a0,a2
  AM_K 1,16

  /* All 32 A0/B0 rows are read; refill half 0 with A1/B1 and open C1 on bank 1. */
  CU_SUBMIT 4
  CU_SUBMIT 5
  CN_WAIT 4
  CN_WAIT 5
  CU_SUBMIT 6
  CU_ACC_MODE
  CU_SELECT 3
  VTZERO 0

  /* Interleave C1 MACs (bank 1, group 0) directly with C0 drain rows (bank 0):
   * preload C1's 4 rows first, then issue VTMV (D0) immediately followed by
   * VTFMM (M1) with zero vle16 latency between them. */
  mv a1,a0
  li a2,3072
  add a2,a0,a2
  li t1,8192
  add t1,a0,t1
  li t0,0
  li t3,15
.Lint01:
  CU_TK2_MODE 16
  CU_LOAD_TK2 a1,v8,v12
  CU_LOAD_TK2 a2,v16,v20
  CU_ACC_MODE
  CU_SELECT 2
  VTMV_V_T 4,RX_T0
  CU_TK2_MODE 16
  CU_SELECT 4
  VTFMM_ALT 0,8,16
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v24,v4
  vse16.v v24,(t1)
  addi t1,t1,32
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Lint01
  AM_DRAIN_ROW 2
  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,0
  CN_WAIT 3

  /* C1 final MAC (pair 15, last_tn=12) reads the last A1/B1 rows and releases group 0. */
  CU_TK2_MODE 16
  AM_PAIR 4,12

  /* Refill half 0 with A2/B2 and reopen bank 0 for C2 while C1 still holds bank 1. */
  CU_SUBMIT 7
  CU_SUBMIT 8
  CN_WAIT 7
  CN_WAIT 8
  CN_SIGNAL_PHASE 0
  CU_SUBMIT 9
  CU_ACC_MODE
  CU_SELECT 6
  VTZERO 0

  /* Interleave C2 MACs (bank 0, group 0) directly with C1 drain rows (bank 1). */
  mv a1,a0
  li a2,3072
  add a2,a0,a2
  li t1,8704
  add t1,a0,t1
  li t0,0
  li t3,15
.Lint12:
  CU_TK2_MODE 16
  CU_LOAD_TK2 a1,v8,v12
  CU_LOAD_TK2 a2,v16,v20
  CU_ACC_MODE
  CU_SELECT 5
  VTMV_V_T 4,RX_T0
  CU_TK2_MODE 16
  CU_SELECT 7
  VTFMM_ALT 0,8,16
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v24,v4
  vse16.v v24,(t1)
  addi t1,t1,32
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Lint12
  AM_DRAIN_ROW 5
  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,1
  CN_WAIT 6

  /* C2 final MAC (pair 15, last_tn=8) and drain. */
  CU_TK2_MODE 16
  AM_PAIR 7,8
  CU_CLOSE 2,8,9216
  CN_WAIT 9

  CU_RELU_STRIPES c=8192, wide=10240, zero=11264, y=6144, stripes=96
  CU_FINISH 10
