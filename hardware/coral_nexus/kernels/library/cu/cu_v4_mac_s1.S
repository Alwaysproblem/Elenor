/* V4-23 1-VME single-chain PRELOAD K=128 (4 slices x slice_k=32 = 64 TK2 pairs = 32,768 MACs)
 * for N >= 2 (AT-01 N=2, AT-02 1+1 and 2+1 peer slot). Legal tight 16-pair MAC bursts per slice;
 * zero artificial delays, zero NOP alignment, zero redundant work.
 * Frame map: A 0:4096, B 4096:4096, Y 8192:512 (reserved 9,216 B). */
#include "cu_n4_common.inc"

CU_V4_ENTRY cu_v4_mac_s1
  CU_V4_MOVE_SYNC 0
  CU_V4_MOVE_SYNC 1
  CU_V4_SUBMIT 2
  CN_WAIT 2
  CU_V4_SUBMIT 3
  CU_V4_ACC_MODE
  CU_V4_SELECT 0
  VTZERO 0
  CU_V4_TK2_MODE 16

  CU_V4_ADD_A0 t0,0
  CU_V4_ADD_A0 t1,4096
  li t3,4
.Ls1_slice:
  li s0,16
.globl __cn_load_a_begin_0
__cn_load_a_begin_0:
.Ls1_la:
  CU_V4_LOAD_TK2 t0,v8,v12
  addi s0,s0,-1
  bne s0,x0,.Ls1_la
.globl __cn_load_a_end_0
__cn_load_a_end_0:

  li s0,16
.globl __cn_load_b_begin_0
__cn_load_b_begin_0:
.Ls1_lb:
  CU_V4_LOAD_TK2 t1,v16,v20
  addi s0,s0,-1
  bne s0,x0,.Ls1_lb
.globl __cn_load_b_end_0
__cn_load_b_end_0:

  /* Straight-line unrolled 16-pair MAC burst (zero taken-branch IBus refills). */
  .rept 16
  CU_V4_SELECT 1
  VTFMM_ALT 0,8,16
  .endr

  addi t3,t3,-1
  bne t3,x0,.Ls1_slice

  CN_SIGNAL_PHASE 0
  CU_V4_DRAIN_CHAIN 0,2,8192
  CN_WAIT 3
  CU_V4_FINISH 4
