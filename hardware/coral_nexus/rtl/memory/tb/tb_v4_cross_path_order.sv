// tb_v4_cross_path_order.sv — V4-10 directed W4 bench for cu_v4_cross_order_gate
// and lsu_mslot.sv cross-path scalar <-> vector ordering over the REAL l1_bank.
//
// Scenarios:
//   T0  Reset & dual-Context window install (linear 32B + multi-bank 4B stripe).
//   T1  RAW sw->vle32 and partial sh->vle16 with concurrent presentation.
//   T2  RAW vse16->lhu with concurrent presentation.
//   T3  WAR lhu->vse16 under held scalar read response (rsp_ready_i=0) +
//       disjoint vector write completes BEFORE held read drains.
//   T4  WAR vle16->sh under held vector read response (vec_rsp_ready_i=0) +
//       disjoint scalar write completes BEFORE held read drains.
//   T5  WAW both directions (sw->vse, vse->sh) across multi-bank unaligned
//       stripe boundaries.
//   T6  RAR concurrent sharing (non-blocking overlapping reads).
//   T7  MFE (spm_req_i) starvation-freedom at vec_rot=0 with sl blocked behind
//       active multi-compound vector (cyclic (pick+1)%3 fallback).
//   T8  Started multi-compound vector drain (v_comp>0) under closed gate,
//       cancel, and overlapping older-seq scalar record.
//   T9  Unstarted-cancel regression (sv_vec_cancel_hold): cancel at V_ACQ with
//       v_comp==0 while gate closed, then reopen -> clean ISOLATED, zero hang.
//   T10 Dual-Context isolation: ctx0 cross-path block never stalls ctx1.
//
// Prints V4_10_PASS tb_v4_cross_path_order checks=<N> only on zero errors.
`timescale 1ns/1ps

module tb_v4_cross_path_order
  import c029_params_pkg::*;
  import c031_lsu_pkg::*;
#(
  parameter int CONTEXT_COUNT = C2_CONTEXTS
);

  localparam int unsigned USER0 = SYSTEM_RESERVED_BYTES;

  logic clk;
  logic rst_n;

  logic [CONTEXT_COUNT-1:0] req_valid_i, req_ready_o;
  request_t req_i [CONTEXT_COUNT];
  logic [CONTEXT_COUNT-1:0] rsp_valid_o, rsp_ready_i;
  completion_t rsp_o [CONTEXT_COUNT];
  logic [CONTEXT_COUNT-1:0] cancel_i;
  logic [15:0] cancel_generation_i [CONTEXT_COUNT];
  logic config_valid_i, config_ready_o, config_reject_o;
  logic [31:0] config_context_i;
  logic [15:0] config_generation_i;
  window_t config_windows_i [SLOT_COUNT];
  logic issue_enable_i;
  cache_port_request_t cp_i;
  cache_port_response_t cp_o;
  logic cache_quiescent_i;
  logic profile_valid_i;
  logic [$clog2(PROFILE_COUNT)-1:0] profile_index_i;
  logic [31:0] profile_generation_i;
  logic profile_ack_o, profile_reject_o;
  logic [$clog2(PROFILE_COUNT)-1:0] bank_profile_o;
  logic [CONTEXT_COUNT-1:0] cache_req_valid_o, cache_req_ready_i;
  cache_request_t cache_req_o [CONTEXT_COUNT];
  logic [CONTEXT_COUNT-1:0] cache_rsp_valid_i, cache_rsp_ready_o;
  cache_response_t cache_rsp_i [CONTEXT_COUNT];
  logic [31:0] outstanding_o [CONTEXT_COUNT];
  logic [63:0] accepted_o [CONTEXT_COUNT], terminal_o [CONTEXT_COUNT];
  logic [63:0] wait_bank_o [CONTEXT_COUNT], wait_mshr_o [CONTEXT_COUNT];
  logic [63:0] stale_o [CONTEXT_COUNT];
  logic [BANK_COUNT-1:0] bank_busy_o;
  logic invariant_error_o;
  spm_request_t spm_req_i [CONTEXT_COUNT];
  spm_response_t spm_rsp_o [CONTEXT_COUNT];
  logic [CONTEXT_COUNT-1:0] inv_valid_i, inv_ready_o;
  logic [CONTEXT_COUNT-1:0][BANK_W-1:0] inv_bank_i;
  logic [CONTEXT_COUNT-1:0][ADDR_W-1:0] inv_addr_i;
  logic [CONTEXT_COUNT-1:0][SPM_LEN_W-1:0] inv_len_i;
  logic [CONTEXT_COUNT-1:0] inv_ack_o, inv_rej_o;
  logic [CONTEXT_COUNT-1:0][2:0] inv_rej_code_o;
  logic [63:0] spm_accepted_o [CONTEXT_COUNT], spm_terminal_o [CONTEXT_COUNT];

  logic [CONTEXT_COUNT-1:0] vec_req_valid_i, vec_req_ready_o;
  vec_request_t vec_req_i [CONTEXT_COUNT];
  logic [CONTEXT_COUNT-1:0] vec_rsp_valid_o, vec_rsp_ready_i;
  vec_response_t vec_rsp_o [CONTEXT_COUNT];
  logic [63:0] vec_accepted_o [CONTEXT_COUNT], vec_terminal_o [CONTEXT_COUNT];
  logic [63:0] vec_fault_o [CONTEXT_COUNT];
  logic [CONTEXT_COUNT-1:0] vec_busy_o;

  lsu_mslot #(
    .CONTEXT_COUNT (CONTEXT_COUNT),
    .WINDOW_COUNT  (SLOT_COUNT)
  ) dut (
    .clk                 (clk),
    .rst_n               (rst_n),
    .req_valid_i         (req_valid_i),
    .req_ready_o         (req_ready_o),
    .req_i               (req_i),
    .rsp_valid_o         (rsp_valid_o),
    .rsp_ready_i         (rsp_ready_i),
    .rsp_o               (rsp_o),
    .cancel_i            (cancel_i),
    .cancel_generation_i (cancel_generation_i),
    .config_valid_i      (config_valid_i),
    .config_ready_o      (config_ready_o),
    .config_reject_o     (config_reject_o),
    .config_context_i    (config_context_i),
    .config_generation_i (config_generation_i),
    .config_windows_i    (config_windows_i),
    .issue_enable_i      (issue_enable_i),
    .cp_i                (cp_i),
    .cp_o                (cp_o),
    .cache_quiescent_i   (cache_quiescent_i),
    .profile_valid_i     (profile_valid_i),
    .profile_index_i     (profile_index_i),
    .profile_generation_i(profile_generation_i),
    .profile_ack_o       (profile_ack_o),
    .profile_reject_o    (profile_reject_o),
    .bank_profile_o      (bank_profile_o),
    .cache_req_valid_o   (cache_req_valid_o),
    .cache_req_ready_i   (cache_req_ready_i),
    .cache_req_o         (cache_req_o),
    .cache_rsp_valid_i   (cache_rsp_valid_i),
    .cache_rsp_ready_o   (cache_rsp_ready_o),
    .cache_rsp_i         (cache_rsp_i),
    .spm_req_i           (spm_req_i),
    .spm_rsp_o           (spm_rsp_o),
    .vec_req_valid_i     (vec_req_valid_i),
    .vec_req_ready_o     (vec_req_ready_o),
    .vec_req_i           (vec_req_i),
    .vec_rsp_valid_o     (vec_rsp_valid_o),
    .vec_rsp_ready_i     (vec_rsp_ready_i),
    .vec_rsp_o           (vec_rsp_o),
    .vec_accepted_o      (vec_accepted_o),
    .vec_terminal_o      (vec_terminal_o),
    .vec_fault_o         (vec_fault_o),
    .vec_busy_o          (vec_busy_o),
    .inv_valid_i         (inv_valid_i),
    .inv_ready_o         (inv_ready_o),
    .inv_bank_i          (inv_bank_i),
    .inv_addr_i          (inv_addr_i),
    .inv_len_i           (inv_len_i),
    .inv_ack_o           (inv_ack_o),
    .inv_rej_o           (inv_rej_o),
    .inv_rej_code_o      (inv_rej_code_o),
    .spm_accepted_o      (spm_accepted_o),
    .spm_terminal_o      (spm_terminal_o),
    .outstanding_o       (outstanding_o),
    .accepted_o          (accepted_o),
    .terminal_o          (terminal_o),
    .wait_bank_o         (wait_bank_o),
    .wait_mshr_o         (wait_mshr_o),
    .stale_o             (stale_o),
    .bank_busy_o         (bank_busy_o),
    .invariant_error_o   (invariant_error_o)
  );

  always #5 clk = ~clk;

  int errors;
  int checks;

  initial begin
    #2_000_000;
    $error("V4_10_ASSERT tb_v4_cross_path_order timeout");
    $fatal(1);
  end

  task automatic check_cond(input logic cond, input string msg);
    begin
      checks = checks + 1;
      if (cond !== 1'b1) begin
        errors = errors + 1;
        $error("V4_10_ASSERT tb_v4_cross_path_order %s", msg);
      end
    end
  endtask

  task automatic check_u32(input logic [31:0] got, input logic [31:0] exp, input string msg);
    begin
      checks = checks + 1;
      if (got !== exp) begin
        errors = errors + 1;
        $error("V4_10_ASSERT tb_v4_cross_path_order %s: got=0x%08x exp=0x%08x", msg, got, exp);
      end
    end
  endtask

  task automatic tick(input int n);
    begin
      for (int i = 0; i < n; i++) @(posedge clk);
      #1;
    end
  endtask

  task automatic win_set(input int idx, input logic valid, input logic [31:0] base,
                         input logic [31:0] size, input logic [31:0] spm,
                         input logic [31:0] stripe);
    begin
      config_windows_i[idx] = '0;
      config_windows_i[idx].valid = valid;
      config_windows_i[idx].readable = valid;
      config_windows_i[idx].writable = valid;
      config_windows_i[idx].cached = 1'b0;
      config_windows_i[idx].base = base;
      config_windows_i[idx].size = size;
      config_windows_i[idx].spm_base = spm;
      config_windows_i[idx].stripe_bytes = stripe;
    end
  endtask

  task automatic install_ctx(input int c, input logic [15:0] gen,
                             input logic [31:0] spm0, input logic [31:0] spm1);
    begin
      @(negedge clk);
      for (int w = 0; w < SLOT_COUNT; w++) win_set(w, 1'b0, 32'd0, 32'd0, 32'd0, 32'd1);
      win_set(0, 1'b1, 32'h0000_1000, 32'h0000_1000, spm0, 32'd32);
      win_set(1, 1'b1, 32'h0000_8000, 32'h0000_1000, spm1, 32'd4);
      config_valid_i = 1'b1;
      config_context_i = 32'(c);
      config_generation_i = gen;
      @(posedge clk);
      #1;
      check_cond(!config_reject_o, $sformatf("install_ctx(%0d) rejected", c));
      @(negedge clk);
      config_valid_i = 1'b0;
      tick(1);
    end
  endtask

  function automatic request_t mk_sreq(input int c, input logic [15:0] gen,
                                       input logic [31:0] seq, input logic wr,
                                       input logic [31:0] addr, input logic [2:0] bc,
                                       input logic [31:0] wdata);
    request_t r;
    r = '0;
    r.owner.ctx_slot = 32'(c);
    r.owner.ctx_generation = gen;
    r.owner.owner_op_seq = seq;
    r.owner.subop_id = 8'd0;
    r.pc = 32'h1000 + (seq << 2);
    r.address = addr;
    r.data = wdata;
    r.rd = 5'd1;
    r.byte_count = bc;
    r.write = wr;
    r.unsigned_load = 1'b1;
    r.float_reg = 1'b0;
    r.fence = 1'b0;
    return r;
  endfunction

  function automatic vec_request_t mk_vreq(input int c, input logic [15:0] gen,
                                           input logic [31:0] seq, input logic wr,
                                           input logic [31:0] addr, input logic [31:0] wmask,
                                           input logic [255:0] wdata);
    vec_request_t r;
    r = '0;
    r.owner.ctx_slot = 32'(c);
    r.owner.ctx_generation = gen;
    r.owner.owner_op_seq = seq;
    r.owner.subop_id = 8'd0;
    r.pc = 32'h2000 + (seq << 2);
    r.address = addr;
    r.write = wr;
    r.size = 6'd32;
    r.wmask = wmask;
    r.wdata = wdata;
    return r;
  endfunction

  task automatic push_scalar(input int c, input request_t r);
    int guard;
    begin
      @(negedge clk);
      req_i[c] = r;
      req_valid_i[c] = 1'b1;
      guard = 0;
      while (guard < 200) begin
        @(posedge clk);
        if (req_ready_o[c]) break;
        guard = guard + 1;
      end
      check_cond(guard < 200, "push_scalar handshake timeout");
      @(negedge clk);
      req_valid_i[c] = 1'b0;
    end
  endtask

  task automatic push_vec(input int c, input vec_request_t r);
    int guard;
    begin
      @(negedge clk);
      vec_req_i[c] = r;
      vec_req_valid_i[c] = 1'b1;
      guard = 0;
      while (guard < 200) begin
        @(posedge clk);
        if (vec_req_ready_o[c]) break;
        guard = guard + 1;
      end
      check_cond(guard < 200, "push_vec handshake timeout");
      @(negedge clk);
      vec_req_valid_i[c] = 1'b0;
    end
  endtask

  task automatic wait_scalar_rsp(input int c, output completion_t out_rsp);
    int guard;
    begin
      guard = 0;
      while (guard < 400) begin
        #1;
        if (rsp_valid_o[c]) begin
          out_rsp = rsp_o[c];
          @(negedge clk);
          rsp_ready_i[c] = 1'b1;
          @(posedge clk);
          @(negedge clk);
          rsp_ready_i[c] = 1'b0;
          return;
        end
        @(posedge clk);
        guard = guard + 1;
      end
      check_cond(1'b0, "wait_scalar_rsp timeout");
      out_rsp = '0;
    end
  endtask

  task automatic wait_vec_rsp(input int c, output vec_response_t out_rsp);
    int guard;
    begin
      guard = 0;
      while (guard < 400) begin
        #1;
        if (vec_rsp_valid_o[c]) begin
          out_rsp = vec_rsp_o[c];
          @(negedge clk);
          vec_rsp_ready_i[c] = 1'b1;
          @(posedge clk);
          @(negedge clk);
          vec_rsp_ready_i[c] = 1'b0;
          return;
        end
        @(posedge clk);
        guard = guard + 1;
      end
      check_cond(1'b0, "wait_vec_rsp timeout");
      out_rsp = '0;
    end
  endtask

  task automatic seed_row(input int c, input logic [15:0] gen, input logic [31:0] seq,
                          input logic [31:0] addr, input logic [7:0] fill);
    logic [255:0] row;
    vec_response_t vr;
    begin
      for (int b = 0; b < 32; b++) row[8*b +: 8] = fill;
      push_vec(c, mk_vreq(c, gen, seq, 1'b1, addr, 32'hFFFF_FFFF, row));
      wait_vec_rsp(c, vr);
      check_cond(vr.final_state == COMPLETED, "seed_row failed");
    end
  endtask

  // Execute one single-beat SPM (MFE) write on context c and verify acceptance.
  task automatic run_spm_write_expect_first_cycle(input int c, input logic [31:0] spm_addr,
                                                  input logic [63:0] txn_id);
    int guard;
    logic accepted_first;
    logic [SPM_HOLDER_GEN_W-1:0] spm_gen;
    begin
      @(negedge clk);
      spm_req_i[c] = '0;
      spm_req_i[c].valid = 1'b1;
      spm_req_i[c].write = 1'b1;
      spm_req_i[c].txn_id = txn_id;
      spm_req_i[c].seg_count = 1;
      spm_req_i[c].seg_bank[0] = '0;
      spm_req_i[c].seg_addr[0] = spm_addr[15:0];
      spm_req_i[c].seg_len[0] = 17'd4;
      spm_req_i[c].wvalid = 1'b1;
      spm_req_i[c].wdata = 256'h5A5A_5A5A;
      spm_req_i[c].rready = 1'b1;
      issue_enable_i = 1'b1;
      #1;
      // At vec_rot==0 with sl blocked by sv_sl_block, cyclic (pick+1)%3 MUST grant
      // spm_on FIRST before vec_on!
      accepted_first = spm_rsp_o[c].ready && !dut.vec_acc[c];
      spm_gen = spm_rsp_o[c].generation;
      check_cond(accepted_first, "T7 MFE starved at vec_rot=0 when scalar blocked");
      @(posedge clk);
      @(negedge clk);
      spm_req_i[c].valid = 1'b0;
      guard = 0;
      while (guard < 100) begin
        #1;
        if (spm_rsp_o[c].done) break;
        @(posedge clk);
        guard = guard + 1;
      end
      check_cond(guard < 100, "T7 MFE write done timeout");
      @(negedge clk);
      spm_req_i[c].wvalid = 1'b0;
      spm_req_i[c].fvalid = 1'b1;
      spm_req_i[c].fin_generation = spm_gen;
      guard = 0;
      while (guard < 50) begin
        @(posedge clk);
        if (spm_rsp_o[c].fin_ack) break;
        guard = guard + 1;
      end
      check_cond(guard < 50, "T7 MFE fin_ack timeout");
      @(negedge clk);
      spm_req_i[c] = '0;
    end
  endtask

  initial begin : main_test
    completion_t sr;
    vec_response_t vr;
    logic [255:0] vdata;
    logic got_sr, got_vr;
    int guard;

    clk = 1'b0;
    rst_n = 1'b0;
    errors = 0;
    checks = 0;
    config_valid_i = 1'b0;
    config_context_i = 32'd0;
    config_generation_i = 16'd0;
    for (int w = 0; w < SLOT_COUNT; w++) config_windows_i[w] = '0;
    issue_enable_i = 1'b1;
    cp_i = '0;
    cache_quiescent_i = 1'b1;
    profile_valid_i = 1'b0;
    profile_index_i = '0;
    profile_generation_i = 32'd0;
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      req_valid_i[c] = 1'b0;
      req_i[c] = '0;
      rsp_ready_i[c] = 1'b0;
      cancel_i[c] = 1'b0;
      cancel_generation_i[c] = 16'd0;
      cache_req_ready_i[c] = 1'b1;
      cache_rsp_valid_i[c] = 1'b0;
      cache_rsp_i[c] = '0;
      spm_req_i[c] = '0;
      vec_req_valid_i[c] = 1'b0;
      vec_req_i[c] = '0;
      vec_rsp_ready_i[c] = 1'b0;
      inv_valid_i[c] = 1'b0;
      inv_bank_i[c] = '0;
      inv_addr_i[c] = '0;
      inv_len_i[c] = '0;
    end

    tick(4);
    rst_n = 1'b1;
    tick(2);

    // T0: install ctx0 & ctx1 windows (ctx0 linear @ USER0, stripe @ USER0+0x2000;
    // ctx1 linear @ USER0+0x4000, stripe @ USER0+0x6000).
    install_ctx(0, 16'd1, USER0, USER0 + 32'h2000);
    if (CONTEXT_COUNT > 1) install_ctx(1, 16'd2, USER0 + 32'h4000, USER0 + 32'h6000);

    // ------------------------------------------------------------------
    // T1: RAW sw->vle32 and sh->vle16 with concurrent presentation.
    // Force vec_rot[0]=2 first by letting an MFE or scalar go? Actually seed_row
    // leaves vec_rot=0, then a scalar leaves vec_rot=1, then we test BOTH
    // sw->vle32 when vec would otherwise win (vec_rot=2 after spm, OR push vec
    // BEFORE sw while issue_enable=0 so vec is ready first).
    seed_row(0, 16'd1, 32'd1, 32'h1000, 8'h11);
    // Advance vec_rot[0] to 2 via a single scalar write on disjoint addr 0x1100
    // (Wait: bp_acc sets vec_rot<=1; spm_acc sets vec_rot<=2).
    // Even simpler: push younger vle (seq=11) FIRST while issue_enable=0, then
    // push older sw (seq=10). Wait: if vec_rot==2 (or we hold sw vs vle), verify
    // sv_vec_block[0]==1 and vle sees 0xDEADBEEF!
    // Force vec_rot[0]=2 by doing a dummy SPM write on disjoint addr.
    begin
      logic [SPM_HOLDER_GEN_W-1:0] dgen;
      @(negedge clk);
      spm_req_i[0] = '0;
      spm_req_i[0].valid = 1'b1;
      spm_req_i[0].write = 1'b1;
      spm_req_i[0].txn_id = 64'h9001;
      spm_req_i[0].seg_count = 1;
      spm_req_i[0].seg_bank[0] = '0;
      spm_req_i[0].seg_addr[0] = 16'(USER0 + 32'h0500);
      spm_req_i[0].seg_len[0] = 17'd4;
      spm_req_i[0].wvalid = 1'b1;
      spm_req_i[0].wdata = 256'h1;
      spm_req_i[0].rready = 1'b1;
      #1;
      dgen = spm_rsp_o[0].generation;
      @(posedge clk);
      @(negedge clk);
      spm_req_i[0].valid = 1'b0;
      while (!spm_rsp_o[0].done) @(posedge clk);
      @(negedge clk);
      spm_req_i[0].wvalid = 1'b0;
      spm_req_i[0].fvalid = 1'b1;
      spm_req_i[0].fin_generation = dgen;
      while (!spm_rsp_o[0].fin_ack) @(posedge clk);
      @(negedge clk);
      spm_req_i[0] = '0;
    end
    tick(1);
    check_cond(dut.vec_rot[0] == 2'd2, "T1 precondition vec_rot==2");

    @(negedge clk);
    issue_enable_i = 1'b0;
    push_scalar(0, mk_sreq(0, 16'd1, 32'd10, 1'b1, 32'h1000, 3'd4, 32'hDEAD_BEEF));
    push_vec(0, mk_vreq(0, 16'd1, 32'd11, 1'b0, 32'h1000, 32'h0000_000F, '0));
    tick(1);
    check_cond(dut.sv_vec_block[0] == 1'b1, "T1 sv_vec_block must hold younger vle behind older sw");
    @(negedge clk);
    issue_enable_i = 1'b1;
    got_sr = 1'b0;
    got_vr = 1'b0;
    guard = 0;
    while ((!got_sr || !got_vr) && guard < 300) begin
      #1;
      if (rsp_valid_o[0] && !got_sr) begin
        sr = rsp_o[0];
        got_sr = 1'b1;
        @(negedge clk); rsp_ready_i[0] = 1'b1; @(posedge clk); @(negedge clk); rsp_ready_i[0] = 1'b0;
      end else if (vec_rsp_valid_o[0] && !got_vr) begin
        vr = vec_rsp_o[0];
        got_vr = 1'b1;
        @(negedge clk); vec_rsp_ready_i[0] = 1'b1; @(posedge clk); @(negedge clk); vec_rsp_ready_i[0] = 1'b0;
      end else begin
        @(posedge clk);
      end
      guard = guard + 1;
    end
    check_cond(got_sr && got_vr, "T1 sw->vle both complete");
    check_u32(vr.data[31:0], 32'hDEAD_BEEF, "T1 RAW sw->vle32 visibility");

    // Partial 2B sh -> vle16.v
    @(negedge clk);
    issue_enable_i = 1'b0;
    push_scalar(0, mk_sreq(0, 16'd1, 32'd12, 1'b1, 32'h1006, 3'd2, 32'h0000_CAFE));
    push_vec(0, mk_vreq(0, 16'd1, 32'd13, 1'b0, 32'h1000, 32'h0000_00FF, '0));
    tick(1);
    check_cond(dut.sv_vec_block[0] == 1'b1, "T1 partial sh->vle16 must block younger vle");
    @(negedge clk);
    issue_enable_i = 1'b1;
    wait_scalar_rsp(0, sr);
    wait_vec_rsp(0, vr);
    check_u32(vr.data[63:32], 32'hCAFE_1111, "T1 partial sh->vle16 visibility");

    // ------------------------------------------------------------------
    // T2: RAW vse16->lhu with concurrent presentation (vec_rot==0 prefers sl!).
    seed_row(0, 16'd1, 32'd19, 32'h1020, 8'h22);
    // seed_row finished with vec_acc -> vec_rot[0] == 0 (scalar would win RR!).
    check_cond(dut.vec_rot[0] == 2'd0, "T2 precondition vec_rot==0");
    vdata = '0;
    for (int b = 0; b < 16; b++) vdata[8*b +: 8] = 8'hA0 + 8'(b);
    @(negedge clk);
    issue_enable_i = 1'b0;
    push_vec(0, mk_vreq(0, 16'd1, 32'd20, 1'b1, 32'h1020, 32'h0000_FFFF, vdata));
    push_scalar(0, mk_sreq(0, 16'd1, 32'd21, 1'b0, 32'h1024, 3'd2, 32'd0));
    tick(1);
    check_cond(dut.sv_sl_block[0] == 1'b1, "T2 sv_sl_block must hold younger lhu behind older vse");
    @(negedge clk);
    issue_enable_i = 1'b1;
    wait_vec_rsp(0, vr);
    wait_scalar_rsp(0, sr);
    check_u32(sr.data, 32'h0000_A5A4, "T2 RAW vse16->lhu visibility");

    // ------------------------------------------------------------------
    // T3: WAR lhu->vse16 with HELD scalar read response (rsp_ready_i=0)
    //     + DISJOINT vector write completes BEFORE held lhu drains!
    seed_row(0, 16'd1, 32'd28, 32'h1040, 8'h33);
    seed_row(0, 16'd1, 32'd29, 32'h1060, 8'h44);
    push_scalar(0, mk_sreq(0, 16'd1, 32'd30, 1'b0, 32'h1040, 3'd2, 32'd0));
    guard = 0;
    while (!rsp_valid_o[0] && guard < 200) begin @(posedge clk); guard = guard + 1; end
    check_cond(rsp_valid_o[0], "T3 lhu parked at rsp_valid_o");

    // Disjoint younger vector write MUST complete while lhu(30) is still parked!
    vdata = 256'h0;
    vdata[31:0] = 32'h7777_7777;
    push_vec(0, mk_vreq(0, 16'd1, 32'd31, 1'b1, 32'h1060, 32'h0000_000F, vdata));
    tick(1);
    check_cond(dut.sv_vec_block[0] == 1'b0, "T3 disjoint vec write must not be blocked by parked lhu");
    wait_vec_rsp(0, vr);
    check_cond(vr.final_state == COMPLETED && rsp_valid_o[0],
               "T3 disjoint vec write completed while lhu still parked");

    // Overlapping younger vector write MUST wait until lhu(30) response consumed!
    vdata[31:0] = 32'h9999_9999;
    push_vec(0, mk_vreq(0, 16'd1, 32'd32, 1'b1, 32'h1040, 32'h0000_000F, vdata));
    tick(10);
    check_cond(dut.sv_vec_block[0] == 1'b1 && !vec_rsp_valid_o[0],
               "T3 overlapping vec write must wait behind parked lhu(30)");
    wait_scalar_rsp(0, sr);
    check_u32(sr.data, 32'h0000_3333, "T3 WAR lhu reads pre-overwrite value");
    wait_vec_rsp(0, vr);
    check_cond(vr.final_state == COMPLETED, "T3 overlapping vec write finishes after lhu");

    // ------------------------------------------------------------------
    // T4: WAR vle16->sh with HELD vector read response (vec_rsp_ready_i=0)
    //     + DISJOINT scalar write completes BEFORE held vle drains!
    seed_row(0, 16'd1, 32'd38, 32'h1080, 8'h55);
    seed_row(0, 16'd1, 32'd39, 32'h10A0, 8'h66);
    push_vec(0, mk_vreq(0, 16'd1, 32'd40, 1'b0, 32'h1080, 32'h0000_000F, '0));
    guard = 0;
    while (!vec_rsp_valid_o[0] && guard < 200) begin @(posedge clk); guard = guard + 1; end
    check_cond(vec_rsp_valid_o[0], "T4 vle parked at vec_rsp_valid_o");

    // Disjoint younger scalar write MUST complete while vle(40) is still parked!
    push_scalar(0, mk_sreq(0, 16'd1, 32'd41, 1'b1, 32'h10A0, 3'd2, 32'h0000_BEEF));
    tick(1);
    check_cond(dut.sv_sl_block[0] == 1'b0, "T4 disjoint scalar write must not be blocked by parked vle");
    wait_scalar_rsp(0, sr);
    check_cond(sr.final_state == COMPLETED && vec_rsp_valid_o[0],
               "T4 disjoint scalar write completed while vle still parked");

    // Overlapping younger scalar write MUST wait behind parked vle(40)!
    push_scalar(0, mk_sreq(0, 16'd1, 32'd42, 1'b1, 32'h1080, 3'd2, 32'h0000_1234));
    tick(10);
    check_cond(dut.sv_sl_block[0] == 1'b1 && !rsp_valid_o[0],
               "T4 overlapping scalar write must wait behind parked vle(40)");
    wait_vec_rsp(0, vr);
    check_u32(vr.data[31:0], 32'h5555_5555, "T4 WAR vle reads pre-overwrite value");
    wait_scalar_rsp(0, sr);
    check_cond(sr.final_state == COMPLETED, "T4 overlapping sh finishes after vle");

    // ------------------------------------------------------------------
    // T5: WAW both directions across multi-bank 4B-striped unaligned boundary.
    seed_row(0, 16'd1, 32'd49, 32'h8000, 8'h00);
    // Direction 1: older unaligned sw(50) @ 0x8002 (bank0[2..3] + bank1[0..1])
    //              -> younger vse(51) @ 0x8000 wmask=0x3F.
    // Force vec_rot=2 via SPM? Even simpler: push while issue_enable=0; check sv_vec_block.
    @(negedge clk);
    issue_enable_i = 1'b0;
    push_scalar(0, mk_sreq(0, 16'd1, 32'd50, 1'b1, 32'h8002, 3'd4, 32'h1122_3344));
    vdata = '0;
    vdata[47:0] = 48'hC5C4_C3C2_C1C0;
    push_vec(0, mk_vreq(0, 16'd1, 32'd51, 1'b1, 32'h8000, 32'h0000_003F, vdata));
    tick(1);
    check_cond(dut.sv_vec_block[0] == 1'b1, "T5 WAW sw->vse striped overlap blocks younger vse");
    @(negedge clk);
    issue_enable_i = 1'b1;
    wait_scalar_rsp(0, sr);
    wait_vec_rsp(0, vr);
    push_scalar(0, mk_sreq(0, 16'd1, 32'd52, 1'b0, 32'h8002, 3'd4, 32'd0));
    wait_scalar_rsp(0, sr);
    check_u32(sr.data, 32'hC5C4_C3C2, "T5 WAW sw->vse final bytes match younger vse");

    // Direction 2: older vse(53) -> younger unaligned sh(54) @ 0x8003 (bank0[3] + bank1[0]).
    // Put vec_rot=0 first via a dummy vector read.
    push_vec(0, mk_vreq(0, 16'd1, 32'd52, 1'b0, 32'h8000, 32'h0000_000F, '0));
    wait_vec_rsp(0, vr);
    @(negedge clk);
    issue_enable_i = 1'b0;
    vdata[47:0] = 48'hD5D4_D3D2_D1D0;
    push_vec(0, mk_vreq(0, 16'd1, 32'd53, 1'b1, 32'h8000, 32'h0000_003F, vdata));
    push_scalar(0, mk_sreq(0, 16'd1, 32'd54, 1'b1, 32'h8003, 3'd2, 32'h0000_F0E0));
    tick(1);
    check_cond(dut.sv_sl_block[0] == 1'b1, "T5 WAW vse->sh striped overlap blocks younger sh");
    @(negedge clk);
    issue_enable_i = 1'b1;
    wait_vec_rsp(0, vr);
    wait_scalar_rsp(0, sr);
    push_scalar(0, mk_sreq(0, 16'd1, 32'd55, 1'b0, 32'h8003, 3'd2, 32'd0));
    wait_scalar_rsp(0, sr);
    check_u32(sr.data, 32'h0000_F0E0, "T5 WAW vse->sh final bytes match younger sh");

    // ------------------------------------------------------------------
    // T6: RAR concurrent sharing (overlapping reads never block).
    push_scalar(0, mk_sreq(0, 16'd1, 32'd60, 1'b0, 32'h1000, 3'd4, 32'd0));
    guard = 0;
    while (!rsp_valid_o[0] && guard < 200) begin @(posedge clk); guard = guard + 1; end
    push_vec(0, mk_vreq(0, 16'd1, 32'd61, 1'b0, 32'h1000, 32'h0000_000F, '0));
    tick(1);
    check_cond(dut.sv_vec_block[0] == 1'b0, "T6 RAR must not block younger overlapping read");
    wait_vec_rsp(0, vr);
    check_cond(vr.final_state == COMPLETED && rsp_valid_o[0], "T6 RAR completed while older read parked");
    wait_scalar_rsp(0, sr);

    // ------------------------------------------------------------------
    // T7: MFE starvation-freedom at vec_rot==0 when sl is blocked behind vec (B1).
    // Previous op was wait_vec_rsp on 61 -> vec_rot[0]==0? Wait: 60 was scalar before 61 (vec),
    // so 61 did vec_acc -> vec_rot[0] == 0! Verify it!
    check_cond(dut.vec_rot[0] == 2'd0, "T7 precondition vec_rot==0");
    @(negedge clk);
    issue_enable_i = 1'b0;
    vdata = 256'h0102_0304_0506_0708;
    push_vec(0, mk_vreq(0, 16'd1, 32'd70, 1'b1, 32'h10C0, 32'h5555_5555, vdata));
    push_scalar(0, mk_sreq(0, 16'd1, 32'd71, 1'b1, 32'h10C0, 3'd4, 32'hABCD_EF01));
    tick(1);
    check_cond(dut.sv_sl_block[0] == 1'b1, "T7 scalar blocked behind older vec");
    run_spm_write_expect_first_cycle(0, USER0 + 32'h0600, 64'h9007);
    wait_vec_rsp(0, vr);
    wait_scalar_rsp(0, sr);
    check_cond(vr.final_state == COMPLETED && sr.final_state == COMPLETED, "T7 drained cleanly");

    // ------------------------------------------------------------------
    // T8: Started multi-compound vector drain (v_comp > 0) under closed gate,
    // cancel, AND an overlapping older-seq scalar record.
    vdata = '0;
    for (int b = 0; b < 32; b++) vdata[8*b +: 8] = 8'hB0 + 8'(b & 8'hF);
    push_vec(0, mk_vreq(0, 16'd1, 32'd80, 1'b1, 32'h8020, 32'h5555_5555, vdata));
    // Wait until compound 0 has been accepted by the bank (v_comp[0] == 1).
    guard = 0;
    while (dut.v_comp[0] == 8'd0 && guard < 100) begin @(posedge clk); #1; guard = guard + 1; end
    check_cond(dut.v_comp[0] >= 8'd1, "T8 compound 0 started");
    // Close launch gate and inject an overlapping older-seq scalar record.
    @(negedge clk);
    issue_enable_i = 1'b0;
    push_scalar(0, mk_sreq(0, 16'd1, 32'd79, 1'b1, 32'h8020, 3'd4, 32'h1234_5678));
    // Pulse cancel for 1 cycle on ctx0 (after v_comp >= 1, remaining compounds MUST drain).
    @(negedge clk);
    cancel_i[0] = 1'b1;
    cancel_generation_i[0] = 16'd1;
    @(posedge clk);
    @(negedge clk);
    cancel_i[0] = 1'b0;
    // Wait until vector returns to V_ACQ for next compound and check sv_vec_block == 0!
    guard = 0;
    while (guard < 200) begin
      #1;
      if (dut.v_state[0] == 3'd1 && dut.v_comp[0] >= 8'd1 && dut.vec_np[0] > 3'd0) begin
        check_cond(dut.sv_vec_block[0] == 1'b0,
                   "T8 started multi-compound vector (v_comp>0) must never be blocked");
        break;
      end
      if (vec_rsp_valid_o[0]) break;
      @(posedge clk);
      guard = guard + 1;
    end
    wait_vec_rsp(0, vr);
    check_cond(vr.final_state == COMPLETED, "T8 started multi-compound write drained cleanly");
    @(negedge clk);
    issue_enable_i = 1'b1;
    wait_scalar_rsp(0, sr);

    // ------------------------------------------------------------------
    // T9: Unstarted-cancel regression (sv_vec_cancel_hold, lsu_mslot.sv:801 bug).
    // Accept vec write into V_ACQ (v_comp==0) while issue_enable=0; pulse cancel
    // so v_cancel latches to 1; reopen issue_enable -> vec_on MUST be 0,
    // vec_own MUST stay 0, vec publishes ISOLATED, and follow-up access succeeds.
    @(negedge clk);
    issue_enable_i = 1'b0;
    push_vec(0, mk_vreq(0, 16'd1, 32'd90, 1'b1, 32'h10E0, 32'h0000_000F, 256'hDEAD));
    tick(1);
    check_cond(dut.v_state[0] == 3'd1 && dut.v_comp[0] == 8'd0, "T9 in V_ACQ with v_comp==0");
    @(negedge clk);
    cancel_i[0] = 1'b1;
    cancel_generation_i[0] = 16'd1;
    @(posedge clk);
    #1;
    check_cond(dut.v_cancel[0] == 1'b1 && dut.v_comp[0] == 8'd0, "T9 v_cancel latched at v_comp==0");
    @(negedge clk);
    cancel_i[0] = 1'b0;
    issue_enable_i = 1'b1;
    #1;
    check_cond(dut.sv_vec_cancel_hold[0] == 1'b1 && dut.vec_on[0] == 1'b0,
               "T9 unstarted cancelled vec must NOT launch onto l1_bank");
    @(posedge clk);
    #1;
    check_cond(dut.vec_own[0] == 1'b0, "T9 vec_own must remain 0 after unstarted cancel");
    wait_vec_rsp(0, vr);
    check_cond(vr.final_state == ISOLATED, "T9 unstarted cancel published ISOLATED");
    // Prove bank port is NOT hung: follow-up scalar write + read succeeds!
    push_scalar(0, mk_sreq(0, 16'd1, 32'd91, 1'b1, 32'h10E0, 3'd4, 32'h55AA_1234));
    wait_scalar_rsp(0, sr);
    check_cond(sr.final_state == COMPLETED, "T9 follow-up scalar write after unstarted cancel");
    push_scalar(0, mk_sreq(0, 16'd1, 32'd92, 1'b0, 32'h10E0, 3'd4, 32'd0));
    wait_scalar_rsp(0, sr);
    check_u32(sr.data, 32'h55AA_1234, "T9 follow-up scalar read after unstarted cancel");

    // ------------------------------------------------------------------
    // T10: Dual-Context isolation (ctx0 cross-path block never stalls ctx1).
    if (CONTEXT_COUNT > 1) begin
      seed_row(1, 16'd2, 32'd1, 32'h1080, 8'h88);
      push_vec(0, mk_vreq(0, 16'd1, 32'd100, 1'b0, 32'h1080, 32'h0000_000F, '0));
      guard = 0;
      while (!vec_rsp_valid_o[0] && guard < 200) begin @(posedge clk); guard = guard + 1; end
      push_scalar(0, mk_sreq(0, 16'd1, 32'd101, 1'b1, 32'h1080, 3'd2, 32'h0000_9999));
      tick(2);
      check_cond(dut.sv_sl_block[0] == 1'b1, "T10 ctx0 scalar blocked behind parked ctx0 vle");
      // ctx1 executes write+read at the exact same virtual address 0x1080 unobstructed!
      push_scalar(1, mk_sreq(1, 16'd2, 32'd10, 1'b1, 32'h1080, 3'd4, 32'hCAFE_BABE));
      wait_scalar_rsp(1, sr);
      check_cond(sr.final_state == COMPLETED, "T10 ctx1 write completes while ctx0 blocked");
      push_vec(1, mk_vreq(1, 16'd2, 32'd11, 1'b0, 32'h1080, 32'h0000_000F, '0));
      wait_vec_rsp(1, vr);
      check_u32(vr.data[31:0], 32'hCAFE_BABE, "T10 ctx1 read sees own data while ctx0 blocked");
      // Drain ctx0
      wait_vec_rsp(0, vr);
      wait_scalar_rsp(0, sr);
    end

    check_cond(!invariant_error_o, "lsu_mslot invariant_error_o must remain 0");
    if (errors == 0) begin
      $display("V4_10_PASS tb_v4_cross_path_order checks=%0d", checks);
    end else begin
      $display("V4_10_FAIL tb_v4_cross_path_order errors=%0d checks=%0d", errors, checks);
      $fatal(1);
    end
    $finish;
  end

endmodule
