/* T043-P diagnostic entries. Include cu_fuse.inc, cu_multi.inc, cu_pure_id.inc and
 * cu_fused3_integer.inc first. Nothing here names an instance, a tag, an owner or a delay.
 *   CU_PEAK entry, vn, blocks, direct, tm, tk
 *     entry   program name and ELF entry symbol
 *     vn      physical VME count; 1 emits no selector
 *     blocks  1 or 2 chains; chain c runs on logical slot c, bank 0
 *     direct  1: RNE drain straight into Y (cn_cu_setup_policy/v3)
 *             0: drain into C at 3072, then identity (vn 1) or integer ReLU stripes
 *     tm, tk  block geometry (16,2), (16,1) or (12,1); direct 0 accepts (16,2) only
 * Frame: A@0 [blocks*4tk, tm] K-major, B@1024 [blocks*4tk, 16], Y@2048 [blocks*tm, 16];
 * direct 0 also uses C@3072 [blocks*tm, 16], 32 B at 4096 (vn 1) and 32 B at 5120.
 * Action and event order: 0 A in, 1 B in, 2 phase (instances=blocks), 3..2+blocks chains,
 * 3+blocks Y out. Events 0, 1 and 2 have no predecessor; every chain follows 2; Y follows
 * every chain. Operation rows: seed c, mac blocks+c, drain 2*blocks+c.
 * Every chain: seed, all operands of its four MACs, four adjacent parents, its m rows. */

/* One matrix parent; on vn >= 2 the selector is the only instruction before it. VTFMM_ALT
 * encodes vs1 = 16|b, so every B group is named by its own register at v16 and above. */
.macro CU_PEAK_MAC vn, op, a, b
  .if \vn > 1
    CU_SELECT \op
  .endif
  VTFMM_ALT 0,\a,\b
.endm

/* One K pair into the LMUL2 groups (alo, alo+4) and (blo, blo+4); t0/t3 walk A, t1/a3 walk B. */
.macro CU_PEAK_TK2 alo, ahi, blo, bhi, step
  vle16.v \alo,(t0)
  vle16.v \ahi,(t3)
  vle16.v \blo,(t1)
  vle16.v \bhi,(a3)
  .if \step
    addi t0,t0,-64
    addi t3,t3,-64
    addi t1,t1,-64
    addi a3,a3,-64
  .endif
.endm

/* Every operand of the four MACs is resident before the first parent fires. The younger
 * K rows load first, so pair 0, consumed first, holds the newest data in the VRF. The
 * MAC mode follows the loads: a vsetivli owns the load VL, then mset* restores the mode. */
.macro CU_PEAK_CHAIN vn, blocks, blk, tm, tk
  li t0,((\blk*4+3)*\tk*2*\tm)
  add t0,a0,t0
  li t1,(1024+(\blk*4+3)*\tk*32)
  add t1,a0,t1
  CN_VSET_E16_M2 16
  .if \tk == 2
    addi t3,t0,32
    addi a3,t1,32
    CU_PEAK_TK2 v10,v14,v26,v30,1
    CU_PEAK_TK2 v8,v12,v24,v28,1
    CU_PEAK_TK2 v2,v6,v18,v22,1
    CU_PEAK_TK2 v0,v4,v16,v20,0
  .else
    /* Full TN on B, even when A carries only 12 rows. */
    .irp reg,v26,v24,v18
      vle16.v \reg,(t1)
      addi t1,t1,-32
    .endr
    vle16.v v16,(t1)
    .if \tm != 16
      CN_VSET_E16_M2 \tm
    .endif
    .irp reg,v10,v8,v2
      vle16.v \reg,(t0)
      addi t0,t0,(-2*\tm)
    .endr
    vle16.v v0,(t0)
  .endif
  MSETMTYPE a1,a2
  MSETTN x0,t2
  /* EEW16 checks bits [2] and [0] of both bases even in TK1. The second
   * LMUL2 group at base+4 is a TK2 operand, never a new parent base. */
  CU_PEAK_MAC \vn,\blocks+\blk,0,16
  CU_PEAK_MAC \vn,\blocks+\blk,2,18
  CU_PEAK_MAC \vn,\blocks+\blk,8,24
  CU_PEAK_MAC \vn,\blocks+\blk,10,26
.endm

/* Four disjoint LMUL4 destinations amortize the mode change. Even the
 * two-chain peer with its unrolled postpass must fit one 4 KiB text slot. */
