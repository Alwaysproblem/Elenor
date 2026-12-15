/* X and Y each contain two 32-byte BF16 rows. The PC windows authorize
 * accesses in program order; they do not stand in for LSU responses. */
#include "cu_csrs.inc"
#include "cn_csrs.inc"
#include "c049_rvv.inc"
.section .text._start,"ax",@progbits
.option norvc
.globl cu_recycle_input
.globl _start
_start:
cu_recycle_input:
  csrrwi x0,CN_CSR_NEXUS_CU_ACTION_SUBMIT,0
  CN_WAIT 0
  vsetivli x0,16,e16,m2,ta,ma
  addi t0,a0,32
  vle16.v v8,(t0)
  vle16.v v10,(a0)

  /* PC [24,32): v8 is independent of the last X0 load. Keep old X0 in v10. */
  vse16.v v8,(a0)
  vle16.v v12,(a0)

  addi t1,a0,1024
  addi t2,a0,1056
  vse16.v v12,(t1)
  vse16.v v10,(t2)
  csrrwi x0,CN_CSR_NEXUS_CU_ACTION_SUBMIT,1
  CN_WAIT 1
  CN_SIGNAL_PHASE 0
  CN_SIGNAL_PHASE 1
  CN_TASK_RET
