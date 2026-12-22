/* V4-23 1-VME dual-AM asymmetric short/long PRELOAD kernel for AT-02 N=3 (2+1) dual-AM capacity
 * (4 live AM banks across 3 VMEs) and post-short-chain continuation:
 *   - Chain 0 (logical_slot 0, AM0, first_group=0): short K=32 (1 slice, 16 TK2 = 8,192 MACs)
 *   - Chain 1 (logical_slot 0, AM1, first_group=1): long  K=96 (3 slices, 48 TK2 = 24,576 MACs)
 * Both chains open & seed upfront so AM0 & AM1 are simultaneously live (bank_live == 3); C0
 * completes and drains AM0 (releasing G0), then C1 continues slices 0..2 (G1 -> G0 -> G1) on AM1.
 * Frame map: A 0:3072, B 3072:4096 (B0 3072:1024, B1 4096:3072), Y 7168:1024 (8,192 B). */
#include "cu_n4_common.inc"

CU_V4_ENTRY cu_v4_mac_asym_s1
  CU_V4_MOVE_SYNC 0
  CU_V4_MOVE_SYNC 1
  /* Request 1-VME phase, open BOTH AM0 (chain 0) and AM1 (chain 1), seed BOTH upfront! */
  CU_V4_OPEN_DUAL_CHAINS 2,3,4,0,1

  /* Short chain C0 (K=32, 1 slice into G0, AM0) while AM1 (C1) is simultaneously live. */
  CU_V4_ADD_A0 t0,0
  CU_V4_ADD_A0 t1,3072
  li s0,16
.globl __cn_load_a_begin_0
__cn_load_a_begin_0:
.Lasym_la0:
  CU_V4_LOAD_TK2 t0,v8,v12
  addi s0,s0,-1
  bne s0,x0,.Lasym_la0
.globl __cn_load_a_end_0
__cn_load_a_end_0:

  li s0,16
.globl __cn_load_b_begin_0
__cn_load_b_begin_0:
.Lasym_lb0:
  CU_V4_LOAD_TK2 t1,v16,v20
  addi s0,s0,-1
  bne s0,x0,.Lasym_lb0
.globl __cn_load_b_end_0
__cn_load_b_end_0:

  li s0,16
.Lasym_mac0:
  CU_V4_SELECT 2
  VTFMM_ALT 0,8,16
  addi s0,s0,-1
  bne s0,x0,.Lasym_mac0

  /* Drain & close short chain C0 on AM0 (releases G0 & AM0 while AM1 stays live). */
  CU_V4_DRAIN_CHAIN 0,4,7168
  CN_WAIT 3

  /* Long chain C1 (K=96, 3 slices: G1 -> G0 -> G1) continues on AM1 after short chain C0! */
  CN_VSET_E16_M2 0
  CU_V4_TK2_MODE 16
  CU_V4_ADD_A0 a1,0
  CU_V4_ADD_A0 a2,4096
  li t3,3
.Lasym_c1_slice:
  li s0,16
.globl __cn_load_a_begin_1
__cn_load_a_begin_1:
.Lasym_la1:
  CU_V4_LOAD_TK2 a1,v8,v12
  addi s0,s0,-1
  bne s0,x0,.Lasym_la1
.globl __cn_load_a_end_1
__cn_load_a_end_1:

  li s0,16
.globl __cn_load_b_begin_1
__cn_load_b_begin_1:
.Lasym_lb1:
  CU_V4_LOAD_TK2 a2,v16,v20
  addi s0,s0,-1
  bne s0,x0,.Lasym_lb1
.globl __cn_load_b_end_1
__cn_load_b_end_1:

  li s0,16
.Lasym_mac1:
  CU_V4_SELECT 3
  VTFMM_ALT 0,8,16
  addi s0,s0,-1
  bne s0,x0,.Lasym_mac1

  addi t3,t3,-1
  bne t3,x0,.Lasym_c1_slice

  CN_SIGNAL_PHASE 0
  CU_V4_DRAIN_CHAIN 1,5,7680
  CN_WAIT 4
  CU_V4_FINISH 5
