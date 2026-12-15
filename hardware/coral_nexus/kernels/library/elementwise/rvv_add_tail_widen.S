/* K-RVV-ADD-TAIL: two ten-byte windows, no padding in the active stripe. */
#include "cn_csrs.inc"
#include "c049_rvv.inc"

.section .text._start,"ax",@progbits
.option norvc
.globl _start
.globl rvv_add_tail_widen
_start:
rvv_add_tail_widen:
  CN_MFE_SUBMIT 0
  CN_WAIT 0
  CN_MFE_SUBMIT 1
  CN_WAIT 1
  mv t0,a0
  addi t1,a0,1024
  addi t2,t1,1024
  vsetivli zero,5,e16,m1,ta,ma
  vle16.v v2,(t0)
  vle16.v v4,(t1)
  CN_SIGNAL_PHASE 0
  vsetivli zero,5,e32,m2,ta,ma
  vzext.vf2 v6,v2
  vzext.vf2 v8,v4
  vsll.vi v10,v6,16
  vsll.vi v12,v8,16
  vfadd.vv v14,v10,v12
  vsetivli zero,5,e16,m1,ta,ma
  vfncvtbf16.f.f.w v16,v14
  vse16.v v16,(t2)
  CN_MFE_SUBMIT 2
  CN_WAIT 2
  CN_SIGNAL_PHASE 1
  CN_TASK_RET
