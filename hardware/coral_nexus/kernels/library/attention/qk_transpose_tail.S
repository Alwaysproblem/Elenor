/* K-QK-TRANSPOSE-TAIL / qk_transpose_tail: BF16 Q.K^T through real transposes, C048 tail template.
 *
 * TWO VARIANTS, one source, both built on the REAL double transposition: the kernel itself stages
 * both operands into Frame scratch with scalar lh/sh (no CSR, no mode claim, no tile touch) BEFORE
 * the region starts:
 *   A = q_t[5,12], q_t[d][m] = q[m][d]   (24 B per d slice, scratch0 +3072)
 *   B = k_t[5,11], k_t[d][n] = k[n][d]   (22 B per d slice, scratch1 +4096)
 * Assembled without CN_VME_NATIVE this is the callable LEAF compute function (host-only): it is
 * entered with a0 = Frame base and returns through `ret` under a private kernel calling
 * convention (NOT the C ABI): a0 is read-only input, the return address is ra, and the function
 * clobbers t0-t6 and the vector registers v4-v7, v8, v9, v12, v13, v16, v17, v20, v21, v24, v25
 * plus the tile file; it uses no stack and no static data, and it touches no CSR at all (no Nexus
 * CSR, no END, no task_ret, no region/chain declaration) so it is not an install image: the
 * caller places the operands in the Frame, owns register saving and performs any data movement.
 * Assembled with CN_VME_NATIVE it is the installable NATIVE entry: after the unchanged staging it
 * calls the shared sealed tensor entry of vme_tensor_native.inc on the c048_tm12 tail template
 * rows -- START -> explicit seed -> FIRST/CONTINUE/FINAL at the three MAC sites -> controlled
 * drain -> END -> the separate task_ret STOP, with the declaration carrier of
 * protocol/w3_vme_decl_carrier_v2.json (csrrwi x0 only), chain id 0 and the output at out +2048;
 * the native image contains no `ret` and clobbers the same registers. Mode rows come from the
 * single formal authority protocol/w3_vme_mode_tables_v1.json (the C048 tm=12 tail rows are the
 * template registered there through the authorized host-contract reopen), never from a private
 * copy.
 *
 * Tail template rows from the formal protocol table: FP32-TAIL (tm12/tk1/mtwiden1 = mtype 12321,
 * vtype 0xD2) seed/drain and BF16-TAIL (tm12/tk1/mtwiden2 = mtype 12322, vtype 0x1C9) compute.
 *
 * Compute plan:
 *   s[12,11] = q[12,5] . k[11,5]^T          s[m][n] = sum_d q[m][d] * k[n][d], D=5
 *   tm=12, tn=11, K=5 -> 5 TK1 steps over the formal tm=12 template rows; drain rows 0..11 -> 11
 *   bf16 (22 B).
 *
 * Launch state: a0 = per-Context Frame base; text is shared across Contexts (no absolute data).
 * Frame map: in0 +0 (q, 120 B), in1 +1024 (k, 110 B), out +2048 (s, 264 B);
 *            scratch0 +3072 (q_t, 120 B), scratch1 +4096 (k_t, 110 B).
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
  .globl qk_transpose_tail
  .type qk_transpose_tail, @function
qk_transpose_tail:

  /* ---- stage q_t[d][m] = q[m][d]; 12 rows of 5, slice = 12 bf16 (24 B) ---- */
  addi t0, a0, 0
  li t1, 3072
  add t1, a0, t1
  li t4, 12                 /* m */
1:
  li t3, 5                  /* d */
2:
  lh t2, 0(t0)
  sh t2, 0(t1)
  addi t0, t0, 2
  addi t1, t1, 24
  addi t3, t3, -1
  bne t3, x0, 2b
  addi t1, t1, -118         /* slice base for the next m: -(5*24-2) */
  addi t4, t4, -1
  bne t4, x0, 1b

  /* ---- stage k_t[d][n] = k[n][d]; 11 rows of 5, slice = 11 bf16 (22 B) ---- */
  li t0, 1024
  add t0, a0, t0
  li t1, 4096
  add t1, a0, t1
  li t4, 11
3:
  li t3, 5
4:
  lh t2, 0(t0)
  sh t2, 0(t1)
  addi t0, t0, 2
  addi t1, t1, 22
  addi t3, t3, -1
  bne t3, x0, 4b
  addi t1, t1, -108         /* -(5*22-2) */
  addi t4, t4, -1
  bne t4, x0, 3b
#ifdef CN_VME_NATIVE
  /* ==================================================================================================
   * NATIVE ENTRY (CN_VME_NATIVE), c048_tm12 tail template. The scalar staging above is the REAL
   * double transpose (24 B q_t / 22 B k_t slices); it runs before the region, touches no tile,
   * claims no mode and carries no vset*, outside every sealed asm range. The shared sealed tensor
   * entry (vme_tensor_native.inc) then owns the controlled path: seed, the five TK1 MACs split
   * across the three declared chain sites (FIRST + one CONTINUE loop site + FINAL), the RNE drain
   * of 12 rows x 11 bf16 (22 B) to out +2048, END and the separate task_ret STOP.
   * M = 12, N = 11, A = q_t at +3072, B = k_t at +4096, K = 5.
   * ================================================================================================ */
#include "vme_tensor_native.inc"
  CN_TENSOR_TAIL 3072, 4096, 11, 5
#else

  /* seed: c048_tm12 FP32-TAIL mode, explicit zero seed */
  li t1, VME_MTYPE_FP32_TAIL
  li t2, VME_VTYPE_FP32_TAIL
  MSETMTYPE t1, t2
  li t1, 16
  MSETTN t6, t1
  VTZERO 0

  /* compute: BF16-TAIL (tm=12, tn=11, tk=1), 5 ascending d steps */
  li t1, VME_MTYPE_BF16_TAIL
  li t2, VME_VTYPE_BF16_TAIL
  MSETMTYPE t1, t2
  li t0, 3072
  add t0, a0, t0
  li t1, 4096
  add t1, a0, t1
  li t3, 5
5:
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
  bne t3, x0, 5b

  /* controlled drain: 12 rows, fp32 -> RNE bf16, 11 elements (22 B) per row */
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
  vsetivli zero, 11, e16, m2, ta, ma
  vfncvtbf16.f.f.w v24, v4
  vse16.v v24, (t1)
  addi t1, t1, 22
  addi t0, t0, 1
  addi t3, t3, -1
  bne t3, x0, 6b

  ret
#endif
  .size qk_transpose_tail, . - qk_transpose_tail

/* The family link scripts keep ENTRY(_start); _start is a symbol alias at offset 0, not a second body. */
  .globl _start
  .set _start, qk_transpose_tail
