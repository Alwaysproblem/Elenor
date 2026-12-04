/* K-RVV-ROPE-TAIL / rope_tail: BF16 rotary position embedding, tail tile N=5 of VLMAX 8 (C049 / W5-03).
 *
 * Same sealed equation and implementation identity as rope (see rope: the two products per row are
 * formed by vfmul.vv and combined by ONE vfadd.vv on the interleaved lane order, with the staged
 * exact negation x0*c + (-x1)*s == x0*c - x1*s; no lane shuffle, no vector->scalar readback). The
 * differences are the tile constant (N=5), the descriptor byte counts, and the split of work:
 * row group 0 = rows 0..3 (8 interleaved lanes, avl=8, store at Y+0), group 1 = row 4 only
 * (2 interleaved lanes, avl=2, store at Y+16); together they write exactly the 20 logical output
 * bytes. Tail policy: every vector op runs at avl = 2*rows-in-group, and the staging loops read
 * exactly the logical X/B bytes (X at +4i/+4i+2 for i = 0..4, B likewise) — no Frame guard byte
 * is ever read.
 *
 * Frame map: in0 X +0x000 (20 B), in1 B +0x400 (20 B), out Y +0x800 (20 B), scratch +0xC00.
 * Scratch (256 B allocated; eight disjoint 32-byte windows, group 0 fills all four of its windows
 * [0x000..0x080), group 1 uses the first 8 B of each of its four windows [0x080..0x100)).
 * Clobbers: t0, t1, t2, t3, t4, t5, t6, v4, v5, v6, v7, v8, v9, v12, v13, v16, v17, v20, v21,
 *           v24, v25.
 */
#include "cn_csrs.inc"
#include "c049_rvv.inc"

  .section .text._start,"ax",@progbits
  .option norvc
  .globl rope_tail
  .type rope_tail, @function
rope_tail:

  CN_MFE_SUBMIT 0
  CN_WAIT 0
  CN_MFE_SUBMIT 1
  CN_WAIT 1

  li t6, 3072
  add t6, a0, t6            /* scratch base S */
  li t5, 0x80000000         /* sign-bit lane for the staged negation */

  /* ---- staging, row group 0 (rows 0..3) ---- */
  addi t0, a0, 0
  li t1, 1024
  add t1, a0, t1
  li t3, 4
  addi t2, t6, 0            /* A = [x0,x0] pairs */
1:
  lhu t4, 0(t0)
  slli t4, t4, 16
  sw t4, 0(t2)
  sw t4, 4(t2)              /* same x0 in the odd lane */
  addi t0, t0, 4
  addi t2, t2, 8
  addi t3, t3, -1
  bne t3, x0, 1b
  addi t2, t6, 32           /* B1 = [c,s] pairs */
  li t3, 4
2:
  lhu t4, 0(t1)
  slli t4, t4, 16
  sw t4, 0(t2)
  lhu t4, 2(t1)
  slli t4, t4, 16
  sw t4, 4(t2)
  addi t1, t1, 4
  addi t2, t2, 8
  addi t3, t3, -1
  bne t3, x0, 2b

  /* ---- staging, row group 1 (row 4 only): first 8 B of each group-1 window ---- */
  addi t0, a0, 16           /* X row 4 */
  li t1, 1040
  add t1, a0, t1            /* B row 4 */
  addi t2, t6, 128
  li t3, 1
3:
  lhu t4, 0(t0)
  slli t4, t4, 16
  sw t4, 0(t2)
  sw t4, 4(t2)              /* same x0 in the odd lane */
  addi t0, t0, 4
  addi t2, t2, 8
  addi t3, t3, -1
  bne t3, x0, 3b
  addi t2, t6, 160
  li t3, 1
