// tb_mfe_binding_lifetime.sv — C041 prerequisite: the owner-keyed mfe_top
// binding table and its per-Task release, against the real byte paths.
//
// DUT: real mfe_top (BINDINGS = 4, the oneTile top's value) -> real
// mfe_l1_port -> the second-requester port of the real lsu_mslot -> its single
// l1_bank. The external leg is the real C023 MemoryService over the FIFO
// endpoint given by +SERVICE (c032_mfe_peer.py). Local bytes are observed only
// through scalar LSU loads of windows that alias each Context's Frame
// placement; there is no lpeek and no shadow array.
//
// Owners (the provenance every descriptor of a Task carries): A1 = (slot 0,
// Context generation 1, Arena 1), B1 = (slot 1, 1, 2) at C2, the relaunches
// A2 = (0, 2, 3) and A3 = (0, 3, 5). The endpoint's matched local RETIRE is
// this bench's one-cycle release pulse carrying exactly that triple.
//
// Proves:
//   * two Contexts hold independent entries for one shared read-only view and
//     the four-entry table is exactly full at C2 (two Contexts x two bindings);
//     an entry authorizes only its own owner and only its own permissions;
//   * an exact re-presentation is idempotent; a permission-widening replay, a
//     permission-narrowing replay, a replay with another size and a replay of
//     another Context generation of the same slot are refused (ready low,
//     conflict high, table unchanged); a full table is a plain stall;
//   * the old failure made observable: while the previous generation's entry
//     is live the relaunch's install is refused (a permanent LS_BIND stall
//     before the per-Task release existed), and the same install is accepted
//     right after that Task's retire;
//   * a retire never bypasses the drain: a release whose owner still has a
//     live record is refused whole and the in-flight transaction then
//     completes with its real bytes; a release of another Arena generation,
//     of a Context generation that never owned an entry, of an unknown slot or
//     of another slot changes nothing live;
//   * reuse without reset: after the retire the owner's descriptors fault, the
//     relaunch installs under its own generation and moves real bytes, twice;
//   * a stale generation against the actual byte path: an entry authorizes its
//     generation, but a placement that moved on refuses the local write (the
//     wire leg still closes FAULTED) and no local byte changes.
//
// One `C041_BIND_PASS tb_mfe_binding_lifetime contexts=N checks=K` record and
// one `C041_BIND_TABLE live=B released=R refused=F` record per green run.
`timescale 1ns/1ps
module tb_mfe_binding_lifetime;
  import c029_params_pkg::*;
  import c031_lsu_pkg::cache_response_t;
  import c031_lsu_pkg::completion_t;
  import c031_lsu_pkg::mfe_frame_t;
  import c031_lsu_pkg::request_t;
  import c031_lsu_pkg::spm_request_t;
  import c031_lsu_pkg::spm_response_t;
  import c031_lsu_pkg::window_t;
  import c032_mfe_pkg::*;

  // The harness injects -GCONTEXT_COUNT=N (C1/C2). At C1 every Context-1
  // reference collapses onto Context 0 so the bench still elaborates; the
  // second Context's scenarios themselves run at C2 only.
  parameter int unsigned CONTEXT_COUNT = C2_CONTEXTS;
  localparam int unsigned PEER = (CONTEXT_COUNT > 1) ? 1 : 0;
  // Entries take the lowest free place: one Task's two entries are places 0
  // and 2 once a second Context holds places 1 and 3.
  localparam logic [3:0] OWN = (CONTEXT_COUNT > 1) ? 4'b0101 : 4'b0011;
  localparam logic [3:0] FULL = (CONTEXT_COUNT > 1) ? 4'b1111 : 4'b0011;
  localparam logic [3:0] OTHERS = FULL & ~OWN;
  localparam int unsigned RELEASED_TOTAL = (CONTEXT_COUNT > 1) ? 7 : 5;
  localparam int unsigned SRC = 17, DST = 18;  // c032_mfe_peer.py bindings, generation 1
  localparam int unsigned FRAME_BYTES = 512, STRIPE = LINE_BYTES;
  localparam logic [31:0] WIN_BASE = 32'h1000;
  localparam logic [15:0] LSU_GEN = 16'd7;
  localparam logic [31:0] SCOPE = 32'd77;
  localparam logic [1:0] L_COMPLETED = c031_lsu_pkg::COMPLETED;
  localparam logic [3:0] L_ERR_NONE = c031_lsu_pkg::ERR_NONE;

  logic clk = 0, rst_n = 0;
  always #5 clk = ~clk;

  // ---- engine side ----
  logic desc_valid = 0, desc_ready;
  mfe_desc_t desc;
  logic bind_valid = 0, bind_ready;
  mfe_binding_t bindin;
  logic rel_valid = 0;
  mfe_binding_owner_t rel_owner;
  logic [3:0] bind_live;
  logic bind_conflict;
  logic [63:0] bind_released, bind_refused;
  logic term_valid, term_ready = 1;
  mfe_terminal_t term;
  logic mem_valid, mem_ready, mr_valid = 0, mr_ready, ack_valid, ack_ready = 1;
  mfe_mem_req_t mem;
  mfe_mem_rsp_t mr;
  mfe_term_ack_t ack;
  logic lreq_valid, lreq_ready, lrsp_valid, lrsp_ready;
  mfe_local_req_t lreq;
  mfe_local_rsp_t lrsp;
  logic [$clog2(MFE_INFLIGHT+1)-1:0] outstanding;
  logic [63:0] sent_c, rsps_c, acks_c, stale_c, lsent_c, lrsps_c, lstale_c, lfault_c;
  logic [3:0] dut_err;
  logic dut_inv, poisoned;

  mfe_top #(.LOCAL_BYTES(FRAME_BYTES), .BINDINGS(4)) dut (
    .clk, .rst_n,
    .desc_valid_i(desc_valid), .desc_ready_o(desc_ready), .desc_i(desc),
    .bind_valid_i(bind_valid), .bind_ready_o(bind_ready), .bind_i(bindin),
    .rel_valid_i(rel_valid), .rel_i(rel_owner),
    .cancel_valid_i(1'b0), .cancel_txn_i(32'd0),
    .isolation_failed_i(1'b0), .quiescent_reset_i(1'b0), .poisoned_o(poisoned),
    .term_valid_o(term_valid), .term_ready_i(term_ready), .term_o(term),
    .mem_req_valid_o(mem_valid), .mem_req_ready_i(mem_ready), .mem_req_o(mem),
    .mem_rsp_valid_i(mr_valid), .mem_rsp_ready_o(mr_ready), .mem_rsp_i(mr),
    .term_ack_valid_o(ack_valid), .term_ack_ready_i(ack_ready), .term_ack_o(ack),
    .local_req_valid_o(lreq_valid), .local_req_ready_i(lreq_ready), .local_req_o(lreq),
    .local_rsp_valid_i(lrsp_valid), .local_rsp_ready_o(lrsp_ready), .local_rsp_i(lrsp),
    .outstanding_o(outstanding),
    .sent_o(sent_c), .rsps_o(rsps_c), .acks_o(acks_c), .absorbed_o(), .stale_rsp_o(stale_c),
    .local_sent_o(lsent_c), .local_rsps_o(lrsps_c), .local_stale_o(lstale_c),
    .local_fault_o(lfault_c), .local_retracted_o(),
    .tracker_terminals_o(), .tracker_stale_cancel_o(), .tracker_refused_o(),
    .err_code_o(dut_err), .invariant_error_o(dut_inv),
    .bind_live_o(bind_live), .bind_conflict_o(bind_conflict),
    .bind_released_o(bind_released), .bind_release_refused_o(bind_refused)
  );
  // Every external request is accepted at once; `deliver` holds the
  // responses so a transaction can be parked in flight by the bench.
  assign mem_ready = 1'b1;

  // ---- the real shared L1: lsu_mslot owns the only l1_bank; mfe_l1_port is
  // the engine's second SPM requester on it ----
  function automatic int frame_base(input int c);
    return SYSTEM_RESERVED_BYTES + c * FRAME_BYTES;
  endfunction

  logic [CONTEXT_COUNT-1:0] lsu_valid, lsu_ready, lsu_rsp_valid;
  logic [CONTEXT_COUNT-1:0] lsu_rsp_ready = '1;
  request_t lsu_req [CONTEXT_COUNT];
  completion_t lsu_rsp [CONTEXT_COUNT];
  window_t lsu_windows [SLOT_COUNT];
  logic lsu_cfg_valid = 0, lsu_cfg_ready, lsu_cfg_reject;
  logic [31:0] lsu_cfg_ctx = 0;
  logic [15:0] lsu_cfg_gen = LSU_GEN;
  logic [CONTEXT_COUNT-1:0] cr_valid, cs_ready;
  logic [15:0] lsu_cancel_gen [CONTEXT_COUNT];
  cache_response_t cache_rsp_in [CONTEXT_COUNT];
  logic [31:0] lsu_outstanding [CONTEXT_COUNT];
  logic [63:0] lsu_accepted [CONTEXT_COUNT], lsu_terminal [CONTEXT_COUNT];
  logic [63:0] lsu_wait_bank [CONTEXT_COUNT], lsu_wait_mshr [CONTEXT_COUNT];
  logic [63:0] lsu_stale [CONTEXT_COUNT];
  logic [63:0] spm_acc [CONTEXT_COUNT], spm_term [CONTEXT_COUNT];
  logic [BANK_COUNT-1:0] bank_busy;
  logic lsu_inv;
  logic [$clog2(PROFILE_COUNT)-1:0] bank_profile;
  logic profile_ack, profile_reject;
  spm_request_t spm_req [CONTEXT_COUNT];
  spm_response_t spm_rsp [CONTEXT_COUNT];
  // No scalar cancel and no cache data traffic in this bench: the cache side
  // of lsu_mslot is tied off explicitly.
  always_comb begin
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      lsu_cancel_gen[c] = '0;
      cache_rsp_in[c] = '0;
    end
  end

  lsu_mslot #(.CONTEXT_COUNT(CONTEXT_COUNT)) u_lsu (
    .clk, .rst_n,
    .req_valid_i(lsu_valid), .req_ready_o(lsu_ready), .req_i(lsu_req),
    .rsp_valid_o(lsu_rsp_valid), .rsp_ready_i(lsu_rsp_ready), .rsp_o(lsu_rsp),
    .cancel_i('0), .cancel_generation_i(lsu_cancel_gen),
    .config_valid_i(lsu_cfg_valid), .config_ready_o(lsu_cfg_ready),
    .config_reject_o(lsu_cfg_reject),
    .config_context_i(lsu_cfg_ctx), .config_generation_i(lsu_cfg_gen),
    .config_windows_i(lsu_windows),
    .issue_enable_i(1'b1), .cp_i('0), .cp_o(), .cache_quiescent_i(1'b1),
    .profile_valid_i(1'b0), .profile_index_i('0), .profile_generation_i('0),
    .profile_ack_o(profile_ack), .profile_reject_o(profile_reject),
    .bank_profile_o(bank_profile),
    .cache_req_valid_o(cr_valid), .cache_req_ready_i('0), .cache_req_o(),
    .cache_rsp_valid_i('0), .cache_rsp_ready_o(cs_ready), .cache_rsp_i(cache_rsp_in),
    .outstanding_o(lsu_outstanding), .accepted_o(lsu_accepted), .terminal_o(lsu_terminal),
    .wait_bank_o(lsu_wait_bank), .wait_mshr_o(lsu_wait_mshr), .stale_o(lsu_stale),
    .spm_req_i(spm_req), .spm_rsp_o(spm_rsp),
    .vec_req_valid_i('0), .vec_req_ready_o(), .vec_req_i(),
    .vec_rsp_valid_o(), .vec_rsp_ready_i('0), .vec_rsp_o(),
    .vec_accepted_o(), .vec_terminal_o(), .vec_fault_o(), .vec_busy_o(),
    .inv_valid_i('0), .inv_ready_o(), .inv_bank_i('0), .inv_addr_i('0), .inv_len_i('0),
    .inv_ack_o(), .inv_rej_o(), .inv_rej_code_o(),
    .spm_accepted_o(spm_acc), .spm_terminal_o(spm_term),
    .bank_busy_o(bank_busy), .invariant_error_o(lsu_inv)
  );

  logic placement_valid = 0, placement_ready, placement_reject;
  logic [31:0] placement_ctx = 0;
  mfe_frame_t placement = '0;
  logic [63:0] port_acc, port_term, port_fault, port_stale;
  logic port_inv;

  mfe_l1_port #(.CONTEXT_COUNT(CONTEXT_COUNT)) u_port (
    .clk, .rst_n,
    .local_req_valid_i(lreq_valid), .local_req_ready_o(lreq_ready),
    .local_req_i(lreq),
    .local_rsp_valid_o(lrsp_valid), .local_rsp_ready_i(lrsp_ready),
    .local_rsp_o(lrsp),
    .placement_valid_i(placement_valid), .placement_ready_o(placement_ready),
    .placement_reject_o(placement_reject),
    .placement_context_i(placement_ctx), .placement_i(placement),
    .spm_req_o(spm_req), .spm_rsp_i(spm_rsp),
    .accepted_o(port_acc), .terminal_o(port_term), .fault_o(port_fault),
    .stale_o(port_stale), .invariant_error_o(port_inv)
  );

  // ---- checks: a failed expectation or a bounded wait is an assertion ----
  int checks = 0, cycles = 0;
  task automatic require(input logic ok, input string why);
    checks++;
    if (ok !== 1'b1) $fatal(1, "C041_ASSERT tb_mfe_binding_lifetime %s cycle=%0d", why, cycles);
  endtask

  // ---- terminals: exactly one per descriptor, captured with its class ----
  mfe_terminal_t got [256];
  logic got_term [256];
  always @(posedge clk) begin
    if (!rst_n) begin
      for (int t = 0; t < 256; t++) got_term[t] <= 1'b0;
    end else begin
      cycles++;
      if (term_valid && term_ready) begin
        if (term.txn_id >= 32'd256)
          $fatal(1, "C041_ASSERT tb_mfe_binding_lifetime terminal id %0d", term.txn_id);
        if (got_term[term.txn_id[7:0]])
          $fatal(1, "C041_ASSERT tb_mfe_binding_lifetime duplicate terminal %0d", term.txn_id);
        got_term[term.txn_id[7:0]] <= 1'b1;
        got[term.txn_id[7:0]] <= term;
      end
    end
  end

  // ---- external leg: every byte, response and terminal closure comes from
  // the host Python MemoryService (transport delay affects timing only) ----
  string endpoint;
  int request_file, response_file;
  int scan_status;
  logic [31:0] service_status, service_vis;
  logic [LINE_BYTES*8-1:0] service_data;
  mfe_mem_rsp_t queued [8];
  int qhead = 0, qtail = 0, qcount = 0, sent = 0, acked = 0;
  logic deliver = 1;
  // The one outbound write, as the engine presented it to the wire.
  logic [LINE_BYTES*8-1:0] write_payload;
  int writes = 0;

  // The provenance of a live owner entry (an owner that ever held one).
  function automatic logic owner_known(input logic [31:0] ctx, input logic [31:0] cgen,
                                       input logic [31:0] arena);
    return (ctx == 32'd0 && cgen == 32'd1 && arena == 32'd1) ||
           (ctx == 32'd1 && cgen == 32'd1 && arena == 32'd2) ||
           (ctx == 32'd0 && cgen == 32'd2 && arena == 32'd3) ||
           (ctx == 32'd0 && cgen == 32'd3 && arena == 32'd5);
  endfunction

  always @(posedge clk) begin
    if (!rst_n) begin
      qhead = 0; qtail = 0; qcount = 0; sent = 0; acked = 0; writes = 0; mr_valid <= 0;
    end else begin
      if (mem_valid && mem_ready) begin
        require(mem.slice_id == 32'd0 && mem.slice_count == 32'd1 && mem.length == 32'd64,
                "single 64-byte segment on the wire");
        require(mem.scope_epoch == SCOPE && owner_known(mem.ctx_slot, mem.ctx_generation,
                                                         mem.arena_generation),
                "external request carries a live owner's provenance");
        if (mem.write) begin
          $fdisplay(request_file, "W %h %h %h %h %h %h %h %h %h %h %h %h",
            mem.txn_id, mem.slice_id, mem.slice_count, mem.binding_id,
            mem.binding_generation, mem.binding_offset, mem.length,
            mem.ctx_slot, mem.ctx_generation, mem.arena_generation, mem.scope_epoch,
            mem.payload);
          $fflush(request_file);
          scan_status = $fscanf(response_file, "%h %h", service_status, service_vis);
          require(scan_status == 2 && service_status == 32'd0, "real MemoryService write accepted");
          require(service_vis == 32'd2, "write visibility is HBM-persisted");
          write_payload = mem.payload;
          writes++;
          service_data = '0;
        end else begin
          $fdisplay(request_file, "R %h %h %h %h %h %h %h %h %h %h %h",
            mem.txn_id, mem.slice_id, mem.slice_count, mem.binding_id,
            mem.binding_generation, mem.binding_offset, mem.length,
            mem.ctx_slot, mem.ctx_generation, mem.arena_generation, mem.scope_epoch);
          $fflush(request_file);
          scan_status = $fscanf(response_file, "%h %h", service_status, service_data);
          require(scan_status == 2 && service_status == 32'd0, "real MemoryService read accepted");
        end
        queued[qtail] = '{txn_id: mem.txn_id, slice_id: 32'd0,
                          binding_generation: mem.binding_generation, status: service_status,
                          data: service_data};
        qtail = (qtail + 1) % 8; qcount++;
        sent++;
      end
      if (mr_valid && mr_ready) mr_valid <= 0;
      else if (!mr_valid && deliver && qcount > 0) begin
        mr <= queued[qhead]; mr_valid <= 1;
        qhead = (qhead + 1) % 8; qcount--;
      end
      if (ack_valid && ack_ready) begin
        $fdisplay(request_file, "T %h %h %h %h", ack.txn_id, ack.slice_id,
                  ack.slice_count, {30'd0, ack.final_state});
        $fflush(request_file);
        scan_status = $fscanf(response_file, "%h", service_status);
        require(scan_status == 1 && service_status == 32'd0, "real MemoryService terminal closed");
        acked++;
      end
    end
  end

  // ---- scalar LSU driver: one access per Context at a time ----
  logic lsu_done [CONTEXT_COUNT];
  completion_t lsu_got [CONTEXT_COUNT];
  int lsu_seq = 0;
  always @(posedge clk) begin
    if (!rst_n) begin
      for (int c = 0; c < CONTEXT_COUNT; c++) lsu_done[c] <= 1'b0;
    end else begin
      for (int c = 0; c < CONTEXT_COUNT; c++) begin
        if (lsu_valid[c] && lsu_ready[c]) lsu_done[c] <= 1'b0;
        if (lsu_rsp_valid[c] && lsu_rsp_ready[c]) begin
          lsu_done[c] <= 1'b1;
          lsu_got[c] <= lsu_rsp[c];
        end
      end
    end
  end

  // Bench-chosen byte patterns. The external side never sees a fabricated
  // expectation: the service returns whatever it really holds.
  function automatic logic [31:0] seed32(input int off);
    logic [31:0] w;
    for (int b = 0; b < 4; b++)
      w[b*8 +: 8] = 8'((off + b) * 17 + ((off + b) / 64) * 13 + 3);
    return w;
  endfunction
  function automatic logic [31:0] pat(input int k);
    return 32'hC041_0000 + 32'(k);
  endfunction

  // ---- shared-L1 setup ----
  task automatic lsu_configure(input int c);
    @(negedge clk);
    for (int s = 0; s < SLOT_COUNT; s++) lsu_windows[s] = '0;
    // Same per-bank SPM base and stripe as the Context's Frame placement:
    // scalar address WIN_BASE + off IS that Context's Frame byte off.
    lsu_windows[0] = '{valid: 1'b1, readable: 1'b1, writable: 1'b1, cached: 1'b0,
      base: WIN_BASE, size: 32'd4096, spm_base: 32'(frame_base(c)), stripe_bytes: 32'(STRIPE),
      binding_id: '0, binding_generation: '0, binding_offset: '0, arena_generation: '0,
      scope_epoch: '0};
    lsu_cfg_ctx = 32'(c); lsu_cfg_gen = LSU_GEN; lsu_cfg_valid = 1;
    #1;
    require(lsu_cfg_ready, "scalar window install accepted");
    @(posedge clk);
    @(negedge clk); lsu_cfg_valid = 1'b0;
    require(!lsu_cfg_reject, "scalar window installed");
  endtask

  // The installed placement of one Context slot (the launch's LS_PLACE).
  task automatic place(input int ctx, input logic [63:0] cgen, input logic [63:0] arena);
    @(negedge clk);
    placement = '0;
    placement.valid = 1'b1;
    placement.ctx_generation = cgen;
    placement.arena_generation = arena;
    placement.reserved_bytes = 32'(FRAME_BYTES);
    placement.stripe_bytes = 32'(STRIPE);
    for (int b = 0; b < BANK_COUNT; b++) placement.spm_base[b] = 32'(frame_base(ctx));
    placement_ctx = 32'(ctx);
    placement_valid = 1;
    #1;
    for (int i = 0; i < 2000 && !placement_ready; i++) begin @(negedge clk); #1; end
    require(placement_ready, "frame placement accepted while the local port is idle");
    @(posedge clk);
    @(negedge clk); placement_valid = 1'b0;
    #1;
    require(!placement_reject, "frame placement installed");
  endtask

  // ---- binding table ----
  task automatic present(input int bid, input int gen, input int size, input logic r, input logic w,
                         input int ctx, input logic [31:0] cgen, input logic [31:0] arena);
    @(negedge clk);
    bindin = '{id: 32'(bid), generation: 32'(gen), size: 32'(size),
               ctx_slot: 32'(ctx), ctx_generation: cgen, arena_generation: arena,
               readable: r, writable: w};
    bind_valid = 1;
  endtask

  // One owner-keyed install, presented until accepted. A stall is an
  // assertion after a bounded wait, never the watchdog.
  task automatic install(input int bid, input int size, input logic r, input logic w,
                         input int ctx, input logic [31:0] cgen, input logic [31:0] arena,
                         input string why);
    present(bid, 1, size, r, w, ctx, cgen, arena);
    #1;
    for (int i = 0; i < 200 && !bind_ready; i++) begin @(negedge clk); #1; end
    require(bind_ready, {why, ": accepted"});
    require(!bind_conflict, {why, ": no conflict"});
    @(posedge clk);
    @(negedge clk); bind_valid = 0;
    #1;
  endtask

  // One install that must be refused for as long as it is presented.
  task automatic refuse(input int bid, input int size, input logic r, input logic w,
                        input int ctx, input logic [31:0] cgen, input logic [31:0] arena,
                        input string why);
    present(bid, 1, size, r, w, ctx, cgen, arena);
    for (int i = 0; i < 8; i++) begin
      #1;
      require(!bind_ready && bind_conflict, {why, ": refused while presented"});
      @(negedge clk);
    end
    bind_valid = 0;
    #1;
    require(!bind_conflict, {why, ": the conflict flag follows the presentation"});
  endtask

  // The matched local retire of one owner: the endpoint's one-cycle pulse.
  task automatic retire(input int ctx, input logic [31:0] cgen, input logic [31:0] arena);
    @(negedge clk);
    rel_owner = '{ctx_slot: 32'(ctx), ctx_generation: cgen, arena_generation: arena};
    rel_valid = 1;
    @(posedge clk);
    @(negedge clk); rel_valid = 0;
    #1;
  endtask

  // ---- descriptors ----
  task automatic issue(input int t, input logic dir_in, input int bid, input int boff,
                       input int loff, input int ctx, input logic [31:0] cgen,
                       input logic [31:0] arena);
    @(negedge clk);
    desc = '{txn_id: 32'(t), src_kind: dir_in ? KIND_EXT : KIND_LOCAL,
             dst_kind: dir_in ? KIND_LOCAL : KIND_EXT,
             binding_id: 32'(bid), binding_generation: 32'd1, binding_offset: 32'(boff),
             local_offset: 32'(loff), bytes: 32'd64,
             ctx_slot: 32'(ctx), ctx_generation: cgen, arena_generation: arena, scope_epoch: SCOPE};
    desc_valid = 1;
    #1;
    for (int i = 0; i < 2000 && !desc_ready; i++) begin @(negedge clk); #1; end
    require(desc_ready, "descriptor accepted");
    @(posedge clk);
    @(negedge clk); desc_valid = 0;
  endtask

  // The transaction's exact terminal, then full closure of its obligations.
  task automatic await_tx(input int t, input logic [1:0] fin, input logic [3:0] err,
                          input string why);
    #1;
    for (int i = 0; i < 20000 && !got_term[t]; i++) begin @(negedge clk); #1; end
    require(got_term[t], {why, ": terminal"});
    require(got[t].final_state == fin && got[t].error == err, {why, ": terminal class"});
    for (int i = 0; i < 20000 && !(outstanding == 0 && sent == acked && qcount == 0 && !mr_valid
                                   && lsent_c == lrsps_c); i++) begin @(negedge clk); #1; end
    require(outstanding == 0 && sent == acked && qcount == 0 && !mr_valid && lsent_c == lrsps_c,
            {why, ": obligations closed"});
  endtask

  // One 64-byte transaction of owner (ctx, cgen, arena) and its terminal.
  task automatic move(input int t, input logic dir_in, input int bid, input int boff,
                      input int loff, input int ctx, input logic [31:0] cgen,
                      input logic [31:0] arena, input logic [1:0] fin, input logic [3:0] err,
                      input logic zero_requests, input string why);
    int s0;
    logic [63:0] l0;
    s0 = sent; l0 = lsent_c;
    issue(t, dir_in, bid, boff, loff, ctx, cgen, arena);
    await_tx(t, fin, err, why);
    if (zero_requests)
      require(sent == s0 && lsent_c == l0, {why, ": zero external and zero local requests"});
  endtask

  // ---- scalar LSU ----
  // One 4-byte scalar access of Context c at Frame byte `off` (drive at
  // negedge, settle before the first poll, drop at the next negedge).
  task automatic lsu_access(input int c, input logic wr, input int off, input logic [31:0] data,
                            output logic [31:0] word);
    @(negedge clk);
    lsu_req[c] = '{owner: '{ctx_slot: 32'(c), ctx_generation: LSU_GEN,
                            owner_op_seq: 32'(lsu_seq), subop_id: 8'd0},
                  pc: 32'd0, address: WIN_BASE + 32'(off), data: data, rd: 5'd0,
                  byte_count: 3'd4, write: wr, unsigned_load: 1'b0, float_reg: 1'b0, fence: 1'b0};
    lsu_valid[c] = 1;
    #1;
    for (int i = 0; i < 2000 && !lsu_ready[c]; i++) begin @(negedge clk); #1; end
    require(lsu_ready[c], "scalar access accepted");
    @(posedge clk);
    @(negedge clk); lsu_valid[c] = 0; lsu_seq++;
    #1;
    for (int i = 0; i < 4000 && !lsu_done[c]; i++) begin @(negedge clk); #1; end
    require(lsu_done[c] && lsu_got[c].final_state == L_COMPLETED && lsu_got[c].error == L_ERR_NONE,
            "scalar access completed");
    word = lsu_got[c].data;
  endtask

  task automatic lsu_expect(input int c, input int off, input logic [31:0] expected,
                            input string why);
    logic [31:0] w;
    lsu_access(c, 1'b0, off, 32'd0, w);
    require(w == expected, why);
  endtask

  initial begin : run
    logic [31:0] unused;
    int s0, k;
    require($value$plusargs("SERVICE=%s", endpoint), "service endpoint provided");
    request_file = $fopen({endpoint, ".req"}, "w");
    response_file = $fopen({endpoint, ".rsp"}, "r");
    require(request_file != 0 && response_file != 0, "open real service FIFOs");
    for (int c = 0; c < CONTEXT_COUNT; c++) lsu_valid[c] = 1'b0;
    repeat (4) @(negedge clk); rst_n = 1;

    // The real shared L1: one scalar window per Context aliasing that
    // Context's Frame placement, then the placements of the two first Tasks.
    for (int c = 0; c < CONTEXT_COUNT; c++) lsu_configure(c);
    place(0, 64'd1, 64'd1);
    if (PEER != 0) place(1, 64'd1, 64'd2);
    require(bind_live == 4'b0000 && bind_released == 64'd0 && bind_refused == 64'd0 &&
            !bind_conflict, "reset leaves an empty binding table");

    // ---- 1. the first Task installs its read-only source entry ----
    install(SRC, 4096, 1'b1, 1'b0, 0, 32'd1, 32'd1, "A1 source install");
    require(bind_live == 4'b0001, "the first entry took the lowest place");
    // duplicate: an exact re-presentation is idempotent
    install(SRC, 4096, 1'b1, 1'b0, 0, 32'd1, 32'd1, "A1 source exact re-presentation");
    require(bind_live == 4'b0001 && !bind_conflict, "an exact re-presentation changed nothing");
    if (PEER != 0)
      install(DST, 4096, 1'b1, 1'b1, 1, 32'd1, 32'd2, "B1 destination install");

    // ---- 2. isolation: an entry authorizes only its own owner ----
    move(1, 1'b1, DST, 0, 0, 0, 32'd1, 32'd1, MFE_FAULTED, ERR_BINDING, 1'b1,
         "A1 cannot use a binding it holds no entry for");
    if (PEER != 0)
      move(2, 1'b1, SRC, 128, 0, 1, 32'd1, 32'd2, MFE_FAULTED, ERR_BINDING, 1'b1,
           "B1 cannot use A1's source entry");
    // Both Contexts complete their entries: the shared read-only view exists
    // once per owner, and the table is exactly full at C2.
    install(DST, 4096, 1'b1, 1'b1, 0, 32'd1, 32'd1, "A1 destination install");
    if (PEER != 0)
      install(SRC, 4096, 1'b1, 1'b0, 1, 32'd1, 32'd2, "B1 source install: the shared view under its own owner");
    require(bind_live == FULL, "two Contexts x two bindings fill the four-entry table exactly");
    if (PEER != 0) begin
      // capacity: a fifth entry has no place; it is a plain stall, no conflict
      present(17, 2, 4096, 1'b1, 1'b0, 0, 32'd1, 32'd1);
      for (int i = 0; i < 4; i++) begin
        #1;
        require(!bind_ready && !bind_conflict, "a fifth entry does not fit: full, not a conflict");
        @(negedge clk);
      end
      bind_valid = 0;
      #1;
    end

    // ---- 3. refused replays: fail closed, the table is unchanged ----
    refuse(SRC, 4096, 1'b1, 1'b1, 0, 32'd1, 32'd1, "a permission-widening replay");
    refuse(DST, 4096, 1'b1, 1'b0, 0, 32'd1, 32'd1, "a permission-narrowing replay");
    refuse(DST, 4095, 1'b1, 1'b1, 0, 32'd1, 32'd1, "a replay with another size");
    refuse(SRC, 4096, 1'b1, 1'b0, 0, 32'd9, 32'd1, "a replay of another Context generation of slot 0");
    require(bind_live == FULL, "refused replays changed no entry");

    // ---- 4. the old failure, made observable ----
    // While the previous generation's entry is live, the relaunch's install is
    // refused: before the per-Task release existed this was the permanent
    // LS_BIND stall of a same-slot relaunch.
    refuse(SRC, 4096, 1'b1, 1'b0, 0, 32'd2, 32'd3, "a relaunch install before the previous Task retired");

    // ---- 5. the entry's permission is the owner's ----
    move(3, 1'b0, SRC, 0, 0, 0, 32'd1, 32'd1, MFE_FAULTED, ERR_PERMISSION, 1'b1,
         "a read-only view refuses the owner's write");

    // ---- 6. real bytes through the shared view, each Context into its own Frame ----
    move(10, 1'b1, SRC, 0, 0, 0, 32'd1, 32'd1, MFE_COMPLETED, ERR_NONE, 1'b0,
         "A1 reads the shared view");
    lsu_expect(0, 0, seed32(0), "A1's Frame holds the view bytes at 0");
    lsu_expect(0, 60, seed32(60), "A1's Frame holds the view bytes at 60");
    if (PEER != 0) begin
      move(11, 1'b1, SRC, 128, 0, 1, 32'd1, 32'd2, MFE_COMPLETED, ERR_NONE, 1'b0,
           "B1 reads the shared view");
      lsu_expect(1, 0, seed32(128), "B1's Frame holds the view bytes at 128");
      lsu_expect(0, 0, seed32(0), "B1's move touched nothing of A1's Frame");
    end
    // Scalar stores are the bytes of the owner's outbound write.
    for (k = 0; k < 16; k++) lsu_access(0, 1'b1, 64 + 4 * k, pat(k), unused);
    move(12, 1'b0, DST, 256, 64, 0, 32'd1, 32'd1, MFE_COMPLETED, ERR_NONE, 1'b0,
         "A1 writes its destination");
    require(writes == 1, "exactly one external write so far");
    for (k = 0; k < 16; k++)
      require(write_payload[32*k +: 32] == pat(k), "the external write carried the scalar stores");

    // ---- 7. a retire never bypasses the drain ----
    deliver = 0; s0 = sent;
    issue(13, 1'b1, SRC, 192, 128, 0, 32'd1, 32'd1);
    #1;
    for (int i = 0; i < 2000 && sent == s0; i++) begin @(negedge clk); #1; end
    require(sent == s0 + 1 && outstanding != 0, "A1's read is in flight with its response withheld");
    retire(0, 32'd1, 32'd1);
    require(bind_live == FULL && bind_released == 64'd0 && bind_refused == 64'd1,
            "a retire while the owner's transaction is in flight is refused and changes nothing");
    deliver = 1;
    await_tx(13, MFE_COMPLETED, ERR_NONE, "the in-flight transaction completed on its kept entry");
    lsu_expect(0, 128, seed32(192), "the refused release let the real bytes land");

    // ---- 8. a stale or unmatched retire changes nothing ----
    s0 = int'(bind_released);
    retire(0, 32'd1, 32'd99);  // another Arena generation
    retire(0, 32'd5, 32'd1);   // a Context generation that never owned an entry
    retire(7, 32'd1, 32'd1);   // no such Context slot
    if (PEER != 0) retire(1, 32'd1, 32'd1);  // slot 1 with A1's Arena
    require(bind_live == FULL && bind_released == 64'(s0) && bind_refused == 64'd1,
            "stale and unmatched retires released nothing");
    move(14, 1'b1, DST, 256, 192, 0, 32'd1, 32'd1, MFE_COMPLETED, ERR_NONE, 1'b0,
         "A1 reads back its written bytes on the intact entries");
    lsu_expect(0, 192, pat(0), "the read-back equals the stored bytes");
    lsu_expect(0, 252, pat(15), "the read-back equals the stored bytes at the end");

    // ---- 9. reuse without reset: the matched retire, then the relaunch ----
    retire(0, 32'd1, 32'd1);
    require(bind_live == OTHERS && bind_released == 64'(s0 + 2) && bind_refused == 64'd1,
            "the retire released exactly A1's two entries");
    move(15, 1'b1, SRC, 320, 0, 0, 32'd1, 32'd1, MFE_FAULTED, ERR_BINDING, 1'b1,
         "a retired owner's descriptor owns no entry anymore");
    place(0, 64'd2, 64'd3);
    install(SRC, 4096, 1'b1, 1'b0, 0, 32'd2, 32'd3, "the relaunch installs its source after the retire");
    install(DST, 4096, 1'b1, 1'b1, 0, 32'd2, 32'd3, "the relaunch installs its destination after the retire");
    require(bind_live == FULL, "the relaunch reused the two released places without any reset");
    move(16, 1'b1, SRC, 320, 0, 0, 32'd2, 32'd3, MFE_COMPLETED, ERR_NONE, 1'b0,
         "the relaunched Task reads the shared view");
    lsu_expect(0, 0, seed32(320), "the relaunched Task's Frame holds its own bytes");
    move(17, 1'b1, SRC, 384, 0, 0, 32'd1, 32'd1, MFE_FAULTED, ERR_BINDING, 1'b1,
         "the previous generation owns no entry anymore");

    // ---- 10. a stale generation against the actual byte path ----
    // The entry authorizes generation 2; the placement of slot 0 has moved
    // on. The wire leg completes, the local leg is refused by the placement.
    place(0, 64'd7, 64'd9);
    s0 = sent;
    move(18, 1'b1, SRC, 448, 64, 0, 32'd2, 32'd3, MFE_FAULTED, ERR_BINDING, 1'b0,
         "the placement refuses what the entry authorized");
    require(sent == s0 + 1 && lfault_c == 64'd1, "exactly one wire read, one local placement fault");
    lsu_expect(0, 64, pat(0), "the refused local write changed no byte");
    lsu_expect(0, 124, pat(15), "the refused local write changed no byte at the end");
    place(0, 64'd2, 64'd3);

    // ---- 11. a second relaunch cycle: the table is reusable again and again ----
    retire(0, 32'd2, 32'd3);
    require(bind_live == OTHERS, "the second Task's entries released with it");
    place(0, 64'd3, 64'd5);
    install(SRC, 4096, 1'b1, 1'b0, 0, 32'd3, 32'd5, "the third generation installs its source");
    move(19, 1'b1, SRC, 512, 0, 0, 32'd3, 32'd5, MFE_COMPLETED, ERR_NONE, 1'b0,
         "the third generation reads the shared view");
    lsu_expect(0, 0, seed32(512), "the third generation's Frame holds its own bytes");
    retire(0, 32'd3, 32'd5);
    if (PEER != 0) retire(1, 32'd1, 32'd2);
    require(bind_live == 4'b0000 && bind_released == 64'(RELEASED_TOTAL) &&
            bind_refused == 64'd1 && !bind_conflict,
            "every owner retired exactly once, one bypass attempt refused");

    // ---- closure ----
    require(stale_c == 64'd0 && rsps_c == sent_c && acks_c == sent_c &&
            64'(sent) == sent_c && 64'(acked) == acks_c && writes == 1,
            "one response and one ACK per request, one external write");
    require(lsent_c == lrsps_c && lstale_c == 64'd0 && lfault_c == 64'd1 && port_stale == 64'd1,
            "every local leg closed, exactly one placement fault");
    require(port_acc == port_term && port_fault == 64'd1, "the adapter closed every request");
    for (int c = 0; c < CONTEXT_COUNT; c++)
      require(lsu_outstanding[c] == 32'd0 && lsu_accepted[c] == lsu_terminal[c] &&
              lsu_stale[c] == 64'd0 && spm_acc[c] == spm_term[c], "scalar LSU ledger closed");
    require(bank_busy == '0 && bank_profile == 0 && !dut_inv && !lsu_inv && !port_inv &&
            !poisoned, "no holder, no invariant error, no poison");
    $fdisplay(request_file, "D"); $fflush(request_file);
    scan_status = $fscanf(response_file, "%h", service_status);
    require(scan_status == 1 && service_status == 32'd0, "MemoryService zero leaks");
    $display("C041_BIND_TABLE live=%b released=%0d refused=%0d", bind_live, bind_released, bind_refused);
    $display("C041_BIND_PASS tb_mfe_binding_lifetime contexts=%0d checks=%0d external=%0d",
             CONTEXT_COUNT, checks, sent);
    $fclose(request_file); $fclose(response_file); $finish;
  end

  initial begin
    #50_000_000;
    $fatal(1, "C041_BIND_ASSERT tb_mfe_binding_lifetime watchdog");
  end
endmodule
