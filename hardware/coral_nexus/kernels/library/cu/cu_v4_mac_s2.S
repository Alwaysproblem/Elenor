/* V4-23 2-VME dual-chain burst-PRELOAD interleaved K=128 (2 chains x 4 slices x slice_k=32 =
 * 128 TK2 pairs = 65,536 MACs/Context) for AT-01 N=3/4, AT-02 2+1, and AT-02 2+2 FOUR_MAC.
 *
 * Legal software interleaving (Plan §7.3(6)): each slice preloads both chains into their private
 * VME Operand RAMs via mutually PC-disjoint __cn_load_{a,b}_{begin,end}_{0,1} loops, then issues
 * 16 back-to-back alternating (SELECT 2; VTFMM_ALT; SELECT 3; VTFMM_ALT) pairs with zero LSU
 * instructions inside the burst. Zero artificial delays, zero NOP padding, zero redundant work.
 * Frame map: A 0:4096 (shared), B 4096:8192 (B0 4096:4096, B1 8192:4096), Y 12288:1024 (13,312 B). */
#include "cu_n4_common.inc"

CU_V4_ENTRY cu_v4_mac_s2
  CU_V4_MOVE_SYNC 0
  CU_V4_MOVE_SYNC 1
  CU_V4_OPEN_DUAL_CHAINS 2,3,4,0,1

  CU_V4_ADD_A0 t0,0      /* A -> chain 0 (logical slot 0) */
  CU_V4_ADD_A0 t1,4096   /* B0 -> chain 0 */
  CU_V4_ADD_A0 a1,0      /* A -> chain 1 (logical slot 1) */
  CU_V4_ADD_A0 a2,8192   /* B1 -> chain 1 */
  li t3,4
.Ls2_slice:
  /* Preload slice of chain 0 (A0, B0) into private VME slot 0 operand RAM. */
  li s0,16
.globl __cn_load_a_begin_0
__cn_load_a_begin_0:
.Ls2_la0:
  CU_V4_LOAD_TK2 t0,v8,v12
  addi s0,s0,-1
  bne s0,x0,.Ls2_la0
.globl __cn_load_a_end_0
__cn_load_a_end_0:

  li s0,16
.globl __cn_load_b_begin_0
__cn_load_b_begin_0:
.Ls2_lb0:
  CU_V4_LOAD_TK2 t1,v16,v20
  addi s0,s0,-1
  bne s0,x0,.Ls2_lb0
.globl __cn_load_b_end_0
__cn_load_b_end_0:

  /* Preload slice of chain 1 (A1, B1) into private VME slot 1 operand RAM. */
  li s0,16
.globl __cn_load_a_begin_1
__cn_load_a_begin_1:
.Ls2_la1:
  CU_V4_LOAD_TK2 a1,v8,v12
  addi s0,s0,-1
  bne s0,x0,.Ls2_la1
.globl __cn_load_a_end_1
__cn_load_a_end_1:

  li s0,16
.globl __cn_load_b_begin_1
__cn_load_b_begin_1:
.Ls2_lb1:
  CU_V4_LOAD_TK2 a2,v16,v20
  addi s0,s0,-1
  bne s0,x0,.Ls2_lb1
.globl __cn_load_b_end_1
__cn_load_b_end_1:

  /* Straight-line unrolled alternating dual-VME MAC burst (16 pairs x 2 VMEs, zero
   * taken-branch IBus refills and zero LSU instructions inside the burst). */
  .rept 16
  CU_V4_SELECT 2
  VTFMM_ALT 0,8,16
  CU_V4_SELECT 3
  VTFMM_ALT 0,8,16
  .endr

  addi t3,t3,-1
  bne t3,x0,.Ls2_slice

  CN_SIGNAL_PHASE 0
  CU_V4_DRAIN_CHAIN 0,4,12288
  CU_V4_DRAIN_CHAIN 1,5,12800
  CN_WAIT 3
  CN_WAIT 4
  CU_V4_FINISH 5
