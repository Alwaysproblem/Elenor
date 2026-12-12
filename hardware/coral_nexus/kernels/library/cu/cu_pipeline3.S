/* Three independent mt0 chains, one granted logical slot. Each input view
 * spans three K-major blocks, but only its first two Frame halves are used.
 * a1/a2 advance from A0/B0 into A1/B1. a3/a4 track A2/B2 in the reused half. */
#include "cu_fuse.inc"
#include "cu_multi.inc"

.macro PIPE_PAIR op, tail_tn
  CU_LOAD_TK2 a1,v8,v12
  CU_LOAD_TK2 a2,v16,v20
  .ifnb \tail_tn
    /* Load full rows first. There is no TK2 -> TK2 mode transition. */
    CN_VSET_E16_M2 0
    CU_TK2_MODE \tail_tn
  .endif
  CU_SELECT \op
  VTFMM_ALT 0,8,16
.endm

.macro PIPE_K op, pairs
  li t3,\pairs
.Lk\@:
  PIPE_PAIR \op
  addi t3,t3,-1
  bne t3,x0,.Lk\@
.endm

CU_OPEN cu_pipeline3
  mv a1,a0
  li a2,3072
  add a2,a0,a2

  /* Overlap each next-half MOVE with part of C0, using one read credit. */
  CU_SUBMIT 4
  PIPE_K 1,8
  CN_WAIT 4
  CU_SUBMIT 5
  PIPE_K 1,7
  CN_WAIT 5

  /* Both AMs now have independent seeds. The last C0 read of A is adjacent
   * to its refill; the range guard, not a delay or a fence, protects it. */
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

  /* Preload C1 pairs 0 and 1 into the two disjoint LMUL2 subgroups of
   * v8..v15 and v16..v23. Neither overlaps C0's first drain temporaries. */
  CU_LOAD_TK2 a1,v8,v12
  CU_LOAD_TK2 a2,v16,v20
  CU_LOAD_TK2 a1,v10,v14
  CU_LOAD_TK2 a2,v18,v22
  CN_WAIT 8
  CN_SIGNAL_PHASE 0
  mv a3,a0
  li a4,3072
  add a4,a0,a4

  /* The first VTMV starts the independent AM0 readout. */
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

  /* Preload C2 pair 0 without leasing its AM. The two C1 MACs consume
   * group 1 while these independent reads target group 0. */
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

  /* Preserve C2's v0/v4/v24/v28 until its first MAC. C1's two pairs are
   * spent, so rows 1..15 can use v8..v11 and v16..v17 instead. */
  li t3,15
.Ldrain0:
  CU_ACC_MODE
  CU_SELECT 2
  VTMV_V_T 8,RX_T0
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v16,v8
  vse16.v v16,(t1)
  addi t1,t1,32
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Ldrain0
  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,0
  CN_WAIT 3

  /* Reopen bank 0 while C1 still holds the grant. */
  CU_SUBMIT 9
  CU_ACC_MODE
  CU_SELECT 6
  VTZERO 0
  CU_TK2_MODE 16
  CU_SELECT 7
  VTFMM_ALT 0,0,24

  PIPE_K 4,13
  PIPE_PAIR 4,12
  CU_CLOSE 1,5,8704
  CN_WAIT 6

  mv a1,a3
  mv a2,a4
  CU_TK2_MODE 16
  PIPE_K 7,14
  PIPE_PAIR 7,8
  CU_CLOSE 2,8,9216
  CN_WAIT 9

  CU_RELU_STRIPES c=8192, wide=10240, zero=11264, y=6144, stripes=96
  CU_FINISH 10
