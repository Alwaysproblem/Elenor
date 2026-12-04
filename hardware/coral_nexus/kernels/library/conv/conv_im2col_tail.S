/* K-CONV-IM2COL-TAIL / conv_im2col_tail: BF16 3x3 conv through real im2col, C048 tail template.
 *
 * TWO VARIANTS, one source, both under the private kernel calling convention a0 = Frame base, no
 * stack and no static data, clobbering t0-t6, s0-s1 (the im2col odometer) and the vector registers
 * v4-v7, v8, v9, v12, v13, v16, v17, v20, v21, v24, v25 plus the tile file. Assembled without
 * CN_VME_NATIVE this is the callable LEAF compute function (host-only proof of the arithmetic;
 * zero CSR instructions; returns through `ret`): the caller places the operands in the Frame, owns
 * register saving and performs any data movement. Assembled with CN_VME_NATIVE it is the
 * installable NATIVE entry: the SAME real im2col staging below (scalar Frame loads/stores, zero
 * CSR, identical bytes in both variants) feeds the shared tm=12 tensor template
 * kernels/library/vme_tensor_native.inc, whose CN_TENSOR_TAIL issues START -> explicit seed ->
 * FIRST/CONTINUE/FINAL at the MACs -> controlled drain -> END -> the separate task_ret STOP, with
 * the declaration carrier of protocol/w3_vme_decl_carrier_v2.json (csrrwi x0 only). Mode rows
 * come from the single formal authority protocol/w3_vme_mode_tables_v1.json (the C048 tm=12 tail
 * rows are the template registered there through the authorized host-contract reopen), never from
 * a private copy.
 *
 * Tail template rows from the formal protocol table: FP32-TAIL 12321/0xD2 seed+drain, BF16-TAIL
 * 12322/0x1C9 compute, tm=12.
 *
 * Compute plan:
 *   y[12,3,3] = conv3x3(x[3,5,5], w[12,3,3,3])   H=W=5 -> OH=OW=3
 *   A = w_t[27,12], w_t[k][co] = w[co][ci][kh][kw], k=(ci*3+kh)*3+kw  (24 B/slice)
 *   B = P[27,9],    P[k][n]    = x[ci][oh+kh][ow+kw], n=oh*3+ow       (18 B/slice)
 *   K=27 -> 27 TK1 steps (tm=12, tn=9); drain rows 0..11 -> 9 bf16 (18 B) per row, RNE.
 *
 *   NATIVE: CN_TENSOR_TAIL 3072, 4096, 9, 27 hands the template the staged A (w_t) and B (P) with
 *   M=12, n=9 and K=27; the template drains RNE bf16 to out at the fixed +2048.
 *
 * Frame map: in0 +0 (x, 150 B), in1 +1024 (w, 648 B), out +2048 (y, 216 B);
 *            scratch0 +3072 (w_t, 648 B), scratch1 +4096 (P, 486 B).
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
  .globl conv_im2col_tail
  .type conv_im2col_tail, @function
conv_im2col_tail:

  /* ---- stage A: w_t[k][co] = w[co*27 + k]; 12 co rows of 27 ---- */
  li t0, 1024
  add t0, a0, t0
  li t1, 3072
  add t1, a0, t1
  li t4, 12                 /* co */
1:
  li t3, 27
2:
  lh t2, 0(t0)
  sh t2, 0(t1)
  addi t0, t0, 2
  addi t1, t1, 24           /* slice = 12 bf16 */
  addi t3, t3, -1
  bne t3, x0, 2b
  addi t1, t1, -646         /* back to slice base, +2 for the next co: -(27*24-2) */
  addi t4, t4, -1
  bne t4, x0, 1b

  /* ---- stage B: im2col P[k][n] = x[ci][oh+kh][ow+kw]; n = oh*3+ow (oh/ow odometer) ---- */
  addi t0, a0, 0
  li t1, 4096
  add t1, a0, t1
  li s0, 3                  /* oh */
3:
  li s1, 3                  /* ow */
