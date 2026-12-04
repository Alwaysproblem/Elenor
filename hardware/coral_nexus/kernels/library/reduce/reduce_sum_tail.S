/* K-RVV-REDUCE-SUM-TAIL / reduce_sum_tail: BF16 sum reduction, tail tile N=5 of VLMAX 8 (C049 / W5-03).
 *
 * Same sealed equation and code path as reduce_sum (Y[0] = narrow_rne(foldl(fadd_rne, +0.0,
 * X[0:N]))); the differences are the tile constant (N=5), the tail control, and the descriptor
 * byte counts. Tail policy: the input descriptor carries the exact logical 10 B; the staging loop
 * reads exactly those bytes (the fold loop reads back exactly the 5 written slots, one vle32.v of
 * 4 B per element) — no Frame guard byte is ever read.
 *
 * Frame map: in0 X +0x000 (10 B), out Y +0x400 (2 B), scratch +0x800.
 * Scratch (64 B allocated; each slot written once, read once): window 0 [0x000,0x014) five widen
 * slots; window 1 [0x020,0x024) the +0.0 seed word.
 * Clobbers: t0, t1, t2, t3, t4, t5, v4, v5, v6, v7, v24.
 */
#include "cn_csrs.inc"
#include "c049_rvv.inc"

  .section .text._start,"ax",@progbits
  .option norvc
  .globl reduce_sum_tail
  .type reduce_sum_tail, @function
reduce_sum_tail:

  CN_MFE_SUBMIT 0
  CN_WAIT 0

  addi t0, a0, 0            /* X */
  li t2, 2048
  add t2, a0, t2            /* scratch window 0 */
  sw x0, 32(t2)             /* +0.0 seed word in window 1 */

  vsetivli zero, 8, e32, m2, ta, ma
  li t3, 5
1:
  lhu t4, 0(t0)
  slli t4, t4, 16
  sw t4, 0(t2)
  addi t0, t0, 2
  addi t2, t2, 4
  addi t3, t3, -1
  bne t3, x0, 1b
  addi t2, t2, -20          /* back to slot 0 */

  CN_SIGNAL_PHASE 0

  addi t5, t2, 32
  vsetivli zero, 1, e32, m2, ta, ma
  vle32.v v6, (t5)          /* v6 lane 0 = +0.0 */
  li t3, 5
2:
  vle32.v v4, (t2)          /* widen(X[i]) from its own slot */
  vfadd.vv v6, v6, v4
  addi t2, t2, 4
  addi t3, t3, -1
  bne t3, x0, 2b

  vsetivli zero, 1, e16, m1, ta, ma
  vfncvtbf16.f.f.w v24, v6
  li t1, 1024
  add t1, a0, t1            /* Y */
  vse16.v v24, (t1)         /* exactly one BF16 = 2 B */

  CN_MFE_SUBMIT 1
  CN_WAIT 1
  CN_SIGNAL_PHASE 1
  CN_TASK_RET

  .size reduce_sum_tail, . - reduce_sum_tail

  .globl _start
  .set _start, reduce_sum_tail
