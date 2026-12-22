/* V4-23 1-VME single-chain PRELOAD K=128 (4 slices x slice_k=32 = 64 TK2 pairs = 32,768 MACs)
 * for N == 1 (AT-01 N=1 single Task 1 VME; ZERO 0x7da CU_SELECT instructions).
 * Frame map: A 0:4096, B 4096:4096, Y 8192:512 (reserved 9,216 B). */
#include "cu_n4_common.inc"

CU_V4_ENTRY cu_v4_mac_s1_n1
  CU_V4_MOVE_SYNC 0
  CU_V4_MOVE_SYNC 1
  CU_V4_SUBMIT 2
  CN_WAIT 2
  CU_V4_SUBMIT 3
  CU_V4_ACC_MODE
.globl __cn_op_begin_0
__cn_op_begin_0:
  VTZERO 0
.globl __cn_op_end_0
__cn_op_end_0:
  CU_V4_TK2_MODE 16

  CU_V4_ADD_A0 t0,0
  CU_V4_ADD_A0 t1,4096
  li t3,4
.Ls1n1_slice:
  li s0,16
.globl __cn_load_a_begin_0
__cn_load_a_begin_0:
.Ls1n1_la:
  CU_V4_LOAD_TK2 t0,v8,v12
  addi s0,s0,-1
  bne s0,x0,.Ls1n1_la
.globl __cn_load_a_end_0
__cn_load_a_end_0:

  li s0,16
.globl __cn_load_b_begin_0
__cn_load_b_begin_0:
.Ls1n1_lb:
  CU_V4_LOAD_TK2 t1,v16,v20
  addi s0,s0,-1
  bne s0,x0,.Ls1n1_lb
.globl __cn_load_b_end_0
__cn_load_b_end_0:

  li s0,16
.globl __cn_op_begin_1
__cn_op_begin_1:
.Ls1n1_mac:
  VTFMM_ALT 0,8,16
  addi s0,s0,-1
  bne s0,x0,.Ls1n1_mac
.globl __cn_op_end_1
__cn_op_end_1:

  addi t3,t3,-1
  bne t3,x0,.Ls1n1_slice

  CN_SIGNAL_PHASE 0
  CU_V4_ADD_A0 t1,8192
  li t0,0
  li t3,16
.Ls1n1_drain:
  CU_V4_ACC_MODE
.globl __cn_op_begin_2
__cn_op_begin_2:
  VTMV_V_T 4,RX_T0
.globl __cn_op_end_2
__cn_op_end_2:
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v24,v4
  vse16.v v24,(t1)
  addi t1,t1,32
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Ls1n1_drain
  CU_V4_CHAIN_END 0
  CN_WAIT 3
  CU_V4_FINISH 4
