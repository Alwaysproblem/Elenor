`timescale 1ns/1ps
module tb_vme_phase_group;
  wire [4:1] done;
  for (genvar n = 1; n <= 4; n++) begin : sizes
    phase_group_cases #(.N(n)) cases(.done(done[n]));
  end
  initial begin
    wait (&done);
    $display("T006_PASS tb_vme_phase_group");
    $finish;
  end
endmodule

// Each case drives its own clock. A/B are Context masks, never physical IDs.
module phase_group_cases #(parameter int N = 1) (output bit done);
  typedef logic [N-1:0] mask_t;
  typedef logic [1:0][N-1:0] map_t;
  typedef logic [1:0][1:0] slots_t;
  localparam logic [1:0] A = 2'b01, B = 2'b10, AB = A | B;
  localparam logic [1:0] K = N < 3 ? 1 : 2, PEER = 2'(N - int'(K));
  localparam logic [1:0] SLOTS = K == 2 ? 2'b11 : 2'b01;
  localparam mask_t LO = mask_t'(1), NEXT = mask_t'(2), HI = LO << (N-1);
  localparam map_t LOW_GROUP = {K == 2 ? NEXT : mask_t'(0), LO};
  localparam logic [63:0] PHASE = (64'd1 << 32) | 64'd1;
  localparam logic [511:0] NEW_OWNER = (512'd1 << 511) | 512'd1;

  bit clk, rst_n;
  logic [1:0] live_i, cancel_i, request_i, producers_ready_i, fail_stored_i;
  logic [1:0][511:0] owner_i, request_owner_i, completion_owner_i, granted_owner_o;
  slots_t pairs_i, demand_i, chain_i, end_i, stored_i, settled_i, consume_o;
  logic [1:0][63:0] phase_i, completion_phase_i, granted_phase_o;
  mask_t available_i;
  logic [1:0] grant_o, park_o, wake_o, reject_o, release_o, stale_o, active_o, waiting_o, failed_o;
  map_t instances_o;
  map_t [1:0] mapping_o, route_o;
  vme_phase_group #(.INSTANCES(N)) dut(.*);

  typedef struct packed {
    logic [1:0] grant, park, wake, reject, retire, stale;
    slots_t consume;
  } pulses_t;
  pulses_t want;
  string test_name;
  int edges;
  map_t grant_map;
  logic [1:0] drop_wait, start_fail;
  task automatic step(input string name,
      input logic [1:0] grant = 0, park = 0, wake = 0, reject = 0, retire = 0, stale = 0,
      input slots_t consume = '0, input map_t lanes = LOW_GROUP,
      input logic [1:0] drop = 0, fail = 0);
    test_name = name;
    want = {grant, park, wake, reject, retire, stale, consume};
    grant_map = lanes; drop_wait = drop; start_fail = fail;
    #1; clk = 1; #2; clk = 0;
    request_i = 0; cancel_i = 0; fail_stored_i = 0;
    chain_i = '0; end_i = '0; stored_i = '0; settled_i = '0;
  endtask

  // Use only scripted grants and E2 accepts to predict held masks and routes.
  // Capture the original key on PARK, not the request bus at wake time.
  logic [1:0] waiting, failed;
  logic [1:0][511:0] saved_owner, held_owner;
  logic [1:0][63:0] saved_phase, held_phase;
  map_t [1:0] held, routed;
  always @(posedge clk) begin : check_edge
    pulses_t seen;
    edges++;
    seen = {grant_o, park_o, wake_o, reject_o, release_o, stale_o, consume_o};
    if (seen !== want)
      $fatal(1, "T006_ASSERT %s pulses N=%0d edge=%0d got=%p expected=%p", test_name, N, edges, seen, want);
    if (!rst_n) begin
      waiting = 0; failed = 0; held = '0; routed = '0; held_owner = '0; held_phase = '0;
    end else begin
      waiting = (waiting | want.park) & ~(want.wake | drop_wait);
      failed = (failed | start_fail) & ~want.retire;
      for (int c = 0; c < 2; c++) begin
        if (want.park[c] || (want.grant[c] && !want.wake[c])) begin
          saved_owner[c] = request_owner_i[c]; saved_phase[c] = phase_i[c];
        end
        if (want.grant[c]) begin
          held[c] = grant_map; held_owner[c] = saved_owner[c]; held_phase[c] = saved_phase[c];
        end
        for (int s = 0; s < 2; s++) if (want.consume[c][s]) routed[c][s] = held[c][s];
        if (want.retire[c]) begin held[c] = '0; routed[c] = '0; end
      end
    end
    #1;
    if (waiting_o !== waiting || failed_o !== failed || |(instances_o[0] & instances_o[1]))
      $fatal(1, "T006_ASSERT %s ownership N=%0d wait=%b fail=%b masks=%b", test_name, N,
             waiting_o, failed_o, instances_o);
    for (int c = 0; c < 2; c++) begin
      if (active_o[c] !== (|held[c]) || instances_o[c] !== (held[c][0] | held[c][1]) ||
          mapping_o[c] !== held[c] || route_o[c] !== routed[c] ||
          granted_owner_o[c] !== held_owner[c] || granted_phase_o[c] !== held_phase[c])
        $fatal(1, "T006_ASSERT %s binding N=%0d ctx=%0d map=%b/%b route=%b/%b phase=%h/%h",
               test_name, N, c, mapping_o[c], held[c], route_o[c], routed[c], granted_phase_o[c], held_phase[c]);
    end
  end

  task automatic reset_case;
    rst_n = 0; live_i = AB; producers_ready_i = AB; available_i = '1;
    owner_i = {512'd2, 512'd1}; request_owner_i = owner_i; completion_owner_i = owner_i;
    pairs_i = {PEER, K}; demand_i = pairs_i; phase_i = {PHASE, PHASE}; completion_phase_i = phase_i;
    request_i = AB; chain_i = '1; end_i = '1; stored_i = '1; settled_i = '1;
    step("reset"); rst_n = 1;
  endtask

  initial begin
    reset_case();
    if (N == 2) begin
      // Enough aggregate credit for two, but no Task may take both at N=2.
      pairs_i = {2'd0, 2'd2}; demand_i = pairs_i; request_i = A;
      step("quota_n2", .reject(A)); pairs_i = {PEER, K};
    end
    demand_i[0] = 0; request_i = A; step("zero_demand", .reject(A));
    demand_i[0] = K + 1'b1; request_i = A; step("above_limit", .reject(A));
    demand_i = pairs_i; pairs_i[0] = K - 1'b1; request_i = A; step("unfunded", .reject(A));
    pairs_i[0] = K; phase_i[0] = 0; request_i = A; step("zero_phase", .reject(A));
    phase_i[0] = PHASE; request_owner_i[0] = NEW_OWNER; request_i = A; step("wrong_task", .reject(A));
    request_owner_i = owner_i; live_i = B; request_i = A; step("not_live", .reject(A));
    live_i = AB; cancel_i = A; request_i = A; step("cancel_fresh", .reject(A));
    producers_ready_i = B; request_i = A; step("missing_producer", .reject(A));

    if (N == 3) begin
      // AT-02a: both already hold one. Asking for an *additional* singleton
      // passes the per-request quota check, and a physical VME is free.
      // Neither owner may enter the queue or replace its current group.
      reset_case(); pairs_i = {2'd1, 2'd1}; demand_i = pairs_i;
      request_i = A; step("one_a", .grant(A), .lanes({mask_t'(0), LO}));
      chain_i[0] = 1; step("one_route_a", .consume(chain_i));
      request_i = B; step("one_b", .grant(B), .lanes({mask_t'(0), NEXT}));
      chain_i[1] = 1; step("one_route_b", .consume(chain_i));
      phase_i[0]++; phase_i[1]++; request_i = AB;
      step("one_more_each", .reject(AB));
      demand_i = {2'd2, 2'd2}; request_i = AB;
      step("upgrade_each", .reject(AB));
      // The refusal must leave old END and cancellation serviceable, with
      // no handoff until both the keyed terminal and physical drain arrive.
      cancel_i = B; end_i[0] = 1; step("abort_b_end_a", .fail(B));
      stored_i[0] = 1; fail_stored_i = B; step("both_durable");
      settled_i[1] = 1; step("release_b", .retire(B));
      settled_i[0] = 1; step("release_a", .retire(A));
      pairs_i[0] = 2; demand_i[0] = 2; request_i = A;
      step("fresh_after_close", .grant(A));
      $display("AT02A_GROUP N=3 next=%b waiting=%b", instances_o[0], waiting_o);
      reset_case();
    end

    // A singleton cannot be a partial grant. Replay and speculative E2 traffic
    // while parked must neither replace the saved request nor consume a slot.
    producers_ready_i = AB; available_i = K == 2 ? LO : '0; request_i = A;
    step("partial", .park(A));
    chain_i[0] = SLOTS; request_i = A; step("park_e2", .reject(A), .stale(A));
    phase_i[0] = 1; demand_i[0] = 1; request_owner_i[0] = NEW_OWNER;
    available_i = '1; pairs_i[0] = K - 1'b1; step("wait_credit"); pairs_i[0] = K;
    available_i = '1; chain_i[0] = SLOTS; step("wake_snapshot", .grant(A), .wake(A), .stale(A));
    request_owner_i = owner_i; available_i = '0;
    completion_phase_i[0] = 1; chain_i[0] = SLOTS; step("phase_key", .stale(A));
    completion_phase_i[0] = PHASE; completion_owner_i[0] = NEW_OWNER;
    chain_i[0] = SLOTS; step("owner_key", .stale(A)); completion_owner_i = owner_i;
    end_i[0] = SLOTS; stored_i = end_i; settled_i = end_i; step("end_before_e2", .stale(A));
    if (K == 2) begin
      chain_i[0] = 2'b10; step("slot_one_first", .consume(chain_i));
    end
    chain_i[0] = 1; step("slot_zero", .consume(chain_i));
    chain_i[0] = SLOTS; step("duplicate_e2", .stale(A));
    stored_i[0] = SLOTS; settled_i = stored_i; step("early_store", .stale(A));
    end_i[0] = 1; settled_i[0] = SLOTS; step("end_only");
    if (K == 2) begin
      end_i[0] = 2'b10; stored_i = end_i; settled_i[0] = SLOTS; step("partial_terminal");
    end
    stored_i[0] = 1; settled_i[0] = SLOTS & 2'b10; step("pending_obligation");
    if (K == 2) begin settled_i[0] = 1; step("settled_is_level"); end
    completion_owner_i[0] = NEW_OWNER; settled_i[0] = SLOTS; step("foreign_settled");
    completion_owner_i = owner_i; settled_i[0] = SLOTS; step("all_safe", .retire(A));
    stored_i[0] = SLOTS; step("late_store", .stale(A));
    available_i = '1; request_i = A; step("older_phase", .reject(A));
    phase_i[0] = PHASE; request_i = A; step("phase_replay", .reject(A));
    phase_i[0]++; demand_i[0] = K; request_i = A; step("advance", .grant(A));
    chain_i[0] = SLOTS; step("late_e2", .stale(A)); completion_phase_i = phase_i;

    // Cancel wins over an E2 on the same edge. Even a new live owner cannot
    // erase the old group, settle it under a new key, or reuse it before drain.
    cancel_i = A; chain_i[0] = SLOTS; settled_i = chain_i; step("cancel_active", .fail(A), .stale(A));
    owner_i[0] = NEW_OWNER; request_owner_i = owner_i; phase_i[0] = 1; request_i = A;
    completion_owner_i = owner_i; fail_stored_i = A; settled_i[0] = SLOTS;
    step("foreign_failure", .reject(A), .stale(A));
    completion_owner_i[0] = 512'd1; settled_i[0] = SLOTS; step("need_failure");
    fail_stored_i = A; settled_i[0] = SLOTS & 2'b10; step("need_all_settled");
    settled_i[0] = SLOTS; step("cancel_drained", .retire(A));
    request_i = A; step("new_owner", .grant(A));
    completion_owner_i = owner_i; completion_phase_i = phase_i;
    chain_i[0] = 1; step("live_route", .consume(chain_i));
    live_i = B; available_i = LO; request_i = N == 1 ? 0 : B;
    step("invalidate_busy", .park(request_i), .fail(A));
    fail_stored_i = A; settled_i[0] = SLOTS;
    if (N == 1) step("invalidate_drained", .retire(A));
    else begin
      available_i = LOW_GROUP[0] | LOW_GROUP[1];
      step("cancel_handoff", .retire(A), .grant(B), .wake(B), .lanes({PEER == 2 ? NEXT : mask_t'(0), LO}));
    end

    // A live slot can be rebound without a preceding cancel pulse. Its old
    // route survives, but old success traffic cannot complete the new task.
    reset_case(); request_i = A; step("before_rebind", .grant(A));
    chain_i[0] = SLOTS; step("before_rebind_e2", .consume(chain_i));
    owner_i[0] = NEW_OWNER; request_owner_i = owner_i; request_i = A;
    end_i[0] = SLOTS; stored_i = end_i; settled_i = end_i;
    step("rebind_active", .fail(A), .reject(A), .stale(A));
    fail_stored_i = A; settled_i[0] = SLOTS; step("rebind_drained", .retire(A));

    if (N >= 2) begin
      // Single-grant tie, no stealing an unconsumed grant, and release-before-wake.
      reset_case(); demand_i = {2'd1, 2'd1}; request_i = AB; available_i = '1;
      step("tie", .grant(A), .park(B), .lanes({mask_t'(0), LO}));
      available_i = LO;
      chain_i = {2'b01, 2'b01}; step("exclusive", .consume({2'b00, 2'b01}), .stale(B));
      end_i[0] = 1; stored_i = end_i; settled_i = end_i;
      step("handoff", .retire(A), .grant(B), .wake(B), .lanes({mask_t'(0), LO}));
      available_i = '1; phase_i[0]++; request_i = A;
      step("reuse_next", .grant(A), .lanes({mask_t'(0), NEXT}));
      completion_phase_i = phase_i; phase_i[0]++; phase_i[1]++;
      demand_i = {2'd2, 2'd2}; request_i = AB; chain_i = {2'b01, 2'b01};
      step("no_hold_and_wait", .reject(AB), .consume(chain_i));
      end_i = {2'b01, 2'b01}; stored_i = end_i; settled_i = end_i; step("dual_finish", .retire(AB));

      // Both candidates fit. Age, not the lower fresh index, decides.
      reset_case(); available_i = '0; request_i = B; step("first_arrival", .park(B));
      available_i = '1; request_i = A;
      step("old_over_fresh", .grant(B), .wake(B), .park(A), .lanes({PEER == 2 ? NEXT : mask_t'(0), LO}));
      step("second_arrival", .grant(A), .wake(A), .lanes(LOW_GROUP << PEER));

      // B was first. A may not jump the queue even when A alone fits.
      reset_case(); pairs_i = {K, 2'd1}; demand_i = pairs_i;
      available_i = K == 2 ? LO : '0; request_i = B; step("older_b", .park(B));
      if (N == 3) begin
        pairs_i[0] = 2; available_i = '1; request_i = A; step("oversubscribed", .reject(A));
        pairs_i[0] = 1; available_i = LO;
      end
      request_i = A; step("no_bypass", .park(A));
      available_i = '1; step("fifo", .grant(B), .wake(B));
      step("younger", .grant(A), .wake(A), .lanes({mask_t'(0), mask_t'(1) << K}));

      // A parked request must be withdrawn before granting in the same cycle.
      reset_case(); available_i = K == 2 ? LO : '0; request_i = AB; step("park_both", .park(AB));
      cancel_i = A; available_i = '1;
      step("cancel_waiter", .drop(A), .grant(B), .wake(B), .lanes({PEER == 2 ? NEXT : mask_t'(0), LO}));
      step("no_resurrection");
      reset_case(); available_i = '0; request_i = A; step("park_old", .park(A));
      owner_i[0] = NEW_OWNER; available_i = '1; step("replace_waiter", .drop(A));
      step("no_old_wake");

      // Non-contiguous assignment fills the whole pool, including 2+2 at N=4.
      reset_case(); available_i = K == 2 ? (LO | HI) : LO; request_i = AB;
      step("sparse", .grant(A), .park(B), .lanes({K == 2 ? HI : mask_t'(0), LO}));
      available_i = '1; step("fill", .grant(B), .wake(B), .lanes({PEER == 2 ? mask_t'(4) : mask_t'(0), NEXT}));
      chain_i = {PEER == 2 ? 2'b11 : 2'b01, SLOTS}; step("dual_route", .consume(chain_i));
      available_i = '0; end_i[1] = PEER == 2 ? 2'b11 : 2'b01; stored_i = end_i; settled_i = end_i;
      step("peer_only", .retire(B));
      if (N == 3) begin
        // A still holds two; a second two-wide phase on B cannot be funded.
        demand_i[1] = 2; phase_i[1]++; request_i = B; step("blocked_dependency", .reject(B));
      end
      end_i[0] = SLOTS; stored_i = end_i; settled_i = end_i; step("last_owner", .retire(A));
    end
    $display("T006_SIZE N=%0d edges=%0d", N, edges);
    done = 1;
  end
endmodule
