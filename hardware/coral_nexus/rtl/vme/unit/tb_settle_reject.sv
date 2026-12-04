`timescale 1ns/1ps
module tb_settle_reject;
  import vme_region_pkg::*;
  logic clk=0,rst_n=0; always #5 clk=~clk;
  localparam C=1,N=1,D=4;
  logic [N-1:0] e2_v='0,e2_tile='0; logic [N-1:0][0:0] e2_ctx='0;
  logic [N-1:0][15:0] e2_gen='0; logic [N-1:0][63:0] e2_tag='0;
  logic [N-1:0] comp_v='0; logic [N-1:0][0:0] comp_ctx='0;
  logic [N-1:0][15:0] comp_gen='0; logic [N-1:0][63:0] comp_tag='0;
  logic [N-1:0] rv_v='0; logic [N-1:0][0:0] rv_ctx='0; logic [N-1:0][15:0] rv_gen='0;
  logic [N-1:0][31:0] rv_seq='0; logic [N-1:0] rv_vtmv='0;
  logic [C-1:0] ctx_reset='0;
  logic [N-1:0] rej_v='0; logic [N-1:0][0:0] rej_ctx='0; logic [N-1:0][15:0] rej_gen='0;
  logic [N-1:0][63:0] rej_tag='0;
  logic [C-1:0] settle_v; logic [C-1:0][2:0] settle_c;
  logic [C-1:0][2:0] outstanding; logic [C-1:0] stale,ovf; logic fault;

  vme_settle_tracker #(.CONTEXT_COUNT(C),.ACCEPT_LANES(N),.COMPLETE_LANES(N),.DEPTH(D),.TAG_W(64),.GEN_W(16),.RV_RETIRE_LANES(N)) dut (
    .clk_i(clk),.rst_ni(rst_n),
    .e2_accept_valid_i(e2_v),.e2_accept_is_tile_i(e2_tile),.e2_accept_ctx_i(e2_ctx),
    .e2_accept_gen_i(e2_gen),.e2_accept_tag_i(e2_tag),
    .completion_valid_i(comp_v),.completion_ctx_i(comp_ctx),.completion_gen_i(comp_gen),.completion_tag_i(comp_tag),
    .rvv_valid_i(rv_v),.rvv_ctx_i(rv_ctx),.rvv_gen_i(rv_gen),.rvv_op_seq_i(rv_seq),.rvv_is_vtmv_i(rv_vtmv),
    .reject_valid_i(rej_v),.reject_ctx_i(rej_ctx),.reject_gen_i(rej_gen),.reject_tag_i(rej_tag),
    .ctx_reset_i(ctx_reset),.settle_valid_o(settle_v),.settle_count_o(settle_c),
    .outstanding_o(outstanding),.stale_completion_o(stale),.overflow_o(ovf),.fault_o(fault)
  );

  task automatic accept(input [63:0] t); begin
    @(negedge clk); e2_v=1;e2_tile=1;e2_ctx=0;e2_gen=16'd1;e2_tag=t;
    @(posedge clk); #1; e2_v=0;e2_tile=0;
  end endtask

  initial begin
    repeat(2) @(posedge clk); rst_n=1;
    // accept A and B
    accept(64'hA); accept(64'hB);
    @(posedge clk); #1;
    if (outstanding[0] != 3'd2) $fatal(1,"expected 2 outstanding got %0d",outstanding[0]);
    // reject A exactly -> settles A only, B remains
    @(negedge clk); rej_v=1;rej_ctx=0;rej_gen=16'd1;rej_tag=64'hA;
    @(posedge clk); #1; rej_v=0;
    if (settle_v[0] !== 1'b1 || settle_c[0] != 3'd1) $fatal(1,"reject A did not settle");
    if (outstanding[0] != 3'd1) $fatal(1,"reject A decremented B: outstanding=%0d",outstanding[0]);
    // unmatched reject must not settle B
    @(negedge clk); rej_v=1;rej_ctx=0;rej_gen=16'd1;rej_tag=64'hC;
    @(posedge clk); #1; rej_v=0;
    if (settle_v[0] !== 1'b0) $fatal(1,"unmatched reject settled an op");
    if (outstanding[0] != 3'd1) $fatal(1,"unmatched reject changed outstanding");
    // same-cycle completion + reject for the same accepted op: settle once
    accept(64'hD);
    @(negedge clk);
    comp_v=1; comp_ctx=0; comp_gen=16'd1; comp_tag=64'hD;
    rej_v=1;  rej_ctx=0;  rej_gen=16'd1;  rej_tag=64'hD;
    @(posedge clk); #1; comp_v=0; rej_v=0;
    if (settle_c[0] != 3'd1) $fatal(1,"same-cycle comp+reject settled %0d",settle_c[0]);
    if (outstanding[0] != 3'd1) $fatal(1,"same-cycle comp+reject left %0d (B should remain)",outstanding[0]);
    // wrong generation reject must not clear
    accept(64'hE);
    @(negedge clk); rej_v=1; rej_ctx=0; rej_gen=16'd2; rej_tag=64'hE;
    @(posedge clk); #1; rej_v=0;
    if (settle_v[0] || outstanding[0] != 3'd2) $fatal(1,"wrong-gen reject changed state outstanding=%0d",outstanding[0]);
    // RVV VTMV completion lane (k >= COMPLETE_LANES): uses the unified
    // completion_for_ctx decode, must settle exactly once and not go stale.
    accept(64'h1234 << 13);
    @(negedge clk);
    rv_v=1; rv_ctx=0; rv_gen=16'd1; rv_seq=32'h1234; rv_vtmv=1;
    @(posedge clk); #1; rv_v=0; rv_vtmv=0;
    if (settle_c[0] != 3'd1) $fatal(1,"RVV completion did not settle once (%0d)",settle_c[0]);
    if (stale[0] || fault) $fatal(1,"RVV completion reported stale/fault");
    if (outstanding[0] != 3'd2) $fatal(1,"RVV completion left wrong outstanding %0d",outstanding[0]);
    // A rejected op is gone, but surviving accepted ops still need REAL
    // completion: no cancel/reject may settle B.
    @(negedge clk); comp_v=1; comp_ctx=0; comp_gen=16'd1; comp_tag=64'hB;
    @(posedge clk); #1; comp_v=0;
    if (settle_c[0] != 3'd1) $fatal(1,"B real completion did not settle once");
    if (outstanding[0] != 3'd1) $fatal(1,"B completion wrong outstanding %0d",outstanding[0]);
    $display("SETTLE_REJECT_PASS");
    $finish;
  end
  initial begin #5000; $fatal(1,"timeout"); end
endmodule
