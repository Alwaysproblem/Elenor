// tb_program_bridge.sv - directed unit test of program_bridge ack-handle
// assembly/stall timing (the exact hazard NativeAbiV2 confirmed against the
// real install_service: the internal sideband drops at the internal frame's
// last word, BEFORE the external slot is assembled).
//
// Requirements under test (each is a runtime assertion, never a source
// check):
//  (a) the handle is exposed only once the internal ACK stream has completed
//      a full frame (frame_done): mid-assembly there is never a visible
//      handle, including when the stream stalls incomplete for many cycles;
//  (b) it is not visible during word assembly - monitored continuously;
//  (c) once the assembled external frame is offered, the handle persists
//      bit-exact through an external stall of arbitrary length;
//  (d) it drops only on the actual external frame fire - one cycle after
//      the accepting edge the handle is gone, and never before;
//  (e) malformed/incomplete ACK traffic can never expose a handle: a frame
//      carrying the ACK type word but the wrong payload length or a nonzero
//      reserved word offers no handle, and an ACK-shaped frame assembled
//      without any sideband exposes nothing (never a stale handle).
//  (f) the launch-identity table (slot_ident_*) is ACK-qualified: an
//      INSTALL frame alone publishes nothing, the INSTALL_ACK of that very
//      install publishes its identity for its slot, and an INSTALL_ACK for
//      another identity publishes nothing (an INSTALL aimed at an occupied
//      slot is rejected by install_service and must leave the slot's
//      installed identity in place);
//
// Continuous monitors (negedge-sampled, mid-cycle settled values):
//  M1 ph_valid implies an external frame is offered in the same cycle;
//  M2 ph_valid implies the offered frame is a complete, exactly-shaped
//     PROGRAM_INSTALL_ACK slot (16 words, type/payload-count/reserved exact);
//  M3 across a stall (no fire) the handle value is stable bit-exact;
//  M4 one cycle after the external fire the handle is gone.
`timescale 1ns/1ps
module tb_program_bridge;
  import c034_reset_pkg::*;

  localparam int SLOTS = 2;
  localparam int SLOT_BYTES = 4096;

  /* verilator lint_off WIDTHEXPAND */
  `include "cn_offsets.svh"
  /* verilator lint_on WIDTHEXPAND */

  localparam int ACK_PAYLOAD = CN_WORDS_PROGRAM_INSTALL_ACK;   // 12
  localparam int ACK_TOTAL   = CN_HEADER_WORDS + ACK_PAYLOAD;  // 16
  // the package_hash words ack_payload_word carries (payload words 2..5)
  localparam logic [255:0] ACK_HASH = {64'hA500_0005, 64'hA500_0004, 64'hA500_0003, 64'hA500_0002};

  logic clk = 0, rst_n = 0;
  always #5 clk = ~clk;

  logic        g2t_valid, g2t_ready;
  logic [4:0]  g2t_words;
  logic [1087:0] g2t_frame;
  logic        t2g_valid, t2g_ready;
  logic [4:0]  t2g_words;
  logic [1087:0] t2g_frame;
  logic        is_g2t_valid, is_g2t_ready;
  logic [63:0] is_g2t_word;
  logic        is_t2g_valid, is_t2g_ready;
  logic [63:0] is_t2g_word;
  logic        ack_hvalid;
  logic [63:0] ack_h;
  logic        ph_valid;
  logic [63:0] ph;
  logic [SLOTS-1:0] ident_valid;
  logic [SLOTS*64-1:0] ident_pid, ident_ver, ident_epoch, ident_addr;
  logic [SLOTS*256-1:0] ident_hash;
  logic inv_err;

  program_bridge #(.SLOTS(SLOTS), .SLOT_BYTES(SLOT_BYTES)) dut (
    .clk, .rst_n,
    .g2t_valid_i(g2t_valid), .g2t_ready_o(g2t_ready),
    .g2t_words_i(g2t_words), .g2t_frame_i(g2t_frame),
    .t2g_valid_o(t2g_valid), .t2g_ready_i(t2g_ready),
    .t2g_words_o(t2g_words), .t2g_frame_o(t2g_frame),
    .is_g2t_valid_o(is_g2t_valid), .is_g2t_ready_i(is_g2t_ready),
    .is_g2t_word_o(is_g2t_word),
    .is_t2g_valid_i(is_t2g_valid), .is_t2g_ready_o(is_t2g_ready),
    .is_t2g_word_i(is_t2g_word),
    .ack_handle_valid_i(ack_hvalid), .ack_handle_i(ack_h),
    .program_handle_valid_o(ph_valid), .program_handle_o(ph),
    .slot_ident_valid_o(ident_valid),
    .slot_ident_pid_o(ident_pid), .slot_ident_ver_o(ident_ver),
    .slot_ident_hash_o(ident_hash),
    .slot_ident_epoch_o(ident_epoch), .slot_ident_addr_o(ident_addr),
    .invariant_error_o(inv_err)
  );

  int errors = 0;
  int checks = 0;
  task automatic chk(input bit cond, input string msg);
    checks++;
    if (!cond) begin
      errors++;
      $display("FAIL: %s (t=%0t)", msg, $time);
    end
  endtask

  // ------------------------------------------------------------------
  // continuous exposure monitors, negedge-sampled (mid-cycle settled)
  // ------------------------------------------------------------------
  logic        mon_pv = 1'b0;
  logic [63:0] mon_ph = '0;
  logic        mon_fire = 1'b0;
  wire         t2g_fire = t2g_valid && t2g_ready;
  // exact sealed shape of a complete external INSTALL_ACK slot
  wire shape_ack = t2g_valid &&
      (t2g_words == 5'(ACK_TOTAL)) &&
      (t2g_frame[0*64 +: 64] == 64'(CN_MSG_PROGRAM_INSTALL_ACK)) &&
      (t2g_frame[1*64 +: 64] == 64'(ACK_PAYLOAD)) &&
      (t2g_frame[3*64 +: 64] == 64'd0);

  always @(negedge clk) begin
    if (rst_n) begin
      // M1: never visible without an offered external frame
      if (ph_valid && !t2g_valid) begin
        errors++;
        $display("FAIL: M1 handle visible with no external frame offered (t=%0t)", $time);
      end
      // M2: never visible on anything but a complete exactly-shaped ACK slot
      if (ph_valid && !shape_ack) begin
        errors++;
        $display("FAIL: M2 handle visible on a malformed/incomplete frame (t=%0t)", $time);
      end
      // M3: stable bit-exact while the offer has not fired
      if (mon_pv && !mon_fire) begin
        if (!ph_valid) begin
          errors++;
          $display("FAIL: M3 handle dropped before any external fire (t=%0t)", $time);
        end else if (ph !== mon_ph) begin
          errors++;
          $display("FAIL: M3 handle value changed across an external stall (t=%0t)", $time);
        end
      end
      // M4: gone one cycle after the actual fire (a new frame cannot have
      // assembled within one cycle: assembly takes at least 5 beats)
      if (mon_fire && ph_valid) begin
        errors++;
        $display("FAIL: M4 handle still exposed after the external fire (t=%0t)", $time);
      end
      mon_pv   <= ph_valid;
      mon_ph   <= ph;
      mon_fire <= t2g_fire;
    end
  end

  // ------------------------------------------------------------------
  // drivers (canonical repo discipline: offer at negedge, hold while not
  // ready, detect acceptance at the accepting posedge itself)
  // ------------------------------------------------------------------

  // one internal T2G stream word, with the ack sideband driven exactly as
  // install_service drives it: synchronous with the stream word it belongs
  // to, dropped whenever the service drops it. Acceptance is detected at the
  // accepting posedge itself (pre-edge ready): is_t2g_ready_o falls
  // PERMANENTLY for the frame exactly when the final word is consumed
  // (out_valid rises), so a post-edge negedge read of ready can never
  // observe that acceptance - the driver would deadlock there.
  task automatic push_word(input logic [63:0] w, input bit hb, input logic [63:0] hv);
    @(negedge clk);
    is_t2g_valid = 1'b1;
    is_t2g_word  = w;
    ack_hvalid   = hb;
    ack_h        = hv;
    do @(posedge clk); while (!is_t2g_ready);
    @(negedge clk);
    is_t2g_valid = 1'b0;
    ack_hvalid   = 1'b0;
    ack_h        = '0;
  endtask

  // the ACK payload: 12 words whose identity fields pin the handle check
  function automatic logic [63:0] ack_payload_word(input int i, input logic [63:0] pid,
                                                   input logic [63:0] ver, input logic [63:0] epoch);
    case (i)
      0:       return pid;
      1:       return ver;
      6:       return epoch;
      default: return 64'hA500_0000 + 64'(i);
    endcase
  endfunction

  // push the internal stream of one frame {type, pwords, 0, reserved,
  // payload[pwords]}, sideband valid on exactly the first `handle_words`
  // stream words. The REAL install_service asserts the sideband over every
  // beat of an INSTALL_ACK frame including the final accepted beat, so the
  // faithful positive drive uses handle_words == total frame words; smaller
  // values model a premature sideband drop, which must never plant a handle.
  // Returns after the last word's accepting edge; the external frame may
  // still be assembling.
  task automatic push_stream(input logic [63:0] mtype, input int pwords,
                             input logic [63:0] reserved,
                             input logic [63:0] handle, input int handle_words,
                             input logic [63:0] pid, input logic [63:0] ver,
                             input logic [63:0] epoch,
                             input int stop_after);
    int total;
    total = pwords + 4;
    for (int w = 0; w < total; w++) begin
      logic [63:0] word;
      if (w == 0) word = mtype;
      else if (w == 1) word = 64'(pwords);
      else if (w == 2) word = 64'd0;
      else if (w == 3) word = reserved;
      else word = ack_payload_word(w - 4, pid, ver, epoch);
      push_word(word, (w < handle_words), handle);
      if (stop_after > 0 && (w + 1) == stop_after) return;
    end
  endtask

  task automatic push_stream_full(input logic [63:0] mtype, input int pwords,
                                  input logic [63:0] handle, input int handle_words,
                                  input logic [63:0] pid, input logic [63:0] ver,
                                  input logic [63:0] epoch);
    push_stream(mtype, pwords, 64'd0, handle, handle_words, pid, ver, epoch, 0);
  endtask

  // consume the currently offered external frame after `stall` extra cycles
  // of held-low t2g_ready.
  task automatic drain_frame(input int stall);
    repeat (stall) @(posedge clk);
    @(negedge clk);
    t2g_ready = 1'b1;
    @(posedge clk);
    @(negedge clk);
    t2g_ready = 1'b0;
  endtask

  // Drive one G2T slot (single cycle, accepted immediately).
  task automatic send_slot(input logic [4:0] words, input logic [1087:0] frame);
    @(negedge clk);
    g2t_valid = 1'b1;
    g2t_words = words;
    g2t_frame = frame;
    do @(posedge clk); while (!g2t_ready);
    @(negedge clk);
    g2t_valid = 1'b0;
  endtask

  // one G2T PROGRAM_INSTALL slot (12 words) for identity {pid, ver,
  // ACK_HASH, epoch} into `slot` (ACK_HASH = the hash words
  // ack_payload_word carries, so the install and its ACK describe the same
  // identity).
  task automatic send_install_slot(input logic [63:0] pid, ver, epoch, input int slot);
    logic [1087:0] fr;
    fr = '0;
    fr[0*64 +: 64] = 64'(CN_MSG_PROGRAM_INSTALL);
    fr[1*64 +: 64] = 64'(CN_WORDS_PROGRAM_INSTALL);
    fr[2*64 +: 64] = 64'd0;
    fr[3*64 +: 64] = 64'd0;
    fr[(CN_HEADER_WORDS + CN_OFF_PROGRAM_INSTALL_PROGRAM_ID)*64 +: 64] = pid;
    fr[(CN_HEADER_WORDS + CN_OFF_PROGRAM_INSTALL_VERSION)*64 +: 64] = ver;
    fr[(CN_HEADER_WORDS + CN_OFF_PROGRAM_INSTALL_PACKAGE_HASH)*64 +: 256] = ACK_HASH;
    fr[(CN_HEADER_WORDS + CN_OFF_PROGRAM_INSTALL_PROGRAM_EPOCH)*64 +: 64] = epoch;
    fr[(CN_HEADER_WORDS + CN_OFF_PROGRAM_INSTALL_SLOT)*64 +: 64] = 64'(slot * SLOT_BYTES);
    send_slot(5'(CN_HEADER_WORDS + CN_WORDS_PROGRAM_INSTALL), fr);
  endtask

  initial begin
    g2t_valid = 0; g2t_words = '0; g2t_frame = '0;
    t2g_ready = 0;
    is_g2t_ready = 1'b1;   // install sink always ready
    is_t2g_valid = 0; is_t2g_word = '0;
    ack_hvalid = 0; ack_h = '0;
    repeat (4) @(posedge clk);
    rst_n = 1;
    repeat (2) @(posedge clk);

    // ---------------------------------------------------------------
    // 1. G2T PROGRAM_INSTALL slot (12 words = 4 header + 8 payload): the
    //    launch identity is NOT published by the INSTALL itself - only its
    //    INSTALL_ACK may publish it (section 2/3).
    // ---------------------------------------------------------------
    send_install_slot(64'hdead0001, 64'd7, 64'd99, 0);
    // the slot's 12 words are consumed one per cycle into the (always
    // ready) install sink; well past that the table is still empty
    repeat (20) @(posedge clk);
    chk(!ident_valid[0], "(snoop) no launch identity before the install's ACK");
    chk(!ident_valid[1], "(snoop) slot 1 untouched");

    // ---------------------------------------------------------------
    // 2/3. (a)+(c)+(d): complete ACK stream with the sideband driven the
    // way the real install_service drives it - valid on EVERY beat of the
    // frame including the final one - external stalled 5 cycles. Mid-
    // assembly there is no handle; the offered frame holds it bit-exact
    // through the stall; the fire drops it.
    // ---------------------------------------------------------------
    // push the first half of the frame and probe mid-assembly explicitly
    push_stream(64'(CN_MSG_PROGRAM_INSTALL_ACK), ACK_PAYLOAD, 64'd0,
                64'h0000_0042_0000_0001, ACK_TOTAL, 64'hdead0001, 64'd7, 64'd99, 6);
    @(negedge clk);
    chk(!t2g_valid, "(a) no frame offered with 6 of 16 words assembled");
    chk(!ph_valid, "(b) no handle visible mid-assembly (6/16)");
    // resume and complete the stream: the stall inside the stream is legal
    // backpressure and must not change the outcome
    repeat (4) @(posedge clk);
    @(negedge clk);
    chk(!ph_valid, "(b) no handle visible across the intra-stream stall");
    for (int w = 6; w < ACK_TOTAL; w++) begin
      logic [63:0] word;
      if (w == 0) word = 64'(CN_MSG_PROGRAM_INSTALL_ACK);
      else if (w == 1) word = 64'(ACK_PAYLOAD);
      else if (w == 2) word = 64'd0;
      else if (w == 3) word = 64'd0;
      else word = ack_payload_word(w - 4, 64'hdead0001, 64'd7, 64'd99);
      push_word(word, 1'b1, 64'h0000_0042_0000_0001);   // sideband still valid, exactly as the real service drives it
    end
    // the frame completes at the accepting edge of the last word; one cycle
    // later the external offer must be up with the handle.
    @(negedge clk);
    chk(t2g_valid, "external frame offered after frame_done");
    chk(ident_valid[0] && (ident_pid[0*64 +: 64] == 64'hdead0001) &&
        (ident_ver[0*64 +: 64] == 64'd7) && (ident_epoch[0*64 +: 64] == 64'd99) &&
        (ident_addr[0*64 +: 64] == 64'(0 * SLOT_BYTES)) &&
        (ident_hash[0*256 +: 256] == ACK_HASH),
        "(snoop) the install's own ACK publishes its identity for its slot");
    chk(ph_valid, "(a) handle exposed exactly at the completed frame");
    chk(ph == 64'h0000_0042_0000_0001, "handle value preserved through assembly");
    chk(shape_ack, "offered frame is the exact sealed ACK shape");
    chk(t2g_frame[(CN_HEADER_WORDS + CN_OFF_PROGRAM_INSTALL_ACK_PROGRAM_ID)*64 +: 64] == 64'hdead0001,
        "payload program id in the assembled slot");
    // hold the stall: stability is monitored continuously (M3); probe too.
    repeat (5) @(posedge clk);
    @(negedge clk);
    chk(ph_valid && ph == 64'h0000_0042_0000_0001, "(c) handle held through external stall");
    drain_frame(0);
    @(negedge clk);
    chk(!ph_valid, "(d) handle dropped after the external fire");

    // ---------------------------------------------------------------
    // 4. (e) malformed ACK: correct type word, wrong payload count (8
    // instead of 12). The wire-shaped frame is delivered (the stream
    // grouping is by the declared count), but no handle may surface.
    // ---------------------------------------------------------------
    push_stream_full(64'(CN_MSG_PROGRAM_INSTALL_ACK), 8,
                     64'h0000_0042_0000_00EE, 12, 64'hdead0001, 64'd7, 64'd99);
    @(negedge clk);
    chk(t2g_valid, "malformed frame still delivered downstream");
    chk(t2g_frame[63:0] == 64'(CN_MSG_PROGRAM_INSTALL_ACK), "malformed frame carries the ACK type");
    chk(t2g_words != 5'(ACK_TOTAL), "malformed frame length differs from the sealed shape");
    chk(!ph_valid, "(e) no handle on wrong-payload-count ACK");
    repeat (3) @(posedge clk);
    @(negedge clk);
    chk(!ph_valid, "(e) no handle through the malformed offer's stall");
    drain_frame(0);

    // ---------------------------------------------------------------
    // 5. (e) malformed ACK: nonzero reserved word. Same shape otherwise.
    // ---------------------------------------------------------------
    push_stream(64'(CN_MSG_PROGRAM_INSTALL_ACK), ACK_PAYLOAD, 64'h1,
                64'h0000_0042_0000_00EF, ACK_TOTAL, 64'hdead0001, 64'd7, 64'd99, 0);
    @(negedge clk);
    chk(t2g_valid, "reserved-corrupt frame delivered downstream");
    chk(!ph_valid, "(e) no handle on nonzero-reserved ACK");
    drain_frame(0);

    // ---------------------------------------------------------------
    // 6. non-ACK frame (PROGRAM_READY) with the sideband spuriously
    // asserted on every beat: capture is ACK-shape-gated, so nothing may surface.
    // ---------------------------------------------------------------
    push_stream_full(64'(CN_MSG_PROGRAM_READY), 8,
                     64'h0000_0042_0000_0BAD, 12, 64'hdead0001, 64'd7, 64'd99);
    @(negedge clk);
    chk(t2g_valid, "READY frame offered");
    chk(t2g_frame[63:0] == 64'(CN_MSG_PROGRAM_READY), "frame type is PROGRAM_READY");
    chk(!ph_valid, "(e) no handle on a non-ACK frame even with sideband noise");
    drain_frame(0);

    // ---------------------------------------------------------------
    // 7. second real ACK carries its own new handle, never a stale one
    // ---------------------------------------------------------------
    push_stream_full(64'(CN_MSG_PROGRAM_INSTALL_ACK), ACK_PAYLOAD,
                     64'h0000_0042_0000_0002, ACK_TOTAL, 64'hdead0002, 64'd8, 64'd100);
    @(negedge clk);
    chk(ph_valid, "second ack exposes a handle");
    chk(ph == 64'h0000_0042_0000_0002, "second ack carries its own handle");
    drain_frame(0);

    // ---------------------------------------------------------------
    // 8. (e) ACK-shaped frame assembled with NO sideband at all: the
    // latched-valid bit dropped at the previous fire, so nothing may be
    // exposed - never a resurrected stale handle.
    // ---------------------------------------------------------------
    push_stream_full(64'(CN_MSG_PROGRAM_INSTALL_ACK), ACK_PAYLOAD,
                     64'd0, 0, 64'hdead0003, 64'd9, 64'd101);
    @(negedge clk);
    chk(t2g_valid, "sideband-less ACK frame offered");
    chk(shape_ack, "sideband-less frame is shape-exact");
    chk(!ph_valid, "(e) no handle exposed without any sideband capture");
    repeat (3) @(posedge clk);
    @(negedge clk);
    chk(!ph_valid, "(e) still no handle through the sideband-less stall");
    drain_frame(0);

    // ---------------------------------------------------------------
    // 8b. (e) valid-shaped ACK whose sideband pulses ONLY on the first 3
    // beats and is absent on the final beat (a premature drop). Capture is
    // defined exactly at frame_done with the sideband valid there, so no
    // handle may be planted and nothing may surface at the external offer.
    // ---------------------------------------------------------------
    push_stream_full(64'(CN_MSG_PROGRAM_INSTALL_ACK), ACK_PAYLOAD,
                     64'h0000_0042_0000_DEAD, 3, 64'hdead0004, 64'd10, 64'd102);
    @(negedge clk);
    chk(t2g_valid, "early-only-pulse ACK frame offered");
    chk(shape_ack, "early-only-pulse frame is shape-exact");
    chk(!ph_valid, "(e) no handle from an early-only sideband pulse");
    repeat (3) @(posedge clk);
    @(negedge clk);
    chk(!ph_valid, "(e) still no handle through the early-only stall");
    drain_frame(0);

    // ---------------------------------------------------------------
    // 8c. a well-formed ACK after all the negatives still captures and
    // exposes its own handle: the fail-closed gates never wedge the real
    // path.
    // ---------------------------------------------------------------
    push_stream_full(64'(CN_MSG_PROGRAM_INSTALL_ACK), ACK_PAYLOAD,
                     64'h0000_0042_0000_0003, ACK_TOTAL, 64'hdead0005, 64'd11, 64'd103);
    @(negedge clk);
    chk(ph_valid, "post-negative ack exposes a handle");
    chk(ph == 64'h0000_0042_0000_0003, "post-negative ack carries its own handle");
    drain_frame(0);

    // ---------------------------------------------------------------
    // 9. (snoop) an INSTALL that never gets its ACK publishes nothing:
    //    identity dead0009 -> slot 1, then silence.
    // ---------------------------------------------------------------
    send_install_slot(64'hdead0009, 64'd9, 64'd200, 1);
    repeat (20) @(posedge clk);
    chk(!ident_valid[1], "(snoop) no ACK -> slot 1 has no launch identity");
    chk(ident_pid[0*64 +: 64] == 64'hdead0001, "(snoop) slot 0 entry untouched by another install");

    // ---------------------------------------------------------------
    // 10. (snoop) an INSTALL aimed at OCCUPIED slot 0 with ANOTHER identity
    //     (install_service rejects it, CMP-18), then an INSTALL_ACK for an
    //     identity that is not the pending install: nothing may be
    //     published - slot 0 keeps its installed identity.
    // ---------------------------------------------------------------
    send_install_slot(64'hdead000A, 64'd10, 64'd201, 0);
    repeat (16) @(posedge clk);   // the INSTALL is fully consumed first
    push_stream_full(64'(CN_MSG_PROGRAM_INSTALL_ACK), ACK_PAYLOAD,
                     64'h0000_0042_0000_00F1, ACK_TOTAL, 64'hdead000B, 64'd11, 64'd202);
    @(negedge clk);
    chk(ph_valid, "(snoop) the foreign ACK still exposes its own handle");
    drain_frame(0);
    repeat (4) @(posedge clk);
    chk(ident_valid[0] && (ident_pid[0*64 +: 64] == 64'hdead0001) &&
        (ident_epoch[0*64 +: 64] == 64'd99),
        "(snoop) an ACK for another identity publishes nothing (slot 0 keeps its identity)");
    chk(!ident_valid[1], "(snoop) slot 1 still has no launch identity");

    // ---------------------------------------------------------------
    // 11. (snoop) that install re-sent and ACKed for its OWN identity: now
    //     slot 0's launch identity is that install's.
    // ---------------------------------------------------------------
    send_install_slot(64'hdead000A, 64'd10, 64'd201, 0);
    repeat (16) @(posedge clk);   // the INSTALL is fully consumed first
    push_stream_full(64'(CN_MSG_PROGRAM_INSTALL_ACK), ACK_PAYLOAD,
                     64'h0000_0042_0000_00F2, ACK_TOTAL, 64'hdead000A, 64'd10, 64'd201);
    @(negedge clk);
    chk(ph_valid, "(snoop) the own-identity ACK exposes its handle");
    drain_frame(0);
    repeat (4) @(posedge clk);
    chk(ident_valid[0] && (ident_pid[0*64 +: 64] == 64'hdead000A) &&
        (ident_ver[0*64 +: 64] == 64'd10) && (ident_epoch[0*64 +: 64] == 64'd201) &&
        (ident_addr[0*64 +: 64] == 64'd0) && (ident_hash[0*256 +: 256] == ACK_HASH) &&
        !ident_valid[1],
        "(snoop) an install ACKed for its own identity becomes its slot's launch identity");

    chk(!inv_err, "no invariant error");
    if (errors == 0) $display("TB_PROGRAM_BRIDGE_PASS checks=%0d", checks);
    else begin
      $display("TB_PROGRAM_BRIDGE_FAIL errors=%0d checks=%0d", errors, checks);
      $fatal(1, "TB_PROGRAM_BRIDGE_FAIL");
    end
    $finish;
  end

  initial begin
    #200000;
    $display("TB_PROGRAM_BRIDGE_FAIL timeout");
    $fatal(1, "TB_PROGRAM_BRIDGE_FAIL timeout");
  end
endmodule
