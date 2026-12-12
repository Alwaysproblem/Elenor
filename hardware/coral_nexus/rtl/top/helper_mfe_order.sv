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
    wire [31:0] first=start_old_i[32*i +: 32], bytes=length_old_i[32*i +: 32];
    wire [32:0] old_end={1'b0,first}+{1'b0,bytes};
    wire named=backing_known_i && backing_known_old_i[i];
    wire disjoint=named && ((backing_i!=backing_old_i[64*i +: 64]) ||
      (interval_known_i[i] && bytes!=0 &&
       ((req_end<={1'b0,first}) || (old_end<={1'b0,start_i}))));
    assign hazard[i]=live_i[i] && (inbound_i || write_i[i] || mfe_i[i]) && !disjoint;
  end
  assign safe_o=(length_i!=0) && !(|hazard);
  assign desc_valid_o=offer_i && safe_o;
  assign desc_ready_o=sink_ready_i && safe_o;
endmodule
