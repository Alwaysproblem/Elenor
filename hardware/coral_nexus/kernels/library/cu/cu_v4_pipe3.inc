/* Self-contained shared assembly macros for V4-22 3-block full-pool pipeline kernels.
 * Deliberately includes ONLY cn_csrs.inc, cu_csrs.inc, vme_zvt.inc, and c049_rvv.inc
 * (ZERO transitive #include of cu_n4_common.inc or cu_fuse.inc per cu_kernel_build.py:577). */
#include "cn_csrs.inc"
#include "cu_csrs.inc"
#include "vme_zvt.inc"
#include "c049_rvv.inc"

.macro CU_P3_SUBMIT action
  csrrwi x0,CN_CSR_NEXUS_CU_ACTION_SUBMIT,\action
.endm

.macro CU_P3_SELECT row
  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_SELECT,\row
.endm

.macro CU_P3_CHAIN_END chain
  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,\chain
.endm

.macro CU_P3_ENTRY name
  .section .text._start,"ax",@progbits
  .option norvc
  .globl \name
  .globl _start
_start:
\name:
.endm

.macro CU_P3_ADD_A0 reg, off
  .if (\off) == 0
    mv \reg,a0
  .elseif (\off) < 2048
    addi \reg,a0,\off
  .else
    li \reg,\off
    add \reg,a0,\reg
  .endif
.endm

.macro CU_P3_ACC_MODE
  CN_VSET_E16_M2 0
  li t4,VME_MTYPE_FP32_MAC
  li t5,VME_VTYPE_FP32_MAC
  MSETMTYPE t4,t5
  li t2,16
  MSETTN x0,t2
.endm

.macro CU_P3_TK2_MODE tn
  li t4,VME_MTYPE_BF16_TK2
  li t5,VME_VTYPE_BF16_TK2
  MSETMTYPE t4,t5
  li t2,\tn
  MSETTN x0,t2
.endm

/* Stage 4 parameters and submit one dynamic_range MOVE action.
 * Caller pairs each invocation with its own static CN_WAIT PC (CU_EVENT_ITERATION). */
.macro CU_P3_DYN_MOVE_SUBMIT action, l2_off, frame_off, len_reg, tok_reg
  li t1,\l2_off
  li t6,\frame_off
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_L2_OFFSET,t1
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_FRAME_OFFSET,t6
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_LENGTH,\len_reg
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_TOKEN,\tok_reg
  CU_P3_SUBMIT \action
.endm