4:
  lhu t4, 0(t1)
  slli t4, t4, 16
  sw t4, 0(t2)
  lhu t4, 2(t1)
  slli t4, t4, 16
  sw t4, 4(t2)
  addi t1, t1, 4
  addi t2, t2, 8
  addi t3, t3, -1
  bne t3, x0, 4b

  /* ---- staging, swapped/negated partners ---- */
  addi t0, a0, 0
  li t1, 1024
  add t1, a0, t1
  addi t2, t6, 64           /* A2 = [x1,x1] pairs (rows 0..3) */
  li t3, 4
5:
  lhu t4, 2(t0)
  slli t4, t4, 16
  sw t4, 0(t2)
  sw t4, 4(t2)              /* same x1 in the odd lane */
  addi t0, t0, 4
  addi t2, t2, 8
  addi t3, t3, -1
  bne t3, x0, 5b
  addi t2, t6, 96           /* B2 = [-s,c] pairs (rows 0..3) */
  li t3, 4
6:
  lhu t4, 2(t1)
  slli t4, t4, 16
  xor t4, t4, t5
  sw t4, 0(t2)
  lhu t4, 0(t1)
  slli t4, t4, 16
  sw t4, 4(t2)
  addi t1, t1, 4
  addi t2, t2, 8
  addi t3, t3, -1
  bne t3, x0, 6b
  addi t0, a0, 16
  li t1, 1040
  add t1, a0, t1
  addi t2, t6, 192          /* A2 = [x1,x1] (row 4) */
  li t3, 1
7:
  lhu t4, 2(t0)
  slli t4, t4, 16
  sw t4, 0(t2)
  sw t4, 4(t2)              /* same x1 in the odd lane */
  addi t0, t0, 4
  addi t2, t2, 8
  addi t3, t3, -1
  bne t3, x0, 7b
  addi t2, t6, 224          /* B2 = [-s,c] (row 4) */
  li t3, 1
8:
  lhu t4, 2(t1)
  slli t4, t4, 16
  xor t4, t4, t5
  sw t4, 0(t2)
  lhu t4, 0(t1)
  slli t4, t4, 16
  sw t4, 4(t2)
  addi t1, t1, 4
  addi t2, t2, 8
  addi t3, t3, -1
  bne t3, x0, 8b

  CN_SIGNAL_PHASE 0         /* input_released: no X/B Frame byte is read after this */

  /* ---- row group 0 (rows 0..3): 8 interleaved lanes, output at Y+0 ---- */
  vsetivli zero, 8, e32, m2, ta, ma
  addi t2, t6, 0
  vle32.v v4, (t2)
  addi t2, t6, 32
  vle32.v v6, (t2)
  addi t2, t6, 64
  vle32.v v8, (t2)
  addi t2, t6, 96
  vle32.v v12, (t2)
  vfmul.vv v16, v4, v6
  vfmul.vv v20, v8, v12
  vfadd.vv v24, v16, v20
  vsetivli zero, 8, e16, m1, ta, ma
  vfncvtbf16.f.f.w v16, v24
  li t2, 2048
  add t2, a0, t2
  vse16.v v16, (t2)         /* rows 0..3 = 16 B */

  /* ---- row group 1 (row 4): 2 interleaved lanes, output at Y+16 ---- */
  vsetivli zero, 2, e32, m2, ta, ma
  addi t2, t6, 128
  vle32.v v4, (t2)
  addi t2, t6, 160
  vle32.v v6, (t2)
  addi t2, t6, 192
  vle32.v v8, (t2)
  addi t2, t6, 224
  vle32.v v12, (t2)
  vfmul.vv v16, v4, v6
  vfmul.vv v20, v8, v12
  vfadd.vv v24, v16, v20
  vsetivli zero, 2, e16, m1, ta, ma
  vfncvtbf16.f.f.w v16, v24
  li t2, 2048
  add t2, a0, t2
  addi t2, t2, 16
  vse16.v v16, (t2)         /* row 4 = 4 B; total 20 B */

  CN_MFE_SUBMIT 2
  CN_WAIT 2
  CN_SIGNAL_PHASE 1
  CN_TASK_RET

  .size rope_tail, . - rope_tail

  .globl _start
  .set _start, rope_tail
