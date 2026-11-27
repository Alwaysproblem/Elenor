// cn_abi_transport_peer.sv - C040e ABI v2 transport peer (unit RTL, clearly NOT CS1).
//
// Implements the EXACT uniform full-top port contract of the C040e shared agreement so the
// CN C ABI v2 can be proven against real native pins without claiming any Core execution:
//   - common ports: clk/rst_n, g2t_valid[4:0]/g2t_ready[4:0]/g2t_words_flat[24:0]/
//     g2t_frame_flat[5439:0], the t2g counterparts, fatal_code32, posedge_count64,
//     dbg_last_g2t_word0_64;
//   - native pins: setup handshake + 10 setup data pins, program_handle_valid_o/
//     program_handle_o64, retire_valid_o[15:0]/retire_records_o[8191:0].
//
// The peer is a deterministic link partner, never a Tile model:
//   - setup_ready_o is a free-running pattern (high unless posedge_count % 4 == 3); a setup
//     handshake latches the FULL 10-pin setup record plus its ordinal;
//   - each accepted G2T PROGRAM frame enqueues a PROGRAM_INSTALL_ACK echoing the stored setup of
//     the same ordinal; program_handle_valid_o/program_handle_o64 are the ACTUAL sideband pins of
//     that frame, asserted exactly while the frame is on the link (stalls included), with
//     handle = fnv64(all 120 canonical setup bytes) - the Python golden model repeats it exactly;
//   - MEMORY T2G emits two deterministic MEM_REQ WRITE fixtures starting at posedge ordinal 24:
//     64 bytes in two full-word 32-byte beats, then 40 bytes in a 32-byte beat plus an exact
//     8-byte final beat (the frozen ceil8 rule: the final beat's wire length is exactly the
//     payload remainder rounded up to a word; padding inside its final word is zero);
//   - retire_valid_o/retire_records_o are pure combinational functions of posedge_count, so the
//     lane content is parameterized by the EXACT accepting edge ordinal: lanes 0-2 retire on
//     even ordinals, lane 3 joins when the ordinal is divisible by 10; word w of lane L is
//     fnv64(L, w, edge) low 32 bits, replicated exactly by the Python golden model;
//   - g2t_ready[ch] stalls channel ch whenever ((posedge_count % 5) + ch) % 5 == 0 - real
//     combinational backpressure that never depends on the applied valid;
//   - fatal_code32 is tied to 0: the peer never fatals.
//
// No wire-content memory beyond the latched trusted setups; no claim of execution.