.macro CU_PEAK_DRAIN vn, op, tm
  CN_VSET_E16_M2 0
  .irp base,0,4,8,12
    .if \base < \tm
      MSETMTYPE t4,t5
      MSETTN x0,t2
      .irp vd,4,8,12,16
        li t0,(\base+\vd/4-1)
        .if \vn > 1
          CU_SELECT \op
        .endif
        VTMV_V_T \vd,RX_T0
      .endr
      CN_VSET_E16_M2 16
      .irp src,v4,v8,v12,v16
        vfncvtbf16.f.f.w v24,\src
        vse16.v v24,(t1)
        addi t1,t1,32
      .endr
    .endif
  .endr
.endm

.macro CU_PEAK entry, vn, blocks, direct, tm, tk
  .if \blocks > \vn
    .error "CU_PEAK: every chain needs its own physical instance"
  .endif
  .if (\direct == 0) && ((\tm != 16) || (\tk != 2))
    .error "CU_PEAK: the legacy libraries expose only the full TK2 reference modes"
  .endif
  .section .text._start,"ax",@progbits
  .option norvc
  .globl \entry
  .globl _start
_start:
\entry:
  /* The phase is requested before the inputs move: instance numbers follow launch order. */
  CU_SUBMIT 2
  CN_WAIT 2
  CU_SUBMIT 0
  CU_SUBMIT 1
  CN_WAIT 0
  CN_WAIT 1
  CU_SUBMIT 3
  .if \blocks == 2
    CU_SUBMIT 4
  .endif

  /* Resident mode words: accumulator (t4, t5), MAC (a1, a2), TN (t2). */
  .if \tm == 16
    li t4,VME_MTYPE_FP32_MAC
    li t5,VME_VTYPE_FP32_MAC
  .else
    li t4,VME_MTYPE_FP32_TAIL
    li t5,VME_VTYPE_FP32_TAIL
  .endif
  li t2,16
  .if \tk == 2
    li a1,VME_MTYPE_BF16_TK2
    li a2,VME_VTYPE_BF16_TK2
  .else
    .if \tm == 16
      li a1,VME_MTYPE_BF16_TK1
      li a2,VME_VTYPE_BF16_TK1
    .else
      li a1,VME_MTYPE_BF16_TAIL
      li a2,VME_VTYPE_BF16_TAIL
    .endif
  .endif
  CN_VSET_E16_M2 0
  MSETMTYPE t4,t5
  MSETTN x0,t2
  .if \vn > 1
    CU_SELECT 0
  .endif
  VTZERO 0
  .if \blocks == 2
    .if \vn > 1
      CU_SELECT 1
    .endif
    VTZERO 0
  .endif

  CU_PEAK_CHAIN \vn,\blocks,0,\tm,\tk
  .if \blocks == 2
    CU_PEAK_CHAIN \vn,\blocks,1,\tm,\tk
  .endif
  CN_SIGNAL_PHASE 0

  .if \direct
    li t1,2048
  .else
    li t1,3072
  .endif
  add t1,a0,t1
  CU_PEAK_DRAIN \vn,2*\blocks,\tm
  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,0
  .if \blocks == 2
    /* The cursor already stands on the second block; each block is 32*tm bytes. */
    CU_PEAK_DRAIN \vn,2*\blocks+1,\tm
    csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,1
  .endif
  CN_WAIT 3
  .if \blocks == 2
    CN_WAIT 4
  .endif

  .if \direct == 0
    .if \vn == 1
      CU_IDENTITY_STRIPES c=3072, wide=4096, zero=5120, y=2048, stripes=32
    .else
      li a3,5120
      add a3,a0,a3
      CN_ZERO_SCRATCH_32 a3
      vsetivli zero,8,e32,m2,ta,ma
      vle32.v v30,(a3)
      /* The cursor is just past the last C row: restart at the first C and the first Y. */
      addi t0,t1,(-32 * 16 * \blocks)
      addi t1,t1,(-32 * 16 * \blocks - 1024)
      vsetivli zero,8,e16,m1,ta,ma
      .rept (32 * \blocks)
        F3_INTEGER_STRIPE t0,t1
        addi t0,t0,16
        addi t1,t1,16
      .endr
    .endif
  .endif
  CU_FINISH 3+\blocks
.endm
