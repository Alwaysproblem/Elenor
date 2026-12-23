/* V4-22 1-slot 3-block rotating PRELOAD pipeline kernel for N == 1 (ZERO 0x7da CU_SELECT).
 * Disambiguates dual-AM chains C0(b0), C1(b1), C2(b0) purely by disjoint (phase, step, PC)
 * windows __cn_op_begin_0..8 / __cn_op_end_0..8 (P1-04 · CU-04).
 * Frame layout (8192 B, 1024 B stripe-rounded):
 *   A buffer [0, 3072):    half 0 = 0:1024 (A0, reused by A2), half 1 = 1024:1024 (A1)
 *   B buffer [3072, 6144): half 0 = 3072:1024 (B0, reused by B2), half 1 = 4096:1024 (B1)
 *   Y buffer [6144, 7680): half 0 = 6144:512 (Y0, reused by Y2), half 1 = 6656:512 (Y1) */
#include "cu_v4_pipe3.inc"

CU_P3_ENTRY cu_v4_pipe3_s1_n1
  CU_P3_SUBMIT 0
  CN_WAIT 0
  CU_P3_SUBMIT 1
  CN_WAIT 1
  CU_P3_SUBMIT 2
  CN_WAIT 2

  CU_P3_SUBMIT 3
  CU_P3_SUBMIT 6
  CU_P3_ACC_MODE
__cn_op_begin_0:
  VTZERO 0
__cn_op_end_0:
__cn_op_begin_3:
  VTZERO 0
__cn_op_end_3:

  /* Preload B0 and A0 (zero redundant vsetivli, zero NOPs), overlapping A1@1024 inbound
   * MFE; then wait A1 and launch A2@0 (WAR-guarded by A0 last_reader_close -> Control A)
   * to overlap the C0 MAC burst (AT-05 inbound MFE vs MAC). After B1 finishes, launch
   * B2@3072 (disjoint half 0) before Stage-1 C1 preload (A1@1024, B1@4096) so B2 inbound
   * MFE overlaps C1 L1 reads (AT-05a L1 on N=1) and wait B2 strictly before Stage 2. */
  mv s0,a0
  CU_P3_ADD_A0 s1,3072
  CN_VSET_E16_M2 16
  li t3,16
__cn_load_b_begin_0:
.Lc0_preload_b:
  vle16.v v16,(s1)
  addi s1,s1,32
  vle16.v v20,(s1)
  addi s1,s1,32
  addi t3,t3,-1
  bne t3,x0,.Lc0_preload_b
__cn_load_b_end_0:

  CU_P3_SUBMIT 4
  li t3,16
.Lc0_preload_a:
__cn_load_a_begin_0:
  vle16.v v8,(s0)
  addi s0,s0,32
  vle16.v v12,(s0)
__cn_load_a_end_0:
  addi s0,s0,32
  addi t3,t3,-1
  bne t3,x0,.Lc0_preload_a

  CN_WAIT 4
  CU_P3_SUBMIT 7

  CU_P3_TK2_MODE 16
  li t3,16
.Lc0_mac:
__cn_op_begin_1:
  VTFMM_ALT 0,8,16
__cn_op_end_1:
  addi t3,t3,-1
  bne t3,x0,.Lc0_mac

  CN_WAIT 7
  CU_P3_SUBMIT 5
  CN_WAIT 5
  CU_P3_SUBMIT 8

  /* Stage 1 (VME_Cluster_Scheduler_v0.1.md §4): preload C1 (A1@1024, B1@4096) into G1 before
   * .Lpipe_loop so G1 is 100% READY and L(C1) never contends with L(C2) in u_vec_bridge. */
  CU_P3_ADD_A0 s0,1024
  CU_P3_ADD_A0 s1,4096
  CN_VSET_E16_M2 16
  li t3,16
.Lc1_preload:
__cn_load_a_begin_1:
  vle16.v v8,(s0)
  addi s0,s0,32
  vle16.v v12,(s0)
