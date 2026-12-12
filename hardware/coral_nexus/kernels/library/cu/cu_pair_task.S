/* One unpinned 16x16x32 role. Each issued Task owns its A/B/Y and one chain. */
#include "cu_fuse.inc"
#include "cu_multi.inc"

CU_OPEN cu_pair_task
  mv t0,a0
  addi t1,a0,1024
  /* Stay one K pair ahead of the current MAC. Each bank of vector
   * registers is overwritten only after its prior parent. Seven iterations
   * consume pairs 0..13, leaving pair 14 resident for the epilogue. */
  CU_LOAD_TK2 t0,v8,v12
  CU_LOAD_TK2 t1,v16,v20
  li t3,7
.Lk:
  CU_LOAD_TK2 t0,v0,v4
  CU_LOAD_TK2 t1,v24,v28
  CU_SELECT 1
  VTFMM_ALT 0,8,16
  CU_LOAD_TK2 t0,v8,v12
  CU_LOAD_TK2 t1,v16,v20
  CU_SELECT 1
  VTFMM_ALT 0,0,24
  addi t3,t3,-1
  bne t3,x0,.Lk
  CU_LOAD_TK2 t0,v0,v4
  CU_LOAD_TK2 t1,v24,v28
  CU_SELECT 1
  VTFMM_ALT 0,8,16
  CU_SELECT 1
  VTFMM_ALT 0,0,24
  CN_SIGNAL_PHASE 0

  CU_CLOSE 0,2,3072
  CN_WAIT 3
  CU_RELU_STRIPES c=3072, wide=4096, zero=5120, y=2048, stripes=32
  CU_FINISH 4
