/* K-RVV-ADD / rvv_add: BF16 elementwise add, full tile N=8 (C049 / W5-03).
 *
 * Equation (binding-sealed, identical full/tail): Y[i] = narrow_rne(X[i] + B[i]).
 * widen = raw BF16 bit expansion (lhu/slli/sw: bits<<16 is the exact FP32 encoding, no flags);
 * the add is a real vector vfadd.vv (RNE, one rounding, unfused); the tail is an explicit
 * vfncvtbf16.f.f.w RNE narrow. frm untouched (architectural RNE default), fflags never read.
 *
 * Launch state: a0 = per-Context Frame base; text shared across Contexts (no absolute data, no
 * stack). Frame map (ins-then-outs, one 1024-byte stripe each):
 *   in0 X +0x000 (16 B), in1 B +0x400 (16 B), out Y +0x800 (16 B), scratch +0xC00.
 *
 * Scratch (64 B: TWO disjoint 32-byte windows, no same-address reuse across the split scalar and
 * vector LSUs — each window is written by the scalar staging loop and then read by the vector LSU
 * exactly once; there is no vector-read-then-scalar-write on any address):
 *   window 0 [0x000,0x020): widen(X) as 8 FP32 words  -> vle32.v v4 (one RAW handoff);
 *   window 1 [0x020,0x040): widen(B) as 8 FP32 words  -> vle32.v v6 (one RAW handoff).
 *
 * Helper chain: mfe_submit/wait 0 (X), mfe_submit/wait 1 (B), all input consumption (the two
 * staging loops), signal_phase 0 (input_released), compute + vse16.v store, mfe_submit/wait 2 (Y),
 * signal_phase 1, task_ret 0 (last instruction). The vse16.v is adjacent to mfe_submit 2: the
 * tile's mfe_desc_ready gate holds the submit until this Context's stores settle (no nop/fence).
 *
 * Clobbers: t0, t1, t2, t3, t4, v4, v5, v6, v7, v24.
 */
#include "cn_csrs.inc"
#include "c049_rvv.inc"

  .section .text._start,"ax",@progbits
  .option norvc
  .globl rvv_add
  .type rvv_add, @function
rvv_add:

  /* input moves: descriptor 0 (X, l2_to_frame) and descriptor 1 (B, l2_to_frame) */
  CN_MFE_SUBMIT 0
  CN_WAIT 0
  CN_MFE_SUBMIT 1
  CN_WAIT 1

  addi t0, a0, 0            /* X */
  li t1, 1024
  add t1, a0, t1            /* B */
  li t2, 3072
  add t2, a0, t2            /* scratch window 0 */
  vsetivli zero, 8, e32, m2, ta, ma

  /* consume X into window 0: scratch[4i] = widen(X[i]) (exact bit expansion, no flags) */
  li t3, 8
1:
  lhu t4, 0(t0)
  slli t4, t4, 16
  sw t4, 0(t2)
  addi t0, t0, 2
  addi t2, t2, 4
  addi t3, t3, -1
  bne t3, x0, 1b
  addi t2, t2, -32
  vle32.v v4, (t2)          /* v4:v5 = widen(X) from window 0 */

  /* consume B into window 1 (disjoint): scratch[32+4i] = widen(B[i]) */
  addi t2, t2, 32
  li t3, 8
2:
  lhu t4, 0(t1)
  slli t4, t4, 16
  sw t4, 0(t2)
  addi t1, t1, 2
  addi t2, t2, 4
  addi t3, t3, -1
  bne t3, x0, 2b
  addi t2, t2, -32
  vle32.v v6, (t2)          /* v6:v7 = widen(B) from window 1 */

  CN_SIGNAL_PHASE 0         /* input_released: no X/B Frame byte is read after this */

  /* compute: real vector FP32 add (RNE, unfused), then the explicit RNE narrow */
  vfadd.vv v4, v4, v6
  vsetivli zero, 8, e16, m1, ta, ma
  vfncvtbf16.f.f.w v24, v4
  li t1, 2048
  add t1, a0, t1            /* Y */
  vse16.v v24, (t1)

  /* output move: descriptor 2 (Y, frame_to_l2, exact 16 B), then output_ready and retirement */
  CN_MFE_SUBMIT 2
  CN_WAIT 2
  CN_SIGNAL_PHASE 1
  CN_TASK_RET

  .size rvv_add, . - rvv_add

/* The family link scripts keep ENTRY(_start); _start is a symbol alias at offset 0. */
  .globl _start
  .set _start, rvv_add
