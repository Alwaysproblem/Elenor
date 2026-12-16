/* Three full 16x16x32 blocks. Preserve the original schedule through WAIT 9;
 * only the subsequent BF16-to-FP32 bit expansion uses integer RVV. */
#include "cu_fuse.inc"
#include "cu_multi.inc"
#include "cu_fused3_front.inc"
#include "cu_fused3_integer.inc"

F3_FRONT cu_fused3_widen_n3
cu_fused3_front_end:
  F3_K 4,14
  CU_CLOSE 1,5,8704
  CN_WAIT 6

  mv a1,a3
  mv a2,a4
  CU_TK2_MODE 16
  F3_K 7,15
  CU_CLOSE 2,8,9216
  CN_WAIT 9

  /* CU_CLOSE leaves t1 at Frame+9728, just past the last C row. */
  addi t2,t1,(11264-9728)
  CN_ZERO_SCRATCH_32 t2
  vsetivli zero,8,e32,m2,ta,ma
  vle32.v v30,(t2)
  addi t0,t1,(8192-9728)
  addi t1,t0,(6144-8192)
  li t3,96
  vsetivli zero,8,e16,m1,ta,ma
.Lf3relu:
  F3_INTEGER_STRIPE t0,t1
  addi t0,t0,16
  addi t1,t1,16
  addi t3,t3,-1
  bne t3,x0,.Lf3relu
  CU_FINISH 10
