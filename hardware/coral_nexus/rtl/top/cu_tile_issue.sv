// Shared native helper head; one private parameter record per Context. The table reader provides
// only the selected linked slot's trusted rows; live W1 descriptors supply physical ownership.
`timescale 1ns/1ps
`ifdef CN_CU_MULTI
`define CN_CU_DUAL_BANK
`elsif CN_CU_V4_EXEC
`define CN_CU_DUAL_BANK
`endif
module cu_tile_issue import c033_event_pkg::*; import c032_mfe_pkg::*; import c040_endpoint_pkg::*; import c038_scalar_pkg::*; #(
  parameter int C=2,D=32,INSTANCES=1,
  localparam int PAIR_W=INSTANCES==1 ? 1 : 2
)(input logic clk,rst_n,exec_i,valid_i,ctx_i,input logic [31:0] inst_i,rs_i,frame_cpu_i,
  input logic [C-1:0] current_i,entry_i,cancel_i,engine_closed_i,end_drain_i,
  input logic [C-1:0][PAIR_W-1:0] task_pairs_i,
`ifdef CN_CU_R5_EXEC
`ifdef CN_CU_V4_EXEC
  input logic chain_valid_i, input logic [23:0][63:0] chain_i,
  output logic [C-1:0] wait_rel_valid_o, wait_rel_ok_o, phase_rel_o,
  output event_key_t [C-1:0] wait_rel_key_o,
  input logic [C-1:0] chain_settled_i,
  input logic [C-1:0][9:0] chain_operand_busy_i,
  input logic [C-1:0][31:0] stack_low_i, stack_top_i,
  input logic [C-1:0] s_vis_valid_i, v_vis_valid_i,
  input logic [C-1:0][15:0] s_vis_gen_i, v_vis_gen_i,
  input logic [C-1:0][31:0] s_vis_addr_i, v_vis_addr_i, v_vis_mask_i,
  input logic [C-1:0][2:0] s_vis_bc_i,
  output logic [C-1:0][31:0] end_query_txn_o,
  input logic [C-1:0] last_use_enable_i,
  input logic [C-1:0][5:0] last_use_phase_i,
  input logic [C-1:0][31:0] last_use_wait_mask_i,
  input logic [C-1:0][31:0] lsu_outstanding_i,
  output logic [C-1:0] v4_last_use_fire_o,
  output logic [C-1:0] v4_last_use_locked_o,
  output logic [C-1:0][63:0] v4_last_use_phase_gen_o,
  output logic [C-1:0][1:0] v4_last_use_pairs_o,
`else
  input logic chain_valid_i, input logic [18:0][63:0] chain_i,
`endif
  input logic [5:0] phase_ordinal_i,
`ifdef CN_CU_MULTI
  input logic [C-1:0] direct_drained_i,
`else
`ifdef CN_CU_V4_EXEC
  input logic [C-1:0][1:0] direct_drained_i,
  input logic [C-1:0][1:0] n1_drain_started_i,
  output logic [C-1:0] n1_live_lease_o,
  output logic [C-1:0][1:0] n1_open_o,
  output logic [C-1:0][1:0] n1_closing_o,
  output logic [C-1:0][1:0][5:0] n1_ord_o,
  output logic [C-1:0][1:0][31:0] n1_txn_o,
  output logic release_valid_o,
  output logic [31:0] release_txn_o,
`else
  input logic [C-1:0] direct_drained_i,
`endif
`endif
  output logic [C-1:0] open_o,
  output logic [C-1:0][9:0] active_chains_o,
  output logic [C-1:0][5:0] parent_chain_o,
  output logic [C-1:0][5:0] granted_phase_o,
  output logic [C-1:0][3:0] parent_route_o,
  output logic [C-1:0][31:0] parent_txn_o,
  output logic [C-1:0][9:0][63:0] incarnation_o,
`ifndef CN_CU_MULTI
  input logic [C-1:0] redirect_i,
  output logic [C-1:0][63:0] phase_id_o,
  output logic [C-1:0][1:0][3:0] mapping_o,
  output logic [C-1:0][31:0] consumed_o,
  input logic input_allow_i, input logic [C-1:0] operands_closed_i,
  output logic input_offer_o,
`endif
  input logic move_view_ok_i,
  output logic [31:0] move_offset_o, move_len_o,
`endif
`ifdef CN_CU_MULTI
`ifdef CN_CU_R5_EXEC
  input logic select_i,operation_valid_i,input logic [7:0][63:0] operation_i,
`else
  input logic select_i,operation_valid_i,input logic [8:0][63:0] operation_i,
`endif
  input logic [31:0] select_pc_i,issue_seq_i,input logic [C-1:0][63:0] text_base_i,
  input logic [C-1:0] redirect_i,input logic [3:0] busy_i,
  input logic [3:0] accept_i,accept_ctx_i,settle_i,settle_ctx_i,settle_fire_i,
  input logic [3:0][3:0] accept_step_i,settle_mt_i,
  input logic [3:0][63:0] accept_tag_i,settle_tag_i,
  input logic [3:0][31:0] accept_pc_i,settle_mtype_i,settle_vtype_i,settle_drain_i,
  output logic [C-1:0][3:0] route_o,output logic [C-1:0] pending_o,idle_o,
  output logic [C-1:0][4:0] selected_row_o,output logic [C-1:0] selected_group_o,
  output logic [C-1:0] selected_bank_o,output logic [C-1:0][31:0] selected_txn_o,
  output logic [C-1:0][5:0] selected_block_o,
  output logic [C-1:0][63:0] phase_id_o,
  output logic [C-1:0][1:0][3:0] mapping_o,
  output logic [C-1:0][31:0] consumed_o,
  input logic input_allow_i, input logic [C-1:0] operands_closed_i,
  output logic input_offer_o,
  output logic release_valid_o,output logic [31:0] release_txn_o,
  output logic [3:0] reject_o,output logic select_fire_o,
`endif
  input owner_t [C-1:0] owner_i,input logic [15:0] issue_gen_i,input word_t [C-1:0] program_epoch_i,frame_gen_i,frame_size_i,
  input logic action_valid_i,input logic [13:0][63:0] a,input logic [2:0][63:0] bind_cap_i,
  input logic [5:0] chain_ordinal_i,input logic [31:0] input_mask_i,output_mask_i,
  input logic [C*D*$bits(launch_desc_t)-1:0] descs_i,input logic [C-1:0][5:0] desc_count_i,
  input logic [2*C-1:0] early_live_i,early_known_i,input logic [64*C-1:0] early_start_i,early_len_i,
  input logic [1:0] bridge_live_i,bridge_write_i,input logic [1:0][31:0] bridge_ctx_i,bridge_addr_i,bridge_len_i,
  input logic legacy_fire_i,
  output logic legacy_pass_o,ready_o,fault_o,output logic [2:0] rsp_o,
  output logic mfe_valid_o,input logic mfe_ready_i,output mfe_desc_t mfe_o,
  input logic term_valid_i,input mfe_terminal_t term_i,output logic term_ready_o,
  output logic cancel_valid_o,output logic [31:0] cancel_txn_o,
  output logic alloc_valid_o,input logic alloc_can_i,alloc_reject_i,output event_key_t alloc_key_o,output logic [1:0] alloc_kind_o,
  output logic comp_valid_o,input logic comp_ready_i,output c033_event_pkg::completion_t comp_o,
  output logic wait_valid_o,output event_key_t wait_key_o,input logic wait_ready_i,wait_reject_i,wait_park_i,wait_dok_i,wait_dfail_i,
  input logic [C-1:0] armed_i,wake_ok_i,wake_fail_i,
  output logic [C-1:0] outstanding_o,chain_active_o,mfe_inflight_o,output logic any_protocol_error_o);
  `include "cu_exec_carriers.svh"
  localparam int EVENTS=32,ROWS=C*EVENTS;
`ifdef CN_CU_DUAL_BANK
  localparam int CHAINS=4; // {AM bank, logical slot}
`else
  localparam int CHAINS=2; // one chain per logical slot
`endif
  logic [C-1:0] cancelling,cancel_seen,phase_failed,transfer_closed,abort_ready;
