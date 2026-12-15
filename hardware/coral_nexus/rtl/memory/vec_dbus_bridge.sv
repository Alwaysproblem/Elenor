// vec_dbus_bridge.sv — C048: owner-exact bridge from the real Core vector
// DBus to the real W4 shared SPM (the l1_bank owned by lsu_mslot).
//
// What the Core DBus is (upstream `DBusIO`, Lsu.scala:2145-2190):
//   * one outstanding, irreversible beat: `valid` stays high with a stable
//     payload until `ready`; the read data is sampled the cycle AFTER the
//     ready edge (`dbusResp = RegNext(valid && ready)`). There is no txid and
//     no fault bit on the wire. The beat is a row-aligned 32-byte row with a
//     per-byte mask (`wmask`); vector/tile loads snoop the row bytes whose
//     mask bits are set and stores write exactly those bytes.
//
// Why this bridge exists: the upstream DBus response window is fixed at one
// cycle and cannot carry an owner. A real bank takes a dynamic number of
// cycles and is shared with the scalar LSU and the MFE. This module therefore
//   * issues the beat into lsu_mslot as soon as it is presented (before
//     accepting it), waits for the real owner-exact response, and only then
//     asserts `ready`; the following cycle drives `rdata`. The Core therefore
//     observes a delayed-but-single-cycle response, unchanged semantics.
//   * carries `(ctx_slot, ctx_generation, owner_op_seq, subop_id)` with the
//     request; the Context channel is selected from that owner, never from
//     the address, and the response owner is checked against the request.
//   * keeps every Context's in-flight state separate: a cancellation or a
//     backpressure stall of one Context never touches another.
//
// The DBus has no fault bit, so a decode/bank/uninitialized fault cannot be
// returned as a bus response. This module completes the beat defensively
// with `rdata = 0` and raises the owner-exact `err_valid_o` sideband; the
// integrator must turn that into a task/Context fault (no successful
// retirement). It never invents read data: a faulting beat returns zeroes,
// and a successful load only returns bytes the bank reported as written.
//
// Reset/identity: all state is cleared by rst_n; no memory content is
// modeled or preloaded here. Assert marker: C048_ASSERT.
`timescale 1ns/1ps

module vec_dbus_bridge
  import c029_params_pkg::*;
  import c031_lsu_pkg::*;
#(
  parameter int CONTEXT_COUNT = C2_CONTEXTS
) (
  input logic clk,
  input logic rst_n,

  // Real Core vector DBus (DBusIO) plus the owner of the presented beat.
  input  logic         vdbus_valid_i,
  output logic         vdbus_ready_o,
  input  logic         vdbus_write_i,
  input  logic [31:0]  vdbus_pc_i,
  input  logic [31:0]  vdbus_addr_i,
  input  logic [5:0]   vdbus_size_i,
  input  logic [255:0] vdbus_wdata_i,
  input  logic [31:0]  vdbus_wmask_i,
  input  owner_t       vdbus_owner_i,
  output logic [255:0] vdbus_rdata_o,

  // Per-Context vector channel into lsu_mslot (the SAME l1_bank as the MFE).
  output logic [CONTEXT_COUNT-1:0] vec_valid_o,
  input  logic [CONTEXT_COUNT-1:0] vec_ready_i,
  output vec_request_t  vec_req_o [CONTEXT_COUNT],
  input  logic [CONTEXT_COUNT-1:0] vec_rsp_valid_i,
  output logic [CONTEXT_COUNT-1:0] vec_rsp_ready_o,
  input  vec_response_t vec_rsp_i [CONTEXT_COUNT],

`ifdef CN_CU_EXEC_N1
  output logic cu_held_valid_o,cu_held_write_o,
  output logic [31:0] cu_held_ctx_o,cu_held_addr_o,cu_held_bytes_o,
