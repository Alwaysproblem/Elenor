/* K-RVV-ADD-TAIL / rvv_add_tail: BF16 elementwise add, tail tile N=5 of VLMAX 8 (C049 / W5-03).
 *
 * Same sealed equation and the same code path as rvv_add (Y[i] = narrow_rne(X[i] + B[i])); the
 * only differences are the tile constant (N=5), the tail control of the vector ops, and the
 * descriptor byte counts. Tail policy: every vector load/compute/store runs at avl=N=5 — the
 * input descriptors carry the exact logical 10 B (2*N BF16), so no load ever touches a byte
 * beyond the logical window (no Frame guard read); the staging loops write/read exactly [0,20)
 * of each scratch window and vle32.v at avl=5 reads exactly those 20 initialized bytes.
 *
 * Frame map: in0 X +0x000 (10 B), in1 B +0x400 (10 B), out Y +0x800 (10 B), scratch +0xC00.
 * Scratch (64 B: two disjoint 32-byte windows, 20 B of each used, no same-address LSU reuse):
 *   window 0 [0x000,0x014): widen(X) -> vle32.v v4;  window 1 [0x020,0x034): widen(B) -> vle32.v v6.
 * Clobbers: t0, t1, t2, t3, t4, v4, v5, v6, v7, v24.
 */
#include "cn_csrs.inc"
#include "c049_rvv.inc"

  .section .text._start,"ax",@progbits
  .option norvc
  .globl rvv_add_tail
  .type rvv_add_tail, @function
rvv_add_tail:

  CN_MFE_SUBMIT 0
  CN_WAIT 0
  CN_MFE_SUBMIT 1
  CN_WAIT 1

  addi t0, a0, 0            /* X */
  li t1, 1024
  add t1, a0, t1            /* B */
  li t2, 3072
  add t2, a0, t2            /* scratch window 0 */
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
  vle32.v v4, (t2)          /* v4:v5 = widen(X[0:5]) from window 0 */

  addi t2, t2, 32           /* window 1 (disjoint) */
  li t3, 5
2:
  lhu t4, 0(t1)
  slli t4, t4, 16
  sw t4, 0(t2)
  addi t1, t1, 2
  addi t2, t2, 4
  addi t3, t3, -1
  bne t3, x0, 2b
  addi t2, t2, -20
  vle32.v v6, (t2)          /* v6:v7 = widen(B[0:5]) from window 1 */

  CN_SIGNAL_PHASE 0

  vfadd.vv v4, v4, v6
  vsetivli zero, 5, e16, m1, ta, ma
  vfncvtbf16.f.f.w v24, v4
  li t1, 2048
  add t1, a0, t1            /* Y */
  vse16.v v24, (t1)         /* exactly 5 elements = 10 B */

  CN_MFE_SUBMIT 2
  CN_WAIT 2
  CN_SIGNAL_PHASE 1
  CN_TASK_RET

  .size rvv_add_tail, . - rvv_add_tail

  .globl _start
  .set _start, rvv_add_tail
