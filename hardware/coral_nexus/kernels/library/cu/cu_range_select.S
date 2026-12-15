/* S[2:4] is a little-endian u16 byte-pair, not a BF16 number.
 * Keep the full index so an invalid choice exceeds both MOVE envelopes. */
#include "cu_csrs.inc"
#include "cn_csrs.inc"
#include "c049_rvv.inc"
.section .text._start,"ax",@progbits
.option norvc
.globl cu_range_select
.globl _start
_start:
cu_range_select:
  csrrwi x0,CN_CSR_NEXUS_CU_ACTION_SUBMIT,0
  CN_WAIT 0
  lhu t0,2(a0)
  slli t1,t0,5
  addi t2,t1,1024
  li t3,32
  li t4,1
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_L2_OFFSET,t1
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_FRAME_OFFSET,t2
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_LENGTH,t3
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_TOKEN,t4
  csrrwi x0,CN_CSR_NEXUS_CU_ACTION_SUBMIT,1
  CN_WAIT 1
  vsetivli x0,16,e16,m2,ta,ma
  add t5,a0,t2
  vle16.v v8,(t5)
  CN_SIGNAL_PHASE 0
  addi t6,a0,1024
  addi t6,t6,1024
  vse16.v v8,(t6)
  csrrwi x0,CN_CSR_NEXUS_CU_ACTION_SUBMIT,2
  CN_WAIT 2
  CN_SIGNAL_PHASE 1
  CN_TASK_RET
