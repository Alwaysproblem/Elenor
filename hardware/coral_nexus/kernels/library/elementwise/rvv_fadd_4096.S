/* K-RVV-ADD / rvv_fadd_4096: pre-registered rvv_steady workload, N=4096 BF16 elements
 * (cu_prereg.yaml + T011 Phase A long-stream bottleneck attribution).
 *
 * Equation (derived from sealed K-RVV-ADD registry row):
 *   Y[i] = narrow_rne(X[i] + B[i])  for i in 0..4095.
 *
 * Frame map (28,672 B total, fits 2 Contexts under 63,488 B user_spm_per_bank):
 *   in0 X +0 (8192 B), in1 B +8192 (8192 B), out Y +16384 (8192 B),
 *   scratch +24576 (4096 B: window 0 [0..2048) = 512 FP32 X, window 1 [2048..4096) = 512 FP32 B).
 *
 * Structure: 8 disjoint sequential chunks of 512 elements (zero nested loops; 24 flat
 * backward bne loops passing T-56 static audit). Each chunk widens 512 X + 512 B BF16
 * elements into the 4 KiB scratch windows, then runs 8 uninterrupted pure-vector batches
 * of 64 elements (16 vle32.v -> 8 vfadd.vv -> 8 vfncvtbf16.f.f.w -> 8 vse16.v).
 * signal_phase 0 fires after chunk 7's input reads finish, before chunk 7's vector compute.
 */
#include "cn_csrs.inc"
#include "c049_rvv.inc"

.macro RVV_CHUNK idx, signal_last
  /* Scalar widen 512 X elements into scratch window 0 [+24576, +26624). */
  li t2, 24576
  add t2, a0, t2
  li t3, 512
.Lwx_\idx:
  lhu t4, 0(s0)
  slli t4, t4, 16
  sw t4, 0(t2)
  addi s0, s0, 2
  addi t2, t2, 4
  addi t3, t3, -1
  bne t3, x0, .Lwx_\idx

  /* Scalar widen 512 B elements into scratch window 1 [+26624, +28672). */
  li t3, 512
.Lwb_\idx:
  lhu t4, 0(s1)
  slli t4, t4, 16
  sw t4, 0(t2)
  addi s1, s1, 2
  addi t2, t2, 4
  addi t3, t3, -1
  bne t3, x0, .Lwb_\idx

  .if \signal_last
    CN_SIGNAL_PHASE 0
  .endif

  /* Pure-vector compute loop: 8 batches x 64 elements = 512 elements (64 vfadd + 64 vfncvt). */
  li t0, 24576
  add t0, a0, t0
  li t1, 26624
  add t1, a0, t1
  li t3, 8
.Lvec_\idx:
  vsetivli zero, 8, e32, m2, ta, ma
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

  vfadd.vv v0, v0, v16
  vfadd.vv v2, v2, v18
  vfadd.vv v4, v4, v20
  vfadd.vv v6, v6, v22
  vfadd.vv v8, v8, v24
  vfadd.vv v10, v10, v26
  vfadd.vv v12, v12, v28
  vfadd.vv v14, v14, v30

  vsetivli zero, 8, e16, m1, ta, ma
  vfncvtbf16.f.f.w v16, v0
  vfncvtbf16.f.f.w v17, v2
  vfncvtbf16.f.f.w v18, v4
  vfncvtbf16.f.f.w v19, v6
  vfncvtbf16.f.f.w v20, v8
  vfncvtbf16.f.f.w v21, v10
  vfncvtbf16.f.f.w v22, v12
  vfncvtbf16.f.f.w v23, v14

  vse16.v v16, (s2)
  addi s2, s2, 16
  vse16.v v17, (s2)
  addi s2, s2, 16
  vse16.v v18, (s2)
  addi s2, s2, 16
  vse16.v v19, (s2)
  addi s2, s2, 16
  vse16.v v20, (s2)
  addi s2, s2, 16
  vse16.v v21, (s2)
  addi s2, s2, 16
  vse16.v v22, (s2)
  addi s2, s2, 16
  vse16.v v23, (s2)
  addi s2, s2, 16

  addi t3, t3, -1
  bne t3, x0, .Lvec_\idx
.endm

  .section .text._start,"ax",@progbits
  .option norvc
  .globl rvv_fadd_4096
  .type rvv_fadd_4096, @function
rvv_fadd_4096:
  CN_MFE_SUBMIT 0
  CN_WAIT 0
  CN_MFE_SUBMIT 1
  CN_WAIT 1

  addi s0, a0, 0
  li s1, 8192
  add s1, a0, s1
  li s2, 16384
  add s2, a0, s2

  RVV_CHUNK 0, 0
  RVV_CHUNK 1, 0
  RVV_CHUNK 2, 0
  RVV_CHUNK 3, 0
  RVV_CHUNK 4, 0
  RVV_CHUNK 5, 0
  RVV_CHUNK 6, 0
  RVV_CHUNK 7, 1

  CN_MFE_SUBMIT 2
  CN_WAIT 2
  CN_SIGNAL_PHASE 1
  CN_TASK_RET

  .size rvv_fadd_4096, . - rvv_fadd_4096

  .globl _start
  .set _start, rvv_fadd_4096