`ifdef CN_CU_MULTI
  output owner_t cu_held_owner_o,
`elsif CN_CU_R5_EXEC
  output owner_t cu_held_owner_o,
`endif
`endif
  // Task cancel / drain / owner-exact error sideband.
  input  logic [CONTEXT_COUNT-1:0] cancel_i,
  output logic [CONTEXT_COUNT-1:0] outstanding_o,
  output logic [CONTEXT_COUNT-1:0] drain_o,
  output logic [CONTEXT_COUNT-1:0] err_valid_o,
  input  logic [CONTEXT_COUNT-1:0] err_ready_i,
  output logic [3:0]  err_code_o [CONTEXT_COUNT],
  output owner_t      err_owner_o [CONTEXT_COUNT],
  output logic [63:0] accepted_o [CONTEXT_COUNT],
  output logic [63:0] completed_o [CONTEXT_COUNT],
  output logic [63:0] cancelled_o [CONTEXT_COUNT],
  output logic [63:0] fault_o [CONTEXT_COUNT],
  output logic invariant_error_o
);

  localparam logic [2:0] B_IDLE = 3'd0, B_LAUNCH = 3'd1, B_WAIT = 3'd2,
    B_RESP = 3'd3;

  initial begin : shape_checks
    assert (CONTEXT_COUNT == C1_CONTEXTS || CONTEXT_COUNT == C2_CONTEXTS)
      else $fatal(1, "C048_ASSERT vec_dbus_bridge unsupported Context count");
    assert (VEC_BYTES == 32)
      else $fatal(1, "C048_ASSERT vec_dbus_bridge row width");
  end

  // ---------------------------------------------------------- state
  logic [2:0] st;
  int unsigned cur;
  owner_t cur_owner;
  logic [31:0] cur_pc, cur_addr;
  logic cur_write;
  logic [5:0] cur_size;
  logic [31:0] cur_wmask;
  logic [255:0] cur_wdata;

  // Identity of the completed beat. A ready is presented only to the exact
  // transaction that produced the data (never to a different owner/row that
  // appears after a flush).
  owner_t done_owner;
  logic [31:0] done_addr;
  logic done_write;

  logic [255:0] rdata_q;

  logic [CONTEXT_COUNT-1:0] busy_q;
  logic [CONTEXT_COUNT-1:0] err_vld_q;
  logic [3:0] err_code_q [CONTEXT_COUNT];
  owner_t err_owner_q [CONTEXT_COUNT];
  logic [63:0] acc_q [CONTEXT_COUNT], comp_q [CONTEXT_COUNT],
    canc_q [CONTEXT_COUNT], flt_q [CONTEXT_COUNT];
  logic inv_q;

`ifdef CN_CU_EXEC_N1
  // A started bank compound must drain even after the native ROB cancelled its row.
  assign cu_held_valid_o=(st==B_LAUNCH || st==B_WAIT);
  assign cu_held_write_o=cur_write;
  assign cu_held_ctx_o=cur_owner.ctx_slot;
  assign cu_held_addr_o=cur_addr;
  assign cu_held_bytes_o=32'(cur_size);
`ifdef CN_CU_MULTI
  assign cu_held_owner_o=cur_owner;
