/* Both chains share one instance. Prefetch A1 so its load can overlap
 * bank 0's use of B0; fetch B1 only after issuing bank 0's TK2. */
#include "cu_fuse.inc"
#include "cu_multi.inc"
#include "cu_widen.inc"

.macro CU_BANKED_MACS tail_tn
  CU_LOAD_TK2 t0,v8,v12
  CU_LOAD_TK2 t1,v16,v20
  CU_LOAD_TK2 a1,v0,v4
  CU_SELECT 2
  VTFMM_ALT 0,8,16

  CU_LOAD_TK2 a2,v24,v28
  .ifnb \tail_tn
    CN_VSET_E16_M2 0
    CU_TK2_MODE \tail_tn
  .endif
  CU_SELECT 3
  VTFMM_ALT 0,0,24
.endm

CU_OPEN cu_dual_chain,4
  mv t0,a0
  li t1,2048
  add t1,a0,t1
  addi a1,t0,1024
  addi a2,t1,1024
  li t3,15
.Lk:
  CU_BANKED_MACS
  addi t3,t3,-1
  bne t3,x0,.Lk
  CU_BANKED_MACS tail_tn=12
  CN_SIGNAL_PHASE 0

  CU_CLOSE 0,4,5120
  CU_CLOSE 1,5,5632
  CN_WAIT 3
  CN_WAIT 4
  CU_WIDEN_RELU_STRIPES c=5120, zero=7168, y=4096, stripes=64
  CU_FINISH 5

  .globl cu_banked_n3_widen
  .set cu_banked_n3_widen, cu_dual_chain
