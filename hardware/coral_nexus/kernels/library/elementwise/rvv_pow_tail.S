/* K-RVV-POW-TAIL / rvv_pow_tail: BF16 elementwise square x*x, tail tile N=5 of VLMAX 8 (C049 / W5-03).
 *
 * Same sealed equation and code path as rvv_pow (Y[i] = narrow_rne(X[i] * X[i])); the
 * differences are the tile constant (N=5), the tail control, and the descriptor byte counts.
 * Tail policy: the input descriptor carries the exact logical 10 B; the staging loop reads
 * exactly those bytes and every vector op runs at avl=N=5 — no Frame guard byte is ever read
 * (scratch writes/reads exactly [0,20)). The pinned OF cell behaves identically to the full tile.
 *
 * Frame map: in0 X +0x000 (10 B), out Y +0x400 (10 B), scratch +0x800 (32 B allocated; [0,20) used).
 * Clobbers: t0, t1, t2, t3, t4, v4, v5, v24.
 */
#include "cn_csrs.inc"
#include "c049_rvv.inc"

  .section .text._start,"ax",@progbits
  .option norvc
  .globl rvv_pow_tail
  .type rvv_pow_tail, @function
rvv_pow_tail:

  CN_MFE_SUBMIT 0
  CN_WAIT 0

  addi t0, a0, 0            /* X */
  li t2, 2048
  add t2, a0, t2            /* scratch */
  vsetivli zero, 5, e32, m2, ta, ma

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

  vfmul.vv v4, v4, v4
  vsetivli zero, 5, e16, m1, ta, ma
  vfncvtbf16.f.f.w v24, v4
  li t1, 1024
  add t1, a0, t1            /* Y */
  vse16.v v24, (t1)         /* exactly 5 elements = 10 B */

  CN_MFE_SUBMIT 1
  CN_WAIT 1
  CN_SIGNAL_PHASE 1
  CN_TASK_RET

  .size rvv_pow_tail, . - rvv_pow_tail

  .globl _start
  .set _start, rvv_pow_tail
