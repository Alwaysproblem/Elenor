// C048 component proof: cold staged setup, full identity gating, half-open bounds,
// same-owner lane disagreement, stale generation, malformed/replayed range streams.
`timescale 1ns/1ps
module tb_native_asm_ranges;
  logic clk_i = 0, rst_ni = 0;
  always #5 clk_i = ~clk_i;
  logic range_load_valid_i, range_load_ready_o, range_first_i, range_last_i;
  logic [31:0] range_load_count_i;
  logic [63:0] range_load_program_id_i, range_load_version_i, range_load_program_epoch_i,
               range_load_slot_addr_i, range_begin_i, range_end_i;
  logic [255:0] range_load_package_hash_i;
  logic [1:0] is_resident_i, is_ready_i, is_slot_valid_i, slot_ident_valid_i;
  logic [127:0] slot_ident_pid_i, slot_ident_ver_i, slot_ident_epoch_i, slot_ident_addr_i,
                slot_text_base_i, slot_text_len_i;
  logic [511:0] slot_ident_hash_i;
  logic [3:0] query_valid_i, in_block_o, range_missing_o;
  logic [3:0][31:0] query_pc_i;
  logic [3:0][0:0] query_ctx_i;
  logic [3:0][63:0] query_ctx_gen_i;
  logic [1:0] query_slot_valid_i, range_active_o;
  logic [1:0][0:0] query_slot_i;
  logic [1:0][63:0] query_live_gen_i;
  logic [1:0][3:0] range_count_o;
  logic load_fault_o, busy_o;
  logic [7:0] load_fault_code_o;
  vme_asm_range_table dut(.*);

  task automatic send(input bit first, last, input int lo, hi, count, input bit reject);
    @(negedge clk_i);
    range_first_i = first; range_last_i = last; range_begin_i = 64'(lo); range_end_i = 64'(hi);
    range_load_count_i = count; range_load_valid_i = 1;
    #1;
    if (!range_load_ready_o) $fatal(1, "input incorrectly stalled");
    @(posedge clk_i); #1; range_load_valid_i = 0;
    if (load_fault_o !== reject) $fatal(1, "range [%0d,%0d) reject=%b expected=%b",lo,hi,load_fault_o,reject);
  endtask
  task automatic query(input logic [3:0] inside_bits, missing);
    #1;
    if (in_block_o !== inside_bits || range_missing_o !== missing)
      $fatal(1,"classification inside=%b missing=%b expected=%b/%b",in_block_o,range_missing_o,inside_bits,missing);
  endtask
  initial begin
    range_load_valid_i = 0; range_load_program_id_i = 2; range_load_version_i = 7;
    range_load_program_epoch_i = 9; range_load_slot_addr_i = 4096; range_load_package_hash_i = 256'h1234;
    is_resident_i = 0; is_ready_i = 0; is_slot_valid_i = 2; slot_ident_valid_i = 2;
    slot_ident_pid_i = {64'd2,64'd0}; slot_ident_ver_i = {64'd7,64'd0};
    slot_ident_epoch_i = {64'd9,64'd0}; slot_ident_addr_i = {64'd4096,64'd0};
    slot_ident_hash_i = {256'h1234,256'd0}; slot_text_base_i = slot_ident_addr_i;
    slot_text_len_i = {64'd64,64'd0};
    query_valid_i = 4'b1111; query_ctx_i = '0; query_live_gen_i = {64'd8,64'd4};
    query_ctx_gen_i = {64'd3,64'd4,64'd4,64'd4}; query_slot_valid_i = 1; query_slot_i = 1;
    query_pc_i = {32'd4100,32'd4128,32'd4112,32'd4108};
    repeat(2) @(posedge clk_i); @(negedge clk_i); rst_ni = 1;
    send(1,1,0,16,2,1); // early last
    send(1,0,0,16,2,0);
    range_load_program_epoch_i = 10;
    send(0,1,32,40,2,1); // another epoch may not finish the stream
    range_load_program_epoch_i = 9;
    send(1,0,0,16,2,0); send(0,1,12,20,2,1); // overlap
    send(1,1,1,16,1,1); // misaligned start
    send(1,0,0,16,2,0); query(0,15); // partial, before PROGRAM install
    send(0,1,32,40,2,0); query(0,15); // complete, still not resident
    is_resident_i = 2; query(0,15); // no READY
    is_ready_i = 2; slot_ident_hash_i[256+:256] = 256'h3412; query(0,15);
    slot_ident_hash_i[256+:256] = 256'h1234; slot_text_len_i[64+:64] = 36; query(0,15);
    slot_text_len_i[64+:64] = 64; query(4'b0101,4'b1000); // [0,16), [32,40); lane 3 has stale generation
    @(posedge clk_i); #1;
    if (range_active_o != 2 || range_count_o[1] != 2) $fatal(1,"activation");
    query_pc_i[0] = 4092; query_pc_i[1] = 4160; query(4'b0100,4'b1011);
    send(1,1,0,64,1,1); // active tables immutable
    is_slot_valid_i = 0; query(0,15); @(posedge clk_i); #1;
    is_slot_valid_i = 2; query(0,15); // old ranges do not resurrect
    $display("C048_PASS tb_native_asm_ranges"); $finish;
  end
endmodule
