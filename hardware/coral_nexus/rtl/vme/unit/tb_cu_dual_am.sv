// T008: two real CU Zvt instances. Drive only the RS, credit, cancellation
// and terminal interfaces; observe internal work at PE and MT handshakes.
`timescale 1ns/1ps
`ifndef HDL_VERILOG_RVV_DESIGN_RVV_SVH
`include "rvv_backend.svh"
`endif

module t008_peer #(parameter int I = 0) (
  input logic clk, start, serial,
  input int tick, peer_stage,
  output int stage,
  output logic w6_req,
  output logic [31:0] w6_txn,
  input logic release_valid,
  input logic [31:0] release_txn
);
  localparam int CHAINS = 8;
  typedef enum {SEED, MAC, DRAIN} action_t;
  logic rst_n, flush, owner, bank, hold, expecting_fault;
  logic [1:0][15:0] generation;
  logic [1:0] cancel, protected_banks;
  logic [31:0] txn, op_seq;
  logic [`ZVT_LMUL-1:0] valid, ready;
  ZVT_RS_t [`ZVT_LMUL-1:0] cmd;
  logic admit, fault, lsu_err, mode_err, busy, rt_valid;
  VMERT_t rt;
  logic [`NUM_BLK-1:0] fp_valid;
  RVFEXP_t [`NUM_BLK-1:0] fp;
  logic [`NUM_BLK-1:0][63:0] fp_tag;
  logic out_valid, out_ready, out_last;
  logic [1:0] out_child;
  logic [63:0] out_tag;
  PU2ROB_t result;
  assign out_ready = !hold && (tick % (I == 0 ? 5 : 7) != I);

  zvt #(.CONTEXT_COUNT(2)) dut (
    .clk, .rst_n, .flush, .ctx_gen_i(generation), .ctx_cancel_active_i(cancel),
    .cu_bank_i(bank), .cu_txn_i(txn), .cu_release_valid_i(release_valid),
    .cu_release_txn_i(release_txn), .cu_rt_credit_i(1'b1),
    .cu_rt_admit_o(admit), .cu_rt_fault_o(fault), .vme_lsu_owner_err_o(lsu_err),
    .zvt_mode_fault_o(mode_err), .zvt_mode_fault_owner_o(), .zvt_mode_fault_tag_o(),
    .zvt_compute_done_o(), .zvt_state_committed_o(), .zvtBusy(busy),
    .uopVld(valid), .uop(cmd), .uopRdy(ready), .vmeRtVld(rt_valid), .vmeRt(rt), .vmeRtRdy(1'b1),
    .uop_vme2lsu_vld(), .uop_vme2lsu(), .uop_vme2lsu_rdy(1'b1),
    .uop_lsu2vme_vld(1'b0), .uop_lsu2vme('0), .uop_lsu2vme_rdy(),
    .fpexpVld(fp_valid), .fpexp(fp), .fpexpTag(fp_tag), .fpexpRdy('1),
    .res_vme2rvv_vld(out_valid), .res_vme2rvv(result), .res_vme2rvv_rdy(out_ready),
    .cu_drain_tag_o(out_tag), .cu_drain_child_o(out_child), .cu_drain_last_o(out_last)
  );

  // Each TK2 operand has four 128-bit source registers: low/high M or N,
  // first K followed by second K. Expected cells are independent C047 bits.
  logic [127:0] operands [0:CHAINS*16*8-1];
  logic [31:0] reference [0:CHAINS*256-1];
  logic [4:0] last_tn [0:CHAINS-1];
  int compute_chain, drain_chain;
  int accepted [CHAINS], retired [CHAINS], requested [CHAINS], delivered [CHAINS];
  int held [CHAINS], words [CHAINS];
  bit [255:0] seen [CHAINS];
  bit [63:0] command_tag [CHAINS][17], row_tag [CHAINS][16];
  bit stalled, overlap;
  logic [$bits(PU2ROB_t)+67-1:0] held_result;

  function automatic logic slot(input int c);
    return !serial && c == 1;
  endfunction
  function automatic logic [31:0] identity(input int c);
    return 32'h100 + 2*c + I;
  endfunction
  function automatic logic [31:0] pc(input logic [63:0] tag);
    return 32'h1000 + 4*tag[`CN_TAG_OP_SEQ_MSB:`CN_TAG_OP_SEQ_LSB];
  endfunction
  // Receiver-side projection only. Zvt must transfer *all* 32 bits; this is
  // not an RVV execution claim. C047 checks this rounding independently.
  function automatic logic [15:0] rne(input logic [31:0] x);
    if (&x[30:23] && |x[22:0]) return 16'h7fc0;
    return x[31:16] + (x[15] && (x[16] || |x[14:0]));
  endfunction

  // Observe the same valid, ready, active mask and parent that enter the
  // multipliers. Neither the head command nor peBusy identifies a strip.
  localparam int ROWS = `TE/2*`COMPRATIO;
  logic [`NUM_BLK-1:0] fire;
  logic [`NUM_BLK-1:0][ROWS-1:0][`TE/2-1:0][3:0] masks;
  MULBULKTAG_t [`NUM_BLK-1:0] pe_tag;
  for (genvar b=0; b<`NUM_BLK; b++) begin : tap
    assign fire[b] = dut.zvtPeArray.peBlkID[b].peBlock.blkCmdVld &&
                     dut.zvtPeArray.peBlkID[b].peBlock.blkCmdRdy;
    assign masks[b] = dut.zvtPeArray.peBlkID[b].peBlock.maskIn;
    assign pe_tag[b] = dut.zvtPeArray.peBlkID[b].peBlock.mulbulkTagIn;
  end

  // A single pre-edge monitor owns the scoreboards. Stimulus changes only
  // on falling edges; tags are compared against the accepted command, not
  // the potentially unrelated owner/bank at the RS head on return.
  always @(posedge clk) begin : monitor
    int c, d, n, pos, pairs;
    logic [63:0] tag, narrow;
    c = compute_chain;
    d = drain_chain;
    if (!rst_n || flush) begin
      stalled = 0;
    end else begin
      if (|(protected_banks & ~dut.cu_bank_live))
        $fatal(1,"T008_ASSERT EARLY_REUSE i=%0d edge=%0d live=%b", I,tick,dut.cu_bank_live);
      if (stalled && (!out_valid || {out_tag,out_child,out_last,result} !== held_result))
        $fatal(1,"T008_ASSERT DRAIN_HOLD i=%0d edge=%0d", I,tick);
      stalled = out_valid && !out_ready;
      if (stalled) begin
        held_result = {out_tag,out_child,out_last,result};
        held[d]++;
      end
      if (lsu_err || mode_err || (fault && !expecting_fault))
        $fatal(1,"T008_ASSERT FAULT i=%0d edge=%0d op=%0d txn=%h", I,tick,op_seq,txn);
      if (|dut.peCmdVld && retired[c]==0)
        $fatal(1,"T008_ASSERT UNSEEDED i=%0d edge=%0d", I,tick);
      if (admit) begin
        n = accepted[c];
        if (n>=17 || dut.rtCmd.rob_tag != command_tag[c][n] ||
            dut.rtCmd.isZero != (n==0) || dut.rtCmd.isPe != (n!=0) ||
            dut.rtCmd.mtIdx != 4*slot(c) || !(valid[0] && ready[0]))
          $fatal(1,"T008_ASSERT ADMIT i=%0d edge=%0d c=%0d n=%0d", I,tick,c,n);
        $display("T008 %0d %0d %0d A %0d %0d %0d %0d", I,c,tick,n,dut.rtCmd.rob_tag,
                 dut.rtCmd.inst_pc,dut.rtCmd.mtIdx);
        accepted[c]++;
      end
      if (rt_valid) begin
        n = retired[c];
        if (n>=accepted[c] || rt.rob_tag != command_tag[c][n] || rt.inst_pc != pc(rt.rob_tag) ||
            rt.mtIdx != 4*slot(c) || rt.mtIdxVld != 4'hf || rt.isStore)
          $fatal(1,"T008_ASSERT VMERT i=%0d edge=%0d c=%0d n=%0d", I,tick,c,n);
        $display("T008 %0d %0d %0d R %0d %0d %0d %0d", I,c,tick,n,rt.rob_tag,rt.inst_pc,rt.mtIdx);
        retired[c]++;
      end
      for (int b=0; b<`NUM_BLK; b++) begin
        if (fp_valid[b]) begin
          if (fp[b].owner_id != owner) $fatal(1,"T008_ASSERT FLAG_OWNER i=%0d edge=%0d", I,tick);
          $display("T008 %0d %0d %0d F %0d %0d %0d", I,c,tick,fp_tag[b],b,
                   {fp[b].nv,fp[b].dz,fp[b].of,fp[b].uf,fp[b].nx});
        end
        if (fire[b] && |masks[b]) begin
          pairs = 0;
          for (int r=0; r<ROWS; r++) for (int j=0; j<`TE/2; j++) begin
            if (&masks[b][r][j]) pairs += 2;
            else if (|masks[b][r][j]) $fatal(1,"T008_ASSERT NOT_TK2 i=%0d edge=%0d", I,tick);
          end
          if (cancel[owner] || pe_tag[b].op!=FPMUL || pe_tag[b].rndMode!=fpnew_pkg::ROD ||
              pe_tag[b].readMtIdx!=4*slot(c) || pe_tag[b].uop_pc!=pc(pe_tag[b].rob_tag))
            $fatal(1,"T008_ASSERT PE_ID i=%0d edge=%0d", I,tick);
          $display("T008 %0d %0d %0d M %0d %0d %0d %0d %0d", I,c,tick,pe_tag[b].rob_tag,
                   pe_tag[b].readMtIdx,b,pe_tag[b].readMtId,pairs);
          if (c==1 && d==0 && dut.cu_d_fire) overlap = 1;
        end
      end
      if (dut.cu_d_fire) begin
        pos = {dut.cu_d_row,dut.cu_d_col};
        if (dut.cu_d_txn != identity(d) || dut.cu_d_bank != slot(d) ||
            dut.cu_d_data !== reference[d*256+pos])
          $fatal(1,"T008_ASSERT SNAPSHOT i=%0d edge=%0d c=%0d idx=%0d got=%h want=%h",
                 I,tick,d,pos,dut.cu_d_data,reference[d*256+pos]);
        if (seen[d][pos] || retired[d]!=17)
          $fatal(1,"T008_ASSERT D_ORDER i=%0d edge=%0d c=%0d idx=%0d", I,tick,d,pos);
        seen[d][pos] = 1;
        words[d]++;
        $display("T008 %0d %0d %0d D %0d %0d %0d %0d %0d", I,d,tick,dut.cu_d_txn,
                 dut.cu_d_bank,dut.cu_d_row,dut.cu_d_col,dut.cu_d_data);
      end
      if (out_valid) begin
        n = delivered[d];
        tag = row_tag[d][n/4];
        if (n>=requested[d] || out_tag!=tag || out_child!=n%4 || out_last!=(n%4==3) ||
            !result.w_valid || result.uop_pc!=pc(tag) || result.owner_id!=owner ||
            result.rob_entry!=`ROB_DEPTH_WIDTH'(n) || result.flush_gen!=generation[owner][3:0])
          $fatal(1,"T008_ASSERT CHILD_ID i=%0d edge=%0d c=%0d n=%0d", I,tick,d,n);
        for (int j=0; j<4; j++) begin
          if (result.w_data[32*j+:32] !== reference[d*256+4*n+j])
            $fatal(1,"T008_ASSERT SNAPSHOT i=%0d edge=%0d c=%0d n=%0d lane=%0d", I,tick,d,n,j);
          narrow[16*j+:16] = rne(result.w_data[32*j+:32]);
        end
        if (out_ready) begin
          $display("T008 %0d %0d %0d Y %0d %0d %0d %0d %0d", I,d,tick,n,out_tag,
                   result.uop_pc,result.w_data,narrow);
          delivered[d]++;
        end
      end
      if (valid[0] && ready[0] && !admit) begin
        n = requested[d];
        if (cmd[0].vs2!=VTMVVT || cmd[0].uop_index!=n%4 || cmd[0].tss.index!=n/4)
          $fatal(1,"T008_ASSERT REQUEST i=%0d edge=%0d c=%0d n=%0d", I,tick,d,n);
        $display("T008 %0d %0d %0d Q %0d %0d %0d", I,d,tick,n,cmd[0].rob_tag,cmd[0].uop_pc);
        requested[d]++;
      end
    end
  end

  task automatic drive(input action_t kind, input int c, input int k);
    logic [63:0] tag;
    // NativeRobIdentity: Context generation, op_seq, slot generation,
    // native ROB slot, owner. A VTMV row has one parent, four ROB entries.
    tag = {generation[owner],op_seq,8'(1+(op_seq>>4)),op_seq[3:0],owner};
    bank = slot(c);
    txn = identity(c);
    cmd = '0;
    valid = kind==MAC ? '1 : 1;
    for (int j=0; j<`ZVT_LMUL; j++) begin
      cmd[j].uop_pc = pc(tag);
      cmd[j].owner_id = owner;
      cmd[j].rob_tag = tag;
      cmd[j].rob_entry = `ROB_DEPTH_WIDTH'(kind==DRAIN ? k : j);
      cmd[j].flush_gen = generation[owner][3:0];
      cmd[j].uop_index = kind==DRAIN ? k%4 : j;
      cmd[j].first_uop_valid = cmd[j].uop_index==0;
      cmd[j].last_uop_valid = kind==SEED || cmd[j].uop_index==3;
      cmd[j].tm = 16;
      cmd[j].vl = kind==MAC && k==15 ? last_tn[c] : 16;
      cmd[j].tk = kind==MAC ? 2 : 1;
      cmd[j].mtwiden = kind==MAC ? 2 : 1;
      cmd[j].sew = kind==MAC ? SEW16 : SEW32;
      cmd[j].eew_mt = EEW32;
      cmd[j].altfmt = kind==MAC;
      cmd[j].rndMode = fpnew_pkg::RNE;
      cmd[j].uop_funct3 = kind==MAC ? OPFVV : OPMVX;
      cmd[j].uop_funct6.ari_funct6 = kind==MAC ? VTXMMXTVV : VWRXUNARY0;
      case (kind)
        SEED: cmd[j].vs2 = VTZERO;
        MAC: begin
          cmd[j].vs2 = 8+j;
          cmd[j].dst_index = {4'd0,1'b1};
          cmd[j].vs2_data = operands[(c*16+k)*8+j];
          cmd[j].vs1_data = operands[(c*16+k)*8+4+j];
        end
        DRAIN: begin
          cmd[j].vs2 = VTMVVT;
          cmd[j].dst_index = 4+k%4;
          cmd[j].tss.index = k/4;
        end
      endcase
    end
  endtask

  task automatic send(input action_t kind, input int c, input int k);
    drive(kind,c,k);
    if (kind==DRAIN) row_tag[c][k/4] = cmd[0].rob_tag;
    else command_tag[c][kind==SEED ? 0 : k+1] = cmd[0].rob_tag;
    do @(posedge clk); while (!ready[0]);
    if ((ready & valid)!=valid || admit!=(kind!=DRAIN))
      $fatal(1,"T008_ASSERT PARTIAL i=%0d edge=%0d op=%0d", I,tick,op_seq);
    @(negedge clk);
    valid = 0;
    if (kind!=DRAIN || k%4==3) op_seq++;
  endtask

  // Adversarial offers are withdrawn after observing refusal. Even a partial
  // four-cycle seed write before the RS handshake would corrupt old state.
  task automatic refuse(input int c, input string reason, input bit illegal);
    expecting_fault = illegal;
    repeat (`PROCESS_DELAY+1) begin
      @(posedge clk);
      if (ready[0] || admit || |dut.writeEn || |dut.peCmdVld)
        $fatal(1,"T008_ASSERT %s i=%0d edge=%0d", reason,I,tick);
      if (fault!=illegal) $fatal(1,"T008_ASSERT REFUSAL i=%0d reason=%s fault=%b", I,reason,fault);
    end
    $display("T008 %0d %0d %0d N %s", I,c,tick,reason);
    @(negedge clk);
    expecting_fault = 0;
    valid = 0;
  endtask

  task automatic compute(input int c);
    compute_chain = c;
    $display("T008 %0d %0d %0d B %0d %0d %0d %0d", I,c,tick,owner,generation[owner],identity(c),slot(c));
    send(SEED,c,0);
    protected_banks[slot(c)] = 1;
    // Offer the first MAC immediately. It must not launch before seed VMERT.
    for (int k=0; k<16; k++) send(MAC,c,k);
    while (retired[c]!=17) @(negedge clk);
  endtask

  task automatic begin_drain(input int c);
    drain_chain = c;
    hold = 1;
    for (int n=0; n<4; n++) send(DRAIN,c,n);
    while (!out_valid) begin
      // A full first-half staging area necessarily includes child zero;
      // waiting for downstream ready here would violate irrevocable valid.
      if (words[c]>=128) $fatal(1,"T008_ASSERT DRAIN_HOLD i=%0d edge=%0d", I,tick);
      @(negedge clk);
    end
    repeat (6) @(negedge clk);
  endtask

  task automatic terminal(input int c);
    w6_txn = identity(c);
    w6_req = 1;
    do @(posedge clk); while (!(release_valid && release_txn==w6_txn));
    $display("T008 %0d %0d %0d W %0d %0d", I,c,tick,release_txn,cancel[owner]);
    @(negedge clk);
    w6_req = 0;
    protected_banks[slot(c)] = 0;
    if (dut.cu_bank_live[slot(c)]) $fatal(1,"T008_ASSERT NOT_RELEASED i=%0d c=%0d", I,c);
  endtask

  task automatic finish_drain(input int c);
    hold = 0;
    for (int n=4; n<64; n++) send(DRAIN,c,n);
    while (delivered[c]!=64) @(negedge clk);
    if (!(&seen[c]) || !held[c]) $fatal(1,"T008_ASSERT INCOMPLETE i=%0d c=%0d", I,c);
    if (c==0 && !serial) begin
      drive(SEED,2,0);
      refuse(c,"EARLY_REUSE",0);
    end
    terminal(c);
  endtask

  task automatic sync_phase(input int s);
    if (busy || |dut.cu_bank_live || out_valid || rt_valid || |fp_valid)
      $fatal(1,"T008_ASSERT RESIDUAL i=%0d phase=%0d", I,s);
    stage = s;
    while (peer_stage<s) @(negedge clk);
    @(negedge clk);
    for (int j=0; j<2; j++) generation[j]++;
    op_seq = 1;
  endtask

  initial begin
    $readmemh($sformatf("operands%0d.hex",I), operands);
    $readmemh($sformatf("fp32%0d.hex",I), reference);
    $readmemh($sformatf("tn%0d.hex",I), last_tn);
    stage = 0;
    rst_n = 0;
    valid = 0;
    cmd = '0;
    bank = 0;
    txn = 0;
    w6_txn = 0;
    cancel = 0;
    flush = 0;
    owner = I[0];
    generation = {16'h39,16'h23};
    op_seq = 1;
    w6_req = 0;
    protected_banks = 0;
    expecting_fault = 0;
    hold = 1;
    while (!start) @(negedge clk);
    rst_n = 1;
    drive(SEED,0,0);
    cmd[0].dst_index[4:1] = 1;
    refuse(0,"MISALIGNED",1);
    drive(MAC,0,0);
    refuse(0,"NO_SEED",0);
    compute(0);
    drive(DRAIN,0,0);
    txn = identity(2);
    refuse(0,"WRONG_TXN",1);
    drive(DRAIN,0,0);
    cmd[0].owner_id = !owner;
    cmd[0].rob_tag[0] = !owner;
    cmd[0].rob_tag[`CN_TAG_CTX_GEN_MSB:`CN_TAG_CTX_GEN_LSB] = generation[!owner];
    refuse(0,"WRONG_OWNER",1);
    begin_drain(0);
    if (serial) begin
      finish_drain(0);
      for (int c=1; c<3; c++) begin
        compute(c);
        begin_drain(c);
        finish_drain(c);
      end
    end else begin
      compute(1);
      if (!overlap) $fatal(1,"T008_ASSERT NO_MD i=%0d edge=%0d", I,tick);
      drive(SEED,2,0);
      refuse(0,"EARLY_REUSE",0);
      finish_drain(0);
      compute(2);
      for (int c=1; c<3; c++) begin
        begin_drain(c);
        finish_drain(c);
      end
      // Cancellation drains the four accepted child obligations, without
      // exposing a new chain before the matching failure-terminal broadcast.
      compute(3);
      begin_drain(3);
      cancel[owner] = 1;
      repeat (8) @(negedge clk);
      hold = 0;
      while (delivered[3]!=4) @(negedge clk);
      terminal(3);
      cancel = 0;
      sync_phase(1);
      compute(4);
      drive(DRAIN,4,0);
      cmd[0].rob_tag[`CN_TAG_CTX_GEN_MSB:`CN_TAG_CTX_GEN_LSB] = generation[owner]-1;
      refuse(4,"STALE_GENERATION",1);
      begin_drain(4);
      finish_drain(4);
      // Hand off on normal W6 alone, with neither flush nor cold reset
      // between the old owner's last delivery and the new owner's seed.
      sync_phase(2);
      owner = !owner;
      // Global flush and cold reset each invalidate a held result and the
      // other accepted children. Restart with a fresh seed after each cut.
      for (int c=5; c<=6; c++) begin
        compute(c);
        begin_drain(c);
        flush = c==5;
        rst_n = c!=6;
        @(negedge clk);
        protected_banks = 0;
        flush = 0;
        rst_n = 1;
        hold = 0;
        repeat (8) @(negedge clk);
        if (delivered[c] || out_valid) $fatal(1,"T008_ASSERT LATE_CHILD i=%0d c=%0d", I,c);
        $display("T008 %0d %0d %0d CUT %0d", I,c,tick,requested[c]-delivered[c]);
        sync_phase(c-2);
      end
      compute(7);
      begin_drain(7);
      finish_drain(7);
    end
    repeat (12) @(negedge clk);
    for (int c=0; c<(serial ? 3 : CHAINS); c++)
      $display("T008 %0d %0d %0d TOTAL %0d %0d %0d %0d %0d %0d", I,c,tick,accepted[c],
               retired[c],requested[c],delivered[c],words[c],held[c]);
    sync_phase(5);
  end
