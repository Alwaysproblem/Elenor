// program_bridge.sv — C040e PROGRAM wire endpoint of the oneTile scalar top.
//
// Byte-stream adapter between the flat C ABI PROGRAM channel (channel index
// 2, whole sealed frames in 1088-bit slots) and the real C039 install_service
// 64-bit word streams, in both directions:
//
//   G2T: slots are consumed one at a time; their first `words` 64-bit words
//        are fed to install_service.g2t_word_i in order, one word per
//        handshake. Header frames and READ_RESP body slots form one logical
//        stream; install_service itself discards pad bytes past
//        hbm_chunk_len, so the padding of a body slot is part of the stream
//        extent and needs no special handling here.
//   T2G: install_service emits one continuous word stream of sealed frames
//        {msg_type, payload_words, message_seq, reserved, payload...}. The
//        bridge groups each frame into one slot of exactly payload_words+4
//        words and presents it with standard backpressure. Frames are never
//        split across slots and never merged.
//
// Snoop duty (read-only; never mutates the stream): the slot-index ->
// program-identity table exported for launch and fetch authorization
// (launch_ctl matches a context's bound program against it, next to
// install_service's own ready_o). An entry is written ONLY by the
// INSTALL_ACK the Tile emitted for that install: the bridge registers the
// identity and slot of each PROGRAM_INSTALL frame (exact sealed shape
// only) as the pending install when the frame's LAST word is handed to
// install_service, and a completed internal INSTALL_ACK frame whose
// identity equals the pending install's publishes that identity for that
// slot. A rejected install therefore publishes nothing. In particular an
// INSTALL aimed at a slot that holds a DIFFERENT resident program is
// faulted by install_service (CMP-18) and the slot keeps the identity of
// the program the service did install: the resident ready bit stays set,
// so a capture-time table would let a task bound to the rejected identity
// launch against the resident program's bytes. Registering at the last
// word (not at slot capture) keeps the pending install exactly the one the
// service is processing: the service admits INSTALL payload words only
// while idle, and no later INSTALL can be consumed before this install's
// ACK has been assembled (its READY depends on that ACK).
// The slot field is the pre-linked slot byte address; the table index is
// slot/SLOT_BYTES.
//
// The install_service ack-handle sideband is exported verbatim as
// program_handle_valid_o/program_handle_o; install_service holds it stable
// for the whole INSTALL_ACK frame, which is exactly the exported hold.
`timescale 1ns/1ps
module program_bridge
  import c034_reset_pkg::*;
#(
  parameter int unsigned SLOTS = 2,
  parameter int unsigned SLOT_BYTES = 4096,
  localparam int unsigned SLOT_W = (SLOTS <= 1) ? 1 : $clog2(SLOTS)
) (
  input  logic clk,
  input  logic rst_n,

  // ---- PROGRAM G2T channel: flat C ABI frame stream ----
  input  logic          g2t_valid_i,
  output logic          g2t_ready_o,
  input  logic [4:0]    g2t_words_i,
  input  logic [1087:0] g2t_frame_i,

  // ---- PROGRAM T2G channel: flat C ABI frame stream ----
  output logic          t2g_valid_o,
  input  logic          t2g_ready_i,
  output logic [4:0]    t2g_words_o,
  output logic [1087:0] t2g_frame_o,

  // ---- install_service G2T word stream ----
  output logic          is_g2t_valid_o,
  input  logic          is_g2t_ready_i,
  output logic [63:0]   is_g2t_word_o,

  // ---- install_service T2G word stream ----
  input  logic          is_t2g_valid_i,
  output logic          is_t2g_ready_o,
  input  logic [63:0]   is_t2g_word_i,

  // ---- install ack-handle sideband passthrough ----
  input  logic          ack_handle_valid_i,
  input  logic [63:0]   ack_handle_i,
  output logic          program_handle_valid_o,
  output logic [63:0]   program_handle_o,

  // ---- slot/identity snoop for launch + fetch authorization ----
  output logic [SLOTS-1:0]        slot_ident_valid_o,
  output logic [SLOTS*64-1:0]     slot_ident_pid_o,
  output logic [SLOTS*64-1:0]     slot_ident_ver_o,
  output logic [SLOTS*256-1:0]    slot_ident_hash_o,
  output logic [SLOTS*64-1:0]     slot_ident_epoch_o,
  output logic [SLOTS*64-1:0]     slot_ident_addr_o,

`ifdef CN_CU_V4_EXEC
  input  logic                    reset_invalidate_i,
  output logic                    reset_inv_ready_o,
