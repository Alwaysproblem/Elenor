/* One two-chain role per Context. Same Frame and K order as cu_dual_chain.
 * Each LMUL2 source uses base and base+4. The disjoint base+2 subgroups
 * let the LSU fetch the next TK2 while an older pair is ready to issue. */
#include "cu_fuse.inc"
#include "cu_multi.inc"
#include "cu_widen.inc"

.macro QUAD_EVEN
  CU_LOAD_TK2 t0,v8,v12
  CU_LOAD_TK2 t1,v16,v20
  CU_SELECT 2
  VTFMM_ALT 0,10,18
  CU_LOAD_TK2 a1,v0,v4
  CU_LOAD_TK2 a2,v24,v28
  CU_SELECT 3
  VTFMM_ALT 0,2,26
.endm

.macro QUAD_ODD
  CU_LOAD_TK2 t0,v10,v14
  CU_LOAD_TK2 t1,v18,v22
  CU_SELECT 2
  VTFMM_ALT 0,8,16
  CU_LOAD_TK2 a1,v2,v6
  CU_LOAD_TK2 a2,v26,v30
  CU_SELECT 3
  VTFMM_ALT 0,0,24
.endm

CU_OPEN cu_dual_chain,4
  mv t0,a0
  li t1,2048
  add t1,a0,t1
  addi a1,t0,1024
  addi a2,t1,1024

  /* Prime both chains together. Load the younger parent first, then issue
   * the independent seeds' first two updates before starting lookahead. */
  CU_LOAD_TK2 a1,v0,v4
  CU_LOAD_TK2 a2,v24,v28
  CU_LOAD_TK2 t0,v8,v12
  CU_LOAD_TK2 t1,v16,v20
  CU_SELECT 2
  VTFMM_ALT 0,8,16
  CU_SELECT 3
  VTFMM_ALT 0,0,24

  CU_LOAD_TK2 t0,v8,v12
  CU_LOAD_TK2 t1,v16,v20
  CU_LOAD_TK2 a1,v0,v4
  CU_LOAD_TK2 a2,v24,v28
  li t3,7
.Lk:
  QUAD_ODD
  QUAD_EVEN
  addi t3,t3,-1
  bne t3,x0,.Lk

  /* Pair 15 is resident. Only chain 1 has a tail. */
  CU_SELECT 2
  VTFMM_ALT 0,8,16
  CN_VSET_E16_M2 0
  CU_TK2_MODE 12
  CU_SELECT 3
  VTFMM_ALT 0,0,24
  CN_SIGNAL_PHASE 0
  CU_CLOSE 0,4,5120
  CU_CLOSE 1,5,5632
  CN_WAIT 3
  CN_WAIT 4
  CU_WIDEN_RELU_STRIPES c=5120, zero=7168, y=4096, stripes=64
  CU_FINISH 5

  .globl cu_quad_widen
  .set cu_quad_widen, cu_dual_chain
