/* Direct 2-VME-instance dense_steady K=256 preload worker under cn_cu_setup_policy/v3
 * on cu_c2_n3: two 16x16x256 output blocks (131,072 MACs) on logical slots 0 and 1
 * (bank 0 each). One MOVE loads shared A[256,16] (+0, 8192 B) and one MOVE loads
 * B0 (+8192, 8192 B) + B1 (+16384, 8192 B). Each chain issues its own explicit VLE
 * pair for A and B at distinct PCs (no broadcast), then drains BF16 rows directly
 * into Y (+24576 / +25088) with no scratch reads. */
#include "cu_fuse.inc"
#include "cu_multi.inc"

.macro DENSE_DOUBLE ptr, lo, hi, op
  .rept 2
    CU_LOAD_TK2 \ptr,\lo,\hi
  .endr
  .rept 2
    CU_SELECT \op
    VTFMM_ALT 0,8,16
  .endr
.endm

/* The leading side stays two TK2 pairs ahead. Load two pairs on the other
 * side, issue both MACs together, then feed the third pair while they run.
 * A six-row stride puts this last read across some slice boundaries
 * without a per-slice loop or a change to the accumulator. */
.macro DENSE_TRIPLE lead, lo, hi, other, other_lo, other_hi, op
  .rept 3
    CU_LOAD_TK2 \lead,\lo,\hi
  .endr
  DENSE_DOUBLE \other,\other_lo,\other_hi,\op
  CU_LOAD_TK2 \other,\other_lo,\other_hi
  CU_SELECT \op
  VTFMM_ALT 0,8,16
.endm

CU_OPEN cu_dense_k256_pair_n3_v3,4
  mv t0,a0             /* A0: +0 (8192 B, shared A read by chain 0) */
  li t1,8192
  add t1,a0,t1         /* B0: +8192 (8192 B) -> chain 0 (logical slot 0) */
  mv a1,a0             /* A1: +0 (8192 B, shared A read by chain 1) */
  li a2,16384
  add a2,a0,a2         /* B1: +16384 (8192 B) -> chain 1 (logical slot 1) */
  li t3,42             /* 42 triples + two remaining pairs = 128 TK2 steps */
  /* Opposite leading sides keep each shared-A reader in its own PC range. */
  .rept 2
    CU_LOAD_TK2 a2,v16,v20
  .endr
  .rept 2
    CU_LOAD_TK2 t0,v8,v12
  .endr
.Lk256p:
  DENSE_TRIPLE t0,v8,v12,t1,v16,v20,2
  DENSE_TRIPLE a2,v16,v20,a1,v8,v12,3
  addi t3,t3,-1
  bne t3,x0,.Lk256p
  DENSE_DOUBLE a1,v8,v12,3
  DENSE_DOUBLE t1,v16,v20,2
  CN_SIGNAL_PHASE 0

  CU_CLOSE 0,4,24576
  CU_CLOSE 1,5,25088
  CN_WAIT 3
  CN_WAIT 4
  CU_FINISH 5
