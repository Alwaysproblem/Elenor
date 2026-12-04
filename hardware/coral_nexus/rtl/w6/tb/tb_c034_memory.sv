// C034 unit peer: control an actual C032 MFE descriptor and its C023 service
// response independently. A service write takes effect when its MEM_REQ fires;
// while the response or terminal ACK is held, the W6 drain still owes work.
// The MFE local leg is the REAL shared L1 (C040d): mfe_top.local_* ->
// mfe_l1_port -> lsu_mslot -> l1_bank, the same bank bytes the scalar LSU
// uses. There is no lpeek: Tile-local bytes are read back through scalar LSU
// loads of a window that aliases the Frame placement, so a byte counts as
// changed only when the real bank holds and validates it.
`timescale 1ns/1ps
module tb_c034_memory (
  input logic clk_i, rst_ni, issue_frozen_i, abort_valid_i,
  input c033_event_pkg::owner_t abort_owner_i,
  input integer request_fd, response_fd,
  output logic quiescent_o, poison_o
);
  import c029_params_pkg::*;
  import c031_lsu_pkg::cache_response_t;
  import c031_lsu_pkg::completion_t;
  import c031_lsu_pkg::mfe_frame_t;
  import c031_lsu_pkg::request_t;
  import c031_lsu_pkg::spm_request_t;
  import c031_lsu_pkg::spm_response_t;
  import c031_lsu_pkg::window_t;
  import c032_mfe_pkg::*;

  // Shared-L1 geometry of this peer. tb_c034 runs its C1/C2 dimension on the
  // W6 tables; the bank owner accepts the sealed C1/C2 counts only, so it is
  // built for C2 and every MFE/scalar access here uses Context slot 0.
  parameter int unsigned CONTEXT_COUNT = C2_CONTEXTS;
  // Scalar address WIN_BASE + off names Frame byte off: the window carries
  // the same per-bank SPM base and stripe as the Frame placement.
  localparam int unsigned SPM_BASE = SYSTEM_RESERVED_BYTES;
  localparam logic [31:0] WIN_BASE = 32'h1000;
  localparam logic [15:0] LSU_GEN = 16'd7;
  localparam logic [1:0] L_COMPLETED = c031_lsu_pkg::COMPLETED,
                         L_FAULTED = c031_lsu_pkg::FAULTED;
  localparam logic [3:0] L_ERR_NONE = c031_lsu_pkg::ERR_NONE,
                         L_ERR_UNINIT = c031_lsu_pkg::ERR_UNINITIALIZED;

  logic dv, dr, bv, br, local_cancel, isolation_failed, recover;
  logic req_valid, req_ready, rsp_valid, rsp_ready, ack_valid, ack_ready, term_valid, term_ready;
  mfe_desc_t desc;
  mfe_binding_t binding;
  // owner-keyed binding table: the per-Task release pulse (the endpoint's
  // matched RETIRE) and the table's observability
  logic rel_valid;
  mfe_binding_owner_t rel_owner;
  logic [3:0] bind_live;
  logic [63:0] bind_released, bind_refused;
  logic [63:0] live_cgen;
  mfe_mem_req_t req, accepted;
  mfe_mem_rsp_t rsp;
  mfe_term_ack_t ack, fired_ack;
  mfe_terminal_t term_bus;
  logic [1:0] outstanding;
  logic [63:0] sent, responses, acked, service_data;
  logic invariant_error;
  // MFE local leg and its real shared-L1 backend.
  logic lreq_valid, lreq_ready, lrsp_valid, lrsp_ready;
  mfe_local_req_t lreq;
  mfe_local_rsp_t lrsp;
  logic [63:0] lsent_c, lrsps_c, lstale_c, lfault_c, lretr_c;
  logic [CONTEXT_COUNT-1:0] lsu_valid, lsu_ready, lsu_rsp_valid, lsu_rsp_ready;
  logic [CONTEXT_COUNT-1:0] cr_valid, cs_ready;
  request_t lsu_req [CONTEXT_COUNT];
  completion_t lsu_rsp [CONTEXT_COUNT];
  window_t lsu_windows [SLOT_COUNT];
  logic lsu_cfg_valid, lsu_cfg_ready, lsu_cfg_reject;
  logic [31:0] lsu_cfg_ctx;
  logic [15:0] lsu_cfg_gen;
  logic [15:0] lsu_cancel_gen [CONTEXT_COUNT];
  cache_response_t cache_rsp_in [CONTEXT_COUNT];
  logic [31:0] lsu_outstanding [CONTEXT_COUNT];
  logic [63:0] lsu_accepted [CONTEXT_COUNT], lsu_terminal [CONTEXT_COUNT];
  logic [63:0] lsu_wait_bank [CONTEXT_COUNT], lsu_wait_mshr [CONTEXT_COUNT];
  logic [63:0] lsu_stale [CONTEXT_COUNT];
  logic [63:0] spm_acc [CONTEXT_COUNT], spm_term [CONTEXT_COUNT];
  logic [BANK_COUNT-1:0] bank_busy;
  logic lsu_inv;
  logic [$clog2(PROFILE_COUNT)-1:0] bank_profile;
  logic profile_ack, profile_reject;
  spm_request_t spm_req [CONTEXT_COUNT];
  spm_response_t spm_rsp [CONTEXT_COUNT];
  logic placement_valid, placement_ready, placement_reject;
  mfe_frame_t placement;
  logic [63:0] port_acc, port_term, port_fault, port_stale;
  logic port_inv;
  // One scalar LSU load of Context 0 at a time: the monitor counts the
  // completions it consumed and retains the last one.
  int lsu_seq;
  int lsu_done_n;
  int lsu_got_seq;
  logic [31:0] lsu_word;
  logic [1:0] lsu_fin;
  logic [3:0] lsu_err;

  wire owner_cancel = abort_valid_i && outstanding != 0 && abort_owner_i.task_key.task_id == 64'(desc.txn_id);
  assign quiescent_o = outstanding == 0 && !term_valid && sent == acked;
  // Forward only the record sampled on an actual handshake, never a preview.
  always @(posedge clk_i) begin
    if (!rst_ni) begin
      lsu_done_n<=0;
    end else begin
      if (req_valid && req_ready) accepted=req;
      if (ack_valid && ack_ready) fired_ack=ack;
      if (lsu_rsp_valid[0] && lsu_rsp_ready[0]) begin
        lsu_done_n<=lsu_done_n+1; lsu_got_seq<=int'(lsu_rsp[0].owner.owner_op_seq);
        lsu_word<=lsu_rsp[0].data; lsu_fin<=lsu_rsp[0].final_state;
        lsu_err<=lsu_rsp[0].error;
      end
    end
  end
  mfe_top #(.INFLIGHT(2),.LOCAL_BYTES(64)) mfe (
    .clk(clk_i),.rst_n(rst_ni),.desc_valid_i(dv && !issue_frozen_i),.desc_ready_o(dr),.desc_i(desc),
    .bind_valid_i(bv),.bind_ready_o(br),.bind_i(binding),
    .rel_valid_i(rel_valid),.rel_i(rel_owner),
    .cancel_valid_i(local_cancel || owner_cancel),.cancel_txn_i(desc.txn_id),
    .isolation_failed_i(isolation_failed),.quiescent_reset_i(recover),.poisoned_o(poison_o),
    .term_valid_o(term_valid),.term_ready_i(term_ready),.term_o(term_bus),
    .mem_req_valid_o(req_valid),.mem_req_ready_i(req_ready),.mem_req_o(req),
    .mem_rsp_valid_i(rsp_valid),.mem_rsp_ready_o(rsp_ready),.mem_rsp_i(rsp),
    .term_ack_valid_o(ack_valid),.term_ack_ready_i(ack_ready),.term_ack_o(ack),
    .local_req_valid_o(lreq_valid),.local_req_ready_i(lreq_ready),.local_req_o(lreq),
    .local_rsp_valid_i(lrsp_valid),.local_rsp_ready_o(lrsp_ready),.local_rsp_i(lrsp),
    .outstanding_o(outstanding),
    .sent_o(sent),.rsps_o(responses),.acks_o(acked),.absorbed_o(),.stale_rsp_o(),
    .local_sent_o(lsent_c),.local_rsps_o(lrsps_c),.local_stale_o(lstale_c),
    .local_fault_o(lfault_c),.local_retracted_o(lretr_c),
    .tracker_terminals_o(),.tracker_stale_cancel_o(),.tracker_refused_o(),.err_code_o(),
    .bind_live_o(bind_live),.bind_conflict_o(),.bind_released_o(bind_released),.bind_release_refused_o(bind_refused),
    .invariant_error_o(invariant_error)
  );
  // The real shared L1: lsu_mslot owns the only l1_bank; mfe_l1_port is the
  // MFE's second SPM requester; the scalar side reads the same bytes back.
  always_comb begin
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      lsu_cancel_gen[c] = '0;
      cache_rsp_in[c] = '0;
    end
  end
  assign lsu_rsp_ready = '1;
  mfe_l1_port #(.CONTEXT_COUNT(CONTEXT_COUNT)) u_port (
    .clk(clk_i),.rst_n(rst_ni),
    .local_req_valid_i(lreq_valid),.local_req_ready_o(lreq_ready),.local_req_i(lreq),
    .local_rsp_valid_o(lrsp_valid),.local_rsp_ready_i(lrsp_ready),.local_rsp_o(lrsp),
    .placement_valid_i(placement_valid),.placement_ready_o(placement_ready),
    .placement_reject_o(placement_reject),
    .placement_context_i(32'd0),.placement_i(placement),
    .spm_req_o(spm_req),.spm_rsp_i(spm_rsp),
    .accepted_o(port_acc),.terminal_o(port_term),.fault_o(port_fault),.stale_o(port_stale),
    .invariant_error_o(port_inv)
  );
  lsu_mslot #(.CONTEXT_COUNT(CONTEXT_COUNT)) u_lsu (
    .clk(clk_i),.rst_n(rst_ni),
    .req_valid_i(lsu_valid),.req_ready_o(lsu_ready),.req_i(lsu_req),
    .rsp_valid_o(lsu_rsp_valid),.rsp_ready_i(lsu_rsp_ready),.rsp_o(lsu_rsp),
    .cancel_i('0),.cancel_generation_i(lsu_cancel_gen),
    .config_valid_i(lsu_cfg_valid),.config_ready_o(lsu_cfg_ready),.config_reject_o(lsu_cfg_reject),
    .config_context_i(lsu_cfg_ctx),.config_generation_i(lsu_cfg_gen),.config_windows_i(lsu_windows),
    .issue_enable_i(1'b1),.cp_i('0),.cp_o(),.cache_quiescent_i(1'b1),
    .profile_valid_i(1'b0),.profile_index_i('0),.profile_generation_i('0),
    .profile_ack_o(profile_ack),.profile_reject_o(profile_reject),.bank_profile_o(bank_profile),
    .cache_req_valid_o(cr_valid),.cache_req_ready_i('0),.cache_req_o(),
    .cache_rsp_valid_i('0),.cache_rsp_ready_o(cs_ready),.cache_rsp_i(cache_rsp_in),
    .outstanding_o(lsu_outstanding),.accepted_o(lsu_accepted),.terminal_o(lsu_terminal),
    .wait_bank_o(lsu_wait_bank),.wait_mshr_o(lsu_wait_mshr),.stale_o(lsu_stale),
    .spm_req_i(spm_req),.spm_rsp_o(spm_rsp),
    .vec_req_valid_i('0), .vec_req_ready_o(), .vec_req_i(),
    .vec_rsp_valid_o(), .vec_rsp_ready_i('0), .vec_rsp_o(),
    .vec_accepted_o(), .vec_terminal_o(), .vec_fault_o(), .vec_busy_o(),
    .inv_valid_i('0),.inv_ready_o(),.inv_bank_i('0),.inv_addr_i('0),.inv_len_i('0),
    .inv_ack_o(),.inv_rej_o(),.inv_rej_code_o(),
    .spm_accepted_o(spm_acc),.spm_terminal_o(spm_term),
    .bank_busy_o(bank_busy),.invariant_error_o(lsu_inv)
  );
  task automatic step(); @(negedge clk_i); #1; endtask
  task automatic check(input logic ok, input string detail);
    if (ok !== 1'b1) $fatal(1,"C034_ASSERT memory %s",detail);
  endtask
  task automatic prepare();
    dv=0; bv=0; desc='0; binding='0; local_cancel=0; isolation_failed=0; recover=0;
    rel_valid=0; rel_owner='0;
    req_ready=0; rsp_valid=0; rsp='0; ack_ready=0; term_ready=0;
    lsu_valid='0; lsu_cfg_valid=0; placement_valid=0; lsu_seq=0;
  endtask
  task automatic peer(input string cmd, output logic[63:0] a,b);
    logic [63:0] status;
    int n;
    $fdisplay(request_fd,"%s",cmd); $fflush(request_fd);
    n=$fscanf(response_fd,"%h %h %h",status,a,b);
    if (n!=3 || status!=0) $fatal(1,"C034_PEER memory command %s failed: status=%h",cmd,status);
  endtask
  task automatic open_service();
    logic[63:0] a,b;
    peer("M",a,b);
    // The binding entries are owner-keyed: each case's Task installs its two
    // bindings under its live Context generation in bind_owner() (request).
    // Scalar window over the Frame placement (installed once per epoch).
    for (int s=0; s<SLOT_COUNT; s++) lsu_windows[s]='0;
    lsu_windows[0]='{valid:1'b1,readable:1'b1,writable:1'b1,cached:1'b0,base:WIN_BASE,size:32'd64,
      spm_base:32'(SPM_BASE),stripe_bytes:32'(LINE_BYTES),binding_id:'0,binding_generation:'0,
      binding_offset:'0,arena_generation:'0,scope_epoch:'0};
    lsu_cfg_ctx=32'd0; lsu_cfg_gen=LSU_GEN; lsu_cfg_valid=1; #1;
    check(lsu_cfg_ready,"scalar window install"); step(); lsu_cfg_valid=0;
    check(!lsu_cfg_reject,"scalar window installed on a quiescent Context");
  endtask
  // The owner-keyed entries of this case's Task: both bindings under the
  // live Context generation (an exact re-presentation is idempotent).
  task automatic bind_owner(input logic[63:0] cgen);
    for (int i=0; i<2; i++) begin
      binding='{id:32'(17+i),generation:1,size:4096,readable:1,writable:i==1,
                ctx_slot:32'd0,ctx_generation:32'(cgen),arena_generation:32'd99}; bv=1; #1;
      check(br,"install real binding for this owner"); step(); bv=0;
    end
    live_cgen=cgen;
  endtask
  // The Task's matched local retire: its one-cycle release pulse.
  task automatic retire_owner();
    rel_owner='{ctx_slot:32'd0,ctx_generation:32'(live_cgen),arena_generation:32'd99}; rel_valid=1;
    step(); rel_valid=0;
  endtask

  // The live Context/arena generations of this case's Frame placement.
  task automatic place(input logic [63:0] cgen);
    placement='0; placement.valid=1'b1; placement.ctx_generation=cgen; placement.arena_generation=64'd99;
    placement.reserved_bytes=32'd64; placement.stripe_bytes=32'(LINE_BYTES);
    for (int b=0;b<BANK_COUNT;b++) placement.spm_base[b]=32'(SPM_BASE);
    placement_valid=1; #1;
    check(placement_ready,"frame placement accepted while the local port is idle");
    step(); placement_valid=0;
    check(!placement_reject,"frame placement installed");
  endtask
  // One scalar LSU load of the Frame byte range [off, off+4).
  task automatic lsu_load(input int unsigned off);
    int bound, done0;
    @(negedge clk_i);
    lsu_req[0]='{owner:'{ctx_slot:32'd0,ctx_generation:LSU_GEN,owner_op_seq:32'(lsu_seq),subop_id:8'd0},
      pc:32'd0,address:WIN_BASE+32'(off),data:32'd0,rd:5'd0,byte_count:3'd4,write:1'b0,
      unsigned_load:1'b0,float_reg:1'b0,fence:1'b0};
    done0=lsu_done_n; lsu_valid[0]=1; bound=0; #1;
    while (!lsu_ready[0] && bound<400) begin @(negedge clk_i); #1; bound++; end
    check(lsu_ready[0],"bounded scalar LSU acceptance");
    @(posedge clk_i);
    @(negedge clk_i); lsu_valid[0]=0; lsu_seq++; bound=0; #1;
    while (lsu_done_n==done0 && bound<400) begin @(negedge clk_i); #1; bound++; end
    check(lsu_done_n==done0+1 && lsu_got_seq==lsu_seq-1,
          "bounded scalar LSU completion of this request");
  endtask
  task automatic request(input int unsigned id, input bit write_op,
                         input int unsigned ext_offset, local_offset, cgen);
    logic [63:0] a,b;
    string cmd;
    desc='{txn_id:id,src_kind:write_op?KIND_LOCAL:KIND_EXT,dst_kind:write_op?KIND_EXT:KIND_LOCAL,
           binding_id:write_op?18:17,binding_generation:1,binding_offset:ext_offset,local_offset:local_offset,
           bytes:8,ctx_slot:0,ctx_generation:cgen,arena_generation:99,scope_epoch:77};
    place(64'(cgen));
    bind_owner(64'(cgen));
    dv=1; #1; check(dr && !issue_frozen_i,"MFE accepted descriptor before cancel"); step(); dv=0;
    // An outbound segment first completes its real local read (shared bank
    // round trip) before the external write can be presented.
    for(int n=0;n<64 && !req_valid;n++) step();
    check(req_valid,"watchdog: MFE did not reach MEM_REQ");
    check(req.length==8 && req.write==write_op && req.binding_offset==ext_offset &&
          req.ctx_generation==cgen,"real request provenance, direction and extent");
    req_ready=1; step(); req_ready=0;
    cmd=$sformatf("%s %h %h %h %h %h %h %h %h %h %h %h",write_op?"W":"R",accepted.txn_id,
      accepted.slice_id,accepted.slice_count,accepted.binding_id,accepted.binding_generation,
      accepted.binding_offset,accepted.length,accepted.ctx_slot,accepted.ctx_generation,
      accepted.arena_generation,accepted.scope_epoch);
    if (write_op) cmd={cmd,$sformatf(" %h",accepted.payload[63:0])};
    peer(cmd,a,b); service_data=a;
    if (write_op) check(a==2,"real HBM write is persisted, not just acknowledged locally");
    check(!quiescent_o && sent==acked+1,"accepted request stays outstanding without its response");
  endtask
  task automatic cancel(); local_cancel=1; step(); local_cancel=0; endtask
  task automatic refuse_isolation();
    isolation_failed=1; step(); isolation_failed=0;
    check(poison_o && !quiescent_o && !dr,"isolation refusal retains transfer and rejects new MFE work");
    recover=1; step(); recover=0;
    check(poison_o && !quiescent_o,"premature MFE quiescent reset cannot erase write obligations");
  endtask
  task automatic clear_poison();
    check(quiescent_o,"physical closure precedes explicit recovery"); recover=1; step(); recover=0;
    check(!poison_o,"explicit MFE recovery after closure");
  endtask
  task automatic respond(input logic[31:0] status, input logic[1:0] outcome);
    logic[63:0] a,b;
    rsp='0; rsp.txn_id=accepted.txn_id; rsp.slice_id=accepted.slice_id;
    rsp.binding_generation=accepted.binding_generation; rsp.status=status; rsp.data[63:0]=service_data;
    rsp_valid=1; #1; check(rsp_ready,"MFE ready for its actual response"); step(); rsp_valid=0;
    // An inbound response first completes its real local write in the shared
    // bank; only then is the wire terminal offered.
    for(int n=0;n<64 && !ack_valid;n++) step();
    check(ack_valid,"watchdog: MFE wire ACK");
    check(ack.txn_id==accepted.txn_id && ack.final_state==outcome && !quiescent_o,
          "W4 wire terminal class and identity while owed");
    ack_ready=1; step(); ack_ready=0;
    check(sent==acked && fired_ack.txn_id==accepted.txn_id && fired_ack.final_state==outcome,
          "service reference releases only on the observed wire ACK fire");
    peer($sformatf("T %h %h %h %h",fired_ack.txn_id,fired_ack.slice_id,
                   fired_ack.slice_count,fired_ack.final_state),a,b);
    for(int n=0;n<16 && !term_valid;n++) step();
    check(term_valid,"watchdog: local MFE terminal");
    check(term_bus.txn_id==desc.txn_id && term_bus.final_state==outcome && !quiescent_o,
          "local MFE terminal survives cancellation until consumed");
    term_ready=1; step(); term_ready=0;
    for(int n=0;n<4 && !quiescent_o;n++) step();
    check(quiescent_o && sent==responses && sent==acked && !invariant_error,"MFE obligation ledger closes");
    check(lsent_c==lrsps_c-lstale_c && lstale_c==0 && lretr_c==0 && port_acc==port_term,
          "every local leg closed on the shared L1");
  endtask
  // Tile-local bytes read back through the scalar LSU. A range nothing was
  // ever delivered to is still never-written bank bytes: the LSU faults them
  // uninitialized and returns no data, which is the only way "expected 0"
  // may be observed.
  task automatic peek_local(input int unsigned off,input logic[63:0] expected);
    logic[31:0] word; logic[1:0] fin; logic[3:0] err;
    for(int i=0;i<2;i++) begin
      lsu_load(off+32'(4*i)); word=lsu_word; fin=lsu_fin; err=lsu_err;
      if (expected[32*i+31-:32]==32'd0)
        check((fin==L_FAULTED && err==L_ERR_UNINIT && word==32'd0) ||
              (fin==L_COMPLETED && err==L_ERR_NONE && word==32'd0),
              "only delivered reads may change Tile-local bytes");
      else
        check(fin==L_COMPLETED && err==L_ERR_NONE && word==expected[32*i+31-:32],
              "only delivered reads may change Tile-local bytes");
    end
  endtask
  task automatic check_persisted(input logic[63:0] expected);
    logic [63:0] value, unused;
    peer("B 40",value,unused); check(value==expected,"external bytes survive cancel/drain");
  endtask
  task automatic close_service(input int unsigned expected);
    logic [63:0] reqs,acks;
    peer("E",reqs,acks); check(reqs==64'(expected) && acks==reqs && reqs==sent,
                                "C023 service and C032 agree on every released wire request");
    check(lsu_outstanding[0]==0 && lsu_accepted[0]==lsu_terminal[0] && spm_acc[0]==spm_term[0] &&
          bank_busy=='0 && !lsu_inv && !port_inv,"shared L1 holds no reference after the window");
    // The Task's matched local retire releases exactly its own two entries.
    begin : rel
      logic [63:0] rel_base;
      rel_base=bind_released;
      retire_owner();
      check(bind_live==4'b0000 && bind_released==rel_base+64'd2 && bind_refused==64'd0,
            "the matched retire released exactly the Task's two entries");
    end
  endtask
endmodule