`endif
  output logic        invariant_error_o
);
  // frozen generated-header CSR constant widths; repo-convention waiver.
  /* verilator lint_off WIDTHEXPAND */
  `include "cn_offsets.svh"
  /* verilator lint_on WIDTHEXPAND */
  // ack sideband: install_service asserts ack_handle_valid_o combinationally
  // over every beat of an internal INSTALL_ACK frame (tx_busy && type match),
  // including the final accepted beat, and never for any other frame. That
  // frame still completes inside this bridge BEFORE the external slot finishes
  // assembling, so forwarding it directly would expose a handle-valid over
  // idle cycles and lose the handle at the actual external ACK fire. The
  // bridge therefore samples the sideband exactly once, at the accepting edge
  // of the internal frame's final word (frame_done), and only when the frame
  // just completed is the exact sealed INSTALL_ACK shape - never on any
  // other sideband cycle, so a spurious early or misframed pulse can never
  // plant a stale handle. The latched handle is re-exposed exactly over the
  // cycles the assembled external frame is offered, held through external
  // stalls, and dropped only after the external frame actually fires.
  logic        hnd_valid_q;
  logic [63:0] hnd_q;
  // exposure requires the EXACT sealed INSTALL_ACK slot shape, not merely
  // the type word: a malformed frame (wrong payload count, nonzero reserved
  // word, wrong slot length) is delivered downstream as plain bytes but can
  // never expose an install handle - the gate fails closed. The drop
  // condition is the same shape because the latch belongs to the handle of
  // exactly one well-formed ACK frame: a malformed frame neither exposes
  // nor retires it, and any subsequent capture overwrites it.
  wire out_is_install_ack =
      out_frame[63:0] == 64'(CN_MSG_PROGRAM_INSTALL_ACK) &&
      out_frame[64 +: 64] == 64'(CN_WORDS_PROGRAM_INSTALL_ACK) &&
      out_frame[3*64 +: 64] == 64'd0 &&
      out_words == 5'(CN_HEADER_WORDS + CN_WORDS_PROGRAM_INSTALL_ACK);
  assign program_handle_valid_o = out_valid && out_is_install_ack && hnd_valid_q;
  assign program_handle_o       = hnd_q;

  function automatic logic [63:0] fw(input logic [1087:0] f, input int i);
    return f[i*64 +: 64];
  endfunction

  // ==================================================================
  // G2T: slot unpacker -> install word stream
  // ==================================================================
  logic [1087:0] in_frame;
  logic [4:0]    in_words;
  logic [4:0]    in_idx;
  logic          in_valid;

  assign g2t_ready_o = !in_valid;
  wire   in_accept = g2t_valid_i && g2t_ready_o;

  assign is_g2t_valid_o = in_valid;
  assign is_g2t_word_o  = in_frame[int'(in_idx)*64 +: 64];
  wire   word_fire = is_g2t_valid_o && is_g2t_ready_i;

  // slot/identity snoop table: written only by a matching INSTALL_ACK
  logic [SLOTS-1:0] ident_valid;
  logic [63:0]      ident_pid   [SLOTS];
  logic [63:0]      ident_ver   [SLOTS];
  logic [255:0]     ident_hash  [SLOTS];
  logic [63:0]      ident_epoch [SLOTS];
  logic [63:0]      ident_addr  [SLOTS];

  always_comb begin
    slot_ident_valid_o = ident_valid;
    for (int k = 0; k < SLOTS; k++) begin
      slot_ident_pid_o[k*64 +: 64]    = ident_pid[k];
      slot_ident_ver_o[k*64 +: 64]    = ident_ver[k];
      slot_ident_hash_o[k*256 +: 256] = ident_hash[k];
      slot_ident_epoch_o[k*64 +: 64]  = ident_epoch[k];
      slot_ident_addr_o[k*64 +: 64]   = ident_addr[k];
    end
  end

  // the pending install: the last INSTALL frame whose words were handed to
  // install_service, waiting for its INSTALL_ACK
  logic          pend_valid;
  logic [63:0]   pend_pid, pend_ver, pend_epoch, pend_addr;
  logic [255:0]  pend_hash;

  // a slot parses as a PROGRAM_INSTALL frame exactly when type, payload
  // count, reserved word and physical length all match the sealed shape.
  function automatic logic f_is_install(input logic [1087:0] f, input logic [4:0] words);
    return (fw(f, 0) == 64'(CN_MSG_PROGRAM_INSTALL)) &&
           (fw(f, 1) == 64'(CN_WORDS_PROGRAM_INSTALL)) &&
           (fw(f, 3) == 64'd0) &&
           (words == 5'(CN_HEADER_WORDS + CN_WORDS_PROGRAM_INSTALL));
  endfunction

  // ==================================================================
  // T2G: install word stream -> slots
  // ==================================================================
  logic [1087:0] out_frame;
  logic [7:0]    out_idx;        // words collected so far
  logic [7:0]    out_total;      // payload_words + 4 (registered at word 1)
  logic          out_valid;
  logic [4:0]    out_words;

  assign t2g_valid_o = out_valid;
  assign t2g_words_o = out_words;
  assign t2g_frame_o = out_frame;

  // consume install words only while assembling; a full slot backpressures.
  assign is_t2g_ready_o = !out_valid;
  wire out_word_fire = is_t2g_valid_i && is_t2g_ready_o;

  wire frame_done = out_word_fire && (out_idx >= 8'd2) && (out_idx + 8'd1 == out_total);

  // the frame in assembly is the exact sealed INSTALL_ACK shape. The total
  // conjunct is the load-bearing one: it can only be true once the length
  // word has been registered, and a 16-word frame has type/reserved long
  // since written when its final word (index 15) arrives, so the capture
  // below never reads a not-yet-written header word.
  wire asm_is_install_ack =
      out_frame[63:0] == 64'(CN_MSG_PROGRAM_INSTALL_ACK) &&
      out_frame[64 +: 64] == 64'(CN_WORDS_PROGRAM_INSTALL_ACK) &&
      out_frame[3*64 +: 64] == 64'd0 &&
      out_total == 8'(CN_HEADER_WORDS + CN_WORDS_PROGRAM_INSTALL_ACK);

  // the frame completing on the internal T2G stream is an INSTALL_ACK for
  // exactly the pending install (identity = program_id, version,
  // package_hash, program_epoch; the ACK carries no slot, the pending
  // install supplies it)
  wire ack_is_for_pend = frame_done && asm_is_install_ack && pend_valid &&
      (out_frame[(CN_HEADER_WORDS + CN_OFF_PROGRAM_INSTALL_ACK_PROGRAM_ID)*64 +: 64] == pend_pid) &&
      (out_frame[(CN_HEADER_WORDS + CN_OFF_PROGRAM_INSTALL_ACK_VERSION)*64 +: 64] == pend_ver) &&
      (out_frame[(CN_HEADER_WORDS + CN_OFF_PROGRAM_INSTALL_ACK_PACKAGE_HASH)*64 +: 256] == pend_hash) &&
      (out_frame[(CN_HEADER_WORDS + CN_OFF_PROGRAM_INSTALL_ACK_PROGRAM_EPOCH)*64 +: 64] == pend_epoch);

  logic invariant_q;
  assign invariant_error_o = invariant_q;
`ifdef CN_CU_V4_EXEC
  // T2G frame-boundary quiescence only (not gated on !in_valid to prevent deadlock
  // if a queued G2T frame waits while install_service is in ST_RECV).
  assign reset_inv_ready_o = !out_valid && (out_idx == 8'd0);
`endif

  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      in_frame <= '0;
      in_words <= '0;
      in_idx <= '0;
      in_valid <= 1'b0;
      for (int k = 0; k < SLOTS; k++) begin
        ident_valid[k] <= 1'b0;
        ident_pid[k] <= '0;
        ident_ver[k] <= '0;
        ident_hash[k] <= '0;
        ident_epoch[k] <= '0;
        ident_addr[k] <= '0;
      end
      hnd_valid_q <= 1'b0;
      hnd_q <= '0;
      out_frame <= '0;
      out_idx <= '0;
      out_total <= '0;
      out_valid <= 1'b0;
      out_words <= '0;
      invariant_q <= 1'b0;
      pend_valid <= 1'b0;
      pend_pid <= '0;
      pend_ver <= '0;
      pend_epoch <= '0;
      pend_addr <= '0;
      pend_hash <= '0;
    end else begin
      // ---------------- G2T slot unpack ----------------
      if (in_accept) begin
        in_frame <= g2t_frame_i;
        in_words <= g2t_words_i;
        in_idx <= '0;
        in_valid <= (g2t_words_i != 5'd0);
      end else if (word_fire) begin
        if (in_idx == in_words - 5'd1) begin
          in_valid <= 1'b0;
        end
        in_idx <= in_idx + 5'd1;
      end

      // ---------------- G2T install snoop: pending install ----------------
      // registered when the frame's LAST word fires into install_service
      // (never at slot capture: see the snoop duty note above)
      if (word_fire && (in_idx == in_words - 5'd1) && f_is_install(in_frame, in_words)) begin
        pend_valid <= 1'b1;
        pend_pid   <= fw(in_frame, CN_HEADER_WORDS + CN_OFF_PROGRAM_INSTALL_PROGRAM_ID);
        pend_ver   <= fw(in_frame, CN_HEADER_WORDS + CN_OFF_PROGRAM_INSTALL_VERSION);
        pend_hash  <= {
          fw(in_frame, CN_HEADER_WORDS + CN_OFF_PROGRAM_INSTALL_PACKAGE_HASH + 3),
          fw(in_frame, CN_HEADER_WORDS + CN_OFF_PROGRAM_INSTALL_PACKAGE_HASH + 2),
          fw(in_frame, CN_HEADER_WORDS + CN_OFF_PROGRAM_INSTALL_PACKAGE_HASH + 1),
          fw(in_frame, CN_HEADER_WORDS + CN_OFF_PROGRAM_INSTALL_PACKAGE_HASH + 0)
        };
        pend_epoch <= fw(in_frame, CN_HEADER_WORDS + CN_OFF_PROGRAM_INSTALL_PROGRAM_EPOCH);
        pend_addr  <= fw(in_frame, CN_HEADER_WORDS + CN_OFF_PROGRAM_INSTALL_SLOT);
      end

      // ---------------- T2G slot assembly ----------------
      if (out_valid) begin
        if (t2g_ready_i) begin
          out_valid <= 1'b0;
          out_frame <= '0;
        end
      end else if (out_word_fire) begin
        out_frame[int'(out_idx)*64 +: 64] <= is_t2g_word_i;
        if (out_idx == 8'd1) begin
          out_total <= 8'(is_t2g_word_i[7:0]) + 8'd4;
        end
        if (frame_done) begin
          out_valid <= 1'b1;
          out_words <= 5'(out_idx + 8'd1);
          out_idx <= '0;
          out_total <= '0;
        end else begin
          if (out_idx == 8'd135) begin
            // a frame larger than one slot: impossible by construction of
            // install_service (its largest frame is 16 words).
            invariant_q <= 1'b1;
            out_idx <= '0;
            out_total <= '0;
          end else begin
            out_idx <= out_idx + 8'd1;
          end
        end
      end

      // ---------------- ack handle latch ----------------
      // capture exactly once: the accepting edge of the internal frame's
      // final word, only for the exact sealed INSTALL_ACK shape (type,
      // payload count, zero reserved word, exact total length - all already
      // assembled when the final word lands), only while the sideband is
      // valid on that same beat, which is precisely how install_service
      // drives it. The latch releases only when the assembled external
      // INSTALL_ACK frame actually fires on the T2G channel.
      if (frame_done && asm_is_install_ack && ack_handle_valid_i) begin
        hnd_q <= ack_handle_i;
        hnd_valid_q <= 1'b1;
      end
      if (out_valid && out_is_install_ack && t2g_ready_i) begin
        hnd_valid_q <= 1'b0;
      end

      // ---------------- install snoop publish ----------------
      // only the INSTALL_ACK of the pending install publishes its identity
      // for its slot; any other ACK completes (and retires) the pending
      // install without publishing anything
      if (frame_done && asm_is_install_ack) begin
        pend_valid <= 1'b0;
        if (ack_is_for_pend) begin
          for (int k = 0; k < SLOTS; k++) begin
            if (pend_addr == 64'(k * SLOT_BYTES)) begin
              ident_valid[k] <= 1'b1;
              ident_pid[k]   <= pend_pid;
              ident_ver[k]   <= pend_ver;
              ident_hash[k]  <= pend_hash;
              ident_epoch[k] <= pend_epoch;
              ident_addr[k]  <= pend_addr;
            end
          end
        end
      end

`ifdef CN_CU_V4_EXEC
      if (reset_invalidate_i) begin
        for (int k = 0; k < SLOTS; k++) begin
          ident_valid[k] <= 1'b0;
        end
        pend_valid  <= 1'b0;
        hnd_valid_q <= 1'b0;
        in_valid    <= 1'b0;
        in_idx      <= '0;
      end
`endif
    end
  end

`ifndef SYNTHESIS
  always_ff @(posedge clk) begin
    if (rst_n && out_valid && out_word_fire) begin
      $fatal(1, "C040E_ASSERT program_bridge: install word consumed while a full slot is offered");
    end
    if (rst_n && out_valid && out_words == 5'd0) begin
      $fatal(1, "C040E_ASSERT program_bridge: empty slot offered");
    end
  end
`endif
endmodule
