/* Fill two distinct operand groups through the same VRF registers before
 * either MAC. A VRF fallback would compute the second K pair twice. */
#include "cu_fuse.inc"
#include "cu_multi.inc"

CU_OPEN cu_preload_ahead_n3_v3
  mv t0,a0
  li t1,1024
  add t1,a0,t1
  li t3,8
.Lgroups:
  CU_LOAD_TK2 t0,v8,v12
  CU_LOAD_TK2 t0,v8,v12
  CU_LOAD_TK2 t1,v16,v20
  CU_LOAD_TK2 t1,v16,v20
  CU_SELECT 1
  VTFMM_ALT 0,8,16
  CU_SELECT 1
  VTFMM_ALT 0,8,16
  addi t3,t3,-1
  bne t3,x0,.Lgroups
  CN_SIGNAL_PHASE 0
  CU_CLOSE 0,2,2048
  CN_WAIT 3
  CU_FINISH 4