`ifdef CN_CU_V4_EXEC
  logic [C-1:0] v4_end_ready,v4_bank_reopen_ok,v4_phase_settle_ok,v4_abort_ready;
  logic [C-1:0][CHAINS-1:0] chain_drain_started;
  logic [C-1:0][EVENTS-1:0] phase_dep_mfe;
  logic [C-1:0][CHAINS-1:0][EVENTS-1:0] chain_dep_mfe,chain_dep_unissued;
  logic [1023:0] wr_line_q [C][CHAINS];
  logic [C-1:0][CHAINS-1:0] wr_oob_q;
  logic [C-1:0] v4_phase_done_valid_q,v4_last_use_locked_q;
  logic [C-1:0][5:0] v4_phase_done_ord_q;
  logic [C-1:0][63:0] v4_phase_done_gen_q;
  logic [C-1:0] v4_lu_trigger,v4_lu_lock_next,v4_block_matrix_phase;
  wire [C-1:0] eff_abort_ready=v4_abort_ready;
`else
  wire [C-1:0] eff_abort_ready=abort_ready;
`endif
  wire [11:0] csr=inst_i[31:20];wire [4:0] index=inst_i[19:15];
  wire present=exec_i && valid_i && rst_n && !cancelling[ctx_i];
  wire live=current_i[ctx_i] && issue_gen_i==owner_i[ctx_i].ctx.ctx_generation[15:0];
  wire iw=inst_i[6:0]==7'h73 && inst_i[11:7]==0 && inst_i[14:12]==3'b101;
  wire rw=inst_i[6:0]==7'h73 && inst_i[11:7]==0 && inst_i[14:12]==3'b001;
  wire [3:0] field={csr==CU_CSR_PARAM_TOKEN,csr==CU_CSR_PARAM_LENGTH,csr==CU_CSR_PARAM_FRAME_OFFSET,csr==CU_CSR_PARAM_L2_OFFSET};
  wire submit=present && iw && csr==CU_CSR_ACTION_SUBMIT;
  wire ending=present && iw && csr==CU_CSR_CHAIN_END;
  wire stage=present && rw && |field;
  wire waiting=present && iw && csr==12'(CN_CSR_NEXUS_EVENT_WAIT);
  wire signal_phase=present && iw && csr==12'(CN_CSR_NEXUS_PHASE_SIGNAL);
  wire stop=present && iw && csr==12'(CN_CSR_NEXUS_TASK_RET);
  wire is_move=a[0][0] || a[1][0];wire inbound=a[0][0];wire [4:0] event_id=a[12][4:0];
  logic [C-1:0][31:0] ext,loc,bytes;
  wire [32:0] cpu_start={1'b0,frame_cpu_i}+{1'b0,loc[ctx_i]};
`ifdef CN_CU_R5_EXEC
  logic [C-1:0] slot_ok;
  wire [32:0] cpu_end={1'b0,cpu_start[31:0]}+{1'b0,bytes[ctx_i]};
  wire address_ok=slot_ok[ctx_i] && !cpu_start[32] && cpu_end<=33'h1_0000_0000;
`else
  localparam bit address_ok=1'b1;
`endif
  launch_desc_t view;
  always_comb view=descs_i[(int'(ctx_i)*D+int'(a[5][4:0]))*$bits(launch_desc_t)+:$bits(launch_desc_t)];
  // Binding rows are in verified formal order; W1 resolves each ordinal to a live Group allocation.
  wire bound=address_ok && a[5]<64'(desc_count_i[ctx_i]) && view.dir_in==inbound &&
       (inbound ? view.readable && bind_cap_i[0][0] : view.writable && bind_cap_i[1][0]) &&
       view.binding_id<=64'hffff_ffff && view.binding_generation<=64'hffff_ffff &&
       view.bytes!=0 && view.binding_bytes>=bind_cap_i[2] &&
       a[6]>=view.binding_offset && a[6]-view.binding_offset<=view.bytes &&
       a[8]<=view.bytes-(a[6]-view.binding_offset) && a[7]>=view.frame_offset &&
       a[7]-view.frame_offset<=view.bytes && a[8]<=view.bytes-(a[7]-view.frame_offset)
`ifdef CN_CU_R5_EXEC
       // The MFE arena field is 32 bits; W1 already bounds binding ID and generation.
       && frame_gen_i[ctx_i][63:32]=='0 && move_view_ok_i
`endif
       ;
  logic [C-1:0] move_offer,move_ready,move_fault;
`ifdef CN_CU_R5_EXEC
  assign move_offset_o=loc[ctx_i];
  assign move_len_o=bytes[ctx_i];
  // The table reader qualifies every row before making any one of them live.
  logic [C-1:0][5:0] permitted_phase;
  logic [C-1:0] phase_waited;
`ifdef CN_CU_V4_EXEC
  wire r5_chain_supported=chain_valid_i && chain_ordinal_i<10 &&
      chain_i[0]==64'(permitted_phase[ctx_i]) && chain_i[1]<=64'd1 &&
      (!chain_i[1][0] || phase_waited[ctx_i]) &&
      (!chain_i[1][0] ? chain_i[19]==64'd0 : chain_i[19]<=64'd1);
`else
  wire r5_chain_supported=chain_valid_i && chain_ordinal_i<10 &&
      chain_i[0]==64'(permitted_phase[ctx_i]) && chain_i[1]<=64'd1 &&
      (!chain_i[1][0] || phase_waited[ctx_i]);
`endif
`endif
  event_key_t comp_key;logic comp_ok,ledger_publish,ledger_success;
  owner_t publish_owner;
  logic accept,ledger_fault,ledger_wait_ok,ledger_wait_fault,reserve_offer,desc_offer,ordered;
  logic [31:0] tag,local_tag;
  logic local_valid,local_ok;
  logic [C-1:0] active,grant,phase_fire,phase_release,phase_reject,fail_stored;
  logic [C-1:0][1:0] budget,slot_fire,slot_consume,slot_running,slot_end,slot_stored,settled,group_ready;
  logic [C-1:0][1:0][INSTANCES-1:0] mapping,slot_routes;
  logic [C-1:0][CHAINS-1:0][INSTANCES-1:0] routes;
  logic [C-1:0][INSTANCES-1:0] owned;
  logic [C-1:0][CHAINS-1:0] started,chain_closing,chain_published,chain_waited,chain_banks,drained;
  logic [C-1:0][CHAINS-1:0] chain_fire,consume,chain_end,terminal_ack,abort_chain;
  logic [C-1:0][CHAINS-1:0][5:0] chain_numbers;
  logic [C-1:0][CHAINS-1:0][31:0] chain_tags;
  event_key_t [C-1:0][CHAINS-1:0] chain_keys;
  event_key_t [C-1:0] phase_keys;
  logic [C-1:0] phase_stored,phase_ack,live_lease;
  logic [CHAINS-1:0] selected_end,wait_block,already_open;
  logic ledger_error;
  logic [C-1:0][63:0] grant_id;
  owner_t [C-1:0] grant_owner;
  wire own_lease=live_lease[ctx_i];
  wire slot=a[10][0];
`ifdef CN_CU_DUAL_BANK
  wire [1:0] chain_index={a[11][0],slot};
`else
  wire chain_index=slot;
  assign chain_waited='0;
`endif
  // W6 storage releases the physical bank. Reopening it in this phase also
  // requires consumption of that exact terminal and a still-open sibling.
  wire [C-1:0][CHAINS-1:0] reusable=chain_published & chain_waited;
  wire can_open=(!(|slot_routes[ctx_i][slot]) || slot_running[ctx_i][slot]) &&
                (!started[ctx_i][chain_index] || reusable[ctx_i][chain_index]);
