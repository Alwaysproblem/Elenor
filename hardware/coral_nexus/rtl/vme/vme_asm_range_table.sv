// Trusted native-entry ASM ranges, outside the PROGRAM wire. C039 authenticates
// text independently; a staged table cannot classify a PC until the complete
// stream and the live slot's full identity, base and length agree.
`timescale 1ns/1ps
module vme_asm_range_table
#(
  parameter int unsigned SLOTS         = 2,
  parameter int unsigned SETUP_SLOTS   = 8,
  parameter int unsigned CONTEXT_COUNT = 2,
  parameter int unsigned N             = 4,
  parameter int unsigned MAX_RANGES    = 8,
  parameter int unsigned SLOT_BYTES     = 4096,
  parameter int unsigned PC_W          = 32,
  parameter int unsigned GEN_W         = 64,
  parameter int unsigned CTX_BITS      = (CONTEXT_COUNT <= 1) ? 1 : $clog2(CONTEXT_COUNT),
  parameter int unsigned SLOT_W        = (SLOTS <= 1) ? 1 : $clog2(SLOTS),
  parameter int unsigned RANGE_W       = (MAX_RANGES <= 1) ? 1 : $clog2(MAX_RANGES + 1)
) (
  input  logic                              clk_i,
  input  logic                              rst_ni,

  // ---- range stream (Cabi P1; identity fields are the install five-tuple) ----
  input  logic                              range_load_valid_i,
  output logic                              range_load_ready_o,
  input  logic [63:0]                       range_load_program_id_i,
  input  logic [63:0]                       range_load_version_i,
  input  logic [255:0]                      range_load_package_hash_i,
  input  logic [63:0]                       range_load_program_epoch_i,
  input  logic [63:0]                       range_load_slot_addr_i,
  input  logic [63:0]                       range_begin_i,
  input  logic [63:0]                       range_end_i,
  input  logic                              range_first_i,
  input  logic                              range_last_i,
  input  logic [31:0]                       range_load_count_i,

  // ---- C039/C040e residency + verified slot identity (same authority as
  //      vme_policy_store; a range table may not outlive its install) ----
  input  logic [SLOTS-1:0]                  is_resident_i,
  input  logic [SLOTS-1:0]                  is_ready_i,
  input  logic [SLOTS-1:0]                  is_slot_valid_i,
  input  logic [SLOTS-1:0]                  slot_ident_valid_i,
  input  logic [SLOTS*64-1:0]               slot_ident_pid_i,
  input  logic [SLOTS*64-1:0]               slot_ident_ver_i,
  input  logic [SLOTS*256-1:0]              slot_ident_hash_i,
  input  logic [SLOTS*64-1:0]               slot_ident_epoch_i,
  input  logic [SLOTS*64-1:0]               slot_ident_addr_i,
  // text placement of each installed slot (C039 trusted setup: text_base/len)
  input  logic [SLOTS*64-1:0]               slot_text_base_i,
  input  logic [SLOTS*64-1:0]               slot_text_len_i,

  // ---- per-lane classification: real PC + owner Context + active slot ----
  input  logic [N-1:0]                      query_valid_i,
  input  logic [N-1:0][PC_W-1:0]            query_pc_i,
  input  logic [N-1:0][CTX_BITS-1:0]        query_ctx_i,
  input  logic [N-1:0][GEN_W-1:0]           query_ctx_gen_i,
  input  logic [CONTEXT_COUNT-1:0]          query_slot_valid_i,
  input  logic [CONTEXT_COUNT-1:0][SLOT_W-1:0] query_slot_i,
  input  logic [CONTEXT_COUNT-1:0][GEN_W-1:0] query_live_gen_i,
  output logic [N-1:0]                      in_block_o,
  output logic [N-1:0]                      range_missing_o,

  // ---- observability ----
  output logic [SLOTS-1:0]                  range_active_o,
  output logic [SLOTS-1:0][RANGE_W-1:0]     range_count_o,
  output logic                              load_fault_o,
  output logic [7:0]                        load_fault_code_o,
  output logic                              busy_o
);

  typedef struct packed {
    logic [63:0] pid, ver;
    logic [255:0] hash;
    logic [63:0] epoch, addr;
  } identity_t;
  typedef enum logic [1:0] {EMPTY, FILLING, SEALED, ACTIVE} state_t;
  typedef struct packed {logic [PC_W-1:0] lo, hi;} interval_t;
  localparam int unsigned SETUP_W = SETUP_SLOTS <= 1 ? 1 : $clog2(SETUP_SLOTS);
  localparam logic [63:0] SLOT_EXTENT = 64'(SLOT_BYTES);
  localparam logic [7:0] F_SEQUENCE = 1, F_IDENTITY = 2, F_RANGE = 3, F_COUNT = 4;

  state_t state_q[SETUP_SLOTS];
  identity_t key_q[SETUP_SLOTS], incoming;
  interval_t ranges_q[SETUP_SLOTS][MAX_RANGES];
  logic [RANGE_W-1:0] count_q[SETUP_SLOTS];
  logic [SETUP_W-1:0] writer_q;
  logic writing_q;
  logic [31:0] total_q;
  logic [SETUP_SLOTS-1:0] matched;
  logic [SLOTS-1:0][SETUP_W-1:0] selected;
  int free_idx;
  logic duplicate;
  logic [7:0] fault;

  assign incoming = '{pid:range_load_program_id_i, ver:range_load_version_i,
                      hash:range_load_package_hash_i, epoch:range_load_program_epoch_i,
                      addr:range_load_slot_addr_i};
  always_comb begin
    matched = '0;
    selected = '0;
    range_active_o = '0;
    range_count_o = '0;
    for (int s = 0; s < SLOTS; s++) begin
      identity_t live;
      live = '{pid:slot_ident_pid_i[s*64 +: 64], ver:slot_ident_ver_i[s*64 +: 64],
               hash:slot_ident_hash_i[s*256 +: 256], epoch:slot_ident_epoch_i[s*64 +: 64],
               addr:slot_ident_addr_i[s*64 +: 64]};
      for (int r = 0; r < SETUP_SLOTS; r++) begin
        if ((state_q[r] inside {SEALED, ACTIVE}) && key_q[r] == live &&
            is_resident_i[s] && is_ready_i[s] && is_slot_valid_i[s] && slot_ident_valid_i[s] &&
            live.addr == 64'(s)*SLOT_BYTES && slot_text_base_i[s*64 +: 64] == live.addr &&
            slot_text_len_i[s*64 +: 64] <= SLOT_EXTENT &&
            64'(ranges_q[r][int'(count_q[r])-1].hi) <= slot_text_len_i[s*64 +: 64]) begin
          matched[r] = 1'b1;
          selected[s] = SETUP_W'(r);
          range_active_o[s] = 1'b1;
          range_count_o[s] = count_q[r];
        end
      end
    end
  end

  always_comb begin
    in_block_o = '0;
    range_missing_o = query_valid_i;
    for (int i = 0; i < N; i++) begin
      int c, s, r;
      logic [63:0] base, off;
      c = int'(query_ctx_i[i]);
      s = int'(query_slot_i[c]);
      r = int'(selected[s]);
      base = slot_text_base_i[s*64 +: 64];
      off = 64'(query_pc_i[i]) - base;
      if (query_valid_i[i] && c < CONTEXT_COUNT && s < SLOTS &&
          query_ctx_gen_i[i] == query_live_gen_i[c] && query_slot_valid_i[c] &&
          range_active_o[s] && query_pc_i[i][1:0] == 0 &&
          off < slot_text_len_i[s*64 +: 64]) begin
        range_missing_o[i] = 1'b0;
        for (int k = 0; k < MAX_RANGES; k++)
          if (k < count_q[r] && off >= 64'(ranges_q[r][k].lo) && off < 64'(ranges_q[r][k].hi))
            in_block_o[i] = 1'b1;
      end
    end
  end

  always_comb begin
    free_idx = -1;
    duplicate = 1'b0;
    for (int r = 0; r < SETUP_SLOTS; r++) begin
      if (state_q[r] == EMPTY && free_idx == -1) free_idx = r;
      if (state_q[r] != EMPTY && key_q[r] == incoming) duplicate = 1'b1;
    end
    fault = '0;
    if (range_first_i == writing_q)
      fault = F_SEQUENCE;
    else if (incoming.addr % SLOT_EXTENT != 0 || incoming.addr / SLOT_EXTENT >= 64'(SLOTS) ||
             (range_first_i ? duplicate : key_q[writer_q] != incoming))
      fault = F_IDENTITY;
    else if (range_load_count_i == 0 || range_load_count_i > MAX_RANGES ||
             (!range_first_i && total_q != range_load_count_i) ||
             range_last_i != (range_load_count_i == (range_first_i ? 1 : int'(count_q[writer_q])+1)))
      fault = F_COUNT;
    else if (range_begin_i[1:0] != 0 || range_end_i[1:0] != 0 ||
             range_begin_i >= range_end_i || range_end_i > SLOT_EXTENT ||
             (!range_first_i && range_begin_i < 64'(ranges_q[writer_q][int'(count_q[writer_q])-1].hi)))
      fault = F_RANGE;
    range_load_ready_o = !range_first_i || free_idx >= 0 || fault != 0;
  end
  assign busy_o = writing_q;

  always_ff @(posedge clk_i or negedge rst_ni) begin
    if (!rst_ni) begin
      writing_q <= 1'b0;
      writer_q <= '0;
      total_q <= '0;
      load_fault_o <= 1'b0;
      load_fault_code_o <= '0;
      for (int r = 0; r < SETUP_SLOTS; r++) state_q[r] <= EMPTY;
    end else begin
      load_fault_o <= 1'b0;
      for (int r = 0; r < SETUP_SLOTS; r++) begin
        if (state_q[r] == ACTIVE && !matched[r]) state_q[r] <= EMPTY;
        if (state_q[r] == SEALED && matched[r]) state_q[r] <= ACTIVE;
      end
      if (range_load_valid_i && range_load_ready_o) begin
        if (fault != 0) begin
          load_fault_o <= 1'b1;
          load_fault_code_o <= fault;
          if (writing_q) state_q[writer_q] <= EMPTY;
          writing_q <= 1'b0;
        end else begin
          int r, k;
          r = range_first_i ? free_idx : int'(writer_q);
          k = range_first_i ? 0 : int'(count_q[r]);
          if (range_first_i) begin
            key_q[r] <= incoming;
            writer_q <= SETUP_W'(r);
            total_q <= range_load_count_i;
          end
          ranges_q[r][k] <= '{lo:PC_W'(range_begin_i), hi:PC_W'(range_end_i)};
          count_q[r] <= RANGE_W'(k + 1);
          state_q[r] <= range_last_i ? SEALED : FILLING;
          writing_q <= !range_last_i;
        end
      end
    end
  end
endmodule
