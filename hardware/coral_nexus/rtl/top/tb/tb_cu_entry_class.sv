module tb_cu_entry_class;
  bit [7:0] facts;
  wire cu, legacy;
  cu_entry_class_gate dut(.exec_session_i(facts[7]), .transport_only_i(facts[6]),
      .invalidate_i(facts[5]), .legacy_eligible_i(facts[4]), .slot_identity_match_i(facts[3]),
      .slot_tables_live_i(facts[2]), .program_ready_i(facts[1]), .task_setup_ready_i(facts[0]),
      .cu_entry_o(cu), .legacy_entry_o(legacy));
  initial begin
    int seen_cu, seen_legacy;
    bit [1:0] expected;
    seen_cu = 0; seen_legacy = 0;
    for (int i = 0; i < 256; ++i) begin
      facts = 8'(i); #1;
      casez (facts)
        8'b100?_1111: expected = 2'b10;
        8'b0001_????: expected = 2'b01;
        default:      expected = 2'b00;
      endcase
      if ({cu,legacy} !== expected)
        $fatal(1,"CU_ENTRY_ASSERT facts=%b exp=%b got=%b%b",facts,expected,cu,legacy);
      if (cu) ++seen_cu;
      if (legacy) ++seen_legacy;
    end
    $display("T004_PASS tb_cu_entry_class checks=256 cu=%0d legacy=%0d",seen_cu,seen_legacy);
    $finish;
  end
endmodule
