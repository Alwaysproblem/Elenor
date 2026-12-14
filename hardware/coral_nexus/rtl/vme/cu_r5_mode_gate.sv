// Each input predicate is equality against a complete authorized (mtype,vtype) pair.
module cu_r5_mode_gate (
  input wire tail_i, mac_i,
  input wire ref_fp_i, ref_tk1_i, ref_tk2_i, tail_fp_i, tail_tk1_i,
  output wire allow_o, two_o
);
  wire acc = tail_i ? tail_fp_i : ref_fp_i;
  wire bf = tail_i ? tail_tk1_i : (ref_tk1_i || ref_tk2_i);
  assign allow_o = mac_i ? bf : acc;
  assign two_o = mac_i && !tail_i && ref_tk2_i;
endmodule
