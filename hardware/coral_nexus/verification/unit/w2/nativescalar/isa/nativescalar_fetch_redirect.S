/* K-SCALAR-REDIRECT / nativescalar_fetch_redirect: C041 W2-05 "oldfetch" witness (T-07 variant).
 *
 * The card's phenomenon (W2_Context_UCE_Plan.md §9.2 step 4):
 *   after a redirect, a late response of the old fetch epoch is rejected and the other Context's
 *   buffer is unchanged; the negative is the fetch-mux variant that lost its epoch key.
 * The sealed K-SCALAR-ADD7 image is straight-line: it never redirects, so no old-epoch instruction
 * or response can exist at the CS1 level. This image has exactly one redirect, a forward conditional
 * branch whose outcome the input fixes:
 *
 *   input lane 0 == 1 (golden input)  -> branch TAKEN at pc 0x10; the 24 fall-through words at
 *                                        0x14..0x70 (old epoch after the redirect) never retire.
 *   input lane 0 != 1                 -> branch not taken: every output lane becomes x + 111.
 *
 * Under the golden input the output is the K-SCALAR-ADD7 golden (x + 7) and the oracle retire stream
 * is 0x00, 0x04, 0x08, 0x0c, 0x10, then 0x74 .. 0xf4: 38 records. Any old-epoch word the Core
 * retires after the redirect shows as a retire record at a fall-through pc (0x14..0x70) and as
 * x + 111 in the output bytes, so it differs from the oracle stream. The not-taken stream is the
 * whole image in order: 62 records.
 *
 * Layout (62 instructions, straight-line except the one forward branch, 248 bytes):
 *   0x00 mfe_submit 0        0x04 wait 0
 *   0x08 lw t0,0(a0)         0x0c addi t1,zero,1     0x10 beq t0,t1,+0x64 -> 0x74
 *   0x14..0x70 fall-through: 8 x (lw t0,4i(a0) ; addi t0,t0,111 ; sw t0,1024+4i(a0))   [24 words]
 *   0x74 taken path: addi t0,t0,7 ; sw t0,1024(a0) ; 7 x (lw ; addi ; sw)             [23 words]
 *   0xd0 fflags path (5 words)   0xe4 output/wait/signals (4)   0xf4 task_ret
 *
 * NOT straight-line: the frozen C038 audit is a linear decode with `retire_count ==
 * instruction_count`, and the pinned oracle runner's retire check compares the stream against
 * `entry + 4 * i`. Both need a directed-control-flow mode (forward branch, outcome fixed by the
 * input, both paths inside the declared descriptors) before this image can be sealed or graded.
 * STATUS: NOT BUILDABLE by the frozen C038 builder (identity, decode subset, linear audit, kernel
 * registry): see hardware/coral_nexus/verification/unit/w2/native_fixture_prepare.py diagnose.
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

  /* the redirect: taken when input lane 0 == 1 (golden input) */
  lw t0, 0(a0)
  addi t1, zero, 1
  beq t0, t1, redirect_taken

  /* ---- fall-through: the old epoch after the redirect; never retires under the golden input ---- */
  lw t0, 0(a0)
  addi t0, t0, 111
  sw t0, 1024(a0)
  lw t0, 4(a0)
  addi t0, t0, 111
  sw t0, 1028(a0)
  lw t0, 8(a0)
  addi t0, t0, 111
  sw t0, 1032(a0)
  lw t0, 12(a0)
  addi t0, t0, 111
  sw t0, 1036(a0)
  lw t0, 16(a0)
  addi t0, t0, 111
  sw t0, 1040(a0)
  lw t0, 20(a0)
  addi t0, t0, 111
  sw t0, 1044(a0)
  lw t0, 24(a0)
  addi t0, t0, 111
  sw t0, 1048(a0)
  lw t0, 28(a0)
  addi t0, t0, 111
  sw t0, 1052(a0)

  /* ---- taken path: t0 still holds input lane 0; x + 7 for the eight little-endian i32 ---- */
redirect_taken:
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

  /* fflags path, identical to K-SCALAR-ADD7: delta UF|NX = 0x3, then the clear */
  lui t0, 0x800
  fmv.w.x ft0, t0
  fmul.s ft1, ft0, ft0, rne
  csrr t1, fflags
  csrrw x0, fflags, x0

  /* output: one MFE direct move Frame -> L2 (descriptor 1), WAIT, then the two phase signals */
  csrrwi x0, CN_CSR_NEXUS_MFE_SUBMIT, 1
  csrrwi x0, CN_CSR_NEXUS_EVENT_WAIT, 1
  csrrwi x0, CN_CSR_NEXUS_PHASE_SIGNAL, 0
  csrrwi x0, CN_CSR_NEXUS_PHASE_SIGNAL, 1

  /* normal retirement chain: stop new issue, wait for the local events, EXEC_DRAINED. Last word. */
  csrrwi x0, CN_CSR_NEXUS_TASK_RET, 0
  .size _start, . - _start
