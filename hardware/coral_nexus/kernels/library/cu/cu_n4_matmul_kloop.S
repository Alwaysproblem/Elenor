/* Ex3 (cu_n4_matmul_kloop): Full-width 16x32x256 BF16 PRELOAD K-loop matmul (2 chains x 8 slices
 * of slice_k=32 = 128 TK2 pairs/chain = 131,072 MACs/Context) under cn_cu_setup_policy/v4.
 *
 * Frame map: A 0:8192 ([256,16] K-major), B 8192:16384 (B0 8192:8192, B1 16384:8192), Y 24576:1024
 * (Y0 24576:512, Y1 25088:512), zero scratch (reserved = 25,600 B).
 *
 * A is moved ONCE (action 0, 8192 B) and B ONCE (action 1, 16384 B). Following the 42-triple +
 * 2-epilogue-double schedule, each chain keeps its leading side two TK2 pairs ahead across slice
 * boundaries so L(j+1) overlaps M(j) on BOTH chains. All four __cn_load_{a,b}_{begin,end}_{0,1}
 * ELF marker spans are split strictly inside each triple so same-chain A/B and shared-A readers
 * are mutually PC-disjoint, allowing cu_kernel_build to derive exact per-slot PC bounds with zero
 * hand-edited offsets.
 */
#include "cu_n4_common.inc"

.macro EX3_DOUBLE ptr, lo, hi, op
  .rept 2
    CU_V4_LOAD_TK2 \ptr,\lo,\hi
  .endr
  .rept 2
    CU_V4_SELECT \op
    VTFMM_ALT 0,8,16
  .endr
.endm

CU_V4_ENTRY cu_n4_matmul_kloop
  CU_V4_MOVE_SYNC 0
  CU_V4_MOVE_SYNC 1
  CU_V4_OPEN_DUAL_CHAINS 2,3,4,0,1

  CU_V4_ADD_A0 t0,0      /* A0: +0     (8192 B, shared A read by chain 0) */
  CU_V4_ADD_A0 t1,8192   /* B0: +8192  (8192 B) -> chain 0 (logical slot 0) */
  CU_V4_ADD_A0 a1,0      /* A1: +0     (8192 B, shared A read by chain 1) */
  CU_V4_ADD_A0 a2,16384  /* B1: +16384 (8192 B) -> chain 1 (logical slot 1) */
  li t3,42               /* 42 triples + 2 epilogue doubles = 128 TK2 pairs (8 slices of 32) */

  /* Prologue: lead B1 (chain 1) by 2 TK2 pairs, then lead A0 (chain 0) by 2 TK2 pairs. */
  .globl __cn_load_b_begin_1
__cn_load_b_begin_1:
  .rept 2
    CU_V4_LOAD_TK2 a2,v16,v20
  .endr
  .globl __cn_load_a_begin_0
__cn_load_a_begin_0:
  .rept 2
    CU_V4_LOAD_TK2 t0,v8,v12
  .endr

.Lk_ex3:
  /* Chain 0 triple: 3 A0 loads (closes A0 window), then 2+1 B0 loads + 3 MAC(0). */
  .rept 3
    CU_V4_LOAD_TK2 t0,v8,v12
  .endr
  .globl __cn_load_a_end_0
__cn_load_a_end_0:
  .globl __cn_load_b_begin_0
__cn_load_b_begin_0:
  EX3_DOUBLE t1,v16,v20,2
  CU_V4_LOAD_TK2 t1,v16,v20
  CU_V4_SELECT 2
  VTFMM_ALT 0,8,16

  /* Chain 1 triple: 3 B1 loads (closes B1 window), then 2+1 A1 loads + 3 MAC(1). */
  .rept 3
    CU_V4_LOAD_TK2 a2,v16,v20
  .endr
  .globl __cn_load_b_end_1
__cn_load_b_end_1:
  .globl __cn_load_a_begin_1
__cn_load_a_begin_1:
  EX3_DOUBLE a1,v8,v12,3
  CU_V4_LOAD_TK2 a1,v8,v12
  CU_V4_SELECT 3
  VTFMM_ALT 0,8,16

  addi t3,t3,-1
  bne t3,x0,.Lk_ex3

  /* Epilogue: final 2 A1 loads + 2 MAC(1) (closes A1), then final 2 B0 loads + 2 MAC(0) (closes B0). */
  EX3_DOUBLE a1,v8,v12,3
  .globl __cn_load_a_end_1
__cn_load_a_end_1:
  EX3_DOUBLE t1,v16,v20,2
  .globl __cn_load_b_end_0
__cn_load_b_end_0:

  CN_SIGNAL_PHASE 0
  CU_V4_DRAIN_CHAIN 0,4,24576
  CU_V4_DRAIN_CHAIN 1,5,25088
  CN_WAIT 3
  CN_WAIT 4
  CU_V4_FINISH 5
