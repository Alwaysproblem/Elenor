/* K-RVV-RELU-TAIL / rvv_relu_tail: BF16 elementwise ReLU, tail tile N=5 of VLMAX 8 (C049 / W5-03).
 *
 * Same sealed equation and code path as rvv_relu (Y[i] = narrow_rne(maxNum(X[i], +0.0)) — see
 * rvv_relu for the exact C047 fminmax_s semantics); the differences are the tile constant (N=5),
 * the tail control, and the descriptor byte counts. Tail policy: the input descriptor carries the
 * exact logical 10 B; the staging loop reads exactly those bytes and every vector op runs at
 * avl=N=5 — no Frame guard byte is ever read (window 0 zeroes the full 32 B; window 1
 * writes/reads exactly [0,20)).
 *
 * Frame map: in0 X +0x000 (10 B), out Y +0x400 (10 B), scratch +0x800.
 * Scratch (64 B: two disjoint 32-byte windows): window 0 = +0.0 vector (32 B zeroed, 20 B read);
 * window 1 = widen(X) (20 B written, 20 B read).
 * Clobbers: t0, t1, t2, t3, t4, v4, v5, v6, v7, v24.
 */
#include "cn_csrs.inc"
#include "c049_rvv.inc"

  .section .text._start,"ax",@progbits
  .option norvc
  .globl rvv_relu_tail
  .type rvv_relu_tail, @function
rvv_relu_tail:

  CN_MFE_SUBMIT 0
  CN_WAIT 0

  li t2, 2048
  add t2, a0, t2            /* scratch window 0 */
  CN_ZERO_SCRATCH_32 t2

  vsetivli zero, 5, e32, m2, ta, ma
  vle32.v v6, (t2)          /* v6:v7 = +0.0 vector (5 active lanes) */

  addi t2, t2, 32           /* window 1 (disjoint) */
  addi t0, a0, 0            /* X */
  li t3, 5
1:
  lhu t4, 0(t0)
  slli t4, t4, 16
  sw t4, 0(t2)
  addi t0, t0, 2
  addi t2, t2, 4
  addi t3, t3, -1
  bne t3, x0, 1b
  addi t2, t2, -20
  vle32.v v4, (t2)          /* v4:v5 = widen(X[0:5]) */

  CN_SIGNAL_PHASE 0

  vfmax.vv v4, v4, v6
  vsetivli zero, 5, e16, m1, ta, ma
  vfncvtbf16.f.f.w v24, v4
  li t1, 1024
  add t1, a0, t1            /* Y */
  vse16.v v24, (t1)         /* exactly 5 elements = 10 B */

  CN_MFE_SUBMIT 1
  CN_WAIT 1
  CN_SIGNAL_PHASE 1
  CN_TASK_RET

  .size rvv_relu_tail, . - rvv_relu_tail

  .globl _start
  .set _start, rvv_relu_tail
