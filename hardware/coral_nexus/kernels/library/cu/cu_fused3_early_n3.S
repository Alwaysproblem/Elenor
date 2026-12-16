/* Three full 16x16x32 blocks. Postprocess each WAIT-complete C while the
 * next chain issues its remaining TK2 pairs. Keep the scalar BF16 bit lift. */
#include "cu_fuse.inc"
#include "cu_multi.inc"
#include "cu_fused3_front.inc"
#include "cu_fused3_early.inc"

/* a5/a6 walk C/Y across all three blocks; a7 holds one 32-byte FP32 stripe. */
.macro F3_SCALAR_LIFT dst
  .irp lane,0,1,2,3,4,5,6,7
    lhu t4,2*\lane(a5)
    slli t4,t4,16
    sw t4,4*\lane(a7)
  .endr
  /* Keep S0's per-stripe configuration after the stores. Hoisting it lets
   * the vector request run ahead of the last scalar completion. */
  vsetivli zero,8,e32,m2,ta,ma
  vle32.v \dst,(a7)
.endm

.macro F3_SCALAR_STORE src
  vfncvtbf16.f.f.w v24,\src
  vse16.v v24,(a6)
.endm

/* Read each stripe before reusing scratch. The four m2 groups and the
 * shared zero v30:v31 survive the TK2 loads; v24 is reused after each store. */
.macro F3_SCALAR_ROUND op
  .irp src,v2,v4,v6,v26
    F3_SCALAR_LIFT \src
    addi a5,a5,16
  .endr
  F3_EARLY_PAIR \op
  vsetivli zero,8,e32,m2,ta,ma
  .irp src,v2,v4,v6,v26
    vfmax.vv \src,\src,v30
  .endr
  vsetivli zero,8,e16,m1,ta,ma
  .irp src,v2,v4,v6,v26
    F3_SCALAR_STORE \src
    addi a6,a6,16
  .endr
.endm

.macro F3_SCALAR_STRIPE
  F3_SCALAR_LIFT v4
  vfmax.vv v4,v4,v30
  vsetivli zero,8,e16,m1,ta,ma
  F3_SCALAR_STORE v4
  addi a5,a5,16
  addi a6,a6,16
.endm

F3_FRONT cu_fused3_early_n3
cu_fused3_front_end:
  li a7,10240
  add a7,a0,a7
  addi t0,a7,(11264-10240)
  CN_ZERO_SCRATCH_32 t0
  vsetivli zero,8,e32,m2,ta,ma
  vle32.v v30,(t0)
  addi a5,a7,(8192-10240)
  addi a6,a5,(6144-8192)

  /* C0 stripes and C1 TK2 indices 2..15. */
  F3_EARLY_BLOCK F3_SCALAR_ROUND,F3_SCALAR_STRIPE,4
  CU_CLOSE 1,5,8704
  CN_WAIT 6

  /* C2 index 1 stands alone. The first lift in round 0 clears TK2. */
  mv a1,a3
  mv a2,a4
  CU_TK2_MODE 16
  F3_PAIR 7

  /* C1 stripes and C2 TK2 indices 2..15. */
  F3_EARLY_BLOCK F3_SCALAR_ROUND,F3_SCALAR_STRIPE,7
  CU_CLOSE 2,8,9216
  CN_WAIT 9

  F3_EARLY_TAIL F3_SCALAR_STRIPE,32
  CU_FINISH 10
