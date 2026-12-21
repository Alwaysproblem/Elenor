// V4-14 (P1-05 · CU-03, CU-06): Pure Verilog-2005 combinational release-point
// separator leaf for Coral Nexus CU v4.
//
// Explicitly separates four distinct release predicates:
//   1. end_ready_o      — narrowed chain END (waits ONLY for own-chain engine,
//                         own-chain operand closure, related store fence,
//                         conflicting MFE range, and causal dep MFE; strictly
//                         independent of disjoint same-Context prefetch, peer
//                         Context MFE, and sibling chain/engine activity).
//   2. bank_reopen_ok_o — same-phase AM bank reopen (requires live lease, not
//                         cancelling, slot open or sibling still running, not
//                         already open, and either bank unused or prior bank
//                         closed, W6-published, and WAIT-consumed).
//   3. abort_ready_o    — cancel & whole-Task global drain (NEVER narrowed:
//                         requires global engine, global backend drain, ZERO
//                         in-flight MFE for this Context, and global operands).
//   4. phase_settle_ok_o— phase/group settle feed to vme_phase_group.settled_i
//                         (normal release waits for phase durability + global
//                         engine & operands; cancel path requires full
//                         abort_ready_o so vme_phase_group never deadlocks).
//
// Zero package dependencies; directly provable by LeanHardware (v2lean + Yosys).
`timescale 1ns/1ps
module cu_v4_end_gate (
  input  wire live_i,
  input  wire valid_end_i,
  input  wire local_busy_i,
  input  wire placement_ok_i,
  input  wire chain_engine_closed_i,
  input  wire chain_operand_closed_i,
  input  wire store_fence_closed_i,
  input  wire mfe_conflict_i,
  input  wire dep_mfe_inflight_i,
  /* verilator lint_off UNUSEDSIGNAL */
  input  wire mfe_disjoint_inflight_i,
  input  wire peer_mfe_inflight_i,
  input  wire sibling_engine_busy_i,
  /* verilator lint_on UNUSEDSIGNAL */
  input  wire live_lease_i,
  input  wire cancelling_i,
  input  wire slot_open_or_sibling_running_i,
  input  wire already_open_i,
  input  wire bank_started_i,
  input  wire bank_closing_i,
  input  wire bank_published_i,
  input  wire bank_waited_i,
  input  wire phase_durable_i,
  input  wire global_engine_closed_i,
  input  wire global_backend_drained_i,
  input  wire any_ctx_mfe_inflight_i,
  input  wire global_operands_closed_i,
  output wire end_ready_o,
  output wire bank_reopen_ok_o,
  output wire phase_settle_ok_o,
  output wire abort_ready_o
);
  wire end_base_ok;
  wire end_dep_ok;
  wire bank_reusable;

  assign end_base_ok = live_i & valid_end_i & (~local_busy_i) & placement_ok_i;
  assign end_dep_ok = chain_engine_closed_i & chain_operand_closed_i &
                      store_fence_closed_i & (~mfe_conflict_i) & (~dep_mfe_inflight_i);
  assign end_ready_o = end_base_ok & end_dep_ok;

  assign bank_reusable = bank_closing_i & bank_published_i & bank_waited_i;
  assign bank_reopen_ok_o = live_lease_i & (~cancelling_i) &
                            slot_open_or_sibling_running_i & (~already_open_i) &
                            ((~bank_started_i) | bank_reusable);

  assign abort_ready_o = global_engine_closed_i & global_backend_drained_i &
                         (~any_ctx_mfe_inflight_i) & global_operands_closed_i;

  assign phase_settle_ok_o = phase_durable_i & global_engine_closed_i &
                             global_operands_closed_i & ((~cancelling_i) | abort_ready_o);
endmodule