`ifdef CN_CU_V4_EXEC
  logic [C-1:0][1:0] eff_budget;
  for(genvar cb=0;cb<C;cb++) begin : g_v4_eff_budget
    assign eff_budget[cb]=v4_block_matrix_phase[cb] ? 2'd0 : budget[cb];
  end
  wire [2:0] reserved=(current_i[0] ? {1'b0,eff_budget[0]} : 3'd0) +
                      (current_i[1] ? {1'b0,eff_budget[1]} : 3'd0);
`else
  wire [2:0] reserved=(current_i[0] ? {1'b0,budget[0]} : 3'd0) +
                      (current_i[1] ? {1'b0,budget[1]} : 3'd0);
`endif
  for(genvar s=0;s<CHAINS;s++) begin : g_lookup
    wire opened=own_lease && started[ctx_i][s];
    assign selected_end[s]=opened && !chain_closing[ctx_i][s] && drained[ctx_i][s] &&
                           {1'b0,index}==chain_numbers[ctx_i][s];
    assign wait_block[s]=opened && !chain_closing[ctx_i][s] &&
                         chain_keys[ctx_i][s].local_event_id==64'(index);
    assign already_open[s]=opened && !reusable[ctx_i][s] && chain_ordinal_i==chain_numbers[ctx_i][s];
  end
  wire phase_req=submit && a[2][0];wire chain_req=submit && a[3][0];
`ifdef CN_CU_V4_EXEC
  wire funded=int'(reserved)<=INSTANCES && a[9]>0 && a[9]<=64'(eff_budget[ctx_i]) &&
              eff_budget[ctx_i]<=(INSTANCES<=2 ? 2'd1 : 2'd2);
`else
  wire funded=int'(reserved)<=INSTANCES && a[9]>0 && a[9]<=64'(budget[ctx_i]) &&
              budget[ctx_i]<=(INSTANCES<=2 ? 2'd1 : 2'd2);
`endif
  // A phase may overlap the input fills, but cannot hold an instance while
  // waiting for an unissued producer. The sealed audit checks the incarnation.
  logic [C-1:0][31:0] issued;
  wire producers_ready=(a[13][31:0] & ~issued[ctx_i])==0;
`ifdef CN_CU_MULTI
  wire input_allowed=input_allow_i;
  assign input_offer_o=inbound && move_offer[ctx_i];
`elsif CN_CU_R5_EXEC
  wire input_allowed=input_allow_i;
  assign input_offer_o=inbound && move_offer[ctx_i];
`else
  localparam bit input_allowed=1'b1;
  localparam logic [C-1:0] operands_closed_i='1;
`endif
  wire wait_before_end=|wait_block;
  wire control_legal=live && action_valid_i &&
      ((phase_req && funded && producers_ready && !active[ctx_i]
`ifdef CN_CU_V4_EXEC
        && !v4_block_matrix_phase[ctx_i]
`endif
       ) ||
       (chain_req && own_lease && a[10]<2 && a[11]<2 && |mapping[ctx_i][slot] &&
`ifdef CN_CU_V4_EXEC
        v4_bank_reopen_ok[ctx_i] && r5_chain_supported
`else
        can_open && !(|already_open)
`ifdef CN_CU_R5_EXEC
        && r5_chain_supported
`endif
`endif
        ));
  wire valid_end=$onehot(selected_end);
  wire physical_ready=is_move ? mfe_ready_i : !local_valid;
  wire control_fire=accept && !is_move;
  wire cu_submit_valid=move_offer[ctx_i] || (control_legal && (phase_req || chain_req));
  for(genvar c=0;c<C;c++) begin : g_stage
`ifdef CN_CU_R5_EXEC
    // Redirect withdraws only unaccepted fields/offers, not ledger entries.
    wire discard=cancelling[c] || redirect_i[c];
`else
    wire discard=cancelling[c];
`endif
    cu_move_submit u_move(.clk_i(clk),.reset_ni(rst_n),.kill_i(discard),.context_live_i(current_i[c]),
`ifdef CN_CU_R5_EXEC
      // W1 seals the descriptor set for this owner. Parameter writes have
      // no binding selector; only the action resolves its binding generation.
      .epoch_i({owner_i[c],program_epoch_i[c],frame_gen_i[c]}),
`endif
      .owner_changed_i(entry_i[c]),.stage_valid_i(stage && live && ctx_i==1'(c)),.stage_field_i(field),.rs1_i(rs_i),
      .submit_valid_i(submit && live && is_move && ctx_i==1'(c)),.other_submit_fire_i(control_fire && ctx_i==1'(c)),
      .action_ok_i(live && action_valid_i),.dynamic_i(a[4][0]),.inbound_i(inbound),.event_i(event_id),
      .l2_base_i(a[6][31:0]),.frame_base_i(a[7][31:0]),.span_i(a[8][31:0]),.binding_match_i(bound),
      .readable_i(view.readable),.writable_i(view.writable),.binding_bytes_i(bind_cap_i[2][32:0]),
      .frame_bytes_i(frame_size_i[c][31:0]),.order_ok_i(1'b1),.credit_i(1'b1),.desc_ready_i(accept),
      .desc_valid_o(move_offer[c]),.instr_ready_o(move_ready[c]),.fault_o(move_fault[c]),.fire_o(),
      .l2_offset_o(ext[c]),.frame_offset_o(loc[c]),.length_o(bytes[c]));
  end
  logic [ROWS-1:0] m_live,m_write;word_t m_back[ROWS];logic [31:0] m_first[ROWS],m_bytes[ROWS];
  localparam int ORDER_SLOTS=ROWS+2*C+2;
  logic [ORDER_SLOTS*64-1:0] backing_bus;
  logic [ORDER_SLOTS*32-1:0] start_bus,len_bus;
  logic [2*C-1:0] core_write;
  logic [C-1:0][63:0] backing;
  logic [C-1:0] named,stable;
  logic [ROWS-1:0] move_named;
  logic [2*C-1:0] core_named;
  for(genvar c=0;c<C;c++) begin : g_placement
`ifdef CN_CU_R5_EXEC
    // W1 owns one non-overlapping Arena placement per live Context. The
    // shared CPU window is not itself a physical identity. Qualify the
    // compact key before comparing it, never truncate a wider generation.
    assign slot_ok[c]=owner_i[c].ctx.ctx_slot==64'(c) &&
        owner_i[c].ctx.ctx_generation[63:16]=='0 && frame_gen_i[c]!=0;
    wire resolved=slot_ok[c] && frame_gen_i[c][63:32]=='0;
    assign backing[c]={32'(c),frame_gen_i[c][31:0]};

    // Core and bridge summaries have no TaskKey pins. Hold their W1
    // authority across the entire continuous use, including the handoff
    // between ports. A MOVE starts its hold at acceptance, not one edge
    // later when FLIGHT is observable. Zero is never a committed Arena.
    owner_t held_owner;
    word_t held_epoch;
    logic [31:0] held_gen;
    logic held;
    wire using_frame=mfe_inflight_o[c] || |early_live_i[2*c+:2] ||
        (bridge_live_i[0] && bridge_ctx_i[0]==32'(c)) ||
        (bridge_live_i[1] && bridge_ctx_i[1]==32'(c));
    wire continuing=held && using_frame;
    wire acquire=using_frame || (accept && is_move && ctx_i==1'(c));
    always_ff @(posedge clk) begin
      if(!rst_n) held<=0;
      else begin
        held<=acquire;
        if(acquire && !continuing) begin
          held_owner<=owner_i[c];
          held_epoch<=program_epoch_i[c];
          held_gen<=current_i[c] && resolved ? frame_gen_i[c][31:0] : 32'd0;
        end
      end
    end
    assign stable[c]=!continuing || (held_owner==owner_i[c] && held_epoch==program_epoch_i[c] &&
                                   64'(held_gen)==frame_gen_i[c]);
    // Cancel revokes issue, not the matched old placement before drain.
    assign named[c]=resolved && stable[c] && (current_i[c] || (continuing && cancelling[c]));
`else
    assign backing[c]=64'(c);
    assign named[c]=1'b1;
    assign stable[c]=1'b1;
`endif
  end
  for(genvar i=0;i<ROWS;i++) begin : g_move_range
    assign backing_bus[i*64+:64]=m_back[i];
`ifdef CN_CU_R5_EXEC
    assign move_named[i]=named[i/EVENTS] && m_back[i]==backing[i/EVENTS];
`else
    assign move_named[i]=1'b1;
`endif
    assign start_bus[i*32+:32]=m_first[i];assign len_bus[i*32+:32]=m_bytes[i];
  end
  for(genvar i=0;i<2*C;i++) begin : g_core_range
    assign backing_bus[(ROWS+i)*64+:64]=backing[i/2];
    assign core_named[i]=named[i/2];
    assign core_write[i]=1'(i%2);
  end
  assign start_bus[ROWS*32+:2*C*32]=early_start_i;assign len_bus[ROWS*32+:2*C*32]=early_len_i;
  logic [1:0] bridge_known,bridge_ctx_known;
  for(genvar i=0;i<2;i++) begin
`ifdef CN_CU_R5_EXEC
    assign backing_bus[(ROWS+2*C+i)*64+:64]=backing[bridge_ctx_i[i][0]];
    assign bridge_ctx_known[i]=bridge_ctx_i[i]<C && named[bridge_ctx_i[i][0]];
`else
    assign backing_bus[(ROWS+2*C+i)*64+:64]=64'(bridge_ctx_i[i]);
    assign bridge_ctx_known[i]=bridge_ctx_i[i]<C;
`endif
    assign bridge_known[i]=bridge_len_i[i]>0 && bridge_len_i[i]<=32;
  end
  assign start_bus[(ROWS+2*C)*32+:64]=bridge_addr_i;
  assign len_bus[(ROWS+2*C)*32+:64]=bridge_len_i;
  helper_mfe_order #(.SLOTS(ORDER_SLOTS)) u_order(.offer_i(move_offer[ctx_i]),.sink_ready_i(mfe_ready_i),
    .inbound_i(inbound),.backing_known_i(live && named[ctx_i]),.backing_i(backing[ctx_i]),.start_i(cpu_start[31:0]),
    .length_i(bytes[ctx_i]),.live_i({bridge_live_i,early_live_i,m_live}),.write_i({bridge_write_i,core_write,m_write}),
    .mfe_i({{(2+2*C){1'b0}},{ROWS{1'b1}}}),.backing_known_old_i({bridge_ctx_known,core_named,move_named}),
    .interval_known_i({bridge_known,early_known_i,{ROWS{1'b1}}}),
    .backing_old_i(backing_bus),.start_old_i(start_bus),.length_old_i(len_bus),.safe_o(ordered),.desc_valid_o(),.desc_ready_o());
  logic [C-1:0] pending_park,release_valid,wait_success;event_key_t [C-1:0] park_key,release_key;
  logic [C-1:0][31:0] consumed;
`ifdef CN_CU_MULTI
  assign consumed_o=consumed;
`elsif CN_CU_R5_EXEC
  assign consumed_o=consumed;
`endif
`ifdef CN_CU_V4_EXEC
  assign wait_rel_valid_o=release_valid;
  assign wait_rel_ok_o=wait_success;
  assign wait_rel_key_o=release_key;
  assign phase_rel_o=phase_release;
`endif
  logic [C-1:0][1:0] phases;
  wire wait_taken=wait_valid_o && wait_ready_i && !wait_reject_i;
  wire direct=wait_taken && (wait_dok_i || wait_dfail_i);
  for(genvar c=0;c<C;c++) begin : g_ref
    // Only a descriptor still in FLIGHT owns a physical transfer. A
    // pending W6 acknowledgement is not another transfer or an END fence.
    assign mfe_inflight_o[c]=|m_live[c*EVENTS+:EVENTS];
    assign transfer_closed[c]=engine_closed_i[c] && end_drain_i[c] && !mfe_inflight_o[c];
    assign abort_ready[c]=transfer_closed[c] && operands_closed_i[c];
    task_key_t park_task;
    logic park_stored;
    wire park_owned=pending_park[c] && {park_key[c].ctx,park_task}==owner_i[c];
    wire park_apply=comp_valid_o && comp_ready_i && comp_key==park_key[c];
    // cancel_i also drives W6's synchronous, generation-matched void.
    // A W6 fault can suppress wake and disarm before or on this key's
    // store. Wait for both observations, in either order, to drop the
    // reference without success. Disarm alone cannot settle a live row.
    wire park_void=cancel_i[c] || (!armed_i[c] && (cancelling[c] || park_stored || park_apply));
    wire park_ok=armed_i[c] && wake_ok_i[c] && park_apply && comp_ok;
    wire park_done=park_owned && (park_void || park_ok || (armed_i[c] && wake_fail_i[c]));
    wire direct_here=direct && ctx_i==1'(c);
    assign release_valid[c]=park_done || direct_here;
    assign wait_success[c]=!cancelling[c] && (park_done ? park_ok : direct_here && wait_dok_i);
    assign release_key[c]=park_done ? park_key[c] : wait_key_o;
    // A pulse also cancels a move-only owner. Entry changes ownership
    // only after every old action has drained, including parked references.
    assign cancelling[c]=cancel_i[c] || (cancel_seen[c] && !entry_i[c]) ||
                         (phase_failed[c] && grant_owner[c]==owner_i[c]);
    assign live_lease[c]=active[c] && current_i[c] && grant_owner[c]==owner_i[c] && !cancelling[c];
    assign chain_active_o[c]=live_lease[c] && |(started[c] & ~chain_closing[c]);
    always_ff @(posedge clk) begin
      if(!rst_n || entry_i[c]) begin
        pending_park[c]<=0;issued[c]<=0;consumed[c]<=0;phases[c]<=0;cancel_seen[c]<=0;
      end
      else begin
        cancel_seen[c]<=cancelling[c] && outstanding_o[c];
        if(accept && ctx_i==1'(c)) begin issued[c][event_id]<=1;consumed[c][event_id]<=0;end
        if(release_valid[c]) begin pending_park[c]<=0;
          if(wait_success[c]) consumed[c][release_key[c].local_event_id[4:0]]<=1;end
        if(park_owned && park_apply) park_stored<=1;
        if(wait_taken && wait_park_i && ctx_i==1'(c)) begin
          pending_park[c]<=1;park_key[c]<=wait_key_o;park_task<=owner_i[c].task_key;park_stored<=0;
        end
        if(legacy_pass_o && legacy_fire_i && signal_phase && ctx_i==1'(c)) phases[c][index[0]]<=1;
      end
    end
  end
  logic term_local;assign term_local=local_valid;
  assign term_ready_o=!term_local;
  logic [C-1:0] ledger_occupied;
  logic [31:0] depword;assign depword=a[13][31:0];
  cu_move_ledger #(.CONTEXTS(C),.EVENTS(EVENTS),.INSTANCES(INSTANCES)) u_ledger(.clk,.rst_n,.submit_valid_i(cu_submit_valid),
    // The withdrawal edge is never itself a failure offer. Re-arbitrate
    // after cancel so a revoked local result cannot pin a ready peer.
    .local_settled_i(eff_abort_ready & cancel_seen),
    .submit_move_i(is_move),.dependencies_i(depword),.cancel_context_i(cancelling),.release_context_i(release_valid),
    .live_owner_i(owner_i),.context_release_key_i(release_key),.reserve_request_o(reserve_offer),
    .mfe_ready_i(physical_ready),.reserve_ready_i(alloc_can_i && !alloc_reject_i),
    .order_ok_i(!is_move || (stable[ctx_i] && ordered && (!inbound || input_allowed))),
    .submit_owner_i(owner_i[ctx_i]),.program_epoch_i(program_epoch_i[ctx_i]),.frame_gen_i(frame_gen_i[ctx_i]),
    .binding_gen_i(view.binding_generation),.submit_event_i(event_id),.inbound_i(inbound),.backing_i(backing[ctx_i]),
    .range_start_i(cpu_start[31:0]),.range_bytes_i(bytes[ctx_i]),.submit_fault_o(ledger_fault),
    .desc_valid_o(desc_offer),.accept_o(accept),.txn_o(tag),.alloc_key_o,
    .terminal_i(local_valid || (term_valid_i && term_ready_o)),.terminal_txn_i(term_local ? local_tag : term_i.txn_id),
    .terminal_move_i(!term_local),
    .terminal_ok_i(term_local ? local_ok : term_i.final_state==MFE_COMPLETED),.stale_terminal_o(ledger_error),
    .publish_valid_o(ledger_publish),.publish_ready_i(comp_valid_o && comp_ready_i),.publish_key_o(comp_key),
    .publish_owner_o(publish_owner),.publish_program_epoch_o(),.publish_frame_gen_o(),.publish_binding_gen_o(),
    .publish_ok_o(ledger_success),
    .wait_valid_i(waiting && live && !wait_before_end),.w6_wait_accept_i(wait_taken),.wait_owner_i(owner_i[ctx_i]),.wait_event_i(index),
    .wait_fault_o(ledger_wait_fault),.wait_can_issue_o(ledger_wait_ok),.wait_key_o,.cancel_valid_o,.cancel_ready_i(1'b1),
    .cancel_txn_o,.occupied_o(ledger_occupied),.range_live_o(m_live),.range_write_o(m_write),
    .range_backing_o(m_back),.range_start_o(m_first),.range_bytes_o(m_bytes));
  // The physical result in the ledger is immutable. Cancel revokes an
  // unacknowledged success offer, not the action: withdraw VALID on that
  // edge, then offer only failure under the same key. An already stored
  // terminal is never selected again. Only W6 application retires an offer.
  wire publish_ctx=comp_key.ctx.ctx_slot[0];
  wire revoke=ledger_success && cancelling[publish_ctx];
  assign comp_valid_o=ledger_publish && publish_owner==owner_i[publish_ctx] &&
                      !(revoke && !cancel_seen[publish_ctx]);
  assign comp_ok=ledger_success && !revoke;
  assign comp_o='{key:comp_key,status:comp_ok?EV_DONE:EV_ERROR,producer_id:CU_ACTION_PRODUCER,error_code:comp_ok?0:64'(ERR_PROTOCOL)};
  assign alloc_valid_o=reserve_offer && physical_ready;
  assign alloc_kind_o=is_move ? EV_KIND_TRANSFER_DONE : EV_KIND_REGION_DONE;
  assign wait_valid_o=ledger_wait_ok;
  assign mfe_valid_o=desc_offer && is_move;
  always_comb mfe_o='{txn_id:tag,src_kind:inbound?KIND_EXT:KIND_LOCAL,dst_kind:inbound?KIND_LOCAL:KIND_EXT,
    binding_id:view.binding_id[31:0],binding_generation:view.binding_generation[31:0],binding_offset:ext[ctx_i],
    local_offset:loc[ctx_i],bytes:bytes[ctx_i],ctx_slot:32'(ctx_i),ctx_generation:owner_i[ctx_i].ctx.ctx_generation[31:0],
    arena_generation:frame_gen_i[ctx_i][31:0],scope_epoch:32'd0};
  // A stale END is consumed as RSP_FAULT, never as a drain completion for the current owner.
`ifdef CN_CU_V4_EXEC
  wire end_ready=v4_end_ready[ctx_i];
`else
  wire end_ready=live && valid_end && transfer_closed[ctx_i] && !local_valid;
`endif
  // W1 reserves the entire Task budget before admission. Thus an inactive
  // owner's legal request always fits, and grant and W6 allocation are atomic.
  // Cancellation uses the same local terminal port as END, one record at a time.
  always_comb begin
    logic busy;
    busy=local_valid || (ending && end_ready) || (control_fire && phase_req);
    abort_chain='0;
    for(int c=0;c<C;c++) for(int s=0;s<CHAINS;s++) begin
      if(!busy && active[c] && cancelling[c] && grant_owner[c]==owner_i[c] && started[c][s] && !chain_closing[c][s] &&
         eff_abort_ready[c]) begin
        abort_chain[c][s]=1;
        busy=1;
      end
    end
  end
  for(genvar c=0;c<C;c++) begin : g_phase
    wire selected=ctx_i==1'(c);
    wire terminal=active[c] && comp_valid_o && comp_ready_i;
    assign budget[c]=2'(task_pairs_i[c]);
    assign phase_fire[c]=selected && control_fire && phase_req;
`ifdef CN_CU_R5_EXEC
    // The grant reserves capacity. Only its own successful WAIT authorizes
    // an operand read, even if a later event reuses the same local ID.
    assign granted_phase_o[c]=phase_waited[c] ? permitted_phase[c] : 6'h3f;
    always_ff @(posedge clk) begin
      if(!rst_n || entry_i[c] || phase_fire[c] || phase_release[c]) phase_waited[c]<=0;
      else if(active[c] && wait_success[c] && release_key[c]==phase_keys[c]) phase_waited[c]<=1;
    end
`ifndef CN_CU_MULTI
    assign phase_id_o[c]=active[c] ? grant_id[c] : '0;
    for(genvar s=0;s<2;s++) assign mapping_o[c][s]=4'(mapping[c][s]);
`endif
    // A fill may precede AM acquisition. Its anticipated chain occurrence
    // becomes live on the corresponding accepted open, never on a selector.
    for(genvar b=0;b<10;b++) begin : g_occurrence
      logic [63:0] opened;
      always_ff @(posedge clk) begin
        if(!rst_n || entry_i[c]) opened<='0;
        else if(open_o[c] && chain_ordinal_i==6'(b)) opened<=opened+64'd1;
      end
      assign incarnation_o[c][b]=active_chains_o[c][b] ? opened : opened+64'd1;
    end
    always_comb begin
      parent_route_o[c]='0;
      parent_txn_o[c]='0;
      for(int s=0;s<CHAINS;s++) begin
        if(live_lease[c] && started[c][s] && !chain_closing[c][s] &&
           chain_numbers[c][s]==parent_chain_o[c]) begin
          parent_route_o[c]=4'(routes[c][s]);
          parent_txn_o[c]=chain_tags[c][s];
        end
      end
    end
    always_ff @(posedge clk) begin
      if(!rst_n || entry_i[c] || phase_release[c]) permitted_phase[c]<=0;
      else if(phase_fire[c]) permitted_phase[c]<=phase_ordinal_i;
    end
    assign open_o[c]=|consume[c];
    always_comb begin
      active_chains_o[c]='0;
      for(int s=0;s<CHAINS;s++) if(live_lease[c] && started[c][s] && !chain_closing[c][s] &&
          chain_numbers[c][s]<10) active_chains_o[c][chain_numbers[c][s][3:0]]=1;
    end
`ifdef CN_CU_MULTI
    assign parent_chain_o[c]=selected_block_o[c];
`else
`ifdef CN_CU_V4_EXEC
    assign parent_chain_o[c]=(started[c][0] && !chain_closing[c][0]) ? chain_numbers[c][0] :
                             ((started[c][2] && !chain_closing[c][2]) ? chain_numbers[c][2] : chain_numbers[c][0]);
    assign drained[c]={1'b0,direct_drained_i[c][1],1'b0,direct_drained_i[c][0]};
    assign chain_drain_started[c]={1'b0,n1_drain_started_i[c][1],1'b0,n1_drain_started_i[c][0]};
    assign n1_live_lease_o[c]=live_lease[c];
    assign n1_open_o[c]={started[c][2],started[c][0]};
    assign n1_closing_o[c]={chain_closing[c][2],chain_closing[c][0]};
    assign n1_ord_o[c]={chain_numbers[c][2],chain_numbers[c][0]};
    assign n1_txn_o[c]={chain_tags[c][2],chain_tags[c][0]};
`else
    assign parent_chain_o[c]=chain_numbers[c][0];
    assign drained[c]={1'b0,direct_drained_i[c]};
`endif
`endif
`endif
    assign phase_ack[c]=terminal && comp_key==phase_keys[c];
    // The phase's own W6 record can trail a chain (e.g. a dependent
    // producer). Track the last durable edge, not the order of the offers.
    wire phase_durable=phase_stored[c] || phase_ack[c];
`ifdef CN_CU_V4_EXEC
    logic [CHAINS-1:0] selected_end_c,already_open_c;
    logic [1:0] end_slot_c;
    logic [5:0] end_ord_c;
    logic valid_end_c;
    always_comb begin
      selected_end_c='0;
      already_open_c='0;
      end_slot_c=2'd0;
      end_ord_c=6'h3f;
      for(int s=0;s<CHAINS;s++) begin
        logic reusable_cs;
        reusable_cs=chain_closing[c][s] && chain_published[c][s] && chain_waited[c][s];
        selected_end_c[s]=live_lease[c] && started[c][s] && !chain_closing[c][s] &&
                          drained[c][s] && ({1'b0,index}==chain_numbers[c][s]);
        already_open_c[s]=live_lease[c] && started[c][s] && !reusable_cs &&
                          (chain_ordinal_i==chain_numbers[c][s]);
        if(selected_end_c[s]) begin
          end_slot_c=2'(s);
          end_ord_c=chain_numbers[c][s];
        end
      end
      valid_end_c=$onehot(selected_end_c);
    end
    assign end_query_txn_o[c]=valid_end_c ? chain_tags[c][end_slot_c] : 32'd0;

    wire [32:0] frame_lo_c={1'b0,frame_cpu_i};
    wire [32:0] frame_hi_c=frame_lo_c+{1'b0,frame_size_i[c][31:0]};
    wire frame_bounds_ok_c=(frame_size_i[c][63:32]==32'd0) &&
                           (frame_size_i[c][31:0]!=32'd0) &&
                           (frame_size_i[c][31:0]<=32'd32768) &&
                           (frame_hi_c<=33'h1_0000_0000);
    wire [32:0] stk_lo_c=frame_lo_c+{1'b0,stack_low_i[c]};
    wire [32:0] stk_hi_c=frame_lo_c+{1'b0,stack_top_i[c]};
    wire has_stack_c=(stack_low_i[c]<stack_top_i[c]);

    logic [1023:0] s_vis_mask_c,v_vis_mask_c;
    logic s_vis_oob_c,v_vis_oob_c;
    always_comb begin : comb_v4_vis_masks
      logic [32:0] lo,hi,off_lo,off_hi_m1;
      logic [9:0] ln_lo,ln_hi;
      logic [4:0] vf,vl;
      logic vfound;
      s_vis_mask_c=1024'd0; s_vis_oob_c=1'b0;
      v_vis_mask_c=1024'd0; v_vis_oob_c=1'b0;
      lo=33'd0; hi=33'd0; off_lo=33'd0; off_hi_m1=33'd0;
      ln_lo=10'd0; ln_hi=10'd0; vf=5'd0; vl=5'd0; vfound=1'b0;
      if(s_vis_valid_i[c] && (s_vis_gen_i[c]==owner_i[c].ctx.ctx_generation[15:0]) &&
         (s_vis_bc_i[c]!=3'd0)) begin
        lo={1'b0,s_vis_addr_i[c]};
        hi=lo+{30'd0,s_vis_bc_i[c]};
        if(!(has_stack_c && (lo>=stk_lo_c) && (hi<=stk_hi_c))) begin
          if(!frame_bounds_ok_c || (lo<frame_lo_c) || (hi>frame_hi_c)) begin
            s_vis_oob_c=1'b1;
          end else begin
            off_lo=lo-frame_lo_c;
            off_hi_m1=(hi-33'd1)-frame_lo_c;
            ln_lo=off_lo[14:5];
            ln_hi=off_hi_m1[14:5];
            s_vis_mask_c=(~1024'd0 << ln_lo) & (~1024'd0 >> (10'd1023 - ln_hi));
          end
        end
      end
      if(v_vis_valid_i[c] && (v_vis_gen_i[c]==owner_i[c].ctx.ctx_generation[15:0]) &&
         (v_vis_mask_i[c]!=32'd0)) begin
        for(int b=0;b<32;b++) begin
          if(v_vis_mask_i[c][b]) begin
            if(!vfound) begin vf=5'(b); vfound=1'b1; end
            vl=5'(b);
          end
        end
        lo={1'b0,v_vis_addr_i[c]}+{28'd0,vf};
        hi={1'b0,v_vis_addr_i[c]}+{28'd0,vl}+33'd1;
        if(!(has_stack_c && (lo>=stk_lo_c) && (hi<=stk_hi_c))) begin
          if(!frame_bounds_ok_c || (lo<frame_lo_c) || (hi>frame_hi_c)) begin
            v_vis_oob_c=1'b1;
          end else begin
            off_lo=lo-frame_lo_c;
            off_hi_m1=(hi-33'd1)-frame_lo_c;
            ln_lo=off_lo[14:5];
            ln_hi=off_hi_m1[14:5];
            v_vis_mask_c=(~1024'd0 << ln_lo) & (~1024'd0 >> (10'd1023 - ln_hi));
          end
        end
      end
    end

    wire [EVENTS-1:0] m_live_c=m_live[c*EVENTS+:EVENTS];
    wire [EVENTS-1:0] move_ev_bit_c=(accept && is_move && selected) ? (32'd1 << event_id) : 32'd0;
    always_ff @(posedge clk) begin
      if(!rst_n || entry_i[c] || phase_release[c]) begin
        phase_dep_mfe[c]<='0;
        for(int s=0;s<CHAINS;s++) begin
          chain_dep_mfe[c][s]<='0;
          chain_dep_unissued[c][s]<='0;
          wr_line_q[c][s]<=1024'd0;
          wr_oob_q[c][s]<=1'b0;
        end
      end else begin
        if(grant[c]) phase_dep_mfe[c]<=a[13][31:0] & m_live_c;
        else         phase_dep_mfe[c]<=phase_dep_mfe[c] & m_live_c;
        for(int s=0;s<CHAINS;s++) begin
          if(consume[c][s]) begin
            chain_dep_mfe[c][s]<=(phase_dep_mfe[c] & m_live_c) | (a[13][31:0] & m_live_c);
            chain_dep_unissued[c][s]<=a[13][31:0] & ~m_live_c & ~issued[c] & ~consumed[c];
            wr_line_q[c][s]<=1024'd0;
            wr_oob_q[c][s]<=1'b0;
          end else begin
            logic [EVENTS-1:0] dep_mfe_set;
            dep_mfe_set=chain_dep_unissued[c][s] & move_ev_bit_c;
            chain_dep_mfe[c][s]<=(chain_dep_mfe[c][s] & m_live_c) | dep_mfe_set;
            chain_dep_unissued[c][s]<=chain_dep_unissued[c][s] & ~move_ev_bit_c & ~consumed[c];
            if(started[c][s] && !chain_closing[c][s] && chain_drain_started[c][s]) begin
              wr_line_q[c][s]<=wr_line_q[c][s] | s_vis_mask_c | v_vis_mask_c;
              wr_oob_q[c][s]<=wr_oob_q[c][s] | s_vis_oob_c | v_vis_oob_c;
            end
          end
        end
      end
    end

    wire end_track_en_c=started[c][end_slot_c] && !chain_closing[c][end_slot_c] &&
                        chain_drain_started[c][end_slot_c];
    wire [1023:0] eff_wr_line_c=wr_line_q[c][end_slot_c] |
                                (end_track_en_c ? (s_vis_mask_c | v_vis_mask_c) : 1024'd0);
    wire eff_wr_oob_c=wr_oob_q[c][end_slot_c] |
                      (end_track_en_c ? (s_vis_oob_c | v_vis_oob_c) : 1'b0);
    logic mfe_conflict_c;
    always_comb begin : comb_v4_mfe_conflict
      logic [32:0] mlo,mhi,moff_lo,moff_hi_m1;
      logic [9:0] mln_lo,mln_hi;
      logic [1023:0] mfe_line_mask;
      mfe_conflict_c=1'b0;
      mlo=33'd0; mhi=33'd0; moff_lo=33'd0; moff_hi_m1=33'd0;
      mln_lo=10'd0; mln_hi=10'd0; mfe_line_mask=1024'd0;
      for(int e=0;e<EVENTS;e++) begin
        int idx;
        idx=c*EVENTS+e;
        if(m_live[idx]) begin
          if(eff_wr_oob_c || !frame_bounds_ok_c || !move_named[idx] || (m_bytes[idx]==32'd0)) begin
            mfe_conflict_c=1'b1;
          end else begin
            mlo={1'b0,m_first[idx]};
            mhi=mlo+{1'b0,m_bytes[idx]};
            if((mlo<frame_lo_c) || (mhi>frame_hi_c)) begin
              mfe_conflict_c=1'b1;
            end else begin
              moff_lo=mlo-frame_lo_c;
              moff_hi_m1=(mhi-33'd1)-frame_lo_c;
              mln_lo=moff_lo[14:5];
              mln_hi=moff_hi_m1[14:5];
              mfe_line_mask=(~1024'd0 << mln_lo) & (~1024'd0 >> (10'd1023 - mln_hi));
              if(|(eff_wr_line_c & mfe_line_mask)) mfe_conflict_c=1'b1;
            end
          end
        end
      end
    end

    wire dep_mfe_inflight_c=|(chain_dep_mfe[c][end_slot_c] & m_live_c);
    wire chain_operand_closed_c=(end_ord_c<6'd10) ? !chain_operand_busy_i[c][end_ord_c[3:0]] : 1'b0;
    wire store_fence_closed_c=!early_live_i[2*c+1] &&
        !(bridge_live_i[0] && bridge_write_i[0] && (bridge_ctx_i[0]==32'(c))) &&
        !(bridge_live_i[1] && bridge_write_i[1] && (bridge_ctx_i[1]==32'(c)));
    wire mfe_disjoint_inflight_c=mfe_inflight_o[c] && !mfe_conflict_c && !dep_mfe_inflight_c;
    wire peer_mfe_inflight_c=(C>1) ? mfe_inflight_o[(c==0) ? 1 : 0] : 1'b0;
    wire sibling_engine_busy_c=!engine_closed_i[c] && chain_settled_i[c];

    cu_v4_end_gate u_v4_end_gate(
      .live_i(selected && live),
      .valid_end_i(valid_end_c),
      .local_busy_i(local_valid),
      .placement_ok_i(named[c]),
      .chain_engine_closed_i(chain_settled_i[c]),
      .chain_operand_closed_i(chain_operand_closed_c),
      .store_fence_closed_i(store_fence_closed_c),
      .mfe_conflict_i(mfe_conflict_c),
      .dep_mfe_inflight_i(dep_mfe_inflight_c),
      .mfe_disjoint_inflight_i(mfe_disjoint_inflight_c),
      .peer_mfe_inflight_i(peer_mfe_inflight_c),
      .sibling_engine_busy_i(sibling_engine_busy_c),
      .live_lease_i(live_lease[c]),
      .cancelling_i(cancelling[c]),
      .slot_open_or_sibling_running_i(!(|slot_routes[c][slot]) || slot_running[c][slot]),
      .already_open_i(|already_open_c),
      .bank_started_i(started[c][chain_index]),
      .bank_closing_i(chain_closing[c][chain_index]),
      .bank_published_i(chain_published[c][chain_index]),
      .bank_waited_i(chain_waited[c][chain_index]),
      .phase_durable_i(phase_durable),
      .global_engine_closed_i(engine_closed_i[c]),
      .global_backend_drained_i(end_drain_i[c]),
      .any_ctx_mfe_inflight_i(mfe_inflight_o[c]),
      .global_operands_closed_i(operands_closed_i[c]),
      .end_ready_o(v4_end_ready[c]),
      .bank_reopen_ok_o(v4_bank_reopen_ok[c]),
      .phase_settle_ok_o(v4_phase_settle_ok[c]),
      .abort_ready_o(v4_abort_ready[c])
    );
    assign group_ready[c]={2{v4_phase_settle_ok[c]}};

    always_ff @(posedge clk) begin
      if(!rst_n || entry_i[c] || !current_i[c] || cancel_i[c] || cancelling[c] || phase_fire[c]) begin
        v4_phase_done_valid_q[c]<=1'b0;
        v4_phase_done_ord_q[c]<=6'd0;
        v4_phase_done_gen_q[c]<=64'd0;
      end else if(phase_release[c] && !cancelling[c] && !phase_failed[c]) begin
        v4_phase_done_valid_q[c]<=1'b1;
        v4_phase_done_ord_q[c]<=permitted_phase[c];
        v4_phase_done_gen_q[c]<=grant_id[c];
      end
      if(!rst_n || entry_i[c] || !current_i[c]) begin
        v4_last_use_locked_q[c]<=1'b0;
      end else begin
        v4_last_use_locked_q[c]<=v4_lu_lock_next[c];
      end
    end
`ifdef CN_CU_MULTI
    wire v4_select_pending_c=pending_o[c];
`else
    wire v4_select_pending_c=1'b0;
`endif
    wire v4_phase_released_c=v4_phase_done_valid_q[c] && current_i[c] &&
                             !cancelling[c] && !active[c] &&
                             engine_closed_i[c] && operands_closed_i[c];
    wire v4_phase_ord_match_c=v4_phase_done_valid_q[c] &&
                              (v4_phase_done_ord_q[c]==last_use_phase_i[c]);
    wire v4_wait_mask_complete_c=(last_use_wait_mask_i[c]!=32'd0) &&
                                 ((consumed[c] & last_use_wait_mask_i[c])==last_use_wait_mask_i[c]);
    wire v4_writebacks_closed_c=store_fence_closed_c && (lsu_outstanding_i[c]==32'd0);
    wire v4_granted_pairs_nz_c=(budget[c]!=2'd0);

    cu_v4_last_use_gate u_v4_last_use_gate(
      .last_use_enable_i(last_use_enable_i[c]),
      .already_locked_i(v4_last_use_locked_q[c]),
      .phase_released_i(v4_phase_released_c),
      .phase_ordinal_match_i(v4_phase_ord_match_c),
      .wait_mask_complete_i(v4_wait_mask_complete_c),
      .select_pending_i(v4_select_pending_c),
      .writebacks_closed_i(v4_writebacks_closed_c),
      .granted_pairs_nz_i(v4_granted_pairs_nz_c),
      .trigger_lock_o(v4_lu_trigger[c]),
      .lock_next_o(v4_lu_lock_next[c]),
      .block_matrix_phase_o(v4_block_matrix_phase[c])
    );
    assign v4_last_use_fire_o[c]=v4_lu_trigger[c];
    assign v4_last_use_locked_o[c]=v4_last_use_locked_q[c];
    assign v4_last_use_phase_gen_o[c]=v4_phase_done_gen_q[c];
    assign v4_last_use_pairs_o[c]=budget[c];
`else
    assign group_ready[c]=settled[c] & {2{phase_durable}};
`endif
    assign fail_stored[c]=active[c] && cancelling[c] && eff_abort_ready[c] && phase_durable &&
                          !(|(started[c] & ~(chain_published[c] | terminal_ack[c])));
    for(genvar s=0;s<CHAINS;s++) begin : g_chain
`ifdef CN_CU_DUAL_BANK
      // The group owns the instance mapping. Keep each bank's observation
      // visible through its terminal, until recycle or whole-group release.
      assign routes[c][s]=started[c][s] ? slot_routes[c][s%2] : '0;
      always_ff @(posedge clk) begin
        if(!rst_n || phase_release[c]) begin started[c][s]<=0;chain_waited[c][s]<=0;end
        else if(consume[c][s]) begin started[c][s]<=1;chain_waited[c][s]<=0;end
        else if(wait_success[c] && started[c][s] && release_key[c]==chain_keys[c][s]) chain_waited[c][s]<=1;
      end
`else
      assign routes[c][s]=slot_routes[c][s];
      assign started[c][s]=|routes[c][s];
`endif
      assign chain_fire[c][s]=selected && control_fire && chain_req && chain_index==$bits(chain_index)'(s);
      assign consume[c][s]=chain_fire[c][s] && (slot_consume[c][s%2] || |slot_routes[c][s%2]);
      assign chain_end[c][s]=selected && ending && end_ready && selected_end[s];
      assign terminal_ack[c][s]=terminal && chain_closing[c][s] && !chain_published[c][s] && comp_key==chain_keys[c][s];
    end
    // The group sees one first-open, one last-END and one last-W6 per slot.
    // An earlier bank terminal cannot close a running sibling's slot.
    for(genvar s=0;s<2;s++) begin : g_slot
      localparam logic [CHAINS-1:0] MASK=CHAINS'(4'b0101) << s;
      wire [CHAINS-1:0] running=MASK & started[c] & ~chain_closing[c];
      wire [CHAINS-1:0] owed=MASK & started[c] & ~chain_published[c];
      assign slot_running[c][s]=|running;
      assign slot_fire[c][s]=|(MASK & chain_fire[c]) && !(|slot_routes[c][s]);
      assign slot_end[c][s]=|running && !(|(running & ~chain_end[c]));
      assign slot_stored[c][s]=|owed && !(|(owed & ~terminal_ack[c])) && comp_ok && !cancelling[c];
      // Prior stores were already fenced by END. A subsequent RVV instruction
      // cannot lengthen the old lease or make the next legal phase look nested.
      assign settled[c][s]=engine_closed_i[c] && operands_closed_i[c];
    end
  end
  vme_phase_group #(.INSTANCES(INSTANCES)) u_group(
    .clk,.rst_n,.live_i(current_i),.cancel_i,.request_i(phase_fire),.producers_ready_i({C{producers_ready}}),
    .fail_stored_i(fail_stored),.owner_i,.request_owner_i(owner_i),.completion_owner_i(owner_i),
    .pairs_i(budget),.demand_i({C{a[9][1:0]}}),.phase_i({C{64'(tag)+64'd1}}),.completion_phase_i(grant_id),
    .available_i(~(owned[0] | owned[1])),.chain_i(slot_fire),.end_i(slot_end),.stored_i(slot_stored),.settled_i(group_ready),
    .grant_o(grant),.park_o(),.wake_o(),.reject_o(phase_reject),.release_o(phase_release),.stale_o(),
    .consume_o(slot_consume),.active_o(active),.waiting_o(),.failed_o(phase_failed),.instances_o(owned),.mapping_o(mapping),
    .route_o(slot_routes),.granted_phase_o(grant_id),.granted_owner_o(grant_owner)
`ifdef CN_CU_V4_EXEC
    ,.last_use_locked_i(v4_block_matrix_phase)
`endif
  );
  always_ff @(posedge clk) begin
    if(!rst_n) begin
      chain_numbers<='0;chain_banks<='0;chain_tags<='0;chain_keys<='0;phase_keys<='0;
      chain_closing<='0;chain_published<='0;phase_stored<='0;
      local_valid<=0;local_ok<=0;local_tag<=0;end
    else begin
      local_valid<=0;
      assert ((grant==phase_fire) && (consume==chain_fire) && !(|phase_reject));
      assert ($onehot0(terminal_ack));
`ifdef CN_CU_V4_EXEC
      for(int c=0;c<C;c++) for(int s=0;s<CHAINS;s++)
        assert (!started[c][s] || chain_tags[c][s]!=32'd0);
`endif
      for(int c=0;c<C;c++) begin
        if(grant[c]) begin
          phase_keys[c]<=alloc_key_o;phase_stored[c]<=0;
          local_valid<=1;local_ok<=1;local_tag<=tag;
        end
        if(phase_ack[c]) phase_stored[c]<=1;
        for(int s=0;s<CHAINS;s++) begin
          if(consume[c][s]) begin
            chain_closing[c][s]<=0;chain_published[c][s]<=0;
            chain_keys[c][s]<=alloc_key_o;chain_tags[c][s]<=tag;
            chain_numbers[c][s]<=chain_ordinal_i;chain_banks[c][s]<=a[11][0];
          end
          if(chain_end[c][s] || abort_chain[c][s]) begin
            local_valid<=1;local_ok<=chain_end[c][s];local_tag<=chain_tags[c][s];chain_closing[c][s]<=1;
          end
          if(terminal_ack[c][s]) chain_published[c][s]<=1;
          if(phase_release[c]) begin chain_closing[c][s]<=0;chain_published[c][s]<=0;end
        end
      end
    end
  end
  assign outstanding_o=ledger_occupied | active;
`ifdef CN_CU_MULTI
  wire selecting=present && select_i;
  logic [C-1:0] can_select,select_error,route_fault;
  logic [C-1:0][3:0] reject;
  assign release_valid_o=|terminal_ack;
  always_comb begin
    release_txn_o='0;
    for(int c=0;c<C;c++) for(int s=0;s<CHAINS;s++)
      if(terminal_ack[c][s]) release_txn_o=chain_tags[c][s];
  end
  assign select_fire_o=selecting && live && can_select[ctx_i] && !select_error[ctx_i];
  assign reject_o=reject[0] | reject[1];
  assign any_protocol_error_o=ledger_error || |route_fault;
  for(genvar c=0;c<C;c++) begin : g_parent
    assign phase_id_o[c]=active[c] ? grant_id[c] : '0;
    for(genvar s=0;s<2;s++) assign mapping_o[c][s]=4'(mapping[c][s]);
    assign idle_o[c]=!(|(owned[c] & busy_i[INSTANCES-1:0]));
    cu_parent_route #(.INSTANCES(INSTANCES),.CHAINS(CHAINS)) u_route(
      .clk,.rst_n,.live_i(live_lease[c]),.cancel_i(cancel_i[c]),.redirect_i(redirect_i[c]),.release_i(phase_release[c]),
      .epoch_i(program_epoch_i[c]),.phase_i(grant_id[c]),.text_base_i(text_base_i[c]),
      .generation_i(owner_i[c].ctx.ctx_generation[15:0]),.open_i(consume[c]),.closing_i(chain_closing[c]),
      .bank_i(chain_banks[c]),.routes_i(routes[c]),.ordinal_i(chain_numbers[c]),.transaction_i(chain_tags[c]),
      .select_i(selecting && live && ctx_i==1'(c)),.authorized_i(operation_valid_i),
`ifdef CN_CU_R5_EXEC
      .open_mask_i(chain_i[6][15:0]),
      .row_i(index),.operation_i({64'd0,operation_i}),.select_pc_i,.select_seq_i(issue_seq_i),
`else
      .row_i(index),.operation_i,.select_pc_i,.select_seq_i(issue_seq_i),
`endif
      .select_ready_o(can_select[c]),.select_error_o(select_error[c]),.armed_o(pending_o[c]),
      .row_o(selected_row_o[c]),.group_o(selected_group_o[c]),.route_o(route_o[c]),
      .selected_bank_o(selected_bank_o[c]),.selected_txn_o(selected_txn_o[c]),
      .selected_block_o(selected_block_o[c]),
      .accept_i(accept_i & ~(accept_ctx_i ^ {4{1'(c)}})),.step_i(accept_step_i),.tag_i(accept_tag_i),.pc_i(accept_pc_i),
      .settle_i(settle_i & ~(settle_ctx_i ^ {4{1'(c)}})),.settle_fire_i,.settle_tag_i,
      .mtype_i(settle_mtype_i),.vtype_i(settle_vtype_i),.drain_i(settle_drain_i),.mt_i(settle_mt_i),
`ifdef CN_CU_V4_EXEC
      .drain_started_o(chain_drain_started[c]),
`endif
      .reject_o(reject[c]),.drained_o(drained[c]),.fault_o(route_fault[c]));
  end
`else
`ifndef CN_CU_R5_EXEC
  assign drained='1;
`endif
  assign any_protocol_error_o=ledger_error;
`ifdef CN_CU_V4_EXEC
  assign release_valid_o=|terminal_ack;
  always_comb begin
    release_txn_o='0;
    for(int c=0;c<C;c++) for(int s=0;s<CHAINS;s++)
      if(terminal_ack[c][s]) release_txn_o=chain_tags[c][s];
  end
  logic [C-1:0][31:0] last_pub_chain_tag;
  logic [C-1:0][5:0]  last_pub_chain_num;
  always_ff @(posedge clk) begin
    if(!rst_n) begin
      last_pub_chain_tag<='0;last_pub_chain_num<='0;
    end else begin
      for(int c=0;c<C;c++) begin
        if(phase_release[c]) begin
          last_pub_chain_tag[c]<='0;last_pub_chain_num[c]<='0;
        end else begin
          for(int s=0;s<CHAINS;s++) begin
            if(terminal_ack[c][s]) begin
              last_pub_chain_tag[c]<=chain_tags[c][s];
              last_pub_chain_num[c]<=chain_numbers[c][s];
            end
          end
        end
      end
    end
  end
  // Existing single-instance probe reads these projections, never the other way around.
  wire lease_busy=|active;
  wire lease_ctx=active[1];
  wire lease_chain=|started[lease_ctx];
  wire owner_t lease_owner=grant_owner[lease_ctx];
  wire [31:0] chain_tag=(started[lease_ctx][0] && !chain_closing[lease_ctx][0]) ? chain_tags[lease_ctx][0] :
                        ((started[lease_ctx][2] && !chain_closing[lease_ctx][2]) ? chain_tags[lease_ctx][2] :
                         ((last_pub_chain_tag[lease_ctx]!=32'd0) ? last_pub_chain_tag[lease_ctx] : chain_tags[lease_ctx][0]));
  wire [5:0] chain_number=(started[lease_ctx][0] && !chain_closing[lease_ctx][0]) ? chain_numbers[lease_ctx][0] :
                          ((started[lease_ctx][2] && !chain_closing[lease_ctx][2]) ? chain_numbers[lease_ctx][2] :
                           ((last_pub_chain_tag[lease_ctx]!=32'd0) ? last_pub_chain_num[lease_ctx] : chain_numbers[lease_ctx][0]));
`else
  // Existing single-instance probe reads these projections, never the other way around.
  wire lease_busy=|active;
  wire lease_ctx=active[1];
  wire lease_chain=started[lease_ctx][0];
  wire owner_t lease_owner=grant_owner[lease_ctx];
  wire [31:0] chain_tag=chain_tags[lease_ctx][0];
  wire [5:0] chain_number=chain_numbers[lease_ctx][0];
`endif
`endif
  always_comb begin
    legacy_pass_o=0;ready_o=0;fault_o=0;rsp_o=RSP_OK;
    if(present) begin
      if(!live) fault_o=1;
`ifdef CN_CU_MULTI
      else if(selecting) begin ready_o=can_select[ctx_i];fault_o=select_error[ctx_i];end
`endif
      else if(stage) begin fault_o=move_fault[ctx_i];ready_o=move_ready[ctx_i];end
      else if(submit) begin
        fault_o=!action_valid_i || (is_move ? move_fault[ctx_i] : !control_legal) || ledger_fault || alloc_reject_i;
        ready_o=accept;
      end else if(ending) begin fault_o=!valid_end;ready_o=end_ready;end
      else if(waiting) begin fault_o=wait_before_end || ledger_wait_fault || wait_reject_i || wait_dfail_i;
        ready_o=wait_taken;rsp_o=wait_park_i ? RSP_PARK : RSP_OK;end
      else if(signal_phase) begin
        if(index>1 || phases[ctx_i][index[0]] || (index[0] && !phases[ctx_i][0]) ||
           (((index[0]?output_mask_i:input_mask_i) & ~consumed[ctx_i])!=0)) fault_o=1;
        else legacy_pass_o=1;
      end else if(stop) begin
        if(index!=0 || phases[ctx_i]!=3 || outstanding_o[ctx_i]) fault_o=1;else legacy_pass_o=1;
      end else fault_o=1;
      if(fault_o) begin ready_o=1;rsp_o=RSP_FAULT;end
    end
  end
`ifdef CN_CU_V4_EXEC
  wire _v4_unused_legacy = &{1'b0, transfer_closed, abort_ready, settled, can_open, already_open};
`endif
endmodule
`ifdef CN_CU_DUAL_BANK
`undef CN_CU_DUAL_BANK
`endif
