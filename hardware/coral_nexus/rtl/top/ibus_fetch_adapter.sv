// ibus_fetch_adapter.sv - C040e fetch timing bridge between the emitted
// Core's legacy IBus phase and the real C030 l1_program_port.
//
// The Core's external-LSU variant exposes exactly one frontend fetch on the
// legacy IBus at a time (fetchCanGo serializes); the legacy phase expects
// the response data to be valid in the same cycle the request handshake
// completes (ibusDataPipe = RegNext(io.ibus.rdata) captures it at the edge
// that ends the accept cycle).  The real C030 program port is multi-cycle:
// a request is accepted on its per-Context channel and the keyed response
// returns an arbitrary number of cycles later.
//
// This adapter reconciles the two without any fake timing:
//   IDLE   : the core's offered request is forwarded to the program port
//            channel of the key's Context. ibus_ready stays LOW, so the
//            core simply holds its offer (no speculative acceptance).
//   WAIT   : the program port works; the core keeps waiting.
//   STAGED : the keyed response has arrived and is registered here. Only
//            now does ibus_ready rise; in the completion cycle the staged
//            data (and fault, if any) is driven combinationally onto
//            ibus_rdata/ibus_fault, which is exactly the same-cycle
//            response the legacy phase samples.
//
// Identity is never reconstructed: the key offered by the core is forwarded
// verbatim into the program port request and the returning key is checked
// against it bit-exact; a mismatch is a fatal invariant error, never a
// silent pairing.
`timescale 1ns/1ps
module ibus_fetch_adapter #(
    parameter int unsigned KEY_W = 81   // {ctx_slot, gen16, epoch32, reqid32} packed
) (
    input  logic        clk,
    input  logic        rst_n,

    // core legacy IBus side
    input  logic        bus_valid_i,
    output logic        bus_ready_o,
    input  logic [31:0] bus_addr_i,
    input  logic        key_valid_i,
    input  logic [KEY_W-1:0] key_i,
    input  logic        fetch_allow_i,   // install_service authorization for bus_addr_i
    output logic [255:0] bus_rdata_o,
    output logic        bus_fault_valid_o,
    output logic [31:0] bus_fault_addr_o,

    // C030 program port side (single shared request channel; the adapter
    // owns exactly one outstanding transaction, matching the core)
    output logic        pfet_valid_o,
    input  logic        pfet_ready_i,
    output logic [KEY_W-1:0] pfet_key_o,
    output logic [31:0] pfet_addr_o,
    output logic [7:0]  pfet_len_o,
    input  logic        prsp_valid_i,
    output logic        prsp_ready_o,
    input  logic [KEY_W-1:0] prsp_key_i,
    input  logic [255:0] prsp_data_i,
    input  logic        prsp_fault_i,

    output logic        invariant_error_o
);
    typedef enum logic [1:0] {ST_IDLE, ST_WAIT, ST_STAGED} state_t;
    state_t state_q;

    logic [KEY_W-1:0] key_q;
    logic [31:0]      addr_q;
    logic [255:0]     data_q;
    logic             fault_q;

    // The request is issued to the program port in the first cycle the core
    // offers it (valid && key valid && authorized); the port handshake may
    // complete in that same cycle or later while we hold the offer stable.
    // Because the core holds valid until ready and we never raise ready
    // before STAGED, the offer is stable for the whole issue phase.
    logic issue_fire, rsp_fire, done_fire;

    assign pfet_valid_o = (state_q == ST_IDLE) && bus_valid_i && key_valid_i && fetch_allow_i;
    assign pfet_key_o   = key_i;
    assign pfet_addr_o  = bus_addr_i;
    assign pfet_len_o   = 8'd32;
    assign issue_fire   = pfet_valid_o && pfet_ready_i;

    assign prsp_ready_o = (state_q == ST_WAIT);
    assign rsp_fire     = prsp_valid_i && prsp_ready_o;

    // completion: ibus_ready only in STAGED, one shot.
    assign bus_ready_o  = (state_q == ST_STAGED);
    assign done_fire    = bus_valid_i && bus_ready_o;

    assign bus_rdata_o       = data_q;
    assign bus_fault_valid_o = (state_q == ST_STAGED) && fault_q;
    assign bus_fault_addr_o  = addr_q;

    // Unauthorized or keyless offers COMPLETE LOCALLY as architectural zeros
    // instead of stalling forever. The core only fetches after PROGRAM_READY
    // (the frontend gates offers on programReady), so fetch_allow==0 on an
    // offer is reachable only as:
    //   (a) speculative linear prefetch past end-of-text — benign: the parked
    //       or redirected context drops the payload, and a never-consumed
    //       response must still close the legacy handshake or the staged
    //       request blocks the drain condition forever;
    //   (b) a branch genuinely jumping outside resident text — zeros are the
    //       architecturally correct bytes there (0x00000000 is an illegal
    //       instruction, raising exactly the fault the ISA requires);
    //   (c) text mid-invalidation — the generation flip invalidates the owning
    //       frontend payload regardless of what data returns.
    // Holding the offer instead (the pre-C040e behavior) deadlocked the tile:
    // the staged request never completed, request.valid never fell, and the
    // backend-drain projection of a retired TASK_RET context could never rise.
    wire stall_complete = (state_q == ST_IDLE) && bus_valid_i &&
                          !(key_valid_i && fetch_allow_i);

    always_ff @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            state_q <= ST_IDLE;
            key_q   <= '0;
            addr_q  <= '0;
            data_q  <= '0;
            fault_q <= 1'b0;
        end else begin
            case (state_q)
                ST_IDLE: begin
                    if (issue_fire) begin
                        key_q   <= key_i;
                        addr_q  <= bus_addr_i;
                        state_q <= ST_WAIT;
                    end else if (stall_complete) begin
                        key_q   <= key_i;
                        addr_q  <= bus_addr_i;
                        data_q  <= '0;
                        fault_q <= 1'b0;
                        state_q <= ST_STAGED;
                    end
                end
                ST_WAIT: begin
                    if (rsp_fire) begin
                        data_q  <= prsp_data_i;
                        fault_q <= prsp_fault_i;
                        state_q <= ST_STAGED;
                    end
                end
                ST_STAGED: begin
                    if (done_fire) state_q <= ST_IDLE;
                end
                default: state_q <= ST_IDLE;
            endcase
        end
    end

    // identity conservation: the returning key must be the issued key.
    wire key_mismatch = rsp_fire && (prsp_key_i !== key_q);
    // the core must still be offering the same request when we complete:
    // the key of a completed transaction is the key of the offer because
    // the core never advances while unaccepted.
    wire addr_drift = (state_q inside {ST_WAIT, ST_STAGED}) && bus_valid_i &&
                      (bus_addr_i !== addr_q);
    assign invariant_error_o = key_mismatch | addr_drift;
endmodule
