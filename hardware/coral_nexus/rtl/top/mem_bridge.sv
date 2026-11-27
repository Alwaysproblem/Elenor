// mem_bridge.sv — C040e MEMORY wire endpoint of the oneTile scalar top.
//
// Tile side of the sealed C017 MEMORY link (channel index 3) for the two real
// internal requesters, neither of which ever sees the wire:
//
//   * mfe_top:        c032 mfe_mem_req_t / mfe_mem_rsp_t / mfe_term_ack_t.
//                     MFE write requests carry LINE_BYTES of payload in the
//                     request struct; the bridge serializes them as the raw
//                     body beats of the wire frame stream.
//   * lsu_cache_path: c031 memory_request_t / memory_response_t /
//                     memory_terminal_t — whole-line refill reads only
//                     (cached windows are read-only), never a body.
//
// Wire contract (frozen protocol/cn_layout.json + the C040e contract):
//   * MEM_REQ  T2G: header (4 + 13 words) then, for a WRITE, exactly
//     ceil(length/8) body words on the same channel, zero padded.
//   * MEM_RSP  G2T: header (4 + 5 words) then, for a successful READ, exactly
//     ceil(length/8) body words. The response carries NO length: the
//     accepted request's length is the only authority, so the bridge keeps
//     one indexed transaction record per accepted request.
//   * TERMINAL_ACK T2G: 4 + 4 words, one per accepted request slice.
//   * Body beats are not a frame (no header); they follow the header frame
//     on the same channel with no new message_seq. Beats carry exactly the
//     payload bytes padded to the 8-byte word boundary of their final word
//     (the frozen ceil8 rule); there is no 32-byte slot minimum.
//
// Transaction namespace: the MFE engine allocates wire txn ids with bit 31
// clear; the bridge rewrites cache-path ids with bit 31 set in both
// directions (a private wire detail). Routing of a MEM_RSP is decided by
// txn_id[31]; the original untagged id is restored before delivery.
//
// This bridge stamps message_seq itself on the frames it emits, exactly as
// the other real endpoints do (per-channel monotonic, starting at 0).
`timescale 1ns/1ps
module mem_bridge
  import c029_params_pkg::*;
  import c031_lsu_pkg::*;
  import c032_mfe_pkg::*;
  import c033_event_pkg::*;
#(
  parameter int unsigned TXNS = 24,        // indexed transaction table depth
  parameter word_t      TILE_ID = 64'd0
) (
  input  logic clk,
  input  logic rst_n,

  // ---- MEMORY T2G channel: flat C ABI frame stream ----
  output logic          t2g_valid_o,
  input  logic          t2g_ready_i,
  output logic [4:0]    t2g_words_o,
  output logic [1087:0] t2g_frame_o,

  // ---- MEMORY G2T channel: flat C ABI frame stream ----
  input  logic          g2t_valid_i,
  output logic          g2t_ready_o,
  input  logic [4:0]    g2t_words_i,
  input  logic [1087:0] g2t_frame_i,

  // ---- MFE engine external channel ----
  input  logic          mfe_req_valid_i,
  output logic          mfe_req_ready_o,
  input  mfe_mem_req_t  mfe_req_i,
  output logic          mfe_rsp_valid_o,
  input  logic          mfe_rsp_ready_i,
  output mfe_mem_rsp_t  mfe_rsp_o,
  input  logic          mfe_term_valid_i,
  output logic          mfe_term_ready_o,
  input  mfe_term_ack_t mfe_term_i,

  // ---- scalar cache-path external channel (reads only) ----
  input  logic             cp_req_valid_i,
  output logic             cp_req_ready_o,
  input  memory_request_t  cp_req_i,
  output logic             cp_rsp_valid_o,
  input  logic             cp_rsp_ready_i,
  output memory_response_t cp_rsp_o,
  input  logic             cp_term_valid_i,
  output logic             cp_term_ready_o,
  input  memory_terminal_t cp_term_i,

  // ---- observability / fault ----
  output logic        fault_pulse_o,    // one cycle; a Tile FAULT_REPORT is raised upstream
  output logic [63:0] fault_code_o,
  output logic [63:0] stale_rsp_o,      // MEM_RSP for an unknown transaction (counted, dropped)
  output logic [63:0] sent_o,           // T2G frames emitted
  output logic [63:0] rsps_o,           // MEM_RSP deliveries to internal owners
  output logic        invariant_error_o
);
  // the frozen generated header declares 12-bit CSR constants as 32-bit
  // ints; the WIDTHEXPAND waiver of those two lines is the repo convention
  // used by every other consumer of this include.
  /* verilator lint_off WIDTHEXPAND */
  `include "cn_offsets.svh"
  /* verilator lint_on WIDTHEXPAND */
  localparam int unsigned LB = LINE_BYTES;          // 64 bytes per line
  localparam int unsigned LBW = LB / 8;             // 8 body words per line
  localparam int unsigned TXW = (TXNS <= 1) ? 1 : $clog2(TXNS);
  localparam int unsigned REQ_HDR = CN_HEADER_WORDS + CN_WORDS_MEM_REQ;       // 17
  localparam int unsigned TERM_HDR = CN_HEADER_WORDS + CN_WORDS_TERMINAL_ACK; // 8

  function automatic logic [63:0] fw(input logic [1087:0] f, input int i);
    return f[i*64 +: 64];
  endfunction
  // body words of a payload: exactly ceil(len/8). The frozen transport ABI
  // (beat_payload_bytes in the cosim validator) sizes the final beat as
  // ceil8(remaining) — there is NO 32-byte slot minimum on body beats; a
  // longer final beat leaks words past the exact-length stream and corrupts
  // the following frame. Padding words inside the beat are zero-filled.
  function automatic logic [15:0] bodyw(input logic [31:0] len);
    return 16'((len + 7) / 8);
  endfunction

  // ==================================================================
  // Transaction table: one entry per accepted MEM_REQ, closed exactly when
  // its response delivery completes. owner: 0 = MFE, 1 = cache path.
  // ==================================================================
  logic        tx_valid  [TXNS];
  logic        tx_owner  [TXNS];
  logic        tx_write  [TXNS];
  logic [31:0] tx_len    [TXNS];
  logic [31:0] tx_bgen   [TXNS];
  logic [31:0] tx_tid    [TXNS];   // wire-side txn id (cache entries tagged)
  logic [31:0] tx_slice  [TXNS];

  logic [TXW-1:0] free_idx;
  logic           free_any;
  always_comb begin
    free_any = 1'b0;
    free_idx = '0;
    for (int i = TXNS - 1; i >= 0; i--) begin
      if (!tx_valid[i]) begin
        free_any = 1'b1;
        free_idx = TXW'(i);
      end
    end
  end

  // ==================================================================
  // T2G emission. Sources: 0 = mfe_req, 1 = mfe_term, 2 = cp_req, 3 = cp_term.
  // Rotating arbitration, atomic per logical message: a multi-slot message
  // (write request + body) is never interrupted.
  // ==================================================================
  typedef enum logic [2:0] {
    TX_IDLE, TX_REQ_HDR, TX_REQ_BODY, TX_TERM, TX_DONE
  } tx_state_e;
  tx_state_e tx_state;
  logic [1:0]  tx_src;
  logic [1:0]  rr_ptr;
  logic [15:0] tx_body_left;
  logic        tx_is_write;
  logic [63:0] tx_seq;
  logic [1087:0] tx_frame;
  logic [4:0]    tx_words;
  logic          tx_slot_valid;

  mfe_mem_req_t     q_mfe_req;
  mfe_term_ack_t    q_mfe_term;
  memory_request_t  q_cp_req;
  memory_terminal_t q_cp_term;

  logic src_av [4];
  always_comb begin
    src_av[0] = mfe_req_valid_i;
    src_av[1] = mfe_term_valid_i;
    src_av[2] = cp_req_valid_i;
    src_av[3] = cp_term_valid_i;
  end

  logic [1:0] pick;
  logic       pick_any;
  always_comb begin
    pick_any = 1'b0;
    pick = rr_ptr;
    for (int k = 0; k < 4; k++) begin
      logic [1:0] cand;
      cand = 2'((int'(rr_ptr) + k) % 4);
      if (!pick_any && src_av[cand]) begin
        pick = cand;
        pick_any = 1'b1;
      end
    end
  end

  // request sources additionally need a free transaction entry: the response
  // must be routable later, so a full table is plain backpressure.
  logic req_room;
  assign req_room = free_any;

  assign mfe_req_ready_o  = (tx_state == TX_IDLE) && pick_any && (pick == 2'd0) && req_room;
  assign mfe_term_ready_o = (tx_state == TX_IDLE) && pick_any && (pick == 2'd1);
  assign cp_req_ready_o   = (tx_state == TX_IDLE) && pick_any && (pick == 2'd2) && req_room;
  assign cp_term_ready_o  = (tx_state == TX_IDLE) && pick_any && (pick == 2'd3);

  assign t2g_valid_o = tx_slot_valid;
  assign t2g_words_o = tx_words;
  assign t2g_frame_o = tx_frame;

  // ==================================================================
  // G2T receive: slot-granular. RX_IDLE expects a MEM_RSP header slot; RX_BODY
  // consumes exactly one padded body slot; RX_DELIVER hands the assembled
  // response to its internal owner.
  // ==================================================================
  typedef enum logic [1:0] {
    RX_IDLE, RX_BODY, RX_DELIVER
  } rx_state_e;
  rx_state_e rx_state;
  logic [63:0] rx_txn, rx_slice, rx_bgen, rx_status;
  logic        rx_owner;
  logic        rx_found;
  logic [TXW-1:0] rx_hit;
  logic [LB*8-1:0] rx_data;
  logic        rsp_pend;
  logic        rsp_owner;

  // The response delivery is the only backpressure point: everything else in
  // the stream is consumed unconditionally (a header's body sizing is known
  // from the transaction table, never from the wire).
  assign g2t_ready_o = (rx_state != RX_DELIVER) && !rsp_pend;
  logic g2t_accept;
  assign g2t_accept = g2t_valid_i && g2t_ready_o;

  assign mfe_rsp_valid_o = rsp_pend && (rsp_owner == 1'b0);
  assign cp_rsp_valid_o  = rsp_pend && (rsp_owner == 1'b1);

  mfe_mem_rsp_t     rsp_mfe;
  memory_response_t rsp_cp;
  assign mfe_rsp_o = rsp_mfe;
  assign cp_rsp_o  = rsp_cp;

  always_comb begin
    rsp_mfe = '0;
    rsp_mfe.txn_id = 32'(rx_txn[31:0]);
    rsp_mfe.slice_id = 32'(rx_slice[31:0]);
    rsp_mfe.binding_generation = 32'(rx_bgen[31:0]);
    rsp_mfe.status = rx_status[31:0];
    rsp_mfe.data = rx_data;
    rsp_cp = '0;
    rsp_cp.txn_id = {1'b0, rx_txn[30:0]};   // strip the private cache namespace bit
    rsp_cp.slice_id = 32'(rx_slice[31:0]);
    rsp_cp.binding_generation = 32'(rx_bgen[31:0]);
    rsp_cp.status = rx_status[31:0];
    rsp_cp.data = rx_data;
  end

  logic [63:0] n_sent, n_rsps, n_stale;
  assign sent_o = n_sent;
  assign rsps_o = n_rsps;
  assign stale_rsp_o = n_stale;

  logic fault_q;
  logic [63:0] fault_code_q;
  assign fault_pulse_o = fault_q;
  assign fault_code_o = fault_code_q;
  logic invariant_q;
  assign invariant_error_o = invariant_q;

  logic txn_lookup;
  logic [TXW-1:0] txn_hit;
  logic           txn_owner;
  logic [31:0]    hdr_txn, hdr_slice, hdr_status;
  assign hdr_txn = 32'(fw(g2t_frame_i, CN_HEADER_WORDS + CN_OFF_MEM_RSP_TXN_ID)[31:0]);
  assign hdr_slice = 32'(fw(g2t_frame_i, CN_HEADER_WORDS + CN_OFF_MEM_RSP_SLICE_ID)[31:0]);
  assign hdr_status = 32'(fw(g2t_frame_i, CN_HEADER_WORDS + CN_OFF_MEM_RSP_STATUS)[31:0]);
  assign txn_owner = hdr_txn[31];

  always_comb begin
    txn_lookup = 1'b0;
    txn_hit = '0;
    for (int i = 0; i < TXNS; i++) begin
      if (tx_valid[i] && (tx_owner[i] == txn_owner) &&
          (tx_tid[i] == hdr_txn) && (tx_slice[i] == hdr_slice)) begin
        txn_lookup = 1'b1;
        txn_hit = TXW'(i);
      end
    end
  end

  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      tx_state <= TX_IDLE;
      rr_ptr <= '0;
      tx_body_left <= '0;
      tx_is_write <= 1'b0;
      tx_seq <= '0;
      tx_frame <= '0;
      tx_words <= '0;
      tx_slot_valid <= 1'b0;
      rx_state <= RX_IDLE;
      rx_txn <= '0; rx_slice <= '0; rx_bgen <= '0; rx_status <= '0;
      rx_owner <= 1'b0; rx_found <= 1'b0; rx_hit <= '0;
      rx_data <= '0;
      rsp_pend <= 1'b0;
      rsp_owner <= 1'b0;
      n_sent <= '0; n_rsps <= '0; n_stale <= '0;
      fault_q <= 1'b0; fault_code_q <= '0;
      invariant_q <= 1'b0;
      for (int i = 0; i < TXNS; i++) begin
        tx_valid[i] <= 1'b0;
        tx_owner[i] <= 1'b0;
        tx_write[i] <= 1'b0;
        tx_len[i] <= '0;
        tx_bgen[i] <= '0;
        tx_tid[i] <= '0;
        tx_slice[i] <= '0;
      end
    end else begin
      fault_q <= 1'b0;

      // ---------------- T2G emission ----------------
      case (tx_state)
        TX_IDLE: begin
          tx_slot_valid <= 1'b0;
          if (pick_any && ((pick != 2'd0 && pick != 2'd2) || req_room)) begin
            tx_src <= pick;
            rr_ptr <= 2'((int'(pick) + 1) % 4);
            tx_frame <= '0;
            if (pick == 2'd0) begin
              q_mfe_req <= mfe_req_i;
              tx_is_write <= mfe_req_i.write;
              tx_body_left <= mfe_req_i.write ? bodyw(mfe_req_i.length) : 16'd0;
              tx_valid[free_idx] <= 1'b1;
              tx_owner[free_idx] <= 1'b0;
              tx_write[free_idx] <= mfe_req_i.write;
              tx_len[free_idx] <= mfe_req_i.length;
              tx_bgen[free_idx] <= mfe_req_i.binding_generation;
              tx_tid[free_idx] <= mfe_req_i.txn_id;
              tx_slice[free_idx] <= mfe_req_i.slice_id;
              if (mfe_req_i.length > 32'(LB)) begin
                fault_q <= 1'b1;
                fault_code_q <= 64'd5;  // FC_STREAM_PROTOCOL_ERROR: unbounded body
              end
              tx_state <= TX_REQ_HDR;
            end else if (pick == 2'd2) begin
              q_cp_req <= cp_req_i;
              tx_is_write <= 1'b0;
              tx_body_left <= 16'd0;
              tx_valid[free_idx] <= 1'b1;
              tx_owner[free_idx] <= 1'b1;
              tx_write[free_idx] <= 1'b0;
              tx_len[free_idx] <= cp_req_i.length;
              tx_bgen[free_idx] <= cp_req_i.binding_generation;
              tx_tid[free_idx] <= {1'b1, cp_req_i.txn_id[30:0]};
              tx_slice[free_idx] <= cp_req_i.slice_id;
              if (cp_req_i.length > 32'(LB)) begin
                fault_q <= 1'b1;
                fault_code_q <= 64'd5;
              end
              tx_state <= TX_REQ_HDR;
            end else if (pick == 2'd1) begin
              q_mfe_term <= mfe_term_i;
              tx_state <= TX_TERM;
            end else begin
              q_cp_term <= cp_term_i;
              tx_state <= TX_TERM;
            end
          end
        end

        TX_REQ_HDR: begin
          if (!tx_slot_valid) begin
            tx_frame <= '0;
            tx_frame[0*64 +: 64] <= 64'(CN_MSG_MEM_REQ);
            tx_frame[1*64 +: 64] <= 64'(CN_WORDS_MEM_REQ);
            tx_frame[2*64 +: 64] <= tx_seq;
            tx_frame[3*64 +: 64] <= 64'd0;
            if (tx_src == 2'd0) begin
              tx_frame[(CN_HEADER_WORDS+CN_OFF_MEM_REQ_TILE_ID)*64 +: 64] <= TILE_ID;
              tx_frame[(CN_HEADER_WORDS+CN_OFF_MEM_REQ_CTX_SLOT)*64 +: 64] <= 64'(q_mfe_req.ctx_slot);
              tx_frame[(CN_HEADER_WORDS+CN_OFF_MEM_REQ_CTX_GENERATION)*64 +: 64] <= 64'(q_mfe_req.ctx_generation);
              tx_frame[(CN_HEADER_WORDS+CN_OFF_MEM_REQ_TXN_ID)*64 +: 64] <= 64'(q_mfe_req.txn_id);
              tx_frame[(CN_HEADER_WORDS+CN_OFF_MEM_REQ_SLICE_ID)*64 +: 64] <= 64'(q_mfe_req.slice_id);
              tx_frame[(CN_HEADER_WORDS+CN_OFF_MEM_REQ_SLICE_COUNT)*64 +: 64] <= 64'(q_mfe_req.slice_count);
              tx_frame[(CN_HEADER_WORDS+CN_OFF_MEM_REQ_ARENA_ALLOC_GEN)*64 +: 64] <= 64'(q_mfe_req.arena_generation);
              tx_frame[(CN_HEADER_WORDS+CN_OFF_MEM_REQ_BINDING_ID)*64 +: 64] <= 64'(q_mfe_req.binding_id);
              tx_frame[(CN_HEADER_WORDS+CN_OFF_MEM_REQ_BINDING_GENERATION)*64 +: 64] <= 64'(q_mfe_req.binding_generation);
              tx_frame[(CN_HEADER_WORDS+CN_OFF_MEM_REQ_BINDING_OFFSET)*64 +: 64] <= 64'(q_mfe_req.binding_offset);
              tx_frame[(CN_HEADER_WORDS+CN_OFF_MEM_REQ_SCOPE_EPOCH)*64 +: 64] <= 64'(q_mfe_req.scope_epoch);
              tx_frame[(CN_HEADER_WORDS+CN_OFF_MEM_REQ_MEM_OP)*64 +: 64] <= 64'(q_mfe_req.write);
              tx_frame[(CN_HEADER_WORDS+CN_OFF_MEM_REQ_LENGTH)*64 +: 64] <= 64'(q_mfe_req.length);
            end else begin
              tx_frame[(CN_HEADER_WORDS+CN_OFF_MEM_REQ_TILE_ID)*64 +: 64] <= TILE_ID;
              tx_frame[(CN_HEADER_WORDS+CN_OFF_MEM_REQ_CTX_SLOT)*64 +: 64] <= 64'(q_cp_req.ctx_slot);
              tx_frame[(CN_HEADER_WORDS+CN_OFF_MEM_REQ_CTX_GENERATION)*64 +: 64] <= 64'(q_cp_req.ctx_generation);
              tx_frame[(CN_HEADER_WORDS+CN_OFF_MEM_REQ_TXN_ID)*64 +: 64] <= 64'({1'b1, q_cp_req.txn_id[30:0]});
              tx_frame[(CN_HEADER_WORDS+CN_OFF_MEM_REQ_SLICE_ID)*64 +: 64] <= 64'(q_cp_req.slice_id);
              tx_frame[(CN_HEADER_WORDS+CN_OFF_MEM_REQ_SLICE_COUNT)*64 +: 64] <= 64'(q_cp_req.slice_count);
              tx_frame[(CN_HEADER_WORDS+CN_OFF_MEM_REQ_ARENA_ALLOC_GEN)*64 +: 64] <= 64'(q_cp_req.arena_generation);
              tx_frame[(CN_HEADER_WORDS+CN_OFF_MEM_REQ_BINDING_ID)*64 +: 64] <= 64'(q_cp_req.binding_id);
              tx_frame[(CN_HEADER_WORDS+CN_OFF_MEM_REQ_BINDING_GENERATION)*64 +: 64] <= 64'(q_cp_req.binding_generation);
              tx_frame[(CN_HEADER_WORDS+CN_OFF_MEM_REQ_BINDING_OFFSET)*64 +: 64] <= 64'(q_cp_req.binding_offset);
              tx_frame[(CN_HEADER_WORDS+CN_OFF_MEM_REQ_SCOPE_EPOCH)*64 +: 64] <= 64'(q_cp_req.scope_epoch);
              tx_frame[(CN_HEADER_WORDS+CN_OFF_MEM_REQ_MEM_OP)*64 +: 64] <= 64'd0;
              tx_frame[(CN_HEADER_WORDS+CN_OFF_MEM_REQ_LENGTH)*64 +: 64] <= 64'(q_cp_req.length);
            end
            tx_words <= 5'(REQ_HDR);
            tx_slot_valid <= 1'b1;
          end else if (t2g_ready_i) begin
            tx_slot_valid <= 1'b0;
            tx_seq <= tx_seq + 64'd1;
            n_sent <= n_sent + 64'd1;
            tx_state <= (tx_body_left != 16'd0) ? TX_REQ_BODY : TX_DONE;
          end
        end

        TX_REQ_BODY: begin
          // one body slot: MFE write payload LSB-first, byte 0 at bits [7:0]
          // of word 0, exactly tx_body_left words, zero elsewhere.
          if (!tx_slot_valid) begin
            tx_frame <= '0;
            for (int w = 0; w < LBW; w++) begin
              if (w < int'(tx_body_left))
                tx_frame[w*64 +: 64] <= q_mfe_req.payload[w*64 +: 64];
            end
            tx_words <= 5'(tx_body_left[4:0]);
            tx_slot_valid <= 1'b1;
          end else if (t2g_ready_i) begin
            tx_slot_valid <= 1'b0;
            tx_state <= TX_DONE;
          end
        end

        TX_TERM: begin
          if (!tx_slot_valid) begin
            tx_frame <= '0;
            tx_frame[0*64 +: 64] <= 64'(CN_MSG_TERMINAL_ACK);
            tx_frame[1*64 +: 64] <= 64'(CN_WORDS_TERMINAL_ACK);
            tx_frame[2*64 +: 64] <= tx_seq;
            tx_frame[3*64 +: 64] <= 64'd0;
            if (tx_src == 2'd1) begin
              tx_frame[(CN_HEADER_WORDS+CN_OFF_TERMINAL_ACK_TXN_ID)*64 +: 64] <= 64'(q_mfe_term.txn_id);
              tx_frame[(CN_HEADER_WORDS+CN_OFF_TERMINAL_ACK_SLICE_ID)*64 +: 64] <= 64'(q_mfe_term.slice_id);
              tx_frame[(CN_HEADER_WORDS+CN_OFF_TERMINAL_ACK_SLICE_COUNT)*64 +: 64] <= 64'(q_mfe_term.slice_count);
              tx_frame[(CN_HEADER_WORDS+CN_OFF_TERMINAL_ACK_FINAL_STATE)*64 +: 64] <= 64'(q_mfe_term.final_state);
            end else begin
              tx_frame[(CN_HEADER_WORDS+CN_OFF_TERMINAL_ACK_TXN_ID)*64 +: 64] <= 64'({1'b1, q_cp_term.txn_id[30:0]});
              tx_frame[(CN_HEADER_WORDS+CN_OFF_TERMINAL_ACK_SLICE_ID)*64 +: 64] <= 64'(q_cp_term.slice_id);
              tx_frame[(CN_HEADER_WORDS+CN_OFF_TERMINAL_ACK_SLICE_COUNT)*64 +: 64] <= 64'(q_cp_term.slice_count);
              tx_frame[(CN_HEADER_WORDS+CN_OFF_TERMINAL_ACK_FINAL_STATE)*64 +: 64] <= 64'(q_cp_term.final_state);
            end
            tx_words <= 5'(TERM_HDR);
            tx_slot_valid <= 1'b1;
          end else if (t2g_ready_i) begin
            tx_slot_valid <= 1'b0;
            tx_seq <= tx_seq + 64'd1;
            n_sent <= n_sent + 64'd1;
            tx_state <= TX_DONE;
          end
        end

        TX_DONE: begin
          tx_state <= TX_IDLE;
        end

        default: tx_state <= TX_IDLE;
      endcase

      // ---------------- G2T response stream ----------------
      if (g2t_accept) begin
        case (rx_state)
          RX_IDLE: begin
            if (fw(g2t_frame_i, 0) != 64'(CN_MSG_MEM_RSP)) begin
              fault_q <= 1'b1;
              fault_code_q <= 64'd5;
            end else if (fw(g2t_frame_i, 1) != 64'(CN_WORDS_MEM_RSP)) begin
              fault_q <= 1'b1;
              fault_code_q <= 64'd5;
            end else begin
              rx_txn <= fw(g2t_frame_i, CN_HEADER_WORDS + CN_OFF_MEM_RSP_TXN_ID);
              rx_slice <= fw(g2t_frame_i, CN_HEADER_WORDS + CN_OFF_MEM_RSP_SLICE_ID);
              rx_bgen <= fw(g2t_frame_i, CN_HEADER_WORDS + CN_OFF_MEM_RSP_BINDING_GENERATION);
              rx_status <= fw(g2t_frame_i, CN_HEADER_WORDS + CN_OFF_MEM_RSP_STATUS);
              rx_owner <= txn_owner;
              rx_found <= txn_lookup;
              rx_hit <= txn_hit;
              rx_data <= '0;
              if (!txn_lookup) begin
                // unknown/duplicate response: counted and dropped, no body
                // can follow it (a body only exists after a real request).
                n_stale <= n_stale + 64'd1;
              end else if (!tx_write[txn_hit] && (hdr_status == 32'd0)) begin
                rx_state <= RX_BODY;
              end else begin
                rx_state <= RX_DELIVER;
              end
            end
          end

          RX_BODY: begin
            // body slot: the first tx_len bytes are data, the remainder is
            // zero padding (consumed, never delivered).
            for (int w = 0; w < LBW; w++) begin
              if (w < int'(bodyw(tx_len[rx_hit])))
                rx_data[w*64 +: 64] <= fw(g2t_frame_i, w);
            end
            rx_state <= RX_DELIVER;
          end

          default: rx_state <= rx_state;
        endcase
      end

      // response delivery to the internal owner, held until consumed. The
      // state is only reachable through one accepted unit and the stream is
      // backpressured for its whole duration, so there is exactly one arm.
      if ((rx_state == RX_DELIVER) && !rsp_pend) begin
        rsp_pend <= 1'b1;
        rsp_owner <= rx_owner;
        if (rx_found) begin
          tx_valid[rx_hit] <= 1'b0;
        end
        rx_state <= RX_IDLE;
      end else if (rsp_pend) begin
        if ((rsp_owner == 1'b0 && mfe_rsp_ready_i) ||
            (rsp_owner == 1'b1 && cp_rsp_ready_i)) begin
          rsp_pend <= 1'b0;
          n_rsps <= n_rsps + 64'd1;
        end
      end
    end
  end

`ifndef SYNTHESIS
  // A response with no live transaction must never match a second time; the
  // table entry is closed at delivery arm, and the lookup is exact.
  always_ff @(posedge clk) begin
    if (rst_n && (rx_state == RX_BODY) && !rx_found) begin
      $fatal(1, "C040E_ASSERT mem_bridge: a body follows an unmatched response header");
    end
    if (rst_n && rsp_pend && (rx_state == RX_DELIVER)) begin
      $fatal(1, "C040E_ASSERT mem_bridge: overlapping response deliveries");
    end
  end
`endif
endmodule
