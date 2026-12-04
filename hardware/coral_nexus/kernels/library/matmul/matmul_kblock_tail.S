/* K-MATMUL-KBLOCK-TAIL / matmul_kblock_tail: BF16 K-blocked matmul, C048 tail template (W5-03).
 *
 * TWO VARIANTS, one source: assembled without CN_VME_NATIVE this is the callable LEAF compute
 * function (host-only proof of the arithmetic; zero CSR instructions; returns through `ret`).
 * Assembled with CN_VME_NATIVE it is the installable NATIVE entry: START -> explicit seed ->
 * FIRST/CONTINUE/FINAL at the MACs -> controlled drain -> END -> the separate task_ret STOP, with
 * the declaration carrier of protocol/w3_vme_decl_carrier_v2.json (csrrwi x0 only). The native
 * variant never reuses the leaf's MSETTN 11->12->11 sequence: c048_tm12 has no self transition, so
 * the load vl values come from inter-block vsetivli and each MAC block restores BF16-TAIL with one
 * msettn while vl is zero. No stack, no static data.
 *
 * Tail template rows from the formal protocol table: FP32-TAIL (tm12/tk1/mtwiden1 = mtype 12321,
 * vtype 0xD2) seed/drain and BF16-TAIL (tm12/tk1/mtwiden2 = mtype 12322, vtype 0x1C9) compute.
 * K=5 -> five TK1 steps.
 *
 * Compute plan:
 *   c[12,11] = a_t[5,12] . b[5,11]            a_t K-MAJOR (24 B per k slice), b row-major (22 B rows)
 *   seed vtzero mt0; tm=12, tn=11; drain rows 0..11 -> 11 bf16 (22 B) per row, RNE.
 *
 * Frame map: in0 +0 (120 B), in1 +1024 (110 B), out +2048 (264 B).
 */
#ifdef CN_VME_NATIVE
/* The native variant owns the declaration carrier: CN_VME_NATIVE selects it at assemble time. The
 * leaf variant below stays the zero-CSR host-only proof of the same arithmetic. */
#include "cn_csrs.inc"
#endif
#include "vme_zvt.inc"

  .section .text._start,"ax",@progbits
  .option norvc
  .globl matmul_kblock_tail
  .type matmul_kblock_tail, @function
matmul_kblock_tail:

#ifdef CN_VME_NATIVE
  /* ==================================================================================================
   * NATIVE ENTRY (CN_VME_NATIVE), c048_tm12 template. The sealed table has NO self transition, so the
   * leaf's MSETTN 11 -> 12 -> 11 sequence is ILLEGAL here: vl for the A/B loads is set by inter-block
   * `vsetivli` (CLEARED), and each MAC block restores BF16-TAIL and sets vl with ONE msettn while the
   * previous vl is zero. Declarations are `csrrwi x0, CSR, uimm` only; chain id 0.
   * ================================================================================================ */

  /* inter-block start: known vl, no mode claim (NONE stays NONE) */
  CN_VSET_E16_M2 0

  /* block 0: seed -- FP32-TAIL, START after the seed-mode mset and before VTZERO */
  CN_ASM_BEGIN 0
  li t4, VME_MTYPE_FP32_TAIL
  li t5, VME_VTYPE_FP32_TAIL
  MSETMTYPE t4, t5
  li t2, 16
  MSETTN t6, t2
  VME_DECL_START
  VTZERO 0
  CN_ASM_END 0

  addi t0, a0, 0            /* A: 5 k slices of 12 bf16 (24 B) */
  li t1, 1024
  add t1, a0, t1            /* B: 5 k rows of 11 bf16 (22 B) */

  /* block 1: first MAC -- inter-block vl for the loads, then one legal restore per MAC */
  CN_VSET_E16_M2 12
  vle16.v v8, (t0)
  CN_VSET_E16_M2 11
  vle16.v v16, (t1)
  CN_VSET_E16_M2 0
  CN_ASM_BEGIN 1
  li t4, VME_MTYPE_BF16_TAIL
  li t5, VME_VTYPE_BF16_TAIL
  MSETMTYPE t4, t5
  li t2, 11
  MSETTN t6, t2
  VME_DECL_FIRST 0
  VTFMM_ALT 0, 8, 16
  addi t0, t0, 24
  addi t1, t1, 22
  CN_ASM_END 1

  /* block 2: the three middle MACs, each immediately preceded by CONTINUE. The vl-setting
   * `vsetivli` sites are inter-block and therefore stay OUTSIDE the sealed range. */
  li t3, 3
