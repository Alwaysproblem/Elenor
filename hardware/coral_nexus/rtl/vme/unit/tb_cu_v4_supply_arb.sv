// V4-24 standalone directed Verilator TB for production cu_v4_supply_arb +
// cu_v4_supply_arb_gate.
// Verifies:
//   1. Symmetric catch-up for both ctx 0 behind and ctx 1 behind.
//   2. Live two_granted normalization (N=3 2+1 & 9-bit 128+128=256 -> 128 without wrap).
//   3. Bounded MAX_STREAK=7 cap + exact streak=7 -> uncontested peer -> contested hold
//      (zero 7->0 wrap, <= 2 contested beats to recover, <= 8 beats overall).
//   4. Immediate direction-flip steering at streak=7 when peer becomes behind.
//   5. Contradiction / balanced / idle / cancel / VRF (stream=0) neutrality.
//   6. Uncontested beats (!both_ready) freeze streak without advancing or clearing.
`timescale 1ns/1ps
module tb_cu_v4_supply_arb;
  logic clk = 1'b0;
  always #5 clk = ~clk;

  logic rst_n;
  logic [1:0] live_i, cancel_i, stream_i;
  logic [1:0][63:0] phase_id_i;
  logic [1:0][1:0][3:0] mapping_i;
  logic [3:0][7:0] inst_filled_i;
  logic [2:0] arb_obs_i; // [2]=both_ready, [1]=accepted, [0]=sel_idx
  logic [1:0] supply_hint_o; // [1]=hint_valid, [0]=hint_ctx

  cu_v4_supply_arb #(.INSTANCES(4), .DEADBAND(1), .MAX_STREAK(7)) dut (
    .clk, .rst_n,
    .live_i, .cancel_i, .stream_i,
    .phase_id_i, .mapping_i,
    .inst_filled_i, .arb_obs_i,
    .supply_hint_o
  );

  // Direct combinational gate instance for contradiction check (c0_behind && c1_behind).
  logic g_en, g_br, g_c0, g_c1, g_sc, g_sm, g_ac, g_ax, g_cl;
  logic g_hv, g_hc, g_rst, g_inc, g_ld1, g_nsc;
  cu_v4_supply_arb_gate dut_gate (
    .enable_i(g_en), .both_ready_i(g_br), .c0_behind_i(g_c0), .c1_behind_i(g_c1),
    .streak_ctx_i(g_sc), .streak_at_max_i(g_sm), .accept_i(g_ac), .accept_ctx_i(g_ax),
    .clear_i(g_cl),
    .hint_valid_o(g_hv), .hint_ctx_o(g_hc),
    .next_streak_reset_o(g_rst), .next_streak_inc_o(g_inc),
    .next_streak_load1_o(g_ld1), .next_streak_ctx_o(g_nsc)
  );

  task automatic ck(input logic cond, input string msg);
    if (!cond) begin
      $fatal(1, "V4_24_ASSERT %s", msg);
    end
  endtask

  task automatic step_clk();
    @(posedge clk);
    #1;
  endtask

  task automatic reset_dut();
    rst_n = 1'b0;
    live_i = 2'b00;
    cancel_i = 2'b00;
    stream_i = 2'b00;
    phase_id_i = '0;
    mapping_i = '0;
    inst_filled_i = '0;
    arb_obs_i = 3'b000;
    step_clk();
    rst_n = 1'b1;
    #1;
  endtask

  // Helper simulating ContextIssueArbiter rr + supply_hint for one beat.
  logic rr_q;
  task automatic sim_beat(
    input logic r0, input logic r1, input logic accepted, output logic winner
  );
    logic both_rdy, rr_sel;
    both_rdy = r0 && r1;
    rr_sel = (rr_q ? (r1 ? 1'b1 : 1'b0) : (r0 ? 1'b0 : 1'b1));
    winner = (both_rdy && supply_hint_o[1]) ? supply_hint_o[0] : rr_sel;
    arb_obs_i = {both_rdy, accepted && (r0 || r1), winner};
    #1;
    step_clk();
    if (accepted && (r0 || r1)) rr_q = ~winner;
    arb_obs_i = 3'b000;
    #1;
  endtask

  logic w;
  int c0_wins, c1_wins;

  initial begin
    // -------------------------------------------------------------------------
    // T1: Direct gate contradiction check (c0_behind && c1_behind -> neutral)
    // -------------------------------------------------------------------------
    g_en = 1'b1; g_br = 1'b1; g_c0 = 1'b1; g_c1 = 1'b1;
    g_sc = 1'b0; g_sm = 1'b0; g_ac = 1'b0; g_ax = 1'b0; g_cl = 1'b0;
    #1;
    ck(g_hv === 1'b0 && g_hc === 1'b0, "contradiction: both behind must fail neutral");

    // -------------------------------------------------------------------------
    // T2: Idle / non-PRELOAD / single-ctx / cancel neutrality
    // -------------------------------------------------------------------------
    reset_dut();
    live_i = 2'b11; cancel_i = 2'b00; stream_i = 2'b01; // ctx1 VRF-only
    phase_id_i[0] = 64'd1; phase_id_i[1] = 64'd2;
    mapping_i[0][0] = 4'b0001; mapping_i[0][1] = 4'b0010;
    mapping_i[1][0] = 4'b0100; mapping_i[1][1] = 4'b1000;
    inst_filled_i[0] = 8'd40; inst_filled_i[1] = 8'd40;
    inst_filled_i[2] = 8'd0;  inst_filled_i[3] = 8'd0;
    #1;
    ck(supply_hint_o === 2'b00, "enable_guard: VRF-only stream=01 must be neutral");

    stream_i = 2'b11;
    cancel_i = 2'b10;
    #1;
    ck(supply_hint_o === 2'b00, "enable_guard: cancelled ctx must be neutral");

    cancel_i = 2'b00;
    phase_id_i[1] = 64'd0;
    #1;
    ck(supply_hint_o === 2'b00, "enable_guard: phase_id==0 must be neutral");

    // -------------------------------------------------------------------------
    // T3: Balanced equality & N=3 (2+1) live two_granted normalization + 9-bit 256->128
    // -------------------------------------------------------------------------
    phase_id_i[1] = 64'd2;
    // N=3 (2+1): ctx0 owns inst 0,1 (two_granted=1); ctx1 owns inst 2 only (two_granted=0).
    mapping_i[0][0] = 4'b0001; mapping_i[0][1] = 4'b0010;
    mapping_i[1][0] = 4'b0100; mapping_i[1][1] = 4'b0000;
    // ctx0 sum = 128 + 128 = 256 -> avg = 128 (MUST NOT wrap 8-bit to 0!); ctx1 avg = 128 -> balanced!
    inst_filled_i[0] = 8'd128; inst_filled_i[1] = 8'd128;
    inst_filled_i[2] = 8'd128; inst_filled_i[3] = 8'd0;
    #1;
    ck(supply_hint_o === 2'b00, "norm_9bit: 128+128=256 avg 128 == 128 must be balanced");
    // Drop ctx1 to 127 -> ctx1 behind!
    inst_filled_i[2] = 8'd127;
    #1;
    ck(supply_hint_o === 2'b11, "norm_9bit: avg0=128 > avg1=127 must hint ctx1");
    // Now ctx0 has 128+124=252 -> avg=126 < ctx1=127 -> ctx0 behind!
    inst_filled_i[1] = 8'd124;
    #1;
    ck(supply_hint_o === 2'b10, "norm_9bit: avg0=126 < avg1=127 must hint ctx0");

    // -------------------------------------------------------------------------
    // T4: Bounded MAX_STREAK=7 cap + exact streak=7 -> uncontested peer -> contested hold
    // -------------------------------------------------------------------------
    reset_dut();
    rr_q = 1'b0;
    live_i = 2'b11; cancel_i = 2'b00; stream_i = 2'b11;
    phase_id_i[0] = 64'd1; phase_id_i[1] = 64'd2;
    mapping_i[0][0] = 4'b0001; mapping_i[0][1] = 4'b0010;
    mapping_i[1][0] = 4'b0100; mapping_i[1][1] = 4'b1000;
    inst_filled_i[0] = 8'd40; inst_filled_i[1] = 8'd40;
    inst_filled_i[2] = 8'd0;  inst_filled_i[3] = 8'd0; // ctx1 behind
    #1;

    // Uncontested ctx1 beats must NOT advance streak!
    for (int k = 0; k < 5; k++) begin
      sim_beat(1'b0, 1'b1, 1'b1, w);
      ck(w === 1'b1, "both_ready_gate: uncontested ctx1 must win");
    end
    // Now ctx1 must STILL get a full 7 contested hints (streak was 0 after uncontested beats)!
    for (int k = 0; k < 7; k++) begin
      ck(supply_hint_o === 2'b11, "both_ready_gate: streak must remain 0 after uncontested beats");
      sim_beat(1'b1, 1'b1, 1'b1, w);
      ck(w === 1'b1, "cap_check: ctx1 should win contested beat 0..6");
    end
    // After 7 contested wins by ctx1, streak_q == 7, streak_ctx == 1, rr_q == 0.
    // Hint MUST be suppressed (capped)!
    ck(supply_hint_o === 2'b00, "streak_cap: hint must suppress at streak==7 for same ctx");

    // CRITICAL BLOCKER-2 SEQUENCE:
    // Inject an uncontested ctx0 beat (r0=1, r1=0): rr_q flips 0 -> 1 while streak holds at 7!
    sim_beat(1'b1, 1'b0, 1'b1, w);
    ck(w === 1'b0, "uncontested_hold: uncontested ctx0 must win");
    ck(rr_q === 1'b1, "uncontested_hold: rr_q must flip to 1");
    ck(supply_hint_o === 2'b00, "uncontested_hold: streak must remain capped at 7");

    // Next contested beat: hint_valid==0, so rr_q==1 picks ctx1 and flips rr_q -> 0.
    // streak_q MUST HOLD at 7 (NOT wrap 7->0!), so hint_valid stays 0!
    sim_beat(1'b1, 1'b1, 1'b1, w);
    ck(w === 1'b1, "wrap_guard: rr=1 picks ctx1 on beat 1");
    ck(supply_hint_o === 2'b00, "wrap_guard: streak=7 must hold without wrapping to 0");

    // Very next contested beat: hint_valid is STILL 0, rr_q==0 -> ctx0 MUST win immediately!
    sim_beat(1'b1, 1'b1, 1'b1, w);
    ck(w === 1'b0, "wrap_guard: ctx0 must win on beat 2 after uncontested hold");

    // -------------------------------------------------------------------------
    // T5: Direction flip at streak==7 must immediately steer to peer (ctx0)
    // -------------------------------------------------------------------------
    reset_dut();
    rr_q = 1'b0;
    live_i = 2'b11; cancel_i = 2'b00; stream_i = 2'b11;
    phase_id_i[0] = 64'd1; phase_id_i[1] = 64'd2;
    mapping_i[0][0] = 4'b0001; mapping_i[0][1] = 4'b0010;
    mapping_i[1][0] = 4'b0100; mapping_i[1][1] = 4'b1000;
    inst_filled_i[0] = 8'd40; inst_filled_i[1] = 8'd40;
    inst_filled_i[2] = 8'd0;  inst_filled_i[3] = 8'd0;
    #1;
    for (int k = 0; k < 7; k++) sim_beat(1'b1, 1'b1, 1'b1, w);
    ck(supply_hint_o === 2'b00, "dir_flip: ctx1 capped at 7");
    // Flip occupancy: now ctx0 is behind!
    inst_filled_i[0] = 8'd10; inst_filled_i[1] = 8'd10;
    inst_filled_i[2] = 8'd50; inst_filled_i[3] = 8'd50;
    #1;
    ck(supply_hint_o === 2'b10, "dir_flip: ctx0 behind must immediately get hint even when ctx1 is at streak=7");

    // Verify full 16-beat symmetry for ctx0 behind (exact 7:1 ratio, 2 wins for ctx1, 14 for ctx0).
    reset_dut();
    rr_q = 1'b1;
    live_i = 2'b11; cancel_i = 2'b00; stream_i = 2'b11;
    phase_id_i[0] = 64'd1; phase_id_i[1] = 64'd2;
    mapping_i[0][0] = 4'b0001; mapping_i[0][1] = 4'b0010;
    mapping_i[1][0] = 4'b0100; mapping_i[1][1] = 4'b1000;
    inst_filled_i[0] = 8'd0;  inst_filled_i[1] = 8'd0;
    inst_filled_i[2] = 8'd40; inst_filled_i[3] = 8'd40;
    #1;
    c0_wins = 0; c1_wins = 0;
    for (int k = 0; k < 16; k++) begin
      sim_beat(1'b1, 1'b1, 1'b1, w);
      if (w == 1'b0) c0_wins++; else c1_wins++;
    end
    ck(c0_wins == 14 && c1_wins == 2, "symmetry_7to1: expected 14:2 ctx0:ctx1 over 16 beats");

    // Disable mid-streak -> must reset streak to 0!
    live_i = 2'b01;
    #1;
    ck(supply_hint_o === 2'b00, "enable_guard: single live ctx must be neutral");
    step_clk();
    live_i = 2'b11;
    #1;
    ck(supply_hint_o === 2'b10, "enable_guard: re-enable resumes fresh steering");

    // -------------------------------------------------------------------------
    // T6 (R09): Accepted-opportunity bound verification across:
    //   (a) continuous 64-beat both-ready run (inter-service gap <= 8 opportunities)
    //   (b) intermittent accepted=0 backpressure (unaccepted cycles do not advance streak)
    //   (c) mid-streak hint flip when behind-context swaps
    //   (d) re-entry after cancel & phase-change
    // -------------------------------------------------------------------------
    reset_dut();
    rr_q = 1'b0;
    live_i = 2'b11; cancel_i = 2'b00; stream_i = 2'b11;
    phase_id_i[0] = 64'd10; phase_id_i[1] = 64'd20;
    mapping_i[0][0] = 4'b0001; mapping_i[0][1] = 4'b0010;
    mapping_i[1][0] = 4'b0100; mapping_i[1][1] = 4'b1000;
    inst_filled_i[0] = 8'd48; inst_filled_i[1] = 8'd48;
    inst_filled_i[2] = 8'd0;  inst_filled_i[3] = 8'd0; // ctx1 behind
    #1;
    begin
      int gap0, gap1, max_gap0, max_gap1;
      gap0 = 0; gap1 = 0; max_gap0 = 0; max_gap1 = 0;
      for (int k = 0; k < 64; k++) begin
        // Inject intermittent accepted=0 backpressure every 3rd beat: must NOT change hint or streak!
        if ((k % 3) == 1) begin
          logic [1:0] hint_before;
          hint_before = supply_hint_o;
          sim_beat(1'b1, 1'b1, 1'b0, w);
          ck(supply_hint_o === hint_before, "r09_backpressure: accepted=0 must not perturb hint/streak");
        end
        sim_beat(1'b1, 1'b1, 1'b1, w);
        if (w == 1'b0) begin
          gap0 = 0;
          gap1++;
        end else begin
          gap1 = 0;
          gap0++;
        end
        if (gap0 > max_gap0) max_gap0 = gap0;
        if (gap1 > max_gap1) max_gap1 = gap1;
      end
      ck(max_gap0 <= 7 && max_gap1 <= 7,
         "r09_opp_bound: consecutive peer wins must stay <= 7 (service within 8 accepted opportunities)");
    end

    // Mid-streak hint flip (after 4 wins by ctx1, swap occupancy so ctx0 is behind).
    reset_dut();
    rr_q = 1'b0;
    live_i = 2'b11; cancel_i = 2'b00; stream_i = 2'b11;
    phase_id_i[0] = 64'd11; phase_id_i[1] = 64'd21;
    mapping_i[0][0] = 4'b0001; mapping_i[0][1] = 4'b0010;
    mapping_i[1][0] = 4'b0100; mapping_i[1][1] = 4'b1000;
    inst_filled_i[0] = 8'd40; inst_filled_i[1] = 8'd40;
    inst_filled_i[2] = 8'd0;  inst_filled_i[3] = 8'd0;
    #1;
    for (int k = 0; k < 4; k++) begin
      sim_beat(1'b1, 1'b1, 1'b1, w);
      ck(w === 1'b1, "r09_flip: ctx1 wins before swap");
    end
    inst_filled_i[0] = 8'd4;  inst_filled_i[1] = 8'd4;
    inst_filled_i[2] = 8'd40; inst_filled_i[3] = 8'd40;
    #1;
    ck(supply_hint_o === 2'b10, "r09_flip: mid-streak swap must immediately hint ctx0");
    for (int k = 0; k < 7; k++) begin
      sim_beat(1'b1, 1'b1, 1'b1, w);
      ck(w === 1'b0, "r09_flip: ctx0 gets bounded 7 wins after swap");
    end
    ck(supply_hint_o === 2'b00, "r09_flip: ctx0 must cap at streak=7 after mid-streak swap");

    // Re-entry after cancel & phase-id change resets streak cleanly.
    cancel_i = 2'b01;
    #1;
    ck(supply_hint_o === 2'b00, "r09_reentry: cancel must force neutral");
    step_clk();
    cancel_i = 2'b00;
    phase_id_i[0] = 64'd12;
    #1;
    ck(supply_hint_o === 2'b10, "r09_reentry: re-entry after cancel/phase-change resumes clean steering");

    $display("V4_24_PASS tb_cu_v4_supply_arb");
    $finish;
  end
endmodule
