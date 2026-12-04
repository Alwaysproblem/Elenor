/* K-CONV-IM2COL / conv_im2col: BF16 3x3 conv through a real im2col staging pass (C048 / W5-03).
 * TWO VARIANTS, one source, both under the private kernel calling convention a0 = Frame base, no
 * stack and no static data, clobbering t0-t6, s0-s1 (the im2col odometer) and the vector registers
 * v4-v7, v8, v9, v12, v13, v16, v17, v20, v21, v24, v25 plus the tile file. Assembled without
 * CN_VME_NATIVE this is the callable LEAF compute function (host-only proof of the arithmetic;
 * zero CSR instructions; returns through `ret`): the caller places the operands in the Frame, owns
 * register saving and performs any data movement. Assembled with CN_VME_NATIVE it is the
 * installable NATIVE entry: the SAME real im2col staging below (scalar Frame loads/stores, zero
 * CSR, identical bytes in both variants) feeds the shared full-tile tensor template
 * kernels/library/vme_tensor_native.inc, whose CN_TENSOR_FULL issues START -> explicit seed ->
 * FIRST/CONTINUE/FINAL at the MACs -> controlled drain -> END -> the separate task_ret STOP, with
 * the declaration carrier of protocol/w3_vme_decl_carrier_v2.json (csrrwi x0 only). Mode rows
 * come from the single formal authority protocol/w3_vme_mode_tables_v1.json (reference template;
 * the C048 tm=12 tail rows are the template registered there through the authorized host-contract
 * reopen), never from a private copy.
 *
 * Compute plan (binding-declared, exactly computable):
 *   y[16,4,4] = conv3x3(x[3,6,6], w[16,3,3,3])   stride 1, H=W=6 -> OH=OW=4
 *   A = w_t[27,16],  w_t[k][co] = w[co][ci][kh][kw],  k = (ci*3+kh)*3+kw   (K-major A, 32 B/slice)
 *   B = P[27,16],    P[k][n]     = x[ci][oh+kh][ow+kw], n = oh*4+ow         (im2col patches)
 *   bf16 in, fp32 acc, bf16 out (explicit RNE narrow); K=27 = 13 TK2 steps (k=0..25) + 1 TK1 step
 *   (k=26, odd-K tail; reference-table transition BF16-MAC-TK2 -> BF16-MAC-TK1).
 *   The kernel really performs the layout work: both operand matrices are built by scalar Frame
 *   loads/stores (no strided/gather vector loads), then consumed unit-stride by vle16.v.
 *   NATIVE: CN_TENSOR_FULL 3072, 4096, 27 hands the template the staged A (w_t) and B (P) with
 *   M=N=16 and K=27; the template cuts the last K slice to the single TK1 step and drains RNE
 *   bf16 to out at the fixed +2048.
 *
 * Frame map: in0 +0 (x, 216 B), in1 +1024 (w, 864 B), out +2048 (y, 512 B);
 *            scratch0 +3072 (w_t, 864 B), scratch1 +4096 (P, 864 B).
 */
#ifdef CN_VME_NATIVE
/* The native variant owns the declaration carrier: CN_VME_NATIVE selects it at assemble time. The
 * leaf variant below stays the zero-CSR host-only proof of the same arithmetic. */
#include "cn_csrs.inc"
#include "vme_tensor_native.inc"
#endif
#include "vme_zvt.inc"

  .section .text._start,"ax",@progbits
  .option norvc
  .globl conv_im2col
  .type conv_im2col, @function
conv_im2col:

  /* ---- stage A: w_t[k][co] = w[co*27 + k]; outer co, inner k; unit stride both walks ---- */
  li t0, 1024
  add t0, a0, t0            /* w */
  li t1, 3072
  add t1, a0, t1            /* w_t */
  li t4, 16                 /* co */
1:
  li t3, 27                 /* k */
2:
  lh t2, 0(t0)
  sh t2, 0(t1)
  addi t0, t0, 2            /* next k of this co row */
  addi t1, t1, 32           /* next k slice element */
  addi t3, t3, -1
  bne t3, x0, 2b
  addi t1, t1, -862         /* back to slice base, +2 for the next co */
  addi t4, t4, -1
  bne t4, x0, 1b

  /* ---- stage B: im2col P[k][n] = x[ci][oh+kh][ow+kw]; k = (ci*3+kh)*3+kw, n = oh*4+ow ----
   * One shared inner body with three restore levels (kw, kh, ci) plus an explicit oh/ow odometer:
   * the position restart differs at the end of an ow row, so n is never treated as one flat walk. */
  addi t0, a0, 0            /* x cursor: starts at x[0][0][0] */
  li t1, 4096
  add t1, a0, t1            /* P */
  li s0, 4                  /* oh */
3:
  li s1, 4                  /* ow */
