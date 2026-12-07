/* c050_rvv.inc: shared macros for the C050 RVV kernel families (W5-03: softmax, softmax_online,
 * norm). Kept separate from c049_rvv.inc so all C049 images retain byte-identical provenance.
 *
 * Invariants:
 *   - Every scratch word is written AT MOST ONCE by scalar sw before CN_SIGNAL_PHASE 0, and
 *     read only via vle32.v afterwards (split scalar/vector LSU coherence).
 *   - ZERO vector stores (vse*) to scratch memory (passive SRAM store-enable guard requires
 *     every committed vector store to target Y only).
 *   - No scalar FP instruction anywhere; frm untouched (RNE default), fflags never read/written.
 */

/* Fill one 32-byte broadcast stripe (8 x f32) with register val_reg, advancing ptr_reg by 32. */
.macro CN_FILL_STRIPE_32 val_reg, ptr_reg
  sw \val_reg, 0(\ptr_reg)
  sw \val_reg, 4(\ptr_reg)
  sw \val_reg, 8(\ptr_reg)
  sw \val_reg, 12(\ptr_reg)
  sw \val_reg, 16(\ptr_reg)
  sw \val_reg, 20(\ptr_reg)
  sw \val_reg, 24(\ptr_reg)
  sw \val_reg, 28(\ptr_reg)
  addi \ptr_reg, \ptr_reg, 32
.endm

/* Deterministic RVV FP32 RNE exp_approx (exp_taylor4_scale64_sq6_clamped_rne_v1):
 *   zc = maxNum(z, -20.0)
 *   u  = fmul_rne(zc, 1/64)
 *   p  = 1 + u * (1 + u * (1/2 + u * (1/6 + u * (1/24))))   (no fusion)
 *   out = p^(2^6) via 6 RNE squarings
 *
 * Constant stripes at kexp_base:
 *   +0:   0xc1a00000 (-20.0, z_floor)
 *   +32:  0x3c800000 (1/64, scale)
 *   +64:  0x3d2aaaab (1/24, c4)
 *   +96:  0x3e2aaaab (1/6, c3)
 *   +128: 0x3f000000 (1/2, c2)
 *   +160: 0x3f800000 (1.0, c1 and c0)
 *
 * Clobbers: t5, \vu, \vp, \vtmp. (\vz may alias \vu.)
 * Per-invocation vector op counts: 6 vle32.v, 1 vfmax.vv, 11 vfmul.vv, 4 vfadd.vv.
 */
.macro CN_EXP_APPROX vz, vu, vp, vtmp, kexp_base
  addi t5, \kexp_base, 0
  vle32.v \vtmp, (t5)
  vfmax.vv \vu, \vz, \vtmp
  addi t5, \kexp_base, 32
  vle32.v \vtmp, (t5)
  vfmul.vv \vu, \vu, \vtmp
  addi t5, \kexp_base, 64
  vle32.v \vp, (t5)
  addi t5, \kexp_base, 96
  vle32.v \vtmp, (t5)
  vfmul.vv \vp, \vp, \vu
  vfadd.vv \vp, \vp, \vtmp
  addi t5, \kexp_base, 128
  vle32.v \vtmp, (t5)
  vfmul.vv \vp, \vp, \vu
  vfadd.vv \vp, \vp, \vtmp
  addi t5, \kexp_base, 160
  vle32.v \vtmp, (t5)
  vfmul.vv \vp, \vp, \vu
  vfadd.vv \vp, \vp, \vtmp
  vfmul.vv \vp, \vp, \vu
  vfadd.vv \vp, \vp, \vtmp
  vfmul.vv \vp, \vp, \vp
  vfmul.vv \vp, \vp, \vp
  vfmul.vv \vp, \vp, \vp
  vfmul.vv \vp, \vp, \vp
  vfmul.vv \vp, \vp, \vp
  vfmul.vv \vp, \vp, \vp
.endm