endmodule

module tb_cu_dual_am;
  logic clk = 0;
  int tick = 0;
  always #5 clk = ~clk;
  always @(posedge clk) tick <= tick+1;
  logic start, serial;
  logic [1:0] req;
  logic [1:0][31:0] txn;
  int stage [2];
  for (genvar i=0; i<2; i++) begin : instances
    t008_peer #(.I(i)) peer (
      .clk, .start, .serial, .tick, .peer_stage(stage[1-i]), .stage(stage[i]),
      .w6_req(req[i]), .w6_txn(txn[i]), .release_valid(|req),
      .release_txn(req[0] ? txn[0] : txn[1])
    );
  end

  // Exercise the real MT decode even when the full TM=16/TN=16 PE schedule
  // happens to avoid a collision: port 0 writes (0,0), all later *disabled*
  // ports also address (0,0). Their don't-care payload must never win.
  logic mt_rst_n;
  logic [`NUM_BLK-1:0][`NUM_BLKPORT-1:0][`SUBTILE_SIZE-1:0] enables;
  logic [`NUM_BLK-1:0][`NUM_BLKPORT-1:0][`SUBTILE_SIZE*8-1:0] writes, reads;
  zvt_mt collision (
    .clk, .rst_n(mt_rst_n), .readMtIdx('0), .readSubIdx('0), .readData(reads),
    .writeEn(enables), .writeMtIdx('0), .writeSubIdx('0), .writeData(writes),
    .cu_bank_i(1'b0), .cu_row_i('0), .cu_col_i('0), .cu_data_o(), .cu_hazard_o()
  );
  initial begin
    serial = $test$plusargs("serial");
    start = 0;
    mt_rst_n = 0;
    enables = 0;
    writes = 0;
    repeat (3) @(negedge clk);
    mt_rst_n = 1;
    writes[0][0] = 128'h40800000_40400000_40000000_3f800000;
    enables[0][0] = '1;
    @(negedge clk);
    enables = 0;
    if (reads[0][0] !== writes[0][0]) $fatal(1,"T008_ASSERT MT_COLLISION got=%h", reads[0][0]);
    $display("T008_COLLISION %h", reads[0][0]);
    @(posedge clk);
    start = 1;
    while (stage[0]!=5 || stage[1]!=5) @(posedge clk);
    $display("T008_PASS tb_cu_dual_am serial=%0d", serial);
    $finish;
  end
  initial begin
    repeat (30000) @(posedge clk);
    $fatal(1,"T008_ASSERT TIMEOUT stage=%0d/%0d", stage[0],stage[1]);
  end
endmodule
