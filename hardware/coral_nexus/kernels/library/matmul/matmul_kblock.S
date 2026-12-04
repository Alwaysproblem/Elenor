/* K-MATMUL-KBLOCK / matmul_kblock: BF16 K-blocked matmul, full 16x16 tile (C048 / W5-03).
 *
 * TWO VARIANTS, one source: assembled without CN_VME_NATIVE this is the callable LEAF compute
 * function (host-only proof of the arithmetic; zero CSR instructions; returns through `ret`).
 * Assembled with CN_VME_NATIVE it is the installable NATIVE entry: START -> explicit seed ->
 * FIRST/CONTINUE/FINAL at the MACs -> controlled drain -> END -> the separate task_ret STOP, with
 * the declaration carrier of protocol/w3_vme_decl_carrier_v2.json (csrrwi x0 only). Both use the
 * private kernel calling convention a0 = Frame base, no stack and no static data. Mode rows come
 * from the single formal authority protocol/w3_vme_mode_tables_v1.json (reference template), never
 * from a private copy.
 *
 * Compute plan (binding-declared, exactly computable):
 *   c[16,16] = a_t[32,16] . b[32,16]          a_t is K-MAJOR (a_t[k][m], 32 B per k slice)
 *   bf16 in, fp32 accumulator, bf16 out (explicit RNE narrow at drain)
 *   seed: FP32-MAC (mtype 16417 / vtype 0xD2), vtzero mt0 (explicit zero seed, no implicit clear)
 *   compute: BF16-MAC-TK2 (16450 / 0x1C9), K=32 -> 16 TK2 steps, ascending k pairs
 *   drain: per row r=0..15: FP32-MAC restore -> vtmv.v.t row -> vsetivli SEW16/LMUL2 (CLEARED) ->
 *          vfncvtbf16.f.f.w (RNE) -> vse16.v 16 elems to out + 32*r
 *
 * Operand frame (RTL VTXMMXTVV EEW16 rule, rvv_backend_decode_unit_ari_de2.sv): A = vs2+{0,1,4,5}
 * = v8,v9 (k0 rows 0-7/8-15) and v12,v13 (k1 rows); B = vs1+{0,1,4,5} = v16,v17 (k0 cols) and
 * v20,v21 (k1 cols). Linear element order per k slice is (k, index) with index = m for A, n for B.
 *
 * Launch state: a0 = per-Context Frame base; text is shared across Contexts (no absolute data).
 * Frame map: in0 +0 (1024 B), in1 +1024 (1024 B), out +2048 (512 B). No scratch, no stack.
 */
#ifdef CN_VME_NATIVE
/* The native variant owns the declaration carrier: CN_VME_NATIVE selects it at assemble time. The
 * leaf variant below stays the zero-CSR host-only proof of the same arithmetic. */
#include "cn_csrs.inc"
#endif
#include "vme_zvt.inc"

  .section .text._start,"ax",@progbits
  .option norvc
  .globl matmul_kblock
  .type matmul_kblock, @function
matmul_kblock:

#ifdef CN_VME_NATIVE
  /* ==================================================================================================
   * NATIVE ENTRY (CN_VME_NATIVE). Text-relative asm ranges are the __cn_asm_begin_<n>/end_<n> symbols.
   * Every `vset*` is OUTSIDE those ranges (inter-block CLEARED transition); every block re-enters its
   * sealed mode with the mset* restore preamble. Declarations use only `csrrwi x0, CSR, uimm`
   * (protocol/w3_vme_decl_carrier_v2.json), chain id 0.
   * ================================================================================================ */

  /* inter-block start: known vl, no mode claim (NONE stays NONE) */
  CN_VSET_E16_M2 0

  /* block 0: seed -- FP32-MAC mode, START after the seed-mode mset and before the explicit zero seed */
  CN_ASM_BEGIN 0
  li t1, VME_MTYPE_FP32_MAC
  li t2, VME_VTYPE_FP32_MAC
  MSETMTYPE t1, t2
  li t1, 16
  MSETTN t6, t1
  VME_DECL_START
  VTZERO 0
  CN_ASM_END 0

  /* block 1: first MAC -- BF16-MAC-TK2 restore, FIRST on the first K block */
  CN_VSET_E16_M2 0
  CN_ASM_BEGIN 1
  li t1, VME_MTYPE_BF16_TK2
  li t2, VME_VTYPE_BF16_TK2
  MSETMTYPE t1, t2
  li t1, 16
  MSETTN t6, t1
  addi t0, a0, 0            /* A: k-major slices, 32 B per k */
  li t1, 1024
  add t1, a0, t1            /* B: row-major k rows, 32 B per k */
  vle16.v v8, (t0)
  addi t2, t0, 32
  vle16.v v12, (t2)
  vle16.v v16, (t1)
  addi t2, t1, 32
  vle16.v v20, (t2)
  VME_DECL_FIRST 0
  VTFMM_ALT 0, 8, 16
  addi t0, t0, 64
  addi t1, t1, 64
  CN_ASM_END 1

  /* block 2: the 14 middle MACs -- each one is immediately preceded by CONTINUE */
  li t3, 14
  CN_ASM_BEGIN 2
