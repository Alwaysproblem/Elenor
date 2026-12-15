/* CU_CLOSE leaves t0 = 16 completed rows and t1 just past the second C.
 * Process four eight-element groups per 64-byte bank stripe. Reusing those
 * two live values keeps the original cold PROGRAM footprint without padding. */
.macro CU_WIDEN_RELU_STRIPES c, zero, y, stripes
  .if \stripes != 64
    .error "expected two 16x16 BF16 drains"
  .endif
  addi t2,t1,(\zero-\c-1024)
  CN_ZERO_SCRATCH_32 t2
  vsetivli zero,8,e32,m2,ta,ma
  vle32.v v8,(t2)
  addi t3,t1,-1024
  addi t1,t1,(\y-\c-1024)
  vsetivli zero,8,e16,m1,ta,ma
.Lrelu\@:
  .rept 4
    vle16.v v2,(t3)
    vsetivli zero,8,e32,m2,ta,ma
    vzext.vf2 v4,v2
    vsll.vi v6,v4,16
    vfmax.vv v10,v6,v8
    vsetivli zero,8,e16,m1,ta,ma
    vfncvtbf16.f.f.w v24,v10
    vse16.v v24,(t1)
    addi t3,t3,16
    addi t1,t1,16
  .endr
  addi t0,t0,-1
  bne t0,x0,.Lrelu\@
.endm
