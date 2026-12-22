/* Ex5 (cu_n4_matmul_add_matmul): Single-Task 2-phase 4-chain matmul + RVV Add + scalar transpose
 * + matmul under cn_cu_setup_policy/v4.
 *
 * Frame map (Plan §5.2 & cu_exec_v4.json, live = 10,304 B, reserved = 11,264 B):
 *   A 0:1024 ([32,16] K-major), B 1024:2048 (B0 1024:1024, B1 2048:1024),
 *   D 3072:1024 (D0 3072:512, D1 3584:512), W 4096:2048 (W0 4096:1024, W1 5120:1024),
 *   Y 6144:1024 (Y0 6144:512, Y1 6656:512),
 *   C scratch 7168:1024 (C0 7168:512, C1 7680:512, L1-only),
 *   T scratch 8192:1024 (T0 8192:512, T1 8704:512, L1-only),
 *   TK scratch 9216:1024 ([32,16] K-major transpose of T, L1-only),
 *   wide scratch 10240:64 (two 32 B FP32 ping-pong stripes for live sw -> vle32.v widening).
 *
 * Computes:
 *   1. Phase 0 (Chains 0, 1): C_b = N(M(A, B_b)), 16,384 MACs/ctx, drained to C, CN_WAIT 5/6
 *      (does NOT trigger MATRIX_LAST_USE; final_phase == 1).
 *   2. In-Task Mixed-Widening RVV Add (32 iters x 2 stripes = 64 x 8 = 512 elems):
 *      - C widened in-register via vle16.v -> vzext.vf2 -> vsll.vi 16 (repair_p1_02),
 *      - D widened via lhu -> slli 16 -> sw into wide[0:32]/[32:64] -> vle32.v (Plan §4.2 sw->vle32.v),
 *      - T_b = N(fadd_RNE(W(C_b), W(D_b))) stored to T via vse16.v.
 *   3. In-Task 2-Block Scalar Transpose (Plan §5.3):
 *      src = 8192 + 512*b + 32*m + 2*n -> dst = 9216 + 32*k + 2*m (k = 16*b + n),
 *      exercising vse16.v -> lhu and sh -> vle16.v in the same real window.
 *   4. Phase 1 (Chains 2, 3): fresh 2-VME phase grant, shared-TK dual-chain matmul
 *      Y_b = N(M(T, W_b)), 16,384 MACs/ctx (32,768 total), drained to Y, CN_WAIT 8/9
 *      (sole MATRIX_LAST_USE trigger).
 *   5. Single outbound MOVE Y 6144:1024 -> L2 Y, CN_WAIT 10, OUTPUT_READY, TASK_RET.
 */
#include "cu_n4_common.inc"

.macro EX5_STEP_ODD mac0_row, mac1_row
  CU_V4_LOAD_TK2 t0,v8,v12
  CU_V4_LOAD_TK2 t1,v16,v20
  CU_V4_SELECT \mac0_row
  VTFMM_ALT 0,10,18
  CU_V4_LOAD_TK2 a1,v24,v28
  CU_V4_SELECT \mac1_row
  VTFMM_ALT 0,10,26
.endm

.macro EX5_STEP_EVEN mac0_row, mac1_row
  CU_V4_LOAD_TK2 t0,v10,v14
  CU_V4_LOAD_TK2 t1,v18,v22
  CU_V4_SELECT \mac0_row
  VTFMM_ALT 0,8,16
  CU_V4_LOAD_TK2 a1,v26,v30
  CU_V4_SELECT \mac1_row
  VTFMM_ALT 0,8,24
.endm

/* Shared-left dual-chain 16-TK2-pair matmul body (16,384 MACs, left read once = 1,024 B). */
.macro EX5_DUAL_MATMUL_BODY left_off, right0_off, right1_off, mac0_row, mac1_row
  CU_V4_ADD_A0 t0,\left_off
  CU_V4_ADD_A0 t1,\right0_off
  CU_V4_ADD_A0 a1,\right1_off

  CU_V4_LOAD_TK2 t0,v8,v12
  CU_V4_LOAD_TK2 t1,v16,v20
  CU_V4_SELECT \mac0_row
  VTFMM_ALT 0,8,16
  CU_V4_LOAD_TK2 a1,v24,v28
  CU_V4_SELECT \mac1_row
  VTFMM_ALT 0,8,24

  CU_V4_LOAD_TK2 t0,v10,v14
  CU_V4_LOAD_TK2 t1,v18,v22
  CU_V4_LOAD_TK2 a1,v26,v30

  li t3,7
