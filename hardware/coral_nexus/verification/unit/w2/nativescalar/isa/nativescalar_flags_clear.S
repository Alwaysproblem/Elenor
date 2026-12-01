/* K-SCALAR-FLAGSCLR / nativescalar_flags_clear: C041 W2-05 "flags-clear" witness (T-06 / CFG-04).
 *
 * The card's phenomenon (W2_Context_UCE_Plan.md §9.2 step 4):
 *   `older FP -> csrw fflags 0 -> younger FP`, per-instruction delta retired in order and the final
 *   fflags value EXACTLY the younger delta, decided by the independent oracle.
 * The sealed K-SCALAR-ADD7 image raises one delta and clears it, but no FP instruction is younger
 * than its clear, so it cannot tell a clear that is lost, applied early, or overridden by the older
 * delta. This image adds the younger FP op. Everything else is K-SCALAR-ADD7: same launch descriptors,
 * same helper sequence, same Frame layout, same x + 7 data path (golden lanes unchanged), and only
 * instructions of the frozen C038 scalar subset (lui / addi / lw / sw / csr / fmv.w.x / fmul.s).
 *
 * Flags path, all deltas independent of frm (static rne is encoded):
 *   older : (2^-126)^2 = 2^-252 is below the smallest subnormal -> +0, UF|NX = 0x3
 *   clear : csrrw x0, fflags, x0 replaces fflags with 0 at its own retire
 *   younger: (1 + 2^-23)^2 = 1 + 2^-22 + 2^-46 rounds to 1 + 2^-22 (0x3f800002), NX = 0x1
 * The two `csrr t1, fflags` reads retire 0x3 then 0x1. The second read is the witness:
 *   0x1  clear retired in order and the younger delta merged
 *   0x3  the clear was lost, or the older delta merged after it
 *   0x0  the clear was applied after the younger delta
 *   0x7  the older delta re-merged after the younger one
 *
 * 41 instructions, straight-line, 164 bytes. STATUS: READY. The authorized C041 G1 reopen registers
 * K-SCALAR-FLAGSCLR v1 as a scalar kernel; scalar_kernel_build.kernel_spec selects this source (never
 * the ADD7 bytes) and the committed slot_a/slot_b link scripts, and native_fixture_prepare.py witness
 * builds and verifies the two target-specific package pairs.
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

  /* the K-SCALAR-ADD7 data path: x + 7 for eight little-endian i32 */
  lw t0, 0(a0)
  addi t0, t0, 7
  sw t0, 1024(a0)
  lw t0, 4(a0)
  addi t0, t0, 7
  sw t0, 1028(a0)
  lw t0, 8(a0)
  addi t0, t0, 7
  sw t0, 1032(a0)
  lw t0, 12(a0)
  addi t0, t0, 7
  sw t0, 1036(a0)
  lw t0, 16(a0)
  addi t0, t0, 7
  sw t0, 1040(a0)
  lw t0, 20(a0)
  addi t0, t0, 7
  sw t0, 1044(a0)
  lw t0, 24(a0)
  addi t0, t0, 7
  sw t0, 1048(a0)
  lw t0, 28(a0)
  addi t0, t0, 7
  sw t0, 1052(a0)

  /* older FP: t0 = 0x00800000 = 2^-126; the product underflows to +0, delta UF|NX = 0x3 */
  lui t0, 0x800
  fmv.w.x ft0, t0
  fmul.s ft1, ft0, ft0, rne
  csrr t1, fflags /* retires 0x3: the older delta, merged at its own retire */

  /* clear: replaces fflags with 0 at this instruction's retire point */
  csrrw x0, fflags, x0

  /* younger FP: t0 = 0x3f800001 = 1 + 2^-23; the square rounds, delta NX = 0x1 */
  lui t0, 0x3f800
  addi t0, t0, 1
  fmv.w.x ft0, t0
  fmul.s ft1, ft0, ft0, rne
  csrr t1, fflags /* retires exactly the younger delta 0x1, never 0x3 / 0x7 / 0x0 */

  /* output: one MFE direct move Frame -> L2 (descriptor 1), WAIT, then the two phase signals */
  csrrwi x0, CN_CSR_NEXUS_MFE_SUBMIT, 1
  csrrwi x0, CN_CSR_NEXUS_EVENT_WAIT, 1
  csrrwi x0, CN_CSR_NEXUS_PHASE_SIGNAL, 0
  csrrwi x0, CN_CSR_NEXUS_PHASE_SIGNAL, 1

  /* normal retirement chain: stop new issue, wait for the local events, EXEC_DRAINED. Last word. */
  csrrwi x0, CN_CSR_NEXUS_TASK_RET, 0
  .size _start, . - _start
