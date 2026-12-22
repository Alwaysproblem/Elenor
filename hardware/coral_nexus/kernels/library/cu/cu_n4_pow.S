/* Ex1 (cu_n4_pow): Pure-RVV BF16 elementwise square under cn_cu_setup_policy/v4 (task_pairs = 0).
 *
 * Equation: Y[i] = narrow_rne(widen(X[i]) * widen(X[i])), 8 BF16 elements (zero matrix ops).
 * Frame map: X 0:16, Y 1024:16, wide scratch 2048:32 (reserved = 3072 B, no stack).
 * Never inherits 2-input CU_BEGIN: submits only X inbound (action 0) and Y outbound (action 1).
 */
#include "cu_n4_common.inc"

CU_V4_ENTRY cu_n4_pow
  CU_V4_MOVE_SYNC 0

  CU_V4_ADD_A0 t0,0
  CU_V4_ADD_A0 t1,2048
  li t3,8
.Lpow_widen:
  lhu t4,0(t0)
  slli t4,t4,16
  sw t4,0(t1)
  addi t0,t0,2
  addi t1,t1,4
  addi t3,t3,-1
  bne t3,x0,.Lpow_widen

  CN_SIGNAL_PHASE 0

  CU_V4_ADD_A0 t1,2048
  CU_V4_ADD_A0 t2,1024
  vsetivli zero,8,e32,m2,ta,ma
  vle32.v v4,(t1)
  vfmul.vv v8,v4,v4
  vsetivli zero,8,e16,m1,ta,ma
  vfncvtbf16.f.f.w v24,v8
  vse16.v v24,(t2)

  CU_V4_FINISH 1
