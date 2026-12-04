/* K-QK-TRANSPOSE / qk_transpose: BF16 Q.K^T through real transposed staging (C048 / W5-03).
 *
 * TWO VARIANTS, one source, both built on the REAL double transposition: the kernel itself stages
 * both operands into Frame scratch with scalar lh/sh (no CSR, no mode claim, no tile touch) BEFORE
 * the region starts:
 *   A = q_t[32,16], q_t[d][m] = q[m][d]   (K-major A, 32 B per d slice, scratch0 +3072)
 *   B = k_t[32,16], k_t[d][n] = k[n][d]   (32 B per d slice, scratch1 +4096)
 * Assembled without CN_VME_NATIVE this is the callable LEAF compute function (host-only): it is
 * entered with a0 = Frame base and returns through `ret` under a private kernel calling
 * convention (NOT the C ABI): a0 is read-only input, the return address is ra, and the function
 * clobbers t0-t6 and the vector registers v4-v7, v8, v9, v12, v13, v16, v17, v20, v21, v24, v25
 * plus the tile file; it uses no stack and no static data, and it touches no CSR at all (no Nexus
 * CSR, no END, no task_ret, no region/chain declaration) so it is not an install image: the
 * caller places the operands in the Frame, owns register saving and performs any data movement.
 * Assembled with CN_VME_NATIVE it is the installable NATIVE entry: after the unchanged staging it
 * calls the shared sealed tensor entry of vme_tensor_native.inc -- START -> explicit seed ->
 * FIRST/CONTINUE/FINAL at the three MAC sites -> controlled drain -> END -> the separate task_ret
 * STOP, with the declaration carrier of protocol/w3_vme_decl_carrier_v2.json (csrrwi x0 only),
 * chain id 0 and the output at out +2048; the native image contains no `ret` and clobbers the
 * same registers. Mode rows come from the single formal authority protocol/w3_vme_mode_tables_v1.json
 * (reference template), never from a private copy.
 *
 * Compute plan (binding-declared, exactly computable):
 *   s[16,16] = q[16,32] . k[16,32]^T        s[m][n] = sum_d q[m][d] * k[n][d], D=32
 *   bf16 in, fp32 acc, bf16 out (explicit RNE narrow); K=32 -> 16 TK2 steps ascending d.
 *
 * Launch state: a0 = per-Context Frame base; text is shared across Contexts (no absolute data).
 * Frame map: in0 +0 (q, 1024 B), in1 +1024 (k, 1024 B), out +2048 (s, 512 B);
 *            scratch0 +3072 (q_t, 1024 B), scratch1 +4096 (k_t, 1024 B).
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
  .globl qk_transpose
  .type qk_transpose, @function
qk_transpose:

  /* ---- stage q_t[d][m] = q[m][d]; outer m (16 rows), inner d (32) ---- */
  addi t0, a0, 0            /* q */
  li t1, 3072
  add t1, a0, t1            /* q_t */
  li t4, 16                 /* m */
1:
  li t3, 32                 /* d */
2:
  lh t2, 0(t0)
  sh t2, 0(t1)
  addi t0, t0, 2            /* next d of this row */
  addi t1, t1, 32           /* next d slice element */
  addi t3, t3, -1
  bne t3, x0, 2b
  addi t1, t1, -1022        /* slice base for the next m: -(32*32-2) */
  addi t4, t4, -1
  bne t4, x0, 1b

  /* ---- stage k_t[d][n] = k[n][d]; same shape ---- */
  li t0, 1024
  add t0, a0, t0
  li t1, 4096
  add t1, a0, t1
  li t4, 16
3:
  li t3, 32
4:
  lh t2, 0(t0)
  sh t2, 0(t1)
  addi t0, t0, 2
  addi t1, t1, 32
  addi t3, t3, -1
  bne t3, x0, 4b
  addi t1, t1, -1022
  addi t4, t4, -1
  bne t4, x0, 3b
#ifdef CN_VME_NATIVE
  /* ==================================================================================================
   * NATIVE ENTRY (CN_VME_NATIVE). The scalar staging above is the REAL double transpose: it runs
   * before the region, touches no tile and claims no mode, so it stays outside every sealed asm
   * range and carries no vset*. The shared sealed tensor entry (vme_tensor_native.inc) then owns
   * the controlled path: seed, the 16 TK2 MACs split across the three declared chain sites
   * (FIRST + one CONTINUE loop site + FINAL), the RNE drain of 16 rows x 16 bf16 to out +2048,
   * END and the separate task_ret STOP. M = N = 16, A = q_t at +3072, B = k_t at +4096, K = 32.
   * ================================================================================================ */
#include "vme_tensor_native.inc"
  CN_TENSOR_FULL 3072, 4096, 32
#else

  /* seed: FP32-MAC mode, explicit zero seed */
  li t1, VME_MTYPE_FP32_MAC
  li t2, VME_VTYPE_FP32_MAC
  MSETMTYPE t1, t2
  li t1, 16
  MSETTN t6, t1
  VTZERO 0

  /* compute: BF16-MAC-TK2 over 16 ascending d pairs */
  li t1, VME_MTYPE_BF16_TK2
  li t2, VME_VTYPE_BF16_TK2
  MSETMTYPE t1, t2
  li t1, 16
  MSETTN t6, t1
  li t0, 3072
  add t0, a0, t0            /* q_t slices */
  li t1, 4096
  add t1, a0, t1            /* k_t slices */
  li t3, 16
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

  /* controlled drain: s[m][n], 16 rows of 16 bf16 */
  li t4, VME_MTYPE_FP32_MAC
  li t5, VME_VTYPE_FP32_MAC
  li t1, 2048
  add t1, a0, t1
  li t0, 0
  li t3, 16
6:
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
  bne t3, x0, 6b

  ret
#endif
  .size qk_transpose, . - qk_transpose

/* The family link scripts keep ENTRY(_start); _start is a symbol alias at offset 0, not a second body. */
  .globl _start
  .set _start, qk_transpose
