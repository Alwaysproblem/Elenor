/* Two independent full-width 16x16x32 BF16 matmul chains on two logical slots
 * in a single Task, followed by matched indexed BF16 ReLU into two 512 B halves
 * of Y (Y0 at [0,512) from chain 0, Y1 at [512,1024) from chain 1).
 * A0|A1 occupy Frame [0,1024)|[1024,2048); B0|B1 occupy [2048,3072)|[3072,4096).
 * Both chains execute 16 full TK2 steps (TN=16, K=32) with no tail narrowing. */
#include "cu_fuse.inc"
#include "cu_multi.inc"

CU_OPEN cu_dual_full,4
  mv t0,a0
  li t1,2048
  add t1,a0,t1
  addi a1,t0,1024
  addi a2,t1,1024
  li t3,16
.Lk:
  /* Load the younger parent first, so it never waits on the older parent's
   * operands. Neither operation writes a vector register or changes VL. */
  CU_LOAD_TK2 a1,v0,v4
  CU_LOAD_TK2 a2,v24,v28
  CU_LOAD_TK2 t0,v8,v12
  CU_LOAD_TK2 t1,v16,v20
  CU_SELECT 2
  VTFMM_ALT 0,8,16
  CU_SELECT 3
  VTFMM_ALT 0,0,24
  addi t3,t3,-1
  bne t3,x0,.Lk
  CN_SIGNAL_PHASE 0

  CU_CLOSE 0,4,5120
  CU_CLOSE 1,5,5632
  CN_WAIT 3
  CN_WAIT 4
  CU_RELU_STRIPES c=5120, wide=6144, zero=7168, y=4096, stripes=64
  CU_FINISH 5
