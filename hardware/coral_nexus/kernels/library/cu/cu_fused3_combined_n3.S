/* Three full 16x16x32 blocks. Interleave next-chain TK2 pairs with four
 * complete integer RVV stripes of the preceding WAIT-complete block. */
#include "cu_fuse.inc"
#include "cu_multi.inc"
#include "cu_fused3_front.inc"
#include "cu_fused3_early.inc"
#include "cu_fused3_integer.inc"

/* The stripe restores e16,m1 VL=8 for the next stripe, including the tail. */
.macro F3_COMBINED_STRIPE
  F3_INTEGER_STRIPE a5,a6
  addi a5,a5,16
  addi a6,a6,16
.endm

.macro F3_COMBINED_ROUND op
  F3_EARLY_PAIR \op
  vsetivli zero,8,e16,m1,ta,ma
  .rept 4
    F3_COMBINED_STRIPE
  .endr
.endm

F3_FRONT cu_fused3_combined_n3
cu_fused3_front_end:
  /* t1 is just past C0. Walk C/Y continuously and keep +0 in v30:v31. */
  addi a5,t1,(8192-8704)
  addi a6,a5,(6144-8192)
  li t0,11264
  add t0,a0,t0
  CN_ZERO_SCRATCH_32 t0
  vsetivli zero,8,e32,m2,ta,ma
  vle32.v v30,(t0)

  /* C0 stripes and C1 TK2 indices 2..15. */
  F3_EARLY_BLOCK F3_COMBINED_ROUND,F3_COMBINED_STRIPE,4
  CU_CLOSE 1,5,8704
  CN_WAIT 6

  /* C2 index 1 stands alone. Clear TK2 before the next pair restores it. */
  mv a1,a3
  mv a2,a4
  CU_TK2_MODE 16
  F3_PAIR 7
  vsetivli zero,8,e16,m1,ta,ma

  /* C1 stripes and C2 TK2 indices 2..15. */
  F3_EARLY_BLOCK F3_COMBINED_ROUND,F3_COMBINED_STRIPE,7
  CU_CLOSE 2,8,9216
  CN_WAIT 9

  vsetivli zero,8,e16,m1,ta,ma
  F3_EARLY_TAIL F3_COMBINED_STRIPE,32
  CU_FINISH 10
