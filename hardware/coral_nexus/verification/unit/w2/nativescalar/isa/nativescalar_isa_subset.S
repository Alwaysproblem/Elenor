/* K-SCALAR-ISA / nativescalar_isa_subset: C041 W2-05 "original-core scalar ISA subset" witness
 * (T-01; RV32IMF + Zicsr + Zbb, no RVV / VME instruction).
 *
 * The card (G2_scalar.md#c041 step 1): scalar cases cover the original core's ISA subset and the
 * C038 byte samples. K-SCALAR-ADD7 executes 9 distinct instruction forms. This image adds the
 * instruction families of the pinned C021 oracle selftest
 * (verification/oracle/selftest/scalar_core_selftest.S and its hand-computable scalar_vectors.json),
 * re-expressed for the Nexus launch model, which the bare-metal selftest cannot run under:
 *   * every load / store is 4-byte-aligned Frame-relative (a0) and inside a declared descriptor;
 *   * no sp, no ra, no call, no absolute address (text is shared by every Context);
 *   * no trap (traps are the W6-05 fail-stop joint run) and no WFI (W6-04 / W6-05 joint run);
 *   * ends through task_ret, the normal retirement chain.
 * Each output lane is one selftest class, with the selftest's own derivation (class ids in
 * brackets). The input descriptor is transferred and unused by the arithmetic: every operand is an
 * immediate, so the eight output words are constants independent of the input.
 *
 *   lane  selftest classes                       expected word
 *   0     [0] rv32i.alu_wrap + [1] compare_shift 0xf8000001
 *   1     [2]  rv32m.div_overflow_zero            0x7fffffff
 *   2     [3]  rv32m.mulhsu_remu                  0x00000004
 *   3     [4]  zbb.bitmanip                       0x04030e15
 *   4     [6]  rv32i.load_store_ext (sub-word)    0x00008280
 *   5     [8]  fadd.s RNE bits ^ [9] its fflags   0x3f800001
 *   6     [10] fmul.s RTZ overflow bits ^ [11]    0x7f7ffffa
 *   7     [12] fdiv.s DZ | NV                     0x00400018
 * The expected words are hand derivations from the selftest vectors. The sealed expectation is the
 * pinned Spike oracle executing this image; the two must agree lane by lane before the case passes.
 *
 * Instruction forms outside the frozen C038 decode subset (37 of the 86 linked words): add, slt, sltu,
 * srai, slli, xor, or, div, remu, mulhsu, clz, ctz, cpop, rev8, sub-word loads (lb, lbu, lh, lhu),
 * fmv.x.w, fadd.s, fdiv.s. 86 instructions, straight-line, 344 bytes.
 * STATUS: NOT BUILDABLE by the frozen C038 builder (identity, decode subset, Frame sub-word rule,
 * kernel registry) and not gradable by the pinned oracle runner (its FP bit model covers fmul.s and
 * fmv.w.x only): see hardware/coral_nexus/verification/unit/w2/native_fixture_prepare.py diagnose.
 */
#include "cn_csrs.inc"

  .section .text._start,"ax",@progbits
  .option norvc
  .globl _start
  .type _start, @function
