/* Variant B: two dense 16x16x256 blocks share A and run on the same AM bank.
 * B0 and B1 each occupy 8192 bytes in the original 16384-byte B allocation. */
.macro CU_DENSE_DRAIN_C c_off
  li t1,\c_off
  add t1,a0,t1
  li t0,0
  li t3,16
.Ldrain_c\@:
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
  bne t3,x0,.Ldrain_c\@
  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,0
  CN_WAIT 3
.endm

.macro CU_DENSE_N1 entry, buffered
  CU_BEGIN \entry
  CU_SEED
  mv t0,a0
  li t1,8192
  add t1,a0,t1
  CU_MAC_LOOP 16

  /* Swap the B1 submit and its independent pointer offset (one word each).
   * Both sites are outside loops. The early site follows K=32 of C0;
   * the serial site follows all C0 stores, CHAIN_END and WAIT. */
  .if \buffered
    CU_SUBMIT 4
  .else
    li t6,16384
  .endif
  CU_MAC_LOOP 112
  CU_DENSE_DRAIN_C 25600
  .if \buffered
    li t6,16384
  .else
    CU_SUBMIT 4
  .endif
  CN_WAIT 4

  CU_SEED
  mv t0,a0
  add t1,a0,t6
  CU_MAC_LOOP 128
  CN_SIGNAL_PHASE 0
  CU_DENSE_DRAIN_C 26112

  CU_IDENTITY_STRIPES c=25600, wide=26624, zero=27648, y=24576, stripes=64
  CU_FINISH 5
.endm
