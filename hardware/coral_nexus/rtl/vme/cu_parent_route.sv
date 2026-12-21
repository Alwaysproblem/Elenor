// One Context, two logical slots. In multi each slot has two independent
// chains, indexed by {bank, slot}. The selector holds capabilities, not a
// second lease; the next-cycle mode check uses the accepted lane's receipt.
`timescale 1ns/1ps
module cu_parent_route import vme_policy_pkg::*; #(
  parameter int INSTANCES=2, LANES=4, CHAINS=2,
  localparam int INDEX_W=$clog2(CHAINS)
)(
  input logic clk, rst_n, live_i, cancel_i, redirect_i, release_i,
  input logic [63:0] epoch_i, phase_i, text_base_i,
  input logic [15:0] generation_i,
  input logic [CHAINS-1:0] open_i, closing_i, bank_i,
`ifdef CN_CU_R5_EXEC
  input logic [15:0] open_mask_i,
`endif
  input logic [CHAINS-1:0][INSTANCES-1:0] routes_i,
  input logic [CHAINS-1:0][5:0] ordinal_i,
  input logic [CHAINS-1:0][31:0] transaction_i,
  input logic select_i, authorized_i,
  input logic [4:0] row_i,
  input logic [8:0][63:0] operation_i,
  input logic [31:0] select_pc_i, select_seq_i,
  output logic select_ready_o, select_error_o, armed_o,
  output logic [4:0] row_o, output logic group_o,
`ifdef CN_CU_MULTI
  output logic selected_bank_o, output logic [31:0] selected_txn_o,
  output logic [5:0] selected_block_o,
`endif
  output logic [3:0] route_o,
  input logic [LANES-1:0] accept_i,
  input logic [LANES-1:0][3:0] step_i,
  input logic [LANES-1:0][63:0] tag_i,
  input logic [LANES-1:0][31:0] pc_i,
  input logic [LANES-1:0] settle_i, settle_fire_i,
  input logic [LANES-1:0][63:0] settle_tag_i,
  input logic [LANES-1:0][31:0] mtype_i, vtype_i, drain_i,
  input logic [LANES-1:0][3:0] mt_i,
  output logic [LANES-1:0] reject_o,
`ifdef CN_CU_V4_EXEC
  output logic [CHAINS-1:0] drain_started_o,
`endif
  output logic [CHAINS-1:0] drained_o, output logic fault_o
);
  typedef struct packed {
    logic [INDEX_W-1:0] slot;
    logic bank;
    logic [5:0] block_id;
    logic [3:0] route, step;
    logic [31:0] transaction, pc, seq, mtype, vtype;
    logic [63:0] phase_id, epoch;
    logic [15:0] generation;
  } selection_t;
  selection_t sel;
`ifdef CN_CU_MULTI
  assign selected_bank_o=sel.bank;
  assign selected_txn_o=sel.transaction;
  assign selected_block_o=sel.block_id;
`endif
  logic [CHAINS-1:0] match_slot, seeded, accumulated, drain_allowed;
  logic [CHAINS-1:0][3:0] tile;
  logic [CHAINS-1:0][15:0] drained;
`ifdef CN_CU_R5_EXEC
  logic [CHAINS-1:0][15:0] row_mask;
  always_ff @(posedge clk) begin
    if(!rst_n || release_i) row_mask<='0;
    else for(int s=0;s<CHAINS;s++) if(open_i[s]) row_mask[s]<=open_mask_i;
  end
`endif
  for(genvar s=0;s<CHAINS;s++) begin : g_slot
    assign match_slot[s]=|routes_i[s] && !closing_i[s] && 64'(ordinal_i[s])==operation_i[0];
`ifdef CN_CU_R5_EXEC
    assign drained_o[s]=row_mask[s]!=0 && drained[s]==row_mask[s];