6:
  li t3, 3                  /* kw */
  li t4, 3                  /* kh */
  li t5, 3                  /* ci */
4:
  lh t2, 0(t0)
  sh t2, 0(t1)
  addi t0, t0, 2
  addi t1, t1, 18           /* slice = 9 bf16 */
  addi t3, t3, -1
  bne t3, x0, 4b
  addi t3, t3, 3
  addi t0, t0, 4            /* next kh: W-KW = 2 elements */
  addi t4, t4, -1
  bne t4, x0, 4b
  addi t4, t4, 3
  addi t0, t0, 20           /* next ci: W*H-KH*W = 10 elements */
  addi t5, t5, -1
  bne t5, x0, 4b
  addi t5, t5, 3
  /* t0 sits 63 + (W-KW) + (W*H-KH*W) = 75 elements past the position start; next ow is +1. */
  addi t0, t0, -148         /* next ow */
  addi t1, t1, -484         /* P base for the next position: -(27*18-2) */
  addi s1, s1, -1
  bne s1, x0, 6b
  addi t0, t0, 4            /* end of an ow row -> next oh start: (-60) - (-62) elements */
  addi s0, s0, -1
  bne s0, x0, 3b

#ifdef CN_VME_NATIVE
  /* ==================================================================================================
   * NATIVE ENTRY (CN_VME_NATIVE). The im2col staging above is the leaf's own, unchanged and
   * CSR-free. The shared tm=12 tensor template takes the staged A (w_t @ +3072) and B (P @ +4096)
   * and consumes K = 27 with M = 12, n = 9 (27 TK1 steps) and drains to out @ +2048 (fixed). Its
   * expansion ends with END + task_ret: no instruction may follow it in this image.
   * ================================================================================================ */
  CN_TENSOR_TAIL 3072, 4096, 9, 27
#else
  /* seed: c048_tm12 FP32-TAIL mode, explicit zero seed */
  li t1, VME_MTYPE_FP32_TAIL
  li t2, VME_VTYPE_FP32_TAIL
  MSETMTYPE t1, t2
  li t1, 16
  MSETTN t6, t1
  VTZERO 0

  /* compute: BF16-TAIL (tm=12, tn=9, tk=1), 27 ascending K steps */
  li t1, VME_MTYPE_BF16_TAIL
  li t2, VME_VTYPE_BF16_TAIL
  MSETMTYPE t1, t2
  li t0, 3072
  add t0, a0, t0
  li t1, 4096
  add t1, a0, t1
  li t3, 27
5:
  li t4, 9
  MSETTN t6, t4             /* vl=tn for the B load (9) */
  vle16.v v16, (t1)
  li t4, 12
  MSETTN t6, t4             /* vl=tm for the A load (12) */
  vle16.v v8, (t0)
  li t4, 9
  MSETTN t6, t4             /* vl=tn for the matrix step */
  VTFMM_ALT 0, 8, 16
  addi t0, t0, 24
  addi t1, t1, 18
  addi t3, t3, -1
  bne t3, x0, 5b

  /* controlled drain: 12 rows, fp32 -> RNE bf16, 9 elements (18 B) per row */
  li t4, VME_MTYPE_FP32_TAIL
  li t5, VME_VTYPE_FP32_TAIL
  li t1, 2048
  add t1, a0, t1
  li t0, 0
  li t3, 12
6:
  MSETMTYPE t4, t5
  li t2, 16
  MSETTN t6, t2
  VTMV_V_T 4, RX_T0
  vsetivli zero, 9, e16, m2, ta, ma
  vfncvtbf16.f.f.w v24, v4
  vse16.v v24, (t1)
  addi t1, t1, 18
  addi t0, t0, 1
  addi t3, t3, -1
  bne t3, x0, 6b

  ret
#endif
  .size conv_im2col_tail, . - conv_im2col_tail

/* The family link scripts keep ENTRY(_start); _start is a symbol alias at offset 0, not a second body. */
  .globl _start
  .set _start, conv_im2col_tail
