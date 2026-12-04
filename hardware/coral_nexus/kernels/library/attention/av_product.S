/* K-AV-PRODUCT / av_product: BF16 attention . value product, full 16x16 tile (C048 / W5-03).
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
 * (reference template), never from a private copy.
 *
 * Compute plan (binding-declared, exactly computable):
 *   o[16,16] = p[16,16] . v[16,16]          o[m][n] = sum_j p[m][j] * v[j][n]
 *   A = p_t[16,16] (p_t[j][m] = p[m][j], staged real transpose of p, 32 B/slice)
 *   B = v rows consumed directly (v[j][n] is already the required k-major row layout)
 *   bf16 in, fp32 acc, bf16 out (explicit RNE narrow); K=16 -> 8 TK2 steps ascending j.
 *
 * Frame map: in0 +0 (p, 512 B), in1 +1024 (v, 512 B), out +2048 (o, 512 B);
 *            scratch0 +3072 (p_t, 512 B). The native template stores o at the fixed +2048.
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
  .globl av_product
  .type av_product, @function
av_product:

  /* ---- stage p_t[j][m] = p[m][j]; outer m (16 rows), inner j (16) ---- */
  addi t0, a0, 0            /* p */
  li t1, 3072
  add t1, a0, t1            /* p_t */
  li t4, 16                 /* m */
1:
  li t3, 16                 /* j */
2:
  lh t2, 0(t0)
  sh t2, 0(t1)
  addi t0, t0, 2
  addi t1, t1, 32
  addi t3, t3, -1
  bne t3, x0, 2b
  addi t1, t1, -510         /* slice base for the next m: -(16*32-2) */
  addi t4, t4, -1
  bne t4, x0, 1b

#ifdef CN_VME_NATIVE
  /* ==================================================================================================
   * NATIVE ENTRY (CN_VME_NATIVE). The scalar staging above is this family's own Frame work; the
   * shared tensor template then owns the whole declaration carrier with A = p_t (Frame +3072),
   * B = v (Frame +1024), M=N=16, K=16, and the fixed output +2048. Every text-relative asm range
   * and every inter-block vset* site lives inside the template; this file adds none of its own.
   * ================================================================================================ */
#include "vme_tensor_native.inc"
  CN_TENSOR_FULL 3072, 1024, 16
#else
  /* seed: FP32-MAC mode, explicit zero seed */
  li t1, VME_MTYPE_FP32_MAC
  li t2, VME_VTYPE_FP32_MAC
  MSETMTYPE t1, t2
  li t1, 16
  MSETTN t6, t1
  VTZERO 0

  /* compute: BF16-MAC-TK2, 8 ascending j pairs; A = p_t slices, B = v rows */
  li t1, VME_MTYPE_BF16_TK2
  li t2, VME_VTYPE_BF16_TK2
  MSETMTYPE t1, t2
  li t1, 16
  MSETTN t6, t1
  li t0, 3072
  add t0, a0, t0
  li t1, 1024
  add t1, a0, t1
  li t3, 8
3:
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
  bne t3, x0, 3b

  /* controlled drain: o[m][n], 16 rows of 16 bf16 */
  li t4, VME_MTYPE_FP32_MAC
  li t5, VME_VTYPE_FP32_MAC
  li t1, 2048
  add t1, a0, t1
  li t0, 0
  li t3, 16
4:
  MSETMTYPE t4, t5
  li t2, 16
  MSETTN t6, t2
  VTMV_V_T 4, RX_T0
  vsetivli zero, 16, e16, m2, ta, ma
  vfncvtbf16.f.f.w v24, v4
  vse16.v v24, (t1)
  addi t1, t1, 32
  addi t0, t0, 1
  addi t3, t3, -1
  bne t3, x0, 4b

  ret
#endif
  .size av_product, . - av_product

/* The family link scripts keep ENTRY(_start); _start is a symbol alias at offset 0, not a second body. */
  .globl _start
  .set _start, av_product
