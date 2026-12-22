/* Shared self-contained assembly macros for cn_cu_setup_policy/v4 N=4 formal examples (V4-18+).
 * Deliberately includes ONLY cn_csrs.inc, cu_csrs.inc, vme_zvt.inc, and c049_rvv.inc (no
 * transitive .inc dependency on cu_fuse.inc, and never inherits the 2-input CU_BEGIN macro). */
#include "cn_csrs.inc"
#include "cu_csrs.inc"
#include "vme_zvt.inc"
#include "c049_rvv.inc"

.macro CU_V4_SUBMIT action
  csrrwi x0,CN_CSR_NEXUS_CU_ACTION_SUBMIT,\action
.endm

.macro CU_V4_SELECT row
  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_SELECT,\row
.endm

.macro CU_V4_CHAIN_END chain
  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,\chain
.endm

.macro CU_V4_ENTRY name
  .section .text._start,"ax",@progbits
  .option norvc
  .globl \name
  .globl _start
_start:
\name:
.endm

/* Submit one static MOVE action and wait on its matching event (respects 1-MOVE credit/dir). */
.macro CU_V4_MOVE_SYNC action
  CU_V4_SUBMIT \action
  CN_WAIT \action
.endm

/* Compute a0 + off into reg for arbitrary nonnegative Frame offsets. */
.macro CU_V4_ADD_A0 reg, off
  .if (\off) == 0
    mv \reg,a0
  .elseif (\off) < 2048
    addi \reg,a0,\off
  .else
    li \reg,\off
    add \reg,a0,\reg
  .endif
.endm

.macro CU_V4_ACC_MODE
  CN_VSET_E16_M2 0
  li t4,VME_MTYPE_FP32_MAC
  li t5,VME_VTYPE_FP32_MAC
  MSETMTYPE t4,t5
  li t2,16
  MSETTN x0,t2
.endm

.macro CU_V4_TK2_MODE tn
  li t4,VME_MTYPE_BF16_TK2
  li t5,VME_VTYPE_BF16_TK2
  MSETMTYPE t4,t5
  li t2,\tn
  MSETTN x0,t2
.endm

/* Load one TK2 pair (two 16-element BF16 rows = 64 B) into LMUL=2 groups lo and hi. */
.macro CU_V4_LOAD_TK2 ptr, lo, hi
  vle16.v \lo,(\ptr)
  addi t2,\ptr,32
  vle16.v \hi,(t2)
  addi \ptr,\ptr,64
.endm

/* Request one 2-VME phase, wait for grant, open both chains, seed both banks, enter TK2 full-width. */
.macro CU_V4_OPEN_DUAL_CHAINS phase_act, c0_act, c1_act, seed0_row, seed1_row
  CU_V4_SUBMIT \phase_act
  CN_WAIT \phase_act
  CU_V4_SUBMIT \c0_act
  CU_V4_SUBMIT \c1_act
  CU_V4_ACC_MODE
  CU_V4_SELECT \seed0_row
  VTZERO 0
  CU_V4_SELECT \seed1_row
  VTZERO 0
  CU_V4_TK2_MODE 16
.endm

/* Direct 16-row FP32->BF16 RNE narrow drain to dst_off (no identity arithmetic), then CHAIN_END. */
.macro CU_V4_DRAIN_CHAIN chain, drain_row, dst_off
  CU_V4_ADD_A0 t1,\dst_off
  li t0,0
  li t3,16
.Lv4drain\@:
  CU_V4_ACC_MODE
  CU_V4_SELECT \drain_row
  VTMV_V_T 4,RX_T0
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v24,v4
  vse16.v v24,(t1)
  addi t1,t1,32
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Lv4drain\@
  CU_V4_CHAIN_END \chain
.endm

/* Outbound MOVE + WAIT + OUTPUT_READY + TASK_RET. */
.macro CU_V4_FINISH out_act
  CU_V4_SUBMIT \out_act
  CN_WAIT \out_act
  CN_SIGNAL_PHASE 1
  CN_TASK_RET
.endm
