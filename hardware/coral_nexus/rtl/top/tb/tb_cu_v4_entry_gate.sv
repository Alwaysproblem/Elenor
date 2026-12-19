module tb_cu_v4_entry_gate;
  bit [11:0] facts;
  wire slot_supported, cu, legacy;
  cu_v4_entry_gate dut(
    .exec_session_i(facts[11]),
    .transport_only_i(facts[10]),
    .invalidate_i(facts[9]),
    .legacy_eligible_i(facts[8]),
    .slot_identity_match_i(facts[7]),
    .table_complete_i(facts[6]),
    .table_struct_ok_i(facts[5]),
    .unwired_cap_i(facts[4]),
    .program_ready_i(facts[3]),
    .w1_ticket_ready_i(facts[2]),
    .frame_gen_match_i(facts[1]),
    .bindings_sp_ok_i(facts[0]),
    .slot_supported_o(slot_supported),
    .cu_entry_o(cu),
    .legacy_entry_o(legacy)
  );
  initial begin
    int seen_sup, seen_cu, seen_legacy;
    bit exp_sup, exp_cu, exp_leg;
    seen_sup = 0; seen_cu = 0; seen_legacy = 0;
    for (int i = 0; i < 4096; ++i) begin
      facts = 12'(i); #1;
      exp_sup = facts[11] && facts[6] && facts[5] && !facts[4];
      exp_cu = !facts[10] && !facts[9] && exp_sup && facts[7] &&
               facts[3] && facts[2] && facts[1] && facts[0];
      exp_leg = !facts[10] && !facts[9] && !facts[11] && facts[8];
      if ({slot_supported, cu, legacy} !== {exp_sup, exp_cu, exp_leg})
        $fatal(1, "CU_V4_ENTRY_ASSERT facts=%b exp=%b%b%b got=%b%b%b",
               facts, exp_sup, exp_cu, exp_leg, slot_supported, cu, legacy);
      if (cu && legacy)
        $fatal(1, "CU_V4_ENTRY_ASSERT mutual exclusion violated facts=%b", facts);
      if (slot_supported) ++seen_sup;
      if (cu) ++seen_cu;
      if (legacy) ++seen_legacy;
    end
    $display("V4_07_PASS tb_cu_v4_entry_gate checks=4096 supported=%0d cu=%0d legacy=%0d",
             seen_sup, seen_cu, seen_legacy);
    $finish;
  end
endmodule