.Lk_ex5_\@:
  EX5_STEP_ODD \mac0_row,\mac1_row
  EX5_STEP_EVEN \mac0_row,\mac1_row
  addi t3,t3,-1
  bne t3,x0,.Lk_ex5_\@

  CU_V4_SELECT \mac0_row
  VTFMM_ALT 0,10,18
  CU_V4_SELECT \mac1_row
  VTFMM_ALT 0,10,26
.endm

/* One 8-element mixed-widening Add stripe: D via scalar sw->wide->vle32.v, C via vzext+vsll. */
.macro EX5_ADD_STRIPE wide_reg
  .irp lane,0,1,2,3,4,5,6,7
    lhu t4,2*\lane(t1)
    slli t4,t4,16
    sw t4,4*\lane(\wide_reg)
  .endr
  vsetivli zero,8,e16,m1,ta,ma
  vle16.v v0,(t0)
  vsetivli zero,8,e32,m2,ta,ma
  vzext.vf2 v2,v0
  vsll.vi v2,v2,16
  vle32.v v4,(\wide_reg)
  vfadd.vv v6,v2,v4
  vsetivli zero,8,e16,m1,ta,ma
  vfncvtbf16.f.f.w v10,v6
  vse16.v v10,(t2)
  addi t0,t0,16
  addi t1,t1,16
  addi t2,t2,16
.endm

CU_V4_ENTRY cu_n4_matmul_add_matmul
  /* Inbound MOVEs A, B, D, W (respecting 1-read-MOVE credit/ctx), then release external inputs. */
  CU_V4_MOVE_SYNC 0
  CU_V4_MOVE_SYNC 1
  CU_V4_MOVE_SYNC 2
  CU_V4_MOVE_SYNC 3
  CN_SIGNAL_PHASE 0

  /* Phase 0 / Stage 1: A[16,32] @ B[32,32] -> C[16,32] (7168:1024, L1-only). */
  CU_V4_OPEN_DUAL_CHAINS 4,5,6,0,1
  EX5_DUAL_MATMUL_BODY 0,1024,2048,2,3
  CU_V4_DRAIN_CHAIN 0,4,7168
  CU_V4_DRAIN_CHAIN 1,5,7680
  CN_WAIT 5
  CN_WAIT 6

  /* In-Task RVV Add: T[8192:1024] = N(fadd_RNE(W(C[7168:1024]), W(D[3072:1024]))). */
  CU_V4_ADD_A0 t0,7168
  CU_V4_ADD_A0 t1,3072
  CU_V4_ADD_A0 t2,8192
  CU_V4_ADD_A0 a2,10240
  CU_V4_ADD_A0 a3,10272
  li t3,32
.Ladd_ex5:
  EX5_ADD_STRIPE a2
  EX5_ADD_STRIPE a3
  addi t3,t3,-1
  bne t3,x0,.Ladd_ex5

  /* In-Task 2-Block Scalar Transpose: T[8192:1024] -> TK[9216:1024]. */
  .irp blk,0,1
    CU_V4_ADD_A0 t0,(8192+512*\blk)
    CU_V4_ADD_A0 t1,(9216+512*\blk)
    li t3,16
.Ltr_ex5_\blk:
    .irp col,0,1,2,3,4,5,6,7,8,9,10,11,12,13,14,15
      lhu t4,2*\col(t0)
      sh t4,32*\col(t1)
    .endr
    addi t0,t0,32
    addi t1,t1,2
    addi t3,t3,-1
    bne t3,x0,.Ltr_ex5_\blk
  .endr

  /* Phase 1 / Stage 2: fresh 2-VME grant, TK[32,16] @ W[32,32] -> Y[16,32] (6144:1024). */
  CU_V4_OPEN_DUAL_CHAINS 7,8,9,6,7
  EX5_DUAL_MATMUL_BODY 9216,4096,5120,8,9
  CU_V4_DRAIN_CHAIN 2,10,6144
  CU_V4_DRAIN_CHAIN 3,11,6656
  CN_WAIT 8
  CN_WAIT 9

  CU_V4_FINISH 10
