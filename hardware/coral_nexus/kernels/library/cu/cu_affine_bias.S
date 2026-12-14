/* Unregistered zero-matrix N=1 affine program: two adjacent BF16 subranges,
 * eight elements per incarnation. Y = narrow_rne(2.0f * widen(X) + 2.0f).
 * a0 is the granted Frame. t6 selects the next 16-byte subrange at run time. */
#include "cu_csrs.inc"
#include "cn_csrs.inc"
#include "c049_rvv.inc"
.section .text._start,"ax",@progbits
.option norvc
.globl cu_affine_bias
.globl _start
_start:
cu_affine_bias:
  li s0,2048 /* scratch W, then a single shared FP32 constant vector */
  add s0,a0,s0
  /* Do not initialize even private scratch before the first checked load.
   * Both subranges still source their offsets from the running GPR. */
  .set block,0
  li t6,0
  .rept 2
  li t4,16
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_L2_OFFSET,t6
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_FRAME_OFFSET,t6
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_LENGTH,t4
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_TOKEN,x0
  csrrwi x0,CN_CSR_NEXUS_CU_ACTION_SUBMIT,0
  CN_WAIT 0
  .if block == 0
  li t0,0x40000000
  .set j,0
  .rept 8
  sw t0,(32+j*4)(s0)
  .set j,j+1
  .endr
  vsetivli x0,8,e32,m2,ta,ma
  addi t2,s0,32
  vle32.v v8,(t2)
  .endif
  add t2,a0,t6
  .set j,0
  .rept 8
  lhu t5,(j*2)(t2)
  slli t5,t5,16
  sw t5,(j*4)(s0)
  .set j,j+1
  .endr
  vsetivli x0,8,e32,m2,ta,ma
  vle32.v v4,(s0)
  vfmul.vv v4,v4,v8
  vfadd.vv v4,v4,v8
  vsetivli x0,8,e16,m1,ta,ma
  vfncvtbf16.f.f.w v24,v4
  addi t2,t6,1024
  add t5,a0,t2
  vse16.v v24,(t5)
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_L2_OFFSET,t6
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_FRAME_OFFSET,t2
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_LENGTH,t4
  li t5,1
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_TOKEN,t5
  csrrwi x0,CN_CSR_NEXUS_CU_ACTION_SUBMIT,1
  CN_WAIT 1
  addi t6,t6,16
  .set block,block+1
  .endr
  CN_SIGNAL_PHASE 0
  CN_SIGNAL_PHASE 1
  CN_TASK_RET