1:
  CN_VSET_E16_M2 12
  vle16.v v8, (t0)
  CN_VSET_E16_M2 11
  vle16.v v16, (t1)
  CN_VSET_E16_M2 0
  CN_ASM_BEGIN 2
  li t4, VME_MTYPE_BF16_TAIL
  li t5, VME_VTYPE_BF16_TAIL
  MSETMTYPE t4, t5
  li t2, 11
  MSETTN t6, t2
  VME_DECL_CONTINUE 0
  VTFMM_ALT 0, 8, 16
  addi t0, t0, 24
  addi t1, t1, 22
  CN_ASM_END 2
  addi t3, t3, -1
  bne t3, x0, 1b

  /* block 3: the K-tail MAC is the FINAL accumulate */
  CN_VSET_E16_M2 12
  vle16.v v8, (t0)
  CN_VSET_E16_M2 11
  vle16.v v16, (t1)
  CN_VSET_E16_M2 0
  CN_ASM_BEGIN 3
  li t4, VME_MTYPE_BF16_TAIL
  li t5, VME_VTYPE_BF16_TAIL
  MSETMTYPE t4, t5
  li t2, 11
  MSETTN t6, t2
  VME_DECL_FINAL 0
  VTFMM_ALT 0, 8, 16
  CN_ASM_END 3

  /* controlled drain: 12 rows, 11 elements, RNE; the vsetivli sites stay outside every asm range */
  li t4, VME_MTYPE_FP32_TAIL
  li t5, VME_VTYPE_FP32_TAIL
  li t1, 2048
  add t1, a0, t1
  li t0, 0
  li t3, 12
2:
  CN_VSET_E16_M2 0
  CN_ASM_BEGIN 4
  MSETMTYPE t4, t5
  li t2, 16
  MSETTN t6, t2
  VTMV_V_T 4, RX_T0
  CN_ASM_END 4
  CN_VSET_E16_M2 11
  CN_ASM_BEGIN 5
  vfncvtbf16.f.f.w v24, v4
  vse16.v v24, (t1)
  CN_ASM_END 5
  addi t1, t1, 22
  addi t0, t0, 1
  addi t3, t3, -1
  bne t3, x0, 2b

  /* END is its own accepted declaration after the final output store; task_ret is a separate STOP. */
  VME_DECL_END
  VME_TASK_RET
#else
  /* seed: c048_tm12 FP32-TAIL mode, explicit zero seed */
  li t1, VME_MTYPE_FP32_TAIL
  li t2, VME_VTYPE_FP32_TAIL
  MSETMTYPE t1, t2
  li t1, 16
  MSETTN t6, t1
  VTZERO 0

  /* compute: BF16-TAIL (tm=12, tk=1), five ascending K steps */
  li t1, VME_MTYPE_BF16_TAIL
  li t2, VME_VTYPE_BF16_TAIL
  MSETMTYPE t1, t2
  addi t0, a0, 0            /* A: 5 k slices of 12 bf16 (24 B) */
  li t1, 1024
  add t1, a0, t1            /* B: 5 k rows of 11 bf16 (22 B) */
  li t3, 5
1:
  li t4, 11
  MSETTN t6, t4             /* vl=tn for the B load (11) */
  vle16.v v16, (t1)
  li t4, 12
  MSETTN t6, t4             /* vl=tm for the A load (12) */
  vle16.v v8, (t0)
  li t4, 11
  MSETTN t6, t4             /* vl=tn for the matrix step */
  VTFMM_ALT 0, 8, 16
  addi t0, t0, 24
  addi t1, t1, 22
  addi t3, t3, -1
  bne t3, x0, 1b

  /* controlled drain: 12 rows, fp32 -> RNE bf16, 11 elements (22 B) per row */
  li t4, VME_MTYPE_FP32_TAIL
  li t5, VME_VTYPE_FP32_TAIL
  li t1, 2048
  add t1, a0, t1
  li t0, 0                  /* TSS: tile 0, row r */
  li t3, 12
2:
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
  bne t3, x0, 2b

  ret
#endif
  .size matmul_kblock_tail, . - matmul_kblock_tail

/* The family link scripts keep ENTRY(_start); _start is a symbol alias at offset 0, not a second body. */
  .globl _start
  .set _start, matmul_kblock_tail
