/* Independent RVV FP32 / BF16 narrowing & VME `vtfmm.alt.tvv` Spike cross-check ELF (C047 / W7-02).
 *
 * Executed on the unmodified pinned `SpikeSimulator` (`riscv-isa-sim@93a10ae6` + CoralNPU patches)
 * to cross-verify EVERY semantic subset where pinned Spike and our pure-integer bitwise oracle
 * agree bit-for-bit, AND to record the live KD-01 raw-Spike `±Inf` vs normative `max-normal`
 * divergence as a diagnostic column (never relaxing normative comparison).
 *
 * Output layout at DTCM 0x00010100 (16 x uint32_t = 64 bytes):
 *   [0]  vfncvtbf16.f.f.w RNE lanes 0..1 packed u32: (0x3f82 << 16) | 0x3f80 = 0x3f823f80
 *   [1]  vfncvtbf16.f.f.w RNE lanes 2..3 packed u32: (0x7fc0 << 16) | 0x7f80 = 0x7fc07f80
 *   [2]  vfncvtbf16.f.f.w fflags: NV|OF|NX = 0x00000015
 *   [3]  vfwmaccbf16.vv lane 0 (1.0 + 2.0*3.0): 0x40e00000
 *   [4]  vfwmaccbf16.vv lane 1 (1.0 + 2^-12*2^-12 RNE tie-even): 0x3f800000
 *   [5]  vfwmaccbf16.vv fflags: NX = 0x00000001
 *   [6]  vfadd.vv lane 0 (1.0 + 2^-24 RNE): 0x3f800000
 *   [7]  vfdiv.vv lane 0 (1.0 / 0.0 -> +Inf): 0x7f800000
 *   [8]  vfdiv.vv fflags (DZ=0x08): 0x00000008
 *   [9]  vtfmm.alt.tvv TK=2 mul_two_lane_sum (1*2 + 3*1): 0x40a00000
 *   [10] vtfmm.alt.tvv TK=2 jam_large_exponent_gap (2^20 + 2^-40): 0x49800001
 *   [11] vtfmm.alt.tvv TK=1 rod_vs_rne (0x3f800003 + 2^-24 -> 0x3f800003): 0x3f800003
 *   [12] vtfmm.alt.tvv TK=2 mul_overflow_two_lane_sum (BF16_max*1 + BF16_max*1 -> +Inf): 0x7f800000
 *   [13] vtfmm.alt.tvv mul_overflow fflags (OF=0x04): 0x00000004
 *   [14] KD-01 diagnostic raw Spike output on acc_overflow_to_max_normal (raw Spike=+Inf 0x7f800000;
 *        normative Coral Nexus profile=max-normal 0x7f7fffff)
 *   [15] KD-01 raw Spike fflags (OF=0x04): 0x00000004
 */
