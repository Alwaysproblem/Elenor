/* K-AV-PRODUCT-TAIL / av_product_tail: BF16 attention . value product, C048 tail template.
 *
 * TWO VARIANTS, one source: assembled without CN_VME_NATIVE this is the callable LEAF compute
 * function (host-only proof of the arithmetic; zero CSR instructions; returns through `ret`).
 * Assembled with CN_VME_NATIVE it is the installable NATIVE entry: this family's own scalar
 * staging (the real transpose of p into the scratch slice) runs first, then the shared tensor
 * template vme_tensor_native.inc carries the declaration carrier of
 * protocol/w3_vme_decl_carrier_v2.json (csrrwi x0 only): START -> explicit seed ->
 * FIRST/CONTINUE/FINAL at the MACs -> controlled drain -> END -> the separate task_ret STOP.
 * Both use the private kernel calling convention (NOT the C ABI) a0 = Frame base, no stack and
 * no static data. Mode rows come from the single formal authority protocol/w3_vme_mode_tables_v1.json
 * (the C048 tm=12 tail rows are the template registered there through the authorized host-contract
 * reopen), never from a private copy.
 *
 * Compute plan:
 *   o[12,11] = p[12,5] . v[5,11]            o[m][n] = sum_j p[m][j] * v[j][n]
 *   A = p_t[5,12] (p_t[j][m] = p[m][j], 24 B/slice); B = v rows direct (22 B rows)
 *   tm=12, tn=11, K=5 -> 5 TK1 steps over the formal tm=12 template rows; drain rows 0..11 -> 11 bf16.
 *
 * Frame map: in0 +0 (p, 120 B), in1 +1024 (v, 110 B), out +2048 (o, 264 B);
 *            scratch0 +3072 (p_t, 120 B). The native template stores o at the fixed +2048.
 */
#ifdef CN_VME_NATIVE
/* cn_csrs.inc is a preprocessor #define file and must come BEFORE vme_zvt.inc: the carrier
 * macros below capture the C017 CSR numbers into their .macro bodies at definition time
 * (same include order as matmul_kblock). */
#include "cn_csrs.inc"
#endif
#include "vme_zvt.inc"

  .section .text._start,"ax",@progbits
  .option norvc
  .globl av_product_tail
  .type av_product_tail, @function
av_product_tail:

  /* ---- stage p_t[j][m] = p[m][j]; outer m (12 rows), inner j (5), slice = 12 bf16 (24 B) ---- */
  addi t0, a0, 0
  li t1, 3072
  add t1, a0, t1
  li t4, 12                 /* m */
1:
  li t3, 5                  /* j */
2:
  lh t2, 0(t0)
  sh t2, 0(t1)
  addi t0, t0, 2
  addi t1, t1, 24
  addi t3, t3, -1
  bne t3, x0, 2b
  addi t1, t1, -118         /* -(5*24-2) */
  addi t4, t4, -1
  bne t4, x0, 1b

#ifdef CN_VME_NATIVE
  /* ==================================================================================================
   * NATIVE ENTRY (CN_VME_NATIVE), c048_tm12 template. The scalar staging above is this family's
   * own Frame work; the shared tensor template then owns the whole declaration carrier with
   * A = p_t (Frame +3072), B = v (Frame +1024), M=12, n=11, K=5, and the fixed output +2048.
   * Every text-relative asm range and every inter-block vset* site lives inside the template;
   * this file adds none of its own.
   * ================================================================================================ */
#include "vme_tensor_native.inc"
  CN_TENSOR_TAIL 3072, 1024, 11, 5
#else
  /* seed: c048_tm12 FP32-TAIL mode, explicit zero seed */
  li t1, VME_MTYPE_FP32_TAIL
  li t2, VME_VTYPE_FP32_TAIL
  MSETMTYPE t1, t2
  li t1, 16
  MSETTN t6, t1
  VTZERO 0

  /* compute: BF16-TAIL (tm=12, tn=11, tk=1), 5 ascending j steps; B = v rows direct */
  li t1, VME_MTYPE_BF16_TAIL
  li t2, VME_VTYPE_BF16_TAIL
  MSETMTYPE t1, t2
  li t0, 3072
  add t0, a0, t0
  li t1, 1024
  add t1, a0, t1
  li t3, 5
3:
  li t4, 11
  MSETTN t6, t4             /* vl=tn (11) for the B load */
  vle16.v v16, (t1)
  li t4, 12
  MSETTN t6, t4             /* vl=tm (12) for the A load */
  vle16.v v8, (t0)
  li t4, 11
  MSETTN t6, t4             /* vl=tn for the matrix step */
  VTFMM_ALT 0, 8, 16
  addi t0, t0, 24
  addi t1, t1, 22
  addi t3, t3, -1
  bne t3, x0, 3b

  /* controlled drain: 12 rows, fp32 -> RNE bf16, 11 elements (22 B) per row */
  li t4, VME_MTYPE_FP32_TAIL
  li t5, VME_VTYPE_FP32_TAIL
  li t1, 2048
  add t1, a0, t1
  li t0, 0
  li t3, 12
4:
  MSETMTYPE t4, t5
  li t2, 16
  MSETTN t6, t2
  VTMV_V_T 4, RX_T0
  vsetivli zero, 11, e16, m2, ta, ma
  vfncvtbf16.f.f.w v24, v4
  vse16.v v24, (t1)
  addi t1, t1, 22
  addi t0, t0, 1
  addi t3, t3, -1
  bne t3, x0, 4b

  ret
#endif
  .size av_product_tail, . - av_product_tail

/* The family link scripts keep ENTRY(_start); _start is a symbol alias at offset 0, not a second body. */
  .globl _start
  .set _start, av_product_tail
