/* K-SCALAR-REDIRECT / nativescalar_fetch_redirect: C041 W2-05 "oldfetch" witness (T-07 variant).
 *
 * The card's phenomenon (W2_Context_UCE_Plan.md §9.2 step 4):
 *   after a redirect, a late response of the old fetch epoch is rejected and the other Context's
 *   buffer is unchanged; the negative is the fetch-mux variant that lost its epoch key.
 * The sealed K-SCALAR-ADD7 image is straight-line: it never redirects, so no old-epoch instruction
 * or response can exist at the CS1 level. This image has exactly one forward conditional branch
 * whose outcome the input fixes, and two disjoint acyclic epilogues so neither path redirects a
 * second time:
 *
 *   input lane 0 == 1 (golden input)  -> branch TAKEN at pc 0x10 -> 0x9c; the 34 fall-through words
 *                                        at 0x14..0x98 (old epoch after the redirect) never retire.
 *                                        Output is K-SCALAR-ADD7 golden (x + 7), 38 retire records.
 *   input lane 0 != 1                 -> branch NOT taken: executes straight-line 0x00..0x98 with
 *                                        zero redirects, every output lane becomes x + 111, 39
 *                                        retire records.
 *
 * Layout (72 instructions, one forward branch, two acyclic paths ending in task_ret, 288 bytes):
 *   0x00 mfe_submit 0        0x04 wait 0
 *   0x08 lw t0,0(a0)         0x0c addi t1,zero,1     0x10 beq t0,t1,+0x8c -> 0x9c
 *   0x14..0x70 fall-through: 8 x (lw t0,4i(a0) ; addi t0,t0,111 ; sw t0,1024+4i(a0))   [24 words]
 *   0x74..0x98 fall-through epilogue: fflags (5) + output/wait/signals (4) + task_ret  [10 words]
 *   0x9c..0xf4 taken path: addi t0,t0,7 ; sw t0,1024(a0) ; 7 x (lw ; addi ; sw)        [23 words]
 *   0xf8..0x11c taken epilogue: fflags (5) + output/wait/signals (4) + task_ret        [10 words]
 *
 * Authorized C041 G1 reopen (v8): registers K-SCALAR-REDIRECT v1 as a scalar kernel; the builder
 * proves both acyclic paths against the full scalar helper/Frame/stack contract and the pinned
 * Spike oracle grades the executed path against the linked image.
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

  /* fall-through fflags + output + task_ret: straight-line termination with zero redirects */
  lui t0, 0x800
  fmv.w.x ft0, t0
  fmul.s ft1, ft0, ft0, rne
  csrr t1, fflags
  csrrw x0, fflags, x0
  csrrwi x0, CN_CSR_NEXUS_MFE_SUBMIT, 1
  csrrwi x0, CN_CSR_NEXUS_EVENT_WAIT, 1
  csrrwi x0, CN_CSR_NEXUS_PHASE_SIGNAL, 0
  csrrwi x0, CN_CSR_NEXUS_PHASE_SIGNAL, 1
  csrrwi x0, CN_CSR_NEXUS_TASK_RET, 0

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
