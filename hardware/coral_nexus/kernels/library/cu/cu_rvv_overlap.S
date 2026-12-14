/* AT-06 fused overlap kernel on one VME (two AM banks): compute & close C0
 * (K=32), then interleave C1 VME MACs (K=32, final pair TN=12) with C0 RVV
 * ReLU + RNE narrow + store into Y0 on the same DUT edges before closing C1. */
#include "cu_fuse.inc"
#include "cu_multi.inc"

.macro AT06_WIDEN_LOAD vd
  .irp lane,0,1,2,3,4,5,6,7
    lhu t4,2*\lane(a3)
    slli t4,t4,16
    sw t4,4*\lane(a5)
  .endr
  vle32.v \vd,(a5)
  addi a3,a3,16
  addi a5,a5,32
.endm

.macro AT06_OVERLAP_STEP tail_tn
  vsetivli zero,8,e32,m2,ta,ma
  AT06_WIDEN_LOAD v2
  AT06_WIDEN_LOAD v4
  AT06_WIDEN_LOAD v6
  AT06_WIDEN_LOAD v24

  CN_VSET_E16_M2 16
  CU_LOAD_TK2 a1,v8,v12
  CU_LOAD_TK2 a2,v16,v20
  CU_LOAD_TK2 a1,v10,v14
  CU_LOAD_TK2 a2,v18,v22

  CU_TK2_MODE 16
  CU_SELECT 3
  VTFMM_ALT 0,8,16
  .ifnb \tail_tn
    CN_VSET_E16_M2 0
    CU_TK2_MODE \tail_tn
  .endif
  CU_SELECT 3
  VTFMM_ALT 0,10,18

  /* Immediately issue C0 RVV ReLU + narrow + store while C1 MACs run in VME. */
  vsetivli zero,8,e32,m2,ta,ma
  vfmax.vv v2,v2,v0
  vfmax.vv v4,v4,v0
  vfmax.vv v6,v6,v0
  vfmax.vv v24,v24,v0
  vsetivli zero,8,e16,m1,ta,ma
  vfncvtbf16.f.f.w v26,v2
  vfncvtbf16.f.f.w v27,v4
  vfncvtbf16.f.f.w v28,v6
  vfncvtbf16.f.f.w v29,v24
  vse16.v v26,(a4)
  addi a4,a4,16
  vse16.v v27,(a4)
  addi a4,a4,16
  vse16.v v28,(a4)
  addi a4,a4,16
  vse16.v v29,(a4)
  addi a4,a4,16
.endm

CU_OPEN cu_dual_chain,4
  /* Phase 1: compute and close C0 on AM bank 0 (K=32, 16 TK2 pairs). */
  mv t0,a0
  li t1,2048
  add t1,a0,t1
  li t3,16
.Lc0:
  CU_LOAD_TK2 t0,v8,v12
  CU_LOAD_TK2 t1,v16,v20
  CU_SELECT 2
  VTFMM_ALT 0,8,16
  addi t3,t3,-1
  bne t3,x0,.Lc0
  CU_CLOSE 0,4,5120
  CN_WAIT 3

  /* Seed +0.0f in v0:v1 and point to A1, B1, C0, Y0 and 32B wide scratch. */
  li t0,7168
  add t0,a0,t0
  CN_ZERO_SCRATCH_32 t0
  vsetivli zero,8,e32,m2,ta,ma
  vle32.v v0,(t0)
  li a1,1024
  add a1,a0,a1
  li a2,3072
  add a2,a0,a2
  li a3,5120
  add a3,a0,a3
  li a4,4096
  add a4,a0,a4
  li a5,5632
  add a5,a0,a5

  /* Phase 2: 8 x (2 C1 VME MACs + 4 C0 RVV ReLU/narrow/store stripes).
   * Uses 16 distinct 32B slots in C1 scratch (5632..6143) per 4-step half so
   * scalar widen stores never race with earlier in-flight vle32.v loads. */
  li t3,4
.Loverlap0:
  AT06_OVERLAP_STEP
  addi t3,t3,-1
  bne t3,x0,.Loverlap0
  li a5,5632
  add a5,a0,a5
  li t3,3
.Loverlap1:
  AT06_OVERLAP_STEP
  addi t3,t3,-1
  bne t3,x0,.Loverlap1
  AT06_OVERLAP_STEP tail_tn=12
  CN_SIGNAL_PHASE 0

  /* Phase 3: close C1, run C1 ReLU into Y1, move Y0+Y1 to L2. */
  CU_CLOSE 1,5,5632
  CN_WAIT 4
  CU_RELU_STRIPES c=5632, wide=6144, zero=7168, y=4608, stripes=32
  CU_FINISH 5
