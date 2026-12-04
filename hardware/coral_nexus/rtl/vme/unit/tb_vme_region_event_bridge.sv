`timescale 1ns/1ps
module tb_vme_region_event_bridge
  import c033_event_pkg::*;
  import vme_region_pkg::*;
#(parameter int unsigned C = 2);
  logic clk = 0, rst_n = 0;
  always #5 clk = ~clk;

  logic [C-1:0][2:0] phase;
  logic [C-1:0][63:0] rid, gen;
  logic [C-1:0] ctx_reset, rdone_v, fail_v, rdone_ack, fail_ack;
  logic [C-1:0][63:0] rdone_id, fail_id, rdone_gen, fail_gen;
  logic [C-1:0][4:0] fail_code;
  logic av, ar, arej;
  event_key_t ak;
  logic [1:0] akind;
  word_t ap, af;
  logic cv, cr;
  completion_t co;
  logic fv, wv, wa, wr, wrej, wf;
  context_key_t wctx;
  word_t wcnt;
  event_key_t [3:0] wkeys;
  int errors = 0;

  logic [0:0] ev_cv;
  completion_t [0:0] ev_co;
  logic [0:0] ev_cr;
  logic ev_dok, ev_dfail, ev_park, ev_wrej;
  logic [0:0] ev_armed, ev_wok, ev_wfail;
  event_key_t qk;
  event_view_t qv;

  task automatic chk(input logic ok, input string s);
    if (!ok) begin errors++; $display("FAIL %s", s); end
  endtask

  vme_region_event_bridge #(.CONTEXT_COUNT(C), .GEN_W(64)) dut (
    .clk_i(clk), .rst_ni(rst_n),
    .lease_phase_i(phase), .ctx_region_id_i(rid), .ctx_gen_i(gen),
    .ctx_reset_i(ctx_reset),
    .region_done_valid_i(rdone_v), .region_done_id_i(rdone_id),
    .region_done_gen_i(rdone_gen), .region_done_ack_o(rdone_ack),
    .fail_term_valid_i(fail_v), .fail_term_id_i(fail_id),
    .fail_term_gen_i(fail_gen), .fail_term_code_i(fail_code),
    .fail_term_ack_o(fail_ack),
    .alloc_valid_o(av), .alloc_ready_i(ar), .alloc_reject_i(arej),
    .alloc_key_o(ak), .alloc_kind_o(akind), .alloc_producer_o(ap),
    .alloc_future_o(af),
    .comp_valid_o(cv), .comp_ready_i(cr), .comp_o(co),
    .fault_o(fv), .fault_ctx_o(),
    .wait_valid_o(wv), .wait_ctx_o(wctx), .wait_all_o(wa),
    .wait_count_o(wcnt), .wait_keys_o(wkeys),
    .wait_ready_i(wr), .wait_reject_i(wrej), .wait_fault_o(wf)
  );

  event_table #(
    .CONTEXT_COUNT(C), .FRONTIER(8), .OPERANDS(4), .SOURCES(1),
    .COUNTER_BITS(16), .TILE_ID(64'd0)
  ) u_ev (
    .clk_i(clk), .rst_ni(rst_n),
    .alloc_valid_i(av), .alloc_key_i(ak), .alloc_kind_i(akind),
    .alloc_producer_i(ap), .alloc_future_i(af),
    .alloc_ready_o(ar), .alloc_reject_o(arej),
    .comp_valid_i(ev_cv), .comp_i(ev_co), .comp_ready_o(ev_cr),
    .wait_valid_i(wv), .wait_all_i(wa), .wait_ctx_i(wctx),
    .wait_count_i(wcnt), .wait_keys_i(wkeys),
    .wait_ready_o(wr), .wait_reject_o(wrej),
    .direct_ok_o(ev_dok), .direct_fail_o(ev_dfail), .park_o(ev_park),
    .armed_o(ev_armed), .wake_ok_o(ev_wok), .wake_fail_o(ev_wfail),
    .fault_valid_i(1'b0), .fault_ctx_i('0),
    .query_key_i(qk), .query_o(qv),
    .counts_o(), .counts_seen_o(),
    .mark_events_i(1'b0), .mark_count_o(),
    .abandon_events_i(1'b0), .abandon_ready_o(), .live_events_o()
  );
  assign ev_cv[0] = cv;
  assign ev_co[0] = co;
  assign cr = ev_cr[0];

  task automatic step(); @(posedge clk); #1; endtask

  task automatic run_case(input logic is_fail);
    event_key_t saved;
    phase = '0; rid = '0; gen = '0; ctx_reset = '0;
    rdone_v = '0; fail_v = '0; rdone_id = '0; fail_id = '0;
    rdone_gen = '0; fail_gen = '0; fail_code = '0;
    qk = '0;
    phase[0] = PHASE_ACTIVE; rid[0] = 64'd5; gen[0] = 64'd7;
    #1;
    chk(av, "alloc offered");
    chk(ak.local_event_id == (64'h8000_0000_0000_0000 | 64'd5), "alloc key prefix");
    chk(ak.ctx.ctx_slot == 64'd0 && ak.ctx.ctx_generation == 64'd7, "alloc identity");
    chk(akind == EV_KIND_REGION_DONE && af == 64'd1, "alloc kind/fut");
    saved = ak;
    step();                       // alloc accepted by real event_table
    chk(!av, "alloc accepted once");
    // realistic terminal phase
    phase[0] = is_fail ? PHASE_CANCEL_DRAIN : PHASE_END_DRAIN;
    if (is_fail) begin
      fail_v[0] = 1; fail_id[0] = 64'd5; fail_gen[0] = 64'd7; fail_code[0] = 5'd3;
    end else begin
      rdone_v[0] = 1; rdone_id[0] = 64'd5; rdone_gen[0] = 64'd7;
    end
    #1;
    chk(cv, "completion offered");
    chk(co.key.local_event_id == (64'h8000_0000_0000_0000 | 64'd5), "completion key prefix");
    chk(is_fail ? (co.status == EV_ERROR && co.error_code == 64'd3)
                : (co.status == EV_DONE && co.error_code == 64'd0), "terminal status");
    if (is_fail) chk(fail_ack[0], "lease ack on completion");
    else          chk(rdone_ack[0], "lease ack on completion");
    step();                       // real event_table commits the completion
    chk(!cv, "completion consumed");
    qk = saved; #1;
    chk(qv.live && (is_fail ? (qv.status == EV_ERROR) : (qv.status == EV_DONE)), "committed terminal");
    #1;
    // internal WAIT consumes fut=1
    #1;
    chk(wv, "wait offered");
    chk(wkeys[0].local_event_id == (64'h8000_0000_0000_0000 | 64'd5), "wait key");
    chk(wcnt == 64'd1 && !wa, "single wait");
    step();                       // real event_table accepts the WAIT
    chk(!wv, "wait consumed");
    #1;
    qk = saved;
    #1;
    chk(!qv.live, "event live=0 after WAIT");
    rdone_v = '0; fail_v = '0;
    step();
  endtask

  initial begin
    phase='0; rid='0; gen='0; ctx_reset='0; rdone_v='0; fail_v='0;
    rdone_id='0; fail_id='0; rdone_gen='0; fail_gen='0; fail_code='0; qk='0;
    repeat (3) step(); rst_n = 1; step();
    run_case(1'b0);
    rst_n = 0; repeat (2) step(); rst_n = 1; step();
    run_case(1'b1);
    if (errors == 0) $display("C048_BRIDGE_PASS");
    else begin $display("C048_BRIDGE_FAIL %0d", errors); $fatal(1, "bridge test failed"); end
    $finish;
  end
endmodule
