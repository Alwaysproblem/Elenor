/* Include cu_fused3_front.inc first. a1/a2 walk the next chain's A/B.
 * Enter with matrix mode cleared. Consume both TK2 pairs before returning
 * to ordinary RVV; only v8..v23 are used by the pair. */
.macro F3_EARLY_PAIR op
  CU_TK2_MODE 16
  CU_LOAD_TK2 a1,v8,v12
  CU_LOAD_TK2 a2,v16,v20
  CU_LOAD_TK2 a1,v10,v14
  CU_LOAD_TK2 a2,v18,v22
  CU_SELECT \op
  VTFMM_ALT 0,8,16
  CU_SELECT \op
  VTFMM_ALT 0,10,18
.endm

/* A tail stripe advances C and Y by 16 bytes and leaves matrix mode clear. */
.macro F3_EARLY_TAIL stripe, count
  li t3,\count
.Lf3tail\@:
  \stripe
  addi t3,t3,-1
  bne t3,x0,.Lf3tail\@
.endm

/* The round emits F3_EARLY_PAIR for the next chain and processes four
 * stripes of the completed chain. Both callbacks must preserve t3. */
.macro F3_EARLY_BLOCK round, stripe, op
  li t3,7
.Lf3round\@:
  \round \op
  addi t3,t3,-1
  bne t3,x0,.Lf3round\@
  F3_EARLY_TAIL \stripe,4
.endm
