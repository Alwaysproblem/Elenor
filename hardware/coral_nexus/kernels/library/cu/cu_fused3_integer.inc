/* Caller supplies GPRs pointing at 16 bytes of WAIT-complete C and writable
 * Y, v30:v31 = eight FP32 +0, and frm=RNE. Entry and exit: ordinary RVV
 * VL=8, e16,m1,ta,ma. Clobbers v2, v4:v5, v6:v7, v26:v27 and v24; leaves
 * GPRs and the zero group unchanged. Keep the whole stripe contiguous. */
.macro F3_INTEGER_STRIPE c, y
  vle16.v v2,(\c)
  vsetivli zero,8,e32,m2,ta,ma
  vzext.vf2 v4,v2
  vsll.vi v6,v4,16
  vfmax.vv v26,v6,v30
  vsetivli zero,8,e16,m1,ta,ma
  vfncvtbf16.f.f.w v24,v26
  vse16.v v24,(\y)
.endm
