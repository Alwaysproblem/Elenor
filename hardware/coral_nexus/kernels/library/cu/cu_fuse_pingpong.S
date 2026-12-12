/* A0/A1 and B0/B1 are consecutive K-major blocks in their respective bindings.
 * Y0 and Y1 do not alias. Reuse C and widening scratch only after producing Y0. */
#include "cu_fuse.inc"
CU_BEGIN cu_fuse_pingpong
  CU_SEED
  mv t0,a0
  li t1,2048
  add t1,a0,t1

  /* One read credit. Prefetch the next block while consuming the current one. */
  CU_MAC_PAIR prefetch_a=4
  CU_MAC_LOOP 7
  CN_WAIT 4
  CU_MAC_PAIR prefetch_b=5
  CU_MAC_LOOP 6
  CN_WAIT 5
  /* Refill the retired A0 half in a new event incarnation. The range gate must
   * protect the last old read even though this program reuses identical bytes. */
  CU_MAC_PAIR refill_a=0
  CU_DRAIN_RELU c=5120, wide=6144, zero=7168, y=4096
  CN_WAIT 0
  CN_SIGNAL_PHASE 0

  CU_SEED
  addi t0,a0,1024
  li t1,3072
  add t1,a0,t1
  CU_MAC_PAIR
  CU_SUBMIT 6
  CU_MAC_LOOP 15
  CU_DRAIN_RELU c=5120, wide=6144, zero=7168, y=4608
  CN_WAIT 6
  CU_FINISH 7
