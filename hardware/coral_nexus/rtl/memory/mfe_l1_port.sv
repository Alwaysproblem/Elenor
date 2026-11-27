// mfe_l1_port.sv — C040d: MFE local leg on the REAL shared L1 SPM bank.
//
// Scope (G2_scalar.md #c040d): the adapter between the C032 MFE engine's
// frozen local port (mfe_local_req_t / mfe_local_rsp_t in c032_mfe_pkg) and
// the second, non-scalar SPM requester port that lsu_mslot exposes per
// Context. The engine no longer owns any local memory: every local byte it
// moves is a byte of the one l1_bank instance inside lsu_mslot, i.e. the
// same physical bytes the scalar LSU loads and stores (stripes, validity
// bits, partition protection and holder tracking are all the bank's).
//
// What this module does and never does:
//   * Frame placement (mfe_frame_t) is installed per Context by the
//     Frame/ledger owner: live Context and arena generations (the ledger's
//     full words), the Frame's reserved bytes, its stripe bytes and its
//     per-bank SPM byte base. Nothing here guesses an address.
//   * Validation before any bank side effect, in this order: the request's
//     FULL-WIDTH ctx_slot must name this Tile's port before it is used as an
//     index; a placement must be installed and both generations must match;
//     the byte range [local_offset, +length) must lie inside the reserved
//     bytes with 1 <= length <= LINE_BYTES. A violation is a fault response
//     (status SPM_STS_PLACEMENT / SPM_STS_RANGE) and touches no bank.
//   * A valid request is split at stripe boundaries into real C029 compound
//     segments (bank, bank address, byte length) and run through the actual
//     l1_bank acquire / write-beat / read-beat / finish interface of its
//     Context port. A bank reject is a fault response (bank codes 1..5 are
//     range/partition, 6 is a resource fault).
//   * A read copies exactly the requested bytes whose STORED validity bit is
//     set. If any requested byte was never written the response is
//     SPM_STS_UNINITIALIZED with data = 0: unwritten bytes are never invented.
//   * The response is presented only after the real release: every write
//     beat fired and the bank reported completion, every read beat consumed,
//     and the explicit finish with the holder generation captured at accept
//     was acknowledged. Response valid and payload are held stable under
//     backpressure.
//   * At most one request is outstanding: local_req_ready_o is low from the
//     accept edge until the response handshake, so every accepted request
//     gets exactly one response and a cancelled engine caller can never
//     overwrite a buffered reply.
//
// The MFE wire-segment transaction id is the transport identity echoed by the
// response. Private transport storage (64-bit txn / holder generation) is
// not a silicon identity width claim. Assert marker: C040_ASSERT.
`timescale 1ns/1ps

module mfe_l1_port
  import c029_params_pkg::*;
  import c031_lsu_pkg::*;
  import c032_mfe_pkg::mfe_local_req_t;
  import c032_mfe_pkg::mfe_local_rsp_t;
#(
  parameter int CONTEXT_COUNT = C2_CONTEXTS
) (
  input logic clk,
  input logic rst_n,

  // MFE engine side (frozen records; one outstanding request).
  input  logic local_req_valid_i,
  output logic local_req_ready_o,
  input  mfe_local_req_t local_req_i,
  output logic local_rsp_valid_o,
  input  logic local_rsp_ready_i,
  output mfe_local_rsp_t local_rsp_o,

  // Per-Context Frame placement install (trusted). Accepted only while no
  // request is outstanding, and an install owns its cycle (no request
  // accept that cycle); placement_reject_o pulses the cycle after a
  // refused install (Context out of range, no idle port, or a zero stripe).
  input  logic placement_valid_i,
  output logic placement_ready_o,
  output logic placement_reject_o,
  input  logic [31:0] placement_context_i,
  input  mfe_frame_t placement_i,

  // Shared-bank second-requester ports of lsu_mslot (one per Context).
  output spm_request_t  spm_req_o [CONTEXT_COUNT],
  input  spm_response_t spm_rsp_i [CONTEXT_COUNT],

  // Conservation/attribution of the engine-side handshake.
  output logic [63:0] accepted_o,   // local requests accepted
  output logic [63:0] terminal_o,   // responses consumed
  output logic [63:0] fault_o,      // responses with status != SPM_STS_COMPLETE
  output logic [63:0] stale_o,      // generation/Context placement mismatches
  output logic invariant_error_o
);

  // ----------------------------------------------------------- geometry
  localparam int unsigned MAX_SEG = BANK_COUNT;
  localparam int unsigned SEG_IDX_W = (MAX_SEG <= 1) ? 1 : $clog2(MAX_SEG);
  localparam int unsigned WORDS_PER_BANK = BANK_BYTES / DATA_BYTES;
  localparam int unsigned BEAT_IDX_W = (WORDS_PER_BANK <= 1) ? 1 : $clog2(WORDS_PER_BANK);
  localparam logic [2:0] S_IDLE = 3'd0, S_ACQ = 3'd1, S_WDATA = 3'd2,
    S_RDATA = 3'd3, S_FIN = 3'd4, S_RSP = 3'd5;

  initial begin : shape_checks
    assert (CONTEXT_COUNT == C1_CONTEXTS || CONTEXT_COUNT == C2_CONTEXTS)
      else $fatal(1, "C040_ASSERT mfe_l1_port unsupported Context count");
    assert (LINE_BYTES <= 256)
      else $fatal(1, "C040_ASSERT mfe_l1_port piece offsets fit r_seg_off");
  end

  // ------------------------------------------------------------ helpers
  // Segment math mirrors l1_bank's int-domain helpers.
  function automatic int unsigned seg_beats(input logic [ADDR_W-1:0] adr,
                                            input logic [SPM_LEN_W-1:0] len);
    seg_beats = ((int'(adr) % DATA_BYTES) + int'(len) + DATA_BYTES - 1) / DATA_BYTES;
  endfunction

  // Byte enables of beat k of a segment: bytes inside [adr, adr+len) only.
  function automatic logic [DATA_BYTES-1:0] beat_en(input logic [ADDR_W-1:0] adr,
                                                    input logic [SPM_LEN_W-1:0] len,
                                                    input int unsigned k);
    int unsigned nb;
    int unsigned last_off;
    beat_en = '1;
    nb = seg_beats(adr, len);
    last_off = ((int'(adr) % DATA_BYTES) + int'(len) - 1) % DATA_BYTES;
    if (k == 0) begin
      for (int b = 0; b < DATA_BYTES; b++) begin
        if (b < (int'(adr) % DATA_BYTES)) beat_en[b] = 1'b0;
      end
    end
    if (k == nb - 1) begin
      for (int b = 0; b < DATA_BYTES; b++) begin
        if (b > last_off) beat_en[b] = 1'b0;
      end
    end
  endfunction

  // Write beat payload of beat k of a segment: access byte
  // (poff + bank byte - seg_adr) lands in the lane of its DATA_BYTES word.
  function automatic logic [DATA_BYTES*8-1:0] wbeat_data(
      input logic [LINE_BYTES*8-1:0] wdata, input int unsigned len,
      input logic [ADDR_W-1:0] seg_adr, input logic [7:0] poff,
      input int unsigned k);
    int unsigned word_base;
    int off;
    wbeat_data = '0;
    word_base = ((int'(seg_adr) / DATA_BYTES) + k) * DATA_BYTES;
    for (int b = 0; b < DATA_BYTES; b++) begin
      off = int'(word_base + int'(b)) - int'(seg_adr) + int'(poff);
      if (off >= 0 && off < int'(len)) begin
        wbeat_data[8*b +: 8] = wdata[8*off +: 8];
      end
    end
  endfunction

  // Bank request faults 1..5 (shape/len0/overflow/reserved/cache window) are
  // address-range class; holder generation exhaustion is a resource fault.
  function automatic logic [3:0] bank_rej_map(input logic [2:0] code);
    bank_rej_map = (int'(code) <= 5) ? SPM_STS_RANGE : SPM_STS_MEMORY;
  endfunction

  // A live placement must be addressable: a zero stripe would divide by zero.
  function automatic logic frame_bad(input mfe_frame_t f);
    frame_bad = f.valid && (f.stripe_bytes == '0);
  endfunction

  // ------------------------------------------------------------ request
  logic [2:0] state;
  logic [31:0] r_txn;      // MFE wire-segment transaction id (echoed)
  logic [31:0] r_cx;       // validated Context index of the bank port
  logic [31:0] r_len;      // request length in bytes (1..LINE_BYTES)
  logic r_write;
  logic [63:0] r_hgen;     // holder generation captured at bank accept
  logic r_held;            // this request holds its bank port (until release)
  logic [SPM_SEG_CNT_W-1:0] r_segcnt;
  logic [MAX_SEG-1:0][BANK_W-1:0] r_seg_bank;
  logic [MAX_SEG-1:0][ADDR_W-1:0] r_seg_addr;
  logic [MAX_SEG-1:0][SPM_LEN_W-1:0] r_seg_len;
  logic [MAX_SEG-1:0][7:0] r_seg_off;  // first byte of the piece in the request
  logic [SEG_IDX_W-1:0] r_wseg, r_rseg;
  logic [BEAT_IDX_W-1:0] r_wbeat, r_rbeat;
  logic [LINE_BYTES*8-1:0] r_data;
  logic [LINE_BYTES-1:0] r_got;        // requested bytes with stored validity
  logic [3:0] r_status;
  logic [63:0] acc, term, faults, stale;
  logic inv_q;

  // ------------------------------------------------------ frame table
  logic f_valid [CONTEXT_COUNT];
  logic [63:0] f_ctxgen [CONTEXT_COUNT];
  logic [63:0] f_arenagen [CONTEXT_COUNT];
  logic [31:0] f_reserved [CONTEXT_COUNT];
  logic [31:0] f_stripe [CONTEXT_COUNT];
  logic [BANK_COUNT-1:0][31:0] f_base [CONTEXT_COUNT];

  // ----------------------------------------------------- port decoding
  logic [CONTEXT_COUNT-1:0] port_sel;
  logic bank_live;
  always_comb begin : port_decode
    bank_live = (state != S_IDLE) && (state != S_RSP);
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      port_sel[c] = bank_live && (r_cx == 32'(c));
    end
  end

  logic [DATA_BYTES*8-1:0] wbeat;
  always_comb begin : wbeat_decode
    wbeat = '0;
    if (state == S_WDATA) begin
      wbeat = wbeat_data(r_data, int'(r_len), r_seg_addr[r_wseg], r_seg_off[r_wseg],
                         int'(r_wbeat));
    end
  end

  always_comb begin : req_drive
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      spm_req_o[c].valid = port_sel[c] && (state == S_ACQ);
      spm_req_o[c].write = port_sel[c] && r_write;
      spm_req_o[c].txn_id = port_sel[c] ? {32'b0, r_txn} : '0;
      spm_req_o[c].seg_count = port_sel[c] ? r_segcnt : '0;
      spm_req_o[c].seg_bank = port_sel[c] ? r_seg_bank : '0;
      spm_req_o[c].seg_addr = port_sel[c] ? r_seg_addr : '0;
      spm_req_o[c].seg_len = port_sel[c] ? r_seg_len : '0;
      spm_req_o[c].wvalid = port_sel[c] && (state == S_WDATA);
      spm_req_o[c].wdata = port_sel[c] ? wbeat : '0;
      spm_req_o[c].rready = port_sel[c] && (state == S_RDATA);
      spm_req_o[c].fvalid = port_sel[c] && (state == S_FIN);
      spm_req_o[c].fin_generation = port_sel[c] ? r_hgen : '0;
    end
  end

  // Response of the one selected port (all other ports read as zero).
  spm_response_t pr;
  always_comb begin : rsp_select
    pr = '0;
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      if (port_sel[c]) pr = spm_rsp_i[c];
    end
  end

  always_comb begin : engine_side
    local_rsp_valid_o = (state == S_RSP);
    local_req_ready_o = (state == S_IDLE) && !placement_valid_i;
    placement_ready_o = (state == S_IDLE);
    local_rsp_o.txn_id = r_txn;
    local_rsp_o.status = r_status;
    local_rsp_o.data = (r_status == SPM_STS_COMPLETE) ? r_data : '0;
    accepted_o = acc;
    terminal_o = term;
    fault_o = faults;
    stale_o = stale;
    invariant_error_o = inv_q;
  end

  // Requested-byte mask of the current read.
  logic [LINE_BYTES-1:0] got_full;
  always_comb begin : got_mask
    // r_len is 1..LINE_BYTES for a live read (0 only at reset).
    got_full = (r_len == '0) ? '0 : ('1 >> (LINE_BYTES - int'(r_len)));
  end

  // -------------------------------------------------------- invariants
  logic beat_bad, release_bad, conserve_bad;
  always_comb begin : invariants
    // Every read beat offered to the selected port fires (rready is high in
    // S_RDATA) and must name this request's holder.
    beat_bad = (state == S_RDATA) && pr.rvalid && (pr.rdata_txn != {32'b0, r_txn});
    // A response is presented only after the bank released the holder.
    release_bad = (state == S_RSP) && r_held;
    // accepted - terminal == one outstanding request or none.
    conserve_bad = (acc - term) != (64'(state != S_IDLE));
    assert (!beat_bad)
      else $error("C040_ASSERT mfe_l1_port read_beat_txn_match");
    assert (!release_bad)
      else $error("C040_ASSERT mfe_l1_port response_only_after_release");
    assert (!conserve_bad)
      else $error("C040_ASSERT mfe_l1_port response_conservation: acc=%0d term=%0d state=%0d",
                  acc, term, state);
  end

  always_ff @(posedge clk) begin : sticky
    if (!rst_n) begin
      inv_q <= 1'b0;
    end else begin
      inv_q <= inv_q || beat_bad || release_bad || conserve_bad;
    end
  end

  // ---------------------------------------------------- sequential core
  always_ff @(posedge clk) begin : main
    // Block locals (validation and split scratch).
    int cx, cxi;
    int unsigned rem, p, piece, si, pi, row, run, beats;
    logic [63:0] a64;
    logic [DATA_BYTES-1:0] be;
    logic [LINE_BYTES-1:0] got_d;
    int off;
    logic [3:0] sts;

    if (!rst_n) begin
      state <= S_IDLE;
      r_txn <= '0;
      r_cx <= '0;
      r_len <= '0;
      r_write <= 1'b0;
      r_hgen <= '0;
      r_held <= 1'b0;
      r_segcnt <= '0;
      r_seg_bank <= '0;
      r_seg_addr <= '0;
      r_seg_len <= '0;
      r_seg_off <= '0;
      r_wseg <= '0;
      r_wbeat <= '0;
      r_rseg <= '0;
      r_rbeat <= '0;
      r_data <= '0;
      r_got <= '0;
      r_status <= SPM_STS_COMPLETE;
      acc <= '0;
      term <= '0;
      faults <= '0;
      stale <= '0;
      placement_reject_o <= 1'b0;
      for (int c = 0; c < CONTEXT_COUNT; c++) begin
        f_valid[c] <= 1'b0;
        f_ctxgen[c] <= '0;
        f_arenagen[c] <= '0;
        f_reserved[c] <= '0;
        f_stripe[c] <= '0;
        f_base[c] <= '0;
      end
    end else begin
      // ---------------- placement install (full-width Context first)
      placement_reject_o <= 1'b0;
      if (placement_valid_i) begin
        if (!placement_ready_o || (placement_context_i >= 32'(CONTEXT_COUNT))
            || frame_bad(placement_i)) begin
          placement_reject_o <= 1'b1;
        end else begin
          cx = int'(placement_context_i);
          f_valid[cx] <= placement_i.valid;
          f_ctxgen[cx] <= placement_i.ctx_generation;
          f_arenagen[cx] <= placement_i.arena_generation;
          f_reserved[cx] <= placement_i.reserved_bytes;
          f_stripe[cx] <= placement_i.stripe_bytes;
          f_base[cx] <= placement_i.spm_base;
        end
      end

      case (state)
        S_IDLE: begin
          if (local_req_valid_i && !placement_valid_i) begin  // ready: idle, no install
            acc <= acc + 64'd1;
            r_txn <= local_req_i.txn_id;
            r_len <= local_req_i.length;
            r_write <= local_req_i.write;
            r_cx <= '0;
            r_held <= 1'b0;
            r_got <= '0;
            r_data <= local_req_i.write ? local_req_i.data : '0;
            sts = SPM_STS_COMPLETE;
            // Full-width Context identity before any index.
            cx = -1;
            for (int c = 0; c < CONTEXT_COUNT; c++) begin
              if (32'(c) == local_req_i.ctx_slot) cx = int'(c);
            end
            cxi = (cx < 0) ? 0 : cx;
            if (cx < 0 || !f_valid[cxi]
                || (f_ctxgen[cxi] != {32'b0, local_req_i.ctx_generation})
                || (f_arenagen[cxi] != {32'b0, local_req_i.arena_generation})) begin
              sts = SPM_STS_PLACEMENT;
              stale <= stale + 64'd1;
            end else if ((local_req_i.length == 32'd0)
                         || (local_req_i.length > 32'(LINE_BYTES))
                         || (({32'b0, local_req_i.local_offset}
                              + {32'b0, local_req_i.length})
                             > {32'b0, f_reserved[cxi]})) begin
              sts = SPM_STS_RANGE;
            end else begin
              // Stripe split in placement byte order (address order).
              p = unsigned'(local_req_i.local_offset);
              rem = unsigned'(local_req_i.length);
              piece = 0;
              r_seg_bank <= '0;
              r_seg_addr <= '0;
              r_seg_len <= '0;
              r_seg_off <= '0;
              while (rem > 0 && piece < MAX_SEG) begin
                si = p / unsigned'(f_stripe[cxi]);
                pi = p % unsigned'(f_stripe[cxi]);
                row = si / unsigned'(BANK_COUNT);
                run = unsigned'(f_stripe[cxi]) - pi;
                if (run > rem) run = rem;
                a64 = {32'b0, f_base[cxi][BANK_W'(si % unsigned'(BANK_COUNT))]}
                      + 64'(row) * 64'(unsigned'(f_stripe[cxi])) + 64'(pi);
                if ((a64 + 64'(run)) > 64'(BANK_BYTES)) begin
                  sts = SPM_STS_RANGE;  // beyond the physical bank: never issued
                end else begin
                  r_seg_bank[SEG_IDX_W'(piece)] <= BANK_W'(si % unsigned'(BANK_COUNT));
                  r_seg_addr[SEG_IDX_W'(piece)] <= a64[ADDR_W-1:0];
                  r_seg_len[SEG_IDX_W'(piece)] <= SPM_LEN_W'(run);
                  r_seg_off[SEG_IDX_W'(piece)] <= 8'(p - unsigned'(local_req_i.local_offset));
                end
                p = p + run;
                rem = rem - run;
                piece = piece + 1;
              end
              if (rem > 0) sts = SPM_STS_RANGE;  // more pieces than one compound request
              r_segcnt <= SPM_SEG_CNT_W'(piece);
              r_cx <= 32'(cx);
            end
            r_status <= sts;
            state <= (sts == SPM_STS_COMPLETE) ? S_ACQ : S_RSP;
            if (sts != SPM_STS_COMPLETE) faults <= faults + 64'd1;
          end
        end

        S_ACQ: begin
          if (pr.ready) begin
            r_hgen <= pr.generation;
            r_held <= 1'b1;
            r_wseg <= '0;
            r_wbeat <= '0;
            r_rseg <= '0;
            r_rbeat <= '0;
            state <= r_write ? S_WDATA : S_RDATA;
          end else if (pr.reject) begin
            r_status <= bank_rej_map(pr.reject_code);
            faults <= faults + 64'd1;
            state <= S_RSP;  // the bank accepted nothing: no holder, no finish
          end
        end

        S_WDATA: begin
          if (pr.wready) begin
            beats = seg_beats(r_seg_addr[r_wseg], r_seg_len[r_wseg]);
            if (int'(r_wbeat) == int'(beats) - 1) begin
              r_wbeat <= '0;
              if (int'(r_wseg) != int'(r_segcnt) - 1)
                r_wseg <= r_wseg + SEG_IDX_W'(1);
            end else begin
              r_wbeat <= r_wbeat + BEAT_IDX_W'(1);
            end
          end
          if (pr.done && (pr.done_txn == {32'b0, r_txn})) state <= S_FIN;
        end

        S_RDATA: begin
          if (pr.rvalid) begin  // rready is high: this beat fires
            be = beat_en(r_seg_addr[r_rseg], r_seg_len[r_rseg], int'(r_rbeat));
            got_d = r_got;
            for (int b = 0; b < DATA_BYTES; b++) begin
              if (be[b]) begin
                off = (((int'(r_seg_addr[r_rseg]) / DATA_BYTES) + int'(r_rbeat))
                       * DATA_BYTES + int'(b))
                      - int'(r_seg_addr[r_rseg]) + int'(r_seg_off[r_rseg]);
                if (off >= 0 && off < int'(r_len)) begin
                  // Stored per-byte validity gates the got mask; only valid
                  // bytes are ever copied.
                  got_d[off] = pr.rben[b];
                  if (pr.rben[b]) r_data[8*off +: 8] <= pr.rdata[8*b +: 8];
                end
              end
            end
            r_got <= got_d;
            beats = seg_beats(r_seg_addr[r_rseg], r_seg_len[r_rseg]);
            if (int'(r_rbeat) == int'(beats) - 1) begin
              r_rbeat <= '0;
              if (int'(r_rseg) != int'(r_segcnt) - 1)
                r_rseg <= r_rseg + SEG_IDX_W'(1);
            end else begin
              r_rbeat <= r_rbeat + BEAT_IDX_W'(1);
            end
          end
          if (pr.done && (pr.done_txn == {32'b0, r_txn})) state <= S_FIN;
        end

        S_FIN: begin
          if (pr.fin_ack) begin
            r_held <= 1'b0;
            if (r_write) begin
              r_data <= '0;
              r_status <= SPM_STS_COMPLETE;
            end else if (r_got == got_full) begin
              r_status <= SPM_STS_COMPLETE;
            end else begin
              r_status <= SPM_STS_UNINITIALIZED;
              r_data <= '0;  // never invented bytes
              faults <= faults + 64'd1;
            end
            state <= S_RSP;
          end else if (pr.fin_rej) begin
            // lsu_mslot/l1_bank reject a finish only on a generation or
            // completion fault; both are integration faults, never a success.
            r_held <= 1'b0;
            r_status <= SPM_STS_MEMORY;
            faults <= faults + 64'd1;
            state <= S_RSP;
          end
        end

        S_RSP: begin
          if (local_rsp_ready_i) begin
            term <= term + 64'd1;
            state <= S_IDLE;
          end
        end

        default: state <= S_IDLE;
      endcase
    end
  end

endmodule
