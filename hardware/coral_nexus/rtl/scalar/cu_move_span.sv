// T004: one side of a checked move, in bytes. Endpoints are widened BEFORE addition.
// A 33-bit extent distinguishes an exact 4 GiB binding from an empty binding.
module cu_move_span (
  input wire [31:0] base_i, span_i, offset_i, length_i,
  input wire [32:0] extent_i,
  output wire inside_o
);
  wire [32:0] cap_end = {1'b0,base_i} + {1'b0,span_i};
  wire [32:0] move_end = {1'b0,offset_i} + {1'b0,length_i};
  assign inside_o = (length_i != 0) && (base_i <= offset_i) && (move_end <= cap_end) &&
                    (cap_end <= extent_i) && (extent_i <= 33'h1_0000_0000);
endmodule
