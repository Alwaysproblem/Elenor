// T004 per-Context MOVE submit, after the semantic CSR/action decoder. All authorization facts belong
// to the same live Task, resolved logical binding and immutable program slot. This block never selects
// a physical binding by program operand, nor generates a txn id before the real descriptor handshake.
module cu_move_submit (
  input wire clk_i, reset_ni, kill_i,
  input wire context_live_i,
  // Entry invalidates every parameter, including one offered on the entry edge.
  input wire owner_changed_i,
`ifdef CN_CU_R5_EXEC
  // Full owner, program epoch and Frame generation.
  input wire [$bits(c033_event_pkg::owner_t)+2*$bits(c033_event_pkg::word_t)-1:0] epoch_i,
`endif
  input wire stage_valid_i,
  input wire [3:0] stage_field_i, // decoded one-hot: token, length, frame_offset, l2_offset
  input wire [31:0] rs1_i,
  input wire submit_valid_i, other_submit_fire_i, action_ok_i, dynamic_i, inbound_i,
  input wire [4:0] event_i,
  input wire [31:0] l2_base_i, frame_base_i, span_i,
  input wire binding_match_i, readable_i, writable_i,
  input wire [32:0] binding_bytes_i,
  input wire [31:0] frame_bytes_i,
  input wire order_ok_i, credit_i, desc_ready_i,
  output wire desc_valid_o, instr_ready_o, fault_o, fire_o,
  output wire [31:0] l2_offset_o, frame_offset_o, length_o
);
  reg [3:0] fresh;
  reg [31:0] param[4];
`ifdef CN_CU_R5_EXEC
  // The first accepted field labels the whole record. Check continuously,
  // even when another Context owns the issue head. A static MOVE uses no
  // parameters, so a discarded record must not hold up that instruction.
  reg [$bits(epoch_i)-1:0] staged_epoch;
  wire epoch_changed = (|fresh) && staged_epoch != epoch_i;
`else
  localparam bit epoch_changed = 1'b0;
`endif
  wire current = reset_ni && context_live_i && !owner_changed_i && !kill_i &&
                 !(epoch_changed && (stage_valid_i || (submit_valid_i && dynamic_i)));
  wire stage_form = stage_field_i==4'b0001 || stage_field_i==4'b0010 ||
                    stage_field_i==4'b0100 || stage_field_i==4'b1000;
  assign l2_offset_o = dynamic_i ? param[0] : l2_base_i;
  assign frame_offset_o = dynamic_i ? param[1] : frame_base_i;
  assign length_o = dynamic_i ? param[2] : span_i;
  wire l2_inside, frame_inside;
  cu_move_span l2(.base_i(l2_base_i),.span_i(span_i),.offset_i(l2_offset_o),.length_i(length_o),
                  .extent_i(binding_bytes_i),.inside_o(l2_inside));
  cu_move_span frame(.base_i(frame_base_i),.span_i(span_i),.offset_i(frame_offset_o),.length_i(length_o),
                     .extent_i({1'b0,frame_bytes_i}),.inside_o(frame_inside));
  wire legal = current && action_ok_i && binding_match_i && (inbound_i ? readable_i : writable_i) &&
               (!dynamic_i || ((&fresh) && param[3]=={27'd0,event_i})) &&
               !l2_offset_o[0] && !frame_offset_o[0] && !length_o[0] && l2_inside && frame_inside;
  // A cancelled task drains its old obligations elsewhere; cancellation never creates a fresh fault/offer.
  assign fault_o = reset_ni && !kill_i && ((stage_valid_i && (!current || !stage_form || submit_valid_i)) ||
                              (submit_valid_i && !legal));
  wire eligible = submit_valid_i && !stage_valid_i && legal && order_ok_i && credit_i;
  assign desc_valid_o = eligible;
  assign fire_o = eligible && desc_ready_i;
  assign instr_ready_o = fault_o || (current && stage_valid_i && !submit_valid_i && stage_form) || fire_o;
  always @(posedge clk_i) begin
    if (!current || fire_o || other_submit_fire_i || fault_o) begin
      fresh <= 0;
    end else if (stage_valid_i && instr_ready_o) begin
      fresh <= fresh | stage_field_i;
      for (int j=0; j<4; ++j) if (stage_field_i[j]) param[j] <= rs1_i;
`ifdef CN_CU_R5_EXEC
      if (!(|fresh)) staged_epoch <= epoch_i;
`endif
    end else if (epoch_changed) begin
      fresh <= 0;
    end
  end
endmodule
