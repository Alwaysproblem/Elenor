/* K-RVV-ADD / rvv_fadd_stream: BF16 elementwise add stream, N=384 (T011 Phase A).
 *
 * Equation (derived from sealed K-RVV-ADD registry row, identical to rvv_add):
 *   Y[i] = narrow_rne(X[i] + B[i])
 *
 * Structure: 6 deterministic batches of 64 elements (8 x e32,m2 vectors per batch = 48 vfadd.vv /
 * 96 FALU uops total). Each batch loads 8 X vectors (v0,v2,...,v14) and 8 B vectors (v16,v18,...,v30)
 * filling all 32 VRF registers, executes 8 consecutive independent vfadd.vv (16 FALU uops) with no
 * load or store between them, then narrows (8 x vfncvtbf16.f.f.w) and stores (8 x vse16.v). No
 * software pipelining across batches.
 *
 * Launch state: a0 = per-Context Frame base; text shared across Contexts (no absolute data, no
 * stack). Frame map (ins-then-outs, 1024-byte stripes):
 *   in0 X +0x000 (768 B), in1 B +0x400 (768 B), out Y +0x800 (768 B), scratch +0xC00 (3072 B).
 *
 * Scratch (3072 B: two disjoint 1536-byte FP32 windows, written once by the scalar staging loops
 * before phase 0 and read once by vector loads after phase 0 — zero same-address LSU reuse):
 *   window 0 [0x000,0x600): widen(X[0:384]) as 384 FP32 words -> 48 vle32.v;
 *   window 1 [0x600,0xC00): widen(B[0:384]) as 384 FP32 words -> 48 vle32.v.
 *
 * Helper chain: mfe_submit/wait 0 (X), mfe_submit/wait 1 (B), scalar staging of X and B,
 * signal_phase 0 (input_released), 6-batch compute/narrow/store loop, mfe_submit/wait 2 (Y),
 * signal_phase 1 (output_ready), task_ret 0 (last instruction).
 *
 * Clobbers: t0, t1, t2, t3, t4, v0..v31.
 */
#include "cn_csrs.inc"
#include "c049_rvv.inc"

  .section .text._start,"ax",@progbits
  .option norvc
  .globl rvv_fadd_stream
  .type rvv_fadd_stream, @function
rvv_fadd_stream:

  /* input moves: descriptor 0 (X, l2_to_frame, 768 B) and descriptor 1 (B, l2_to_frame, 768 B) */
  CN_MFE_SUBMIT 0
  CN_WAIT 0
  CN_MFE_SUBMIT 1
  CN_WAIT 1

  addi t0, a0, 0            /* X */
  li t1, 1024
  add t1, a0, t1            /* B */
  li t2, 3072
  add t2, a0, t2            /* scratch window 0: widen(X) [0x000, 0x600) */

  /* consume X into window 0: scratch[4i] = widen(X[i]) (exact bit expansion, no flags) */
  li t3, 384
1:
  lhu t4, 0(t0)
  slli t4, t4, 16
  sw t4, 0(t2)
  addi t0, t0, 2
  addi t2, t2, 4
  addi t3, t3, -1
  bne t3, x0, 1b

  /* consume B into window 1 (disjoint): scratch[1536+4i] = widen(B[i]) [0x600, 0xC00) */
  li t3, 384
2:
  lhu t4, 0(t1)
  slli t4, t4, 16
  sw t4, 0(t2)
  addi t1, t1, 2
  addi t2, t2, 4
  addi t3, t3, -1
  bne t3, x0, 2b

  CN_SIGNAL_PHASE 0         /* input_released: no X/B Frame byte is read after this */

  /* batch cursors: t0 = scratch X (+3072), t1 = scratch B (+4608), t2 = Y (+2048) */
  li t0, 3072
  add t0, a0, t0
  li t1, 4608
  add t1, a0, t1
  li t2, 2048
  add t2, a0, t2

  /* 6 batches x 64 elements: load batch -> compute batch -> narrow -> store */
  li t3, 6
3:
  vsetivli zero, 8, e32, m2, ta, ma

  /* load all 16 e32,m2 vectors (32 VRF registers: 8 X pairs in v0..v14, 8 B pairs in v16..v30) */
  vle32.v v0, (t0)
  addi t0, t0, 32
  vle32.v v16, (t1)
  addi t1, t1, 32
  vle32.v v2, (t0)
  addi t0, t0, 32
  vle32.v v18, (t1)
  addi t1, t1, 32
  vle32.v v4, (t0)
  addi t0, t0, 32
  vle32.v v20, (t1)
  addi t1, t1, 32
  vle32.v v6, (t0)
  addi t0, t0, 32
  vle32.v v22, (t1)
  addi t1, t1, 32
  vle32.v v8, (t0)
  addi t0, t0, 32
  vle32.v v24, (t1)
  addi t1, t1, 32
  vle32.v v10, (t0)
  addi t0, t0, 32
  vle32.v v26, (t1)
  addi t1, t1, 32
  vle32.v v12, (t0)
  addi t0, t0, 32
  vle32.v v28, (t1)
  addi t1, t1, 32
  vle32.v v14, (t0)
  addi t0, t0, 32
  vle32.v v30, (t1)
  addi t1, t1, 32

  /* uninterrupted independent FP32 add burst: 8 x e32,m2 vfadd.vv = 16 FALU uops */
  vfadd.vv v0, v0, v16
  vfadd.vv v2, v2, v18
  vfadd.vv v4, v4, v20
  vfadd.vv v6, v6, v22
  vfadd.vv v8, v8, v24
  vfadd.vv v10, v10, v26
  vfadd.vv v12, v12, v28
  vfadd.vv v14, v14, v30

  /* explicit RNE narrow to BF16 (e16,m1), then store 8 x 16 B = 128 B */
  vsetivli zero, 8, e16, m1, ta, ma
  vfncvtbf16.f.f.w v16, v0
  vfncvtbf16.f.f.w v17, v2
  vfncvtbf16.f.f.w v18, v4
  vfncvtbf16.f.f.w v19, v6
  vfncvtbf16.f.f.w v20, v8
  vfncvtbf16.f.f.w v21, v10
  vfncvtbf16.f.f.w v22, v12
  vfncvtbf16.f.f.w v23, v14

  vse16.v v16, (t2)
  addi t2, t2, 16
  vse16.v v17, (t2)
  addi t2, t2, 16
  vse16.v v18, (t2)
  addi t2, t2, 16
  vse16.v v19, (t2)
  addi t2, t2, 16
  vse16.v v20, (t2)
  addi t2, t2, 16
  vse16.v v21, (t2)
  addi t2, t2, 16
  vse16.v v22, (t2)
  addi t2, t2, 16
  vse16.v v23, (t2)
  addi t2, t2, 16

  addi t3, t3, -1
  bne t3, x0, 3b

  /* output move: descriptor 2 (Y, frame_to_l2, exact 768 B), then output_ready and retirement */
  CN_MFE_SUBMIT 2
  CN_WAIT 2
  CN_SIGNAL_PHASE 1
  CN_TASK_RET

  .size rvv_fadd_stream, . - rvv_fadd_stream

/* The family link scripts keep ENTRY(_start); _start is a symbol alias at offset 0. */
  .globl _start
  .set _start, rvv_fadd_stream
