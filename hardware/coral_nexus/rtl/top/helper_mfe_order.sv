// One older reservation. Only two resolved placements may be compared.
module cu_interval_guard(
  input wire [31:0] start_i, length_i, old_start_i, old_length_i,
  input wire live_i, write_i, old_write_i, old_mfe_i, named_i, same_i, known_i,
  output wire hazard_o
);
  wire [32:0] req_end, old_end;
  wire req_legal, old_legal, apart, disjoint;
  assign req_end = {1'b0,start_i} + {1'b0,length_i};
  assign old_end = {1'b0,old_start_i} + {1'b0,old_length_i};
  assign req_legal = length_i != 32'd0 && req_end <= 33'h1_0000_0000;
  assign old_legal = old_length_i != 32'd0 && old_end <= 33'h1_0000_0000;
  assign apart = req_legal && old_legal &&
                 (req_end <= {1'b0,old_start_i} || old_end <= {1'b0,start_i});
  assign disjoint = named_i && (!same_i || (known_i && apart));
  assign hazard_o = live_i && (write_i || old_write_i || old_mfe_i) && !disjoint;
endmodule

// CU-only ordering point. Older obligations come from their authoritative owners, NOT from
// DBus valid alone. A slot is live from issue until last consumer/visible store or MFE terminal.
// Backing is canonical physical storage, not task/generation; offsets must be in matching coordinates.
module helper_mfe_order #(parameter int SLOTS=1)(
  input wire offer_i, sink_ready_i, inbound_i,
  input wire backing_known_i, input wire [63:0] backing_i,
  input wire [31:0] start_i,length_i,
  input wire [SLOTS-1:0] live_i, write_i, mfe_i, backing_known_old_i, interval_known_i,
  input wire [64*SLOTS-1:0] backing_old_i, input wire [32*SLOTS-1:0] start_old_i, length_old_i,
  output wire safe_o, desc_valid_o, desc_ready_o
);
  wire [32:0] req_end={1'b0,start_i}+{1'b0,length_i};
  wire [SLOTS-1:0] hazard;
  for(genvar i=0;i<SLOTS;i++) begin : g_older
    cu_interval_guard u_guard(
      .start_i,.length_i,.old_start_i(start_old_i[32*i +: 32]),.old_length_i(length_old_i[32*i +: 32]),
      .live_i(live_i[i]),.write_i(inbound_i),.old_write_i(write_i[i]),.old_mfe_i(mfe_i[i]),
      .named_i(backing_known_i && backing_known_old_i[i]),.same_i(backing_i==backing_old_i[64*i +: 64]),
      .known_i(interval_known_i[i]),.hazard_o(hazard[i]));
  end
  assign safe_o=(length_i!=0) && req_end<=33'h1_0000_0000 && !(|hazard);
  assign desc_valid_o=offer_i && safe_o;
  assign desc_ready_o=sink_ready_i && safe_o;
endmodule
