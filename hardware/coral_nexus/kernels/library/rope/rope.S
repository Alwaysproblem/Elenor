/* K-RVV-ROPE / rope: BF16 rotary position embedding, full tile N=8 (C049 / W5-03).
 *
 * Sealed equation (identical full/tail), per row j with c = B[j,0], s = B[j,1], x0 = X[j,0],
 * x1 = X[j,1]:
 *   Y[j,0] = narrow_rne(x0*c - x1*s);  Y[j,1] = narrow_rne(x0*s + x1*c)
 * every arithmetic op RNE, no fusion.
 *
 * Implementation identity (no fusion, no lane shuffle, no vector->scalar readback): the two
 * products of a row are formed by two vector vfmul.vv and combined by ONE vector vfadd.vv on the
 * INTERLEAVED lane order, using the exact sign identity
 *   even lane 2j: x0*c + (-x1)*s  ==  x0*c - x1*s   (product -x1*s is the exact negation, and
 *   odd lane  2j+1: x1*s + x0*c                      IEEE a + (-b) is bit- and flag-identical to
 *                                                     a - b; each product is exact in FP32)
 * The negation is staged scalar-side (XOR of the BF16/FP32 sign bit at widening time), so no FP op
 * other than the two vfmul.vv and one vfadd.vv per row group is executed. widen = raw bit expansion
 * (lhu/slli/sw, exact, no flags). The narrow is the explicit vfncvtbf16.f.f.w RNE narrow of the
 * already-interleaved result, followed by ONE contiguous vse16.v per row group — the [N,2]
 * interleaved output is produced by the vector store itself. frm untouched, fflags never read.
 *
 * Frame map: in0 X +0x000 (32 B), in1 B +0x400 (32 B), out Y +0x800 (32 B), scratch +0xC00.
 * Scratch (256 B: EIGHT disjoint 32-byte windows, four per row group, each written once by a
 * scalar staging loop and read once by its vle32.v — no address is ever written after a vector
 * read):
 *   group 0 (rows 0..3): A  [0x000,0x020) = [x0,x0] per-row pairs; B1 [0x020,0x040) = [c,s];
 *                        A2 [0x040,0x060) = [x1,x1];           B2 [0x060,0x080) = [-s,c];
 *   group 1 (rows 4..7): same four windows at [0x080,0x0A0), [0x0A0,0x0C0),
 *                        [0x0C0,0x0E0), [0x0E0,0x100).
 * All input Frame reads (the eight staging loops) happen BEFORE phase 0.
 *
 * Helper chain: mfe_submit/wait 0 (X), mfe_submit/wait 1 (B), staging, signal_phase 0
 * (input_released), group 0 compute + vse16.v at Y+0, group 1 compute + vse16.v at Y+16,
 * mfe_submit/wait 2 (Y, exact 32 B), signal_phase 1, task_ret 0 (last instruction).
 * Clobbers: t0, t1, t2, t3, t4, t5, t6, v4, v5, v6, v7, v8, v9, v12, v13, v16, v17, v20, v21,
 *           v24, v25.
 */
#include "cn_csrs.inc"
#include "c049_rvv.inc"

  .section .text._start,"ax",@progbits
  .option norvc
  .globl rope
  .type rope, @function
rope:

  CN_MFE_SUBMIT 0
  CN_WAIT 0
  CN_MFE_SUBMIT 1
  CN_WAIT 1

  li t6, 3072
  add t6, a0, t6            /* scratch base S */
  li t5, 0x80000000         /* sign bit lane for the staged negation (lui) */

  /* ---- staging, row group 0 (rows 0..3) ---- */
  addi t0, a0, 0            /* X row 0 */
  li t1, 1024
  add t1, a0, t1            /* B row 0 */
  li t3, 4
  addi t2, t6, 0            /* A  [0x000,0x020) = [x0,x1] pairs */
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

  /* ---- staging, row group 1 (rows 4..7): windows 0x080..0x100 ---- */
  addi t0, a0, 16           /* X row 4 */
  li t1, 1040
  add t1, a0, t1            /* B row 4 */
  addi t2, t6, 128          /* A = [x0,x0] pairs */
  li t3, 4
3:
  lhu t4, 0(t0)
  slli t4, t4, 16
  sw t4, 0(t2)
  sw t4, 4(t2)              /* same x0 in the odd lane */
  addi t0, t0, 4
  addi t2, t2, 8
  addi t3, t3, -1
  bne t3, x0, 3b
  addi t2, t6, 160          /* B1 = [c,s] pairs */
  li t3, 4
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
  addi t0, a0, 0            /* X row 0 */
  li t1, 1024
  add t1, a0, t1            /* B row 0 */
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
  xor t4, t4, t5            /* exact negation of widen(s) */
  sw t4, 0(t2)
  lhu t4, 0(t1)
  slli t4, t4, 16
  sw t4, 4(t2)
  addi t1, t1, 4
  addi t2, t2, 8
  addi t3, t3, -1
  bne t3, x0, 6b
  addi t0, a0, 16           /* X row 4 */
  li t1, 1040
  add t1, a0, t1            /* B row 4 */
  addi t2, t6, 192          /* A2 = [x1,x1] pairs (rows 4..7) */
  li t3, 4
7:
  lhu t4, 2(t0)
  slli t4, t4, 16
  sw t4, 0(t2)
  sw t4, 4(t2)              /* same x1 in the odd lane */
  addi t0, t0, 4
  addi t2, t2, 8
  addi t3, t3, -1
  bne t3, x0, 7b
  addi t2, t6, 224          /* B2 = [-s,c] pairs (rows 4..7) */
  li t3, 4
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

  /* ---- row group 0: R = A*B1 + A2*B2 is [x0*c + (-x1)*s, x1*s + x0*c] interleaved ---- */
  vsetivli zero, 8, e32, m2, ta, ma
  addi t2, t6, 0
  vle32.v v4, (t2)
  addi t2, t6, 32
  vle32.v v6, (t2)
  addi t2, t6, 64
  vle32.v v8, (t2)
  addi t2, t6, 96
  vle32.v v12, (t2)
  vfmul.vv v16, v4, v6      /* P = [x0*c, x1*s] */
  vfmul.vv v20, v8, v12     /* Q = [-x1*s, x0*c] */
  vfadd.vv v24, v16, v20    /* R = [x0*c - x1*s, x1*s + x0*c] */
  vsetivli zero, 8, e16, m1, ta, ma
  vfncvtbf16.f.f.w v16, v24 /* interleaved BF16 result */
  li t2, 2048
  add t2, a0, t2            /* Y + 0 */
  vse16.v v16, (t2)

  /* ---- row group 1 (rows 4..7), output at Y + 16 ---- */
  vsetivli zero, 8, e32, m2, ta, ma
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
  vsetivli zero, 8, e16, m1, ta, ma
  vfncvtbf16.f.f.w v16, v24
  li t2, 2048
  add t2, a0, t2
  addi t2, t2, 16
  vse16.v v16, (t2)

  CN_MFE_SUBMIT 2
  CN_WAIT 2
  CN_SIGNAL_PHASE 1
  CN_TASK_RET

  .size rope, . - rope

/* The family link scripts keep ENTRY(_start); _start is a symbol alias at offset 0. */
  .globl _start
  .set _start, rope
