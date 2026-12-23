/* V4-22 2-slot 6-chain full-pool 3-block rotating PRELOAD pipeline kernel (N=3 2+1 & N=4 2+2).
 * Follows V4-02 six_chain_full_pool_dyn10 envelope (10 actions, 18 ops, 3 views, 6 chains, 12 locks):
 *   Actions: 0=phase(2), 1=C0(s0,b0), 2=C1(s0,b1), 3=C2(s0,b0), 4=C3(s1,b0), 5=C4(s1,b1), 6=C5(s1,b0),
 *            7=dyn_move A(l2:0,f:0,6144), 8=dyn_move B(l2:0,f:6144,6144), 9=dyn_move Y(l2:0,f:12288,3072).
 * Frame layout (16384 B <= 31744 B, per-slot ping-pong L1 half reuse + Y reuse):
 *   A [0, 6144):     s0 half0=0(A0,A2) half1=1024(A1); s1 half0=2048(A3,A5) half1=3072(A4)
 *   B [6144, 12288): s0 half0=6144(B0,B2) half1=7168(B1); s1 half0=8192(B3,B5) half1=9216(B4)
 *   Y [12288, 15360): s0 half0=12288(Y0,Y2) half1=12800(Y1); s1 half0=13312(Y3,Y5) half1=13824(Y4)
 * 12 pairwise-disjoint preload PC windows (__cn_load_{a,b}_{begin,end}_{0..5}); max pending <= 6 < 7. */
#include "cu_v4_pipe3.inc"

CU_P3_ENTRY cu_v4_pipe3_s2
  li s10,1024
  li s11,7
  li a1,8

  /* Load initial block 0 inputs for both slots: A0@0, B0@6144, A3@2048, B3@8192. */
  CU_P3_DYN_MOVE_SUBMIT 7, 0, 0, s10, s11
  CN_WAIT 7
  CU_P3_DYN_MOVE_SUBMIT 8, 0, 6144, s10, a1
  CN_WAIT 8
  CU_P3_DYN_MOVE_SUBMIT 7, 3072, 2048, s10, s11
  CN_WAIT 7
  CU_P3_DYN_MOVE_SUBMIT 8, 3072, 8192, s10, a1
  CN_WAIT 8

  /* Open 2-VME phase 0, open C0/C1 (slot 0) and C3/C4 (slot 1), seed all 4 AM banks. */
  CU_P3_SUBMIT 0
  CN_WAIT 0
  CU_P3_SUBMIT 1
  CU_P3_SUBMIT 2
  CU_P3_SUBMIT 4
  CU_P3_SUBMIT 5
  CU_P3_ACC_MODE
  CU_P3_SELECT 0
  VTZERO 0
  CU_P3_SELECT 3
  VTZERO 0
  CU_P3_SELECT 9
  VTZERO 0
  CU_P3_SELECT 12
  VTZERO 0

  /* Submit A1@1024 BEFORE C0 preload loop -> inbound MFE overlaps C0 L1 reads (AT-05a L1). */
  CU_P3_DYN_MOVE_SUBMIT 7, 1024, 1024, s10, s11

  mv s0,a0
  CU_P3_ADD_A0 s1,6144
  li t3,16
.Lc0_preload:
  CN_VSET_E16_M2 16
__cn_load_a_begin_0:
  vle16.v v8,(s0)
  addi s0,s0,32
  vle16.v v12,(s0)
__cn_load_a_end_0:
  addi s0,s0,32
__cn_load_b_begin_0:
  vle16.v v16,(s1)
  addi s1,s1,32
  vle16.v v20,(s1)
__cn_load_b_end_0:
  addi s1,s1,32
  addi t3,t3,-1
  bne t3,x0,.Lc0_preload

  /* Wait A1, submit A2@0 (reuses A0 half 0, WAR-guarded by A0 last_reader_close!), then run
   * tight C0 MAC burst so inbound A2 MFE overlaps continuous M(C0) (AT-05 inbound). */
  CN_WAIT 7
  CU_P3_DYN_MOVE_SUBMIT 7, 2048, 0, s10, s11

  CU_P3_TK2_MODE 16
  li t3,16
