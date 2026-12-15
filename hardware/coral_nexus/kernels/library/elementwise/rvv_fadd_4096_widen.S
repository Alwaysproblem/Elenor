/* K-RVV-ADD with in-register BF16 expansion, VLEN=128, default frm=RNE.
 * X, B and Y each span 512 contiguous stripes of eight BF16 elements.
 * The original 4096-byte scratch reservation remains unused. */
#include "cn_csrs.inc"
#include "c049_rvv.inc"

/* Enter and leave at VL=8, e16,m1. Peel the last stripe to release both
 * inputs exactly once after the last loads, before publishing Y. */
.macro ADD_STRIPE last
  vle16.v v2, (s0)
  vle16.v v4, (s1)
  .if \last
    CN_SIGNAL_PHASE 0
  .else
    addi s0, s0, 16
    addi s1, s1, 16
  .endif

  vsetivli zero, 8, e32, m2, ta, ma
  vzext.vf2 v6, v2
  vzext.vf2 v8, v4
  vsll.vi v10, v6, 16
  vsll.vi v12, v8, 16
  vfadd.vv v14, v10, v12
  vsetivli zero, 8, e16, m1, ta, ma
  vfncvtbf16.f.f.w v16, v14
  vse16.v v16, (s2)
.endm

  .section .text._start,"ax",@progbits
  .option norvc
  .globl rvv_fadd_4096_widen
  .type rvv_fadd_4096_widen, @function
rvv_fadd_4096_widen:
  CN_MFE_SUBMIT 0
  CN_WAIT 0
  CN_MFE_SUBMIT 1
  CN_WAIT 1

  addi s0, a0, 0
  li s1, 8192
  add s1, a0, s1
  li s2, 16384
  add s2, a0, s2

  vsetivli zero, 8, e16, m1, ta, ma
  li t3, 511
.Ladd:
  ADD_STRIPE 0
  addi s2, s2, 16
  addi t3, t3, -1
  bne t3, x0, .Ladd

  ADD_STRIPE 1
  CN_MFE_SUBMIT 2
  CN_WAIT 2
  CN_SIGNAL_PHASE 1
  CN_TASK_RET

  .size rvv_fadd_4096_widen, . - rvv_fadd_4096_widen
  .globl _start
  .set _start, rvv_fadd_4096_widen
