// tb_vme_launch_mover.sv — C048 narrow bench for the native launch-agent
// MFE data movement.
//
// DUT: rtl/top/vme_launch_mover.sv. Dependency: the REAL rtl/memory/mfe_top.sv
// with its real transfer_cancel_tracker. The bench models only the two
// boundaries the MFE talks to: the external C023-style memory service and the
// Frame-local leg. It is the "launch_ctl" binder and the "Core" that publishes
// final_store_visible, so the mover's acceptance is checked against real MFE
// descriptor/bind/terminal handshakes, never a fixed-delay imitation.
//
// What is proven:
//   * three accepted TASK_BIND_DESC (two in, one out) are moved by real MFE
//     transactions; after BOTH input terminals settle COMPLETED the mover
//     offers INPUT_RELEASED, and inputs_ready_o (Core entry) rises only after
//     that handshake; the Frame bytes are the actual A/B bytes;
//   * final_store_visible gates the output descriptor: no output submit,
//     no output terminal before it; the output bytes in external memory are
//     the actual Frame bytes written by the tb Core;
//   * INPUT_RELEASED and OUTPUT_READY use separate ordered handshakes on the
//     phase channel; OUTPUT_READY rises only on the real output COMPLETED
//     terminal and only after INPUT_RELEASED was accepted;
//   * a delayed external response / withheld terminal ACK does not open the
//     Core, submit the output or publish the phase early;
//   * cancellation marks the outstanding MFE txns, waits for their real
//     terminals, and never opens the Core or publishes a phase;
//   * an uninitialized output Frame is a real MFE FAULTED terminal and the
//     mover reports fault_o (no phase);
//   * a three-record table that is not 2-in/1-out is refused whole with zero
//     descriptors; a two-record scalar table is ignored;
//   * C2 compiles and runs both Contexts (sequential and concurrent), with
//     per-Context txn ledgers and no cross-context terminal consumption.
//
// No lpeek, no shadow RAM and no expected-derived observation: Frame/external
// bytes are read back from the same boundary models the MFE wrote/read.
`timescale 1ns/1ps

module tb_vme_launch_mover #(
  parameter int unsigned CONTEXT_COUNT = c029_params_pkg::C2_CONTEXTS
);
  import c029_params_pkg::*;
  import c032_mfe_pkg::*;
  import c033_event_pkg::*;
  import c040_endpoint_pkg::*;

  localparam int unsigned LB = c029_params_pkg::LINE_BYTES;
  localparam int unsigned DESC_W = $bits(launch_desc_t);
  localparam int unsigned EP_DESC_SLOTS = c029_params_pkg::SLOT_COUNT;
  localparam int unsigned FRAME_PER_CTX = 4096;
  localparam int unsigned FRAME_BYTES = CONTEXT_COUNT * FRAME_PER_CTX;
  localparam int unsigned EXT_BYTES = 16384;
  localparam int unsigned QDEPTH = 8;
  localparam int unsigned MFE_BINDINGS = 8;
  localparam int unsigned MFE_INFLIGHT = 4;
  localparam int unsigned WATCHDOG = 400000;
  localparam logic [3:0] ERR_UNINIT = 4'd13;  // c032_mfe_pkg ERR_UNINITIALIZED

  logic clk = 0;
  always #5 clk = ~clk;
  logic rst_n = 0;
  int unsigned cycles = 0;
  int unsigned checks = 0;

  // ------------------------------------------------------------------
  // DUT + real MFE
  // ------------------------------------------------------------------
   logic [CONTEXT_COUNT-1:0] launch_closed, ctx_accepted, ctx_cancelled,
     setup_ready, place_valid, final_store_visible, phase_ready;
  logic [CONTEXT_COUNT-1:0] ctx_native_vme;
  logic [CONTEXT_COUNT*64-1:0] launch_count, place_ctx_generation,
    place_arena_generation, place_reserved_bytes;
  logic [CONTEXT_COUNT*EP_DESC_SLOTS*DESC_W-1:0] launch_desc_flat;
  owner_t [CONTEXT_COUNT-1:0] ctx_owner;

  // Mover side of a one-entry skid buffer; the MFE side is the real handshake.
  logic mover_desc_valid, mover_desc_ready;
  mfe_desc_t mover_desc;
  logic mfe_desc_valid, mfe_desc_ready;
  mfe_desc_t mfe_desc;
  logic mfe_term_valid, mfe_term_fire, mfe_term_ready;
  mfe_terminal_t mfe_term;
  logic mfe_cancel_valid;
  logic [31:0] mfe_cancel_txn;

  logic [CONTEXT_COUNT-1:0] inputs_ready, output_ready;
  logic [CONTEXT_COUNT*2-1:0] input_done;
  logic [CONTEXT_COUNT-1:0] phase_valid;
  owner_t [CONTEXT_COUNT-1:0] phase_owner;
  logic [CONTEXT_COUNT-1:0] phase_direction;
  logic [CONTEXT_COUNT-1:0] busy, work_pending, fault, cancelled;
  logic [CONTEXT_COUNT*3-1:0] outstanding;
  logic [CONTEXT_COUNT*4-1:0] state_o;

  vme_launch_mover #(
    .CONTEXT_COUNT(CONTEXT_COUNT),
    .DESC_COUNT(3),
    .EP_DESC_SLOTS(EP_DESC_SLOTS)
  ) dut (
    .clk, .rst_n,
    .launch_closed_i(launch_closed),
    .launch_count_i(launch_count),
    .launch_desc_flat_i(launch_desc_flat),
    .ctx_accepted_i(ctx_accepted),
    .ctx_cancelled_i(ctx_cancelled),
    .setup_ready_i(setup_ready),
    .place_valid_i(place_valid),
    .place_ctx_generation_i(place_ctx_generation),
    .place_arena_generation_i(place_arena_generation),
    .place_reserved_bytes_i(place_reserved_bytes),
     .ctx_owner_i(ctx_owner),
    .ctx_native_vme_i(ctx_native_vme),
    .mfe_desc_valid_o(mover_desc_valid),
    .mfe_desc_ready_i(mover_desc_ready),
    .mfe_desc_o(mover_desc),
    .mfe_term_valid_i(mfe_term_valid),
    .mfe_term_fire_i(mfe_term_fire),
    .mfe_term_ready_o(mfe_term_ready),
    .mfe_term_i(mfe_term),
    .mfe_cancel_valid_o(mfe_cancel_valid),
    .mfe_cancel_txn_o(mfe_cancel_txn),
    .final_store_visible_i(final_store_visible),
    .inputs_ready_o(inputs_ready),
    .input_done_o(input_done),
    .output_ready_o(output_ready),
    .phase_valid_o(phase_valid),
    .phase_ready_i(phase_ready),
    .phase_owner_o(phase_owner),
    .phase_direction_o(phase_direction),
    .busy_o(busy),
    .work_pending_o(work_pending),
    .outstanding_o(outstanding),
    .fault_o(fault),
    .cancelled_o(cancelled),
    .state_o(state_o)
  );

  // MFE side
  logic         bind_valid, bind_ready;
  mfe_binding_t bind_i;
  logic         rel_valid;
  mfe_binding_owner_t rel_owner;
  logic [MFE_BINDINGS-1:0] bind_live;
  logic         bind_conflict;
  logic [63:0]  bind_released, bind_refused;

  logic         mem_req_valid, mem_req_ready;
  mfe_mem_req_t mem_req;
  logic         mem_rsp_valid, mem_rsp_ready;
  mfe_mem_rsp_t mem_rsp;
  logic         tack_valid, tack_ready;
  mfe_term_ack_t tack;

  logic         local_req_valid, local_req_ready;
  mfe_local_req_t local_req;
  logic         local_rsp_valid, local_rsp_ready;
  mfe_local_rsp_t local_rsp;

  logic         lc_term_ready = 1'b1;  // launch_ctl's C033 completion consumer
  logic [2:0]   mfe_outstanding;
  logic         lc_term_ready_q;

  mfe_top #(
    .INFLIGHT(MFE_INFLIGHT),
    .LOCAL_BYTES(FRAME_PER_CTX),
    .BINDINGS(MFE_BINDINGS)
  ) u_mfe (
    .clk, .rst_n,
    .desc_valid_i(mfe_desc_valid), .desc_ready_o(mfe_desc_ready),
    .desc_i(mfe_desc),
    .bind_valid_i(bind_valid), .bind_ready_o(bind_ready), .bind_i(bind_i),
    .rel_valid_i(rel_valid), .rel_i(rel_owner),
    .cancel_valid_i(mfe_cancel_valid), .cancel_txn_i(mfe_cancel_txn),
    .isolation_failed_i(1'b0), .quiescent_reset_i(1'b0), .poisoned_o(),
    .term_valid_o(mfe_term_valid), .term_ready_i(mfe_term_valid && mfe_term_ready && lc_term_ready_q),
    .term_o(mfe_term),
    .mem_req_valid_o(mem_req_valid), .mem_req_ready_i(mem_req_ready),
    .mem_req_o(mem_req),
    .mem_rsp_valid_i(mem_rsp_valid), .mem_rsp_ready_o(mem_rsp_ready),
    .mem_rsp_i(mem_rsp),
    .term_ack_valid_o(tack_valid), .term_ack_ready_i(tack_ready),
    .term_ack_o(tack),
    .local_req_valid_o(local_req_valid), .local_req_ready_i(local_req_ready),
    .local_req_o(local_req),
    .local_rsp_valid_i(local_rsp_valid), .local_rsp_ready_o(local_rsp_ready),
    .local_rsp_i(local_rsp),
    .outstanding_o(mfe_outstanding),
    .sent_o(), .rsps_o(), .acks_o(), .absorbed_o(), .stale_rsp_o(),
    .local_sent_o(), .local_rsps_o(), .local_stale_o(), .local_fault_o(),
    .local_retracted_o(), .tracker_terminals_o(), .tracker_stale_cancel_o(),
    .tracker_refused_o(), .err_code_o(), .invariant_error_o(),
    .bind_live_o(bind_live), .bind_conflict_o(bind_conflict),
    .bind_released_o(bind_released), .bind_release_refused_o(bind_refused)
  );

  assign mfe_term_fire = mfe_term_valid && mfe_term_ready && lc_term_ready_q;

  // launch_ctl model: its ready is registered one cycle after reset, so the
  // bench also exercises the AND with the mover's always-1 ready.
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) lc_term_ready_q <= 1'b0;
    else lc_term_ready_q <= lc_term_ready;
  end

  always_ff @(posedge clk) begin
    cycles <= cycles + 1;
    if (cycles > WATCHDOG) $fatal(1, "C048M_ASSERT tb watchdog");
  end

  task automatic check(input logic cond, input string msg);
    if (!cond) $fatal(1, "C048M_ASSERT %s cycle=%0d", msg, cycles);
    checks = checks + 1;
  endtask

  task automatic wait_cycles(input int unsigned n);
    repeat (n) @(posedge clk);
  endtask

  // ------------------------------------------------------------------
  // descriptor stall: gate BOTH sides of the handshake. The MFE never sees
  // a valid it would accept while stalled, and the mover sees a real
  // m_ready=0 so it must hold its descriptor payload.
  // ------------------------------------------------------------------
  always_comb begin
    mfe_desc_valid    = mover_desc_valid && !stall_desc;
    mfe_desc          = mover_desc;
    mover_desc_ready  = mfe_desc_ready && !stall_desc;
  end

  // ------------------------------------------------------------------
  // external L2 model (real request/response bytes; delayed by a FIFO)
  // ------------------------------------------------------------------
  logic [7:0] ext_mem [EXT_BYTES];
  logic       ext_valid [EXT_BYTES];
  mfe_mem_rsp_t rsp_q [QDEPTH];
  int q_head = 0, q_tail = 0, q_count = 0;
  logic stall_ext_req = 0, stall_ext_rsp = 0, stall_tack = 0, stall_local_req = 0,
        stall_local_rsp = 0, stall_desc = 0;
  mfe_desc_t desc_stall_q;
  logic      desc_stall_valid;


  function automatic int ext_addr(input logic [31:0] bid, input logic [31:0] off);
    ext_addr = (int'(bid) * 1024 + int'(off)) % EXT_BYTES;
  endfunction

  always_comb begin
    mem_req_ready = (q_count < QDEPTH) && !stall_ext_req;
    mem_rsp_valid = (q_count > 0) && !stall_ext_rsp;
    mem_rsp = (q_count > 0) ? rsp_q[q_head] : '0;
    tack_ready = !stall_tack;
  end

  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      q_head <= 0; q_tail <= 0; q_count <= 0;
    end else begin
      logic enq, deq;
      enq = mem_req_valid && mem_req_ready;
      deq = mem_rsp_valid && mem_rsp_ready;
      if (enq) begin : ext_accept
        int unsigned base, len, b;
        logic [LB*8-1:0] data;
        base = ext_addr(mem_req.binding_id, mem_req.binding_offset);
        len = int'(mem_req.length);
        data = '0;
        for (b = 0; b < LB; b++) begin
          if (b < len) begin
            if (mem_req.write) begin
              ext_mem[(base + b) % EXT_BYTES] <= mem_req.payload[8*b +: 8];
              ext_valid[(base + b) % EXT_BYTES] <= 1'b1;
            end else begin
              data[8*b +: 8] = ext_valid[(base + b) % EXT_BYTES]
                               ? ext_mem[(base + b) % EXT_BYTES] : 8'h00;
            end
          end
        end
        rsp_q[q_tail] <= '{txn_id: mem_req.txn_id, slice_id: 32'd0,
                           binding_generation: mem_req.binding_generation,
                           status: 32'd0, data: mem_req.write ? '0 : data};
        q_tail <= (q_tail + 1) % QDEPTH;
      end
      if (deq) q_head <= (q_head + 1) % QDEPTH;
      if (enq && !deq) q_count <= q_count + 1;
      else if (!enq && deq) q_count <= q_count - 1;
    end
  end

  // ------------------------------------------------------------------
  // Frame-local model (per Context; real bytes + validity)
  // ------------------------------------------------------------------
  logic [7:0] frame_mem [FRAME_BYTES];
  logic       frame_valid [FRAME_BYTES];
  logic       l_pending = 0;
  mfe_local_rsp_t l_rsp_q;

  function automatic int frame_addr(input logic [31:0] ctx, input logic [31:0] off);
    frame_addr = (int'(ctx) * FRAME_PER_CTX + int'(off)) % FRAME_BYTES;
  endfunction

  always_comb begin
    local_req_ready = !l_pending && !stall_local_req;
    local_rsp_valid = l_pending && !stall_local_rsp;
    local_rsp = l_rsp_q;
  end

  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      l_pending <= 1'b0;
      l_rsp_q <= '0;
    end else begin
      if (local_req_valid && local_req_ready) begin : local_accept
        int unsigned base, len, b;
        logic [LB*8-1:0] data;
        logic [3:0] status;
        base = frame_addr(local_req.ctx_slot, local_req.local_offset);
        len = int'(local_req.length);
        data = '0;
        status = 4'd0;
        if (local_req.write) begin
          for (b = 0; b < LB; b++) begin
            if (b < len) begin
              frame_mem[(base + b) % FRAME_BYTES] <= local_req.data[8*b +: 8];
              frame_valid[(base + b) % FRAME_BYTES] <= 1'b1;
            end
          end
        end else begin
          for (b = 0; b < LB; b++) begin
            if (b < len) begin
              if (!frame_valid[(base + b) % FRAME_BYTES]) status = ERR_UNINIT;
              data[8*b +: 8] = frame_valid[(base + b) % FRAME_BYTES]
                               ? frame_mem[(base + b) % FRAME_BYTES] : 8'h00;
            end
          end
        end
        l_rsp_q <= '{txn_id: local_req.txn_id, status: status,
                     data: (local_req.write ? '0 : data)};
        l_pending <= 1'b1;
      end
      if (local_rsp_valid && local_rsp_ready) l_pending <= 1'b0;
    end
  end

  // ------------------------------------------------------------------
  // byte helpers
  // ------------------------------------------------------------------
  task automatic fill_ext(input logic [31:0] bid, input logic [31:0] off,
                          input int unsigned len, input logic [7:0] v);
    int unsigned b;
    for (b = 0; b < len; b++) begin
      ext_mem[(ext_addr(bid, off) + b) % EXT_BYTES] = v;
      ext_valid[(ext_addr(bid, off) + b) % EXT_BYTES] = 1'b1;
    end
  endtask

  task automatic check_ext(input logic [31:0] bid, input logic [31:0] off,
                           input int unsigned len, input logic [7:0] v,
                           input string msg);
    int unsigned b;
    for (b = 0; b < len; b++)
      check(ext_mem[(ext_addr(bid, off) + b) % EXT_BYTES] === v, msg);
  endtask

  task automatic fill_frame(input int unsigned c, input logic [31:0] off,
                            input int unsigned len, input logic [7:0] v);
    int unsigned b;
    for (b = 0; b < len; b++) begin
      frame_mem[(frame_addr(32'(c), off) + b) % FRAME_BYTES] = v;
      frame_valid[(frame_addr(32'(c), off) + b) % FRAME_BYTES] = 1'b1;
    end
  endtask

  task automatic check_frame(input int unsigned c, input logic [31:0] off,
                             input int unsigned len, input logic [7:0] v,
                             input string msg);
    int unsigned b;
    for (b = 0; b < len; b++)
      check(frame_mem[(frame_addr(32'(c), off) + b) % FRAME_BYTES] === v, msg);
  endtask

  task automatic clear_frame(input int unsigned c, input logic [31:0] off,
                             input int unsigned len);
    int unsigned b;
    for (b = 0; b < len; b++) begin
      frame_mem[(frame_addr(32'(c), off) + b) % FRAME_BYTES] = 8'h00;
      frame_valid[(frame_addr(32'(c), off) + b) % FRAME_BYTES] = 1'b0;
    end
  endtask

  // ------------------------------------------------------------------
  // task/monitor state
  // ------------------------------------------------------------------
  int unsigned task_seq [CONTEXT_COUNT];
  logic [7:0] pat_a [CONTEXT_COUNT], pat_b [CONTEXT_COUNT], pat_c [CONTEXT_COUNT];
  logic [31:0] bid_a [CONTEXT_COUNT], bid_b [CONTEXT_COUNT], bid_c [CONTEXT_COUNT];
  logic [31:0] bgen_a [CONTEXT_COUNT], bgen_b [CONTEXT_COUNT], bgen_c [CONTEXT_COUNT];
  logic [31:0] cur_ctx_gen [CONTEXT_COUNT], cur_arena_gen [CONTEXT_COUNT];

  // descriptor handshake / terminal observation per Context
  logic [31:0] desc_txn [CONTEXT_COUNT][3];
  logic        desc_is_in [CONTEXT_COUNT][3];
  int unsigned desc_n [CONTEXT_COUNT];
  logic        term_in_ok [CONTEXT_COUNT][2];
  logic        term_out_ok [CONTEXT_COUNT];
  int unsigned term_count [CONTEXT_COUNT];
  int unsigned cancel_count [CONTEXT_COUNT];
  int unsigned phase_in_fires [CONTEXT_COUNT];
  int unsigned phase_out_fires [CONTEXT_COUNT];
  logic        saw_out_ready [CONTEXT_COUNT];
  logic        prev_inputs_ready [CONTEXT_COUNT];
  logic        prev_phase_valid [CONTEXT_COUNT];

  task automatic monitor_reset(input int unsigned c);
    int unsigned k;
    desc_n[c] = 0;
    term_in_ok[c][0] = 0;
    term_in_ok[c][1] = 0;
    term_out_ok[c] = 0;
    term_count[c] = 0;
    cancel_count[c] = 0;
    phase_in_fires[c] = 0;
    phase_out_fires[c] = 0;
    saw_out_ready[c] = 0;
    prev_inputs_ready[c] = 0;
    prev_phase_valid[c] = 0;
    for (k = 0; k < 3; k++) begin
      desc_txn[c][k] = 0;
      desc_is_in[c][k] = 0;
    end
  endtask

  always_ff @(posedge clk) begin
    if (rst_n) begin
      // real descriptor submit handshakes
      if (mfe_desc_valid && mfe_desc_ready) begin : mon_desc
        int unsigned c, n;
        c = int'(mfe_desc.txn_id[31:24]);
        if (c < CONTEXT_COUNT) begin
          n = desc_n[c];
          if (n < 3) begin
            desc_txn[c][n] <= mfe_desc.txn_id;
            desc_is_in[c][n] <= (mfe_desc.src_kind == KIND_EXT);
            desc_n[c] <= n + 1;
          end
        end
      end
      // real terminal fire (owned or scalar/non-owned; non-owned ignored)
      if (mfe_term_fire) begin : mon_term
        int unsigned c, n, k;
        logic hit;
        c = int'(mfe_term.txn_id[31:24]);
        hit = 1'b0;
        if (c < CONTEXT_COUNT) begin
          for (k = 0; k < 3; k++) begin
            if (!hit && (k < desc_n[c]) && desc_txn[c][k] == mfe_term.txn_id) begin
              hit = 1'b1;
              if (mfe_term.final_state == MFE_COMPLETED) begin
                if (desc_is_in[c][k]) term_in_ok[c][k] <= 1'b1;
                else term_out_ok[c] <= 1'b1;
              end
            end
          end
          term_count[c] <= term_count[c] + 1;
        end
      end
      // cancellation marks this mover drove
      if (mfe_cancel_valid) begin
        int unsigned c;
        c = int'(mfe_cancel_txn[31:24]);
        if (c < CONTEXT_COUNT) cancel_count[c] <= cancel_count[c] + 1;
      end
      if (desc_stall_valid && mover_desc_valid && !mover_desc_ready)
        check(mover_desc === desc_stall_q,
              "descriptor payload changed while mover_desc_ready was low");
      desc_stall_q <= mover_desc;
      desc_stall_valid <= mover_desc_valid && !mover_desc_ready;
      for (int unsigned c = 0; c < CONTEXT_COUNT; c++) begin
        if (inputs_ready[c] && !prev_inputs_ready[c]) begin
          check(term_in_ok[c][0] && term_in_ok[c][1],
                "inputs_ready before both real input terminals");
          check(phase_in_fires[c] >= 1,
                "inputs_ready before INPUT_RELEASED handshake");
        end
        if (phase_valid[c] && !prev_phase_valid[c]) begin
          if (phase_direction[c] == PHASE_INPUT_RELEASED)
            check(term_in_ok[c][0] && term_in_ok[c][1],
                  "INPUT_RELEASED before both real input terminals");
          else
            check(term_out_ok[c], "OUTPUT_READY before the real output terminal");
        end
        if (phase_valid[c] && phase_ready[c]) begin
          if (phase_direction[c] == PHASE_INPUT_RELEASED)
            phase_in_fires[c] <= phase_in_fires[c] + 1;
          else
            phase_out_fires[c] <= phase_out_fires[c] + 1;
        end
        if (output_ready[c]) saw_out_ready[c] <= 1'b1;
        if (output_ready[c])
          check(term_out_ok[c], "output_ready before the real output terminal");
        prev_inputs_ready[c] <= inputs_ready[c];
        prev_phase_valid[c] <= phase_valid[c];
      end
    end
  end

  // ------------------------------------------------------------------
  // driver tasks
  // ------------------------------------------------------------------
  task automatic set_desc(input int unsigned c, input int unsigned k,
                          input logic dir_in, input logic readable,
                          input logic writable, input logic [31:0] bid,
                          input logic [31:0] bgen, input logic [31:0] boff,
                          input logic [31:0] bbytes, input logic [31:0] foff,
                          input logic [31:0] bytes);
    launch_desc_t d;
    d = '0;
    d.dir_in = dir_in;
    d.readable = readable;
    d.writable = writable;
    d.binding_id = {32'd0, bid};
    d.binding_generation = {32'd0, bgen};
    d.binding_offset = {32'd0, boff};
    d.binding_bytes = {32'd0, bbytes};
    d.frame_offset = {32'd0, foff};
    d.bytes = {32'd0, bytes};
    launch_desc_flat[(c*EP_DESC_SLOTS + k)*DESC_W +: DESC_W] = d;
  endtask

  task automatic clear_task(input int unsigned c);
     ctx_accepted[c] = 1'b0;
     ctx_cancelled[c] = 1'b0;
    ctx_native_vme[c] = 1'b0;
    setup_ready[c] = 1'b0;
    place_valid[c] = 1'b0;
    final_store_visible[c] = 1'b0;
    phase_ready[c] = 1'b0;
    launch_closed[c] = 1'b0;
    launch_count[c*64 +: 64] = 64'd0;
    place_ctx_generation[c*64 +: 64] = 64'd0;
    place_arena_generation[c*64 +: 64] = 64'd0;
    place_reserved_bytes[c*64 +: 64] = 64'd0;
    ctx_owner[c] = '0;
    for (int unsigned k = 0; k < 3; k++)
      launch_desc_flat[(c*EP_DESC_SLOTS + k)*DESC_W +: DESC_W] = '0;
  endtask

  task automatic install_bind(input int unsigned c, input logic [31:0] id,
                              input logic [31:0] gen, input logic [31:0] size,
                              input logic readable, input logic writable);
    @(negedge clk);
    bind_valid = 1'b1;
    bind_i.id = id;
    bind_i.generation = gen;
    bind_i.size = size;
    bind_i.ctx_slot = 32'(c);
    bind_i.ctx_generation = cur_ctx_gen[c];
    bind_i.arena_generation = cur_arena_gen[c];
    bind_i.readable = readable;
    bind_i.writable = writable;
    while (1) begin
      @(posedge clk);
      if (bind_ready) break;
    end
    @(negedge clk);
    bind_valid = 1'b0;
    check(!bind_conflict, "binding install conflicted");
  endtask

  task automatic release_binds(input int unsigned c);
    longint unsigned released_before;
    int unsigned tries;
    released_before = bind_released;
    tries = 0;
    while (bind_released == released_before && tries < 32) begin
      @(negedge clk);
      rel_valid = 1'b1;
      rel_owner.ctx_slot = 32'(c);
      rel_owner.ctx_generation = cur_ctx_gen[c];
      rel_owner.arena_generation = cur_arena_gen[c];
      @(posedge clk);
      @(negedge clk);
      rel_valid = 1'b0;
      tries = tries + 1;
    end
    check(bind_released != released_before, "binding release never completed");
  endtask

  task automatic prepare_task(input int unsigned c,
                              input logic [31:0] ctx_gen, arena_gen,
                              input logic [7:0] pa, pb, pc,
                              input logic start_now);
    clear_task(c);
    monitor_reset(c);
    task_seq[c] = task_seq[c] + 1;
    cur_ctx_gen[c] = ctx_gen;
    cur_arena_gen[c] = arena_gen;
    bid_a[c] = 32'd1 + 32'(c)*32'd8;
    bid_b[c] = bid_a[c] + 32'd1;
    bid_c[c] = bid_a[c] + 32'd2;
    bgen_a[c] = 32'h0000_1000 + 32'(task_seq[c])*32'd16 + 32'd1;
    bgen_b[c] = bgen_a[c] + 32'd1;
    bgen_c[c] = bgen_a[c] + 32'd2;
    pat_a[c] = pa; pat_b[c] = pb; pat_c[c] = pc;

    fill_ext(bid_a[c], 0, 1024, pa);
    fill_ext(bid_b[c], 0, 1024, pb);
    fill_ext(bid_c[c], 0, 512, 8'h00);

    set_desc(c, 0, 1'b1, 1'b1, 1'b0, bid_a[c], bgen_a[c], 0, 1024, 0, 1024);
    set_desc(c, 1, 1'b1, 1'b1, 1'b0, bid_b[c], bgen_b[c], 0, 1024, 1024, 1024);
    set_desc(c, 2, 1'b0, 1'b0, 1'b1, bid_c[c], bgen_c[c], 0, 512, 2048, 512);

     launch_count[c*64 +: 64] = 64'd3;
     launch_closed[c] = 1'b1;
    ctx_native_vme[c] = 1'b1;
    place_ctx_generation[c*64 +: 64] = {32'd0, ctx_gen};
    place_arena_generation[c*64 +: 64] = {32'd0, arena_gen};
    place_reserved_bytes[c*64 +: 64] = 64'd3072;
    ctx_owner[c].ctx.tile_id = 64'd0;
    ctx_owner[c].ctx.ctx_slot = 64'(c);
    ctx_owner[c].ctx.ctx_generation = {32'd0, ctx_gen};
    ctx_owner[c].task_key.launch_generation = 64'(task_seq[c]);
    ctx_owner[c].task_key.root_launch_generation = 64'(task_seq[c]);
    ctx_owner[c].task_key.dispatch_ordinal = 64'd1;
    ctx_owner[c].task_key.task_id = 64'hC048_0000 + 64'(task_seq[c]);
    ctx_owner[c].task_key.context_handle = 64'(c);

    install_bind(c, bid_a[c], bgen_a[c], 1024, 1'b1, 1'b0);
    install_bind(c, bid_b[c], bgen_b[c], 1024, 1'b1, 1'b0);
    install_bind(c, bid_c[c], bgen_c[c], 512, 1'b0, 1'b1);

    if (start_now) begin
      @(negedge clk);
      setup_ready[c] = 1'b1;
      place_valid[c] = 1'b1;
      ctx_accepted[c] = 1'b1;
    end
  endtask

  task automatic start_task(input int unsigned c);
    @(negedge clk);
    setup_ready[c] = 1'b1;
    place_valid[c] = 1'b1;
    ctx_accepted[c] = 1'b1;
  endtask

  task automatic wait_inputs_ready(input int unsigned c, input int unsigned limit);
    int unsigned t;
    t = 0;
    while (!inputs_ready[c] && t < limit) begin
      @(posedge clk);
      t = t + 1;
    end
    check(inputs_ready[c], "inputs_ready timeout");
  endtask

  task automatic wait_phase_offer(input int unsigned c, input logic dir,
                                  input int unsigned limit);
    int unsigned t;
    t = 0;
    while (!(phase_valid[c] && phase_direction[c] == dir) && t < limit) begin
      @(posedge clk);
      t = t + 1;
    end
    check(phase_valid[c] && phase_direction[c] == dir, "phase offer timeout");
  endtask

  task automatic take_phase(input int unsigned c, input logic dir,
                            input int unsigned limit);
    wait_phase_offer(c, dir, limit);
    check(phase_owner[c].ctx.ctx_slot === 64'(c), "phase owner ctx_slot mismatch");
    check(phase_owner[c].task_key.task_id ===
          (64'hC048_0000 + 64'(task_seq[c])), "phase owner task_id mismatch");
    @(negedge clk);
    phase_ready[c] = 1'b1;
    wait_cycles(2);
    if (dir == PHASE_INPUT_RELEASED)
      check(phase_in_fires[c] >= 1, "INPUT_RELEASED handshake did not fire");
    else
      check(phase_out_fires[c] >= 1, "OUTPUT_READY handshake did not fire");
    @(negedge clk);
    phase_ready[c] = 1'b0;
  endtask

  task automatic wait_busy_low(input int unsigned c, input int unsigned limit,
                               input string msg);
    int unsigned t;
    t = 0;
    while (busy[c] && t < limit) begin
      @(posedge clk);
      t = t + 1;
    end
    check(!busy[c], msg);
  endtask

  task automatic wait_cancelled(input int unsigned c, input int unsigned limit);
    int unsigned t;
    t = 0;
    while (!cancelled[c] && t < limit) begin
      @(posedge clk);
      t = t + 1;
    end
    check(cancelled[c], "cancelled_o timeout");
  endtask

  task automatic wait_fault(input int unsigned c, input int unsigned limit);
    int unsigned t;
    t = 0;
    while (!fault[c] && t < limit) begin
      @(posedge clk);
      t = t + 1;
    end
    check(fault[c], "fault_o timeout");
  endtask

  task automatic wait_out_ready(input int unsigned c, input int unsigned limit);
    int unsigned t;
    t = 0;
    while (!saw_out_ready[c] && t < limit) begin
      @(posedge clk);
      t = t + 1;
    end
    check(saw_out_ready[c], "output_ready pulse timeout");
  endtask

  task automatic wait_mfe_drained(input int unsigned limit);
    int unsigned t;
    t = 0;
    while (mfe_outstanding != 3'd0 && t < limit) begin
      @(posedge clk);
      t = t + 1;
    end
    check(mfe_outstanding == 3'd0, "MFE records did not drain");
  endtask

  task automatic publish_output(input int unsigned c, input int unsigned limit);
    fill_frame(c, 32'd2048, 512, pat_c[c]);
    @(negedge clk);
    final_store_visible[c] = 1'b1;
    take_phase(c, PHASE_OUTPUT_READY, limit);
    check(saw_out_ready[c], "output_ready pulse missing");
    check_ext(bid_c[c], 0, 512, pat_c[c], "output bytes not the Frame bytes");
    @(negedge clk);
    final_store_visible[c] = 1'b0;
  endtask

  task automatic close_task(input int unsigned c);
    @(negedge clk);
    ctx_accepted[c] = 1'b0;
    setup_ready[c] = 1'b0;
    place_valid[c] = 1'b0;
    final_store_visible[c] = 1'b0;
    wait_cycles(2);
    wait_busy_low(c, 200, "busy did not fall after close");
    wait_mfe_drained(200);
    release_binds(c);
  endtask

  // ------------------------------------------------------------------
  // directed tests
  // ------------------------------------------------------------------
  task automatic run_valid(input int unsigned c, input logic [31:0] ctx_gen,
                           input logic [31:0] arena_gen);
    @(negedge clk);
    stall_desc = 1'b1;   // hold the first descriptor valid across a real stall
    prepare_task(c, ctx_gen, arena_gen, 8'hA0 + 8'(c), 8'hB0 + 8'(c),
                 8'hC0 + 8'(c), 1'b1);
    wait_cycles(8);
    @(negedge clk);
    stall_desc = 1'b0;
    wait_phase_offer(c, PHASE_INPUT_RELEASED, 50000);
    check(!inputs_ready[c], "Core opened before INPUT_RELEASED");
    check_frame(c, 0, 1024, pat_a[c], "input A not the real L2 bytes");
    check_frame(c, 1024, 1024, pat_b[c], "input B not the real L2 bytes (swapped?)");
    check(outstanding[c*3 +: 3] == 3'd0, "output submitted before final_store_visible");
    // Make the final store visible while INPUT_RELEASED is deliberately not
    // accepted yet: the mover must not submit the output, publish
    // OUTPUT_READY, or open the Core before the input phase handshake.
    fill_frame(c, 32'd2048, 512, pat_c[c]);
    @(negedge clk);
    final_store_visible[c] = 1'b1;
    wait_cycles(20);
    check(outstanding[c*3 +: 3] == 3'd0, "output submitted before INPUT_RELEASED");
    check(!inputs_ready[c], "Core opened before INPUT_RELEASED");
    take_phase(c, PHASE_INPUT_RELEASED, 50000);
    wait_inputs_ready(c, 50000);
    publish_output(c, 50000);
    check(term_out_ok[c], "output terminal was not COMPLETED");
    check(term_count[c] >= 3, "valid task did not deliver three real terminals");
    check(phase_in_fires[c] == 1 && phase_out_fires[c] == 1,
          "valid task did not publish exactly one INPUT_RELEASED and OUTPUT_READY");
    close_task(c);
    check(!fault[c] && !cancelled[c], "valid task reported fault/cancel");
  endtask

  task automatic run_valid_ready_early(input int unsigned c, input logic [31:0] ctx_gen,
                                       input logic [31:0] arena_gen);
    prepare_task(c, ctx_gen, arena_gen, 8'hA5 + 8'(c), 8'hB5 + 8'(c),
                 8'hC5 + 8'(c), 1'b1);
    wait_phase_offer(c, PHASE_INPUT_RELEASED, 50000);
    check(!inputs_ready[c], "Core opened before INPUT_RELEASED");
    // Accept the input phase, then leave the endpoint ready high before the
    // output terminal. A phase offered in S_WAIT_OUT would be accepted there
    // and again in S_PHASE; exactly one OUTPUT_READY is required.
    @(negedge clk);
    phase_ready[c] = 1'b1;
    wait_inputs_ready(c, 50000);
    check(phase_in_fires[c] == 1, "INPUT_RELEASED count");
    check(work_pending[c] && !phase_valid[c], "endpoint can drain before the output move");
    fill_frame(c, 32'd2048, 512, pat_c[c]);
    @(negedge clk);
    final_store_visible[c] = 1'b1;
    wait_out_ready(c, 50000);
    wait_cycles(20);
    check(phase_out_fires[c] == 1, "OUTPUT_READY fired more than once");
    check(!phase_valid[c], "output phase still offered after acceptance");
    check(!work_pending[c] && ctx_accepted[c], "owner must be releasable after OUTPUT_READY acceptance");
    check_ext(bid_c[c], 0, 512, pat_c[c], "ready-early output bytes mismatch");
    @(negedge clk);
    phase_ready[c] = 1'b0;
    final_store_visible[c] = 1'b0;
    close_task(c);
    check(!fault[c] && !cancelled[c], "ready-early task reported fault/cancel");
  endtask

  task automatic run_stall(input int unsigned c, input logic [31:0] ctx_gen,
                           input logic [31:0] arena_gen);
    prepare_task(c, ctx_gen, arena_gen, 8'hD0 + 8'(c), 8'hE0 + 8'(c),
                 8'hF0 + 8'(c), 1'b0);
    @(negedge clk);
    stall_ext_rsp = 1'b1;
    @(negedge clk);
    setup_ready[c] = 1'b1;
    place_valid[c] = 1'b1;
    ctx_accepted[c] = 1'b1;
    wait_cycles(200);
    check(!inputs_ready[c], "inputs_ready rose while an input response was withheld");
    check(!phase_valid[c], "phase rose while an input response was withheld");
    @(negedge clk);
    stall_ext_rsp = 1'b0;
    wait_phase_offer(c, PHASE_INPUT_RELEASED, 50000);
    check(!inputs_ready[c], "Core opened before INPUT_RELEASED after stall");
    take_phase(c, PHASE_INPUT_RELEASED, 50000);
    wait_inputs_ready(c, 50000);
    // withhold the output terminal ACK: OUTPUT_READY must not publish
    @(negedge clk);
    stall_tack = 1'b1;
    fill_frame(c, 32'd2048, 512, pat_c[c]);
    final_store_visible[c] = 1'b1;
    wait_cycles(300);
    check(!phase_valid[c], "phase rose before the real output terminal");
    @(negedge clk);
    stall_tack = 1'b0;
    take_phase(c, PHASE_OUTPUT_READY, 50000);
    check(phase_in_fires[c] == 1 && phase_out_fires[c] == 1,
          "stall task phase event count");
    check_ext(bid_c[c], 0, 512, pat_c[c], "stalled output bytes mismatch");
    @(negedge clk);
    final_store_visible[c] = 1'b0;
    close_task(c);
  endtask

  task automatic run_cancel(input int unsigned c, input logic [31:0] ctx_gen,
                            input logic [31:0] arena_gen);
    prepare_task(c, ctx_gen, arena_gen, 8'h11 + 8'(c), 8'h22 + 8'(c),
                 8'h33 + 8'(c), 1'b0);
    @(negedge clk);
    stall_ext_rsp = 1'b1;
    @(negedge clk);
    setup_ready[c] = 1'b1;
    place_valid[c] = 1'b1;
    ctx_accepted[c] = 1'b1;
    // wait until both input descriptors were accepted by the real MFE
    begin : wait_two
      int unsigned t;
      t = 0;
      while (desc_n[c] < 2 && t < 2000) begin
        @(posedge clk);
        t = t + 1;
      end
      check(desc_n[c] >= 2, "cancel test did not submit both inputs");
    end
    check(!inputs_ready[c], "inputs_ready rose before cancel");
    @(negedge clk);
    ctx_cancelled[c] = 1'b1;
    wait_cycles(3);
    check(mfe_cancel_valid || cancel_count[c] > 0, "no cancel mark was issued");
    check(!inputs_ready[c], "inputs_ready rose on a cancelled task");
    check(!phase_valid[c], "phase rose on a cancelled task");
    @(negedge clk);
    stall_ext_rsp = 1'b0;
    wait_cancelled(c, 50000);
    check(outstanding[c*3 +: 3] == 3'd0, "cancel left live transactions");
    check(!phase_valid[c], "phase rose after cancel settlement");
    check(!saw_out_ready[c], "output_ready pulsed on a cancelled task");
    @(negedge clk);
    ctx_cancelled[c] = 1'b0;
    ctx_accepted[c] = 1'b0;
    setup_ready[c] = 1'b0;
    place_valid[c] = 1'b0;
    wait_cycles(2);
    wait_busy_low(c, 200, "busy did not fall after cancel");
    wait_mfe_drained(200);
    release_binds(c);
  endtask

  task automatic run_cancel_pending(input int unsigned c, input logic [31:0] ctx_gen,
                                     input logic [31:0] arena_gen);
    prepare_task(c, ctx_gen, arena_gen, 8'hC4 + 8'(c), 8'hC5 + 8'(c),
                 8'hC6 + 8'(c), 1'b0);
    @(negedge clk);
    stall_desc = 1'b1;
    setup_ready[c] = 1'b1;
    place_valid[c] = 1'b1;
    ctx_accepted[c] = 1'b1;
    wait_cycles(5);
    check(desc_n[c] == 0, "stalled descriptor was accepted");
    check(!inputs_ready[c], "inputs_ready rose on a stalled descriptor");
    @(negedge clk);
    ctx_cancelled[c] = 1'b1;
    wait_cycles(3);
    check(cancelled[c], "cancel with no accepted txn did not report");
    check(!inputs_ready[c] && !phase_valid[c], "cancel-pending opened/published");
    @(negedge clk);
    stall_desc = 1'b0;
    ctx_cancelled[c] = 1'b0;
    ctx_accepted[c] = 1'b0;
    setup_ready[c] = 1'b0;
    place_valid[c] = 1'b0;
    wait_cycles(2);
    wait_busy_low(c, 200, "busy did not fall after cancel-pending");
    wait_mfe_drained(200);
    release_binds(c);
  endtask

  task automatic run_cancel_after_inputs(input int unsigned c, input logic [31:0] ctx_gen,
                                         input logic [31:0] arena_gen);
    prepare_task(c, ctx_gen, arena_gen, 8'hC7 + 8'(c), 8'hC8 + 8'(c),
                 8'hC9 + 8'(c), 1'b1);
    wait_phase_offer(c, PHASE_INPUT_RELEASED, 50000);
    check(!inputs_ready[c], "Core opened before INPUT_RELEASED");
    @(negedge clk);
    ctx_cancelled[c] = 1'b1;
    wait_cycles(3);
    check(cancelled[c], "cancel-after-inputs did not report");
    check(!phase_valid[c], "phase still offered after cancel");
    check(phase_in_fires[c] == 0 && phase_out_fires[c] == 0,
          "a phase handshook after cancel");
    check(!saw_out_ready[c], "output terminal moved after cancel");
    check(outstanding[c*3 +: 3] == 3'd0, "cancel left live transactions");
    @(negedge clk);
    ctx_cancelled[c] = 1'b0;
    ctx_accepted[c] = 1'b0;
    setup_ready[c] = 1'b0;
    place_valid[c] = 1'b0;
    wait_cycles(2);
    wait_busy_low(c, 200, "busy did not fall after cancel-after-inputs");
    wait_mfe_drained(200);
    release_binds(c);
  endtask

  task automatic run_local_fault(input int unsigned c, input logic [31:0] ctx_gen,
                                 input logic [31:0] arena_gen);
    prepare_task(c, ctx_gen, arena_gen, 8'h44 + 8'(c), 8'h55 + 8'(c),
                 8'h66 + 8'(c), 1'b1);
    wait_phase_offer(c, PHASE_INPUT_RELEASED, 50000);
    take_phase(c, PHASE_INPUT_RELEASED, 50000);
    wait_inputs_ready(c, 50000);
    // Do NOT seed the output Frame: the real MFE local read is uninitialized.
    clear_frame(c, 32'd2048, 512);
    @(negedge clk);
    final_store_visible[c] = 1'b1;
    wait_fault(c, 50000);
    check(!phase_valid[c], "phase rose on a FAULTED output move");
    @(negedge clk);
    final_store_visible[c] = 1'b0;
    ctx_accepted[c] = 1'b0;
    setup_ready[c] = 1'b0;
    place_valid[c] = 1'b0;
    wait_cycles(2);
    wait_busy_low(c, 200, "busy did not fall after fault");
    wait_mfe_drained(200);
    release_binds(c);
  endtask

  task automatic run_invalid_set(input int unsigned c, input logic [31:0] ctx_gen,
                                 input logic [31:0] arena_gen);
    prepare_task(c, ctx_gen, arena_gen, 8'h77 + 8'(c), 8'h88 + 8'(c),
                 8'h99 + 8'(c), 1'b0);
    // three inputs, no output: a 3-record table that is not the native set
    set_desc(c, 2, 1'b1, 1'b1, 1'b0, bid_c[c], bgen_c[c], 0, 512, 2048, 512);
    @(negedge clk);
    setup_ready[c] = 1'b1;
    place_valid[c] = 1'b1;
    ctx_accepted[c] = 1'b1;
    wait_cycles(20);
    check(fault[c], "invalid native descriptor set did not fault");
    check(desc_n[c] == 0, "invalid set submitted a descriptor");
    check(!inputs_ready[c] && !phase_valid[c], "invalid set opened/published");
    @(negedge clk);
    ctx_accepted[c] = 1'b0;
    setup_ready[c] = 1'b0;
    place_valid[c] = 1'b0;
    wait_cycles(2);
    wait_busy_low(c, 200, "busy did not fall after invalid set");
    wait_mfe_drained(200);
    release_binds(c);
  endtask

  task automatic run_scalar_ignored(input int unsigned c);
    clear_task(c);
    monitor_reset(c);
    @(negedge clk);
    launch_count[c*64 +: 64] = 64'd2;
    launch_closed[c] = 1'b1;
    setup_ready[c] = 1'b1;
    place_valid[c] = 1'b1;
    ctx_accepted[c] = 1'b1;
    wait_cycles(20);
    check(!busy[c], "two-record scalar table engaged the native mover");
    check(desc_n[c] == 0, "scalar table submitted a native descriptor");
    @(negedge clk);
    ctx_accepted[c] = 1'b0;
    setup_ready[c] = 1'b0;
    place_valid[c] = 1'b0;
    launch_closed[c] = 1'b0;
  endtask

  task automatic run_helper_class_ignored(input int unsigned c);
    // C049: a full 3-record frame set of a NON-VME (helper-class) Context —
    // the exact RVV shape — must never engage the native mover. The class
    // gate decides, never the record count.
    clear_task(c);
    monitor_reset(c);
    task_seq[c] = task_seq[c] + 1;
    cur_ctx_gen[c] = 32'd1;
    cur_arena_gen[c] = 32'd1;
    bid_a[c] = 32'd1 + 32'(c)*32'd8 + 32'd4;
    bid_b[c] = bid_a[c] + 32'd1;
    bid_c[c] = bid_a[c] + 32'd2;
    bgen_a[c] = 32'h0000_2000 + 32'(task_seq[c])*32'd16 + 32'd1;
    bgen_b[c] = bgen_a[c] + 32'd1;
    bgen_c[c] = bgen_a[c] + 32'd2;
    set_desc(c, 0, 1'b1, 1'b1, 1'b0, bid_a[c], bgen_a[c], 0, 1024, 0, 1024);
    set_desc(c, 1, 1'b1, 1'b1, 1'b0, bid_b[c], bgen_b[c], 0, 1024, 1024, 1024);
    set_desc(c, 2, 1'b0, 1'b0, 1'b1, bid_c[c], bgen_c[c], 0, 512, 2048, 512);
    install_bind(c, bid_a[c], bgen_a[c], 1024, 1'b1, 1'b0);
    install_bind(c, bid_b[c], bgen_b[c], 1024, 1'b1, 1'b0);
    install_bind(c, bid_c[c], bgen_c[c], 512, 1'b0, 1'b1);
    @(negedge clk);
    launch_count[c*64 +: 64] = 64'd3;
    launch_closed[c] = 1'b1;
    place_ctx_generation[c*64 +: 64] = {32'd0, cur_ctx_gen[c]};
    place_arena_generation[c*64 +: 64] = {32'd0, cur_arena_gen[c]};
    place_reserved_bytes[c*64 +: 64] = 64'd3072;
    ctx_owner[c].ctx.tile_id = 64'd0;
    ctx_owner[c].ctx.ctx_slot = 64'(c);
    ctx_owner[c].ctx.ctx_generation = {32'd0, cur_ctx_gen[c]};
    setup_ready[c] = 1'b1;
    place_valid[c] = 1'b1;
    ctx_accepted[c] = 1'b1;
    ctx_native_vme[c] = 1'b0;   // helper class: the mover must stay idle
    wait_cycles(20);
    check(!busy[c], "helper-class 3-record table engaged the native mover");
    check(desc_n[c] == 0, "helper-class table submitted a native descriptor");
    check(!inputs_ready[c] && !phase_valid[c] && !fault[c],
          "helper-class table opened/faulted/published");
    @(negedge clk);
    ctx_accepted[c] = 1'b0;
    setup_ready[c] = 1'b0;
    place_valid[c] = 1'b0;
    launch_closed[c] = 1'b0;
    release_binds(c);
  endtask


  task automatic run_concurrent;
    int unsigned t;
    // Prepare both Contexts before either starts; bindings are installed.
    prepare_task(0, 32'd11, 32'd101, 8'hA1, 8'hB1, 8'hC1, 1'b0);
    prepare_task(1, 32'd12, 32'd102, 8'hA2, 8'hB2, 8'hC2, 1'b0);
    // ctx1 presents first under a stalled descriptor ready; ctx0 then becomes
    // ready. The presenter must keep ctx1's payload, not swap it.
    @(negedge clk);
    stall_desc = 1'b1;
    start_task(1);
    wait_cycles(3);
    start_task(0);
    wait_cycles(3);
    @(negedge clk);
    stall_desc = 1'b0;
    wait_phase_offer(0, PHASE_INPUT_RELEASED, 50000);
    wait_phase_offer(1, PHASE_INPUT_RELEASED, 50000);
    take_phase(0, PHASE_INPUT_RELEASED, 50000);
    take_phase(1, PHASE_INPUT_RELEASED, 50000);
    wait_inputs_ready(0, 50000);
    wait_inputs_ready(1, 50000);
    check_frame(0, 0, 1024, 8'hA1, "C2 ctx0 A mismatch");
    check_frame(0, 1024, 1024, 8'hB1, "C2 ctx0 B mismatch");
    check_frame(1, 0, 1024, 8'hA2, "C2 ctx1 A mismatch");
    check_frame(1, 1024, 1024, 8'hB2, "C2 ctx1 B mismatch");
    @(negedge clk);
    fill_frame(0, 32'd2048, 512, 8'hC1);
    fill_frame(1, 32'd2048, 512, 8'hC2);
    final_store_visible[0] = 1'b1;
    final_store_visible[1] = 1'b1;
    take_phase(0, PHASE_OUTPUT_READY, 50000);
    take_phase(1, PHASE_OUTPUT_READY, 50000);
    check(phase_in_fires[0] == 1 && phase_out_fires[0] == 1 &&
          phase_in_fires[1] == 1 && phase_out_fires[1] == 1,
          "C2 phase event count");
    check_ext(bid_c[0], 0, 512, 8'hC1, "C2 ctx0 output mismatch");
    check_ext(bid_c[1], 0, 512, 8'hC2, "C2 ctx1 output mismatch");
    @(negedge clk);
    ctx_accepted[0] = 1'b0;
    ctx_accepted[1] = 1'b0;
    final_store_visible[0] = 1'b0;
    final_store_visible[1] = 1'b0;
    setup_ready[0] = 1'b0;
    setup_ready[1] = 1'b0;
    place_valid[0] = 1'b0;
    place_valid[1] = 1'b0;
    wait_cycles(2);
    wait_busy_low(0, 200, "C2 ctx0 busy did not fall");
    wait_busy_low(1, 200, "C2 ctx1 busy did not fall");
    wait_mfe_drained(200);
    release_binds(0);
    release_binds(1);
  endtask

  // ------------------------------------------------------------------
  // reset / main
  // ------------------------------------------------------------------
  task automatic do_reset;
    rst_n = 0;
    launch_closed = '0;
    ctx_accepted = '0;
    ctx_cancelled = '0;
    setup_ready = '0;
    place_valid = '0;
    final_store_visible = '0;
    phase_ready = '0;
    launch_count = '0;
    for (int c = 0; c < CONTEXT_COUNT; c++)
      for (int k = 0; k < EP_DESC_SLOTS; k++)
        launch_desc_flat[(c*EP_DESC_SLOTS + k)*DESC_W +: DESC_W] = '0;
    place_ctx_generation = '0;
    place_arena_generation = '0;
    place_reserved_bytes = '0;
    for (int i = 0; i < CONTEXT_COUNT; i++) ctx_owner[i] = '0;
    bind_valid = 1'b0;
    bind_i = '0;
    rel_valid = 1'b0;
    rel_owner = '0;
    stall_ext_req = 1'b0;
    stall_ext_rsp = 1'b0;
    stall_tack = 1'b0;
    stall_local_req = 1'b0;
    stall_local_rsp = 1'b0;
    stall_desc = 1'b0;
    desc_stall_valid = 1'b0;
    repeat (6) @(posedge clk);
    rst_n = 1'b1;
    repeat (3) @(posedge clk);
  endtask

  initial begin : main
    int unsigned i;
    for (i = 0; i < EXT_BYTES; i++) begin
      ext_mem[i] = 8'h00;
      ext_valid[i] = 1'b0;
    end
    for (i = 0; i < FRAME_BYTES; i++) begin
      frame_mem[i] = 8'h00;
      frame_valid[i] = 1'b0;
    end
    for (i = 0; i < CONTEXT_COUNT; i++) begin
      task_seq[i] = 0;
      monitor_reset(i);
    end

    do_reset();

    run_valid(0, 32'd1, 32'd101);
    run_valid_ready_early(0, 32'd8, 32'd108);
    run_stall(0, 32'd2, 32'd102);
    run_cancel(0, 32'd3, 32'd103);
    run_cancel_pending(0, 32'd6, 32'd106);
    run_cancel_after_inputs(0, 32'd7, 32'd107);
    run_local_fault(0, 32'd4, 32'd104);
    run_invalid_set(0, 32'd5, 32'd105);
     run_scalar_ignored(0);
    run_helper_class_ignored(0);

    if (CONTEXT_COUNT >= 2) begin
      run_valid(1, 32'd21, 32'd201);
      run_concurrent();
    end

    $display("C048M_PASS tb_vme_launch_mover contexts=%0d checks=%0d",
             CONTEXT_COUNT, checks);
    $finish;
  end

`ifndef SYNTHESIS
  always_ff @(posedge clk) begin
    if (rst_n) begin
      if (mfe_term_ready !== 1'b1)
        $error("C048M_ASSERT mover backpressured the terminal broadcast");
      if (phase_valid[0] && phase_owner[0].ctx.ctx_slot !== 64'd0)
        $error("C048M_ASSERT phase owner ctx0 mismatch");
    end
  end
`endif
endmodule