1:
  vle16.v v8, (t0)
  addi t2, t0, 32
  vle16.v v12, (t2)
  vle16.v v16, (t1)
  addi t2, t1, 32
  vle16.v v20, (t2)
  VME_DECL_CONTINUE 0
  VTFMM_ALT 0, 8, 16
  addi t0, t0, 64
  addi t1, t1, 64
  addi t3, t3, -1
  bne t3, x0, 1b
  CN_ASM_END 2

  /* block 3: the 16th MAC is the FINAL accumulate; FINAL never frees the region */
  CN_ASM_BEGIN 3
  vle16.v v8, (t0)
  addi t2, t0, 32
  vle16.v v12, (t2)
  vle16.v v16, (t1)
  addi t2, t1, 32
  vle16.v v20, (t2)
  VME_DECL_FINAL 0
  VTFMM_ALT 0, 8, 16
  CN_ASM_END 3

  /* controlled drain: per row, inter-block vset -> FP32-MAC restore -> vtmv.v.t -> vset -> RNE
   * narrow -> vse16.v. The vsetivli sites are outside every sealed asm range. */
  li t4, VME_MTYPE_FP32_MAC
  li t5, VME_VTYPE_FP32_MAC
  li t1, 2048
  add t1, a0, t1
  li t0, 0
  li t3, 16
2:
  CN_VSET_E16_M2 0
  CN_ASM_BEGIN 4
  MSETMTYPE t4, t5
  li t2, 16
  MSETTN t6, t2
  VTMV_V_T 4, RX_T0
  CN_ASM_END 4
  CN_VSET_E16_M2 16
  CN_ASM_BEGIN 5
  vfncvtbf16.f.f.w v24, v4
  vse16.v v24, (t1)
  CN_ASM_END 5
  addi t1, t1, 32
  addi t0, t0, 1
  addi t3, t3, -1
  bne t3, x0, 2b

  /* END is its own accepted declaration after the final output store; task_ret is a separate STOP. */
  VME_DECL_END
  VME_TASK_RET
#else
  /* seed: FP32-MAC mode, explicit zero seed of the accumulator tile */
  li t1, VME_MTYPE_FP32_MAC
  li t2, VME_VTYPE_FP32_MAC
  MSETMTYPE t1, t2
  li t1, 16
  MSETTN t6, t1
  VTZERO 0

  /* compute: BF16-MAC-TK2, one step per ascending k pair (k0=2j, k1=2j+1) */
  li t1, VME_MTYPE_BF16_TK2
  li t2, VME_VTYPE_BF16_TK2
  MSETMTYPE t1, t2
  li t1, 16
  MSETTN t6, t1
  addi t0, a0, 0            /* A: k-major slices, 32 B per k */
  li t1, 1024
  add t1, a0, t1            /* B: row-major k rows, 32 B per k */
  li t3, 16                 /* 16 K blocks */
1:
  vle16.v v8, (t0)          /* A k0 rows 0-7 / 8-15 -> v8,v9 */
  addi t2, t0, 32
  vle16.v v12, (t2)         /* A k1 rows -> v12,v13 */
  vle16.v v16, (t1)         /* B k0 cols -> v16,v17 */
  addi t2, t1, 32
  vle16.v v20, (t2)         /* B k1 cols -> v20,v21 */
  VTFMM_ALT 0, 8, 16        /* mt0 += A^T . B */
  addi t0, t0, 64
  addi t1, t1, 64
  addi t3, t3, -1
  bne t3, x0, 1b

  /* controlled drain: per row vtmv.v.t -> vsetivli (CLEARED) -> vfncvtbf16 RNE -> vse16.v */
  li t4, VME_MTYPE_FP32_MAC
  li t5, VME_VTYPE_FP32_MAC
  li t1, 2048
  add t1, a0, t1            /* out */
  li t0, 0                  /* TSS: tile 0, row r */
  li t3, 16
2:
  MSETMTYPE t4, t5          /* CLEARED -> FP32-MAC restore preamble (drain whitelist head) */
  li t2, 16
  MSETTN t6, t2
  VTMV_V_T 4, RX_T0            /* one tile row -> v4..v7 (16 fp32) */
  vsetivli zero, 16, e16, m2, ta, ma   /* FP32-MAC -> CLEARED */
  vfncvtbf16.f.f.w v24, v4  /* RNE narrow, IEEE flags */
  vse16.v v24, (t1)         /* 16 bf16 = 32 B */
  addi t1, t1, 32
  addi t0, t0, 1
  addi t3, t3, -1
  bne t3, x0, 2b

  ret
#endif
  .size matmul_kblock, . - matmul_kblock

/* The family link scripts keep ENTRY(_start); _start is a symbol alias at offset 0, not a second body. */
  .globl _start
  .set _start, matmul_kblock