.section .text._start,"ax",@progbits
.option push
.option norelax
.globl _start
_start:
  li s0, 0x00010100
  li t0, 0x00010200
  li t3, 0x00010300

  /* Enable mstatus.MS = Clean (2 << 29), FS = Initial, VS = Initial */
  li t1, 0x40002200
  csrs mstatus, t1

  /* --- 1. vfncvtbf16.f.f.w RNE (NAR-01, full IEEE flags) --- */
  li a0, 0x3f808000          /* 1 + 2^-8 -> tie-to-even 0x3f80, NX */
  sw a0, 0(t0)
  li a0, 0x3f818000          /* odd tie -> 0x3f82, NX */
  sw a0, 4(t0)
  li a0, 0x7f7fffff          /* FP32 max -> +Inf 0x7f80, OF|NX */
  sw a0, 8(t0)
  li a0, 0x7f800001          /* sNaN -> canonical qNaN 0x7fc0, NV */
  sw a0, 12(t0)
  csrw fcsr, zero
  vsetivli zero, 4, e16, m1, ta, ma
  vle32.v v2, (t0)
  vfncvtbf16.f.f.w v4, v2
  vse16.v v4, (s0)           /* writes [0] and [1] */
  csrr a1, fflags
  sw a1, 8(s0)               /* [2] = 0x15 */

  /* --- 2. vfwmaccbf16.vv (RVV BF16 widening FMA, full IEEE flags) --- */
  /* lane0: acc=1.0, a=2.0(0x4000), b=3.0(0x4040) -> 7.0 (0x40e00000)
     lane1: acc=1.0, a=2^-12(0x3980), b=2^-12(0x3980) -> 1+2^-24 RNE -> 0x3f800000, NX */
  li a0, 0x3f800000
  sw a0, 32(t0)
  sw a0, 36(t0)
  sw a0, 40(t0)
  sw a0, 44(t0)
  li a0, 0x39804000          /* lane0=0x4000, lane1=0x3980 */
  sw a0, 48(t0)
  sw zero, 52(t0)
  li a0, 0x39804040          /* lane0=0x4040, lane1=0x3980 */
  sw a0, 56(t0)
  sw zero, 60(t0)
  csrw fcsr, zero
  vsetivli zero, 4, e32, m1, ta, ma
  addi t1, t0, 32
  vle32.v v8, (t1)
  vsetivli zero, 4, e16, m1, ta, ma
  addi t1, t0, 48
  vle16.v v10, (t1)
  addi t1, t0, 56
  vle16.v v12, (t1)
  vfwmaccbf16.vv v8, v10, v12
  vsetivli zero, 4, e32, m1, ta, ma
  addi t2, t0, 64
  vse32.v v8, (t2)
  lw a2, 64(t0)
  sw a2, 12(s0)              /* [3] = 0x40e00000 */
  lw a2, 68(t0)
  sw a2, 16(s0)              /* [4] = 0x3f800000 */
  csrr a3, fflags
  sw a3, 20(s0)              /* [5] = 0x01 */

  /* --- 3. RVV FP32 vfadd.vv & vfdiv.vv --- */
  li a0, 0x3f800000          /* 1.0 */
  sw a0, 96(t0)
  li a0, 0x33800000          /* 2^-24 */
  sw a0, 112(t0)
  sw zero, 128(t0)           /* 0.0 */
  csrw fcsr, zero
  vsetivli zero, 1, e32, m1, ta, ma
  addi t1, t0, 96
  vle32.v v2, (t1)
  addi t1, t0, 112
  vle32.v v3, (t1)
  vfadd.vv v4, v2, v3
  addi t2, t0, 144
  vse32.v v4, (t2)
  lw a2, 144(t0)
  sw a2, 24(s0)              /* [6] = 0x3f800000 */

  csrw fcsr, zero
  addi t1, t0, 128
  vle32.v v5, (t1)
  vfdiv.vv v6, v2, v5        /* 1.0 / 0.0 -> +Inf, DZ */
  vse32.v v6, (t2)
  lw a2, 144(t0)
  sw a2, 28(s0)              /* [7] = 0x7f800000 */
  csrr a3, fflags
  sw a3, 32(s0)              /* [8] = 0x08 */

  /* --- 4. VME vtfmm.alt.tvv Call A: mul_two_lane_sum (1*2 + 3*1 = 5.0 -> 0x40a00000) --- */
  li t1, 16417
  li t2, 210
  .insn r 0b1010111, 0b111, 0b1000010, x0, t1, t2
  li a1, 16
  .insn r 0b1010111, 0b111, 0b1000100, t6, a1, x0
  .word 0x43e06057           /* vtzero mt0 */

  li a2, 0x3f80
  sh a2, 0(t3)               /* A k0 = 1.0 */
  li a2, 0x4040
  sh a2, 32(t3)              /* A k1 = 3.0 */
  li a2, 0x4000
  sh a2, 64(t3)              /* B k0 = 2.0 */
  li a2, 0x3f80
  sh a2, 96(t3)              /* B k1 = 1.0 */

  li t1, 16450               /* BF16-MAC-TK2 */
  li t2, 457
  .insn r 0b1010111, 0b111, 0b1000010, x0, t1, t2
  li a1, 16
  .insn r 0b1010111, 0b111, 0b1000100, t6, a1, x0
  vle16.v v8, (t3)
  addi t4, t3, 32
  vle16.v v12, (t4)
  addi t4, t3, 64
  vle16.v v16, (t4)
  addi t4, t3, 96
  vle16.v v20, (t4)
  csrw fflags, zero
  .word 0xf28810f7           /* vtfmm.alt.tvv mt0, v8, v16 */

  li t1, 16417
  li t2, 210
  .insn r 0b1010111, 0b111, 0b1000010, x0, t1, t2
  li a1, 16
  .insn r 0b1010111, 0b111, 0b1000100, t6, a1, x0
  li a0, 0
  .word 0x43f56257           /* vtmv.v.t v4, a0 */
  addi t5, t0, 192
  vse32.v v4, (t5)
  lw a2, 192(t0)
  sw a2, 36(s0)              /* [9] = 0x40a00000 */

  /* --- 5. VME vtfmm.alt.tvv Call B: jam_large_exponent_gap (2^20 + 2^-40 -> 0x49800001) --- */
  .word 0x43e06057           /* vtzero mt0 */
  li a2, 0x4980              /* 2^20 */
  sh a2, 0(t3)
  li a2, 0x3580              /* 2^-20 */
  sh a2, 32(t3)
  li a2, 0x3f80              /* 1.0 */
  sh a2, 64(t3)
  li a2, 0x3580              /* 2^-20 */
  sh a2, 96(t3)

  li t1, 16450
  li t2, 457
  .insn r 0b1010111, 0b111, 0b1000010, x0, t1, t2
  li a1, 16
  .insn r 0b1010111, 0b111, 0b1000100, t6, a1, x0
  vle16.v v8, (t3)
  addi t4, t3, 32
  vle16.v v12, (t4)
  addi t4, t3, 64
  vle16.v v16, (t4)
  addi t4, t3, 96
  vle16.v v20, (t4)
  .word 0xf28810f7

  li t1, 16417
  li t2, 210
  .insn r 0b1010111, 0b111, 0b1000010, x0, t1, t2
  li a1, 16
  .insn r 0b1010111, 0b111, 0b1000100, t6, a1, x0
  li a0, 0
  .word 0x43f56257
  vse32.v v4, (t5)
  lw a2, 192(t0)
  sw a2, 40(s0)              /* [10] = 0x49800001 */

  /* --- 6. VME vtfmm.alt.tvv Call C: rod_vs_rne (0x3f800003 + 2^-24 -> 0x3f800003, not 0x3f800004) --- */
  li a2, 0x3f800003
  sw a2, 192(t0)
  vle32.v v4, (t5)
  li a0, 0
  .word 0x5e456057           /* vtmv.t.v a0, v4 */

  li a2, 0x3980              /* 2^-12 */
  sh a2, 0(t3)
  sh a2, 64(t3)
  li t1, 16418               /* BF16-MAC-TK1 */
  li t2, 457
  .insn r 0b1010111, 0b111, 0b1000010, x0, t1, t2
  li a1, 16
  .insn r 0b1010111, 0b111, 0b1000100, t6, a1, x0
  vle16.v v8, (t3)
  addi t4, t3, 64
  vle16.v v16, (t4)
  .word 0xf28810f7

  li t1, 16417
  li t2, 210
  .insn r 0b1010111, 0b111, 0b1000010, x0, t1, t2
  li a1, 16
  .insn r 0b1010111, 0b111, 0b1000100, t6, a1, x0
  li a0, 0
  .word 0x43f56257
  vse32.v v4, (t5)
  lw a2, 192(t0)
  sw a2, 44(s0)              /* [11] = 0x3f800003 */

  /* --- 7. VME vtfmm.alt.tvv Call D: mul_overflow_two_lane_sum -> +Inf (0x7f800000), OF=4 --- */
  .word 0x43e06057           /* vtzero mt0 */
  li a2, 0x7f7f              /* BF16 max */
  sh a2, 0(t3)
  sh a2, 32(t3)
  li a2, 0x3f80              /* 1.0 */
  sh a2, 64(t3)
  sh a2, 96(t3)

  li t1, 16450
  li t2, 457
  .insn r 0b1010111, 0b111, 0b1000010, x0, t1, t2
  li a1, 16
  .insn r 0b1010111, 0b111, 0b1000100, t6, a1, x0
  vle16.v v8, (t3)
  addi t4, t3, 32
  vle16.v v12, (t4)
  addi t4, t3, 64
  vle16.v v16, (t4)
  addi t4, t3, 96
  vle16.v v20, (t4)
  csrw fflags, zero
  .word 0xf28810f7
  csrr s1, fflags

  li t1, 16417
  li t2, 210
  .insn r 0b1010111, 0b111, 0b1000010, x0, t1, t2
  li a1, 16
  .insn r 0b1010111, 0b111, 0b1000100, t6, a1, x0
  li a0, 0
  .word 0x43f56257
  vse32.v v4, (t5)
  lw a2, 192(t0)
  sw a2, 48(s0)              /* [12] = 0x7f800000 */
  sw s1, 52(s0)              /* [13] = 0x00000004 */

  /* --- 8. LIVE KD-01 diagnostic: acc=0x7f7fffff + BF16_max*1.0 (TK=1) ---
   * Raw Spike returns 0x7f800000 (+Inf); normative Coral Nexus profile requires 0x7f7fffff (max-normal). */
  li a2, 0x7f7fffff
  sw a2, 192(t0)
  vle32.v v4, (t5)
  li a0, 0
  .word 0x5e456057           /* vtmv.t.v a0, v4 */

  li a2, 0x7f7f
  sh a2, 0(t3)
  li a2, 0x3f80
  sh a2, 64(t3)
  li t1, 16418
  li t2, 457
  .insn r 0b1010111, 0b111, 0b1000010, x0, t1, t2
  li a1, 16
  .insn r 0b1010111, 0b111, 0b1000100, t6, a1, x0
  vle16.v v8, (t3)
  addi t4, t3, 64
  vle16.v v16, (t4)
  csrw fflags, zero
  .word 0xf28810f7
  csrr s2, fflags

  li t1, 16417
  li t2, 210
  .insn r 0b1010111, 0b111, 0b1000010, x0, t1, t2
  li a1, 16
  .insn r 0b1010111, 0b111, 0b1000100, t6, a1, x0
  li a0, 0
  .word 0x43f56257
  vse32.v v4, (t5)
  lw a2, 192(t0)
  sw a2, 56(s0)              /* [14] = 0x7f800000 (raw Spike KD-01 diagnostic) */
  sw s2, 60(s0)              /* [15] = 0x00000004 (OF) */

  ebreak
.option pop
