/* One-shot operation rows are sealed by the linker/Loader, not physical IDs.
 * Include cu_fuse.inc first for the common move, WAIT, RVV and Zvt macros. */
.macro CU_SELECT row
  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_SELECT,\row
.endm

.macro CU_ACC_MODE
  CN_VSET_E16_M2 0
  li t4,VME_MTYPE_FP32_MAC
  li t5,VME_VTYPE_FP32_MAC
  MSETMTYPE t4,t5
  li t2,16
  MSETTN x0,t2
.endm

.macro CU_TK2_MODE tn
  li t4,VME_MTYPE_BF16_TK2
  li t5,VME_VTYPE_BF16_TK2
  MSETMTYPE t4,t5
  li t2,\tn
  MSETTN x0,t2
.endm

/* All chains in the group open before either one first touches mt0. */
.macro CU_OPEN entry, second_chain
  CU_BEGIN \entry
  CU_SUBMIT 2
  CN_WAIT 2
  CU_SUBMIT 3
  .ifnb \second_chain
    CU_SUBMIT \second_chain
  .endif
  CU_ACC_MODE
  CU_SELECT 0
  VTZERO 0
  .ifnb \second_chain
    CU_SELECT 1
    VTZERO 0
  .endif
  CU_TK2_MODE 16
.endm

/* The two K slices occupy LMUL2 groups at base and base+4. */
.macro CU_LOAD_TK2 ptr, lo, hi
  vle16.v \lo,(\ptr)
  addi t2,\ptr,32
  vle16.v \hi,(t2)
  addi \ptr,\ptr,64
.endm

.macro CU_CLOSE chain, row, c
  li t1,\c
  add t1,a0,t1
  li t0,0
  li t3,16
.Ldrain\@:
  CU_ACC_MODE
  CU_SELECT \row
  VTMV_V_T 4,RX_T0
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v24,v4
  vse16.v v24,(t1)
  addi t1,t1,32
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Ldrain\@
  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,\chain
.endm

/* After all chain WAITs, stream contiguous C through a single FP32 stripe.
 * BF16 widening is a bit shift; ReLU and RNE narrowing run on the RVV. */
.macro CU_RELU_STRIPES c, wide, zero, y, stripes
  li t0,\zero
  add t0,a0,t0
  CN_ZERO_SCRATCH_32 t0
  vsetivli zero,8,e32,m2,ta,ma
  vle32.v v8,(t0)
  li t0,\c
  add t0,a0,t0
  li t1,\y
  add t1,a0,t1
  li t2,\wide
  add t2,a0,t2
  li t3,\stripes
.Lrelu\@:
  .irp lane,0,1,2,3,4,5,6,7
    lhu t4,2*\lane(t0)
    slli t4,t4,16
    sw t4,4*\lane(t2)
  .endr
  vsetivli zero,8,e32,m2,ta,ma
  vle32.v v4,(t2)
  vfmax.vv v4,v4,v8
  vsetivli zero,8,e16,m1,ta,ma
  vfncvtbf16.f.f.w v24,v4
  vse16.v v24,(t1)
  addi t0,t0,16
  addi t1,t1,16
  addi t3,t3,-1
  bne t3,x0,.Lrelu\@
.endm