`elsif CN_CU_R5_EXEC
  assign cu_held_owner_o=cur_owner;
`endif
`endif
  // ---------------------------------------------------- combinational
  logic launch_fire;
  logic resp_fire;
  logic resp_match;
  logic [CONTEXT_COUNT-1:0] is_cur;

  always_comb begin : launch_view
    launch_fire = 1'b0;
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      is_cur[c] = (st == B_LAUNCH) && (cur == c);
      vec_valid_o[c] = is_cur[c];
      vec_req_o[c] = '0;
      if (is_cur[c]) begin
        vec_req_o[c].owner = cur_owner;
        vec_req_o[c].pc = cur_pc;
        vec_req_o[c].address = cur_addr;
        vec_req_o[c].write = cur_write;
        vec_req_o[c].size = cur_size;
        vec_req_o[c].wdata = cur_wdata;
        vec_req_o[c].wmask = cur_wmask;
      end
      launch_fire = launch_fire || (vec_valid_o[c] && vec_ready_i[c]);
      vec_rsp_ready_o[c] = (st == B_WAIT) && (cur == c);
    end
  end

  always_comb begin : response_view
    resp_fire = 1'b0;
    if (st == B_WAIT && cur < unsigned'(CONTEXT_COUNT))
      resp_fire = vec_rsp_valid_i[cur];
  end

  // Present a ready for the completed beat only when the exact producing
  // transaction is still on the wire. A different beat (owner or row) is a
  // new transaction and never receives the old data.
  assign resp_match = (st == B_RESP) && vdbus_valid_i
                      && (vdbus_owner_i.ctx_slot == done_owner.ctx_slot)
                      && (vdbus_owner_i.ctx_generation == done_owner.ctx_generation)
                      && (vdbus_owner_i.owner_op_seq == done_owner.owner_op_seq)
                      && (vdbus_owner_i.subop_id == done_owner.subop_id)
                      && (vdbus_addr_i == done_addr)
                      && (vdbus_write_i == done_write);

  always_comb begin : bus_view
    vdbus_ready_o = resp_match;
    vdbus_rdata_o = rdata_q;
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      outstanding_o[c] = busy_q[c];
      drain_o[c] = !busy_q[c];
      err_valid_o[c] = err_vld_q[c];
      err_code_o[c] = err_code_q[c];
      err_owner_o[c] = err_owner_q[c];
      accepted_o[c] = acc_q[c];
      completed_o[c] = comp_q[c];
      cancelled_o[c] = canc_q[c];
      fault_o[c] = flt_q[c];
    end
    invariant_error_o = inv_q;
  end

  // ---------------------------------------------------------- sequence
  always_ff @(posedge clk) begin : main
    int unsigned c;
    owner_t rsp_owner;
    logic [1:0] rsp_state;
    logic rsp_bad;
    if (!rst_n) begin
      st <= B_IDLE;
      cur <= 0;
      cur_owner <= '0;
      cur_pc <= '0;
      cur_addr <= '0;
      cur_write <= 1'b0;
      cur_size <= '0;
      cur_wmask <= '0;
      cur_wdata <= '0;
      done_owner <= '0;
      done_addr <= '0;
      done_write <= 1'b0;
      rdata_q <= '0;
      busy_q <= '0;
      err_vld_q <= '0;
      for (int k = 0; k < CONTEXT_COUNT; k++) begin
        err_code_q[k] <= '0;
        err_owner_q[k] <= '0;
        acc_q[k] <= '0;
        comp_q[k] <= '0;
        canc_q[k] <= '0;
        flt_q[k] <= '0;
      end
      inv_q <= 1'b0;
    end else begin
      // Error sideband consumption.
      for (int k = 0; k < CONTEXT_COUNT; k++) begin
        if (err_vld_q[k] && err_ready_i[k]) err_vld_q[k] <= 1'b0;
      end

      case (st)
        B_IDLE: begin
          if (vdbus_valid_i) begin
            if (vdbus_owner_i.ctx_slot >= 32'(CONTEXT_COUNT)) begin
              // No Context can own this beat. The sideband has no channel
              // for an out-of-range slot, so it is attributed to slot 0 and
              // also flagged as a sticky integration error.
              if (err_vld_q[0] && !err_ready_i[0]) inv_q <= 1'b1;
              err_vld_q[0] <= 1'b1;
              err_code_q[0] <= ERR_OWNER;
              err_owner_q[0] <= vdbus_owner_i;
              flt_q[0] <= flt_q[0] + 64'd1;
              rdata_q <= '0;
              done_owner <= vdbus_owner_i;
              done_addr <= vdbus_addr_i;
              done_write <= vdbus_write_i;
              st <= B_RESP;
            end else begin
              c = unsigned'(vdbus_owner_i.ctx_slot);
              if (cancel_i[c]) begin
                // Cancelled Context takes no new bank work (zero side effect);
                // isolate-complete the presented Core DBus beat with rdata=0 so
                // a non-flushing Core LSU/ROB can drain cleanly after CANCEL_TASK.
                canc_q[c] <= canc_q[c] + 64'd1;
                rdata_q <= '0;
                done_owner <= vdbus_owner_i;
                done_addr <= vdbus_addr_i;
                done_write <= vdbus_write_i;
                st <= B_RESP;
              end else begin
                cur <= c;
                cur_owner <= vdbus_owner_i;
                cur_pc <= vdbus_pc_i;
                cur_addr <= vdbus_addr_i;
                cur_write <= vdbus_write_i;
                cur_size <= vdbus_size_i;
                cur_wmask <= vdbus_wmask_i;
                cur_wdata <= vdbus_wdata_i;
                busy_q[c] <= 1'b1;
                st <= B_LAUNCH;
              end
            end
          end
        end
        B_LAUNCH: begin
          if (launch_fire) begin
            // The bank owns the request from here; even a withdrawal of the
            // DBus beat must let it settle (stores keep their effects).
            acc_q[cur] <= acc_q[cur] + 64'd1;
            st <= B_WAIT;
          end else if (cancel_i[cur] || !vdbus_valid_i) begin
            // Not accepted: no side effect and nothing reached the bank. If the
            // Core still holds the beat valid under cancel, isolate-complete it
            // via B_RESP so a non-flushing LSU/ROB can drain cleanly.
            busy_q[cur] <= 1'b0;
            if (cancel_i[cur] && vdbus_valid_i) begin
              canc_q[cur] <= canc_q[cur] + 64'd1;
              rdata_q <= '0;
              done_owner <= cur_owner;
              done_addr <= cur_addr;
              done_write <= cur_write;
              st <= B_RESP;
            end else begin
              st <= B_IDLE;
            end
          end
        end
        B_WAIT: begin
          if (resp_fire) begin
            c = cur;
            rsp_owner = vec_rsp_i[c].owner;
            rsp_state = vec_rsp_i[c].final_state;
            rsp_bad = (rsp_owner.ctx_slot != cur_owner.ctx_slot)
                      || (rsp_owner.ctx_generation != cur_owner.ctx_generation)
                      || (rsp_owner.owner_op_seq != cur_owner.owner_op_seq)
                      || (rsp_owner.subop_id != cur_owner.subop_id);
            if (rsp_bad) inv_q <= 1'b1;
            busy_q[c] <= 1'b0;
            done_owner <= cur_owner;
            done_addr <= cur_addr;
            done_write <= cur_write;
            if (rsp_state == COMPLETED) begin
              comp_q[c] <= comp_q[c] + 64'd1;
              rdata_q <= vec_rsp_i[c].data;
            end else if (rsp_state == ISOLATED) begin
              canc_q[c] <= canc_q[c] + 64'd1;
              rdata_q <= vec_rsp_i[c].data;
            end else begin
              // FAULTED (or an unknown terminal): no data is invented; the
              // sideband names the exact owner and zero is returned.
              flt_q[c] <= flt_q[c] + 64'd1;
              rdata_q <= '0;
              if (err_vld_q[c] && !err_ready_i[c]) inv_q <= 1'b1;
              err_vld_q[c] <= 1'b1;
              err_code_q[c] <= vec_rsp_i[c].error;
              err_owner_q[c] <= cur_owner;
            end
            st <= B_RESP;
          end
        end
        B_RESP: begin
          // The ready itself is the combinational resp_match. A beat that
          // does not match is resolved from scratch in IDLE.
          st <= B_IDLE;
        end
        default: st <= B_IDLE;
      endcase
    end
  end

endmodule
