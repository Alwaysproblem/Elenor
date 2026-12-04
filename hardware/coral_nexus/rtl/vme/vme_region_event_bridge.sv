// vme_region_event_bridge.sv — C048 reliable region_done / fail-terminal
// evidence over the single C033 event_table.
//
// The event is allocated when the region actually becomes ACTIVE (not at E1
// grant), keyed by the real (tile_id, ctx_slot, ctx_generation, region_id,
// event_generation=1, seq=0, TASK_PRIVATE). Allocation is one request at a
// time (the top arbitrates it against the launch path through
// c033_alloc_arbiter). The completion is EV_DONE for region_done and EV_ERROR
// with the lease's coded fault for the fail terminal; the lease is acknowledged
// ONLY by that completion's real ready, never by allocation or a timer.
//
// A region_done/fail that no armed event can represent is a protocol fault and
// is never acknowledged (fail closed). Context reset drops the armed record;
// the endpoint's reset segment owns abandoning the live event.
`timescale 1ns/1ps
module vme_region_event_bridge
  import c033_event_pkg::*;
  import vme_region_pkg::*;
#(
  parameter int unsigned CONTEXT_COUNT = 2,
  parameter int unsigned GEN_W         = 64,
  parameter word_t      TILE_ID        = 64'd0,
  parameter word_t      PRODUCER_ID    = 64'd3
) (
  input  logic                              clk_i,
  input  logic                              rst_ni,

  // lease state / identities
  input  logic [CONTEXT_COUNT-1:0][2:0]     lease_phase_i,
  input  logic [CONTEXT_COUNT-1:0][63:0]    ctx_region_id_i,
  input  logic [CONTEXT_COUNT-1:0][GEN_W-1:0] ctx_gen_i,
  input  logic [CONTEXT_COUNT-1:0]          ctx_reset_i,

  // reliable region_done / fail terminal requests from vme_region_lease
  input  logic [CONTEXT_COUNT-1:0]          region_done_valid_i,
  input  logic [CONTEXT_COUNT-1:0][63:0]    region_done_id_i,
  input  logic [CONTEXT_COUNT-1:0][GEN_W-1:0] region_done_gen_i,
  input  logic [CONTEXT_COUNT-1:0]          fail_term_valid_i,
  input  logic [CONTEXT_COUNT-1:0][63:0]    fail_term_id_i,
  input  logic [CONTEXT_COUNT-1:0][GEN_W-1:0] fail_term_gen_i,
  input  logic [CONTEXT_COUNT-1:0][4:0]     fail_term_code_i,
  output logic [CONTEXT_COUNT-1:0]          region_done_ack_o,
  output logic [CONTEXT_COUNT-1:0]          fail_term_ack_o,

  // allocation client (goes through c033_alloc_arbiter)
  output logic                              alloc_valid_o,
  input  logic                              alloc_ready_i,
  input  logic                              alloc_reject_i,
  output event_key_t                        alloc_key_o,
  output logic [1:0]                        alloc_kind_o,
  output word_t                             alloc_producer_o,
  output word_t                             alloc_future_o,

  // completion source (third event_table completion source)
  output logic                              comp_valid_o,
  input  logic                              comp_ready_i,
  output completion_t                       comp_o,

  output logic                              fault_o,
  output logic [7:0]                        fault_ctx_o,
  // Internal single-shot WAIT that actually consumes the fut=1 region
  // event. Completion ready is NOT consumption.
  output logic                              wait_valid_o,
  output context_key_t                      wait_ctx_o,
  output logic                              wait_all_o,
  output word_t                             wait_count_o,
  output event_key_t [3:0]                  wait_keys_o,
  input  logic                              wait_ready_i,
  input  logic                              wait_reject_i,
  output logic                              wait_fault_o
);

  localparam int unsigned RR_W = (CONTEXT_COUNT <= 1) ? 1 : $clog2(CONTEXT_COUNT);

  logic                       armed_q [CONTEXT_COUNT];
  logic [63:0]                rid_q   [CONTEXT_COUNT];
  logic [GEN_W-1:0]           gen_q   [CONTEXT_COUNT];
  logic [RR_W-1:0]            arm_ptr_q, comp_ptr_q;
  logic                       fault_q;
  logic [7:0]                 fault_ctx_q;
  logic                       wait_pending_q, wait_fault_q;
  event_key_t                 wait_key_q;

  // ---- allocation: one ACTIVE, unarmed Context at a time ----
  logic [CONTEXT_COUNT-1:0] arm_req;
  int                       arm_sel;
  always_comb begin
    arm_req = '0;
    for (int c = 0; c < CONTEXT_COUNT; c++)
      arm_req[c] = (lease_phase_i[c] == PHASE_ACTIVE) && !armed_q[c];
    arm_sel = CONTEXT_COUNT;
    for (int k = 0; k < CONTEXT_COUNT; k++) begin
      int c;
      c = (int'(arm_ptr_q) + k) % CONTEXT_COUNT;
      if (arm_req[c] && (arm_sel == CONTEXT_COUNT)) arm_sel = c;
    end
  end

  always_comb begin
    alloc_valid_o  = (arm_sel != CONTEXT_COUNT);
    alloc_key_o    = '0;
    alloc_kind_o   = EV_KIND_REGION_DONE;
    alloc_producer_o = PRODUCER_ID;
    alloc_future_o   = 64'd1;   // W6 reliable future-completion allocation
    if (arm_sel != CONTEXT_COUNT) begin
      alloc_key_o.ctx.tile_id        = TILE_ID;
      alloc_key_o.ctx.ctx_slot       = 64'(arm_sel);
      alloc_key_o.ctx.ctx_generation = 64'(ctx_gen_i[arm_sel]);
      // Namespaced name: launch_ctl's descriptor events are small 1..N;
      // the high bit keeps region events collision-free by construction.
      alloc_key_o.local_event_id     = 64'h8000_0000_0000_0000 | ctx_region_id_i[arm_sel];
      alloc_key_o.event_generation   = 64'd1;
      alloc_key_o.seq                = 64'd0;
      alloc_key_o.scope              = EV_SCOPE_TASK_PRIVATE;
    end
  end

  // ---- completion: region_done first, then fail terminal ----
  logic [CONTEXT_COUNT-1:0] rdone_req, fail_req, comp_req;
  int                       comp_sel;
  logic                     comp_is_fail;
  always_comb begin
    rdone_req = '0;
    fail_req  = '0;
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      rdone_req[c] = region_done_valid_i[c] && armed_q[c] &&
                     (region_done_id_i[c] == rid_q[c]) &&
                     (64'(region_done_gen_i[c]) == 64'(gen_q[c]));
      fail_req[c]  = fail_term_valid_i[c] && armed_q[c] &&
                     (fail_term_id_i[c] == rid_q[c]) &&
                     (64'(fail_term_gen_i[c]) == 64'(gen_q[c]));
    end
    comp_req = rdone_req | fail_req;
    comp_sel = CONTEXT_COUNT;
    comp_is_fail = 1'b0;
    for (int k = 0; k < CONTEXT_COUNT; k++) begin
      int c;
      c = (int'(comp_ptr_q) + k) % CONTEXT_COUNT;
      if (comp_req[c] && (comp_sel == CONTEXT_COUNT)) begin
        comp_sel     = c;
        comp_is_fail = !rdone_req[c];
      end
    end
    comp_valid_o = (comp_sel != CONTEXT_COUNT);
    comp_o       = '0;
    if (comp_sel != CONTEXT_COUNT) begin
      comp_o.key.ctx.tile_id        = TILE_ID;
      comp_o.key.ctx.ctx_slot       = 64'(comp_sel);
      comp_o.key.ctx.ctx_generation = 64'(gen_q[comp_sel]);
      comp_o.key.local_event_id     = 64'h8000_0000_0000_0000 | rid_q[comp_sel];
      comp_o.key.event_generation   = 64'd1;
      comp_o.key.seq                = 64'd0;
      comp_o.key.scope              = EV_SCOPE_TASK_PRIVATE;
      comp_o.status                 = comp_is_fail ? EV_ERROR : EV_DONE;
      comp_o.producer_id            = PRODUCER_ID;
      comp_o.error_code             = comp_is_fail ? {59'd0, fail_term_code_i[comp_sel]}
                                                   : 64'd0;
    end
  end

  always_comb begin
    region_done_ack_o = '0;
    fail_term_ack_o   = '0;
    if (comp_valid_o && comp_ready_i) begin
      if (comp_is_fail) fail_term_ack_o[comp_sel]   = 1'b1;
      else              region_done_ack_o[comp_sel] = 1'b1;
    end
  end

  assign fault_o     = fault_q;
  assign fault_ctx_o = fault_ctx_q;

  assign wait_fault_o = wait_fault_q;
  assign wait_valid_o = wait_pending_q;
  assign wait_ctx_o   = wait_key_q.ctx;
  assign wait_all_o   = 1'b0;
  assign wait_count_o = 64'd1;
  always_comb begin
    wait_keys_o    = '0;
    wait_keys_o[0] = wait_key_q;
  end

  always_ff @(posedge clk_i or negedge rst_ni) begin
    if (!rst_ni) begin
      arm_ptr_q  <= '0;
      comp_ptr_q <= '0;
      fault_q    <= 1'b0;
      fault_ctx_q<= '0;
      wait_pending_q <= 1'b0;
      wait_fault_q <= 1'b0;
      wait_key_q <= '0;
      for (int c = 0; c < CONTEXT_COUNT; c++) begin
        armed_q[c] <= 1'b0;
        rid_q[c]   <= '0;
        gen_q[c]   <= '0;
      end
    end else begin
      fault_q <= 1'b0;
      wait_fault_q <= 1'b0;

      // A real completion was accepted: now consume its event with a WAIT.
      if (comp_valid_o && comp_ready_i) begin
        wait_pending_q <= 1'b1;
        wait_key_q     <= comp_o.key;
      end
      if (wait_pending_q) begin
        if (wait_ready_i) wait_pending_q <= 1'b0;
        else if (wait_reject_i) begin
          wait_pending_q <= 1'b0;
          wait_fault_q   <= 1'b1;
        end
      end

      for (int c = 0; c < CONTEXT_COUNT; c++) begin
        if (ctx_reset_i[c]) armed_q[c] <= 1'b0;
      end

      // allocation accept
      if (alloc_valid_o && alloc_ready_i && !alloc_reject_i) begin
        armed_q[arm_sel]   <= 1'b1;
        rid_q[arm_sel]     <= ctx_region_id_i[arm_sel];
        gen_q[arm_sel]     <= ctx_gen_i[arm_sel];
        arm_ptr_q          <= RR_W'((arm_sel + 1) % CONTEXT_COUNT);
      end else if (alloc_valid_o && alloc_reject_i) begin
        // keep the request, but rotate so a bad key cannot starve a peer
        arm_ptr_q <= RR_W'((arm_sel + 1) % CONTEXT_COUNT);
      end

      // completion accept
      if (comp_valid_o && comp_ready_i) begin
        armed_q[comp_sel] <= 1'b0;
        comp_ptr_q <= RR_W'((comp_sel + 1) % CONTEXT_COUNT);
      end

      // Unrepresentable requests are protocol faults, never acknowledged.
      for (int c = 0; c < CONTEXT_COUNT; c++) begin
        if ((region_done_valid_i[c] && !rdone_req[c]) ||
            (fail_term_valid_i[c]  && !fail_req[c])) begin
          fault_q     <= 1'b1;
          fault_ctx_q <= 8'(c);
        end
      end
    end
  end

endmodule
