// tb_vec_dbus_bridge.sv — C048 directed bench for vec_dbus_bridge.sv over
// the REAL lsu_mslot/l1_bank (no shadow RAM, no injected data).
//
// Scenario map:
//   V0  reset, window installs (two Contexts share one global base but map to
//       different physical SPM bytes; a second ctx0 window aliases the first).
//   V1  32B vector store + load round trip, exact bytes; the ready is
//       several cycles after the beat (real bank, not a fixed next-cycle
//       response) and rdata arrives on the following cycle.
//   V2  partial byte masks: only masked bytes change; unmasked bytes keep the
//       previous real bank content (never rewritten).
//   V3  never-written byte in a requested mask -> ERR_UNINITIALIZED, rdata 0,
//       no memory change.
//   V4  scalar LSU and vector bridge share the same physical bytes: a scalar
//       store is visible to a vector load and a vector store to a scalar load.
//   V5  (C2) identical global address under two owners maps to each
//       Context's own window bytes: ownership comes from the beat, never the
//       address.
//   V6  (C2) same-slot generation change: old-generation beat faults
//       ERR_OWNER without side effect; the new generation succeeds.
//   V7  cross-stripe 32B row with a 16-piece alternating mask (4 bank
//       compounds) writes exactly the masked bytes.
//   V8  decode faults: unaligned row, outside all windows, write to RO,
//       cached window on the vector path: ERR_RANGE / ERR_PERMISSION, rdata 0,
//       no side effect.
//   V9  (C2) cancel of a pending ctx0 store while the bank port is held: the
//       cancelled store has no side effect, ctx0 drains, and ctx1's exact
//       store/load are unaffected.
//   V10 a gate close after the first bank compound of an accepted 32B
//       multi-compound vector store (16-piece mask -> 4 compounds) must not
//       strand it: the remaining compounds drain under the closed gate and
//       the store stays byte-exact (C013: the gate never blocks completion
//       of an accepted external write).
//   V11/V12 sticky cancellation and races with an accepted compound/response.
//   V13 same versus disjoint bank: hold an actual peer SPM reservation. The
//       vector bridge admits one beat in either case, not one per Context.
//
// Prints C048_PASS tb_vec_dbus_bridge only when every check passed.
`timescale 1ns/1ps

module tb_vec_dbus_bridge
  import c029_params_pkg::*;
  import c031_lsu_pkg::*;
#(
  parameter int CONTEXT_COUNT = C2_CONTEXTS
);

  localparam int unsigned USER0 = SYSTEM_RESERVED_BYTES;

  logic clk;
  logic rst_n;

  // lsu_mslot scalar ports (used only to create real contention and to prove
  // the shared physical bytes; the vector path owns every checked access).
  logic [CONTEXT_COUNT-1:0] req_valid_i, req_ready_o;
  request_t req_i [CONTEXT_COUNT];
  logic [CONTEXT_COUNT-1:0] rsp_valid_o, rsp_ready_i;
  completion_t rsp_o [CONTEXT_COUNT];
  logic [CONTEXT_COUNT-1:0] cancel_i;
  logic [15:0] cancel_generation_i [CONTEXT_COUNT];
  logic config_valid_i, config_ready_o, config_reject_o;
  logic [31:0] config_context_i;
  logic [15:0] config_generation_i;
  window_t config_windows_i [SLOT_COUNT];
  logic issue_enable_i;
  cache_port_request_t cp_i;
  cache_port_response_t cp_o;
  logic cache_quiescent_i;
  logic profile_valid_i;
  logic [$clog2(PROFILE_COUNT)-1:0] profile_index_i;
  logic [31:0] profile_generation_i;
  logic profile_ack_o, profile_reject_o;
  logic [$clog2(PROFILE_COUNT)-1:0] bank_profile_o;
  logic [CONTEXT_COUNT-1:0] cache_req_valid_o, cache_req_ready_i;
  cache_request_t cache_req_o [CONTEXT_COUNT];
  logic [CONTEXT_COUNT-1:0] cache_rsp_valid_i, cache_rsp_ready_o;
  cache_response_t cache_rsp_i [CONTEXT_COUNT];
  logic [31:0] outstanding_o [CONTEXT_COUNT];
  logic [63:0] accepted_o [CONTEXT_COUNT], terminal_o [CONTEXT_COUNT];
  logic [63:0] wait_bank_o [CONTEXT_COUNT], wait_mshr_o [CONTEXT_COUNT];
  logic [63:0] stale_o [CONTEXT_COUNT];
  logic [BANK_COUNT-1:0] bank_busy_o;
  logic invariant_error_o;
  spm_request_t spm_req_i [CONTEXT_COUNT];
  spm_response_t spm_rsp_o [CONTEXT_COUNT];
  logic [CONTEXT_COUNT-1:0] inv_valid_i, inv_ready_o;
  logic [CONTEXT_COUNT-1:0][BANK_W-1:0] inv_bank_i;
  logic [CONTEXT_COUNT-1:0][ADDR_W-1:0] inv_addr_i;
  logic [CONTEXT_COUNT-1:0][SPM_LEN_W-1:0] inv_len_i;
  logic [CONTEXT_COUNT-1:0] inv_ack_o, inv_rej_o;
  logic [CONTEXT_COUNT-1:0][2:0] inv_rej_code_o;
  logic [63:0] spm_accepted_o [CONTEXT_COUNT], spm_terminal_o [CONTEXT_COUNT];

  // Vector channel.
  logic [CONTEXT_COUNT-1:0] vec_req_valid_i, vec_req_ready_o;
  vec_request_t vec_req_i [CONTEXT_COUNT];
  logic [CONTEXT_COUNT-1:0] vec_rsp_valid_o, vec_rsp_ready_i;
  vec_response_t vec_rsp_o [CONTEXT_COUNT];
  logic [63:0] vec_accepted_o [CONTEXT_COUNT], vec_terminal_o [CONTEXT_COUNT];
  logic [63:0] vec_fault_o [CONTEXT_COUNT];
  logic [CONTEXT_COUNT-1:0] vec_busy_o;

  // Core vector DBus.
  logic vdbus_valid, vdbus_ready, vdbus_write;
  logic [31:0] vdbus_pc, vdbus_addr, vdbus_wmask;
  logic [5:0] vdbus_size;
  logic [255:0] vdbus_wdata, vdbus_rdata;
  owner_t vdbus_owner;

  // Bridge control/observation.
  logic [CONTEXT_COUNT-1:0] br_cancel, br_outstanding, br_drain;
  logic [CONTEXT_COUNT-1:0] br_err_valid, br_err_ready;
  logic [3:0] br_err_code [CONTEXT_COUNT];
  owner_t br_err_owner [CONTEXT_COUNT];
  logic [63:0] br_accepted [CONTEXT_COUNT], br_completed [CONTEXT_COUNT],
    br_cancelled [CONTEXT_COUNT], br_fault [CONTEXT_COUNT];
  logic br_invariant_error;

  lsu_mslot #(
    .CONTEXT_COUNT (CONTEXT_COUNT),
    .WINDOW_COUNT  (SLOT_COUNT)
  ) dut (
    .clk               (clk),
    .rst_n             (rst_n),
    .req_valid_i       (req_valid_i),
    .req_ready_o       (req_ready_o),
    .req_i             (req_i),
    .rsp_valid_o       (rsp_valid_o),
    .rsp_ready_i       (rsp_ready_i),
    .rsp_o             (rsp_o),
    .cancel_i          (cancel_i),
    .cancel_generation_i (cancel_generation_i),
    .config_valid_i    (config_valid_i),
    .config_ready_o    (config_ready_o),
    .config_reject_o   (config_reject_o),
    .config_context_i  (config_context_i),
    .config_generation_i (config_generation_i),
    .config_windows_i  (config_windows_i),
    .issue_enable_i    (issue_enable_i),
    .cp_i              (cp_i),
    .cp_o              (cp_o),
    .cache_quiescent_i (cache_quiescent_i),
    .profile_valid_i   (profile_valid_i),
    .profile_index_i   (profile_index_i),
    .profile_generation_i (profile_generation_i),
    .profile_ack_o     (profile_ack_o),
    .profile_reject_o  (profile_reject_o),
    .bank_profile_o    (bank_profile_o),
    .cache_req_valid_o (cache_req_valid_o),
    .cache_req_ready_i (cache_req_ready_i),
    .cache_req_o       (cache_req_o),
    .cache_rsp_valid_i (cache_rsp_valid_i),
    .cache_rsp_ready_o (cache_rsp_ready_o),
    .cache_rsp_i       (cache_rsp_i),
    .spm_req_i         (spm_req_i),
    .spm_rsp_o         (spm_rsp_o),
    .vec_req_valid_i   (vec_req_valid_i),
    .vec_req_ready_o   (vec_req_ready_o),
    .vec_req_i         (vec_req_i),
    .vec_rsp_valid_o   (vec_rsp_valid_o),
    .vec_rsp_ready_i   (vec_rsp_ready_i),
    .vec_rsp_o         (vec_rsp_o),
    .vec_accepted_o    (vec_accepted_o),
    .vec_terminal_o    (vec_terminal_o),
    .vec_fault_o       (vec_fault_o),
    .vec_busy_o        (vec_busy_o),
    .inv_valid_i       (inv_valid_i),
    .inv_ready_o       (inv_ready_o),
    .inv_bank_i        (inv_bank_i),
    .inv_addr_i        (inv_addr_i),
    .inv_len_i         (inv_len_i),
    .inv_ack_o         (inv_ack_o),
    .inv_rej_o         (inv_rej_o),
    .inv_rej_code_o    (inv_rej_code_o),
    .spm_accepted_o    (spm_accepted_o),
    .spm_terminal_o    (spm_terminal_o),
    .outstanding_o     (outstanding_o),
    .accepted_o        (accepted_o),
    .terminal_o        (terminal_o),
    .wait_bank_o       (wait_bank_o),
    .wait_mshr_o       (wait_mshr_o),
    .stale_o           (stale_o),
    .bank_busy_o       (bank_busy_o),
    .invariant_error_o (invariant_error_o)
  );

  vec_dbus_bridge #(
    .CONTEXT_COUNT (CONTEXT_COUNT)
  ) bridge (
    .clk               (clk),
    .rst_n             (rst_n),
    .vdbus_valid_i     (vdbus_valid),
    .vdbus_ready_o     (vdbus_ready),
    .vdbus_write_i     (vdbus_write),
    .vdbus_pc_i        (vdbus_pc),
    .vdbus_addr_i      (vdbus_addr),
    .vdbus_size_i      (vdbus_size),
    .vdbus_wdata_i     (vdbus_wdata),
    .vdbus_wmask_i     (vdbus_wmask),
    .vdbus_owner_i     (vdbus_owner),
    .vdbus_rdata_o     (vdbus_rdata),
    .vec_valid_o       (vec_req_valid_i),
    .vec_ready_i       (vec_req_ready_o),
    .vec_req_o         (vec_req_i),
    .vec_rsp_valid_i   (vec_rsp_valid_o),
    .vec_rsp_ready_o   (vec_rsp_ready_i),
    .vec_rsp_i         (vec_rsp_o),
    .cancel_i          (br_cancel),
    .outstanding_o     (br_outstanding),
    .drain_o           (br_drain),
    .err_valid_o       (br_err_valid),
    .err_ready_i       (br_err_ready),
    .err_code_o        (br_err_code),
    .err_owner_o       (br_err_owner),
    .accepted_o        (br_accepted),
    .completed_o       (br_completed),
    .cancelled_o       (br_cancelled),
    .fault_o           (br_fault),
    .invariant_error_o (br_invariant_error)
  );

  always #5 clk = ~clk;

  int errors;
  int checks;
  initial begin
    #4_000_000;
    $error("C048_ASSERT tb_vec_dbus_bridge progress: timeout");
    $display("C048_FAIL tb_vec_dbus_bridge timeout");
    $fatal(1);
  end

  // -------------------------------------------------------------- helpers
  task automatic check_bit(input logic got, input logic exp, input string what);
    begin
      checks = checks + 1;
      if (got !== exp) begin
        errors = errors + 1;
        $error("C048_ASSERT tb_vec_dbus_bridge %s: got %0b expected %0b", what, got, exp);
      end
    end
  endtask

  task automatic check_val(input logic [31:0] got, input logic [31:0] exp,
                           input string what);
    begin
      checks = checks + 1;
      if (got !== exp) begin
        errors = errors + 1;
        $error("C048_ASSERT tb_vec_dbus_bridge %s: got 0x%0h expected 0x%0h",
               what, got, exp);
      end
    end
  endtask

  task automatic check_val64(input logic [63:0] got, input logic [63:0] exp,
                             input string what);
    begin
      checks = checks + 1;
      if (got !== exp) begin
        errors = errors + 1;
        $error("C048_ASSERT tb_vec_dbus_bridge %s: got 0x%0h expected 0x%0h",
               what, got, exp);
      end
    end
  endtask

  task automatic check_byte(input logic [255:0] row, input int b,
                            input logic [7:0] exp, input string what);
    begin
      checks = checks + 1;
      if (row[8*b +: 8] !== exp) begin
        errors = errors + 1;
        $error("C048_ASSERT tb_vec_dbus_bridge %s byte %0d: got 0x%0h expected 0x%0h",
               what, b, row[8*b +: 8], exp);
      end
    end
  endtask

  task automatic win_set(input int idx, input logic valid, input logic rd_,
                         input logic wr_, input logic cached,
                         input logic [31:0] base, input logic [31:0] size,
                         input logic [31:0] spm, input logic [31:0] stripe);
    begin
      config_windows_i[idx].valid = valid;
      config_windows_i[idx].readable = rd_;
      config_windows_i[idx].writable = wr_;
      config_windows_i[idx].cached = cached;
      config_windows_i[idx].base = base;
      config_windows_i[idx].size = size;
      config_windows_i[idx].spm_base = spm;
      config_windows_i[idx].stripe_bytes = stripe;
      config_windows_i[idx].binding_id = 0;
      config_windows_i[idx].binding_generation = 0;
      config_windows_i[idx].binding_offset = 0;
      config_windows_i[idx].arena_generation = 0;
      config_windows_i[idx].scope_epoch = 0;
    end
  endtask

  task automatic cfg_install(input int c, input logic [15:0] gen,
                             input int stripe0, input int mode,
                             input string what);
    // mode 0: ctx0 normal (alias window); mode 1: ctx1; mode 2: ctx0 stripe
    // override; mode 3: ctx0 RO + cached extras.
    begin
      @(negedge clk);
      for (int w = 0; w < SLOT_COUNT; w++)
        win_set(w, 0, 0, 0, 0, 0, 0, 0, 1);
      if (mode == 0) begin
        win_set(0, 1, 1, 1, 0, 32'h0001_0000, 32'h1000, 32'(USER0), 64);
        win_set(1, 1, 1, 1, 0, 32'h0002_0000, 32'h1000, 32'(USER0), 64);
      end else if (mode == 1) begin
        win_set(0, 1, 1, 1, 0, 32'h0001_0000, 32'h1000, 32'(USER0 + 8192), 64);
      end else if (mode == 2) begin
        win_set(0, 1, 1, 1, 0, 32'h0001_0000, 32'h1000, 32'(USER0), 32'(stripe0));
      end else begin
        win_set(0, 1, 1, 1, 0, 32'h0001_0000, 32'h1000, 32'(USER0), 32'(stripe0));
        win_set(2, 1, 1, 0, 0, 32'h0003_0000, 32'h1000, 32'(USER0 + 4096), 64);
        win_set(3, 1, 1, 0, 1, 32'h0004_0000, 32'h1000, 0, 64);
      end
      config_valid_i = 1;
      config_context_i = 32'(c);
      config_generation_i = gen;
      @(negedge clk);
      config_valid_i = 0;
      checks = checks + 1;
      if (config_reject_o) begin
        errors = errors + 1;
        $error("C048_ASSERT tb_vec_dbus_bridge %s: config rejected", what);
      end
      @(negedge clk);
    end
  endtask

  function automatic request_t mk_req(input int c, input logic [15:0] gen,
                                      input logic [31:0] seq_,
                                      input logic [31:0] addr,
                                      input logic [31:0] data,
                                      input logic wr);
    request_t r;
    r.owner.ctx_slot = 32'(c);
    r.owner.ctx_generation = gen;
    r.owner.owner_op_seq = seq_;
    r.owner.subop_id = 8'd0;
    r.pc = 32'h0000_1000 + seq_;
    r.address = addr;
    r.data = data;
    r.rd = 5'd1;
    r.byte_count = 3'd4;
    r.write = wr;
    r.unsigned_load = 1'b1;
    r.float_reg = 1'b0;
    r.fence = 1'b0;
    return r;
  endfunction

  // Launch one scalar request (does not wait for its completion).
  task automatic scalar_launch(input int c, input logic [15:0] gen,
                               input logic [31:0] seq_, input logic [31:0] addr,
                               input logic [31:0] data, input logic wr);
    begin
      @(negedge clk);
      req_valid_i[c] = 1'b1;
      req_i[c] = mk_req(c, gen, seq_, addr, data, wr);
      while (!req_ready_o[c]) @(negedge clk);
      @(negedge clk);
      req_valid_i[c] = 1'b0;
    end
  endtask

  task automatic set_cancel(input int c, input logic [15:0] gen,
                            input logic val);
    begin
      @(negedge clk);
      cancel_i[c] = val;
      cancel_generation_i[c] = gen;
      br_cancel[c] = val;
    end
  endtask

  // Launch and consume one scalar request; returns the loaded word / status.
  task automatic scalar_do(input int c, input logic [15:0] gen,
                           input logic [31:0] seq_, input logic [31:0] addr,
                           input logic [31:0] data, input logic wr,
                           output logic [31:0] rdata,
                           output logic [1:0] final_state, input string what);
    begin
      scalar_launch(c, gen, seq_, addr, data, wr);
      while (!rsp_valid_o[c]) @(negedge clk);
      rdata = rsp_o[c].data;
      final_state = rsp_o[c].final_state;
      checks = checks + 1;
      if (final_state !== COMPLETED) begin
        errors = errors + 1;
        $error("C048_ASSERT tb_vec_dbus_bridge %s: scalar final %0d", what, final_state);
      end
      rsp_ready_i[c] = 1'b1;
      @(negedge clk);
      rsp_ready_i[c] = 1'b0;
    end
  endtask

  // Drive one vector DBus beat exactly like the Core: stable until ready,
  // data sampled after the ready cycle.
  task automatic vec_beat(input int c, input logic [15:0] gen,
                          input logic [31:0] seq_, input logic wr,
                          input logic [31:0] addr, input logic [31:0] mask,
                          input logic [255:0] wdata,
                          output logic [255:0] rdata, output int cycles);
    int n;
    begin
      @(negedge clk);
      vdbus_valid = 1'b1;
      vdbus_write = wr;
      vdbus_pc = 32'h0000_2000 + seq_;
      vdbus_addr = addr;
      vdbus_size = 6'd32;
      vdbus_wmask = mask;
      vdbus_wdata = wdata;
      vdbus_owner.ctx_slot = 32'(c);
      vdbus_owner.ctx_generation = gen;
      vdbus_owner.owner_op_seq = seq_;
      vdbus_owner.subop_id = 8'd0;
      n = 0;
      @(negedge clk);
      while (!vdbus_ready) begin
        n = n + 1;
        if (n > 2000) begin
          errors = errors + 1;
          $error("C048_ASSERT tb_vec_dbus_bridge beat timeout c=%0d addr=%h", c, addr);
          n = 0;
        end
        @(negedge clk);
      end
      cycles = n;
      rdata = vdbus_rdata;
      @(negedge clk);
      vdbus_valid = 1'b0;
    end
  endtask

  task automatic err_consume(input int c, input logic exp_valid,
                             input logic [3:0] exp_code, input string what);
    begin
      checks = checks + 1;
      if (br_err_valid[c] !== exp_valid) begin
        errors = errors + 1;
        $error("C048_ASSERT tb_vec_dbus_bridge %s: err_valid %0b expected %0b",
               what, br_err_valid[c], exp_valid);
      end
      if (exp_valid) begin
        checks = checks + 1;
        if (br_err_code[c] !== exp_code) begin
          errors = errors + 1;
          $error("C048_ASSERT tb_vec_dbus_bridge %s: err_code %0d expected %0d",
                 what, br_err_code[c], exp_code);
        end
        @(negedge clk);
        br_err_ready[c] = 1'b1;
        @(negedge clk);
        br_err_ready[c] = 1'b0;
        checks = checks + 1;
        if (br_err_valid[c]) begin
          errors = errors + 1;
          $error("C048_ASSERT tb_vec_dbus_bridge %s: err not consumed", what);
        end
      end
    end
  endtask

  function automatic logic [255:0] ramp(input logic [7:0] seed);
    logic [255:0] v;
    for (int b = 0; b < 32; b++) v[8*b +: 8] = seed + 8'(b);
    return v;
  endfunction

  // The competitor drives the same SPM port as an MFE client. It owns an
  // unrelated byte range even when the two clients use the same bank.
  task automatic bank_pressure(input bit same);
    logic [63:0] generation;
    logic [255:0] result, payload;
    int launch, grant, returned, release_edge, denied, duration;
    launch = -1;
    grant = -1;
    returned = -1;
    release_edge = -1;
    denied = 0;
    payload = ramp(same ? 8'h72 : 8'h91);
    @(negedge clk);
    spm_req_i[0] = '0;
    spm_req_i[0].valid = 1;
    spm_req_i[0].write = 1;
    spm_req_i[0].txn_id = same ? 64'd100 : 64'd101;
    spm_req_i[0].seg_count = 1;
    spm_req_i[0].seg_bank[0] = BANK_W'(!same);
    spm_req_i[0].seg_addr[0] = ADDR_W'(USER0 + 4096);
    spm_req_i[0].seg_len[0] = SPM_LEN_W'(DATA_BYTES);
    spm_req_i[0].wdata = ~payload;
    @(posedge clk);
    check_bit(spm_rsp_o[0].ready, 1, "V13 SPM claim");
    generation = spm_rsp_o[0].generation;
    @(negedge clk);
    spm_req_i[0].valid = 0;
    spm_req_i[0].fin_generation = generation;
    vdbus_valid = 1;
    vdbus_pc = 32'h2204;
    vdbus_write = 1;
    vdbus_addr = 32'h0001_0000;
    vdbus_size = 6'd32;
    vdbus_wmask = '1;
    vdbus_wdata = payload;
    vdbus_owner = '{ctx_slot:32'd1, ctx_generation:16'd2, owner_op_seq:32'd50, subop_id:8'd0};
    for (int t = 0; t < 48; t++) begin
      spm_req_i[0].wvalid = t == 16;
      spm_req_i[0].fvalid = t == 17;
      @(posedge clk);
      if (t == 16) check_bit(spm_rsp_o[0].wready, 1, "V13 peer data");
      if (t == 17) check_bit(spm_rsp_o[0].done, 1, "V13 peer terminal");
      if (spm_rsp_o[0].fin_ack) release_edge = t;
      if (vec_req_valid_i[1] && vec_req_ready_o[1]) begin
        check_bit(launch == -1, 1, "V13 duplicate W4 launch");
        launch = t;
      end
      if (dut.vec_on[1]) begin
        check_bit(dut.ubank.req_mask[1] == BANK_COUNT'(1), 1, "V13 vector bank zero");
        if (dut.breq_ready[1]) begin
          check_bit(grant == -1, 1, "V13 duplicate bank grant");
          grant = t;
        end else begin
          check_bit(same && bank_busy_o[0], 1, "V13 unblocked bank refused");
          denied++;
        end
      end
      if (vdbus_valid && vdbus_ready) returned = t;
      @(negedge clk);
      if (returned >= 0) vdbus_valid = 0;
    end
    spm_req_i[0] = '0;
    check_bit(launch >= 0 && launch < release_edge && launch < grant && grant < returned,
              1, "V13 W4 and Core handshakes");
    if (same) check_bit(denied > 0 && grant >= release_edge, 1, "V13 busy bank bypass");
    else check_bit(denied == 0 && returned < release_edge, 1, "V13 independent bank serialized");
    check_val64(spm_accepted_o[0], spm_terminal_o[0], "V13 peer credit closed");
    check_val64(vec_accepted_o[1], vec_terminal_o[1], "V13 vector credit closed");
    $display("T037_BANK same=%0d launch=%0d grant=%0d denied=%0d ready=%0d peer_ack=%0d",
             same, launch, grant, denied, returned, release_edge);
    vec_beat(1, 16'd2, 32'd51, 0, 32'h0001_0000, '1, '0, result, duration);
    check_bit(result == payload, 1, "V13 private bank data");
  endtask

  // ---------------------------------------------------------------- test
  logic [255:0] row_a, row_b, got;
  logic [31:0] sd;
  logic [1:0] sf;
  int lat_plain, lat_hold, lat_cancel;
  int n, m;

  initial begin
    clk = 1'b0;
    rst_n = 1'b0;
    errors = 0;
    checks = 0;
    req_valid_i = '0;
    rsp_ready_i = '0;
    cancel_i = '0;
    br_cancel = '0;
    br_err_ready = '0;
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      req_i[c] = '0;
      cancel_generation_i[c] = '0;
      spm_req_i[c] = '0;
      inv_valid_i[c] = 1'b0;
      inv_bank_i[c] = '0;
      inv_addr_i[c] = '0;
      inv_len_i[c] = '0;
    end
    config_valid_i = 1'b0;
    config_context_i = '0;
    config_generation_i = '0;
    issue_enable_i = 1'b1;
    cp_i = '0;
    cache_quiescent_i = 1'b1;
    profile_valid_i = 1'b0;
    profile_index_i = '0;
    profile_generation_i = '0;
    cache_req_ready_i = '1;
    cache_rsp_valid_i = '0;
    for (int c = 0; c < CONTEXT_COUNT; c++) cache_rsp_i[c] = '0;
    vdbus_valid = 1'b0;
    vdbus_write = 1'b0;
    vdbus_pc = '0;
    vdbus_addr = '0;
    vdbus_size = '0;
    vdbus_wdata = '0;
    vdbus_wmask = '0;
    vdbus_owner = '0;
    for (int w = 0; w < SLOT_COUNT; w++) win_set(w, 0, 0, 0, 0, 0, 0, 0, 1);
    repeat (4) @(negedge clk);
    rst_n = 1'b1;
    repeat (2) @(negedge clk);

    // V0: install windows.
    cfg_install(0, 16'd1, 0, 0, "V0 ctx0 windows");
    if (CONTEXT_COUNT > 1) cfg_install(1, 16'd1, 0, 1, "V0 ctx1 window");

    // ---------------------------------------------------------------- V1
    row_a = ramp(8'h20);
    vec_beat(0, 16'd1, 32'd1, 1'b1, 32'h0001_0040, 32'hFFFF_FFFF,
             row_a, got, lat_plain);
    checks = checks + 1;
    if (lat_plain < 3) begin
      errors = errors + 1;
      $error("C048_ASSERT tb_vec_dbus_bridge V1 ready not delayed (%0d)", lat_plain);
    end
    vec_beat(0, 16'd1, 32'd2, 1'b0, 32'h0001_0040, 32'hFFFF_FFFF,
             256'd0, got, lat_plain);
    for (int b = 0; b < 32; b++) check_byte(got, b, row_a[8*b +: 8], "V1 round trip");
    check_val64(br_accepted[0], 64'd2, "V1 accepted");
    check_val64(br_completed[0], 64'd2, "V1 completed");
    check_bit(br_drain[0], 1'b1, "V1 drain");

    // Alias window 1 reads the same physical bytes.
    vec_beat(0, 16'd1, 32'd3, 1'b0, 32'h0002_0040, 32'hFFFF_FFFF,
             256'd0, got, lat_plain);
    for (int b = 0; b < 32; b++) check_byte(got, b, row_a[8*b +: 8], "V1 alias window");

    // ---------------------------------------------------------------- V2
    row_b = ramp(8'hA0);
    vec_beat(0, 16'd1, 32'd4, 1'b1, 32'h0001_0040, 32'h0000_00FF,
             row_b, got, lat_plain);
    vec_beat(0, 16'd1, 32'd5, 1'b1, 32'h0001_0040, 32'hFF00_0000,
             row_b, got, lat_plain);
    vec_beat(0, 16'd1, 32'd6, 1'b0, 32'h0001_0040, 32'hFFFF_FFFF,
             256'd0, got, lat_plain);
    for (int b = 0; b < 8; b++) check_byte(got, b, row_b[8*b +: 8], "V2 low mask");
    for (int b = 8; b < 24; b++) check_byte(got, b, row_a[8*b +: 8], "V2 untouched mid");
    for (int b = 24; b < 32; b++) check_byte(got, b, row_b[8*b +: 8], "V2 high mask");

    // ---------------------------------------------------------------- V3
    vec_beat(0, 16'd1, 32'd7, 1'b0, 32'h0001_0080, 32'hFFFF_FFFF,
             256'd0, got, lat_plain);
    check_bit(got == 256'd0, 1'b1, "V3 fault data zero");
    err_consume(0, 1'b1, ERR_UNINITIALIZED, "V3 uninitialized");
    check_val64(br_fault[0], 64'd1, "V3 fault count");

    // ---------------------------------------------------------------- V4
    scalar_do(0, 16'd1, 32'd8, 32'h0001_0050, 32'hDEAD_BEEF, 1'b1,
              sd, sf, "V4 scalar store");
    vec_beat(0, 16'd1, 32'd9, 1'b0, 32'h0001_0040, 32'hFFFF_FFFF,
             256'd0, got, lat_plain);
    check_byte(got, 32'd16, 8'hEF, "V4 scalar visible to vector 0");
    check_byte(got, 32'd19, 8'hDE, "V4 scalar visible to vector 3");
    vec_beat(0, 16'd1, 32'd10, 1'b1, 32'h0001_0040, 32'h0000_00F0,
             row_b, got, lat_plain);
    scalar_do(0, 16'd1, 32'd11, 32'h0001_0044, 32'd0, 1'b0,
              sd, sf, "V4 scalar load");
    check_val(sd, {row_b[8*7 +: 8], row_b[8*6 +: 8], row_b[8*5 +: 8],
                   row_b[8*4 +: 8]}, "V4 vector visible to scalar");

    // ---------------------------------------------------------------- V5
    if (CONTEXT_COUNT > 1) begin
      row_a = ramp(8'h30);
      row_b = ramp(8'hC0);
      vec_beat(0, 16'd1, 32'd12, 1'b1, 32'h0001_0040, 32'hFFFF_FFFF,
               row_a, got, lat_plain);
      vec_beat(1, 16'd1, 32'd13, 1'b1, 32'h0001_0040, 32'hFFFF_FFFF,
               row_b, got, lat_plain);
      vec_beat(0, 16'd1, 32'd14, 1'b0, 32'h0001_0040, 32'hFFFF_FFFF,
               256'd0, got, lat_plain);
      for (int b = 0; b < 32; b++) check_byte(got, b, row_a[8*b +: 8], "V5 ctx0 owner");
      vec_beat(1, 16'd1, 32'd15, 1'b0, 32'h0001_0040, 32'hFFFF_FFFF,
               256'd0, got, lat_plain);
      for (int b = 0; b < 32; b++) check_byte(got, b, row_b[8*b +: 8], "V5 ctx1 owner");
    end

    // ---------------------------------------------------------------- V6
    if (CONTEXT_COUNT > 1) begin
      // Quiesce ctx1 then install generation 2.
      while (!br_drain[1]) @(negedge clk);
      cfg_install(1, 16'd2, 0, 1, "V6 ctx1 gen2");
      vec_beat(1, 16'd1, 32'd16, 1'b1, 32'h0001_0040, 32'hFFFF_FFFF,
               256'd0, got, lat_plain);
      check_bit(got == 256'd0, 1'b1, "V6 stale gen data zero");
      err_consume(1, 1'b1, ERR_OWNER, "V6 stale generation");
      vec_beat(1, 16'd2, 32'd17, 1'b0, 32'h0001_0040, 32'hFFFF_FFFF,
               256'd0, got, lat_plain);
      for (int b = 0; b < 32; b++) check_byte(got, b, row_b[8*b +: 8],
                                              "V6 new generation unchanged");
      vec_beat(1, 16'd2, 32'd18, 1'b1, 32'h0001_0040, 32'hFFFF_FFFF,
               row_a, got, lat_plain);
      vec_beat(1, 16'd2, 32'd19, 1'b0, 32'h0001_0040, 32'hFFFF_FFFF,
               256'd0, got, lat_plain);
      for (int b = 0; b < 32; b++) check_byte(got, b, row_a[8*b +: 8],
                                              "V6 new generation round trip");
    end

    // ---------------------------------------------------------------- V7
    cfg_install(0, 16'd1, 16, 2, "V7 ctx0 stripe16");
    row_a = ramp(8'h11);
    row_b = ramp(8'h80);
    vec_beat(0, 16'd1, 32'd20, 1'b1, 32'h0001_0100, 32'hFFFF_FFFF,
             row_a, got, lat_plain);
    // 16 single-byte pieces over two 16-byte stripes -> 4 bank compounds.
    vec_beat(0, 16'd1, 32'd21, 1'b1, 32'h0001_0100, 32'h5555_5555,
             row_b, got, lat_plain);
    vec_beat(0, 16'd1, 32'd22, 1'b0, 32'h0001_0100, 32'hFFFF_FFFF,
             256'd0, got, lat_plain);
    for (int b = 0; b < 32; b++) begin
      if (b % 2 == 0) check_byte(got, b, row_b[8*b +: 8], "V7 even masked");
      else check_byte(got, b, row_a[8*b +: 8], "V7 odd untouched");
    end

    // ---------------------------------------------------------------- V8
    cfg_install(0, 16'd1, 64, 3, "V8 ctx0 faults");
    vec_beat(0, 16'd1, 32'd23, 1'b1, 32'h0001_0041, 32'h0000_0001,
             256'd0, got, lat_plain);
    err_consume(0, 1'b1, ERR_RANGE, "V8 unaligned row");
    vec_beat(0, 16'd1, 32'd24, 1'b1, 32'h0009_0000, 32'hFFFF_FFFF,
             256'd0, got, lat_plain);
    err_consume(0, 1'b1, ERR_RANGE, "V8 outside windows");
    vec_beat(0, 16'd1, 32'd25, 1'b1, 32'h0003_0040, 32'hFFFF_FFFF,
             256'd0, got, lat_plain);
    err_consume(0, 1'b1, ERR_PERMISSION, "V8 write to RO");
    vec_beat(0, 16'd1, 32'd26, 1'b0, 32'h0004_0040, 32'hFFFF_FFFF,
             256'd0, got, lat_plain);
    err_consume(0, 1'b1, ERR_PERMISSION, "V8 cached vector leg refused");

    // Out-of-range owner slot: the beat cannot name any Context channel.
    // It gets a defensive zero completion plus the slot-0 error sideband.
    vec_beat(5, 16'd1, 32'd90, 1'b0, 32'h0001_0040, 32'hFFFF_FFFF,
             256'd0, got, lat_plain);
    check_bit(got == 256'd0, 1'b1, "V8b out-of-range owner data zero");
    err_consume(0, 1'b1, ERR_OWNER, "V8b out-of-range owner");

    // A beat with an empty byte mask can never be a real read (the Core's
    // reqValid requires a starting cell): it must fault, never complete
    // silently with zero data.
    vec_beat(0, 16'd1, 32'd91, 1'b0, 32'h0001_0040, 32'h0000_0000,
             256'd0, got, lat_plain);
    check_bit(got == 256'd0, 1'b1, "V8c empty mask data zero");
    err_consume(0, 1'b1, ERR_RANGE, "V8c empty mask fault");

    // ---------------------------------------------------------------- V9
    if (CONTEXT_COUNT > 1) begin
      while (!br_drain[0]) @(negedge clk);
      cfg_install(0, 16'd1, 64, 0, "V9 ctx0 restore");
      row_a = ramp(8'h11);
      row_b = ramp(8'hE0);
      vec_beat(0, 16'd1, 32'd27, 1'b1, 32'h0001_0140, 32'hFFFF_FFFF,
               row_a, got, lat_plain);
      // Gate bank launches so the vector request is accepted by the lsu
      // engine but can never reach the bank; cancel then settles it with no
      // side effect (the store must leave the old bytes untouched).
      issue_enable_i = 1'b0;
      @(negedge clk);
      vdbus_valid = 1'b1;
      vdbus_write = 1'b1;
      vdbus_pc = 32'h0000_2000;
      vdbus_addr = 32'h0001_0140;
      vdbus_size = 6'd32;
      vdbus_wmask = 32'hFFFF_FFFF;
      vdbus_wdata = row_b;
      vdbus_owner.ctx_slot = 32'd0;
      vdbus_owner.ctx_generation = 16'd1;
      vdbus_owner.owner_op_seq = 32'd29;
      vdbus_owner.subop_id = 8'd0;
      repeat (3) @(negedge clk);
      set_cancel(0, 16'd1, 1'b1);
      repeat (2) @(negedge clk);
      vdbus_valid = 1'b0;
      set_cancel(0, 16'd1, 1'b0);
      wait (br_drain[0]);
      issue_enable_i = 1'b1;
      vec_beat(0, 16'd1, 32'd30, 1'b0, 32'h0001_0140, 32'hFFFF_FFFF,
               256'd0, got, lat_plain);
      for (int b = 0; b < 32; b++)
        check_byte(got, b, row_a[8*b +: 8], "V9 cancelled store no effect");
      // ctx1's exact store/load are unaffected by ctx0's cancel.
      vec_beat(1, 16'd2, 32'd31, 1'b1, 32'h0001_0200, 32'hFFFF_FFFF,
               ramp(8'h77), got, lat_plain);
      vec_beat(1, 16'd2, 32'd32, 1'b0, 32'h0001_0200, 32'hFFFF_FFFF,
               256'd0, got, lat_plain);
      row_b = ramp(8'h77);
      for (int b = 0; b < 32; b++) check_byte(got, b, row_b[8*b +: 8],
                                              "V9 peer context intact");
    end

    // ---------------------------------------------------------------- V10
    // Gate close after the first bank compound of an accepted 32B
    // multi-compound vector store. 16 single-byte pieces over two 16-byte
    // stripes -> 4 bank compounds; the close lands while compound 1 owns the
    // bank. The remaining compounds are the completion of an accepted
    // external write, so they must drain while the gate stays closed.
    while (!br_drain[0]) @(negedge clk);
    cfg_install(0, 16'd1, 16, 2, "V10 ctx0 stripe16");
    row_a = ramp(8'h40);
    row_b = ramp(8'h90);
    vec_beat(0, 16'd1, 32'd33, 1'b1, 32'h0001_0180, 32'hFFFF_FFFF,
             row_a, got, lat_plain);
    @(negedge clk);
    vdbus_valid = 1'b1;
    vdbus_write = 1'b1;
    vdbus_pc = 32'h0000_2000;
    vdbus_addr = 32'h0001_0180;
    vdbus_size = 6'd32;
    vdbus_wmask = 32'h5555_5555;
    vdbus_wdata = row_b;
    vdbus_owner.ctx_slot = 32'd0;
    vdbus_owner.ctx_generation = 16'd1;
    vdbus_owner.owner_op_seq = 32'd34;
    vdbus_owner.subop_id = 8'd0;
    // Bounded wait for the first compound to be accepted by the bank.
    n = 0;
    while (bank_busy_o == '0 && n < 200) begin
      @(negedge clk);
      n = n + 1;
    end
    checks = checks + 1;
    if (bank_busy_o == '0) begin
      errors = errors + 1;
      $error("C048_ASSERT tb_vec_dbus_bridge V10 first compound never reached the bank");
    end
    issue_enable_i = 1'b0;
    n = 0;
    while (!vdbus_ready && n < 400) begin
      @(negedge clk);
      n = n + 1;
    end
    checks = checks + 1;
    if (!vdbus_ready) begin
      errors = errors + 1;
      $error("C048_ASSERT tb_vec_dbus_bridge V10 accepted store stranded under the closed gate");
    end
    // The engine and the bridge must be idle while the gate is still closed.
    m = 0;
    while ((vec_busy_o[0] || !br_drain[0]) && m < 40) begin
      @(negedge clk);
      m = m + 1;
    end
    check_bit(vec_busy_o[0], 1'b0, "V10 vec engine drained under the closed gate");
    check_bit(br_drain[0], 1'b1, "V10 bridge drained under the closed gate");
    // Restore the gate; only a defective (stranded) request waits for this.
    issue_enable_i = 1'b1;
    while (!vdbus_ready) @(negedge clk);
    @(negedge clk);
    vdbus_valid = 1'b0;
    vec_beat(0, 16'd1, 32'd35, 1'b0, 32'h0001_0180, 32'hFFFF_FFFF,
             256'd0, got, lat_plain);
    for (int b = 0; b < 32; b++) begin
      if (b % 2 == 0) check_byte(got, b, row_b[8*b +: 8], "V10 even masked");
      else check_byte(got, b, row_a[8*b +: 8], "V10 odd untouched");
    end

    // ---------------------------------------------------------------- V11
    // C053 regression: non-withdrawn Core DBus beats under sticky level-high
    // cancel_i[0]=1 (SCore stops new dispatch on CANCEL_TASK without flushing
    // already-accepted LSU/RVV beats). Both a cancelled store and a cancelled
    // load must receive vdbus_ready with rdata=0, zero SRAM side effect,
    // br_drain[0]=1, and peer ctx1 unaffected.
    if (CONTEXT_COUNT > 1) begin
      logic [63:0] canc_before, acc_before, term_before;
      while (!br_drain[0]) @(negedge clk);
      row_a = ramp(8'h33);
      row_b = ramp(8'hCC);
      vec_beat(0, 16'd1, 32'd36, 1'b1, 32'h0001_01C0, 32'hFFFF_FFFF,
               row_a, got, lat_plain);
      canc_before = br_cancelled[0];
      // Hold br_cancel[0]=1 continuously; present a store without withdrawing it.
      @(negedge clk);
      br_cancel[0] = 1'b1;
      vdbus_valid = 1'b1;
      vdbus_write = 1'b1;
      vdbus_pc = 32'h0000_2100;
      vdbus_addr = 32'h0001_01C0;
      vdbus_size = 6'd32;
      vdbus_wmask = 32'hFFFF_FFFF;
      vdbus_wdata = row_b;
      vdbus_owner.ctx_slot = 32'd0;
      vdbus_owner.ctx_generation = 16'd1;
      vdbus_owner.owner_op_seq = 32'd37;
      vdbus_owner.subop_id = 8'd0;
      n = 0;
      while (!vdbus_ready && n < 20) begin
        @(negedge clk);
        n = n + 1;
      end
      check_bit(vdbus_ready, 1'b1, "V11 cancelled non-withdrawn store completes ready");
      @(negedge clk);
      // Immediately present a cancelled load while br_cancel[0] stays 1.
      vdbus_write = 1'b0;
      vdbus_wdata = 256'd0;
      vdbus_owner.owner_op_seq = 32'd38;
      n = 0;
      while (!vdbus_ready && n < 20) begin
        @(negedge clk);
        n = n + 1;
      end
      check_bit(vdbus_ready, 1'b1, "V11 cancelled non-withdrawn load completes ready");
      @(negedge clk);
      vdbus_valid = 1'b0;
      got = vdbus_rdata;
      for (int b = 0; b < 32; b++)
        check_byte(got, b, 8'h00, "V11 cancelled load returns zero");
      check_bit(br_drain[0], 1'b1, "V11 ctx0 drained under sticky cancel");
      checks = checks + 1;
      if (br_cancelled[0] < canc_before + 64'd2) begin
        errors = errors + 1;
        $error("C048_ASSERT tb_vec_dbus_bridge V11 cancelled counter did not advance");
      end
      // Peer ctx1 still works while ctx0 cancel is asserted.
      vec_beat(1, 16'd2, 32'd39, 1'b1, 32'h0001_0240, 32'hFFFF_FFFF,
               ramp(8'h5A), got, lat_plain);
      vec_beat(1, 16'd2, 32'd40, 1'b0, 32'h0001_0240, 32'hFFFF_FFFF,
               256'd0, got, lat_plain);
      row_b = ramp(8'h5A);
      for (int b = 0; b < 32; b++)
        check_byte(got, b, row_b[8*b +: 8], "V11 peer ctx1 intact while ctx0 cancelled");
      // Release ctx0 cancel and verify SRAM still holds row_a (zero store side effect).
      @(negedge clk);
      br_cancel[0] = 1'b0;
      vec_beat(0, 16'd1, 32'd41, 1'b0, 32'h0001_01C0, 32'hFFFF_FFFF,
               256'd0, got, lat_plain);
      for (int b = 0; b < 32; b++)
        check_byte(got, b, row_a[8*b +: 8], "V11 cancelled store had zero SRAM side effect");

      // ---------------------------------------------------------------- V12
      // C053 R8: real cancel boundary coverage (actual br_cancel[0]=1, NOT
      // issue_enable_i): (a) multi-compound store cancelled after first bank
      // compound is already in-flight; (b) cancel asserted on the exact same
      // edge as a bank completion response (vec_rsp_valid_o[0]).
      while (!br_drain[0]) @(negedge clk);
      row_a = ramp(8'h44);
      row_b = ramp(8'hB5);
      vec_beat(0, 16'd1, 32'd42, 1'b1, 32'h0001_0200, 32'hFFFF_FFFF,
               row_a, got, lat_plain);
      // V12a: multi-compound 32B store (16-piece alternating mask -> 4 compounds)
      acc_before  = br_accepted[0];
      term_before = br_completed[0] + br_cancelled[0] + br_fault[0];
      @(negedge clk);
      vdbus_valid = 1'b1;
      vdbus_write = 1'b1;
      vdbus_pc = 32'h0000_2200;
      vdbus_addr = 32'h0001_0200;
      vdbus_size = 6'd32;
      vdbus_wmask = 32'h5555_5555;
      vdbus_wdata = row_b;
      vdbus_owner.ctx_slot = 32'd0;
      vdbus_owner.ctx_generation = 16'd1;
      vdbus_owner.owner_op_seq = 32'd43;
      vdbus_owner.subop_id = 8'd0;
      // Wait until the first compound is genuinely in-flight at a bank.
      n = 0;
      while (bank_busy_o == '0 && n < 200) begin
        @(negedge clk);
        n = n + 1;
      end
      checks = checks + 1;
      if (bank_busy_o == '0) begin
        errors = errors + 1;
        $error("C048_ASSERT tb_vec_dbus_bridge V12a first compound never reached bank");
      end
      // Assert REAL br_cancel[0]=1 while issue_enable_i stays 1.
      br_cancel[0] = 1'b1;
      n = 0;
      while (!vdbus_ready && n < 400) begin
        @(negedge clk);
        n = n + 1;
      end
      check_bit(vdbus_ready, 1'b1, "V12a in-flight multi-compound store drains under br_cancel");
      @(negedge clk);
      vdbus_valid = 1'b0;
      m = 0;
      while ((vec_busy_o[0] || !br_drain[0]) && m < 80) begin
        @(negedge clk);
        m = m + 1;
      end
      check_bit(vec_busy_o[0], 1'b0, "V12a vec engine idle after in-flight cancel");
      check_bit(br_drain[0], 1'b1, "V12a bridge drained after in-flight cancel");
      check_val64(br_accepted[0] - acc_before, 64'd1,
                  "V12a bridge accepted delta == 1");
      check_val64((br_completed[0] + br_cancelled[0] + br_fault[0]) - term_before, 64'd1,
                  "V12a bridge terminal delta == 1");
      check_val64(vec_accepted_o[0], vec_terminal_o[0],
                  "V12a exact LSU vec terminal accounting");
      // Peer ctx1 still makes clean progress while ctx0 remains cancelled.
      vec_beat(1, 16'd2, 32'd44, 1'b1, 32'h0001_0280, 32'hFFFF_FFFF,
               ramp(8'h6C), got, lat_plain);
      vec_beat(1, 16'd2, 32'd45, 1'b0, 32'h0001_0280, 32'hFFFF_FFFF,
               256'd0, got, lat_plain);
      for (int b = 0; b < 32; b++)
        check_byte(got, b, 8'h6C + 8'(b), "V12a peer ctx1 intact during ctx0 in-flight cancel");
      // Release cancel and verify SRAM bytes: odd (unmasked) bytes untouched,
      // even bytes are cleanly either old row_a or committed row_b (never corrupt).
      @(negedge clk);
      br_cancel[0] = 1'b0;
      vec_beat(0, 16'd1, 32'd46, 1'b0, 32'h0001_0200, 32'hFFFF_FFFF,
               256'd0, got, lat_plain);
      for (int b = 0; b < 32; b++) begin
        if (b % 2 == 1) begin
          check_byte(got, b, row_a[8*b +: 8], "V12a odd unmasked byte untouched");
        end else begin
          checks = checks + 1;
          if ((got[8*b +: 8] !== row_a[8*b +: 8]) && (got[8*b +: 8] !== row_b[8*b +: 8])) begin
            errors = errors + 1;
            $error("C048_ASSERT tb_vec_dbus_bridge V12a even byte %0d corrupt: 0x%0h",
                   b, got[8*b +: 8]);
          end
        end
      end

      // V12b: br_cancel[0] asserted on the exact same edge as bank completion (vec_rsp_valid_o[0]).
      acc_before  = br_accepted[0];
      term_before = br_completed[0] + br_cancelled[0] + br_fault[0];
      @(negedge clk);
      vdbus_valid = 1'b1;
      vdbus_write = 1'b0;
      vdbus_pc = 32'h0000_2240;
      vdbus_addr = 32'h0001_0200;
      vdbus_size = 6'd32;
      vdbus_wmask = 32'hFFFF_FFFF;
      vdbus_wdata = 256'd0;
      vdbus_owner.ctx_slot = 32'd0;
      vdbus_owner.ctx_generation = 16'd1;
      vdbus_owner.owner_op_seq = 32'd47;
      vdbus_owner.subop_id = 8'd0;
      n = 0;
      while (!vec_rsp_valid_o[0] && n < 200) begin
        @(negedge clk);
        n = n + 1;
      end
      check_bit(vec_rsp_valid_o[0], 1'b1, "V12b reached bank completion edge");
      // Drive br_cancel[0]=1 on the exact completion edge.
      br_cancel[0] = 1'b1;
      n = 0;
      while (!vdbus_ready && n < 40) begin
        @(negedge clk);
        n = n + 1;
      end
      check_bit(vdbus_ready, 1'b1, "V12b same-edge cancel+completion finishes cleanly");
      @(negedge clk);
      vdbus_valid = 1'b0;
      br_cancel[0] = 1'b0;
      m = 0;
      while ((vec_busy_o[0] || !br_drain[0]) && m < 40) begin
        @(negedge clk);
        m = m + 1;
      end
      check_bit(br_drain[0], 1'b1, "V12b bridge drained");
      check_val64(br_accepted[0] - acc_before, 64'd1,
                  "V12b bridge accepted delta == 1");
      check_val64((br_completed[0] + br_cancelled[0] + br_fault[0]) - term_before, 64'd1,
                  "V12b bridge terminal delta == 1 (no double-count)");
      check_val64(vec_accepted_o[0], vec_terminal_o[0],
                  "V12b exact LSU vec terminal accounting");
      // Subsequent clean beat on ctx0 succeeds.
      vec_beat(0, 16'd1, 32'd48, 1'b1, 32'h0001_0200, 32'hFFFF_FFFF,
               row_a, got, lat_plain);
      vec_beat(0, 16'd1, 32'd49, 1'b0, 32'h0001_0200, 32'hFFFF_FFFF,
               256'd0, got, lat_plain);
      for (int b = 0; b < 32; b++)
        check_byte(got, b, row_a[8*b +: 8], "V12b post-cancel ctx0 beat succeeds");

      bank_pressure(1'b0);
      bank_pressure(1'b1);
    end

    // ---------------------------------------------------------------- end
    repeat (4) @(negedge clk);
    check_bit(br_invariant_error, 1'b0, "bridge invariant");
    check_bit(invariant_error_o, 1'b0, "lsu_mslot invariant");
    checks = checks + 1;
    if (errors != 0) begin
      $display("C048_FAIL tb_vec_dbus_bridge errors=%0d checks=%0d", errors, checks);
      $fatal(1);
    end
    $display("C048_PASS tb_vec_dbus_bridge checks=%0d", checks);
    $finish;
  end

endmodule
