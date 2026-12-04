/* vme_zvt.inc: assembler macros for the Zvt (VME) matrix instructions and the sealed mode-table
 * constants used by every C048 BF16 kernel family (W5-03).
 *
 * The pinned assembler has no Zvt mnemonics, so each macro emits the exact 32-bit encoding the
 * pinned toolchain and the hardware agree on. Every constant below is copied from a sealed or
 * upstream source, never invented here:
 *
 *  - msetmtype/msettn: upstream CoralNPU LLVM patch `llvm-project-0001-add-zvt-support.patch`
 *    (RISCVInstrInfoZvt.td: funct7 0b1000010 / 0b1000100, funct3 = OPCFG 0b111, opcode OP-V 0x57)
 *    and RTL `RvvFrontEnd.sv` (msetmtype writes mtype=rs1[23:0], vtype=rs2; msettn writes vl=rs1).
 *    The same encodings run in the C046 KAT testbench (`rtl/vme/unit/tb_bf16_exec.sv`).
 *  - vtzero / vtmv.v.t / vtmv.t.v: OPMVX funct3 0b110, funct6 0b010000 (rs2 0b11110 = vtzero,
 *    rs2 0b11111 = vtmv.v.t) / 0b010111 (vtmv.t.v). Tile select in rs1[30:27], row index in
 *    rs1[3:0] (TSS: rvv_backend_dispatch.sv). Same encodings executed by pinned Spike in the
 *    C047 selftest (`verification/oracle/selftest/vme_rvv_bf16_selftest.S`).
 *  - vtfmm.alt.tvv: OP-VE major opcode 0x77 with funct6 0b111100, vm=1, funct3 0b001 (FP),
 *    destination tile in bits [11:8] and the alternate-format (BF16) bit at [7]
 *    (`RvvDecode.scala` "b1110111" OP-VE branch; LLVM td ZvtMatmul; C047 selftest 0xf28810f7).
 *    The operand register groups follow the VTXMMXTVV EEW16 rule
 *    (`rvv_backend_decode_unit_ari_de2.sv`): A = vs2+{0,1,4,5}, B = vs1+{0,1,4,5}.
 *  - mode constants mtype/vtype pairs are the sealed tables `protocol/w3_vme_mode_tables_v1.json`
 *    (reference: 16417/210, 16418/457, 16450/457) and the C048 tail template tm=12
 *    (12321/210, 12322/457; exercised by `rtl/vme/unit/tb_vme_policy.sv`).
 */

/* msetmtype rs1, rs2 : mtype <- rs1, vtype <- rs2 (vl is cleared; follow with msettn). */
.macro MSETMTYPE mt, vt
  .insn r 0b1010111, 0b111, 0b1000010, x0, \mt, \vt
.endm

/* msettn rd, rs1 : vl (tile N extent) <- rs1; preserves vtype and mtype. */
.macro MSETTN rd, rs1
  .insn r 0b1010111, 0b111, 0b1000100, \rd, \rs1, x0
.endm

/* vtzero mt<tile> : zero the whole tile (explicit seed; never an implicit clear). */
.macro VTZERO tile
  .word 0x43E06057 | (\tile << 8)
.endm

/* vtfmm.alt.tvv mt<tile>, A<vs2>, B<vs1> : tile += A^T * B in BF16 (fsrcFmt=FP16ALT), FP32 acc. */
.macro VTFMM_ALT tile, a, b
  .word 0xF20810F7 | (\a << 20) | (\b << 15) | (\tile << 8)
.endm

/* vtmv.v.t vd, tss : drain one tile row (16 FP32) into the vd group (SEW32/LMUL4 mode).
 * tss = (tile << 27) | row. */
.macro VTMV_V_T vd, tss
  .word 0x43F06057 | (\tss << 15) | (\vd << 7)
.endm

/* vtmv.t.v tss, vs2 : seed one tile row from the vs2 group (declared seed methods vtzero/vtmv). */
.macro VTMV_T_V tss, vs2
  .word 0x5E006057 | (\vs2 << 20) | (\tss << 15)
