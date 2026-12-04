// tb_c040d_shared_l1.sv — C040d: the MFE local leg shares the ONE real L1
// SPM bank with the scalar LSU.
//
// DUT: real mfe_top (it owns no local memory) -> real mfe_l1_port -> the
// second-requester port of the real lsu_mslot -> its single l1_bank, next to
// the real C031 cache path (lsu_cache_path / l1_miss_path / cache / MSHR /
// outbridge) whose external leg also runs against the real C023
// MemoryService. There is no shadow byte store and no lpeek: every proof
// below is a real LSU load/store through lsu_mslot, a real MFE descriptor,
// or a real external byte on the service FIFOs (c040d_shared_peer.py).
//
// Proves:
//   * MFE L2->L1 bytes are returned by scalar LSU loads of the same Context
//     (an aliasing window over the Frame placement), and LSU stores are the
//     bytes of the MFE L1->L2 external write (checked on the wire and read
//     back through the real cache path from the same HBM bytes);
//   * C1 and C2: concurrent Contexts on one bank, and one Context's MFE
//     completes while another Context's cached load waits on its refill;
//   * per-Context round robin on the shared bank port, bank contention and
//     backpressure (LSU completions held while the MFE proceeds; a held
//     adapter response is stable and blocks a new request);
//   * two Contexts hold independent owner entries for one shared read-only
//     view (the table is exactly full at C2) and one Context's matched retire
//     releases only its own entries;
//   * a stale Context/arena generation owns no entry and is refused before
//     any leg; an out-of-range Context slot and byte-range and bank-partition
//     faults come from the real adapter with no bank side effect; a read of
//     never-written bytes is SPM_STS_UNINITIALIZED with no data and moves
//     zero external bytes;
//   * cancellation with an accepted local write or read and a late external
//     response: every accepted local request runs to its real release, each
//     transaction gets exactly one terminal and no external write follows
//     the mark;
//   * arena invalidation through the exposed lsu_mslot pins clears the real
//     shared validity (an LSU load then faults) and rejects out-of-partition
//     ranges; the cache data port rejects SPM addresses (no cp bypass);
//   * exact closure: LSU credits, second-requester holders, adapter requests,
//     the bank busy mask and both external ledgers.
`timescale 1ns/1ps
module tb_c040d_shared_l1
  import c029_params_pkg::*;
  import c031_lsu_pkg::*;
  import c032_mfe_pkg::KIND_EXT;
  import c032_mfe_pkg::KIND_LOCAL;
  import c032_mfe_pkg::ERR_NONE;
  import c032_mfe_pkg::MFE_COMPLETED;
  import c032_mfe_pkg::MFE_ISOLATED;
  import c032_mfe_pkg::MFE_FAULTED;
  import c032_mfe_pkg::mfe_desc_t;
  import c032_mfe_pkg::mfe_binding_t;
  import c032_mfe_pkg::mfe_binding_owner_t;
  import c032_mfe_pkg::mfe_mem_req_t;
  import c032_mfe_pkg::mfe_mem_rsp_t;
  import c032_mfe_pkg::mfe_term_ack_t;
  import c032_mfe_pkg::mfe_terminal_t;
  import c032_mfe_pkg::mfe_local_req_t;
  import c032_mfe_pkg::mfe_local_rsp_t;
  import c032_mfe_pkg::MFE_INFLIGHT;
#(
  parameter int CONTEXT_COUNT = C2_CONTEXTS
);
  // At C1 every Context-1 reference collapses onto Context 0 so the bench
  // still elaborates; the peer scenarios themselves run at C2 only.
  localparam int PEER = CONTEXT_COUNT == 2 ? 1 : 0;
  localparam logic [15:0] CTX_GEN = 16'd5;
  localparam logic [31:0] ARENA = 32'd99, SCOPE = 32'd77;
  localparam int SRC = 21, DST = 22;  // peer bindings (c040d_shared_peer.py)
  localparam int STRIPE = 32, FRAME_BYTES = 4096;
  localparam int W_SPM = 'h1000, W_SRC = 'h2000, W_DST = 'h3000;
  localparam logic [31:0] PC = 32'hC040_D000;

  function automatic int frame_base(input int c);
    return 4096 + c * 8192;
  endfunction

  // Bank / bank address of a Frame-local byte (the placement's stripe rule).
  function automatic int loff_bank(input int loff);
    return (loff / STRIPE) % BANK_COUNT;
  endfunction

  function automatic int loff_addr(input int c, input int loff);
    return frame_base(c) + (loff / STRIPE) / BANK_COUNT * STRIPE + loff % STRIPE;
  endfunction

  // The seeded HBM byte of a binding (host cycle-0 seed of the real peer).
  function automatic logic [7:0] seedb(input int off, input int salt);
    return 8'((off * 17 + (off / 64) * 13 + 3 + salt) & 255);
  endfunction

  function automatic logic [31:0] seed_word(input int off, input int salt = 0);
    logic [31:0] value;
    for (int b = 0; b < 4; b++) value[b*8 +: 8] = seedb(off + b, salt);
    return value;
  endfunction

  // Test pattern of n bytes for a Frame-local range (zero beyond n).
  function automatic logic [LINE_BYTES*8-1:0] pattern(input int loff, input int n);
    logic [LINE_BYTES*8-1:0] value;
    value = '0;
    for (int b = 0; b < LINE_BYTES; b++)
      if (b < n) value[b*8 +: 8] = 8'((13 * (loff + b) + 5) & 255);
    return value;
  endfunction

  function automatic logic [31:0] word_of(input logic [LINE_BYTES*8-1:0] data, input int off);
    return data[8*off +: 32];
  endfunction

  logic clk = 0, rst_n = 0;
  always #5 clk = ~clk;

  int checks = 0, cycles = 0;
  task automatic require(input logic ok, input string why);
    checks++;
    if (ok !== 1'b1) $fatal(1, "C040_ASSERT tb_c040d_shared_l1 %s cycle=%0d", why, cycles);
  endtask

  // ------------------------------------------------------ scalar LSU side
  logic [CONTEXT_COUNT-1:0] req_valid, req_ready, rsp_valid, rsp_ready;
  request_t req [CONTEXT_COUNT];
  completion_t rsp [CONTEXT_COUNT];
  logic [CONTEXT_COUNT-1:0] cancel;
  logic [15:0] cancel_gen [CONTEXT_COUNT];
  logic config_valid, config_ready, config_reject;
  logic [31:0] config_ctx;
  logic [15:0] config_gen;
  window_t windows [SLOT_COUNT];
  logic profile_valid, profile_ack, profile_reject;
  logic [$clog2(PROFILE_COUNT)-1:0] bank_profile;
  logic cache_config_valid, cache_config_ready, cache_config_done, cache_config_error;
  logic [CONTEXT_COUNT-1:0] cr_valid, cr_ready, cs_valid, cs_ready;
  cache_request_t cr [CONTEXT_COUNT];
  cache_response_t cs [CONTEXT_COUNT];
  cache_port_request_t cp_from_path, cp_to_lsu, cp_inject_req;
  cache_port_response_t cp_rsp, cp_to_path;
  logic cp_inject = 0;
  logic cache_quiescent;
  logic issue_enable = 1;
  // Second SPM requester and arena invalidation of the owned bank.
  spm_request_t spm_req [CONTEXT_COUNT];
  spm_response_t spm_rsp [CONTEXT_COUNT];
  logic [CONTEXT_COUNT-1:0] inv_valid, inv_ready, inv_ack, inv_rej;
  logic [CONTEXT_COUNT-1:0][BANK_W-1:0] inv_bank;
  logic [CONTEXT_COUNT-1:0][ADDR_W-1:0] inv_addr;
  logic [CONTEXT_COUNT-1:0][SPM_LEN_W-1:0] inv_len;
  logic [CONTEXT_COUNT-1:0][2:0] inv_rej_code;
  logic [63:0] spm_accepted [CONTEXT_COUNT], spm_terminal [CONTEXT_COUNT];
  logic [31:0] outstanding [CONTEXT_COUNT], cache_outstanding;
  logic [63:0] accepted [CONTEXT_COUNT], terminal [CONTEXT_COUNT];
  logic [BANK_COUNT-1:0] bank_busy;
  logic lsu_error, cache_error;

  // The bench injects one cache-port request directly (cp bypass proof);
  // the cache master then sees an idle port instead of that response.
  always_comb begin
    cp_to_lsu = cp_inject ? cp_inject_req : cp_from_path;
    cp_to_path = cp_inject ? '0 : cp_rsp;
  end

  // --------------------------------------------------- cache-path service
  // Real C023 MemoryService behind the C031 outbridge (l2 endpoint).
  logic l2_mem_valid, l2_mem_ready, l2_mr_valid, l2_mr_ready, l2_term_valid, l2_term_ready;
  memory_request_t l2_mem;
  memory_response_t l2_mr;
  memory_terminal_t l2_term;
  logic [MSHR_ENTRIES-1:0] l2_pending;
  logic deliver_l2 = 1;
  memory_response_t l2_queued [MSHR_ENTRIES];
  int l2_free_slot, l2_sent = 0, l2_acked = 0, l2_pick;
  logic l2_request_allow = 0;
  logic [31:0] l2_status;
  logic [LINE_BYTES*8-1:0] l2_data;
  always @(negedge clk) l2_request_allow = cycles % 7 != 0;
  always_comb begin
    l2_free_slot = -1;
    for (int i = 0; i < MSHR_ENTRIES; i++)
      if (!l2_pending[i] && l2_free_slot < 0) l2_free_slot = i;
    l2_mem_ready = l2_free_slot >= 0 && l2_request_allow;
    l2_term_ready = 1'b1;
  end

  // ------------------------------------------------- MFE engine + adapter
  logic desc_valid, desc_ready;
  mfe_desc_t desc;
  logic bind_valid, bind_ready;
  mfe_binding_t bindin;
  // owner-keyed binding table: the per-Task release pulse (the endpoint's
  // matched RETIRE) and the table's observability
  logic rel_valid = 0;
  mfe_binding_owner_t rel_owner;
  logic [3:0] bind_live;
  logic bind_conflict;
  logic [63:0] bind_released, bind_refused;
  logic mfe_cancel_valid = 0;
  logic [31:0] mfe_cancel_txn = 0;
  logic poisoned;
  logic term_valid, term_ready = 1;
  mfe_terminal_t term;
  logic mem_valid, mem_ready, mr_valid, mr_ready, ack_valid, ack_ready;
  mfe_mem_req_t mem;
  mfe_mem_rsp_t mr;
  mfe_term_ack_t ack;
  logic [$clog2(MFE_INFLIGHT+1)-1:0] mfe_outstanding;
  logic [63:0] sent_c, rsps_c, acks_c, absorbed_c, stale_c;
  logic [63:0] local_sent_c, local_rsps_c, local_stale_c, local_fault_c, local_retracted_c;
  logic [63:0] trk_terminals, trk_stale_cancel, trk_refused;
  logic [3:0] dut_err;
  logic dut_inv;

  // Adapter engine side. The bench is a second "engine": in direct mode it
  // drives the frozen mfe_local_* records itself to stage exact contention,
  // backpressure and fault cases; the real engine then sees an idle port.
  logic direct_mode = 0;
  logic eng_req_valid, eng_req_ready, eng_rsp_ready;
  mfe_local_req_t eng_req;
  logic port_req_ready, port_rsp_valid;
  mfe_local_rsp_t port_rsp;
  logic tb_req_valid = 0, tb_rsp_ready = 0;
  mfe_local_req_t tb_payload;
  logic req_valid_eff, rsp_ready_eff;
  mfe_local_req_t req_eff;
  int direct_seq = 0;
  always_comb begin
    req_valid_eff = direct_mode ? tb_req_valid : eng_req_valid;
    req_eff = direct_mode ? tb_payload : eng_req;
    rsp_ready_eff = direct_mode ? tb_rsp_ready : eng_rsp_ready;
  end

  // Frame placement setup.
  logic frame_valid = 0, frame_ready, frame_reject;
  logic [31:0] frame_ctx = 0;
  mfe_frame_t frame;
  logic [63:0] port_accepted, port_terminal, port_faults, port_stale;
  logic adapter_inv;

  // ------------------------------------------------------ MFE service leg
  integer mfe_req_file, mfe_rsp_file, l2_req_file, l2_rsp_file, scan_status;
  string mfe_endpoint, l2_endpoint;
  logic deliver = 1, request_enable = 1;
  logic [31:0] service_status, service_vis;
  logic [LINE_BYTES*8-1:0] service_data;
  mfe_mem_rsp_t queued [8];
  int qhead = 0, qtail = 0, qcount = 0, sent = 0, acked = 0, writes_n = 0;
  logic request_allow = 0;
  // Expected bytes of the next external MFE write (checked on the wire).
  logic exp_write_en = 0;
  logic [31:0] exp_write_len = 0;
  logic [LINE_BYTES*8-1:0] exp_write_payload;
  always @(negedge clk) request_allow = cycles % 7 != 0 && request_enable;
  always_comb mem_ready = request_allow;
  assign ack_ready = 1'b1;

  // ------------------------------------------------------------ LSU records
  logic wanted [CONTEXT_COUNT][1024], seen [CONTEXT_COUNT][1024];
  logic [31:0] golden [CONTEXT_COUNT][1024];
  logic [1:0] final_expected [CONTEXT_COUNT][1024];
  logic [3:0] err_expected [CONTEXT_COUNT][1024];
  logic write_expected [CONTEXT_COUNT][1024];

  // ------------------------------------------------------------ MFE terms
  // 0 must complete; 1 complete or isolated; 2 must fault (nonzero error);
  // 3 must isolate.
  logic [1:0] final_class [1024];
  logic got_term [1024], issued [1024];
  int issued_count = 0;

  // ---------------------------------------------------------- monitor state
  logic lsu_rsp_held [CONTEXT_COUNT];
  completion_t held_lsu_rsp [CONTEXT_COUNT];
  logic port_req_held = 0, port_rsp_held = 0, ack_held = 0;
  mfe_local_req_t held_req;
  mfe_local_rsp_t held_rsp;
  mfe_term_ack_t held_ack;
  logic [31:0] last_acc_txn = 0;
  logic [1:0] last_final;
  logic [3:0] last_error;
  logic [CONTEXT_COUNT-1:0] spm_held;
  spm_request_t held_spm [CONTEXT_COUNT];
  logic [63:0] spm_seen [CONTEXT_COUNT];
  logic [BANK_COUNT-1:0] bank_busy_prev;
  int bank_rise [BANK_COUNT];

  // ------------------------------------------------------------- instances
  lsu_mslot #(.CONTEXT_COUNT(CONTEXT_COUNT)) lsu (
    .clk, .rst_n, .req_valid_i(req_valid), .req_ready_o(req_ready), .req_i(req),
    .rsp_valid_o(rsp_valid), .rsp_ready_i(rsp_ready), .rsp_o(rsp),
    .cancel_i(cancel), .cancel_generation_i(cancel_gen),
    .config_valid_i(config_valid), .config_ready_o(config_ready), .config_reject_o(config_reject),
    .config_context_i(config_ctx), .config_generation_i(config_gen), .config_windows_i(windows),
    .issue_enable_i(issue_enable), .cp_i(cp_to_lsu), .cp_o(cp_rsp), .cache_quiescent_i(cache_quiescent),
    .profile_valid_i(profile_valid), .profile_index_i(2'd1), .profile_generation_i(32'd1),
    .profile_ack_o(profile_ack), .profile_reject_o(profile_reject), .bank_profile_o(bank_profile),
    .cache_req_valid_o(cr_valid), .cache_req_ready_i(cr_ready), .cache_req_o(cr),
    .cache_rsp_valid_i(cs_valid), .cache_rsp_ready_o(cs_ready), .cache_rsp_i(cs),
    .spm_req_i(spm_req), .spm_rsp_o(spm_rsp),
    .vec_req_valid_i('0), .vec_req_ready_o(), .vec_req_i(),
    .vec_rsp_valid_o(), .vec_rsp_ready_i('0), .vec_rsp_o(),
    .vec_accepted_o(), .vec_terminal_o(), .vec_fault_o(), .vec_busy_o(),
    .inv_valid_i(inv_valid), .inv_ready_o(inv_ready), .inv_bank_i(inv_bank), .inv_addr_i(inv_addr),
    .inv_len_i(inv_len), .inv_ack_o(inv_ack), .inv_rej_o(inv_rej), .inv_rej_code_o(inv_rej_code),
    .outstanding_o(outstanding), .accepted_o(accepted), .terminal_o(terminal),
    .wait_bank_o(), .wait_mshr_o(), .stale_o(),
    .spm_accepted_o(spm_accepted), .spm_terminal_o(spm_terminal),
    .bank_busy_o(bank_busy), .invariant_error_o(lsu_error)
  );

  lsu_cache_path #(.CONTEXT_COUNT(CONTEXT_COUNT)) path (
    .clk, .rst_n, .req_valid_i(cr_valid), .req_ready_o(cr_ready), .req_i(cr),
    .rsp_valid_o(cs_valid), .rsp_ready_i(cs_ready), .rsp_o(cs),
    .cancel_i(cancel), .cancel_generation_i(cancel_gen),
    .config_valid_i(cache_config_valid), .config_ready_o(cache_config_ready),
    .config_done_o(cache_config_done), .config_error_o(cache_config_error),
    .config_profile_i(2'd1), .config_generation_i(32'd1), .bank_profile_i(bank_profile),
    .cp_o(cp_from_path), .cp_i(cp_to_path), .cache_quiescent_o(cache_quiescent),
    .mem_req_valid_o(l2_mem_valid), .mem_req_ready_i(l2_mem_ready), .mem_req_o(l2_mem),
    .mem_rsp_valid_i(l2_mr_valid), .mem_rsp_ready_o(l2_mr_ready), .mem_rsp_i(l2_mr),
    .term_valid_o(l2_term_valid), .term_ready_i(l2_term_ready), .term_o(l2_term),
    .outstanding_o(cache_outstanding), .wait_mshr_o(), .merged_o(),
    .invariant_error_o(cache_error)
  );

  mfe_top #(.LOCAL_BYTES(FRAME_BYTES)) engine (
    .clk, .rst_n,
    .desc_valid_i(desc_valid), .desc_ready_o(desc_ready), .desc_i(desc),
    .bind_valid_i(bind_valid), .bind_ready_o(bind_ready), .bind_i(bindin),
    .rel_valid_i(rel_valid), .rel_i(rel_owner),
    .cancel_valid_i(mfe_cancel_valid), .cancel_txn_i(mfe_cancel_txn),
    .isolation_failed_i(1'b0), .quiescent_reset_i(1'b0), .poisoned_o(poisoned),
    .term_valid_o(term_valid), .term_ready_i(term_ready), .term_o(term),
    .local_req_valid_o(eng_req_valid), .local_req_ready_i(!direct_mode && port_req_ready),
    .local_req_o(eng_req),
    .local_rsp_valid_i(!direct_mode && port_rsp_valid), .local_rsp_ready_o(eng_rsp_ready),
    .local_rsp_i(port_rsp),
    .mem_req_valid_o(mem_valid), .mem_req_ready_i(mem_ready), .mem_req_o(mem),
    .mem_rsp_valid_i(mr_valid), .mem_rsp_ready_o(mr_ready), .mem_rsp_i(mr),
    .term_ack_valid_o(ack_valid), .term_ack_ready_i(ack_ready), .term_ack_o(ack),
    .outstanding_o(mfe_outstanding),
    .sent_o(sent_c), .rsps_o(rsps_c), .acks_o(acks_c), .absorbed_o(absorbed_c),
    .stale_rsp_o(stale_c),
    .local_sent_o(local_sent_c), .local_rsps_o(local_rsps_c), .local_stale_o(local_stale_c),
    .local_fault_o(local_fault_c), .local_retracted_o(local_retracted_c),
    .tracker_terminals_o(trk_terminals), .tracker_stale_cancel_o(trk_stale_cancel),
    .tracker_refused_o(trk_refused),
    .bind_live_o(bind_live), .bind_conflict_o(bind_conflict),
    .bind_released_o(bind_released), .bind_release_refused_o(bind_refused),
    .err_code_o(dut_err), .invariant_error_o(dut_inv)
  );

  mfe_l1_port #(.CONTEXT_COUNT(CONTEXT_COUNT)) adapter (
    .clk, .rst_n,
    .local_req_valid_i(req_valid_eff), .local_req_ready_o(port_req_ready), .local_req_i(req_eff),
    .local_rsp_valid_o(port_rsp_valid), .local_rsp_ready_i(rsp_ready_eff), .local_rsp_o(port_rsp),
    .placement_valid_i(frame_valid), .placement_ready_o(frame_ready), .placement_reject_o(frame_reject),
    .placement_context_i(frame_ctx), .placement_i(frame),
    .spm_req_o(spm_req), .spm_rsp_i(spm_rsp),
    .accepted_o(port_accepted), .terminal_o(port_terminal), .fault_o(port_faults), .stale_o(port_stale),
    .invariant_error_o(adapter_inv)
  );

  // --------------------------------------------------------------- monitors
  always @(posedge clk) begin : lsu_monitor
    int seq;
    cycles++;
    if (rst_n) begin
      for (int c = 0; c < CONTEXT_COUNT; c++) begin
        if (req_valid[c] && req_ready[c])
          $display("C040_LSU_ACCEPT ctx=%0d seq=%0d cycle=%0d", c, req[c].owner.owner_op_seq, cycles);
        if (lsu_rsp_held[c]) require(rsp_valid[c] && rsp[c] == held_lsu_rsp[c], "LSU completion held stable");
        lsu_rsp_held[c] = rsp_valid[c] && !rsp_ready[c];
        held_lsu_rsp[c] = rsp[c];
        if (rsp_valid[c] && rsp_ready[c]) begin
          seq = int'(rsp[c].owner.owner_op_seq);
          require(rsp[c].owner.owner_op_seq < 32'd1024, "LSU completion sequence range");
          $display("C040_LSU_RESPONSE ctx=%0d seq=%0d final=%0d wanted=%0d seen=%0d cycle=%0d",
                   c, seq, rsp[c].final_state, wanted[c][seq], seen[c][seq], cycles);
          require(rsp[c].owner.ctx_slot == 32'(c) && rsp[c].owner.ctx_generation == CTX_GEN,
                  "LSU completion Context identity");
          require(rsp[c].pc == PC && rsp[c].owner.subop_id == 0, "LSU completion owner");
          require(wanted[c][seq] && !seen[c][seq], "exactly one LSU completion per instruction");
          require(rsp[c].final_state == final_expected[c][seq], "real LSU terminal class");
          require(rsp[c].error == err_expected[c][seq], "real LSU completion error code");
          require(rsp[c].write == write_expected[c][seq], "LSU load/store kind");
          if (!rsp[c].write && rsp[c].final_state == COMPLETED)
            require(rsp[c].data == golden[c][seq], "actual LSU result bytes");
          if (rsp[c].write || rsp[c].final_state != COMPLETED)
            require(rsp[c].data == 32'd0, "stores and faults complete without data");
          seen[c][seq] = 1;
        end
      end
    end
  end

  always @(posedge clk) begin : port_monitor
    if (rst_n) begin
      require(!adapter_inv && !lsu_error && !cache_error && !dut_inv, "live invariants");
      require(trk_refused == 64'd0, "MFE engine never refuses a tracker command");
      // A presented local request keeps its fields until the handshake.
      if (port_req_held) require(req_valid_eff && req_eff == held_req, "local request stable until accepted");
      port_req_held = req_valid_eff && !port_req_ready;
      held_req = req_eff;
      if (req_valid_eff && port_req_ready) last_acc_txn = req_eff.txn_id;
      // A response is held stable under backpressure, never alongside a new
      // request, and is presented only after the bank released the holder.
      if (port_rsp_held)
        require(port_rsp_valid && port_rsp == held_rsp, "local response stable under backpressure");
      if (port_rsp_valid) begin
        require(!port_req_ready, "no local request accepted while a response is pending");
        require(port_rsp.txn_id == last_acc_txn, "local response echoes the accepted request");
        for (int c = 0; c < CONTEXT_COUNT; c++)
          require(spm_accepted[c] == spm_terminal[c], "local response only after the bank released the holder");
      end
      port_rsp_held = port_rsp_valid && !rsp_ready_eff;
      held_rsp = port_rsp;
      // The shared-bank request of each port is stable until its accept.
      for (int c = 0; c < CONTEXT_COUNT; c++) begin
        if (spm_held[c])
          require(spm_req[c].valid && spm_req[c] == held_spm[c], "shared-bank request stable until accept");
        spm_held[c] = spm_req[c].valid && !(spm_rsp[c].ready || spm_rsp[c].reject);
        held_spm[c] = spm_req[c];
        if (spm_accepted[c] != spm_seen[c]) begin
          require(spm_accepted[c] == spm_seen[c] + 64'd1, "second-requester accepts advance by one");
          spm_seen[c] = spm_accepted[c];
        end
      end
      // Bank grant order: the cycle each bank went busy (rising edge).
      for (int b = 0; b < BANK_COUNT; b++)
        if (bank_busy[b] && !bank_busy_prev[b]) bank_rise[b] = cycles;
      bank_busy_prev = bank_busy;
      if (eng_req_valid)
        require(eng_req.length != 32'd0 && eng_req.length <= 32'(LINE_BYTES),
                "engine local request length is 1..LINE_BYTES");
    end
  end

  always @(posedge clk) begin : mfe_monitor
    int t;
    if (rst_n) begin
      if (ack_held) require(ack_valid && ack == held_ack, "TERMINAL_ACK stable under backpressure");
      ack_held = ack_valid && !ack_ready;
      held_ack = ack;
      if (term_valid && term_ready) begin
        t = int'(term.txn_id);
        require(t < 1024 && issued[t] && !got_term[t], "exactly one MFE terminal per descriptor");
        case (final_class[t])
          0: require(term.final_state == MFE_COMPLETED && term.error == ERR_NONE,
                     "clean move completes without error");
          1: require((term.final_state == MFE_COMPLETED || term.final_state == MFE_ISOLATED)
                     && term.error == ERR_NONE, "cancelled move settles completed or isolated");
          2: require(term.final_state == MFE_FAULTED && term.error != ERR_NONE,
                     "local-leg fault is a FAULTED terminal carrying its status");
          3: require(term.final_state == MFE_ISOLATED && term.error == ERR_NONE,
                     "cancelled move isolates without error");
          default: require(1'b0, "unknown terminal class");
        endcase
        got_term[t] = 1;
        last_final = term.final_state;
        last_error = term.error;
      end
    end
  end

  always @(posedge clk) begin : mfe_service
    if (!rst_n) begin
      qhead = 0; qtail = 0; qcount = 0; mr_valid <= 0; mr <= '0;
    end else begin
      if (mem_valid && mem_ready) begin
        require(mem.slice_id == 32'd0 && mem.slice_count == 32'd1, "single-slice MFE request");
        require(mem.length != 32'd0 && mem.length <= 32'(LINE_BYTES), "bounded MFE segment length");
        // The two deliberately stale moves (134/135) carry their stale
        // generation onto the wire; the descriptor's provenance rides as is.
        require(mem.ctx_slot < 32'(CONTEXT_COUNT) && mem.scope_epoch == SCOPE,
                "MFE external request retains its descriptor provenance");
        if (mem.write) begin
          if (exp_write_en) begin
            require(mem.length == exp_write_len, "MFE write carries exactly the segment length");
            require(mem.payload == exp_write_payload, "MFE-out bytes are the real local bytes");
          end
          $fdisplay(mfe_req_file, "W %h %h %h %h %h %h %h %h %h %h %h %h",
            mem.txn_id, mem.slice_id, mem.slice_count, mem.binding_id, mem.binding_generation,
            mem.binding_offset, mem.length, mem.ctx_slot, mem.ctx_generation, mem.arena_generation,
            mem.scope_epoch, mem.payload);
          $fflush(mfe_req_file);
          scan_status = $fscanf(mfe_rsp_file, "%h %h", service_status, service_vis);
          require(scan_status == 2 && service_status == 32'd0, "real MemoryService MFE write accepted");
          require(service_vis == 32'd2, "MFE write visibility is HBM-persisted");
          writes_n++;
          service_data = '0;  // a write response carries no bytes
        end else begin
          $fdisplay(mfe_req_file, "R %h %h %h %h %h %h %h %h %h %h %h",
            mem.txn_id, mem.slice_id, mem.slice_count, mem.binding_id, mem.binding_generation,
            mem.binding_offset, mem.length, mem.ctx_slot, mem.ctx_generation, mem.arena_generation,
            mem.scope_epoch);
          $fflush(mfe_req_file);
          scan_status = $fscanf(mfe_rsp_file, "%h %h", service_status, service_data);
          require(scan_status == 2 && service_status == 32'd0, "real MemoryService MFE read accepted");
        end
        queued[qtail] = '{txn_id: mem.txn_id, slice_id: 32'd0,
          binding_generation: mem.binding_generation, status: service_status, data: service_data};
        qtail = (qtail + 1) % 8; qcount++;
        sent++;
      end
      if (mr_valid && mr_ready) mr_valid <= 0;
      else if (!mr_valid && deliver && qcount > 0) begin
        mr <= queued[qhead]; qhead = (qhead + 1) % 8; mr_valid <= 1; qcount--;
      end
      if (ack_valid && ack_ready) begin
        $fdisplay(mfe_req_file, "T %h %h %h %h", ack.txn_id, ack.slice_id, ack.slice_count,
                  {30'd0, ack.final_state});
        $fflush(mfe_req_file);
        scan_status = $fscanf(mfe_rsp_file, "%h", service_status);
        require(scan_status == 1 && service_status == 32'd0, "real MemoryService MFE terminal closed");
        acked++;
      end
    end
  end

  always @(posedge clk) begin : l2_service
    if (!rst_n) begin
      l2_pending <= '0; l2_mr_valid <= 0; l2_mr <= '0;
    end else begin
      if (l2_mem_valid && l2_mem_ready) begin
        require(l2_mem.ctx_slot < 32'(CONTEXT_COUNT) && l2_mem.ctx_generation == 32'(CTX_GEN)
                && l2_mem.arena_generation == ARENA && l2_mem.scope_epoch == SCOPE,
                "cache-path request retains full provenance");
        $fdisplay(l2_req_file, "R %h %h %h %h %h %h %h %h %h %h %h",
          l2_mem.txn_id, l2_mem.slice_id, l2_mem.slice_count, l2_mem.binding_id,
          l2_mem.binding_generation, l2_mem.binding_offset, l2_mem.length,
          l2_mem.ctx_slot, l2_mem.ctx_generation, l2_mem.arena_generation, l2_mem.scope_epoch);
        $fflush(l2_req_file);
        scan_status = $fscanf(l2_rsp_file, "%h %h", l2_status, l2_data);
        require(scan_status == 2 && l2_status == 32'd0, "real MemoryService cache read accepted");
        l2_queued[l2_free_slot] <= '{txn_id: l2_mem.txn_id, slice_id: l2_mem.slice_id,
          binding_generation: l2_mem.binding_generation, status: l2_status, data: l2_data};
        l2_pending[l2_free_slot] <= 1;
        l2_sent++;
      end
      if (l2_mr_valid && l2_mr_ready) l2_mr_valid <= 0;
      else if (!l2_mr_valid && deliver_l2) begin
        l2_pick = -1;
        // newest first, so an older long-latency line never dictates completion
        for (int i = 0; i < MSHR_ENTRIES; i++)
          if (l2_pending[i]) l2_pick = i;
        if (l2_pick >= 0) begin
          l2_mr <= l2_queued[l2_pick];
          l2_mr_valid <= 1; l2_pending[l2_pick] <= 0;
        end
      end
      if (l2_term_valid && l2_term_ready) begin
        $fdisplay(l2_req_file, "T %h %h %h %h", l2_term.txn_id, l2_term.slice_id,
                  l2_term.slice_count, {30'd0, l2_term.final_state});
        $fflush(l2_req_file);
        scan_status = $fscanf(l2_rsp_file, "%h", l2_status);
        require(scan_status == 1 && l2_status == 32'd0, "real MemoryService cache terminal closed");
        l2_acked++;
      end
    end
  end

  // ------------------------------------------------------------ LSU tasks
  task automatic lsu_issue(input int c, input int seq, input logic wr, input int addr,
                           input logic [31:0] data, input logic [31:0] expect_data,
                           input logic [1:0] fin = COMPLETED,
                           input logic [3:0] err = c031_lsu_pkg::ERR_NONE);
    @(negedge clk);
    wanted[c][seq] = 1; golden[c][seq] = expect_data;
    final_expected[c][seq] = fin; err_expected[c][seq] = err; write_expected[c][seq] = wr;
    req[c] = '{owner:'{ctx_slot:32'(c), ctx_generation:CTX_GEN, owner_op_seq:32'(seq), subop_id:8'd0},
              pc:PC, address:32'(addr), data:data, rd:5'd5, byte_count:3'd4, write:wr,
              unsigned_load:1'b1, float_reg:1'b0, fence:1'b0};
    req_valid[c] = 1;
  endtask

  task automatic lsu_wait_accept(input int c);
    int bound;
    bound = 0;
    #1;
    while (!req_ready[c] && bound < 4000) begin @(negedge clk); #1; bound++; end
    require(req_ready[c], "bounded LSU ingress acceptance");
    @(posedge clk);
    @(negedge clk); req_valid[c] = 0;
  endtask

  task automatic lsu_do(input int c, input int seq, input logic wr, input int addr,
                        input logic [31:0] data, input logic [31:0] expect_data,
                        input logic [1:0] fin = COMPLETED,
                        input logic [3:0] err = c031_lsu_pkg::ERR_NONE);
    lsu_issue(c, seq, wr, addr, data, expect_data, fin, err);
    lsu_wait_accept(c);
  endtask

  task automatic lsu_await(input int c, input int seq);
    int bound;
    bound = 0;
    while (!seen[c][seq] && bound < 20000) begin @(negedge clk); bound++; end
    require(seen[c][seq], "bounded exact LSU completion");
  endtask

  task automatic configure(input int c);
    @(negedge clk);
    for (int s = 0; s < SLOT_COUNT; s++) windows[s] = '0;
    // Scalar SPM window aliasing the Context's Frame placement byte for byte.
    windows[0] = '{valid:1, readable:1, writable:1, cached:0, base:32'(W_SPM), size:32'd4096,
      spm_base:32'(frame_base(c)), stripe_bytes:32'(STRIPE), binding_id:0, binding_generation:0,
      binding_offset:0, arena_generation:ARENA, scope_epoch:SCOPE};
    windows[1] = '{valid:1, readable:1, writable:0, cached:1, base:32'(W_SRC), size:32'd4096,
      spm_base:0, stripe_bytes:32'(STRIPE), binding_id:32'(SRC), binding_generation:1,
      binding_offset:0, arena_generation:ARENA, scope_epoch:SCOPE};
    windows[2] = '{valid:1, readable:1, writable:0, cached:1, base:32'(W_DST), size:32'd4096,
      spm_base:0, stripe_bytes:32'(STRIPE), binding_id:32'(DST), binding_generation:1,
      binding_offset:0, arena_generation:ARENA, scope_epoch:SCOPE};
    config_ctx = 32'(c); config_gen = CTX_GEN; config_valid = 1;
    #1; require(config_ready && !config_reject, "quiescent window install");
    @(posedge clk); @(negedge clk); config_valid = 0;
  endtask

  // ------------------------------------------------------------ MFE tasks
  // One owner-keyed install: the entry authorizes (bid, gen) only for the
  // descriptors of owner (ctx, cgen, agen), by default Context 0's placement.
  task automatic mfe_bind(input int bid, input int gen, input int size, input logic r, input logic w,
                          input int ctx = 0, input logic [31:0] cgen = 32'(CTX_GEN),
                          input logic [31:0] agen = ARENA);
    @(negedge clk);
    bindin = '{id:32'(bid), generation:32'(gen), size:32'(size),
               ctx_slot:32'(ctx), ctx_generation:cgen, arena_generation:agen,
               readable:r, writable:w};
    bind_valid = 1;
    begin : acc
      int bound;
      bound = 0;
      #1;
      while (!bind_ready && bound < 2000) begin @(negedge clk); #1; bound++; end
      require(bind_ready, "MFE binding install accepted");
    end
    @(posedge clk);
    @(negedge clk); bind_valid = 0;
  endtask

  // The matched local retire of one owner: the endpoint's one-cycle pulse.
  task automatic mfe_release(input int ctx, input logic [31:0] cgen, input logic [31:0] agen);
    @(negedge clk);
    rel_owner = '{ctx_slot: 32'(ctx), ctx_generation: cgen, arena_generation: agen};
    rel_valid = 1;
    @(posedge clk);
    @(negedge clk); rel_valid = 0;
    #1;
  endtask

  // cls: 0 must complete; 1 complete or isolated; 2 must fault; 3 must isolate.
  task automatic mfe_issue(input int t, input logic dir_in, input int bid, input int bgen,
                           input int boff, input int loff, input int nbytes, input int ctx,
                           input logic [1:0] cls, input logic [31:0] cgen = 32'(CTX_GEN),
                           input logic [31:0] agen = ARENA);
    final_class[t] = cls;
    issued[t] = 1; issued_count++;
    @(negedge clk);
    desc = '{txn_id:32'(t), src_kind: dir_in ? KIND_EXT : KIND_LOCAL,
            dst_kind: dir_in ? KIND_LOCAL : KIND_EXT, binding_id:32'(bid),
            binding_generation:32'(bgen), binding_offset:32'(boff), local_offset:32'(loff),
            bytes:32'(nbytes), ctx_slot:32'(ctx), ctx_generation:cgen,
            arena_generation:agen, scope_epoch:SCOPE};
    desc_valid = 1;
    begin : acc
      int bound;
      bound = 0;
      #1;
      while (!desc_ready && bound < 20000) begin @(negedge clk); #1; bound++; end
      require(desc_ready, "bounded MFE descriptor acceptance");
    end
    @(posedge clk);
    @(negedge clk); desc_valid = 0;
  endtask

  task automatic mfe_cancel_now(input int t);  // called at a negedge
    mfe_cancel_txn = 32'(t); mfe_cancel_valid = 1;
    @(posedge clk);
    @(negedge clk); mfe_cancel_valid = 0;
  endtask

  task automatic mfe_await(input int t);
    int bound;
    bound = 0;
    while (!got_term[t] && bound < 30000) begin @(negedge clk); bound++; end
    require(got_term[t], "bounded MFE terminal");
  endtask

  // Full closure of every ledger. With cache_pending the Context 0 refill is
  // deliberately withheld by the bench: then exactly that one obligation
  // stays open and everything else must already be closed.
  task automatic close_all(input logic cache_pending = 1'b0);
    int bound;
    // The MFE leg closes first; the cache path follows unless its refill is
    // deliberately withheld.
    bound = 0;
    while ((mfe_outstanding != 0 || sent != acked || qcount != 0 || mr_valid) && bound < 30000) begin
      @(negedge clk); bound++;
    end
    require(mfe_outstanding == 0 && sent == acked && qcount == 0 && !mr_valid,
            "MFE external obligations closed");
    if (!cache_pending) begin
      bound = 0;
      while ((cache_outstanding != 0 || l2_sent != l2_acked || l2_pending != 0 || l2_mr_valid)
             && bound < 30000) begin
        @(negedge clk); bound++;
      end
      require(cache_outstanding == 0 && l2_sent == l2_acked && l2_pending == 0 && !l2_mr_valid,
              "cache path obligations closed");
    end else begin
      require(cache_outstanding != 0 && l2_sent == l2_acked + 1 && l2_pending != 0,
              "the withheld refill stays open while everything else closes");
    end
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      if (cache_pending && c == 0) begin
        require(outstanding[c] == 1 && accepted[c] == terminal[c] + 1,
                "the withheld Context keeps exactly its pending load");
      end else begin
        require(outstanding[c] == 0 && accepted[c] == terminal[c], "LSU credits closed");
      end
      require(spm_accepted[c] == spm_terminal[c], "second-requester bank holders closed");
    end
    require(bank_busy == '0, "bank idle");
    require(port_accepted == port_terminal, "adapter requests closed");
  endtask

  task automatic frame_install(input logic [31:0] ctx, input logic [63:0] cgen,
                               input logic [63:0] agen, input int reserved, input int stripe,
                               input int base);
    @(negedge clk);
    frame = '0;
    frame.valid = 1;
    frame.ctx_generation = cgen; frame.arena_generation = agen;
    frame.reserved_bytes = 32'(reserved); frame.stripe_bytes = 32'(stripe);
    for (int b = 0; b < BANK_COUNT; b++) frame.spm_base[b] = 32'(base);
    frame_ctx = ctx; frame_valid = 1;
    #1; require(frame_ready && !frame_reject, "MFE frame placement accepted");
    @(posedge clk);
    @(negedge clk); frame_valid = 0;
    #1; require(!frame_reject, "frame placement not rejected");
  endtask

  task automatic frame_expect_reject(input logic [31:0] ctx, input int stripe);
    @(negedge clk);
    frame = '0;
    frame.valid = 1;
    frame.ctx_generation = 64'd5; frame.arena_generation = 64'd99;
    frame.reserved_bytes = 32'(FRAME_BYTES); frame.stripe_bytes = 32'(stripe);
    for (int b = 0; b < BANK_COUNT; b++) frame.spm_base[b] = 32'(frame_base(0));
    frame_ctx = ctx; frame_valid = 1;
    #1; require(frame_ready, "idle adapter offers its install port");
    @(posedge clk);
    #1; require(frame_reject, "invalid frame placement rejected");
    @(negedge clk); frame_valid = 0;
  endtask

  task automatic arena_invalidate(input int c, input int bank, input int addr, input int len,
                                  input logic expect_reject, output logic [2:0] code);
    int bound;
    @(negedge clk);
    inv_valid[c] = 1'b1;
    inv_bank[c] = BANK_W'(bank);
    inv_addr[c] = ADDR_W'(addr);
    inv_len[c] = SPM_LEN_W'(len);
    bound = 0;
    #1;
    while (!inv_ready[c] && bound < 4000) begin @(negedge clk); #1; bound++; end
    require(inv_ready[c], "arena invalidation is served");
    @(posedge clk);
    @(negedge clk);
    inv_valid[c] = 1'b0; inv_bank[c] = '0; inv_addr[c] = '0; inv_len[c] = '0;
    bound = 0;
    #1;
    while (!(inv_ack[c] || inv_rej[c]) && bound < 4000) begin @(negedge clk); #1; bound++; end
    require(inv_ack[c] || inv_rej[c], "arena invalidation completes with an ack or a reject");
    code = inv_rej_code[c];
    if (expect_reject) require(inv_rej[c], "out-of-partition invalidation is rejected");
    else require(inv_ack[c], "arena invalidation is acknowledged after the clear");
  endtask

  // ------------------------------------------------- direct adapter drive
  // Present a local request at the current negedge (no handshake wait).
  task automatic tb_present_here(input int ctx, input logic [31:0] cgen, input logic [31:0] agen,
                                 input int loff, input int len, input logic wr,
                                 input logic [LINE_BYTES*8-1:0] data);
    direct_seq++;
    tb_payload = '{txn_id: 32'hD000_0000 + 32'(direct_seq), ctx_slot: 32'(ctx), ctx_generation: cgen,
              arena_generation: agen, local_offset: 32'(loff), length: 32'(len), write: wr, data: data};
    tb_req_valid = 1;
  endtask

  // Wait for the accept of a request presented at the current negedge.
  task automatic tb_wait_accept;
    int bound;
    bound = 0;
    #1;
    while (!port_req_ready && bound < 4000) begin @(negedge clk); #1; bound++; end
    require(port_req_ready, "bounded adapter request acceptance");
    @(posedge clk);
    @(negedge clk); tb_req_valid = 0;
  endtask

  // Both the LSU request and the local request were driven at the current
  // negedge: they compete for the same Context port one cycle later.
  task automatic both_wait_accept(input int c);
    int bound;
    logic scalar_taken, local_taken, scalar_fire, local_fire;
    bound = 0; scalar_taken = 0; local_taken = 0;
    while (!(scalar_taken && local_taken) && bound < 4000) begin
      #1;
      scalar_fire = req_valid[c] && req_ready[c];
      local_fire = tb_req_valid && port_req_ready;
      @(posedge clk);
      @(negedge clk);
      if (scalar_fire) begin req_valid[c] = 0; scalar_taken = 1; end
      if (local_fire) begin tb_req_valid = 0; local_taken = 1; end
      bound++;
    end
    require(scalar_taken && local_taken, "bounded independent ingress handshakes");
  endtask

  task automatic tb_collect(output logic [3:0] status, output logic [LINE_BYTES*8-1:0] data,
                            input int hold);
    int bound;
    bound = 0;
    tb_rsp_ready = 0;
    while (!port_rsp_valid && bound < 5000) begin @(negedge clk); bound++; end
    require(port_rsp_valid, "bounded adapter response");
    repeat (hold) @(negedge clk);
    status = port_rsp.status; data = port_rsp.data;
    tb_rsp_ready = 1;
    @(posedge clk);
    @(negedge clk); tb_rsp_ready = 0;
  endtask

  task automatic tb_req(input int ctx, input logic [31:0] cgen, input logic [31:0] agen,
                        input int loff, input int len, input logic wr,
                        input logic [LINE_BYTES*8-1:0] data,
                        output logic [3:0] status, output logic [LINE_BYTES*8-1:0] data_out);
    @(negedge clk);
    tb_present_here(ctx, cgen, agen, loff, len, wr, data);
    tb_wait_accept;
    tb_collect(status, data_out, 0);
  endtask

  initial begin : run
    int sbase, tbase, wbase, st0, lb;
    logic [63:0] snt, lnt;
    logic [3:0] st;
    logic [2:0] code;
    logic [LINE_BYTES*8-1:0] rd;
    logic [31:0] lu_w [4];

    require($value$plusargs("MFE=%s", mfe_endpoint), "MFE service endpoint provided");
    require($value$plusargs("L2=%s", l2_endpoint), "cache service endpoint provided");
    mfe_req_file = $fopen({mfe_endpoint, ".req"}, "w");
    mfe_rsp_file = $fopen({mfe_endpoint, ".rsp"}, "r");
    l2_req_file = $fopen({l2_endpoint, ".req"}, "w");
    l2_rsp_file = $fopen({l2_endpoint, ".rsp"}, "r");
    require(mfe_req_file != 0 && mfe_rsp_file != 0 && l2_req_file != 0 && l2_rsp_file != 0,
            "open real service FIFOs");
    req_valid = '0; rsp_ready = '1; cancel = '0; config_valid = 1'b0; config_ctx = '0;
    config_gen = CTX_GEN; profile_valid = 1'b0; cache_config_valid = 1'b0;
    desc_valid = 1'b0; bind_valid = 1'b0; term_ready = 1'b1;
    inv_valid = '0; inv_bank = '0; inv_addr = '0; inv_len = '0;
    cp_inject_req = '0; exp_write_payload = '0;
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      req[c] = '0; cancel_gen[c] = CTX_GEN; lsu_rsp_held[c] = 1'b0; held_lsu_rsp[c] = '0;
      spm_held[c] = 1'b0; held_spm[c] = '0; spm_seen[c] = '0;
      for (int s = 0; s < 1024; s++) begin
        wanted[c][s] = 1'b0; seen[c][s] = 1'b0; golden[c][s] = '0;
        final_expected[c][s] = COMPLETED; err_expected[c][s] = '0; write_expected[c][s] = 1'b0;
      end
    end
    bank_busy_prev = '0;
    for (int b = 0; b < BANK_COUNT; b++) bank_rise[b] = 0;
    for (int s = 0; s < SLOT_COUNT; s++) windows[s] = '0;
    for (int t = 0; t < 1024; t++) begin
      final_class[t] = 2'd0; got_term[t] = 1'b0; issued[t] = 1'b0;
    end
    repeat (4) @(negedge clk); rst_n = 1;
    @(negedge clk); profile_valid = 1;
    @(negedge clk); require(profile_ack && !profile_reject, "bank profile commit"); profile_valid = 0;
    cache_config_valid = 1;
    do @(posedge clk); while (!cache_config_ready);
    @(negedge clk); cache_config_valid = 1'b0;
    begin : wait_cfg
      int limit;
      limit = 0;
      while (!cache_config_done && limit < 100) begin @(negedge clk); limit++; end
      require(cache_config_done && !cache_config_error, "cache and MSHR profile commit");
    end
    configure(0);
    if (CONTEXT_COUNT == 2) configure(PEER);
    mfe_bind(SRC, 1, 4096, 1'b1, 1'b0);
    mfe_bind(DST, 1, 4096, 1'b1, 1'b1);
    frame_install(32'd0, 64'(CTX_GEN), 64'(ARENA), FRAME_BYTES, STRIPE, frame_base(0));
    frame_expect_reject(32'd7, STRIPE);  // Context slot out of range
    frame_expect_reject(32'd0, 0);       // zero stripe

    // ========== MFE L2->L1 bytes observed by scalar LSU loads ==========
    sbase = int'(spm_accepted[0]);
    require(spm_terminal[0] == spm_accepted[0], "no holder before the inbound move");
    mfe_issue(100, 1'b1, SRC, 1, 96, 16, 64, 0, 2'd0);
    mfe_await(100); close_all;
    require(spm_accepted[0] == 64'(sbase + 1) && spm_terminal[0] == 64'(sbase + 1),
            "the inbound write held and released the shared bank exactly once");
    require(local_sent_c == 64'd1 && local_rsps_c == 64'd1, "one local leg per inbound segment");
    for (int i = 0; i < 16; i++) begin
      lsu_do(0, 1 + i, 1'b0, W_SPM + 16 + 4*i, 32'd0, seed_word(96 + 4*i));
      lsu_await(0, 1 + i);
    end
    // Neighbours were never written: no invented bytes on either side.
    lsu_do(0, 40, 1'b0, W_SPM + 8, 32'd0, 32'd0, FAULTED, c031_lsu_pkg::ERR_UNINITIALIZED);
    lsu_await(0, 40);
    lsu_do(0, 41, 1'b0, W_SPM + 80, 32'd0, 32'd0, FAULTED, c031_lsu_pkg::ERR_UNINITIALIZED);
    lsu_await(0, 41);

    // ========== LSU stores are the bytes of the MFE L1->L2 write ==========
    mfe_issue(101, 1'b1, SRC, 1, 512, 192, 64, 0, 2'd0);
    mfe_await(101); close_all;
    lsu_do(0, 50, 1'b0, W_SPM + 200, 32'd0, seed_word(512 + 8));
    lsu_await(0, 50);
    lu_w[0] = 32'h1122_3344; lu_w[1] = 32'h5566_7788;
    lu_w[2] = 32'h99AA_BBCC; lu_w[3] = 32'hDDEE_FF01;
    for (int i = 0; i < 4; i++) begin
      lsu_do(0, 54 + i, 1'b1, W_SPM + 200 + 4*i, lu_w[i], 32'd0);
      lsu_await(0, 54 + i);
    end
    exp_write_payload = '0;
    for (int k = 0; k < 64; k++) begin
      if (192 + k >= 200 && 192 + k < 216)
        exp_write_payload[8*k +: 8] = lu_w[(192 + k - 200) / 4][(((192 + k - 200) % 4) * 8) +: 8];
      else
        exp_write_payload[8*k +: 8] = seedb(512 + k, 0);
    end
    exp_write_en = 1; exp_write_len = 32'd64;
    mfe_issue(102, 1'b0, DST, 1, 256, 192, 64, 0, 2'd0);
    mfe_await(102); close_all;
    exp_write_en = 0;
    require(writes_n == 1, "the outbound move issued exactly one real external write");
    // LSU reads of the same local range agree with the bytes just moved.
    lsu_do(0, 58, 1'b0, W_SPM + 192, 32'd0, seed_word(512));
    lsu_do(0, 59, 1'b0, W_SPM + 200, 32'd0, lu_w[0]);
    lsu_do(0, 60, 1'b0, W_SPM + 216, 32'd0, seed_word(512 + 24));
    lsu_await(0, 58); lsu_await(0, 59); lsu_await(0, 60);
    // The same HBM bytes read back through the real cache path.
    for (int i = 0; i < 16; i++) begin
      lsu_do(0, 70 + i, 1'b0, W_DST + 256 + 4*i, 32'd0, word_of(exp_write_payload, 4*i));
      lsu_await(0, 70 + i);
    end
    // A plain cached-window load of the source binding through the same cache path.
    lsu_do(0, 61, 1'b0, W_SRC + 64, 32'd0, seed_word(64));
    lsu_await(0, 61);
    close_all;
    // And read back by the MFE itself into a fresh local range.
    mfe_issue(104, 1'b1, DST, 1, 256, 576, 64, 0, 2'd0);
    mfe_await(104); close_all;
    for (int i = 0; i < 16; i++) begin
      lsu_do(0, 86 + i, 1'b0, W_SPM + 576 + 4*i, 32'd0, word_of(exp_write_payload, 4*i));
      lsu_await(0, 86 + i);
    end

    // ========== direct adapter drive: identity and range faults ==========
    @(negedge clk); direct_mode = 1'b1;
    sbase = int'(spm_accepted[0]); st0 = int'(port_stale);
    tb_req(0, 32'd6, ARENA, 2048, 16, 1'b0, '0, st, rd);
    require(st == SPM_STS_PLACEMENT && rd == '0, "stale Context generation faults the local leg");
    tb_req(0, 32'(CTX_GEN), 32'd100, 2048, 16, 1'b0, '0, st, rd);
    require(st == SPM_STS_PLACEMENT && rd == '0, "stale arena generation faults the local leg");
    tb_req(32'hFFFF_FFFF, 32'(CTX_GEN), ARENA, 2048, 16, 1'b0, '0, st, rd);
    require(st == SPM_STS_PLACEMENT && rd == '0, "full-width Context slot is checked before any index");
    tb_req(1, 32'(CTX_GEN), ARENA, 2048, 16, 1'b0, '0, st, rd);
    require(st == SPM_STS_PLACEMENT, "a Context without a placement never reaches a bank");
    tb_req(2, 32'(CTX_GEN), ARENA, 2048, 16, 1'b0, '0, st, rd);
    require(st == SPM_STS_PLACEMENT, "a Context slot is never matched by a truncated compare");
    require(port_stale == 64'(st0 + 5), "placement faults are counted stale");
    require(spm_accepted[0] == 64'(sbase), "placement faults touch no bank port");
    tb_req(0, 32'(CTX_GEN), ARENA, FRAME_BYTES - 8, 16, 1'b0, '0, st, rd);
    require(st == SPM_STS_RANGE, "a range past the reserved bytes faults");
    tb_req(0, 32'(CTX_GEN), ARENA, FRAME_BYTES, 1, 1'b0, '0, st, rd);
    require(st == SPM_STS_RANGE, "an offset at the reserved bound faults");
    tb_req(0, 32'(CTX_GEN), ARENA, 2048, 0, 1'b0, '0, st, rd);
    require(st == SPM_STS_RANGE, "a zero length faults");
    tb_req(0, 32'(CTX_GEN), ARENA, 2048, LINE_BYTES + 1, 1'b0, '0, st, rd);
    require(st == SPM_STS_RANGE, "a length above LINE_BYTES faults");
    require(spm_accepted[0] == 64'(sbase), "range faults touch no bank port");

    // ========== never-written bytes are a fault, never data ==========
    tb_req(0, 32'(CTX_GEN), ARENA, 2048, 16, 1'b0, '0, st, rd);
    require(st == SPM_STS_UNINITIALIZED && rd == '0, "never-written bytes are a fault, never data");
    tb_req(0, 32'(CTX_GEN), ARENA, 2112, 8, 1'b1, pattern(2112, 8), st, rd);
    require(st == SPM_STS_COMPLETE, "a direct local write completes after its release");
    tb_req(0, 32'(CTX_GEN), ARENA, 2112, 16, 1'b0, '0, st, rd);
    require(st == SPM_STS_UNINITIALIZED && rd == '0, "one unwritten byte faults the whole read");
    tb_req(0, 32'(CTX_GEN), ARENA, 2112, 8, 1'b0, '0, st, rd);
    require(st == SPM_STS_COMPLETE && rd == pattern(2112, 8), "written bytes read back exactly");
    tb_req(0, 32'(CTX_GEN), ARENA, 2104, 16, 1'b0, '0, st, rd);
    require(st == SPM_STS_UNINITIALIZED, "a cross-stripe read checks validity in every segment");
    lsu_do(0, 110, 1'b0, W_SPM + 2112, 32'd0, word_of(pattern(2112, 8), 0));
    lsu_do(0, 111, 1'b0, W_SPM + 2120, 32'd0, 32'd0, FAULTED, c031_lsu_pkg::ERR_UNINITIALIZED);
    lsu_do(0, 112, 1'b1, W_SPM + 2200, 32'h0BAD_F00D, 32'd0);
    lsu_await(0, 110); lsu_await(0, 111); lsu_await(0, 112);
    tb_req(0, 32'(CTX_GEN), ARENA, 2200, 4, 1'b0, '0, st, rd);
    require(st == SPM_STS_COMPLETE && rd == 512'h0000_0000_0BAD_F00D,
            "an LSU store is returned by a local read, upper bytes zero");

    // ========== a bank reject through the shared port is a range fault ===
    sbase = int'(spm_accepted[0]);
    frame_install(32'd0, 64'(CTX_GEN), 64'(ARENA), FRAME_BYTES, STRIPE, SYSTEM_RESERVED_BYTES - 8);
    tb_req(0, 32'(CTX_GEN), ARENA, 0, 16, 1'b0, '0, st, rd);
    require(st == SPM_STS_RANGE && spm_accepted[0] == 64'(sbase),
            "bank reject (reserved system bytes) leaves no holder");
    frame_install(32'd0, 64'(CTX_GEN), 64'(ARENA), FRAME_BYTES, STRIPE, SPM_BYTES_PER_BANK[1]);
    tb_req(0, 32'(CTX_GEN), ARENA, 0, 16, 1'b0, '0, st, rd);
    require(st == SPM_STS_RANGE && spm_accepted[0] == 64'(sbase),
            "bank reject (cache partition) leaves no holder");
    frame_install(32'd0, 64'(CTX_GEN), 64'(ARENA), FRAME_BYTES, STRIPE, frame_base(0));
    tb_req(0, 32'(CTX_GEN), ARENA, 2112, 8, 1'b0, '0, st, rd);
    require(st == SPM_STS_COMPLETE && rd == pattern(2112, 8),
            "the restored placement reads the same physical bytes");

    // ========== per-Context round robin on the shared bank port ==========
    // The two contenders use different banks (stripe 32 = bank 0 for the
    // scalar stores, stripe 31 = bank 15 for the local writes), so the bank
    // that goes busy first names the source granted the Context port.
    sbase = int'(spm_accepted[0]);
    lsu_do(0, 200, 1'b1, W_SPM + 1028, 32'h2000_0001, 32'd0);
    lsu_await(0, 200);
    lsu_issue(0, 201, 1'b1, W_SPM + 1032, 32'h2010_0001, 32'd0);
    tb_present_here(0, 32'(CTX_GEN), ARENA, 1000, 16, 1'b1, pattern(1000, 16));
    both_wait_accept(0);
    tb_collect(st, rd, 0);
    require(st == SPM_STS_COMPLETE, "a contended second-requester write completes");
    lsu_await(0, 201);
    require(spm_seen[0] == 64'(sbase + 1) && bank_rise[15] < bank_rise[0],
            "after a scalar holder the second requester goes first");
    tb_req(0, 32'(CTX_GEN), ARENA, 1056, 16, 1'b1, pattern(1056, 16), st, rd);
    require(st == SPM_STS_COMPLETE, "an uncontended second-requester write completes");
    lsu_issue(0, 202, 1'b1, W_SPM + 1036, 32'h2020_0001, 32'd0);
    tb_present_here(0, 32'(CTX_GEN), ARENA, 1008, 16, 1'b1, pattern(1008, 16));
    both_wait_accept(0);
    lsu_await(0, 202);
    tb_collect(st, rd, 0);
    require(st == SPM_STS_COMPLETE, "the deferred second-requester write completes");
    require(spm_seen[0] == 64'(sbase + 3) && bank_rise[0] < bank_rise[15],
            "after a second-requester holder the scalar launch goes first");
    lsu_do(0, 300, 1'b0, W_SPM + 1032, 32'd0, 32'h2010_0001);
    lsu_do(0, 301, 1'b0, W_SPM + 1036, 32'd0, 32'h2020_0001);
    lsu_do(0, 302, 1'b0, W_SPM + 1000, 32'd0, word_of(pattern(1000, 16), 0));
    lsu_do(0, 303, 1'b0, W_SPM + 1008, 32'd0, word_of(pattern(1008, 16), 0));
    for (int i = 0; i < 4; i++) lsu_await(0, 300 + i);

    // ========== one outstanding request, held response, busy install ======
    @(negedge clk);
    tb_present_here(0, 32'(CTX_GEN), ARENA, 1088, 16, 1'b1, pattern(1088, 16));
    tb_wait_accept;
    @(negedge clk); frame_valid = 1; frame_ctx = 32'd0;
    #1; require(!frame_ready, "no placement install while a request is outstanding");
    @(posedge clk);
    #1; require(frame_reject, "a busy install is rejected and leaves the placement alone");
    @(negedge clk); frame_valid = 0;
    tb_present_here(0, 32'(CTX_GEN), ARENA, 1104, 16, 1'b1, pattern(1104, 16));
    repeat (8) begin
      @(negedge clk); #1;
      require(!port_req_ready, "at most one outstanding local request");
    end
    tb_collect(st, rd, 3);
    require(st == SPM_STS_COMPLETE, "a held response completes after its release");
    tb_wait_accept;
    tb_collect(st, rd, 0);
    require(st == SPM_STS_COMPLETE, "the queued request runs after the held response");

    // ========== LSU completion backpressure while the MFE proceeds =======
    tb_req(0, 32'(CTX_GEN), ARENA, 1536, 16, 1'b1, pattern(1536, 16), st, rd);
    rsp_ready[0] = 1'b0;
    lsu_do(0, 210, 1'b0, W_SPM + 1536, 32'd0, word_of(pattern(1536, 16), 0));
    repeat (20) @(negedge clk);
    require(!seen[0][210] && outstanding[0] == 1 && rsp_valid[0], "an LSU completion parks under backpressure");
    tb_req(0, 32'(CTX_GEN), ARENA, 1552, 16, 1'b1, pattern(1552, 16), st, rd);
    require(st == SPM_STS_COMPLETE && !seen[0][210],
            "the shared bank serves the MFE while an LSU completion is held");
    rsp_ready[0] = 1'b1;
    lsu_await(0, 210);
    lsu_do(0, 211, 1'b0, W_SPM + 1552, 32'd0, word_of(pattern(1552, 16), 0));
    lsu_await(0, 211);
    @(negedge clk); direct_mode = 1'b0;

    if (CONTEXT_COUNT == 2) begin
      // ===== concurrent Contexts: one bank, separate placements ==========
      frame_install(32'(PEER), 64'(CTX_GEN), 64'(ARENA), FRAME_BYTES, STRIPE, frame_base(PEER));
      // The peer Context holds its OWN entries for the same shared read-only
      // source and the destination under its own owner key: with two Contexts
      // x two bindings the four-entry table is exactly full (capacity).
      mfe_bind(SRC, 1, 4096, 1'b1, 1'b0, PEER);
      mfe_bind(DST, 1, 4096, 1'b1, 1'b1, PEER);
      require(bind_live == 4'b1111, "two Contexts share one view through independent entries");
      sbase = int'(spm_accepted[PEER]);
      mfe_issue(110, 1'b1, SRC, 1, 1024, 16, 64, PEER, 2'd0);
      lsu_do(0, 220, 1'b1, W_SPM + 16, 32'h0C0C_0C0C, 32'd0);  // Context 0 store, same bank
      lsu_await(0, 220);
      mfe_await(110); close_all;
      require(spm_accepted[PEER] == 64'(sbase + 1) && spm_terminal[PEER] == 64'(sbase + 1),
              "the peer Context's bank holder closed");
      for (int i = 0; i < 16; i++) begin
        lsu_do(PEER, 40 + i, 1'b0, W_SPM + 16 + 4*i, 32'd0, seed_word(1024 + 4*i));
        lsu_await(PEER, 40 + i);
      end
      // Each Context reads its own bytes from the same window address.
      lsu_do(0, 221, 1'b0, W_SPM + 16, 32'd0, 32'h0C0C_0C0C);
      lsu_do(0, 222, 1'b0, W_SPM + 36, 32'd0, seed_word(96 + 20));
      lsu_await(0, 221); lsu_await(0, 222);
      // Peer LSU stores -> peer MFE -> external; Context 0 reads them through its cache.
      mfe_issue(111, 1'b1, SRC, 1, 2048, 64, 64, PEER, 2'd0);
      mfe_await(111); close_all;
      for (int i = 0; i < 4; i++) begin
        lu_w[i] = 32'h7100_0000 + 32'(i);
        lsu_do(PEER, 60 + i, 1'b1, W_SPM + 80 + 4*i, lu_w[i], 32'd0);
        lsu_await(PEER, 60 + i);
      end
      exp_write_payload = '0;
      for (int k = 0; k < 64; k++) begin
        if (64 + k >= 80 && 64 + k < 96)
          exp_write_payload[8*k +: 8] = lu_w[(64 + k - 80) / 4][(((64 + k - 80) % 4) * 8) +: 8];
        else
          exp_write_payload[8*k +: 8] = seedb(2048 + k, 0);
      end
      exp_write_en = 1; exp_write_len = 32'd64;
      mfe_issue(112, 1'b0, DST, 1, 3072, 64, 64, PEER, 2'd0);
      mfe_await(112); close_all;
      exp_write_en = 0;
      for (int i = 0; i < 16; i++) begin
        lsu_do(0, 230 + i, 1'b0, W_DST + 3072 + 4*i, 32'd0, word_of(exp_write_payload, 4*i));
        lsu_await(0, 230 + i);
      end
      // ===== a peer's MFE completes while Context 0 waits on a refill =====
      deliver_l2 = 1'b0; lb = l2_sent;
      lsu_do(0, 250, 1'b0, W_SRC + 1600, 32'd0, seed_word(1600));
      while (l2_sent == lb) @(negedge clk);
      mfe_issue(113, 1'b1, SRC, 1, 3072, 128, 64, PEER, 2'd0);
      mfe_await(113); close_all(1'b1);
      require(!seen[0][250], "Context 0 still waits for its withheld external response");
      deliver_l2 = 1'b1;
      lsu_await(0, 250); close_all;
      // The peer Task's matched retire releases exactly the peer's two
      // entries; Context 0's entries stay live (independent release).
      mfe_release(PEER, 32'(CTX_GEN), ARENA);
      require(bind_live == 4'b0011 && bind_released == 64'd2 && bind_refused == 64'd0,
              "a retire released exactly its own Context's entries");
    end

    // ========== cancel with an ACCEPTED local write ======================
    mfe_issue(105, 1'b1, SRC, 1, 768, 384, 64, 0, 2'd0);  // local source of the outbound leg
    mfe_await(105); close_all;
    deliver = 1'b0; lb = sent; sbase = int'(spm_accepted[0]); tbase = int'(spm_terminal[0]);
    mfe_issue(130, 1'b1, SRC, 1, 2304, 320, 64, 0, 2'd3);
    while (sent == lb) @(negedge clk);
    require(spm_accepted[0] == 64'(sbase), "no local write before the external response");
    deliver = 1'b1;
    begin : wait_local
      int bound;
      bound = 0;
      while (spm_accepted[0] == 64'(sbase) && bound < 5000) begin @(negedge clk); bound++; end
      require(spm_accepted[0] == 64'(sbase + 1), "the inbound write was accepted by the shared bank");
    end
    mfe_cancel_now(130);
    mfe_await(130); close_all;
    require(last_final == MFE_ISOLATED, "a cancelled inbound move isolates after its accepted write");
    require(spm_terminal[0] == 64'(tbase + 1), "the accepted local write ran to its real release");
    for (int i = 0; i < 16; i++) begin
      lsu_do(0, 400 + i, 1'b0, W_SPM + 320 + 4*i, 32'd0, seed_word(2304 + 4*i));
      lsu_await(0, 400 + i);
    end

    // ========== cancel with an ACCEPTED local read, no external write ====
    request_enable = 1'b0; wbase = writes_n; sbase = int'(spm_accepted[0]); tbase = int'(spm_terminal[0]);
    mfe_issue(131, 1'b0, DST, 1, 2432, 384, 64, 0, 2'd3);
    begin : wait_local2
      int bound;
      bound = 0;
      while (spm_accepted[0] == 64'(sbase) && bound < 5000) begin @(negedge clk); bound++; end
      require(spm_accepted[0] == 64'(sbase + 1), "the outbound local read was accepted by the shared bank");
    end
    repeat (6) begin
      @(negedge clk); #1;
      require(!mem_ready && writes_n == wbase, "the external write is not accepted while stalled");
    end
    mfe_cancel_now(131);
    repeat (4) @(negedge clk);
    require(writes_n == wbase, "no external write follows the cancel mark");
    request_enable = 1'b1;
    mfe_await(131); close_all;
    require(last_final == MFE_ISOLATED && writes_n == wbase,
            "a cancelled outbound move isolates with zero external bytes");
    require(spm_terminal[0] == 64'(tbase + 1), "the accepted local read ran to its real release");

    // ========== late external response after a cancel ====================
    deliver = 1'b0; lb = sent; sbase = int'(spm_accepted[0]);
    mfe_issue(132, 1'b1, SRC, 1, 2368, 448, 64, 0, 2'd3);
    while (sent == lb) @(negedge clk);
    mfe_cancel_now(132);
    repeat (4) @(negedge clk);
    require(!got_term[132], "the marked inbound transaction still owns its external read");
    deliver = 1'b1;
    mfe_await(132); close_all;
    require(spm_accepted[0] == 64'(sbase), "the late response delivers no local write");
    lsu_do(0, 420, 1'b0, W_SPM + 448, 32'd0, 32'd0, FAULTED, c031_lsu_pkg::ERR_UNINITIALIZED);
    lsu_await(0, 420);

    // ========== never-written local bytes move zero external bytes =======
    wbase = writes_n;
    mfe_issue(133, 1'b0, DST, 1, 2560, 3072, 64, 0, 2'd2);
    mfe_await(133); close_all;
    require(writes_n == wbase && last_error == SPM_STS_UNINITIALIZED,
            "an uninitialized local read faults with zero external writes");

    // ========== stale generations through the real engine ================
    // The owner-keyed table refuses them at AUTHORIZE (ERR_BINDING, by value
    // SPM_STS_PLACEMENT): zero external requests and zero local requests, so
    // nothing reaches a bank. (The adapter's own placement judgement is
    // exercised by the direct adapter drive above.)
    sbase = int'(spm_accepted[0]); snt = sent_c; lnt = local_sent_c;
    mfe_issue(134, 1'b1, SRC, 1, 2432, 704, 64, 0, 2'd2, 32'd6, ARENA);
    mfe_await(134); close_all;
    require(last_error == SPM_STS_PLACEMENT && spm_accepted[0] == 64'(sbase) &&
            sent_c == snt && local_sent_c == lnt,
            "a stale Context generation owns no entry and never reaches a bank");
    mfe_issue(135, 1'b1, SRC, 1, 2496, 704, 64, 0, 2'd2, 32'(CTX_GEN), 32'd100);
    mfe_await(135); close_all;
    require(last_error == SPM_STS_PLACEMENT && spm_accepted[0] == 64'(sbase) &&
            sent_c == snt && local_sent_c == lnt,
            "a stale arena generation owns no entry and never reaches a bank");
    lsu_do(0, 430, 1'b0, W_SPM + 704, 32'd0, 32'd0, FAULTED, c031_lsu_pkg::ERR_UNINITIALIZED);
    lsu_await(0, 430);

    // ========== arena invalidation of the real shared bytes ==========
    // The inbound bytes at local 16..31 are bank 0, frame_base(0)+16.
    arena_invalidate(0, loff_bank(16), loff_addr(0, 16), 16, 1'b0, code);
    lsu_do(0, 500, 1'b0, W_SPM + 16, 32'd0, 32'd0, FAULTED, c031_lsu_pkg::ERR_UNINITIALIZED);
    lsu_do(0, 501, 1'b0, W_SPM + 28, 32'd0, 32'd0, FAULTED, c031_lsu_pkg::ERR_UNINITIALIZED);
    lsu_do(0, 502, 1'b0, W_SPM + 36, 32'd0, seed_word(96 + 20));  // outside the range: untouched
    lsu_await(0, 500); lsu_await(0, 501); lsu_await(0, 502);
    // Out-of-partition ranges are rejected: the bank keeps its protection.
    arena_invalidate(0, 0, 0, 32, 1'b1, code);
    require(code == 3'd4, "reserved system bytes are not arena-invalidatable");
    arena_invalidate(0, 0, SPM_BYTES_PER_BANK[1], 32, 1'b1, code);
    require(code == 3'd5, "cache partition bytes are not arena-invalidatable");
    // The reclaimed range is writable again and readable by the LSU.
    mfe_issue(140, 1'b1, SRC, 1, 96, 16, 64, 0, 2'd0);
    mfe_await(140); close_all;
    lsu_do(0, 503, 1'b0, W_SPM + 16, 32'd0, seed_word(96));
    lsu_await(0, 503);

    // ========== the cache data port is not a bypass into SPM ==========
    cp_inject = 1'b1;
    @(negedge clk);
    cp_inject_req = '0;
    cp_inject_req.valid = 1'b1; cp_inject_req.write = 1'b1;
    cp_inject_req.bank = BANK_W'(loff_bank(16));
    cp_inject_req.address = ADDR_W'(frame_base(0) + 16);
    cp_inject_req.beats = BEAT_W'(1);
    cp_inject_req.wmode = 1'b0; cp_inject_req.wben = '1; cp_inject_req.wdata = '1;
    repeat (3) begin
      @(negedge clk); #1;
      require(cp_rsp.reject && !cp_rsp.ready, "SPM addresses are rejected on the cache data port");
    end
    cp_inject_req.valid = 1'b0; cp_inject = 1'b0;
    lsu_do(0, 504, 1'b0, W_SPM + 16, 32'd0, seed_word(96));
    lsu_await(0, 504);

    // ========== exact closure ==========
    close_all;
    for (int t = 0; t < 1024; t++)
      if (issued[t]) require(got_term[t], "exactly one terminal per issued descriptor");
    require(trk_terminals == 64'(issued_count), "tracker terminals equal issued descriptors");
    require(local_sent_c == local_rsps_c, "every engine local leg was answered");
    require(local_stale_c == 64'd0 && stale_c == 64'd0, "no stale local or external response");
    require(bind_live == 4'b0011 && bind_refused == 64'd0 && !bind_conflict &&
            bind_released == (CONTEXT_COUNT == 2 ? 64'd2 : 64'd0),
            "the binding table holds exactly Context 0's two entries at closure");
    require(sent_c == 64'(sent) && acks_c == 64'(acked) && rsps_c == sent_c,
            "bench and engine agree on the wire traffic");
    $fdisplay(mfe_req_file, "D"); $fflush(mfe_req_file);
    scan_status = $fscanf(mfe_rsp_file, "%h", service_status);
    require(scan_status == 1 && service_status == 32'd0, "MemoryService MFE ledger zero leaks");
    $fdisplay(l2_req_file, "D"); $fflush(l2_req_file);
    scan_status = $fscanf(l2_rsp_file, "%h", l2_status);
    require(scan_status == 1 && l2_status == 32'd0, "MemoryService cache ledger zero leaks");
    $display("C040_PASS tb_c040d_shared_l1 contexts=%0d checks=%0d mfe_external=%0d cache_external=%0d",
             CONTEXT_COUNT, checks, sent, l2_sent);
    $display("C040_BIND live=%b released=%0d refused=%0d", bind_live, bind_released, bind_refused);
    $fclose(mfe_req_file); $fclose(mfe_rsp_file); $fclose(l2_req_file); $fclose(l2_rsp_file);
    $finish;
  end

  initial begin
    #200_000_000;
    $fatal(1, "C040_ASSERT tb_c040d_shared_l1 watchdog");
  end
endmodule
