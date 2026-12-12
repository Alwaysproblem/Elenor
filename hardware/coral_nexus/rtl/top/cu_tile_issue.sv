// Shared native helper head; one private parameter record per Context. The table reader provides
// only the selected linked slot's trusted rows; live W1 descriptors supply physical ownership.
`timescale 1ns/1ps
module cu_tile_issue import c033_event_pkg::*; import c032_mfe_pkg::*; import c040_endpoint_pkg::*; import c038_scalar_pkg::*; #(
  parameter int C=2,D=32
)(input logic clk,rst_n,exec_i,valid_i,ctx_i,input logic [31:0] inst_i,rs_i,frame_cpu_i,
  input logic [C-1:0] current_i,entry_i,cancel_i,engine_closed_i,
  input logic [C-1:0] task_pairs_i,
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
  output logic [C-1:0] outstanding_o,chain_active_o,output logic any_protocol_error_o);
  `include "cu_exec_carriers.svh"
  localparam int ROWS=C*32;
  localparam word_t PRODUCER=64'h1_0000_0007;
  wire [11:0] csr=inst_i[31:20];wire [4:0] index=inst_i[19:15];
  wire present=exec_i && valid_i && rst_n && !cancel_i[ctx_i];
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
  launch_desc_t view;
  always_comb view=descs_i[(int'(ctx_i)*D+int'(a[5][4:0]))*$bits(launch_desc_t)+:$bits(launch_desc_t)];
  // Binding rows are in verified formal order; W1 resolves each ordinal to a live Group allocation.
  wire bound=a[5]<64'(desc_count_i[ctx_i]) && view.dir_in==inbound &&
       (inbound ? view.readable && bind_cap_i[0][0] : view.writable && bind_cap_i[1][0]) &&
       view.binding_id<=64'hffff_ffff && view.binding_generation<=64'hffff_ffff &&
       view.bytes!=0 && view.binding_bytes>=bind_cap_i[2] &&
       a[6]>=view.binding_offset && a[6]-view.binding_offset<=view.bytes &&
       a[8]<=view.bytes-(a[6]-view.binding_offset) && a[7]>=view.frame_offset &&
       a[7]-view.frame_offset<=view.bytes && a[8]<=view.bytes-(a[7]-view.frame_offset);
  logic [C-1:0] move_offer,move_ready,move_fault;
  logic [C-1:0][31:0] ext,loc,bytes;
  event_key_t comp_key;logic comp_ok;
  logic accept,ledger_fault,ledger_wait_ok,ledger_wait_fault,reserve_offer,desc_offer,ordered;
  logic [31:0] tag,local_tag,chain_tag;
  logic local_valid,local_ok;
  logic [C-1:0] active,grant,phase_fire,phase_release,phase_reject,fail_stored;
  logic [C-1:0][1:0] budget,chain_fire,chain_end,chain_stored,settled,consume;
  logic [C-1:0][1:0][0:0] routes;
  logic [C-1:0][63:0] grant_id;
  owner_t [C-1:0] grant_owner;
  wire lease_busy=|active;
  wire lease_ctx=active[1];
  wire lease_chain=routes[lease_ctx][0][0];
  wire owner_t lease_owner=grant_owner[lease_ctx];
  event_key_t lease_phase_key,lease_chain_key;
  logic phase_stored,lease_closing;
  logic [5:0] chain_number;
  wire own_lease=lease_busy && lease_ctx==ctx_i && lease_owner==owner_i[ctx_i];
  wire phase_req=submit && a[2][0];wire chain_req=submit && a[3][0];
  wire funded=task_pairs_i[ctx_i] && $onehot(current_i & task_pairs_i);
  // A phase may overlap the input fills, but cannot hold an instance while
  // waiting for an unissued producer. The sealed audit checks the incarnation.
  logic [C-1:0][31:0] issued;
  wire producers_ready=(a[13][31:0] & ~issued[ctx_i])==0;
  wire wait_before_end=own_lease && lease_chain && !lease_closing &&
                       lease_chain_key.local_event_id==64'(index);
  wire control_legal=live && action_valid_i && ((phase_req && a[9]==1 && funded && producers_ready && !own_lease) ||
                     (chain_req && own_lease && !lease_chain && a[10]==0 && a[11]<2));
  wire valid_end=own_lease && lease_chain && !lease_closing && {1'b0,index}==chain_number;
  wire physical_ready=is_move ? mfe_ready_i : (phase_req ? !lease_busy && !local_valid :
                           (own_lease && !lease_chain && !local_valid));
  wire control_fire=accept && !is_move;
  wire cu_submit_valid=move_offer[ctx_i] || (control_legal && (phase_req || chain_req));
  for(genvar c=0;c<C;c++) begin : g_stage
    cu_move_submit u_move(.clk_i(clk),.reset_ni(rst_n),.kill_i(cancel_i[c]),.context_live_i(current_i[c]),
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
  for(genvar i=0;i<ROWS;i++) begin assign backing_bus[i*64+:64]=m_back[i];
    assign start_bus[i*32+:32]=m_first[i];assign len_bus[i*32+:32]=m_bytes[i];end
  for(genvar i=0;i<2*C;i++) begin assign backing_bus[(ROWS+i)*64+:64]=64'(i/2);assign core_write[i]=1'(i%2);end
  assign start_bus[ROWS*32+:2*C*32]=early_start_i;assign len_bus[ROWS*32+:2*C*32]=early_len_i;
  logic [1:0] bridge_known,bridge_ctx_known;
  for(genvar i=0;i<2;i++) begin
    assign backing_bus[(ROWS+2*C+i)*64+:64]=64'(bridge_ctx_i[i]);
    assign bridge_ctx_known[i]=bridge_ctx_i[i]<C;
    assign bridge_known[i]=bridge_len_i[i]>0 && bridge_len_i[i]<=32;
  end
  assign start_bus[(ROWS+2*C)*32+:64]=bridge_addr_i;
  assign len_bus[(ROWS+2*C)*32+:64]=bridge_len_i;
  helper_mfe_order #(.SLOTS(ORDER_SLOTS)) u_order(.offer_i(move_offer[ctx_i]),.sink_ready_i(mfe_ready_i),
    .inbound_i(inbound),.backing_known_i(live),.backing_i(64'(ctx_i)),.start_i(frame_cpu_i+loc[ctx_i]),
    .length_i(bytes[ctx_i]),.live_i({bridge_live_i,early_live_i,m_live}),.write_i({bridge_write_i,core_write,m_write}),
    .mfe_i({{(2+2*C){1'b0}},{ROWS{1'b1}}}),.backing_known_old_i({bridge_ctx_known,{(ROWS+2*C){1'b1}}}),
    .interval_known_i({bridge_known,early_known_i,{ROWS{1'b1}}}),
    .backing_old_i(backing_bus),.start_old_i(start_bus),.length_old_i(len_bus),.safe_o(ordered),.desc_valid_o(),.desc_ready_o());
  logic [C-1:0] pending_park,release_valid;event_key_t [C-1:0] park_key,release_key;
  logic [C-1:0][31:0] consumed;
  logic [C-1:0][1:0] phases;
  wire wait_taken=wait_valid_o && wait_ready_i && !wait_reject_i;
  wire direct=wait_taken && (wait_dok_i || wait_dfail_i);
  for(genvar c=0;c<C;c++) begin : g_ref
    wire park_done=pending_park[c] && (wake_ok_i[c] || wake_fail_i[c] || !armed_i[c]);
    assign release_valid[c]=park_done || (direct && ctx_i==1'(c));
    assign release_key[c]=park_done ? park_key[c] : wait_key_o;
    assign chain_active_o[c]=lease_chain && !lease_closing && lease_busy && lease_ctx==1'(c) && lease_owner==owner_i[c] && !cancel_i[c];
    always_ff @(posedge clk) begin
      if(!rst_n || entry_i[c]) begin pending_park[c]<=0;issued[c]<=0;consumed[c]<=0;phases[c]<=0;end
      else begin
        if(accept && ctx_i==1'(c)) begin issued[c][event_id]<=1;consumed[c][event_id]<=0;end
        if(release_valid[c]) begin pending_park[c]<=0;
          if((direct && ctx_i==1'(c) && wait_dok_i) || wake_ok_i[c]) consumed[c][release_key[c].local_event_id[4:0]]<=1;end
        if(wait_taken && wait_park_i && ctx_i==1'(c)) begin pending_park[c]<=1;park_key[c]<=wait_key_o;end
        if(legacy_pass_o && legacy_fire_i && signal_phase && ctx_i==1'(c)) phases[c][index[0]]<=1;
      end
    end
  end
  logic term_local;assign term_local=local_valid;
  assign term_ready_o=!term_local;
  logic [C-1:0] ledger_occupied;
  logic [31:0] depword;assign depword=a[13][31:0];
  cu_move_ledger #(.CONTEXTS(C),.EVENTS(32)) u_ledger(.clk,.rst_n,.submit_valid_i(cu_submit_valid),
    .submit_move_i(is_move),.dependencies_i(depword),.cancel_context_i(cancel_i),.release_context_i(release_valid),
    .live_owner_i(owner_i),.context_release_key_i(release_key),.reserve_request_o(reserve_offer),
    .mfe_ready_i(physical_ready),.reserve_ready_i(alloc_can_i && !alloc_reject_i),.order_ok_i(!is_move || ordered),
    .submit_owner_i(owner_i[ctx_i]),.program_epoch_i(program_epoch_i[ctx_i]),.frame_gen_i(frame_gen_i[ctx_i]),
    .binding_gen_i(view.binding_generation),.submit_event_i(event_id),.inbound_i(inbound),.backing_i(64'(ctx_i)),
    .range_start_i(frame_cpu_i+loc[ctx_i]),.range_bytes_i(bytes[ctx_i]),.submit_fault_o(ledger_fault),
    .desc_valid_o(desc_offer),.accept_o(accept),.txn_o(tag),.alloc_key_o,
    .terminal_i(local_valid || (term_valid_i && term_ready_o)),.terminal_txn_i(term_local ? local_tag : term_i.txn_id),
    .terminal_ok_i(term_local ? local_ok : term_i.final_state==MFE_COMPLETED),.stale_terminal_o(any_protocol_error_o),
    .publish_valid_o(comp_valid_o),.publish_ready_i(comp_ready_i),.publish_key_o(comp_key),.publish_owner_o(),
    .publish_program_epoch_o(),.publish_frame_gen_o(),.publish_binding_gen_o(),.publish_ok_o(comp_ok),
    .wait_valid_i(waiting && live && !wait_before_end),.w6_wait_accept_i(wait_taken),.wait_owner_i(owner_i[ctx_i]),.wait_event_i(index),
    .wait_fault_o(ledger_wait_fault),.wait_can_issue_o(ledger_wait_ok),.wait_key_o,.cancel_valid_o,.cancel_ready_i(1'b1),
    .cancel_txn_o,.occupied_o(ledger_occupied),.range_live_o(m_live),.range_write_o(m_write),
    .range_backing_o(m_back),.range_start_o(m_first),.range_bytes_o(m_bytes));
  assign comp_o='{key:comp_key,status:comp_ok?EV_DONE:EV_ERROR,producer_id:PRODUCER,error_code:comp_ok?0:64'(ERR_PROTOCOL)};
  assign alloc_valid_o=reserve_offer && physical_ready;
  assign alloc_kind_o=is_move ? EV_KIND_TRANSFER_DONE : EV_KIND_REGION_DONE;
  assign wait_valid_o=ledger_wait_ok;
  assign mfe_valid_o=desc_offer && is_move;
  always_comb mfe_o='{txn_id:tag,src_kind:inbound?KIND_EXT:KIND_LOCAL,dst_kind:inbound?KIND_LOCAL:KIND_EXT,
    binding_id:view.binding_id[31:0],binding_generation:view.binding_generation[31:0],binding_offset:ext[ctx_i],
    local_offset:loc[ctx_i],bytes:bytes[ctx_i],ctx_slot:32'(ctx_i),ctx_generation:owner_i[ctx_i].ctx.ctx_generation[31:0],
    arena_generation:frame_gen_i[ctx_i][31:0],scope_epoch:32'd0};
  // A stale END is consumed as RSP_FAULT, never as a drain completion for the current owner.
  wire end_ready=live && valid_end && engine_closed_i[ctx_i] && !local_valid;
  // N1 has one W1 pair and one helper head. A phase is requested exactly
  // when its W6 reservation commits. No second copy of physical ownership:
  // the group arbiter feeds both the chain gate and the retirement holds.
  // The command tag is unique until ledger exhaustion; zero is not a phase.
  for(genvar c=0;c<C;c++) begin : g_phase
    wire selected=ctx_i==1'(c);
    wire terminal=active[c] && comp_valid_o && comp_ready_i;
    wire ack=terminal && lease_closing && comp_key==lease_chain_key;
    assign budget[c]={1'b0,task_pairs_i[c]};
    assign phase_fire[c]=selected && control_fire && phase_req;
    assign chain_fire[c]={1'b0,selected && control_fire && chain_req};
    assign chain_end[c]={1'b0,selected && ending && end_ready};
    assign chain_stored[c]={1'b0,ack && comp_ok};
    assign settled[c]={1'b0,engine_closed_i[c]};
    assign fail_stored[c]=active[c] && cancel_i[c] && (lease_chain ? ack : phase_stored);
  end
  vme_phase_group #(.INSTANCES(1)) u_group(
    .clk,.rst_n,.live_i(current_i),.cancel_i,.request_i(phase_fire),.producers_ready_i({C{producers_ready}}),
    .fail_stored_i(fail_stored),.owner_i,.request_owner_i(owner_i),.completion_owner_i(owner_i),
    .pairs_i(budget),.demand_i({C{2'd1}}),.phase_i({C{64'(tag)+64'd1}}),.completion_phase_i(grant_id),
    .available_i(1'b1),.chain_i(chain_fire),.end_i(chain_end),.stored_i(chain_stored),.settled_i(settled),
    .grant_o(grant),.park_o(),.wake_o(),.reject_o(phase_reject),.release_o(phase_release),.stale_o(),
    .consume_o(consume),.active_o(active),.waiting_o(),.failed_o(),.instances_o(),.mapping_o(),
    .route_o(routes),.granted_phase_o(grant_id),.granted_owner_o(grant_owner));
  always_ff @(posedge clk) begin
    if(!rst_n) begin chain_number<=0;
      lease_closing<=0;phase_stored<=0;lease_phase_key<='0;lease_chain_key<='0;
      local_valid<=0;local_ok<=0;local_tag<=0;chain_tag<=0;end
    else begin
      local_valid<=0;
      assert ((grant==phase_fire) && (consume==chain_fire) && !(|phase_reject));
      if(|grant) begin
        lease_phase_key<=alloc_key_o;phase_stored<=0;lease_closing<=0;
        local_valid<=1;local_ok<=1;local_tag<=tag;end
      if(|consume) begin lease_chain_key<=alloc_key_o;
        chain_tag<=tag;chain_number<=chain_ordinal_i;end
      // END submits the real drain result; the physical owner remains until W6 accepts it.
      if(ending && end_ready) begin local_valid<=1;local_ok<=1;local_tag<=chain_tag;lease_closing<=1;end
      if(lease_busy && cancel_i[lease_ctx] && engine_closed_i[lease_ctx] && !local_valid && !lease_closing) begin
        if(lease_chain) begin lease_closing<=1;local_valid<=1;local_ok<=0;local_tag<=chain_tag;end
      end
      if(lease_busy && comp_valid_o && comp_ready_i && comp_key==lease_phase_key) phase_stored<=1;
      if(|phase_release) lease_closing<=0;
    end
  end
  for(genvar c=0;c<C;c++) assign outstanding_o[c]=ledger_occupied[c] || (lease_busy && lease_ctx==1'(c));
  always_comb begin
    legacy_pass_o=0;ready_o=0;fault_o=0;rsp_o=RSP_OK;
    if(present) begin
      if(!live) fault_o=1;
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
endmodule
