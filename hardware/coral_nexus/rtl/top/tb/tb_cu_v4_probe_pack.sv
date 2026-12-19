module tb_cu_v4_probe_pack;
  bit [15:0] vec;
  wire eff, preload, vrf, diag, any_st;
  wire [9:0] stall_bits;
  cu_v4_probe_pack dut(
    .pe_valid_i(vec[15]),
    .pe_flush_i(vec[14]),
    .pe_cancel_i(vec[13]),
    .pe_bf16_i(vec[12]),
    .pe_mask_nz_i(vec[11]),
    .pe_preload_i(vec[10]),
    .st_credit_i(vec[9]),
    .st_mfe_i(vec[8]),
    .st_bank_i(vec[7]),
    .st_vrf_lsu_i(vec[6]),
    .st_return_i(vec[5]),
    .st_rs_rob_i(vec[4]),
    .st_issue_i(vec[3]),
    .st_am_seed_i(vec[2]),
    .st_missing_row_i(vec[1]),
    .st_no_parent_i(vec[0]),
    .effective_work_o(eff),
    .source_delivery_preload_o(preload),
    .source_delivery_vrf_o(vrf),
    .diag_zero_or_cancel_o(diag),
    .stall_bits_o(stall_bits),
    .any_stall_o(any_st)
  );
  initial begin
    int seen_eff, seen_pre, seen_vrf, seen_diag;
    bit exp_eff, exp_pre, exp_vrf, exp_diag, exp_any;
    bit [9:0] exp_stall;
    seen_eff = 0; seen_pre = 0; seen_vrf = 0; seen_diag = 0;
    for (int i = 0; i < 65536; ++i) begin
      vec = 16'(i); #1;
      exp_eff = vec[15] && !vec[14] && !vec[13] && vec[12] && vec[11];
      exp_pre = exp_eff && vec[10];
      exp_vrf = exp_eff && !vec[10];
      exp_diag = vec[15] && !exp_eff;
      exp_stall = vec[9:0];
      exp_any = |exp_stall;
      if ({eff, preload, vrf, diag, stall_bits, any_st} !==
          {exp_eff, exp_pre, exp_vrf, exp_diag, exp_stall, exp_any})
        $fatal(1, "CU_V4_PROBE_ASSERT vec=%b exp=%b_%b_%b got=%b_%b_%b",
               vec, {exp_eff, exp_pre, exp_vrf, exp_diag}, exp_stall, exp_any,
               {eff, preload, vrf, diag}, stall_bits, any_st);
      if (preload && vrf)
        $fatal(1, "CU_V4_PROBE_ASSERT preload/vrf mutual exclusion violated vec=%b", vec);
      if (eff && diag)
        $fatal(1, "CU_V4_PROBE_ASSERT eff/diag mutual exclusion violated vec=%b", vec);
      if (eff) ++seen_eff;
      if (preload) ++seen_pre;
      if (vrf) ++seen_vrf;
      if (diag) ++seen_diag;
    end
    $display("V4_08_PASS tb_cu_v4_probe_pack checks=65536 eff=%0d preload=%0d vrf=%0d diag=%0d",
             seen_eff, seen_pre, seen_vrf, seen_diag);
    $finish;
  end
endmodule