`else
    assign drained_o[s]=&drained[s];
`endif
    // One staging buffer per instance: finish issuing all rows of an
    // existing drain stream before starting the sibling bank's stream.
    if(CHAINS==4) assign drain_allowed[s]=!(|drained[s^2]) || drained_o[s^2];
    else assign drain_allowed[s]=1'b1;
  end
  logic [INDEX_W-1:0] slot;
  always_comb begin
    slot='0;
    for(int s=0;s<CHAINS;s++) if(match_slot[s]) slot=INDEX_W'(s);
  end
  wire [63:0] parent_pc=64'(select_pc_i)+4;
  wire [63:0] offset=parent_pc-text_base_i;
  wire [2:0] kind={operation_i[3][0],operation_i[2][0],operation_i[1][0]};
  wire [3:0] step=kind[0] ? VME_OP_TILE_SEED : (kind[1] ? VME_OP_TILE_MAC : VME_OP_TILE_DRAIN_MV);
  wire order_ok=kind[0] ? !seeded[slot] : (kind[1] ? seeded[slot] && !(|drained[slot]) :
                         accumulated[slot] && !drained_o[slot] && drain_allowed[slot]);
  wire legal=authorized_i && live_i && !cancel_i && !redirect_i && !armed_o && $onehot(match_slot) &&
             $onehot(kind) && select_pc_i[1:0]==0 && !parent_pc[32] && !(&select_seq_i) &&
             parent_pc>=text_base_i && offset>=operation_i[4] && offset<operation_i[5];
  // A selector immediately behind a parent can observe its settled chain state
  // on the following cycle. Never treat this structural stall as a new grant.
  logic [LANES-1:0] receipt;
  logic [LANES-1:0][63:0] accepted_tag;
  assign select_ready_o=!(|receipt);
  assign select_error_o=select_i && select_ready_o && (!legal || !order_ok);
  wire bound=live_i && !closing_i[sel.slot] && !cancel_i && !redirect_i && !release_i &&
             sel.phase_id==phase_i && sel.epoch==epoch_i && sel.generation==generation_i &&
             sel.transaction==transaction_i[sel.slot] && sel.bank==bank_i[sel.slot] &&
             sel.route==4'(routes_i[sel.slot]);
  logic consume, reject;
  cu_route_gate gate(.mask_i(sel.route),.armed_i(armed_o),.bound_i(bound),.accept_i(|accept_i),
    .route_o,.consume_o(consume),.reject_o(reject));
  logic [LANES-1:0] matched;
  for(genvar i=0;i<LANES;i++) begin : g_lane
    assign matched[i]=consume && $onehot(accept_i) && accept_i[i] && sel.generation==tag_i[i][60:45] &&
        sel.seq==tag_i[i][44:13] && sel.pc==pc_i[i] && sel.step==step_i[i];
    // RvvFrontEnd exposes the actual architectural rs1 at settlement, not E1.
    // The TSS high tile field is checked separately from the low row index.
    wire bad_row=sel.step==VME_OP_TILE_DRAIN_MV &&
`ifdef CN_CU_R5_EXEC
        (!row_mask[sel.slot][drain_i[i][3:0]] ||
         (drain_i[i] & 32'h87ff_fff0)!=0 || drained[sel.slot][drain_i[i][3:0]]);
`else
        ((drain_i[i] & 32'h87ff_fff0)!=0 || drained[sel.slot][drain_i[i][3:0]]);
`endif
    assign reject_o[i]=settle_i[i] && (!receipt[i] || settle_tag_i[i]!=accepted_tag[i] ||
        open_i[sel.slot] || sel.transaction!=transaction_i[sel.slot] ||
        sel.mtype!=mtype_i[i] || sel.vtype!=vtype_i[i] || mt_i[i][1:0]!=0 ||
        (sel.step!=VME_OP_TILE_SEED && mt_i[i]!=tile[sel.slot]) || bad_row);
  end
  always_ff @(posedge clk) begin
    if(!rst_n || release_i) begin
      armed_o<=0;receipt<='0;seeded<=0;accumulated<=0;drained<='0;tile<='0;
      row_o<=0;group_o<=0;sel<='0;accepted_tag<='0;fault_o<=0;
    end else begin
      receipt<=matched;
      fault_o<=reject || (consume && !(|matched));
      if(!live_i || cancel_i || redirect_i || consume) armed_o<=0;
      else if(select_i && select_ready_o && !select_error_o) begin
        armed_o<=1;row_o<=row_i;group_o<=operation_i[8][0];
        sel<='{slot:slot,bank:bank_i[slot],route:4'(routes_i[slot]),step:step,
               block_id:ordinal_i[slot],
               transaction:transaction_i[slot],pc:parent_pc[31:0],seq:select_seq_i+1'b1,
               mtype:operation_i[6][31:0],vtype:operation_i[7][31:0],
               phase_id:phase_i,epoch:epoch_i,generation:generation_i};
      end
      for(int s=0;s<CHAINS;s++) if(open_i[s]) begin
        seeded[s]<=0;accumulated[s]<=0;drained[s]<=0;
      end
      for(int i=0;i<LANES;i++) begin
        if(matched[i]) accepted_tag[i]<=tag_i[i];
        if(receipt[i] && settle_i[i] && settle_fire_i[i] && !reject_o[i]) begin
          case(sel.step)
            VME_OP_TILE_SEED: begin seeded[sel.slot]<=1;tile[sel.slot]<=mt_i[i];end
            VME_OP_TILE_MAC: accumulated[sel.slot]<=1;
            VME_OP_TILE_DRAIN_MV: drained[sel.slot][drain_i[i][3:0]]<=1;
            default: fault_o<=1;
          endcase
        end
      end
    end
  end
`ifdef CN_CU_V4_EXEC
  for(genvar s=0;s<CHAINS;s++) begin : g_v4_drain_started
    assign drain_started_o[s]=(|drained[s]) ||
        ((|receipt) && (sel.slot==INDEX_W'(s)) && (sel.step==VME_OP_TILE_DRAIN_MV));
  end
`endif
endmodule