`timescale 1ns/1ps

module cn_abi_transport_peer (
  input  wire           clk,
  input  wire           rst_n,
  input  wire  [4:0]    g2t_valid,
  output reg   [4:0]    g2t_ready,
  input  wire  [24:0]   g2t_words_flat,
  input  wire  [5439:0] g2t_frame_flat,
  output wire  [4:0]    t2g_valid,
  input  wire  [4:0]    t2g_ready,
  output wire  [24:0]   t2g_words_flat,
  output wire  [5439:0] t2g_frame_flat,
  output reg   [31:0]   fatal_code,
  output reg   [63:0]   posedge_count,
  output reg   [63:0]   dbg_last_g2t_word0,
  input  wire           setup_valid_i,
  output wire           setup_ready_o,
  input  wire  [63:0]   setup_program_id_i64,
  input  wire  [63:0]   setup_version_i64,
  input  wire  [255:0]  setup_package_hash_i256,
  input  wire  [63:0]   setup_program_epoch_i64,
  input  wire  [63:0]   setup_slot_i64,
  input  wire  [63:0]   setup_text_base_i64,
  input  wire  [63:0]   setup_text_len_i64,
  input  wire  [255:0]  setup_text_digest_i256,
  input  wire  [63:0]   setup_entry_pc_i64,
  output wire           program_handle_valid_o,
  output wire  [63:0]   program_handle_o64,
  output wire  [15:0]   retire_valid_o,
  output wire  [8191:0] retire_records_o
);

  `include "cn_offsets.svh"

  localparam int CN_PEER_SETUP_SLOTS = 16;
  localparam int NCH = 5;
  localparam integer MEM_START = 24;

  // ---------------------------------------------------------------- fnv1a-64
  function automatic [63:0] fnv_step(input [63:0] h, input [63:0] b);
    reg [63:0] x;
    begin
      x = h ^ (b & 64'hff);
      fnv_step = x * 64'h100000001b3;  // truncates to 64 bits by construction
    end
  endfunction

  function automatic [63:0] fnv_u64(input [63:0] h, input [63:0] v);
    integer kk;
    reg [63:0] hh;
    begin
      hh = h;
      for (kk = 0; kk < 8; kk = kk + 1)
        hh = fnv_step(hh, ((v >> (8 * kk)) & 64'hff));
      fnv_u64 = hh;
    end
  endfunction

  // handle = fnv64 over the canonical 120-byte setup stream (every u64 little-endian,
  // 256-bit digests as four little-endian u64s, low lane first).
  function automatic [63:0] mix_handle(
    input [63:0]  pid, input [63:0]  ver, input [255:0] pkg, input [63:0] epoch,
    input [63:0]  slot, input [63:0] base, input [63:0] len, input [255:0] dig,
    input [63:0]  entry
  );
    integer kk;
    reg [63:0] h;
    begin
      h = 64'hcbf29ce484222325;
      h = fnv_u64(h, pid);
      h = fnv_u64(h, ver);
      for (kk = 0; kk < 4; kk = kk + 1)
        h = fnv_u64(h, pkg[(64 * kk) +: 64]);
      h = fnv_u64(h, epoch);
      h = fnv_u64(h, slot);
      h = fnv_u64(h, base);
      h = fnv_u64(h, len);
      for (kk = 0; kk < 4; kk = kk + 1)
        h = fnv_u64(h, dig[(64 * kk) +: 64]);
      h = fnv_u64(h, entry);
      mix_handle = h;
    end
  endfunction

  function automatic [63:0] fnv_retire64(input [63:0] lane, input [63:0] w, input [63:0] edge_ord);
    reg [63:0] h;
    begin
      h = 64'hcbf29ce484222325;
      h = fnv_u64(h, lane);
      h = fnv_u64(h, w);
      h = fnv_u64(h, edge_ord);
      fnv_retire64 = h;
    end
  endfunction

  // ---------------------------------------------------------------- combinational retire pins
  // Pure function of posedge_count: content is parameterized by the EXACT accepting edge
  // ordinal, so every record is self-checking against its own metadata edge.
  integer rl, rw;
  reg [63:0]  rw64;
  reg [63:0]  next_edge;
  reg [15:0]  retire_valid_c;
  reg [8191:0] retire_records_c;
  // Lane content is parameterized by the edge that will ACCEPT it: the ABI samples the pins
  // pre-edge and reports metadata = posedge_count after that edge, which is posedge_count+1
  // here. Every record is therefore self-checking against its own edge ordinal.
  always @(*) begin
    next_edge = posedge_count + 64'd1;
    retire_valid_c   = 16'd0;
    retire_records_c = 8192'd0;
    if ((next_edge % 2) == 0) begin
      for (rl = 0; rl < 4; rl = rl + 1) begin
        if ((rl < 3) || ((next_edge % 10) == 0)) begin
          retire_valid_c[rl] = 1'b1;
          for (rw = 0; rw < 16; rw = rw + 1) begin
            rw64 = fnv_retire64(64'(rl), 64'(rw), next_edge);
            retire_records_c[(rl * 512) + (rw * 32) +: 32] = rw64[31:0];
          end
        end
      end
    end
  end
  assign retire_valid_o   = retire_valid_c;
  assign retire_records_o = retire_records_c;

  // ---------------------------------------------------------------- storage
  reg         setup_used   [0:CN_PEER_SETUP_SLOTS-1];
  reg [63:0]  setup_pid    [0:CN_PEER_SETUP_SLOTS-1];
  reg [63:0]  setup_ver    [0:CN_PEER_SETUP_SLOTS-1];
  reg [255:0] setup_pkg    [0:CN_PEER_SETUP_SLOTS-1];
  reg [63:0]  setup_epoch  [0:CN_PEER_SETUP_SLOTS-1];
  reg [63:0]  setup_slot   [0:CN_PEER_SETUP_SLOTS-1];
  reg [63:0]  setup_base   [0:CN_PEER_SETUP_SLOTS-1];
  reg [63:0]  setup_len    [0:CN_PEER_SETUP_SLOTS-1];
  reg [255:0] setup_dig    [0:CN_PEER_SETUP_SLOTS-1];
  reg [63:0]  setup_entry  [0:CN_PEER_SETUP_SLOTS-1];
  reg [4:0]   setup_count;

  reg [3:0]   ack_ord_mem  [0:15];
  reg [4:0]   ack_head, ack_tail, ack_count;
  reg [4:0]   prog_accept_count;

  reg          out_valid  [0:NCH-1];
  reg [1087:0] out_frame  [0:NCH-1];
  reg [4:0]    out_words  [0:NCH-1];
  reg [63:0]   out_handle [0:NCH-1];
  reg          out_is_ack [0:NCH-1];
  reg [63:0]   t2g_seq    [0:NCH-1];

  // The handle sideband is contractually the companion of the frame on the link: a purely
  // combinational mirror of the registered out state, so valid/frame/handle are sampled
  // together at every pre-edge handshake point (stalls included).
  assign program_handle_valid_o = out_valid[2] && out_is_ack[2];
  assign program_handle_o64 = out_handle[2];

  // The T2G flat pins are pure combinational mirrors of the per-channel out registers: frame,
  // valid and handle are therefore the SAME view at every pre-edge handshake sample.
  integer fc;
  reg [4:0]    t2g_valid_c;
  reg [24:0]   t2g_words_c;
  reg [5439:0] t2g_frame_c;
  always @(*) begin
    t2g_valid_c = 5'd0;
    t2g_words_c = 25'd0;
    t2g_frame_c = 5440'd0;
    for (fc = 0; fc < NCH; fc = fc + 1) begin
      if (out_valid[fc]) begin
        t2g_valid_c[fc] = 1'b1;
        t2g_words_c[(fc * 5) +: 5] = out_words[fc];
        t2g_frame_c[(fc * 1088) +: 1088] = out_frame[fc];
      end
    end
    // Malformed-geometry injection (unit proof aid, never normal behaviour):
    // exactly one short DEBUG-channel beat at edge ordinal 128 — 3 words
    // (24 bytes), below the 32-byte physical frame minimum. Sessions shorter
    // than 128 ticks never observe it. A correct DUT never emits this; the
    // injection proves the ABI flags malformed T2G geometry as a protocol
    // error instead of silently consuming the handshaken beat.
    if ((posedge_count + 64'd1) == 64'd128) begin
      t2g_valid_c[4]              = 1'b1;
      t2g_words_c[(4 * 5) +: 5]   = 5'd3;
      t2g_frame_c[(4 * 1088) +: 1088] = 1088'd0;
      t2g_frame_c[(4 * 1088) +: 64] = 64'hDEAD_BEEF_0000_0003;
    end
  end
  assign t2g_valid = t2g_valid_c;
  assign t2g_words_flat = t2g_words_c;
  assign t2g_frame_flat = t2g_frame_c;

  reg [1:0] mem_msg;    // 0 = 64B message, 1 = 40B message, 3 = done
  reg [1:0] mem_phase;  // 0 = header beat, 1 = body bytes [0,32), 2 = body bytes [32,end)
  reg       mem_active;

  integer cc;

  wire setup_fire = setup_valid_i && setup_ready_o;
  assign setup_ready_o = (posedge_count % 4) != 3;

  integer gc;
  always @(*) begin
    for (gc = 0; gc < NCH; gc = gc + 1)
      g2t_ready[gc] = (((posedge_count % 5) + gc) % 5) != 0;
  end

  // ---------------------------------------------------------------- main sequential
  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      posedge_count <= 64'd0;
      fatal_code <= 32'd0;
      dbg_last_g2t_word0 <= 64'd0;
      setup_count <= 5'd0;
      ack_head <= 5'd0;
      ack_tail <= 5'd0;
      ack_count <= 5'd0;
      prog_accept_count <= 5'd0;
      mem_msg <= 2'd0;
      mem_phase <= 2'd0;
      mem_active <= 1'b0;
      for (cc = 0; cc < NCH; cc = cc + 1) begin
        out_valid[cc] <= 1'b0;
        out_frame[cc] <= 1088'd0;
        out_words[cc] <= 5'd0;
        out_handle[cc] <= 64'd0;
        out_is_ack[cc] <= 1'b0;
        t2g_seq[cc] <= 64'd0;
      end
      for (cc = 0; cc < CN_PEER_SETUP_SLOTS; cc = cc + 1) begin
        setup_used[cc] <= 1'b0;
        setup_pid[cc] <= 64'd0;
        setup_ver[cc] <= 64'd0;
        setup_pkg[cc] <= 256'd0;
        setup_epoch[cc] <= 64'd0;
        setup_slot[cc] <= 64'd0;
        setup_base[cc] <= 64'd0;
        setup_len[cc] <= 64'd0;
        setup_dig[cc] <= 256'd0;
        setup_entry[cc] <= 64'd0;
      end
      for (cc = 0; cc < 16; cc = cc + 1)
        ack_ord_mem[cc] <= 4'd0;
    end else begin
      posedge_count <= posedge_count + 64'd1;
      fatal_code <= 32'd0;

      // ---- setup handshake: latch the FULL 10-pin record at the fire edge only.
      if (setup_fire && (setup_count < CN_PEER_SETUP_SLOTS)) begin
        setup_used[setup_count] <= 1'b1;
        setup_pid[setup_count] <= setup_program_id_i64;
        setup_ver[setup_count] <= setup_version_i64;
        setup_pkg[setup_count] <= setup_package_hash_i256;
        setup_epoch[setup_count] <= setup_program_epoch_i64;
        setup_slot[setup_count] <= setup_slot_i64;
        setup_base[setup_count] <= setup_text_base_i64;
        setup_len[setup_count] <= setup_text_len_i64;
        setup_dig[setup_count] <= setup_text_digest_i256;
        setup_entry[setup_count] <= setup_entry_pc_i64;
        setup_count <= setup_count + 5'd1;
      end

      // ---- G2T acceptance bookkeeping (single-write ack_count/prog_accept_count below).
      if (g2t_valid[0] && g2t_ready[0])
        dbg_last_g2t_word0 <= g2t_frame_flat[63:0];
      begin : ack_bookkeep
        reg prog_fire, ack_load;
        // Only a PROGRAM_INSTALL header acceptance enqueues an ACK echo. Every other PROGRAM
        // word - including PROGRAM_READ_RESP headers and their raw blob beats, which are not
        // frames at all - is install-stream data, never an install command.
        prog_fire = g2t_valid[2] && g2t_ready[2]
                    && (g2t_frame_flat[(2 * 1088) +: 64] == 64'(CN_MSG_PROGRAM_INSTALL));
        ack_load  = (!out_valid[2]) && (ack_count != 5'd0);
        if (prog_fire)
          prog_accept_count <= prog_accept_count + 5'd1;
        if (prog_fire && !ack_load) begin
          ack_ord_mem[ack_tail[3:0]] <= prog_accept_count[3:0];
          ack_tail <= ack_tail + 5'd1;
          ack_count <= ack_count + 5'd1;
        end else if (!prog_fire && ack_load) begin
          ack_head <= ack_head + 5'd1;
          ack_count <= ack_count - 5'd1;
        end else if (prog_fire && ack_load) begin
          ack_ord_mem[ack_tail[3:0]] <= prog_accept_count[3:0];
          ack_tail <= ack_tail + 5'd1;
          ack_head <= ack_head + 5'd1;
        end
      end

      // ---- PROGRAM channel: load the head ACK whenever the link is free this edge.
      if (!out_valid[2] && (ack_count != 5'd0)) begin : load_ack
        reg [1087:0] fr;
        reg [3:0]    ord;
        reg [63:0]   hh;
        ord = ack_ord_mem[ack_head[3:0]];
        hh  = 64'd0;
        fr  = 1088'd0;
        fr[(64 * 0) +: 64] = CN_MSG_PROGRAM_INSTALL_ACK;
        fr[(64 * 1) +: 64] = CN_WORDS_PROGRAM_INSTALL_ACK;
        fr[(64 * 2) +: 64] = t2g_seq[2];  // header word2 = message_seq, word3 = reserved
        fr[(64 * 3) +: 64] = 64'd0;
        if (setup_used[ord]) begin
          hh = mix_handle(setup_pid[ord], setup_ver[ord], setup_pkg[ord], setup_epoch[ord],
                          setup_slot[ord], setup_base[ord], setup_len[ord], setup_dig[ord],
                          setup_entry[ord]);
          fr[(64 * (4 + 0)) +: 64]  = setup_pid[ord];
          fr[(64 * (4 + 1)) +: 64]  = setup_ver[ord];
          fr[(64 * (4 + 2)) +: 64]  = setup_pkg[ord][63:0];
          fr[(64 * (4 + 3)) +: 64]  = setup_pkg[ord][127:64];
          fr[(64 * (4 + 4)) +: 64]  = setup_pkg[ord][191:128];
          fr[(64 * (4 + 5)) +: 64]  = setup_pkg[ord][255:192];
          fr[(64 * (4 + 6)) +: 64]  = setup_epoch[ord];
          fr[(64 * (4 + 7)) +: 64]  = setup_len[ord];   // installed_len
          fr[(64 * (4 + 8)) +: 64]  = setup_dig[ord][63:0];
          fr[(64 * (4 + 9)) +: 64]  = setup_dig[ord][127:64];
          fr[(64 * (4 + 10)) +: 64] = setup_dig[ord][191:128];
          fr[(64 * (4 + 11)) +: 64] = setup_dig[ord][255:192];
        end
        out_frame[2] <= fr;
        out_words[2] <= 5'd16;
        out_valid[2] <= 1'b1;
        out_is_ack[2] <= 1'b1;
        out_handle[2] <= hh;
      end else if (out_valid[2] && t2g_ready[2]) begin
        // Whole frame is one beat: acceptance retires it and drops the sideband with it.
        out_valid[2] <= 1'b0;
        out_is_ack[2] <= 1'b0;
        t2g_seq[2] <= t2g_seq[2] + 64'd1;
      end

      // ---- MEMORY channel: two deterministic MEM_REQ WRITE blob fixtures.
      if (!mem_active && ((posedge_count + 64'd1) >= MEM_START) && (mem_msg < 2'd2)
          && !out_valid[3]) begin
        mem_active <= 1'b1;
        mem_phase  <= 2'd0;
      end
      if (!out_valid[3] && mem_active) begin : load_mem
        reg [1087:0] fr;
        reg [63:0]   plen;
        integer      bb;
        integer      base_byte;
        integer      byte_lim;
        integer      byte_val;
        fr = 1088'd0;
        plen = (mem_msg == 2'd0) ? 64'd64 : 64'd40;
        if (mem_phase == 2'd0) begin
          // Header beat: the exact 17-word MEM_REQ; length declares the payload.
          fr[(64 * 0) +: 64]  = CN_MSG_MEM_REQ;
          fr[(64 * 1) +: 64]  = CN_WORDS_MEM_REQ;
          fr[(64 * 2) +: 64]  = t2g_seq[3];  // header word2 = message_seq, word3 = reserved
          fr[(64 * 3) +: 64]  = 64'd0;
          fr[(64 * (4 + 0)) +: 64]  = 64'd0;               // tile_id
          fr[(64 * (4 + 1)) +: 64]  = 64'd1;               // ctx_slot
          fr[(64 * (4 + 2)) +: 64]  = 64'd2;               // ctx_generation
          fr[(64 * (4 + 3)) +: 64]  = 64'd77 + t2g_seq[3]; // txn_id
          fr[(64 * (4 + 4)) +: 64]  = 64'd0;               // slice_id
          fr[(64 * (4 + 5)) +: 64]  = 64'd1;               // slice_count
          fr[(64 * (4 + 6)) +: 64]  = 64'd3;               // arena_alloc_gen
          fr[(64 * (4 + 7)) +: 64]  = 64'd4;               // binding_id
          fr[(64 * (4 + 8)) +: 64]  = 64'd5;               // binding_generation
          fr[(64 * (4 + 9)) +: 64]  = 64'd64;              // binding_offset
          fr[(64 * (4 + 10)) +: 64] = 64'd1;               // scope_epoch
          fr[(64 * (4 + 11)) +: 64] = 64'd1;               // mem_op = WRITE
          fr[(64 * (4 + 12)) +: 64] = plen;                // length
          out_words[3] <= 5'd17;
        end else begin
          // Body beat: byte j of message m is ((m*61) + (j*7) + 11) & 0xff; the golden model
          // replicates it exactly. Both messages carry their first 32 payload bytes in the
          // first body beat; the final beat is zero-padded.
          base_byte = (mem_phase == 2'd1) ? 0 : 32;
          byte_lim  = ((mem_msg == 2'd0) ? 64 : 40) - base_byte;
          if (byte_lim > 32) byte_lim = 32;
          for (bb = 0; bb < 32; bb = bb + 1) begin
            byte_val = 0;
            if (bb < byte_lim)
              byte_val = ((mem_msg * 61) + ((base_byte + bb) * 7) + 11) & 255;
            fr[(bb * 8) +: 8] = byte_val;
          end
          // exact ceil8 final beat: ceil(byte_lim/8) words, never padded up
          // to a slot minimum — a longer final beat leaks words past the
          // exact-length stream and corrupts the following frame.
          out_words[3] <= 5'((byte_lim + 7) / 8);
        end
        out_frame[3] <= fr;
        out_valid[3] <= 1'b1;
        out_is_ack[3] <= 1'b0;
      end else if (out_valid[3] && t2g_ready[3]) begin
        out_valid[3] <= 1'b0;
        if (mem_phase != 2'd2) begin
          mem_phase <= mem_phase + 2'd1;
        end else begin
          // Final body beat accepted: the logical message completes, seq advances once.
          t2g_seq[3] <= t2g_seq[3] + 64'd1;
          mem_phase <= 2'd0;
          mem_active <= 1'b0;
          mem_msg <= mem_msg + 2'd1;
        end
      end

    end
  end

endmodule