__cn_load_a_end_1:
  addi s0,s0,32
__cn_load_b_begin_1:
  vle16.v v16,(s1)
  addi s1,s1,32
  vle16.v v20,(s1)
__cn_load_b_end_1:
  addi s1,s1,32
  addi t3,t3,-1
  bne t3,x0,.Lc1_preload
  CN_WAIT 8
  CN_SIGNAL_PHASE 0

  /* Stage 2 3-way pipeline loop (16 iters, zero configCapable ops between L(C2) and M(C1)):
   *   D(C0 on AM0): VTMV_V_T 24,RX_T0 -> v24..v27 -> v28 -> Y0@6144
   *   L(C2 into freed fg0): v0,v4 (A2) and v18,v22 (B2)
   *   M(C1 on AM1 from ready fg1): VTFMM_ALT 0,8,16 */
  mv s2,a0
  CU_P3_ADD_A0 s3,3072
  CU_P3_ADD_A0 t1,6144
  li t0,0
  li t3,16
.Lpipe_loop:
  CU_P3_ACC_MODE
__cn_op_begin_2:
  VTMV_V_T 24,RX_T0
__cn_op_end_2:
  CN_VSET_E16_M2 16
  CU_P3_TK2_MODE 16
__cn_load_a_begin_2:
  vle16.v v0,(s2)
  addi s2,s2,32
  vle16.v v4,(s2)
__cn_load_a_end_2:
  addi s2,s2,32
__cn_load_b_begin_2:
  vle16.v v18,(s3)
  addi s3,s3,32
  vle16.v v22,(s3)
__cn_load_b_end_2:
  addi s3,s3,32
__cn_op_begin_4:
  VTFMM_ALT 0,8,16
__cn_op_end_4:
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v28,v24
  vse16.v v28,(t1)
  addi t1,t1,32
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Lpipe_loop

  /* Close C0 & wait AM0 release, open & seed C2 FIRST, then submit outbound Y0 right before
   * tight M(C2) burst so Y0 frame_read overlaps continuous M(C2). */
  CU_P3_CHAIN_END 0
  CN_WAIT 3
  CU_P3_SUBMIT 9
  CU_P3_ACC_MODE
__cn_op_begin_6:
  VTZERO 0
__cn_op_end_6:
  CU_P3_SUBMIT 10

  CU_P3_TK2_MODE 16
  li t3,16
.Lc2_mac:
__cn_op_begin_7:
  VTFMM_ALT 0,0,18
__cn_op_end_7:
  addi t3,t3,-1
  bne t3,x0,.Lc2_mac

  /* Drain C1 (AM1 -> Y1@6656), close C1 STRICTLY BEFORE WAIT Y0 (Control E). */
  CU_P3_ADD_A0 t1,6656
  li t0,0
  li t3,16
.Lc1_dr:
  CU_P3_ACC_MODE
__cn_op_begin_5:
  VTMV_V_T 24,RX_T0
__cn_op_end_5:
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v28,v24
  vse16.v v28,(t1)
  addi t1,t1,32
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Lc1_dr

  CU_P3_CHAIN_END 1
  CN_WAIT 6
  CN_WAIT 10
  CU_P3_SUBMIT 11

  /* Drain C2 (AM0 -> Y2@6144, reusing Y0's L1 half strictly after WAIT Y0!). */
  CU_P3_ADD_A0 t1,6144
  li t0,0
  li t3,16
.Lc2_dr:
  CU_P3_ACC_MODE
__cn_op_begin_8:
  VTMV_V_T 24,RX_T0
__cn_op_end_8:
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v28,v24
  vse16.v v28,(t1)
  addi t1,t1,32
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Lc2_dr

  CU_P3_CHAIN_END 2
  CN_WAIT 9
  CN_WAIT 11
  CU_P3_SUBMIT 12
  CN_WAIT 12
  CN_SIGNAL_PHASE 1
  CN_TASK_RET