.Lc0_mac:
  CU_P3_SELECT 1
  VTFMM_ALT 0,8,16
  addi t3,t3,-1
  bne t3,x0,.Lc0_mac

  /* Wait A2, submit B1@7168 BEFORE C3 preload loop -> inbound MFE overlaps C3 L1 reads. */
  CN_WAIT 7
  CU_P3_DYN_MOVE_SUBMIT 8, 1024, 7168, s10, a1

  CU_P3_ADD_A0 s0,2048
  CU_P3_ADD_A0 s1,8192
  li t3,16
.Lc3_preload:
  CN_VSET_E16_M2 16
__cn_load_a_begin_3:
  vle16.v v8,(s0)
  addi s0,s0,32
  vle16.v v12,(s0)
__cn_load_a_end_3:
  addi s0,s0,32
__cn_load_b_begin_3:
  vle16.v v16,(s1)
  addi s1,s1,32
  vle16.v v20,(s1)
__cn_load_b_end_3:
  addi s1,s1,32
  addi t3,t3,-1
  bne t3,x0,.Lc3_preload

  /* Wait B1, submit B2@6144 (reuses B0!), then run tight C3 MAC burst -> inbound MFE ∩ M(C3). */
  CN_WAIT 8
  CU_P3_DYN_MOVE_SUBMIT 8, 2048, 6144, s10, a1

  CU_P3_TK2_MODE 16
  li t3,16
.Lc3_mac:
  CU_P3_SELECT 10
  VTFMM_ALT 0,8,16
  addi t3,t3,-1
  bne t3,x0,.Lc3_mac

  /* Wait B2, then load remaining inbound halves strictly serially (max pending <= 6 < 7). */
  CN_WAIT 8
  CU_P3_DYN_MOVE_SUBMIT 7, 4096, 3072, s10, s11
  CN_WAIT 7
  CU_P3_DYN_MOVE_SUBMIT 7, 5120, 2048, s10, s11
  CN_WAIT 7
  CU_P3_DYN_MOVE_SUBMIT 8, 4096, 9216, s10, a1
  CN_WAIT 8
  CU_P3_DYN_MOVE_SUBMIT 8, 5120, 8192, s10, a1
  CN_WAIT 8
  CN_SIGNAL_PHASE 0

  /* Stage 1 (VME_Cluster_Scheduler_v0.1.md §4): preload C1 (slot 0 G1) and C4 (slot 1 G1)
   * before .Lpipe_loop so both G1 groups are 100% READY with zero L(C1)/L(C4) contention. */
  CU_P3_ADD_A0 s0,1024
  CU_P3_ADD_A0 s1,7168
  CU_P3_ADD_A0 s4,3072
  CU_P3_ADD_A0 s5,9216
  mv s2,a0
  CU_P3_ADD_A0 s3,6144
  CU_P3_ADD_A0 s6,2048
  CU_P3_ADD_A0 s7,8192
  CU_P3_ADD_A0 s8,12288
  CU_P3_ADD_A0 s9,13312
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

  li t3,16
.Lc4_preload:
__cn_load_a_begin_4:
  vle16.v v8,(s4)
  addi s4,s4,32
  vle16.v v12,(s4)
__cn_load_a_end_4:
  addi s4,s4,32
__cn_load_b_begin_4:
  vle16.v v16,(s5)
  addi s5,s5,32
  vle16.v v20,(s5)
__cn_load_b_end_4:
  addi s5,s5,32
  addi t3,t3,-1
  bne t3,x0,.Lc4_preload

  /* Stage 2 simultaneous 2-slot 3-way pipeline loop (16 iters, zero configCapable ops between
   * L(C2)/L(C5) and M(C1)/M(C4); CN_VSET_E16_M2 16 retained before vfncvtbf16 to clear mode):
   *   D(C0)/D(C3): VTMV_V_T 24,RX_T0 -> v24..v27 -> v28 -> Y0@12288 / Y3@13312
   *   L(C2)/L(C5): v0,v4 (A) and v18,v22 (B)  |  M(C1)/M(C4) from ready G1: VTFMM_ALT 0,8,16 */
  li t0,0
  li t3,16
.Lpipe_loop:
  /* --- Slot 0 triple burst --- */
  CU_P3_ACC_MODE
  CU_P3_SELECT 2
  VTMV_V_T 24,RX_T0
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
  CU_P3_SELECT 4
  VTFMM_ALT 0,8,16
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v28,v24
  vse16.v v28,(s8)
  addi s8,s8,32

  /* --- Slot 1 triple burst --- */
  CU_P3_ACC_MODE
  CU_P3_SELECT 11
  VTMV_V_T 24,RX_T0
  CN_VSET_E16_M2 16
  CU_P3_TK2_MODE 16
