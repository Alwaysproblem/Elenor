/* Full 16x16x32: next K-pair layout follows the native BF16 matmul ABI.
 * Only Y leaves the Frame; C and FP32 widen/zero scratch are never bound to L2. */
#include "cn_csrs.inc"
#include "cu_csrs.inc"
#include "vme_zvt.inc"
#include "c049_rvv.inc"
.section .text._start,"ax",@progbits
.option norvc
.globl cu_fuse_matmul_relu
.globl _start
_start:
cu_fuse_matmul_relu:
  csrrwi x0, CN_CSR_NEXUS_CU_ACTION_SUBMIT, 0 /* A */
  csrrwi x0, CN_CSR_NEXUS_CU_ACTION_SUBMIT, 1 /* B */
  CN_WAIT 0
  CN_WAIT 1
  csrrwi x0, CN_CSR_NEXUS_CU_ACTION_SUBMIT, 2 /* one instance */
  CN_WAIT 2
  csrrwi x0, CN_CSR_NEXUS_CU_ACTION_SUBMIT, 3 /* open chain */
  CN_VSET_E16_M2 0
  li t4, VME_MTYPE_FP32_MAC
  li t5, VME_VTYPE_FP32_MAC
  MSETMTYPE t4,t5
  li t2,16
  MSETTN x0,t2
  VTZERO 0
  li t4,VME_MTYPE_BF16_TK2
  li t5,VME_VTYPE_BF16_TK2
  MSETMTYPE t4,t5
  MSETTN x0,t2
  mv t0,a0
  addi t1,a0,1024
  li t3,16
.Lmac:
  vle16.v v8,(t0)
  addi t2,t0,32
  vle16.v v12,(t2)
  vle16.v v16,(t1)
  addi t2,t1,32
  vle16.v v20,(t2)
  VTFMM_ALT 0,8,16
  addi t0,t0,64
  addi t1,t1,64
  addi t3,t3,-1
  bne t3,x0,.Lmac
  CN_SIGNAL_PHASE 0
  li t1,3072 /* scratch C */
  add t1,a0,t1
  li t0,0
  li t3,16
.Ldrain:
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
  bne t3,x0,.Ldrain
  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,0
  CN_WAIT 3
  li t0,3072
  add t0,a0,t0
  li t1,4096 /* scratch W: raw BF16 bit expansion -> FP32 */
  add t1,a0,t1
  li t3,256
.Lwiden:
  lhu t4,0(t0)
  slli t4,t4,16
  sw t4,0(t1)
  addi t0,t0,2
  addi t1,t1,4
  addi t3,t3,-1
  bne t3,x0,.Lwiden
  li t0,5120
  add t0,a0,t0
  CN_ZERO_SCRATCH_32 t0
  vsetivli zero,8,e32,m2,ta,ma
  vle32.v v8,(t0)
  li t0,4096
  add t0,a0,t0
  li t1,2048 /* Y */
  add t1,a0,t1
  li t3,32
.Lrelu:
  vsetivli zero,8,e32,m2,ta,ma
  vle32.v v4,(t0)
  vfmax.vv v4,v4,v8
  vsetivli zero,8,e16,m1,ta,ma
  vfncvtbf16.f.f.w v24,v4
  vse16.v v24,(t1)
  addi t0,t0,32
  addi t1,t1,16
  addi t3,t3,-1
  bne t3,x0,.Lrelu
  csrrwi x0,CN_CSR_NEXUS_CU_ACTION_SUBMIT,4
  CN_WAIT 4
  CN_SIGNAL_PHASE 1
  CN_TASK_RET
