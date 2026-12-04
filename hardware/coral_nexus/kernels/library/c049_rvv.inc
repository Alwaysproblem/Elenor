/* c049_rvv.inc: shared helper-emission macros for the four C049 RVV kernel families
 * (W5-03: elementwise add/relu/pow, reduce_sum, rope, packing).
 *
 * Scope: macro-only emission of the C017-generated helper CSRs (csrrwi x0, CSR, uimm — the only
 * supported access form, protocol/scalar_helper_abi_v1.json) plus the one shared scratch primitive.
 * No instruction encoding lives in this file and no numeric constant is invented here: every CSR
 * number comes from the generated cn_csrs.inc (cut verbatim from protocol/generated/cn_messages.h
 * by the build), and the mode/frm state is never touched (class rvv: no VME region, no chain, no
 * mset*, no policy word; frm stays at the architectural RNE default).
 *
 * Helper emission order contract (identical in all twelve images): mfe_submit/wait per launch
 * descriptor for the inputs (kernel code consumes every input Frame byte BEFORE phase 0), then
 * SIGNAL_PHASE 0 (input_released), compute + Frame output stores, mfe_submit/wait for the single
 * output descriptor, SIGNAL_PHASE 1 (output_ready, after the output move's completion event is
 * terminal), and TASK_RET 0 as the last instruction of the image.
 *
 * Memory ordering: the last data store (vse16.v or scalar sh) is written immediately adjacent to
 * the output mfe_submit — no nop/fence/sync is legal or needed; the tile's mfe_desc_ready
 * backpressure holds the submit until the presenting Context's stores have settled (same settled
 * fact set as the C048 final-store gate; see rtl/top/coral_tile_scalar_top.sv).
 */

/* mfe_submit <desc>: submit launch descriptor <desc> (uimm5; domain = len(launch_descriptors)). */
.macro CN_MFE_SUBMIT desc
  csrrwi x0, CN_CSR_NEXUS_MFE_SUBMIT, \desc
.endm

/* wait <evt>: park issue until completion event <evt> of launch descriptor <evt> is terminal. */
.macro CN_WAIT evt
  csrrwi x0, CN_CSR_NEXUS_EVENT_WAIT, \evt
.endm

/* signal_phase <phase>: phase 0 = input_released, phase 1 = output_ready. */
.macro CN_SIGNAL_PHASE phase
  csrrwi x0, CN_CSR_NEXUS_PHASE_SIGNAL, \phase
.endm

/* task_ret 0: stop new issue, wait for the local events, enter the normal retirement chain. */
.macro CN_TASK_RET
  csrrwi x0, CN_CSR_NEXUS_TASK_RET, 0
.endm

/* zero_scratch_32 <base>: explicitly initialize the whole 32-byte scratch stripe to +0.0 FP32
 * words (sw x0). Every later vector load from the stripe then reads initialized bytes only —
 * the kernels never read an unwritten guard byte. */
.macro CN_ZERO_SCRATCH_32 base
  sw x0, 0(\base)
  sw x0, 4(\base)
  sw x0, 8(\base)
  sw x0, 12(\base)
  sw x0, 16(\base)
  sw x0, 20(\base)
  sw x0, 24(\base)
  sw x0, 28(\base)
.endm
