/* K-major 16x16x32 BF16 matmul, followed by RVV ReLU. a0 is the granted Frame.
 * All entries use action/event 0/1 for the first A/B and 2/3 for a single-bank lease.
 * Offsets are relative to a0; no C, widening or zero scratch is bound to L2. */
#include "cn_csrs.inc"
#include "cu_csrs.inc"
#include "vme_zvt.inc"
#include "c049_rvv.inc"

.macro CU_SUBMIT action
  csrrwi x0,CN_CSR_NEXUS_CU_ACTION_SUBMIT,\action
.endm

.macro CU_BEGIN entry
  .section .text._start,"ax",@progbits
  .option norvc
  .globl \entry
  .globl _start
_start:
\entry:
  CU_SUBMIT 0
  CU_SUBMIT 1
  CN_WAIT 0
  CN_WAIT 1
.endm

.macro CU_SEED
  CU_SUBMIT 2
  CN_WAIT 2
  CU_SUBMIT 3
  CN_VSET_E16_M2 0
  li t4,VME_MTYPE_FP32_MAC
  li t5,VME_VTYPE_FP32_MAC
  MSETMTYPE t4,t5
  li t2,16
  MSETTN x0,t2
  VTZERO 0
  li t4,VME_MTYPE_BF16_TK2
  li t5,VME_VTYPE_BF16_TK2
  MSETMTYPE t4,t5
  MSETTN x0,t2
.endm

/* Optional moves are adjacent to their older vector read, without a fence or delay. */
.macro CU_MAC_PAIR prefetch_a, prefetch_b, refill_a
  vle16.v v8,(t0)
  .ifnb \prefetch_a
    CU_SUBMIT \prefetch_a
  .endif
  addi t2,t0,32
  vle16.v v12,(t2)
  .ifnb \refill_a
    CU_SUBMIT \refill_a
  .endif
  vle16.v v16,(t1)
  .ifnb \prefetch_b
    CU_SUBMIT \prefetch_b
  .endif
  addi t2,t1,32
  vle16.v v20,(t2)
  VTFMM_ALT 0,8,16
  addi t0,t0,64
  addi t1,t1,64
.endm

.macro CU_MAC_LOOP pairs
  li t3,\pairs
.Lmac\@:
  CU_MAC_PAIR
  addi t3,t3,-1
  bne t3,x0,.Lmac\@
.endm

.macro CU_DRAIN_RELU c, wide, zero, y
  li t1,\c
  add t1,a0,t1
  li t0,0
  li t3,16
.Ldrain\@:
  CN_VSET_E16_M2 0
  li t4,VME_MTYPE_FP32_MAC
  li t5,VME_VTYPE_FP32_MAC
  MSETMTYPE t4,t5
  li t2,16
  MSETTN x0,t2
  VTMV_V_T 4,RX_T0
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v24,v4
  vse16.v v24,(t1)
  addi t1,t1,32
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Ldrain\@
  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,0
  CN_WAIT 3

  /* Widen the entire C before writing Y, including when they share an address. */
  li t0,\c
  add t0,a0,t0
  li t1,\wide
  add t1,a0,t1
  li t3,256
.Lwiden\@:
  lhu t4,0(t0)
  slli t4,t4,16
  sw t4,0(t1)
  addi t0,t0,2
  addi t1,t1,4
  addi t3,t3,-1
  bne t3,x0,.Lwiden\@
  li t0,\zero
  add t0,a0,t0
  CN_ZERO_SCRATCH_32 t0
  vsetivli zero,8,e32,m2,ta,ma
  vle32.v v8,(t0)
  li t0,\wide
  add t0,a0,t0
  li t1,\y
  add t1,a0,t1
  li t3,32
.Lrelu\@:
  vsetivli zero,8,e32,m2,ta,ma
  vle32.v v4,(t0)
  vfmax.vv v4,v4,v8
  vsetivli zero,8,e16,m1,ta,ma
  vfncvtbf16.f.f.w v24,v4
  vse16.v v24,(t1)
  addi t0,t0,32
  addi t1,t1,16
  addi t3,t3,-1
  bne t3,x0,.Lrelu\@
.endm

.macro CU_FINISH action
  CU_SUBMIT \action
  CN_WAIT \action
  CN_SIGNAL_PHASE 1
  CN_TASK_RET
.endm

.macro CU_SINGLE_BLOCK entry, c, wide, zero
  CU_BEGIN \entry
  CU_SEED
  mv t0,a0
  addi t1,a0,1024
  CU_MAC_LOOP 16
  CN_SIGNAL_PHASE 0
  CU_DRAIN_RELU \c,\wide,\zero,2048
  CU_FINISH 4
.endm