6:
  li t3, 3                  /* kw */
  li t4, 3                  /* kh */
  li t5, 3                  /* ci */
4:
  lh t2, 0(t0)
  sh t2, 0(t1)
  addi t0, t0, 2            /* next kw: +2 */
  addi t1, t1, 32           /* next k slice element */
  addi t3, t3, -1
  bne t3, x0, 4b
  addi t3, t3, 3            /* kw = 3 */
  addi t0, t0, 6            /* next kh: W-KW = 3 elements */
  addi t4, t4, -1
  bne t4, x0, 4b
  addi t4, t4, 3            /* kh = 3 */
  addi t0, t0, 36           /* next ci: W*H-KH*W = 18 elements */
  addi t5, t5, -1
  bne t5, x0, 4b
  addi t5, t5, 3            /* ci = 3 */
  /* t0 now sits (last_patch_elem + 1 + kh_bump + ci_bump) past this position's start, i.e.
   * 87 + (W-KW) + (W*H-KH*W) = 108 elements; the next ow start is +1 element -> -107 elems. */
  addi t0, t0, -214         /* next ow */
  addi t1, t1, -862         /* P base for the next position: -(27*32-2) */
  addi s1, s1, -1
  bne s1, x0, 6b
  addi t0, t0, 4            /* end of an ow row -> next oh start: (-105) - (-107) elements */
  addi s0, s0, -1
  bne s0, x0, 3b

#ifdef CN_VME_NATIVE
  /* ==================================================================================================
   * NATIVE ENTRY (CN_VME_NATIVE). The im2col staging above is the leaf's own, unchanged and
   * CSR-free. The shared full-tile tensor template takes the staged A (w_t @ +3072) and B (P @
   * +4096), consumes K = 27 with M = N = 16 (13 TK2 steps, then the last K slice as the single
   * TK1 step) and drains to out @ +2048 (fixed). Its expansion ends with END + task_ret: no
   * instruction may follow it in this image.
   * ================================================================================================ */
  CN_TENSOR_FULL 3072, 4096, 27
#else
  /* seed: FP32-MAC mode, explicit zero seed of the accumulator tile */
  li t1, VME_MTYPE_FP32_MAC
  li t2, VME_VTYPE_FP32_MAC
  MSETMTYPE t1, t2
  li t1, 16
  MSETTN t6, t1
  VTZERO 0

  /* compute: BF16-MAC-TK2, 13 steps over k pairs 0..25 */
  li t1, VME_MTYPE_BF16_TK2
  li t2, VME_VTYPE_BF16_TK2
  MSETMTYPE t1, t2
  li t1, 16
  MSETTN t6, t1
  li t0, 3072
  add t0, a0, t0            /* A slices = w_t */
  li t1, 4096
  add t1, a0, t1            /* B slices = P */
  li t3, 13
5:
  vle16.v v8, (t0)
  addi t2, t0, 32
  vle16.v v12, (t2)
  vle16.v v16, (t1)
  addi t2, t1, 32
  vle16.v v20, (t2)
  VTFMM_ALT 0, 8, 16
  addi t0, t0, 64
  addi t1, t1, 64
  addi t3, t3, -1
  bne t3, x0, 5b

  /* odd-K tail: k=26 single-K step; reference-table transition TK2 -> TK1 */
  vle16.v v8, (t0)          /* k=26 A slice -> v8,v9 */
  vle16.v v16, (t1)         /* k=26 B slice -> v16,v17 */
  li t1, VME_MTYPE_BF16_TK1
  li t2, VME_VTYPE_BF16_TK1
  MSETMTYPE t1, t2
  li t1, 16
  MSETTN t6, t1
  VTFMM_ALT 0, 8, 16

  /* controlled drain: per row vtmv.v.t -> vsetivli (CLEARED) -> vfncvtbf16 RNE -> vse16.v */
  li t4, VME_MTYPE_FP32_MAC
  li t5, VME_VTYPE_FP32_MAC
  li t1, 2048
  add t1, a0, t1            /* y */
  li t0, 0                  /* TSS: tile 0, row r = co */
  li t3, 16
6:
  MSETMTYPE t4, t5
  li t2, 16
  MSETTN t6, t2
  VTMV_V_T 4, RX_T0
  vsetivli zero, 16, e16, m2, ta, ma
  vfncvtbf16.f.f.w v24, v4
  vse16.v v24, (t1)         /* y[co][oh*4+ow], 16 spatial positions */
  addi t1, t1, 32
  addi t0, t0, 1
  addi t3, t3, -1
  bne t3, x0, 6b

  ret
#endif
  .size conv_im2col, . - conv_im2col

/* The family link scripts keep ENTRY(_start); _start is a symbol alias at offset 0, not a second body. */
  .globl _start
  .set _start, conv_im2col
