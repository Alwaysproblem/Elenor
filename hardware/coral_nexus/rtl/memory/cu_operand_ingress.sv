// Each accepted static input MOVE reserves one of two L1 halves per side.
// The last distinct 32 B read transfers ownership to W3, not to the PE:
// W3 independently holds the operand group through its final MAC consumer.
`timescale 1ns/1ps
module cu_operand_ingress (
  input logic clk, rst_n,
  input logic [1:0] live_i, entry_i, cancel_i, stream_i,
  input logic [1:0][15:0] generation_i,
  input logic [1:0][63:0] phase_i,
  input logic [1:0][1:0][3:0] mapping_i,
  input logic offer_i, accepted_i, ctx_i, slot_i, group_i, side_i,
  input logic [5:0] block_i,
  input logic [31:0] move_txn_i, base_i,
  input logic [4:0] event_i,
  input logic [1:0][31:0] consumed_i,
  output logic allow_o,

  // The single outstanding vector bridge supplies the held request address.
  // vec_match_i checks the full response owner, successful status and mask.
  input logic vec_valid_i, vec_ctx_i, vec_match_i,
  input logic [15:0] vec_gen_i,
  input logic [31:0] vec_addr_i, vec_seq_i,
  input logic [255:0] vec_data_i,
  output logic stall_o, fault_o,
  output logic [1:0] busy_o,

  output logic [3:0] fill_route_o,
  input logic fill_ready_i,
  output logic fill_ctx_o,
  output logic [15:0] fill_gen_o,
  output logic [63:0] fill_phase_o,
  output logic [31:0] fill_txn_o, fill_seq_o,
  output logic [5:0] fill_block_o,
  output logic fill_group_o, fill_side_o,
  output logic [4:0] fill_row_o,
  output logic [255:0] fill_data_o
);
  typedef struct packed {
    logic [63:0] phase_id;
    logic [3:0] route;
  } lease_t;
  typedef struct packed {
    logic [31:0] base, txn;
    logic [15:0] generation;
    logic [4:0] event_id;
    logic [5:0] block_id;
    logic slot, group_id;
    lease_t lease;
    logic [31:0] rows;
  } half_t;
  // The high index bit is the side. The low bit is a free reservation,
  // independent of both the L1 address and the destination operand group.
  logic [1:0][3:0] valid;
  half_t halves[2][4];
  lease_t grant[2][2];
  wire [1:0] current={2{rst_n}} & live_i & stream_i & ~(entry_i | cancel_i);
  for(genvar c=0;c<2;c++) begin : g_owner
    assign busy_o[c]=|valid[c];
    for(genvar s=0;s<2;s++) begin : g_slot
      // Phase ID alone survives release; only the actual mapping confers authority.
      assign grant[c][s]=phase_i[c]!=0 && $onehot(mapping_i[c][s]) ?
                          {phase_i[c],mapping_i[c][s]} : '0;
    end
  end

  // Compare against both sides, including partial overlap. Never recycle on
  // the edge accepting the old final row, nor borrow its WAIT incarnation.
  wire [1:0] used=side_i ? valid[ctx_i][3:2] : valid[ctx_i][1:0];
  wire [1:0] free_index={side_i,used[0]};
  wire range_ok=base_i[4:0]==0 && base_i<=32'hffff_fc00;
  logic [3:0] conflict, same_event, hit;
  for(genvar h=0;h<4;h++) begin : g_compare
    wire [31:0] old_base=halves[ctx_i][h].base;
    wire [31:0] read_base=halves[vec_ctx_i][h].base;
    assign conflict[h]=valid[ctx_i][h] && {1'b0,base_i}<{1'b0,old_base}+33'd1024 &&
                        {1'b0,old_base}<{1'b0,base_i}+33'd1024;
    assign same_event[h]=valid[ctx_i][h] && halves[ctx_i][h].event_id==event_i;
    assign hit[h]=valid[vec_ctx_i][h] && vec_addr_i>=read_base &&
                  {1'b0,vec_addr_i}<{1'b0,read_base}+33'd1024;
  end
  wire overlap=|conflict;
  assign allow_o=!offer_i || (current[ctx_i] && range_ok && !overlap && !(|same_event) && !(&used));
  wire allocate=offer_i && allow_o && accepted_i;

  // Non-operand reads (including later RVV postprocessing) bypass this path.
  // An invalid hit must drain as an error, not block W4 or change the bitmap.
  wire [1:0] read_index={|hit[3:2],hit[1] || hit[3]};
  half_t selected;
  lease_t active, bound;
  assign selected=halves[vec_ctx_i][read_index];
  assign active=grant[vec_ctx_i][selected.slot];
  assign bound=selected.lease.route!=0 ? selected.lease : active;
  assign fill_ctx_o=vec_ctx_i;
  assign fill_gen_o=selected.generation;
  assign fill_phase_o=bound.phase_id;
  assign fill_txn_o=selected.txn;
  assign fill_seq_o=vec_seq_i;
  assign fill_block_o=selected.block_id;
  assign fill_group_o=selected.group_id;
  assign fill_side_o=read_index[1];
  assign fill_row_o=vec_addr_i[9:5]-selected.base[9:5];
  assign fill_data_o=vec_data_i;
  wire covered=vec_valid_i && current[vec_ctx_i] && |hit;
  wire authorized=$onehot(hit) && vec_match_i && vec_addr_i[4:0]==0 &&
                  vec_gen_i==selected.generation && vec_gen_i==generation_i[vec_ctx_i] &&
                  active.route!=0 && active==bound && consumed_i[vec_ctx_i][selected.event_id] &&
                  !selected.rows[fill_row_o];
  assign fault_o=(covered && !authorized) || (offer_i && current[ctx_i] && !range_ok);
  assign fill_route_o=covered && authorized ? bound.route : '0;
  assign stall_o=|fill_route_o && !fill_ready_i;
  wire fill_fire=|fill_route_o && fill_ready_i;
  wire [31:0] rows_after=selected.rows | (32'b1 << fill_row_o);
  wire half_release=fill_fire && (&rows_after);

  for(genvar c=0;c<2;c++) begin : g_context
    for(genvar h=0;h<4;h++) begin : g_half
      always_ff @(posedge clk) begin
        if(!current[c]) valid[c][h]<=0;
        else if(allocate && ctx_i==1'(c) && free_index==2'(h)) begin
          valid[c][h]<=1;
          halves[c][h]<='{base:base_i,txn:move_txn_i,generation:generation_i[c],
            event_id:event_i,block_id:block_i,slot:slot_i,group_id:group_i,
            lease:grant[c][slot_i],rows:'0};
        end else if(fill_fire && vec_ctx_i==1'(c) && hit[h]) begin
          // A MOVE may precede its grant. Bind a pre-grant half on its
          // first accepted read, using the phase group's latched mapping.
          if(halves[c][h].lease.route==0) halves[c][h].lease<=bound;
          halves[c][h].rows<=rows_after;
          if(half_release) valid[c][h]<=0;
        end
      end
    end
  end
endmodule
