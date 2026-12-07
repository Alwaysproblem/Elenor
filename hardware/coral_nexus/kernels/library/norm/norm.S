/* K-RVV-NORM / norm: BF16 LayerNorm (mean/var reduction + 12-step Heron sqrt + scale/shift),
 * full N=16 (two 8-lane windows) (C050).
 *
 * Equation (binding-sealed, identical full/tail):
 *   Y[i] = narrow_rne(((X[i] - mean_rne(X[0:N])) /
 *                      sqrt_heron12_rne(var_rne(X[0:N], mean_rne(X[0:N])) + eps_f32)) * B[0,i] + B[1,i])
 *
 * Frame map: in0 X +0x000 (32 B), in1 B +0x400 (64 B: B[0,0:16]=scale, B[1,0:16]=shift),
 *            out Y +0x800 (32 B), scratch +0xc00 (896 B):
 *   [0..512)   S_Xrep[0..15]: each widen(X[i]) broadcast across 8 f32 words
 *   [512..576) S_Xvec[0..1]:  packed 8-lane f32 windows of widen(X)
 *   [576..640) S_Scale[0..1]: packed 8-lane f32 windows of widen(B[0, 0..15])
 *   [640..704) S_Shift[0..1]: packed 8-lane f32 windows of widen(B[1, 0..15])
 *   [704..736) K_ZERO:        0x00000000 x 8
 *   [736..768) K_N_F32:       0x41800000 (16.0) x 8
 *   [768..800) K_EPS:         0x37800000 (2^-16) x 8
 *   [800..832) K_ONE:         0x3f800000 (1.0, Heron seed) x 8
 *   [832..864) K_HALF:        0x3f000000 (0.5, Heron factor) x 8
 */
#include "cn_csrs.inc"
#include "c049_rvv.inc"
#include "c050_rvv.inc"

  .section .text._start,"ax",@progbits
  .option norvc
  .globl norm
  .type norm, @function
norm:

  CN_MFE_SUBMIT 0
  CN_WAIT 0
  CN_MFE_SUBMIT 1
  CN_WAIT 1

  addi t0, a0, 0            /* X */
  li t2, 3072
  add t2, a0, t2            /* scratch base */
  addi t5, t2, 0            /* S_Xrep cursor */
  addi t1, t2, 512          /* S_Xvec cursor */
  li t3, 16
1:
  lhu t4, 0(t0)
  slli t4, t4, 16
  sw t4, 0(t1)
  CN_FILL_STRIPE_32 t4, t5
  addi t0, t0, 2
  addi t1, t1, 4
  addi t3, t3, -1
  bne t3, x0, 1b

  /* Stage scale = B[0, 0..15] into S_Scale and shift = B[1, 0..15] into S_Shift (written once). */
  li t0, 1024
  add t0, a0, t0            /* B[0, 0] */
  addi t1, t2, 576          /* S_Scale cursor */
  li t3, 16
2:
  lhu t4, 0(t0)
  slli t4, t4, 16
  sw t4, 0(t1)
  addi t0, t0, 2
  addi t1, t1, 4
  addi t3, t3, -1
  bne t3, x0, 2b

  addi t1, t2, 640          /* S_Shift cursor; t0 already points to B[1, 0] */
  li t3, 16
3:
  lhu t4, 0(t0)
  slli t4, t4, 16
  sw t4, 0(t1)
  addi t0, t0, 2
  addi t1, t1, 4
  addi t3, t3, -1
  bne t3, x0, 3b

  /* Stage read-only broadcast constants (written once before phase 0). */
  addi t5, t2, 704
  CN_FILL_STRIPE_32 x0, t5  /* +0.0 */
  li t4, 0x41800000         /* 16.0 */
  CN_FILL_STRIPE_32 t4, t5
  li t4, 0x37800000         /* eps = 2^-16 */
  CN_FILL_STRIPE_32 t4, t5
  li t4, 0x3f800000         /* 1.0 (Heron seed) */
  CN_FILL_STRIPE_32 t4, t5
  li t4, 0x3f000000         /* 0.5 (Heron factor) */
  CN_FILL_STRIPE_32 t4, t5

  CN_SIGNAL_PHASE 0         /* input_released */

  vsetivli zero, 8, e32, m2, ta, ma

  /* Mean reduction: v12 = [mean]*8 */
  addi t5, t2, 704
  vle32.v v12, (t5)
  addi t0, t2, 0
  li t3, 16
4:
  vle32.v v4, (t0)
  vfadd.vv v12, v12, v4
  addi t0, t0, 32
  addi t3, t3, -1
  bne t3, x0, 4b
  addi t5, t2, 736
  vle32.v v10, (t5)         /* 16.0 */
  vfdiv.vv v12, v12, v10

  /* Variance + eps reduction: v14 = [var + eps]*8 */
  addi t5, t2, 704
  vle32.v v14, (t5)
  addi t0, t2, 0
  li t3, 16
5:
  vle32.v v4, (t0)
  vfsub.vv v6, v4, v12
  vfmul.vv v6, v6, v6
  vfadd.vv v14, v14, v6
  addi t0, t0, 32
  addi t3, t3, -1
  bne t3, x0, 5b
  vfdiv.vv v14, v14, v10    /* var = sum_sq / 16.0 */
  addi t5, t2, 768
  vle32.v v10, (t5)         /* eps */
  vfadd.vv v14, v14, v10    /* v = var + eps */

  /* 12-step Heron sqrt: v16 = [std]*8 */
  addi t5, t2, 800
  vle32.v v16, (t5)         /* s_0 = 1.0 */
  addi t5, t2, 832
  vle32.v v18, (t5)         /* 0.5 */
  li t3, 12
6:
  vfdiv.vv v6, v14, v16
  vfadd.vv v6, v16, v6
  vfmul.vv v16, v6, v18
  addi t3, t3, -1
  bne t3, x0, 6b

  /* Affine output pass (window 0 + window 1). */
  li t1, 2048
  add t1, a0, t1            /* Y */

  addi t5, t2, 512          /* S_Xvec[0] */
  vle32.v v4, (t5)
  vfsub.vv v6, v4, v12
  vfdiv.vv v6, v6, v16
  addi t5, t2, 576          /* S_Scale[0] */
  vle32.v v8, (t5)
  vfmul.vv v6, v6, v8
  addi t5, t2, 640          /* S_Shift[0] */
  vle32.v v8, (t5)
  vfadd.vv v6, v6, v8
  vsetivli zero, 8, e16, m1, ta, ma
  vfncvtbf16.f.f.w v24, v6
  vse16.v v24, (t1)

  vsetivli zero, 8, e32, m2, ta, ma
  addi t5, t2, 544          /* S_Xvec[1] */
  vle32.v v4, (t5)
  vfsub.vv v6, v4, v12
  vfdiv.vv v6, v6, v16
  addi t5, t2, 608          /* S_Scale[1] */
  vle32.v v8, (t5)
  vfmul.vv v6, v6, v8
  addi t5, t2, 672          /* S_Shift[1] */
  vle32.v v8, (t5)
  vfadd.vv v6, v6, v8
  vsetivli zero, 8, e16, m1, ta, ma
  vfncvtbf16.f.f.w v24, v6
  addi t1, t1, 16
  vse16.v v24, (t1)

  CN_MFE_SUBMIT 2
  CN_WAIT 2
  CN_SIGNAL_PHASE 1
  CN_TASK_RET

  .size norm, . - norm

  .globl _start
  .set _start, norm