_start:
  /* input: one MFE direct move L2 -> Frame (descriptor 0), then WAIT for its completion event */
  csrrwi x0, CN_CSR_NEXUS_MFE_SUBMIT, 0
  csrrwi x0, CN_CSR_NEXUS_EVENT_WAIT, 0

  /* lane 0: 0x7fffffff + 1 wraps; signed vs unsigned compare; arithmetic right shift */
  lui t0, 0x80000
  addi t0, t0, -1 /* 0x7fffffff */
  addi t1, t0, 1 /* 0x80000000 */
  slt t2, t1, t0 /* 1 */
  sltu t3, t1, t0 /* 0 */
  srai t4, t1, 4 /* 0xf8000000 */
  or t4, t4, t2
  add t4, t4, t3 /* 0xf8000001 */
  sw t4, 1024(a0)

  /* lane 1: INT32_MIN / -1 = INT32_MIN, -7 / 0 = -1 */
  addi t0, zero, -1
  div t1, t1, t0 /* 0x80000000 */
  addi t2, zero, -7
  div t2, t2, zero /* 0xffffffff */
  xor t1, t1, t2 /* 0x7fffffff */
  sw t1, 1028(a0)

  /* lane 2: 29 %u 6 = 5, mulhsu(-2, 3) = 0xffffffff */
  addi t0, zero, 29
  addi t1, zero, 6
  remu t2, t0, t1 /* 5 */
  addi t0, zero, -2
  addi t1, zero, 3
  mulhsu t0, t0, t1 /* 0xffffffff */
  add t2, t2, t0 /* 4 */
  sw t2, 1032(a0)

  /* lane 3: clz(0x000f0000)=12, ctz=16, cpop=4, rev8(0x01020304)=0x04030201 */
  lui t0, 0x000f0 /* 0x000f0000 */
  clz t1, t0 /* 12 */
  ctz t2, t0 /* 16 */
  cpop t3, t0 /* 4 */
  lui t4, 0x01020
  addi t4, t4, 0x304 /* 0x01020304 */
  rev8 t4, t4 /* 0x04030201 */
  slli t1, t1, 8 /* 0x0c00 */
  or t1, t1, t2
  or t1, t1, t3 /* 0x0c14 */
  xor t1, t1, t4 /* 0x04030e15 */
  sw t1, 1036(a0)

  /* lane 4: the output word is scratch: one word store, then sub-word loads of that word */
  lui t0, 0x81000
  addi t0, t0, -0x17f /* 0x80fffe81 */
  sw t0, 1040(a0)
  lb t1, 1040(a0) /* 0xffffff81 */
  lbu t2, 1040(a0) /* 0x00000081 */
  lh t3, 1040(a0) /* 0xfffffe81 */
  lhu t0, 1042(a0) /* 0x000080ff */
  xor t1, t1, t2 /* 0xffffff00 */
  xor t1, t1, t3 /* 0x00000181 */
  add t1, t1, t0 /* 0x00008280 */
  sw t1, 1040(a0)

  /* lane 5: 1.0f + 2^-24 ties to even -> 1.0f, NX */
  csrrw x0, fflags, x0
  lui t0, 0x3f800
  fmv.w.x ft0, t0
  lui t0, 0x33800
  fmv.w.x ft1, t0
  fadd.s ft2, ft0, ft1, rne /* 0x3f800000, delta NX = 0x1 */
  fmv.x.w t1, ft2
  csrr t0, fflags /* 0x01 */
  xor t1, t1, t0 /* 0x3f800001 */
  sw t1, 1044(a0)

  /* lane 6: FLT_MAX * 2.0f under RTZ stays FLT_MAX, OF|NX */
  csrrw x0, fflags, x0
  lui t0, 0x7f800
  addi t0, t0, -1 /* 0x7f7fffff */
  fmv.w.x ft0, t0
  lui t0, 0x40000 /* 2.0f */
  fmv.w.x ft1, t0
  fmul.s ft2, ft0, ft1, rtz /* 0x7f7fffff, delta OF|NX = 0x5 */
  fmv.x.w t1, ft2
  csrr t0, fflags /* 0x05 */
  xor t1, t1, t0 /* 0x7f7ffffa */
  sw t1, 1048(a0)

  /* lane 7: 1.0f / +0.0 = +Inf (DZ), 0.0f / 0.0f = canonical qNaN (NV) */
  csrrw x0, fflags, x0
  lui t0, 0x3f800
  fmv.w.x ft0, t0
  fmv.w.x ft1, zero
  fdiv.s ft2, ft0, ft1, rne /* +Inf, delta DZ = 0x8 */
  fdiv.s ft3, ft1, ft1, rne /* 0x7fc00000, delta NV = 0x10 */
  fmv.x.w t1, ft2 /* 0x7f800000 */
  fmv.x.w t0, ft3 /* 0x7fc00000 */
  xor t1, t1, t0 /* 0x00400000 */
  csrr t0, fflags /* 0x18 */
  or t1, t1, t0 /* 0x00400018 */
  sw t1, 1052(a0)

  /* output: one MFE direct move Frame -> L2 (descriptor 1), WAIT, then the two phase signals */
  csrrwi x0, CN_CSR_NEXUS_MFE_SUBMIT, 1
  csrrwi x0, CN_CSR_NEXUS_EVENT_WAIT, 1
  csrrwi x0, CN_CSR_NEXUS_PHASE_SIGNAL, 0
  csrrwi x0, CN_CSR_NEXUS_PHASE_SIGNAL, 1

  /* normal retirement chain: stop new issue, wait for the local events, EXEC_DRAINED. Last word. */
  csrrwi x0, CN_CSR_NEXUS_TASK_RET, 0
  .size _start, . - _start
