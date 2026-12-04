/* Native compute after the family's own Frame staging. a0 is the Frame base.
 * Include cn_csrs.inc before vme_zvt.inc so CPP resolves the carriers in
 * their assembler macro definitions. vset* executes between sealed ranges. */

.macro CN_TENSOR_MODE mt, vt, vl
  li t4, \mt
  li t5, \vt
  MSETMTYPE t4, t5
  li t2, \vl
  MSETTN t6, t2
.endm

.macro CN_TENSOR_SEED mt, vt
  CN_VSET_E16_M2 0
  CN_ASM_BEGIN 0
  CN_TENSOR_MODE \mt, \vt, 16
  VME_DECL_START
  VTZERO 0
  CN_ASM_END 0
.endm

.macro CN_TENSOR_INPUTS a_off, b_off
  li t0, \a_off
  add t0, a0, t0
  li t1, \b_off
  add t1, a0, t1
.endm

.macro CN_TENSOR_PAIR decl
  vle16.v v8, (t0)
  addi t2, t0, 32
  vle16.v v12, (t2)
  vle16.v v16, (t1)
  addi t2, t1, 32
  vle16.v v20, (t2)
  \decl 0
  VTFMM_ALT 0, 8, 16
  addi t0, t0, 64
  addi t1, t1, 64
.endm

.macro CN_TENSOR_DRAIN mt, vt, m, n
  li t1, 2048
  add t1, a0, t1
  li t0, 0
  li t3, \m
.Ldrain\@:
  CN_VSET_E16_M2 0
  CN_ASM_BEGIN 4
  CN_TENSOR_MODE \mt, \vt, 16
  VTMV_V_T 4, RX_T0
  CN_ASM_END 4
  CN_VSET_E16_M2 \n
  CN_ASM_BEGIN 5
  vfncvtbf16.f.f.w v24, v4
  vse16.v v24, (t1)
  CN_ASM_END 5
  addi t1, t1, (2 * \n)
  addi t0, t0, 1
  addi t3, t3, -1
  bnez t3, .Ldrain\@
  VME_DECL_END
  VME_TASK_RET
.endm

/* M=N=16; every pair is consumed in ascending K order. For odd K, leave
 * the last element for a real TK1 FINAL, never read a fictitious K+1. */
.macro CN_TENSOR_FULL a_off, b_off, k
  CN_TENSOR_SEED VME_MTYPE_FP32_MAC, VME_VTYPE_FP32_MAC
  CN_TENSOR_INPUTS \a_off, \b_off
  CN_VSET_E16_M2 0
  CN_ASM_BEGIN 1
  CN_TENSOR_MODE VME_MTYPE_BF16_TK2, VME_VTYPE_BF16_TK2, 16
  CN_TENSOR_PAIR VME_DECL_FIRST
  CN_ASM_END 1
  li t3, ((\k + 1) / 2 - 2)
  CN_ASM_BEGIN 2
.Lpair\@:
  CN_TENSOR_PAIR VME_DECL_CONTINUE
  addi t3, t3, -1
  bnez t3, .Lpair\@
  CN_ASM_END 2
  CN_ASM_BEGIN 3
  .if (\k % 2)
    CN_TENSOR_MODE VME_MTYPE_BF16_TK1, VME_VTYPE_BF16_TK1, 16
    vle16.v v8, (t0)
    vle16.v v16, (t1)
    VME_DECL_FINAL 0
    VTFMM_ALT 0, 8, 16
  .else
    CN_TENSOR_PAIR VME_DECL_FINAL
  .endif
  CN_ASM_END 3
  CN_TENSOR_DRAIN VME_MTYPE_FP32_MAC, VME_VTYPE_FP32_MAC, 16, 16
.endm

/* Tail has its own sealed tm=12 TK1 table. Load M and N independently;
 * clear VL before msettn so restore does not need a mode self-transition. */
.macro CN_TENSOR_SINGLE block, decl, n
  CN_VSET_E16_M2 12
  vle16.v v8, (t0)
  CN_VSET_E16_M2 \n
  vle16.v v16, (t1)
  CN_VSET_E16_M2 0
  CN_ASM_BEGIN \block
  CN_TENSOR_MODE VME_MTYPE_BF16_TAIL, VME_VTYPE_BF16_TAIL, \n
  \decl 0
  VTFMM_ALT 0, 8, 16
  CN_ASM_END \block
  addi t0, t0, 24
  addi t1, t1, (2 * \n)
.endm

.macro CN_TENSOR_TAIL a_off, b_off, n, k
  CN_TENSOR_SEED VME_MTYPE_FP32_TAIL, VME_VTYPE_FP32_TAIL
  CN_TENSOR_INPUTS \a_off, \b_off
  CN_TENSOR_SINGLE 1, VME_DECL_FIRST, \n
  li t3, (\k - 2)
.Lsingle\@:
  CN_TENSOR_SINGLE 2, VME_DECL_CONTINUE, \n
  addi t3, t3, -1
  bnez t3, .Lsingle\@
  CN_TENSOR_SINGLE 3, VME_DECL_FINAL, \n
  CN_TENSOR_DRAIN VME_MTYPE_FP32_TAIL, VME_VTYPE_FP32_TAIL, 12, \n
.endm
