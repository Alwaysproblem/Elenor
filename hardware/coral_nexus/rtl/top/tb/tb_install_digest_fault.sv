// tb_install_digest_fault.sv — C040e full-top bad-digest install fault
// (directed, fail-closed).
//
// Drives the REAL oneTile scalar top (coral_tile_scalar_top with the emitted
// NexusScalarCoreC2 through nexus_core_wrap) over the uniform C ABI link and
// proves that a PROGRAM install whose pulled bytes disagree with the trusted
// text digest fails closed end to end:
//
//   * the real install_service raises FC_INVALID_DESCRIPTOR at the ST_HASH
//     digest compare, i.e. AFTER the whole stream was pulled (no frame on the
//     wire is illegal; only the text content is wrong);
//   * the pulse reaches the top's fault aggregation lane in the same cycle
//     and a FAULT_REPORT frame is emitted on the CTRL T2G channel carrying
//     that code (source_id 3, severity 2, engine 3), exactly once, held
//     stable under T2G backpressure, as the EXACT sealed frame (header
//     payload_words included: the Group's wire decoder rejects any other
//     header with LENGTH_MISMATCH, which would silently drop the report);
//   * no PROGRAM_INSTALL_ACK, no install handle and no other completion frame
//     is ever emitted for that install; nothing is written to the C030
//     install channel; the target slot never becomes valid / resident / ready;
//   * the service returns to IDLE with its receive stream resynchronised and
//     its transmit side drained (not wedged), the latched record clears only
//     on a FAULT_ACK naming THIS tile (a wrong-tile ack is ignored), and a
//     later valid install into the SAME slot completes normally.
//
// The Group side is modelled exactly as pipeline_validator/cosim/
// program_service.py drives it: the trusted setup sideband, PROGRAM_INSTALL,
// then one PROGRAM_READ_RESP + blob slot per PROGRAM_READ_REQ with 64-byte
// chunks (CHUNK_BYTES) read from the Group's backing store. The fault is
// injected where the native fault lives: the backing store behind READ_RESP
// is poisoned (one bit of one text byte flipped) BEFORE any chunk is served.
//
// The text is the real C038 attempt-002 kernel text (144 B executable
// PT_LOAD of the sealed images). Expected digests come from an independent
// SHA-256 (python hashlib) and equal the sealed c039_meta.hex digest; the
// positive control (a good install passes and its ACK carries that digest)
// proves the driving protocol and the RTL measurement agree BEFORE the
// negative phases run, so "no ACK" below can never be a driving artefact.
//
// Phases:
//   P0 quiet          : no fault, no FAULT_REPORT, service idle.
//   P1 good install   : slot 0, ACK (measured == trusted), handle, READY;
//                       slot 0's launch identity is the installed program.
//   N1 bad install    : slot 1, store byte 143 bit 0 flipped (last chunk).
//   A1 FAULT_ACK      : a wrong-tile ack is ignored; the matching ack clears
//                       the latched record.
//   N2 bad install    : slot 1 again, store byte 0 bit 0 flipped (1st chunk).
//   A2 FAULT_ACK      : clears the second record.
//   N3 bad install    : aimed at OCCUPIED slot 0 (resident, ready): rejected
//                       at the decide stage before one byte is pulled; the
//                       resident program keeps its residency AND its launch
//                       identity (the rejected one is never published).
//   A3 FAULT_ACK      : clears the third record.
//   P2 good install   : slot 1 (the slot both digest faults targeted)
//                       completes; its launch identity is the installed one.
//
// The launch-identity table program_bridge exports to launch_ctl
// (slot_ident_*) is what authorizes a launch together with
// install_service's ready bitmap, so it is checked alongside the bitmaps: a
// slot's identity is published only by the install the Tile ACKed.
`timescale 1ns/1ps
module tb_install_digest_fault;
  import c034_reset_pkg::*;

  /* verilator lint_off WIDTHEXPAND */
  `include "cn_offsets.svh"
  /* verilator lint_on WIDTHEXPAND */

  localparam int unsigned TEXT_LEN     = 144;   // real C038 kernel text length
  localparam int unsigned CHUNK        = 64;    // program_service.CHUNK_BYTES
  localparam int unsigned SLOT_BYTES   = 4096;  // sealed cs1 slot geometry (2 x 4096 B)
  localparam int unsigned STORE_STRIDE = 256;
  localparam int unsigned NUM_ID       = 5;
  localparam int unsigned NTYPES       = CN_MSG_COUNT;
  localparam int unsigned WAIT_LIMIT   = 4000;  // bounded wait, clock cycles
  localparam int unsigned QUIET_CYCLES = 64;
  localparam int unsigned STALL_CYCLES = 8;

  // install_service state / receive encoding (rtl/w5/install_service.sv)
  localparam logic [3:0] ST_IDLE = 4'd0, ST_RECV = 4'd1, ST_HASH = 4'd2,
                         ST_COMMIT = 4'd3, ST_ACK = 4'd4, ST_WAIT_READY = 4'd5;
  localparam logic [2:0] RX_HDR = 3'd0;

  // ------------------------------------------------------------------
  // real 144-byte kernel text (C038 attempt-002, executable PT_LOAD),
  // 18 little-endian 64-bit words.
  // ------------------------------------------------------------------
  localparam logic [17:0][63:0] TEXT = {
    64'h7d3050737d20d073,
    64'h7d2050737d10d073,
    64'h7d00d07300101073,
    64'h00102373100000d3,
    64'hf0028053008002b7,
    64'h40552e2300728293,
    64'h01c5228340552c23,
    64'h0072829301852283,
    64'h40552a2300728293,
    64'h0145228340552823,
    64'h0072829301052283,
    64'h4055262300728293,
    64'h00c5228340552423,
    64'h0072829300852283,
    64'h4055222300728293,
    64'h0045228340552023,
    64'h0072829300052283,
    64'h7d1050737d005073
  };

  function automatic logic [7:0] text_byte(input int i);
    return TEXT[i/8][8*(i % 8) +: 8];
  endfunction

  // ------------------------------------------------------------------
  // expected digests from an independent SHA-256 (python hashlib), in the
  // wire form of install_service: digest byte i at [8i +: 8].
  //   DIGEST_TEXT = sha256(TEXT)  (== the sealed c039_meta.hex digest)
  //   DIGEST_B143 = sha256(TEXT with byte 143 bit 0 flipped)   (N1)
  //   DIGEST_B000 = sha256(TEXT with byte 0   bit 0 flipped)   (N2)
  // ------------------------------------------------------------------
  localparam logic [255:0] DIGEST_TEXT = {
    64'hb5ce0fa3680473a7, 64'h3596803b46eab040,
    64'hbe493574454981fb, 64'h6a8e44880997a2b6
  };
  localparam logic [255:0] DIGEST_B143 = {
    64'h13102af61ee5a789, 64'h03860b8a2194b821,
    64'h482969f72053d711, 64'hd2854e14c91ea07c
  };
  localparam logic [255:0] DIGEST_B000 = {
    64'h861726edc39089c8, 64'h81076bc80f47e6e3,
    64'ha679e85d85cca002, 64'hc69f8141dc516eb0
  };

  // package hashes (setup key members; distinct per program)
  localparam logic [255:0] PKG_A = {
    64'ha000000000000003, 64'ha000000000000002,
    64'ha000000000000001, 64'ha000000000000000
  };
  localparam logic [255:0] PKG_B = {
    64'hb000000000000003, 64'hb000000000000002,
    64'hb000000000000001, 64'hb000000000000000
  };
  localparam logic [255:0] PKG_C = {
    64'hc000000000000003, 64'hc000000000000002,
    64'hc000000000000001, 64'hc000000000000000
  };
  localparam logic [255:0] PKG_D = {
    64'hd000000000000003, 64'hd000000000000002,
    64'hd000000000000001, 64'hd000000000000000
  };
  localparam logic [255:0] PKG_E = {
    64'he000000000000003, 64'he000000000000002,
    64'he000000000000001, 64'he000000000000000
  };

  // ------------------------------------------------------------------
  // program identity: setup key = full program_identity + package hash
  // ------------------------------------------------------------------
  typedef struct packed {
    logic [63:0]  pid;
    logic [63:0]  ver;
    logic [63:0]  epoch;
    logic [63:0]  slot;     // pre-linked slot address == text_base
    logic [63:0]  entry;
    logic [255:0] pkg;
    logic [255:0] digest;   // trusted expected text digest
  } ident_t;

  function automatic ident_t mkid(input logic [63:0] p, v, e, s, pc,
                                  input logic [255:0] h, d);
    ident_t r;
    r = '0;
    r.pid = p; r.ver = v; r.epoch = e; r.slot = s; r.entry = pc;
    r.pkg = h; r.digest = d;
    return r;
  endfunction

  function automatic logic [63:0] fw(input logic [1087:0] f, input int i);
    return f[i*64 +: 64];
  endfunction

  // ------------------------------------------------------------------
  // link + DUT
  // ------------------------------------------------------------------
  logic clk = 0, rst_n = 0;
  always #5 clk = ~clk;

  logic [4:0]    g2t_valid = '0;
  logic [4:0]    g2t_ready;
  logic [24:0]   g2t_words_flat = '0;
  logic [5439:0] g2t_frame_flat = '0;
  logic [4:0]    t2g_valid;
  logic [4:0]    t2g_ready = 5'b11111;
  logic [24:0]   t2g_words_flat;
  logic [5439:0] t2g_frame_flat;
  logic [31:0]   fatal_code;
  logic [63:0]   posedge_count;

  logic         setup_valid = 1'b0;
  logic         setup_ready;
  logic [63:0]  setup_pid, setup_ver, setup_epoch, setup_slot, setup_base;
  logic [63:0]  setup_len, setup_entry;
  logic [255:0] setup_pkg, setup_digest;
  logic         handle_valid;
  logic [63:0]  handle;

  coral_tile_scalar_top #(
    .CONTEXT_COUNT(2), .TILE_ID(64'd0)
  ) dut (
    .clk, .rst_n,
    .g2t_valid, .g2t_ready, .g2t_words_flat, .g2t_frame_flat,
    .t2g_valid, .t2g_ready, .t2g_words_flat, .t2g_frame_flat,
    .fatal_code, .posedge_count(posedge_count), .dbg_last_g2t_word0_64(),
    .setup_valid_i(setup_valid), .setup_ready_o(setup_ready),
    .setup_program_id_i64(setup_pid), .setup_version_i64(setup_ver),
    .setup_package_hash_i256(setup_pkg), .setup_program_epoch_i64(setup_epoch),
    .setup_slot_i64(setup_slot), .setup_text_base_i64(setup_base),
    .setup_text_len_i64(setup_len), .setup_text_digest_i256(setup_digest),
    .setup_entry_pc_i64(setup_entry),
    .program_handle_valid_o(handle_valid), .program_handle_o64(handle),
    .retire_valid_o(), .retire_records_o()
  );

  // ------------------------------------------------------------------
  // Group-side backing store (what READ_RESP chunks are read from)
  // ------------------------------------------------------------------
  logic [7:0] store [0:NUM_ID*STORE_STRIDE-1];

  task automatic store_load(input int k, input int poison_idx);
    for (int i = 0; i < TEXT_LEN; i++)
      store[k*STORE_STRIDE + i] = text_byte(i);
    // the native fault: the bytes behind READ_RESP no longer hash to the
    // trusted digest. Done before a single chunk is served.
    if (poison_idx >= 0)
      store[k*STORE_STRIDE + poison_idx] = text_byte(poison_idx) ^ 8'h01;
  endtask

  // ------------------------------------------------------------------
  // fail accounting
  // ------------------------------------------------------------------
  int errors = 0;
  int checks = 0;
  int flow_stops = 0;   // bounded-wait timeouts: later phases cannot be driven
  task automatic chk(input bit cond, input string msg);
    checks++;
    if (!cond) begin
      errors++;
      $display("FAIL: %s (t=%0t)", msg, $time);
    end
  endtask

  // a bounded wait ran out: the FAIL is recorded and no later phase is
  // driven (monitor hits and field mismatches do not stop the flow)
  task automatic chk_stop(input string msg);
    chk(0, msg);
    flow_stops++;
  endtask

  // continuous monitors: every violation is counted, the first one of each
  // monitor is one FAIL line (so a wedged mutant cannot flood the log).
  int mon_hits [0:11];
  task automatic mchk(input int m, input bit cond, input string msg);
    if (!cond) begin
      mon_hits[m]++;
      if (mon_hits[m] == 1) begin
        errors++;
        $display("FAIL: %s (first at t=%0t)", msg, $time);
      end
    end
  endtask

  // ------------------------------------------------------------------
  // link monitors (posedge-sampled pre-edge values: exactly what fired)
  // ------------------------------------------------------------------
  int g2t_fire_cnt [0:4];
  int ctrl_cnt [0:NTYPES-1];
  int prog_cnt [0:NTYPES-1];
  int evt_cnt  [0:NTYPES-1];
  int chan_total [0:4];
  int chan_unk   [0:4];
  int fr_cnt;                       // FAULT_REPORT frames on CTRL
  logic [1087:0] fr_frame;          // last FAULT_REPORT
  logic [4:0]    fr_words;
  logic [1087:0] rr_frame;          // last PROGRAM_READ_REQ
  logic [1087:0] ack_frame;         // last PROGRAM_INSTALL_ACK
  logic [4:0]    ack_words;
  logic          ack_hvalid;
  logic [63:0]   ack_handle;
  logic [63:0]   mon_mt;

  wire [63:0] t2g_t0 = t2g_frame_flat[0*1088 +: 64];

  logic [4:0]    rr_words;

  always @(posedge clk) begin
    if (rst_n) begin
      for (int c = 0; c < 5; c++) begin
        if (g2t_valid[c] && g2t_ready[c]) g2t_fire_cnt[c] <= g2t_fire_cnt[c] + 1;
        if (t2g_valid[c] && t2g_ready[c]) chan_total[c] <= chan_total[c] + 1;
      end
      // ---- G2T: what the bench really delivered ----
      if (g2t_valid[0] && g2t_ready[0])
        $display("G2T CTRL fire: type=%0d words=%0d t=%0t",
                 g2t_frame_flat[0*1088 +: 64], g2t_words_flat[0*5 +: 5], $time);
      if (g2t_valid[2] && g2t_ready[2])
        $display("G2T PROG fire: word0=%h words=%0d t=%0t",
                 g2t_frame_flat[2*1088 +: 64], g2t_words_flat[2*5 +: 5], $time);
      // ---- T2G CTRL (channel 0): the FAULT_REPORT path ----
      if (t2g_valid[0] && t2g_ready[0]) begin
        mon_mt = t2g_t0;
        if (mon_mt < 64'(NTYPES)) ctrl_cnt[int'(mon_mt)] <= ctrl_cnt[int'(mon_mt)] + 1;
        else chan_unk[0] <= chan_unk[0] + 1;
        $display("T2G CTRL fire: type=%0d words=%0d t=%0t",
                 mon_mt, t2g_words_flat[0*5 +: 5], $time);
        if (mon_mt == 64'(CN_MSG_FAULT_REPORT)) begin
          fr_cnt   <= fr_cnt + 1;
          fr_frame <= t2g_frame_flat[0*1088 +: 1088];
          fr_words <= t2g_words_flat[0*5 +: 5];
          for (int wi = 0; wi < CN_HEADER_WORDS + CN_WORDS_FAULT_REPORT; wi++)
            $display("FRAME FAULT_REPORT w[%0d]=%016x", wi, t2g_frame_flat[0*1088 + wi*64 +: 64]);
        end
      end
      // ---- T2G EVENT (channel 1) ----
      if (t2g_valid[1] && t2g_ready[1]) begin
        mon_mt = t2g_frame_flat[1*1088 +: 64];
        if (mon_mt < 64'(NTYPES)) evt_cnt[int'(mon_mt)] <= evt_cnt[int'(mon_mt)] + 1;
        else chan_unk[1] <= chan_unk[1] + 1;
        $display("T2G EVT fire: type=%0d words=%0d t=%0t",
                 mon_mt, t2g_words_flat[1*5 +: 5], $time);
      end
      // ---- T2G PROGRAM (channel 2): READ_REQ / INSTALL_ACK capture ----
      if (t2g_valid[2] && t2g_ready[2]) begin
        mon_mt = t2g_frame_flat[2*1088 +: 64];
        if (mon_mt < 64'(NTYPES)) prog_cnt[int'(mon_mt)] <= prog_cnt[int'(mon_mt)] + 1;
        else chan_unk[2] <= chan_unk[2] + 1;
        $display("T2G PROG fire: type=%0d words=%0d t=%0t",
                 mon_mt, t2g_words_flat[2*5 +: 5], $time);
        if (mon_mt == 64'(CN_MSG_PROGRAM_READ_REQ)) begin
          rr_frame <= t2g_frame_flat[2*1088 +: 1088];
          rr_words <= t2g_words_flat[2*5 +: 5];
        end
        if (mon_mt == 64'(CN_MSG_PROGRAM_INSTALL_ACK)) begin
          ack_frame  <= t2g_frame_flat[2*1088 +: 1088];
          ack_words  <= t2g_words_flat[2*5 +: 5];
          ack_hvalid <= handle_valid;
          ack_handle <= handle;
        end
      end
      // ---- T2G MEMORY (3): no memory work exists in this scenario ----
      if (t2g_valid[3] && t2g_ready[3])
        $display("T2G MEM fire: word0=%h words=%0d t=%0t",
                 t2g_frame_flat[3*1088 +: 64], t2g_words_flat[3*5 +: 5], $time);
    end
  end

  // ------------------------------------------------------------------
  // install_service fault observation (posedge-sampled pre-edge values).
  // fault_o is a one-cycle pulse raised on the edge that LEAVES the
  // faulting state, so on the pulse cycle the service is already back in
  // IDLE; state_d holds the state of the edge that raised it.
  // ------------------------------------------------------------------
  int            svc_n;                 // install_service fault pulses seen
  logic [63:0]   svc_code   [0:15];
  logic [3:0]    svc_pstate [0:15];     // state on the raising edge
  logic [255:0]  svc_meas   [0:15];
  logic [255:0]  svc_trust  [0:15];
  logic [63:0]   svc_recvd  [0:15];     // cur_recvd on the raising edge
  logic [63:0]   svc_len    [0:15];
  logic [3:0]    state_d;
  logic [63:0]   recvd_d;
  logic          latch_await;
  logic [63:0]   latch_code;
  int            n_recv, n_hash, n_commit;   // entries into ST_RECV/HASH/COMMIT
  // slot 1 must never be published until the recovery install; neg_window
  // brackets each bad install.
  logic          slot1_guard, neg_window, occ_window;

  always @(posedge clk) begin
    if (rst_n) begin
      state_d <= dut.u_install.state;
      recvd_d <= dut.u_install.cur_recvd;
      if (dut.u_install.state == ST_RECV)   n_recv   <= n_recv + 1;
      if (dut.u_install.state == ST_HASH)   n_hash   <= n_hash + 1;
      if (dut.u_install.state == ST_COMMIT) n_commit <= n_commit + 1;
      latch_await <= 1'b0;
      if (dut.u_install.fault_o) begin
        $display("EVENT service fault #%0d: code=%0d raised_in_state=%0d measured=%0h trusted=%0h recvd_on_raise=%0d/%0d (t=%0t)",
                 svc_n, dut.u_install.fault_code_o, state_d, dut.u_install.cur_measured,
                 dut.u_install.cur_digest, recvd_d, dut.u_install.cur_len, $time);
        if (svc_n < 16) begin
          svc_code[svc_n]   <= dut.u_install.fault_code_o;
          svc_pstate[svc_n] <= state_d;
          svc_meas[svc_n]   <= dut.u_install.cur_measured;
          svc_trust[svc_n]  <= dut.u_install.cur_digest;
          svc_recvd[svc_n]  <= recvd_d;
          svc_len[svc_n]    <= dut.u_install.cur_len;
        end
        svc_n <= svc_n + 1;
        // the top's aggregation lane 2 (install service) must carry this
        // exact fault in the pulse cycle
        mchk(4, dut.is_fault && dut.flt_valid[2] &&
                 (dut.flt_vec[2].code == dut.u_install.fault_code_o) &&
                 (dut.flt_vec[2].source_id == 64'd3) &&
                 (dut.flt_vec[2].severity == 64'd2),
             "install fault is not on the top's aggregation lane (source 3, severity 2) in the pulse cycle");
        latch_await <= 1'b1;
        latch_code  <= dut.u_install.fault_code_o;
      end else if (latch_await) begin
        latch_await <= 1'b0;
        mchk(5, dut.flt_rec_valid && (dut.flt_rec.code == latch_code),
             "first_fault_latch did not capture the install fault with its code");
      end
    end
  end

  ident_t ID_A, ID_B, ID_C, ID_D, ID_E;

  // the launch identity program_bridge exports for slot s (what launch_ctl
  // matches a context's bound program against, next to install_service's
  // ready bitmap) equals `id`
  function automatic bit slot_ident_is(input int s, input ident_t id);
    return dut.ident_valid[s] &&
           (dut.ident_pid[s*64 +: 64] == id.pid) &&
           (dut.ident_ver[s*64 +: 64] == id.ver) &&
           (dut.ident_hash[s*256 +: 256] == id.pkg) &&
           (dut.ident_epoch[s*64 +: 64] == id.epoch) &&
           (dut.ident_addr[s*64 +: 64] == id.slot);
  endfunction

  // ------------------------------------------------------------------
  // continuous fail-closed monitors (negedge-sampled, mid-cycle settled)
  // ------------------------------------------------------------------
  always @(negedge clk) begin
    if (rst_n) begin
      if (slot1_guard)
        mchk(0, !(dut.is_slot_valid[1] || dut.is_resident[1] || dut.is_ready[1] ||
                  dut.ident_valid[1]),
             "slot 1 became valid / resident / ready / launch-ident");
      if (neg_window) begin
        mchk(1, !(dut.ins_valid && dut.ins_ready),
             "install beat written to the C030 port for a bad-digest install");
        mchk(2, !handle_valid, "install handle exposed for a bad-digest install");
        mchk(3, (dut.u_install.state != ST_COMMIT) && (dut.u_install.state != ST_ACK) &&
                 (dut.u_install.state != ST_WAIT_READY),
             "service entered COMMIT / ACK / WAIT_READY for a bad-digest install");
      end
      // the exported fetch gate can only ever be open over a ready slot
      mchk(6, !(dut.is_fetch_allow && !(|dut.is_ready)),
           "fetch gate open with no ready slot");
      // a rejected install aimed at an occupied slot: the resident program
      // keeps its residency AND its launch identity throughout
      if (occ_window)
        mchk(7, dut.is_slot_valid[0] && dut.is_resident[0] && dut.is_ready[0] &&
                 slot_ident_is(0, ID_A),
             "occupied slot 0 lost its residency or its launch identity during a rejected install");
    end
  end

  // ------------------------------------------------------------------
  // Group-side drivers
  // ------------------------------------------------------------------
  int seq;   // G2T message_seq (Group bookkeeping; no DUT semantics here)

  // one sealed frame: {type, payload_words, message_seq, reserved, pw[0..n)}
  function automatic logic [1087:0] mk_frame(input logic [63:0] mtype, input int npw,
                                             input logic [63:0] pw [16]);
    logic [1087:0] f;
    f = '0;
    f[0*64 +: 64] = mtype;
    f[1*64 +: 64] = 64'(npw);
    f[2*64 +: 64] = 64'(seq);
    f[3*64 +: 64] = 64'd0;
    for (int i = 0; i < npw; i++) f[(CN_HEADER_WORDS + i)*64 +: 64] = pw[i];
    return f;
  endfunction

  // the identity payload shared by the sealed PROGRAM frames:
  // {program_id, version, package_hash[4], program_epoch, w7}; w7 is the
  // frame's last field (slot / hbm_chunk_len / local_handle).
  function automatic logic [1087:0] mk_prog_frame(input logic [63:0] mtype, input int npw,
                                                  input ident_t id, input logic [63:0] w7);
    logic [63:0] pw [16];
    for (int i = 0; i < 16; i++) pw[i] = 64'd0;
    pw[CN_OFF_PROGRAM_INSTALL_PROGRAM_ID]    = id.pid;
    pw[CN_OFF_PROGRAM_INSTALL_VERSION]       = id.ver;
    for (int w = 0; w < 4; w++)
      pw[CN_OFF_PROGRAM_INSTALL_PACKAGE_HASH + w] = id.pkg[64*w +: 64];
    pw[CN_OFF_PROGRAM_INSTALL_PROGRAM_EPOCH] = id.epoch;
    pw[CN_OFF_PROGRAM_INSTALL_SLOT]          = w7;
    return mk_frame(mtype, npw, pw);
  endfunction

  // deliver one G2T slot; held until the link really takes it (never a
  // one-cycle pulse: a slot lost to backpressure would be a bench fault)
  task automatic send_g2t(input int ch, input logic [4:0] words, input logic [1087:0] frame);
    int snap;
    snap = g2t_fire_cnt[ch];
    @(negedge clk);
    g2t_valid[ch] = 1'b1;
    g2t_words_flat[ch*5 +: 5] = words;
    g2t_frame_flat[ch*1088 +: 1088] = frame;
    seq = seq + 1;
    while (g2t_fire_cnt[ch] == snap) @(negedge clk);
    g2t_valid[ch] = 1'b0;
  endtask

  // ------------------------------------------------------------------
  // install flow (Group side), as program_service.py orders it
  // ------------------------------------------------------------------
  task automatic send_setup(input ident_t id);
    @(negedge clk);
    setup_valid  = 1'b1;
    setup_pid    = id.pid;
    setup_ver    = id.ver;
    setup_epoch  = id.epoch;
    setup_pkg    = id.pkg;
    setup_slot   = id.slot;      // pre-linked slot address
    setup_base   = id.slot;      // SRAM write offset (must equal the slot)
    setup_len    = 64'(TEXT_LEN);
    setup_digest = id.digest;    // trusted expected text digest
    setup_entry  = id.entry;
    @(negedge clk);
    chk(setup_ready, "trusted setup was not accepted (setup_ready_o low)");
    setup_valid  = 1'b0;
  endtask

  task automatic send_install(input ident_t id);
    send_g2t(2, 5'(CN_HEADER_WORDS + CN_WORDS_PROGRAM_INSTALL),
             mk_prog_frame(64'(CN_MSG_PROGRAM_INSTALL), CN_WORDS_PROGRAM_INSTALL, id, id.slot));
  endtask

  // wait for PROGRAM_READ_REQ number `want` (absolute count) and verify it
  // names the pending identity
  task automatic wait_read_req(input ident_t id, input int want, input string tag);
    int guard, w;
    bit ok;
    guard = 0;
    while (prog_cnt[CN_MSG_PROGRAM_READ_REQ] < want) begin
      if (++guard > WAIT_LIMIT) begin
        chk_stop($sformatf("%s: PROGRAM_READ_REQ %0d was not emitted", tag, want));
        return;
      end
      @(posedge clk);
    end
    ok = (rr_words == 5'(CN_HEADER_WORDS + CN_WORDS_PROGRAM_READ_REQ)) &&
         (fw(rr_frame, 0) == 64'(CN_MSG_PROGRAM_READ_REQ)) &&
         (fw(rr_frame, 1) == 64'(CN_WORDS_PROGRAM_READ_REQ)) &&
         (fw(rr_frame, 3) == 64'd0) &&
         (fw(rr_frame, CN_HEADER_WORDS + CN_OFF_PROGRAM_READ_REQ_PROGRAM_ID) == id.pid) &&
         (fw(rr_frame, CN_HEADER_WORDS + CN_OFF_PROGRAM_READ_REQ_VERSION) == id.ver) &&
         (fw(rr_frame, CN_HEADER_WORDS + CN_OFF_PROGRAM_READ_REQ_PROGRAM_EPOCH) == id.epoch);
    for (w = 0; w < 4; w++)
      ok &= (fw(rr_frame, CN_HEADER_WORDS + CN_OFF_PROGRAM_READ_REQ_PACKAGE_HASH + w) ==
             id.pkg[64*w +: 64]);
    chk(ok, $sformatf("%s: READ_REQ does not name the pending identity", tag));
  endtask

  // one READ_RESP frame + its blob slot: `clen` bytes of the backing store
  // (CHUNK <= 64 keeps a chunk inside one 8-word blob slot)
  task automatic send_resp(input ident_t id, input int store_k, input int off, input int clen);
    logic [1087:0] f;
    int nw;
    f = mk_prog_frame(64'(CN_MSG_PROGRAM_READ_RESP), CN_WORDS_PROGRAM_READ_RESP, id, 64'(clen));
    send_g2t(2, 5'(CN_HEADER_WORDS + CN_WORDS_PROGRAM_READ_RESP), f);
    nw = (clen + 7) / 8;
    f = '0;
    for (int b = 0; b < clen; b++)
      f[b*8 +: 8] = store[store_k*STORE_STRIDE + off + b];
    send_g2t(2, 5'(nw), f);
  endtask

  // answer every READ_REQ of one install with the next chunk of the store
  task automatic serve_stream(input ident_t id, input int store_k, input int req0,
                              input string tag);
    int off, clen, nchunk;
    off = 0;
    nchunk = 0;
    while (off < TEXT_LEN) begin
      clen = (TEXT_LEN - off >= CHUNK) ? CHUNK : (TEXT_LEN - off);
      wait_read_req(id, req0 + nchunk + 1, tag);
      send_resp(id, store_k, off, clen);
      off += clen;
      nchunk++;
    end
  endtask

  task automatic expect_install_ack(input ident_t id, input logic [255:0] want,
                                    input int ack0, input string tag);
    int guard, w;
    bit ok;
    guard = 0;
    while (prog_cnt[CN_MSG_PROGRAM_INSTALL_ACK] <= ack0) begin
      if (++guard > WAIT_LIMIT) begin
        chk_stop($sformatf("%s: PROGRAM_INSTALL_ACK was not emitted", tag));
        return;
      end
      @(posedge clk);
    end
    chk((ack_words == 5'(CN_HEADER_WORDS + CN_WORDS_PROGRAM_INSTALL_ACK)) &&
        (fw(ack_frame, 0) == 64'(CN_MSG_PROGRAM_INSTALL_ACK)) &&
        (fw(ack_frame, 1) == 64'(CN_WORDS_PROGRAM_INSTALL_ACK)) &&
        (fw(ack_frame, 3) == 64'd0),
        $sformatf("%s: ACK is not the exact sealed frame shape", tag));
    ok = (fw(ack_frame, CN_HEADER_WORDS + CN_OFF_PROGRAM_INSTALL_ACK_PROGRAM_ID) == id.pid) &&
         (fw(ack_frame, CN_HEADER_WORDS + CN_OFF_PROGRAM_INSTALL_ACK_VERSION) == id.ver) &&
         (fw(ack_frame, CN_HEADER_WORDS + CN_OFF_PROGRAM_INSTALL_ACK_PROGRAM_EPOCH) == id.epoch) &&
         (fw(ack_frame, CN_HEADER_WORDS + CN_OFF_PROGRAM_INSTALL_ACK_INSTALLED_LEN) == 64'(TEXT_LEN));
    for (w = 0; w < 4; w++)
      ok &= (fw(ack_frame, CN_HEADER_WORDS + CN_OFF_PROGRAM_INSTALL_ACK_PACKAGE_HASH + w) ==
             id.pkg[64*w +: 64]) &&
            (fw(ack_frame, CN_HEADER_WORDS + CN_OFF_PROGRAM_INSTALL_ACK_MEASURED_HASH + w) ==
             want[64*w +: 64]);
    chk(ok, $sformatf("%s: ACK identity / installed_len / measured_hash wrong", tag));
    chk(ack_hvalid, $sformatf("%s: no install handle exposed alongside the ACK", tag));
  endtask

  task automatic send_ready(input ident_t id, input logic [63:0] h);
    send_g2t(2, 5'(CN_HEADER_WORDS + CN_WORDS_PROGRAM_READY),
             mk_prog_frame(64'(CN_MSG_PROGRAM_READY), CN_WORDS_PROGRAM_READY, id, h));
  endtask

  // ------------------------------------------------------------------
  // bounded waits / fail-closed expectations
  // ------------------------------------------------------------------
  task automatic wait_idle(input string tag);
    int guard;
    guard = 0;
    while (dut.u_install.state != ST_IDLE) begin
      if (++guard > WAIT_LIMIT) begin
        chk_stop($sformatf("%s: install_service did not return to IDLE", tag));
        return;
      end
      @(posedge clk);
    end
    chk(1, $sformatf("%s: install_service is back in IDLE", tag));
  endtask

  // the service must be quiescent, not merely "in IDLE": receive stream at
  // a frame boundary, nothing owed on T2G, G2T accepting, no repeated pulse.
  task automatic check_idle_quiet(input string tag);
    bit ok;
    ok = 1'b1;
    for (int c = 0; c < QUIET_CYCLES; c++) begin
      @(negedge clk);
      ok &= (dut.u_install.state == ST_IDLE) && (dut.u_install.rx_state == RX_HDR) &&
            !dut.u_install.tx_busy && !dut.u_install.req_out &&
            !dut.u_install.fault_o && g2t_ready[2] && !t2g_valid[2] && !t2g_valid[0];
    end
    chk(ok, $sformatf("%s: service not quiescent in IDLE (rx at a frame boundary, tx drained, G2T accepting, no repeat)", tag));
  endtask

  // the service fault of ONE bad install: pulse #svc0 must be the
  // FC_INVALID_DESCRIPTOR of the ST_HASH digest compare, over the full
  // trusted length, with the measured digest equal to sha256(poisoned text).
  task automatic expect_digest_fault(input int svc0, input logic [255:0] want_meas,
                                     input string tag);
    int guard, k;
    guard = 0;
    while (svc_n <= svc0) begin
      if (++guard > WAIT_LIMIT) begin
        chk_stop($sformatf("%s: install_service raised no fault for the bad-digest install", tag));
        return;
      end
      @(posedge clk);
    end
    if (svc0 >= 16) return;
    k = svc0;
    chk(svc_code[k] == FC_INVALID_DESCRIPTOR,
        $sformatf("%s: install_service fault code is not FC_INVALID_DESCRIPTOR", tag));
    chk(svc_pstate[k] == ST_HASH,
        $sformatf("%s: fault was not raised at the ST_HASH digest compare", tag));
    chk((svc_meas[k] == want_meas) && (want_meas != DIGEST_TEXT),
        $sformatf("%s: measured digest is not sha256 of the pulled (poisoned) bytes", tag));
    chk((svc_trust[k] == DIGEST_TEXT) && (svc_meas[k] != svc_trust[k]),
        $sformatf("%s: measured digest does not disagree with the trusted text digest", tag));
    chk((svc_recvd[k] == 64'(TEXT_LEN)) && (svc_len[k] == 64'(TEXT_LEN)),
        $sformatf("%s: verdict taken before the whole trusted length was pulled", tag));
  endtask

  // the FAULT_REPORT of that fault on the CTRL T2G channel
  task automatic expect_fault_report(input int fr0, input string tag);
    int guard, i;
    bit hold_ok;
    logic [1087:0] hold;
    guard = 0;
    // (a) offered on the CTRL T2G channel
    while (!(t2g_valid[0] && (t2g_t0 == 64'(CN_MSG_FAULT_REPORT)))) begin
      if (++guard > WAIT_LIMIT) begin
        chk_stop($sformatf("%s: no FAULT_REPORT offered on the CTRL T2G channel", tag));
        return;
      end
      @(negedge clk);
    end
    chk(1, $sformatf("%s: FAULT_REPORT offered on the CTRL T2G channel", tag));
    // (b) reliable path: the Group stalls CTRL; the frame holds bit-stable
    hold = t2g_frame_flat[0 +: 1088];
    t2g_ready[0] = 1'b0;
    hold_ok = 1'b1;
    for (i = 0; i < STALL_CYCLES; i++) begin
      @(negedge clk);
      // an endpoint frame may win the CTRL mux during the stall; whenever
      // the report is the selected frame it must be the identical one, and
      // the latch must keep it pending
      hold_ok &= dut.flt_rep_valid;
      if (!dut.ep_t2g_valid[0])
        hold_ok &= t2g_valid[0] && (t2g_frame_flat[0 +: 1088] == hold);
    end
    chk(hold_ok, $sformatf("%s: FAULT_REPORT not held bit-stable through %0d stalled cycles",
                           tag, STALL_CYCLES));
    t2g_ready[0] = 1'b1;
    // (c) fires exactly once
    guard = 0;
    while (fr_cnt <= fr0) begin
      if (++guard > WAIT_LIMIT) begin
        chk_stop($sformatf("%s: FAULT_REPORT did not fire on the CTRL T2G channel", tag));
        return;
      end
      @(posedge clk);
    end
    chk(1, $sformatf("%s: FAULT_REPORT fired on the CTRL T2G channel", tag));
    // (d) frame content
    chk((fr_words == 5'(CN_HEADER_WORDS + CN_WORDS_FAULT_REPORT)) &&
        (fw(fr_frame, 0) == 64'(CN_MSG_FAULT_REPORT)) &&
        (fw(fr_frame, 1) == 64'(CN_WORDS_FAULT_REPORT)) &&
        (fw(fr_frame, 3) == 64'd0),
        $sformatf("%s: FAULT_REPORT is not the exact sealed frame shape", tag));
    chk(fw(fr_frame, CN_HEADER_WORDS + CN_OFF_FAULT_REPORT_CODE) == FC_INVALID_DESCRIPTOR,
        $sformatf("%s: FAULT_REPORT code is not FC_INVALID_DESCRIPTOR", tag));
    chk(fw(fr_frame, CN_HEADER_WORDS + CN_OFF_FAULT_REPORT_SOURCE_ID) == 64'd3,
        $sformatf("%s: FAULT_REPORT source_id is not 3 (install service)", tag));
    chk(fw(fr_frame, CN_HEADER_WORDS + CN_OFF_FAULT_REPORT_SEVERITY) == 64'd2,
        $sformatf("%s: FAULT_REPORT severity is not 2 (tile-scoped)", tag));
    chk(fw(fr_frame, CN_HEADER_WORDS + CN_OFF_FAULT_REPORT_ENGINE_ID) == 64'd3,
        $sformatf("%s: FAULT_REPORT engine_id is not 3", tag));
    chk((fw(fr_frame, CN_HEADER_WORDS + CN_OFF_FAULT_REPORT_TILE_ID) == 64'd0) &&
        (fw(fr_frame, CN_HEADER_WORDS + CN_OFF_FAULT_REPORT_CTX_SLOT) == 64'd0) &&
        (fw(fr_frame, CN_HEADER_WORDS + CN_OFF_FAULT_REPORT_CTX_GENERATION) == 64'd0) &&
        (fw(fr_frame, CN_HEADER_WORDS + CN_OFF_FAULT_REPORT_OP_SEQ) == 64'd0),
        $sformatf("%s: FAULT_REPORT attribution is not the tile-level fallback (tile 0, ctx 0/0, op_seq 0)", tag));
  endtask

  task automatic send_fault_ack(input logic [63:0] tile);
    logic [63:0] pw [16];
    for (int i = 0; i < 16; i++) pw[i] = 64'd0;
    pw[CN_OFF_FAULT_ACK_TILE_ID] = tile;
    send_g2t(0, 5'(CN_HEADER_WORDS + CN_WORDS_FAULT_ACK),
             mk_frame(64'(CN_MSG_FAULT_ACK), CN_WORDS_FAULT_ACK, pw));
  endtask

  // the latched record clears only on an authorized FAULT_ACK (this tile)
  task automatic ack_phase(input string tag);
    int fr0, guard;
    bit ok;
    @(negedge clk);
    chk(dut.flt_rec_valid, $sformatf("%s: fault record is not latched", tag));
    fr0 = fr_cnt;
    send_fault_ack(64'd7);                       // not this tile
    repeat (8) @(negedge clk);
    chk(dut.flt_rec_valid, $sformatf("%s: wrong-tile FAULT_ACK was not ignored", tag));
    chk((fr_cnt == fr0) && !t2g_valid[0], $sformatf("%s: ignored ack re-reported", tag));
    send_fault_ack(64'd0);                       // TILE_ID
    guard = 0;
    while (dut.flt_rec_valid && (guard < WAIT_LIMIT)) begin
      guard++;
      @(negedge clk);
    end
    chk(!dut.flt_rec_valid, $sformatf("%s: matching FAULT_ACK did not clear the record", tag));
    ok = 1'b1;
    for (int c = 0; c < QUIET_CYCLES; c++) begin
      @(negedge clk);
      ok &= !dut.flt_rec_valid && (fr_cnt == fr0) && !t2g_valid[0] && !dut.flt_rep_valid;
    end
    chk(ok, $sformatf("%s: cleared record re-reported", tag));
  endtask

  // ------------------------------------------------------------------
  // phases
  // ------------------------------------------------------------------
  // PROGRAM T2G frames of every type except `excl`
  function automatic int prog_other(input int excl);
    int s;
    s = chan_unk[2];
    for (int t = 0; t < NTYPES; t++) if (t != excl) s += prog_cnt[t];
    return s;
  endfunction

  function automatic int ctrl_other(input int excl);
    int s;
    s = chan_unk[0];
    for (int t = 0; t < NTYPES; t++) if (t != excl) s += ctrl_cnt[t];
    return s;
  endfunction

  localparam int unsigned NCHUNK = (TEXT_LEN + CHUNK - 1) / CHUNK;
  localparam int unsigned COMMIT_BEATS = ((TEXT_LEN + 31) / 32) * 32 / 4;

  // trusted setup -> INSTALL -> chunks -> ACK -> READY: the slot becomes
  // resident and ready; the measured hash equals the trusted digest.
  task automatic positive_phase(input ident_t id, input int store_k, input string tag);
    int svc0, ack0, req0, sidx;
    logic [63:0] beats0, inst0;
    svc0 = svc_n;
    ack0 = prog_cnt[CN_MSG_PROGRAM_INSTALL_ACK];
    req0 = prog_cnt[CN_MSG_PROGRAM_READ_REQ];
    beats0 = dut.u_install.ins_beats_o;
    inst0 = dut.u_install.install_count_o;
    sidx = int'(id.slot) / SLOT_BYTES;
    $display("---- %s: good install into slot %0d ----", tag, sidx);
    send_setup(id);
    store_load(store_k, -1);
    send_install(id);
    serve_stream(id, store_k, req0, tag);
    expect_install_ack(id, id.digest, ack0, tag);
    send_ready(id, ack_handle);
    wait_idle(tag);
    repeat (4) @(negedge clk);
    chk(dut.is_slot_valid[sidx] && dut.is_resident[sidx] && dut.is_ready[sidx],
        $sformatf("%s: slot %0d not valid, resident and ready after READY", tag, sidx));
    chk(slot_ident_is(sidx, id),
        $sformatf("%s: slot %0d launch identity is not the installed program", tag, sidx));
    chk(svc_n == svc0, $sformatf("%s: service fault on the good install", tag));
    chk((dut.u_install.ins_beats_o - beats0) == 64'(COMMIT_BEATS),
        $sformatf("%s: commit did not write ceil(len/line)*line bytes", tag));
    chk((dut.u_install.install_count_o - inst0) == 64'd1,
        $sformatf("%s: install not counted", tag));
    repeat (8) @(negedge clk);
    chk(!handle_valid, $sformatf("%s: handle still exposed after the ACK fired", tag));
    check_idle_quiet(tag);
  endtask

  // trusted setup -> INSTALL -> chunks read from the POISONED store -> the
  // digest fault and its FAULT_REPORT, with nothing published or acked.
  task automatic negative_phase(input ident_t id, input int store_k, input int poison_idx,
                                input logic [255:0] want_meas, input string tag);
    int svc0, fr0, ack0, req0, other0, ctrl_other0, sidx;
    int recv0, hash0, commit0;
    logic [63:0] beats0, inst0, resp0, reqc0;
    svc0 = svc_n;
    fr0 = fr_cnt;
    ack0 = prog_cnt[CN_MSG_PROGRAM_INSTALL_ACK];
    req0 = prog_cnt[CN_MSG_PROGRAM_READ_REQ];
    other0 = prog_other(CN_MSG_PROGRAM_READ_REQ);
    ctrl_other0 = ctrl_other(CN_MSG_FAULT_REPORT);
    beats0 = dut.u_prog_port.install_beats_o;
    inst0 = dut.u_install.install_count_o;
    resp0 = dut.u_install.resp_bytes_o;
    reqc0 = dut.u_install.read_req_count_o;
    recv0 = n_recv;
    hash0 = n_hash;
    commit0 = n_commit;
    sidx = int'(id.slot) / SLOT_BYTES;
    $display("---- %s: bad-digest install into slot %0d (store byte %0d, bit 0 flipped before serving) ----",
             tag, sidx, poison_idx);
    @(negedge clk);
    neg_window = 1'b1;
    send_setup(id);
    store_load(store_k, poison_idx);
    send_install(id);
    serve_stream(id, store_k, req0, tag);
    expect_digest_fault(svc0, want_meas, tag);
    expect_fault_report(fr0, tag);
    @(negedge clk);
    neg_window = 1'b0;
    if (svc_n > svc0)
      chk((n_recv > recv0) && (n_hash > hash0) && (n_commit == commit0),
          $sformatf("%s: service did not go RECV -> HASH with no COMMIT entry", tag));
    chk(prog_cnt[CN_MSG_PROGRAM_INSTALL_ACK] == ack0,
        $sformatf("%s: PROGRAM_INSTALL_ACK emitted for the bad-digest install", tag));
    chk((prog_cnt[CN_MSG_PROGRAM_READ_REQ] == req0 + NCHUNK) &&
        ((dut.u_install.read_req_count_o - reqc0) == 64'(NCHUNK)),
        $sformatf("%s: not exactly one READ_REQ per chunk", tag));
    chk(prog_other(CN_MSG_PROGRAM_READ_REQ) == other0,
        $sformatf("%s: another PROGRAM frame was emitted (READY-like completion / INVALIDATE_ACK)", tag));
    chk((ctrl_other(CN_MSG_FAULT_REPORT) == ctrl_other0) && (fr_cnt == fr0 + 1),
        $sformatf("%s: CTRL T2G did not carry exactly one FAULT_REPORT and nothing else", tag));
    chk(dut.u_prog_port.install_beats_o == beats0,
        $sformatf("%s: bytes were written to the C030 program port", tag));
    chk(dut.u_install.install_count_o == inst0, $sformatf("%s: install counter changed", tag));
    chk((dut.u_install.resp_bytes_o - resp0) == 64'(TEXT_LEN),
        $sformatf("%s: the whole poisoned stream was not pulled", tag));
    chk(dut.is_resident == 2'b01 && dut.is_ready == 2'b01,
        $sformatf("%s: residency bitmaps are not exactly {slot 0 ready, slot 1 free}", tag));
    chk(fatal_code == 32'd0, $sformatf("%s: engine fault converted to the C ABI fatal path", tag));
    check_idle_quiet(tag);
    chk((fr_cnt == fr0 + 1) && !t2g_valid[0],
        $sformatf("%s: FAULT_REPORT was not single-shot", tag));
  endtask

  // the service fault of an INSTALL aimed at a slot that holds a DIFFERENT
  // resident identity: FC_INVALID_DESCRIPTOR raised at the decide stage
  // (the service never leaves IDLE and never pulls a byte).
  task automatic expect_reject_fault(input int svc0, input string tag);
    int guard, k;
    guard = 0;
    while (svc_n <= svc0) begin
      if (++guard > WAIT_LIMIT) begin
        chk_stop($sformatf("%s: install_service raised no fault for the install onto an occupied slot", tag));
        return;
      end
      @(posedge clk);
    end
    if (svc0 >= 16) return;
    k = svc0;
    chk(svc_code[k] == FC_INVALID_DESCRIPTOR,
        $sformatf("%s: occupied-slot reject code is not FC_INVALID_DESCRIPTOR", tag));
    chk(svc_pstate[k] == ST_IDLE,
        $sformatf("%s: install onto an occupied slot was not rejected at the decide stage", tag));
  endtask

  // a bad-digest install aimed at OCCUPIED slot 0: rejected before a byte is
  // pulled; the resident program keeps its residency AND its launch identity.
  task automatic occupied_phase(input ident_t id, input int store_k, input int poison_idx,
                                input string tag);
    int svc0, fr0, ack0, req0, other0, ctrl_other0, recv0;
    logic [63:0] beats0, inst0, resp0;
    svc0 = svc_n;
    fr0 = fr_cnt;
    ack0 = prog_cnt[CN_MSG_PROGRAM_INSTALL_ACK];
    req0 = prog_cnt[CN_MSG_PROGRAM_READ_REQ];
    other0 = prog_other(CN_MSG_PROGRAM_READ_REQ);
    ctrl_other0 = ctrl_other(CN_MSG_FAULT_REPORT);
    beats0 = dut.u_prog_port.install_beats_o;
    inst0 = dut.u_install.install_count_o;
    resp0 = dut.u_install.resp_bytes_o;
    recv0 = n_recv;
    $display("---- %s: bad-digest install onto OCCUPIED slot 0 (the resident program must survive untouched) ----", tag);
    @(negedge clk);
    neg_window = 1'b1;
    occ_window = 1'b1;
    send_setup(id);
    store_load(store_k, poison_idx);
    send_install(id);
    expect_reject_fault(svc0, tag);
    expect_fault_report(fr0, tag);
    @(negedge clk);
    neg_window = 1'b0;
    occ_window = 1'b0;
    chk(n_recv == recv0,
        $sformatf("%s: a byte was pulled for the install onto an occupied slot", tag));
    chk(prog_cnt[CN_MSG_PROGRAM_INSTALL_ACK] == ack0,
        $sformatf("%s: PROGRAM_INSTALL_ACK emitted for the rejected occupied-slot install", tag));
    chk((prog_cnt[CN_MSG_PROGRAM_READ_REQ] == req0) && (dut.u_install.resp_bytes_o == resp0),
        $sformatf("%s: READ_REQ / text bytes appeared for the rejected install", tag));
    chk(prog_other(CN_MSG_PROGRAM_READ_REQ) == other0,
        $sformatf("%s: another PROGRAM frame was emitted", tag));
    chk((ctrl_other(CN_MSG_FAULT_REPORT) == ctrl_other0) && (fr_cnt == fr0 + 1),
        $sformatf("%s: CTRL T2G did not carry exactly one FAULT_REPORT and nothing else", tag));
    chk(dut.u_prog_port.install_beats_o == beats0,
        $sformatf("%s: bytes were written to the C030 program port", tag));
    chk(dut.u_install.install_count_o == inst0,
        $sformatf("%s: install counter changed", tag));
    chk((dut.is_slot_valid == 2'b01) && (dut.is_resident == 2'b01) && (dut.is_ready == 2'b01) &&
        slot_ident_is(0, ID_A) && !dut.ident_valid[1],
        $sformatf("%s: residency / launch identity is not exactly {slot 0 = the installed program, slot 1 free}", tag));
    chk(fatal_code == 32'd0,
        $sformatf("%s: engine fault converted to the C ABI fatal path", tag));
    check_idle_quiet(tag);
    chk((fr_cnt == fr0 + 1) && !t2g_valid[0],
        $sformatf("%s: FAULT_REPORT was not single-shot", tag));
  endtask

  initial begin
    // A: good, slot 0. B, C: bad, slot 1. E: bad, onto occupied slot 0.
    // D: good, slot 1.
    ID_A = mkid(64'h21, 64'd3, 64'h1000, 64'd0,           64'd0, PKG_A, DIGEST_TEXT);
    ID_B = mkid(64'h22, 64'd5, 64'h2000, 64'(SLOT_BYTES), 64'd0, PKG_B, DIGEST_TEXT);
    ID_C = mkid(64'h23, 64'd5, 64'h2000, 64'(SLOT_BYTES), 64'd0, PKG_C, DIGEST_TEXT);
    ID_D = mkid(64'h24, 64'd9, 64'h3000, 64'(SLOT_BYTES), 64'd0, PKG_D, DIGEST_TEXT);
    ID_E = mkid(64'h25, 64'd5, 64'h2000, 64'd0,           64'd0, PKG_E, DIGEST_TEXT);

    repeat (6) @(posedge clk);
    rst_n = 1;
    repeat (10) @(posedge clk);
    @(negedge clk);
    slot1_guard = 1'b1;
    chk((dut.u_install.state == ST_IDLE) && (dut.is_slot_valid == '0) &&
        (dut.is_resident == '0) && (dut.is_ready == '0),
        "reset: service not idle with no residency");

    // ---- P0: quiet ----
    repeat (30) @(posedge clk);
    @(negedge clk);
    chk((svc_n == 0) && (fr_cnt == 0) && !dut.flt_rec_valid && (dut.u_install.state == ST_IDLE),
        "P0: not quiet after reset (fault / FAULT_REPORT / not idle)");
    $display("---- P0: quiet ----");

    // ---- P1 -> N1 -> A1 -> N2 -> A2 -> N3 -> A3 -> P2 ----
    // (phases are gated on bounded-wait stops only: a monitor hit or a field
    // mismatch is a FAIL but the flow keeps exposing later phases)
    positive_phase(ID_A, 0, "P1");
    if (flow_stops == 0) negative_phase(ID_B, 1, 143, DIGEST_B143, "N1");
    if (flow_stops == 0) ack_phase("A1");
    if (flow_stops == 0) negative_phase(ID_C, 2, 0, DIGEST_B000, "N2");
    if (flow_stops == 0) ack_phase("A2");
    if (flow_stops == 0) occupied_phase(ID_E, 4, 71, "N3");
    if (flow_stops == 0) ack_phase("A3");
    if (flow_stops == 0) begin
      slot1_guard = 1'b0;
      positive_phase(ID_D, 3, "P2");
    end
    if (flow_stops == 0)
      chk((dut.is_slot_valid == 2'b11) && (dut.is_resident == 2'b11) && (dut.is_ready == 2'b11) &&
          (dut.u_install.install_count_o == 64'd2) && (svc_n == 3) && (fr_cnt == 3) &&
          slot_ident_is(0, ID_A) && slot_ident_is(1, ID_D) &&
          (chan_total[1] == 0) && (chan_total[3] == 0) && (chan_total[4] == 0),
          "END: final state is not {both slots ready with their installed identities, 2 installs, exactly 3 bad-install faults/reports, EVENT/MEM/DEBUG silent}");
    else
      $display("NOTE: later phases skipped after a bounded wait ran out");

    $display("monitor violations: slot1=%0d beats=%0d handle=%0d stage=%0d lane=%0d latch=%0d gate=%0d occupied=%0d",
             mon_hits[0], mon_hits[1], mon_hits[2], mon_hits[3], mon_hits[4], mon_hits[5],
             mon_hits[6], mon_hits[7]);
    $display("summary: errors=%0d checks=%0d flow_stops=%0d service_faults=%0d fault_reports=%0d installs=%0d posedges=%0d",
             errors, checks, flow_stops, svc_n, fr_cnt, dut.u_install.install_count_o, posedge_count);
    if (errors != 0) $fatal(1, "TB_INSTALL_DIGEST_FAULT_FAIL");
    $display("TB_INSTALL_DIGEST_FAULT_PASS checks=%0d", checks);
    $finish;
  end

  initial begin
    #200_000;
    $display("FAIL: watchdog timeout");
    $fatal(1, "TB_INSTALL_DIGEST_FAULT_FAIL");
  end

  initial begin
    if (CHUNK > 64) $fatal(1, "a chunk must fit one 8-word blob slot");
    if (TEXT_LEN % 8 != 0) $fatal(1, "text length must be a multiple of 8");
    if (DIGEST_TEXT == DIGEST_B143 || DIGEST_TEXT == DIGEST_B000) $fatal(1, "poisoned digests must differ");
  end
endmodule
