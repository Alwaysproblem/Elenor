// CU C2 phase ownership, not AM data storage. Each W1 budget is a standing
// commitment; available_i additionally describes physical service readiness.
// A parked request owns neither an instance nor a consumed declaration.
`timescale 1ns/1ps
module vme_phase_group #(parameter int INSTANCES = 1) (
  input logic clk, rst_n,
  input logic [1:0] live_i, cancel_i, request_i, producers_ready_i, fail_stored_i,
  input logic [1:0][511:0] owner_i, request_owner_i, completion_owner_i,
  input logic [1:0][1:0] pairs_i, demand_i,
  input logic [1:0][63:0] phase_i, completion_phase_i,
  input logic [INSTANCES-1:0] available_i,
  input logic [1:0][1:0] chain_i, end_i, stored_i, settled_i,
  output logic [1:0] grant_o, park_o, wake_o, reject_o, release_o, stale_o,
  output logic [1:0][1:0] consume_o,
  output logic [1:0] active_o, waiting_o, failed_o,
  output logic [1:0][INSTANCES-1:0] instances_o,
  output logic [1:0][1:0][INSTANCES-1:0] mapping_o, route_o,
  output logic [1:0][63:0] granted_phase_o,
  output logic [1:0][511:0] granted_owner_o
`ifdef CN_CU_V4_EXEC
  , input logic [1:0] last_use_locked_i