__cn_load_a_begin_5:
  vle16.v v0,(s6)
  addi s6,s6,32
  vle16.v v4,(s6)
__cn_load_a_end_5:
  addi s6,s6,32
__cn_load_b_begin_5:
  vle16.v v18,(s7)
  addi s7,s7,32
  vle16.v v22,(s7)
__cn_load_b_end_5:
  addi s7,s7,32
  CU_P3_SELECT 13
  VTFMM_ALT 0,8,16
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v28,v24
  vse16.v v28,(s9)
  addi s9,s9,32

  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Lpipe_loop

  /* Close C0 & C3, open & seed C2 & C5 FIRST, then submit outbound Y0 right before tight
   * M(C2)/M(C5) burst so Y0 frame_read overlaps continuous MACs (AT-05 outbound). */
  CU_P3_CHAIN_END 0
  CU_P3_CHAIN_END 3
  CN_WAIT 1
  CN_WAIT 4

  CU_P3_SUBMIT 3
  CU_P3_SUBMIT 6
  CU_P3_ACC_MODE
  CU_P3_SELECT 6
  VTZERO 0
  CU_P3_SELECT 15
  VTZERO 0

  li s10,512
  li s11,9
  CU_P3_DYN_MOVE_SUBMIT 9, 0, 12288, s10, s11

  CU_P3_TK2_MODE 16
  li t3,16
.Lc25_mac:
  CU_P3_SELECT 7
  VTFMM_ALT 0,0,18
  CU_P3_SELECT 16
  VTFMM_ALT 0,0,18
  addi t3,t3,-1
  bne t3,x0,.Lc25_mac

  /* Drain C1->Y1@12800 and C4->Y4@13824, then close C1 & C4 STRICTLY BEFORE WAIT Y0 (Control E). */
  CU_P3_ADD_A0 s8,12800
  CU_P3_ADD_A0 s9,13824
  li t0,0
  li t3,16
.Lc14_dr:
  CU_P3_ACC_MODE
  CU_P3_SELECT 5
  VTMV_V_T 24,RX_T0
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v28,v24
  vse16.v v28,(s8)
  addi s8,s8,32
  CU_P3_ACC_MODE
  CU_P3_SELECT 14
  VTMV_V_T 24,RX_T0
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v28,v24
  vse16.v v28,(s9)
  addi s9,s9,32
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Lc14_dr

  CU_P3_CHAIN_END 1
  CU_P3_CHAIN_END 4
  CN_WAIT 2
  CN_WAIT 5
  CN_WAIT 9

  /* Drain Y3, wait Y3 (both 12288 & 13312 safe to reuse!), submit Y1. */
  CU_P3_DYN_MOVE_SUBMIT 9, 1536, 13312, s10, s11
  CN_WAIT 9
  CU_P3_DYN_MOVE_SUBMIT 9, 512, 12800, s10, s11

  /* Drain C2 -> Y2@12288 (reuses Y0!) and C5 -> Y5@13312 (reuses Y3!). */
  CU_P3_ADD_A0 s8,12288
  CU_P3_ADD_A0 s9,13312
  li t0,0
  li t3,16
.Lc25_dr:
  CU_P3_ACC_MODE
  CU_P3_SELECT 8
  VTMV_V_T 24,RX_T0
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v28,v24
  vse16.v v28,(s8)
  addi s8,s8,32
  CU_P3_ACC_MODE
  CU_P3_SELECT 17
  VTMV_V_T 24,RX_T0
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v28,v24
  vse16.v v28,(s9)
  addi s9,s9,32
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Lc25_dr

  CU_P3_CHAIN_END 2
  CU_P3_CHAIN_END 5
  CN_WAIT 3
  CN_WAIT 6
  CN_WAIT 9

  /* Remaining outbound Y4, Y2, Y5 strictly serialized on action 9. */
  CU_P3_DYN_MOVE_SUBMIT 9, 2048, 13824, s10, s11
  CN_WAIT 9
  CU_P3_DYN_MOVE_SUBMIT 9, 1024, 12288, s10, s11
  CN_WAIT 9
  CU_P3_DYN_MOVE_SUBMIT 9, 2560, 13312, s10, s11
  CN_WAIT 9
  CN_SIGNAL_PHASE 1
  CN_TASK_RET
