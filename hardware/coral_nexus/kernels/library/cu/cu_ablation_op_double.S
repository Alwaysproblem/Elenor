/* Fixed-N ablation cell: operand_double_only (dual operand groups 0/1/0, dual
 * L1 halves, strictly serialized AM usage across R3 single-phase slot keepalive).
 * Overlaps L(next) with M(curr) while ensuring |M(j) ∩ D(i)| == 0 and wait(i) < seed(i+1). */
#include "cu_fuse.inc"
#include "cu_multi.inc"

.macro OP_PAIR op, ptr_a, ptr_b, tail_tn
  CU_LOAD_TK2 \ptr_a,v8,v12
  CU_LOAD_TK2 \ptr_b,v16,v20
  .ifnb \tail_tn
    CN_VSET_E16_M2 0
    CU_TK2_MODE \tail_tn
  .endif
  CU_SELECT \op
  VTFMM_ALT 0,8,16
.endm

.macro OP_K op, ptr_a, ptr_b, pairs
  li t3,\pairs
.Lok\@:
  OP_PAIR \op,\ptr_a,\ptr_b
  addi t3,t3,-1
  bne t3,x0,.Lok\@
.endm

/* Drain all 16 rows using v8..v11 and v16..v17 so preloaded next-block pairs
 * in v0..v7 and v24..v31 stay untouched across drain and slot-keepalive close. */
.macro OP_DRAIN_KEEP_PRELOAD row, c
  li t1,\c
  add t1,a0,t1
  li t0,0
  li t3,16
.Lodr\@:
  CU_ACC_MODE
  CU_SELECT \row
  VTMV_V_T 8,RX_T0
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v16,v8
  vse16.v v16,(t1)
  addi t1,t1,32
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Lodr\@
.endm

CU_OPEN cu_ablation_op_double
  mv a1,a0
  li a2,3072
  add a2,a0,a2
  li a3,1024
  add a3,a0,a3
  li a4,4096
  add a4,a0,a4

  /* Prefetch C1 inputs into half 1 during early C0 MACs. */
  CU_SUBMIT 4
  OP_K 1,a1,a2,6
  CN_WAIT 4
  CU_SUBMIT 5
  OP_K 1,a1,a2,5
  CN_WAIT 5

  /* Interleave C1 operand-group-1 preloads (L port) directly around preloaded
   * C0 group-0 VTFMM pairs (M port), mirroring cu_pipeline3.S:86-94. */
  CU_LOAD_TK2 a1,v8,v12
  CU_LOAD_TK2 a2,v16,v20
  CU_LOAD_TK2 a1,v10,v14
  CU_LOAD_TK2 a2,v18,v22
  CU_LOAD_TK2 a3,v0,v4
  vle16.v v24,(a4)
  addi t2,a4,32
  CU_SELECT 1
  VTFMM_ALT 0,8,16
  vle16.v v28,(t2)
  addi a4,a4,64
  CU_SELECT 1
  VTFMM_ALT 0,10,18

  CU_LOAD_TK2 a1,v8,v12
  CU_LOAD_TK2 a2,v16,v20
  CU_LOAD_TK2 a1,v10,v14
  CU_LOAD_TK2 a2,v18,v22
  CU_LOAD_TK2 a3,v2,v6
  vle16.v v26,(a4)
  addi t2,a4,32
  CU_SELECT 1
  VTFMM_ALT 0,8,16
  vle16.v v30,(t2)
  addi a4,a4,64
  CU_SELECT 1
  VTFMM_ALT 0,10,18

  OP_PAIR 1,a1,a2

  /* Drain ALL 16 rows of C0 first, then slot-keepalive open C1 + CHAIN_END 0 + WAIT 3. */
  OP_DRAIN_KEEP_PRELOAD 2,8192
  CU_SUBMIT 6
  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,0
  CN_WAIT 3

  /* C1 seeds and computes strictly after C0 WAIT, consuming preloaded pairs 0..1
   * on operand group 1 while prefetching & preloading C2 into half 0 / group 0. */
  CU_ACC_MODE
  CU_SELECT 3
  VTZERO 0
  CU_TK2_MODE 16
  CU_SELECT 4
  VTFMM_ALT 0,0,24
  CU_SUBMIT 7
  CU_SELECT 4
  VTFMM_ALT 0,2,26
  OP_K 4,a3,a4,5
  CN_WAIT 7
  CU_SUBMIT 8
  OP_K 4,a3,a4,4
  CN_WAIT 8
  CN_SIGNAL_PHASE 0

  mv a1,a0
  li a2,3072
  add a2,a0,a2

  /* Interleave C2 operand-group-0 preloads (L port) directly around preloaded
   * C1 group-1 VTFMM pairs (M port). */
  CU_LOAD_TK2 a3,v8,v12
  CU_LOAD_TK2 a4,v16,v20
  CU_LOAD_TK2 a3,v10,v14
  CU_LOAD_TK2 a4,v18,v22
  CU_LOAD_TK2 a1,v0,v4
  vle16.v v24,(a2)
  addi t2,a2,32
  CU_SELECT 4
  VTFMM_ALT 0,8,16
  vle16.v v28,(t2)
  addi a2,a2,64
  CU_SELECT 4
  VTFMM_ALT 0,10,18

  CU_LOAD_TK2 a3,v8,v12
  CU_LOAD_TK2 a4,v16,v20
  CU_LOAD_TK2 a3,v10,v14
  CU_LOAD_TK2 a4,v18,v22
  CU_LOAD_TK2 a1,v2,v6
  vle16.v v26,(a2)
  addi t2,a2,32
  CU_SELECT 4
  VTFMM_ALT 0,8,16
  vle16.v v30,(t2)
  addi a2,a2,64
  CU_SELECT 4
  VTFMM_ALT 0,10,18

  OP_PAIR 4,a3,a4,12

  /* Drain ALL 16 rows of C1 first, then slot-keepalive open C2 + CHAIN_END 1 + WAIT 6. */
  OP_DRAIN_KEEP_PRELOAD 5,8704
  CU_SUBMIT 9
  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,1
  CN_WAIT 6

  /* C2 seeds and computes strictly after C1 WAIT. */
  CU_ACC_MODE
  CU_SELECT 6
  VTZERO 0
  CU_TK2_MODE 16
  CU_SELECT 7
  VTFMM_ALT 0,0,24
  CU_SELECT 7
  VTFMM_ALT 0,2,26
  OP_K 7,a1,a2,13
  OP_PAIR 7,a1,a2,8
  CU_CLOSE 2,8,9216
  CN_WAIT 9

  CU_RELU_STRIPES c=8192, wide=10240, zero=11264, y=6144, stripes=96
  CU_FINISH 10
