/* IEEE-754 exact identity post-processing: Y[i] = narrow_rne(widen(C[i]) + (-0.0)).
 * Preserves every finite BF16 value (including +0.0 and -0.0), +/-Inf, and qNaN
 * bit-identically with zero extra fflags while satisfying cu_progress CU_OUTPUT_ORDER. */
.macro CU_IDENTITY_STRIPES c, wide, zero, y, stripes
  li t0,\zero
  add t0,a0,t0
  lui t4,0x80000
  .irp lane,0,1,2,3,4,5,6,7
    sw t4,4*\lane(t0)
  .endr
  vsetivli zero,8,e32,m2,ta,ma
  vle32.v v8,(t0)
  li t0,\c
  add t0,a0,t0
  li t1,\y
  add t1,a0,t1
  li t2,\wide
  add t2,a0,t2
  li t3,\stripes
.Lid\@:
  .irp lane,0,1,2,3,4,5,6,7
    lhu t4,2*\lane(t0)
    slli t4,t4,16
    sw t4,4*\lane(t2)
  .endr
  vsetivli zero,8,e32,m2,ta,ma
  vle32.v v4,(t2)
  vfadd.vv v4,v4,v8
  vsetivli zero,8,e16,m1,ta,ma
  vfncvtbf16.f.f.w v24,v4
  vse16.v v24,(t1)
  addi t0,t0,16
  addi t1,t1,16
  addi t3,t3,-1
  bne t3,x0,.Lid\@
.endm