`endif
);
  localparam int LIMIT = INSTANCES <= 2 ? 1 : 2;
  initial assert (INSTANCES >= 1 && INSTANCES <= 4);

  // With C2 a single bit orders the two waiter slots. Retain the head even
  // when a younger request could use the remaining singleton immediately.
  logic head_q, head;
  logic [1:0] queued, fresh, pending, next_wait, cancel, fail_ack;
  logic [1:0][511:0] waiting_owner;
  logic [1:0][63:0] waiting_phase;
  logic [1:0][1:0] waiting_demand, ended, durable, next_end, next_stored;
  logic [1:0] fail_seen;
  logic [INSTANCES-1:0] free_mask;
  logic [3:0] first, second;
  logic [1:0] demand;
`ifdef CN_CU_V4_EXEC
  logic [1:0][1:0] eff_pairs;
  assign eff_pairs[0] = last_use_locked_i[0] ? 2'd0 : pairs_i[0];
  assign eff_pairs[1] = last_use_locked_i[1] ? 2'd0 : pairs_i[1];
  wire [2:0] reserved = (live_i[0] ? {1'b0, eff_pairs[0]} : 3'd0) +
                        (live_i[1] ? {1'b0, eff_pairs[1]} : 3'd0);
`else
  wire [2:0] reserved = (live_i[0] ? {1'b0,pairs_i[0]} : 3'd0) +
                        (live_i[1] ? {1'b0,pairs_i[1]} : 3'd0);
`endif
  wire funded = int'(reserved) <= INSTANCES;

  for (genvar c=0; c<2; c++) begin : g_owner
    wire key_ok = active_o[c] && granted_owner_o[c] == completion_owner_i[c] &&
                  granted_phase_o[c] == completion_phase_i[c];
    wire same = live_i[c] && owner_i[c] == granted_owner_o[c];
    wire [1:0] slots = {|mapping_o[c][1], |mapping_o[c][0]};
    wire [1:0] started = {|route_o[c][1], |route_o[c][0]};
    wire [1:0] ending = end_i[c] & started & ~ended[c];
    wire [1:0] storing = stored_i[c] & (ended[c] | ending) & ~durable[c];
`ifdef CN_CU_V4_EXEC
    wire valid_budget = int'(eff_pairs[c]) <= LIMIT;
`else
    wire valid_budget = int'(pairs_i[c]) <= LIMIT;
`endif
    assign cancel[c] = active_o[c] && (cancel_i[c] || !same || failed_o[c]);
    assign fail_ack[c] = fail_seen[c] || (key_ok && cancel[c] && fail_stored_i[c]);
    assign consume_o[c] = rst_n && key_ok && !cancel[c] ? chain_i[c] & slots & ~started : '0;
    assign next_end[c] = ended[c] | (key_ok && !cancel[c] ? ending : '0);
    assign next_stored[c] = durable[c] | (key_ok && !cancel[c] ? storing : '0);
    // A foreign message never closes a current slot, even if all state bits
    // except this final settled level were already latched.
    assign release_o[c] = rst_n && key_ok && (settled_i[c] & slots) == slots &&
                          (cancel[c] ? fail_ack[c] : next_stored[c] == slots);
    assign stale_o[c] = rst_n && ((chain_i[c] != consume_o[c]) ||
        (|end_i[c] && (!key_ok || cancel[c] || end_i[c] != ending)) ||
        (|stored_i[c] && (!key_ok || cancel[c] || stored_i[c] != storing)) ||
        (fail_stored_i[c] && (!key_ok || !cancel[c] || fail_seen[c])));

`ifdef CN_CU_V4_EXEC
    assign queued[c] = waiting_o[c] && live_i[c] && !cancel_i[c] && !last_use_locked_i[c] &&
                       waiting_owner[c] == owner_i[c];
    assign fresh[c] = rst_n && request_i[c] && live_i[c] && !cancel_i[c] && !last_use_locked_i[c] &&
        !active_o[c] && !waiting_o[c] && request_owner_i[c] == owner_i[c] &&
        producers_ready_i[c] && funded && valid_budget && demand_i[c] != 0 &&
        demand_i[c] <= eff_pairs[c] && phase_i[c] != 0 &&
        (granted_owner_o[c] != owner_i[c] || phase_i[c] > granted_phase_o[c]);
`else
    assign queued[c] = waiting_o[c] && live_i[c] && !cancel_i[c] && waiting_owner[c] == owner_i[c];
    assign fresh[c] = rst_n && request_i[c] && live_i[c] && !cancel_i[c] && !active_o[c] &&
        !waiting_o[c] && request_owner_i[c] == owner_i[c] && producers_ready_i[c] && funded &&
        valid_budget && demand_i[c] != 0 && demand_i[c] <= pairs_i[c] && phase_i[c] != 0 &&
        (granted_owner_o[c] != owner_i[c] || phase_i[c] > granted_phase_o[c]);
`endif
    assign reject_o[c] = rst_n && request_i[c] && !fresh[c];
    assign instances_o[c] = mapping_o[c][0] | mapping_o[c][1];
  end

  always_comb begin
    free_mask = available_i;
    for (int c=0; c<2; c++) begin
      if (!release_o[c]) free_mask &= ~instances_o[c];
    end
    pending = queued | fresh;
    if (&queued) head = head_q;
    else if (|queued) head = queued[1];
    else head = !fresh[0];
    demand = queued[head] ? waiting_demand[head] : demand_i[head];
  end
  vme_phase_select choose(.free_i(4'(free_mask)), .two_i(demand == 2), .slot0_o(first), .slot1_o(second));
  always_comb begin
    grant_o = '0;
`ifdef CN_CU_V4_EXEC
    if (rst_n && pending[head] && funded && !last_use_locked_i[head] &&
        demand <= eff_pairs[head] && int'(eff_pairs[head]) <= LIMIT && |first)
      grant_o[head] = 1'b1;
`else
    if (rst_n && pending[head] && funded && demand <= pairs_i[head] &&
        int'(pairs_i[head]) <= LIMIT && |first) grant_o[head] = 1'b1;
`endif
    park_o = fresh & ~grant_o;
    wake_o = queued & grant_o;
    next_wait = pending & ~grant_o;
  end

  always_ff @(posedge clk) begin
    if (!rst_n) begin
      head_q <= 0; waiting_o <= '0; active_o <= '0; failed_o <= '0;
      waiting_owner <= '0; waiting_phase <= '0; waiting_demand <= '0;
      mapping_o <= '0; route_o <= '0; ended <= '0; durable <= '0; fail_seen <= '0;
      granted_owner_o <= '0; granted_phase_o <= '0;
    end else begin
      waiting_o <= next_wait;
      head_q <= next_wait[head] ? head : ~head;
      for (int c=0; c<2; c++) begin
        if (park_o[c]) begin
          waiting_owner[c] <= request_owner_i[c];
          waiting_phase[c] <= phase_i[c];
          waiting_demand[c] <= demand_i[c];
        end
        if (grant_o[c]) begin
          active_o[c] <= 1;
          mapping_o[c][0] <= first[INSTANCES-1:0];
          mapping_o[c][1] <= second[INSTANCES-1:0];
          granted_owner_o[c] <= queued[c] ? waiting_owner[c] : request_owner_i[c];
          granted_phase_o[c] <= queued[c] ? waiting_phase[c] : phase_i[c];
        end else if (release_o[c]) begin
          // Retain last identity to reject phase replay. Only the live mask
          // conveys authority; cancelled/ending chains cannot nominate a new owner.
          active_o[c] <= 0; failed_o[c] <= 0; fail_seen[c] <= 0;
          mapping_o[c] <= '0; route_o[c] <= '0; ended[c] <= '0; durable[c] <= '0;
        end else if (active_o[c]) begin
          failed_o[c] <= cancel[c]; fail_seen[c] <= fail_ack[c];
          ended[c] <= next_end[c]; durable[c] <= next_stored[c];
          for (int s=0; s<2; s++) begin
            if (consume_o[c][s]) route_o[c][s] <= mapping_o[c][s];
          end
        end
      end
    end
  end
endmodule