.endm

/* ---------------------------------------------------------------------------------------------------
 * Native-entry declaration carrier (protocol/w3_vme_decl_carrier_v2.json).
 *
 * The only supported form is `csrrwi x0, <named CSR>, uimm` (SYSTEM opcode 0x73, funct3 5, rd = x0).
 * Region START/END take uimm 0; FIRST/CONTINUE/FINAL take the sealed chain id as the 5-bit uimm. No
 * bitfield is decoded here and no address is typed: the CSR numbers come from the C017-generated
 * cn_csrs.inc (`CN_CSR_NEXUS_MREGION_*`), cut from protocol/generated/cn_messages.h by the build.
 * Any other access shape is rejected by the build audit (`DECL_ACCESS_FORM`), not emulated.
 * --------------------------------------------------------------------------------------------------- */
.macro VME_DECL_START
  csrrwi x0, CN_CSR_NEXUS_MREGION_START, 0
.endm

.macro VME_DECL_END
  csrrwi x0, CN_CSR_NEXUS_MREGION_END, 0
.endm

.macro VME_DECL_FIRST chain
  csrrwi x0, CN_CSR_NEXUS_MREGION_FIRST, \chain
.endm

.macro VME_DECL_CONTINUE chain
  csrrwi x0, CN_CSR_NEXUS_MREGION_CONTINUE, \chain
.endm

.macro VME_DECL_FINAL chain
  csrrwi x0, CN_CSR_NEXUS_MREGION_FINAL, \chain
.endm

/* The task's terminal STOP: a separate helper, never a substitute for region END. */
.macro VME_TASK_RET
  csrrwi x0, CN_CSR_NEXUS_TASK_RET, 0
.endm

/* Controlled asm-block boundaries. The linked image's symbols `__cn_asm_begin_<n>` /
 * `__cn_asm_end_<n>` are the ONLY source of the sealed `native_entry.asm_ranges`: the Loader re-reads
 * the same symbol table and refuses a mismatch. A `vset*` inside a block is a protocol fault. */
.macro CN_ASM_BEGIN id
__cn_asm_begin_\id:
.endm

.macro CN_ASM_END id
__cn_asm_end_\id:
.endm

/* Inter-block `vsetivli` (outside every asm range): clears mtype/altfmt and sets vl for RVV loads or
 * the RNE narrow. The next asm block's mset* preamble restores the sealed mode. */
.macro CN_VSET_E16_M2 vl
  vsetivli zero, \vl, e16, m2, ta, ma
.endm

/* ABI register numbers, needed only where a register number is encoded into a .word. */
.equ RX_T0, 5
.equ RX_T1, 6
.equ RX_T2, 7
.equ RX_T3, 28
.equ RX_T4, 29
.equ RX_T5, 30
.equ RX_T6, 31
.equ RX_A0, 10

/* Sealed mode-table rows: mtype value (tm<<10 | tk<<5 | mtwiden) and the vtype it forces. */
.equ VME_MTYPE_FP32_MAC,   16417   /* reference: tm16/tk1/mtwiden1, vtype 0xD2 (SEW32/LMUL4) */
.equ VME_VTYPE_FP32_MAC,   210
.equ VME_MTYPE_BF16_TK1,   16418   /* reference: tm16/tk1/mtwiden2, vtype 0x1C9 (SEW16/LMUL2) */
.equ VME_VTYPE_BF16_TK1,   457
.equ VME_MTYPE_BF16_TK2,   16450   /* reference: tm16/tk2/mtwiden2, vtype 0x1C9 */
.equ VME_VTYPE_BF16_TK2,   457
.equ VME_MTYPE_FP32_TAIL,  12321   /* c048_tm12 template: tm12/tk1/mtwiden1, vtype 0xD2 */
.equ VME_VTYPE_FP32_TAIL,  210
.equ VME_MTYPE_BF16_TAIL,  12322   /* c048_tm12 template: tm12/tk1/mtwiden2, vtype 0x1C9 */
.equ VME_VTYPE_BF16_TAIL,  457
