/* Direct 2-VME-instance dense_steady K=256 preload worker under cn_cu_setup_policy/v3
 * on cu_c2_n3: two 16x16x256 output blocks (131,072 MACs) on logical slots 0 and 1
 * (bank 0 each). One MOVE loads shared A[256,16] (+0, 8192 B) and one MOVE loads
 * B0 (+8192, 8192 B) + B1 (+16384, 8192 B). Each chain issues its own explicit VLE
 * pair for A and B at distinct PCs (no broadcast) inside a 128-iteration TK2 loop,
 * then drains BF16 rows directly into Y (+24576 / +25088) with no scratch reads. */
#include "cu_fuse.inc"
#include "cu_multi.inc"

CU_OPEN cu_dense_k256_pair_n3_v3,4
  mv t0,a0             /* A0: +0 (8192 B, shared A read by chain 0) */
  li t1,8192
  add t1,a0,t1         /* B0: +8192 (8192 B) -> chain 0 (logical slot 0) */
  mv a1,a0             /* A1: +0 (8192 B, shared A read by chain 1) */
  li a2,16384
  add a2,a0,a2         /* B1: +16384 (8192 B) -> chain 1 (logical slot 1) */
  li t3,128
.Lk256p:
  CU_LOAD_TK2 t0,v8,v12
  CU_LOAD_TK2 t1,v16,v20
  CU_SELECT 2
  VTFMM_ALT 0,8,16
  CU_LOAD_TK2 a1,v8,v12
  CU_LOAD_TK2 a2,v16,v20
  CU_SELECT 3
  VTFMM_ALT 0,8,16
  addi t3,t3,-1
  bne t3,x0,.Lk256p
  CN_SIGNAL_PHASE 0

  CU_CLOSE 0,4,24576
  CU_CLOSE 1,5,25088
  CN_WAIT 3
  CN_WAIT 4
  CU_FINISH 5
