/* Direct pure 16x16x32 BF16 matmul under cn_cu_setup_policy/v3 on cu_c2_n3.
 * Reuses cu_multi.inc and drains BF16 rows directly into Y at Frame offset 2048
 * without CU_IDENTITY_STRIPES; END+WAIT precedes the outbound move and ACK+WAIT. */
#include "cu_fuse.inc"
#include "cu_multi.inc"

CU_OPEN cu_matmul_pure_v3
  mv t0,a0
  li t1,1024
  add t1,a0,t1
  li t3,16
.Lmp3:
  CU_LOAD_TK2 t0,v8,v12
  CU_LOAD_TK2 t1,v16,v20
  CU_SELECT 1
  VTFMM_ALT 0,8,16
  addi t3,t3,-1
  bne t3,x0,.Lmp3
  CN_SIGNAL_PHASE 0
  CU_CLOSE 0,2,2048
  CN_WAIT 3
  CU_FINISH 4
