/* Shared c048_tm12 12x11x5 BF16 direct-drain entry (VRF operands, no scratch).
 * Source .S files must directly include cu_fuse.inc (and cu_multi.inc when use_select=1). */
.macro CU_SHORT_TAIL entry, use_select=0
  CU_BEGIN \entry
  CU_SUBMIT 2
  CN_WAIT 2
  CU_SUBMIT 3
  CN_VSET_E16_M2 0
  li t4,VME_MTYPE_FP32_TAIL
  li t5,VME_VTYPE_FP32_TAIL
  MSETMTYPE t4,t5
  li t2,16
  MSETTN x0,t2
  .if \use_select
    CU_SELECT 0
  .endif
  VTZERO 0

  mv t0,a0
  li t1,1024
  add t1,a0,t1
  li t3,5
.Lmac\@:
  CN_VSET_E16_M2 12
  vle16.v v8,(t0)
  CN_VSET_E16_M2 11
  vle16.v v16,(t1)
  CN_VSET_E16_M2 0
  li t4,VME_MTYPE_BF16_TAIL
  li t5,VME_VTYPE_BF16_TAIL
  MSETMTYPE t4,t5
  li t2,11
  MSETTN x0,t2
  .if \use_select
    CU_SELECT 1
  .endif
  VTFMM_ALT 0,8,16
  addi t0,t0,24
  addi t1,t1,22
  addi t3,t3,-1
  bne t3,x0,.Lmac\@
  CN_SIGNAL_PHASE 0

  li t1,2048
  add t1,a0,t1
  li t0,0
  li t3,12
.Ldrain\@:
  CN_VSET_E16_M2 0
  li t4,VME_MTYPE_FP32_TAIL
  li t5,VME_VTYPE_FP32_TAIL
  MSETMTYPE t4,t5
  li t2,16
  MSETTN x0,t2
  .if \use_select
    CU_SELECT 2
  .endif
  VTMV_V_T 4,RX_T0
  CN_VSET_E16_M2 11
  vfncvtbf16.f.f.w v24,v4
  vse16.v v24,(t1)
  addi t1,t1,22
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Ldrain\@
  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,0
  CN_WAIT 3
  CU_FINISH 4
.endm
