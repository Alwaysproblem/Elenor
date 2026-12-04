// C040c test-only wiring: real C031 LSU + real bank; no memory response model.
`timescale 1ns/1ps
module C040cBankBridge
  import c029_params_pkg::*;
  import c031_lsu_pkg::*;
#(parameter int CONTEXT_COUNT = 2) (
  input logic clock, reset,
  input logic [CONTEXT_COUNT-1:0] req_valid, rsp_ready, allow_request, allow_response,
  input logic [CONTEXT_COUNT*$bits(request_t)-1:0] req_bits,
  output logic [CONTEXT_COUNT-1:0] req_ready, rsp_valid,
  output logic [CONTEXT_COUNT*$bits(completion_t)-1:0] rsp_bits,
  output logic configured, invariant_error,
  output logic [CONTEXT_COUNT*64-1:0] accepted, terminal
);
  request_t requests[CONTEXT_COUNT];
  completion_t responses[CONTEXT_COUNT];
  logic [CONTEXT_COUNT-1:0] bank_ready, bank_valid;
  logic [63:0] accepts[CONTEXT_COUNT], terminals[CONTEXT_COUNT];
  window_t windows[SLOT_COUNT];
  spm_request_t spm[CONTEXT_COUNT];
  cache_response_t cache_responses[CONTEXT_COUNT];
  logic [15:0] cancel_generation[CONTEXT_COUNT];
  logic config_ready, config_reject;
  logic [31:0] config_context;
  always_comb begin
    configured = config_context == CONTEXT_COUNT;
    for (int w=0; w<SLOT_COUNT; w++) windows[w]='0;
    windows[0].valid=1;
    windows[0].readable=1;
    windows[0].writable=1;
    windows[0].base='h10000;
    windows[0].size=256;
    windows[0].spm_base=SYSTEM_RESERVED_BYTES + config_context*256;
    windows[0].stripe_bytes=64;
    for (int c=0; c<CONTEXT_COUNT; c++) begin
      requests[c]=request_t'(req_bits[c*$bits(request_t)+:$bits(request_t)]);
      req_ready[c]=bank_ready[c] && allow_request[c] && configured;
      rsp_valid[c]=bank_valid[c] && allow_response[c];
      rsp_bits[c*$bits(completion_t)+:$bits(completion_t)]=responses[c];
      accepted[c*64+:64]=accepts[c];
      terminal[c*64+:64]=terminals[c];
      spm[c]='0;
      cache_responses[c]='0;
      cancel_generation[c]='0;
    end
  end
  always_ff @(posedge clock) begin
    if (reset) config_context<=0;
    else if (!configured && config_ready) config_context<=config_context+1;
    if (!reset) assert(!config_reject) else $fatal(1,"C040C_ASSERT window config rejected");
  end
  lsu_mslot #(.CONTEXT_COUNT(CONTEXT_COUNT)) bank (
    .clk(clock), .rst_n(!reset),
    .req_valid_i(req_valid & allow_request & {CONTEXT_COUNT{configured}}),
    .req_ready_o(bank_ready), .req_i(requests),
    .rsp_valid_o(bank_valid), .rsp_ready_i(rsp_ready & allow_response), .rsp_o(responses),
    .cancel_i('0), .cancel_generation_i(cancel_generation),
    .config_valid_i(!configured), .config_ready_o(config_ready), .config_reject_o(config_reject),
    .config_context_i(config_context), .config_generation_i(16'b0), .config_windows_i(windows),
    .issue_enable_i(1'b1), .cp_i('0), .cp_o(), .cache_quiescent_i(1'b1),
    .profile_valid_i(1'b0), .profile_index_i('0), .profile_generation_i('0),
    .profile_ack_o(), .profile_reject_o(), .bank_profile_o(),
    .cache_req_valid_o(), .cache_req_ready_i('0), .cache_req_o(),
    .cache_rsp_valid_i('0), .cache_rsp_ready_o(), .cache_rsp_i(cache_responses),
    .spm_req_i(spm), .spm_rsp_o(),
    .vec_req_valid_i('0), .vec_req_ready_o(), .vec_req_i(),
    .vec_rsp_valid_o(), .vec_rsp_ready_i('0), .vec_rsp_o(),
    .vec_accepted_o(), .vec_terminal_o(), .vec_fault_o(), .vec_busy_o(),
    .inv_valid_i('0), .inv_ready_o(), .inv_bank_i('0), .inv_addr_i('0), .inv_len_i('0),
    .inv_ack_o(), .inv_rej_o(), .inv_rej_code_o(),
    .outstanding_o(), .accepted_o(accepts), .terminal_o(terminals),
    .wait_bank_o(), .wait_mshr_o(), .stale_o(), .spm_accepted_o(), .spm_terminal_o(),
    .bank_busy_o(), .invariant_error_o(invariant_error)
  );
endmodule
