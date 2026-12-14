/* Diagnostic-only CU short-K fixed-overhead control on cu_c2_n3 (M=16, N=16, K=6,
 * 3 TK2 steps, matching cu_short_k_ctrl_n1 bit-for-bit). NOT short_tail 12x11x5
 * (which requires c048_tm12 TK1 in R5). */
#include "cu_fuse.inc"
#include "cu_multi.inc"
#include "cu_pure_id.inc"

CU_OPEN cu_short_k_ctrl_n3
  mv t0,a0
  li t1,1024
  add t1,a0,t1
  li t3,3
.Lsk3:
  CU_LOAD_TK2 t0,v8,v12
  CU_LOAD_TK2 t1,v16,v20
  CU_SELECT 1
  VTFMM_ALT 0,8,16
  addi t3,t3,-1
  bne t3,x0,.Lsk3
  CN_SIGNAL_PHASE 0
  CU_CLOSE 0,2,3072
  CN_WAIT 3
  CU_IDENTITY_STRIPES c=3072, wide=4096, zero=5120, y=2048, stripes=32
  CU_FINISH 4
