// Exercise the physical stream, not a claim that these capacity probes fit a policy envelope.
`timescale 1ns/1ps
module tb_cu_r5_tables;
  bit clk,rst_n,setup,valid,slot;
  bit [10:0] idx,count;
  bit [63:0] data,epoch;
  bit [1:0] ready;
  wire [1:0] active,supported;
  wire stream_ready,fault,query_valid;
  wire [13:0][63:0] action;
  wire [2:0][63:0] binding_row;
  wire [1:0][5:0] lengths,view_count;
  wire [1:0][3:0] chain_count;
  wire [7:0][63:0] operation;
  wire [5:0][63:0] view_row;
  wire [18:0][63:0] chain;
  wire operation_valid,view_valid,chain_valid,move_ok;
  bit [31:0] pc,move_offset,move_len;
  int checks;
  // Cross the CAM order: physical A is in CAM 1 and physical B in CAM 0.
  cu_exec_tables dut(
    .clk,.rst_n,.exec_i(1'b1),.setup_fire_i(setup),.setup_pid_i(slot ? 64'd2 : 64'd1),
    .setup_ver_i(64'd7),.setup_epoch_i(64'h1_0000_0009),.setup_addr_i(slot ? 64'd4096 : 64'd0),
    .setup_hash_i(slot ? 256'd42 : 256'd41),.valid_i(valid),.ready_o(stream_ready),.slot_i(slot),
    .index_i(idx),.count_i(count),.word_i(data),.resident_i(2'b11),.ready_i(ready),.ident_valid_i(2'b11),
    .pid_i({64'd1,64'd2}),.ver_i({64'd7,64'd7}),.epoch_i({epoch,64'h1_0000_0009}),
    .addr_i({64'd0,64'd4096}),.hash_i({256'd41,256'd42}),.active_o(active),.fault_o(fault),
    .query_slot_i(slot),.query_action_i(5'd0),.action_o(action),.binding_o(binding_row),
    .action_valid_o(query_valid),.frame_o(),.stack_top_o(),.bindings_o(),.actions_o(),.pairs_o(),
    .stack_low_o(),.operations_o(lengths),.views_o(view_count),.chains_o(chain_count),
    .operation_o(operation),.operation_valid_o(operation_valid),
    .operations(),.phase_ordinal_o(),
    .query_view_i(5'd1),.view_o(view_row),.view_valid_o(view_valid),
    .query_chain_i(4'd0),.chain_o(chain),.chain_valid_o(chain_valid),.supported_o(supported),
    .move_inbound_i(1'b1),.move_offset_i(move_offset),
    .move_len_i(move_len),.move_pc_i(pc),.move_view_ok_o(move_ok),
    .inbound_events_o(),.outbound_events_o(),.chain_ordinal_o());

  task automatic tick; #2;clk=1;#2;clk=0;#1;endtask
  task automatic ck(input bit ok,input string why);
    checks++;
    if (!ok) $fatal(1,"CU_R5_TABLE_ASSERT %s count=%0d idx=%0d active=%b fault=%b",why,count,idx,active,fault);
  endtask
  task automatic arm(input bit bank);
    slot=bank; setup=1;tick();setup=0;
  endtask
  task automatic restart;
    rst_n=0;valid=0;setup=0;ready=3;epoch=64'h1_0000_0009;tick();rst_n=1;arm(0);
  endtask
  task automatic send_word(input int pos,input logic [63:0] word_data);
    valid=1;idx=11'(pos);data=word_data;#1;
    ck(stream_ready,"all words of an open stream must be accepted");tick();valid=0;
  endtask

  // Probe 20 bindings, 32 actions, 32 authorizations and independently sized
  // views and chains. Mode words are from w3_vme_mode_tables_v1.json (reference).
  function automatic logic [63:0] payload(input int pos,input int views,input int chains);
    int field_no,row_num;
    if (pos<9) begin
      case(pos)
        0:return 8192;3:return 1;4:return 20;5,6:return 32;7:return 64'(views);8:return 64'(chains);
        default:return 0;
      endcase
    end
    if (pos<69) begin
      case((pos-9)%3)
        0:return 1;2:return 32;default:return 0;
      endcase
    end
    if (pos<517) begin
      row_num=(pos-69)/14;field_no=(pos-69)%14;
      if (field_no==12) return 64'(row_num);
      if (row_num==20) return 64'(field_no==2 || field_no==9);
      if (row_num>20 && row_num<=20+chains) begin
        if (field_no==13) return 64'd1<<20;
        return 64'(field_no==3);
      end
      case(field_no)
        0:return 1;5:return 64'(row_num%20);7:return 64'(row_num%20)*32;8:return 32;
        default:return 0;
      endcase
    end
    if (pos<773) begin
      row_num=(pos-517)/8;field_no=(pos-517)%8;
      case(field_no)
        0:return (64'(row_num)/64'd3)%64'(chains);
        1,2,3:return 64'(field_no==1+row_num%3);
        4:return 64'(row_num)*4;5:return 64'(row_num+1)*4;
        6:return row_num%3==1 ? 16450 : 16417;
        default:return row_num%3==1 ? 457 : 210;
      endcase
    end
    if(pos<773+views*6) begin
      row_num=(pos-773)/6;
      case((pos-773)%6)
        0:return 64'(row_num)*32;1:return 32;3:return 4096;4,5:return 1;
        default:return 0;
      endcase
    end
    case((pos-773-views*6)%19)
      3,4:return 16;5:return 32;6,7:return 65535;default:return 0;
    endcase
  endfunction

  task automatic stream(input int size,input int views,input int chains,input logic [1:0] prior);
    count=11'(size);
    for (int i=0;i<size;i++) begin
      ck(!fault && active==prior && !query_valid,"no authority from a partial stream");
      ck(!operation_valid && !view_valid && !chain_valid && !move_ok,"partial row exposed");
      send_word(i,payload(i,views,chains));
    end
    ck(!fault && active==(prior | (slot ? 2'b01:2'b10)) && query_valid,"activation on exact final word");
    ck(action[0]==1 && action[8]==32 && binding_row[0]==1 && binding_row[2]==32,"v3 header offset");
    ck(lengths[slot]==32 && int'(view_count[slot])==views && int'(chain_count[slot])==chains,"row counts");
    ck(operation_valid && operation[1]==1 && operation[6]==16417,"operation section offset");
    ck(view_valid && view_row[0]==32 && view_row[3]==4096,"view section offset");
    ck(chain_valid && chain[3]==16 && chain[5]==32 && !chain[1][0],"chain section offset");
    pc=4092;move_offset=0;move_len=32;#1;ck(move_ok,"last authorized PC");
    pc=4096;#1;ck(!move_ok,"PC upper bound is exclusive");
    pc=0;move_offset=2;#1;ck(!move_ok,"two partial views are not one capability");
    move_offset=32'hffff_fffe;#1;ck(!move_ok,"wrapped address");
    move_offset=0;move_len=0;#1;ck(!move_ok,"empty MOVE");
  endtask
  function automatic logic [63:0] one_chain_word(
    input int pos,
    input logic [63:0] preload_v,tail_v,m_v,n_v,k_v,mm_v,nm_v,
    input logic [63:0] seed_mt,seed_vt,mac_mt,mac_vt,drain_mt,drain_vt
  );
    int row_num,field_no;
    if (pos<9) begin
      case(pos)
        0:return 8192;3,4,7,8:return 1;5,6:return 3;default:return 0;
      endcase
    end
    if (pos<12) begin
      case(pos-9)
        0:return 1;2:return 256;default:return 0;
      endcase
    end
    if (pos<54) begin
      row_num=(pos-12)/14;field_no=(pos-12)%14;
      if (field_no==12) return 64'(row_num);
      if (row_num==0) return field_no==0 ? 64'd1 : (field_no==8 ? 64'd256 : 64'd0);
      if (row_num==1) return 64'(field_no==2 || field_no==9);
      return field_no==3 ? 64'd1 : (field_no==13 ? 64'd2 : 64'd0);
    end
    if (pos<78) begin
      row_num=(pos-54)/8;field_no=(pos-54)%8;
      case(field_no)
        0:return 0;
        1,2,3:return 64'(field_no==1+row_num);
        4:return 64'(row_num)*4;5:return 64'(row_num+1)*4;
        6:return row_num==0 ? seed_mt : (row_num==1 ? mac_mt : drain_mt);
        default:return row_num==0 ? seed_vt : (row_num==1 ? mac_vt : drain_vt);
      endcase
    end
    if (pos<84) begin
      case(pos-78)
        1:return 256;3:return 4096;4,5:return 1;default:return 0;
      endcase
    end
    case(pos-84)
      1:return preload_v;2:return tail_v;3:return m_v;4:return n_v;
      5:return k_v;6:return mm_v;7:return nm_v;default:return 0;
    endcase
  endfunction

  task automatic check_one_chain(
    input bit expect_ok,input string why,
    input logic [63:0] preload_v,tail_v,m_v,n_v,k_v,mm_v,nm_v,
    input logic [63:0] seed_mt,seed_vt,mac_mt,mac_vt,drain_mt,drain_vt
  );
    restart();
    count=11'd103;
    for (int i=0;i<103;i++) begin
      ck(!fault && !supported[0] && !query_valid,"partial one-chain stream exposed");
      send_word(i,one_chain_word(i,preload_v,tail_v,m_v,n_v,k_v,mm_v,nm_v,
                                 seed_mt,seed_vt,mac_mt,mac_vt,drain_mt,drain_vt));
    end
    #1;
    ck(!fault && active==2'b10,why);
    ck(supported[0]==expect_ok && query_valid==expect_ok &&
       operation_valid==expect_ok && chain_valid==expect_ok,why);
  endtask
  initial begin
    restart();stream(1023,29,4,0);
    restart();stream(1024,26,5,0);
    arm(1);stream(1025,23,6,2);
    slot=0;epoch=9;#1;ck(active==1 && !query_valid,"high epoch mismatch");
    tick();epoch=64'h1_0000_0009;#1;ck(active==1 && !query_valid,"no resurrection");
    slot=1;ready=2;#1;ck(active==0 && !query_valid,"readiness belongs to the selected CAM entry");
    restart();count=1191;send_word(0,8192);ck(!fault && !query_valid,"upper bound is representable");
    restart();count=1192;send_word(0,8192);ck(fault && !query_valid,"first word over the bound");
    restart();count=1024;
    for(int i=0;i<9;i++) send_word(i,payload(i,29,4));
    ck(fault && !query_valid,"header counts disagree with stream length");
    restart();count=1024;send_word(0,8192);count=1023;send_word(1,0);
    ck(fault && !query_valid,"word count changed midway");
    // Short family c048_tm12 12x11x5 and full reference TK1 16x16x5 acceptance.
    check_one_chain(1'b1,"c048_tm12 12x11x5 accepted",
      0,1,12,11,5,64'h0fff,64'h07ff,12321,210,12322,457,12321,210);
    ck(chain[2]==1 && chain[3]==12 && chain[4]==11 && chain[5]==5 &&
       chain[6]==64'h0fff && chain[7]==64'h07ff,"short chain fields");
    check_one_chain(1'b1,"reference TK1 16x16x5 accepted",
      0,0,16,16,5,64'hffff,64'hffff,16417,210,16418,457,16417,210);
    // Corrupt n_mask / m_mask, unknown mode, upper-bit pollution, wrong family, bad shape/K/preload.
    check_one_chain(1'b0,"nonprefix n_mask rejected",
      0,1,12,11,5,64'h0fff,64'h0ffe,12321,210,12322,457,12321,210);
    check_one_chain(1'b0,"overwide n_mask rejected",
      0,1,12,11,5,64'h0fff,64'h0fff,12321,210,12322,457,12321,210);
    check_one_chain(1'b0,"high-bit n_mask rejected",
      0,1,12,11,5,64'h0fff,64'h1_0000_07ff,12321,210,12322,457,12321,210);
    check_one_chain(1'b0,"nonprefix m_mask rejected",
      0,1,12,11,5,64'h0ffe,64'h07ff,12321,210,12322,457,12321,210);
    check_one_chain(1'b0,"disabled INT8 mode rejected",
      0,0,16,16,5,64'hffff,64'hffff,16417,210,16419,192,16417,210);
    check_one_chain(1'b0,"unknown tail mode rejected",
      0,1,12,11,5,64'h0fff,64'h07ff,12321,210,12322,210,12321,210);
    check_one_chain(1'b0,"high-bit mtype rejected",
      0,1,12,11,5,64'h0fff,64'h07ff,12321,210,64'h1_0000_3022,457,12321,210);
    check_one_chain(1'b0,"high-bit vtype rejected",
      0,1,12,11,5,64'h0fff,64'h07ff,12321,210,12322,64'h1_0000_01c9,12321,210);
    check_one_chain(1'b0,"ref TK1 mode on tail chain rejected",
      0,1,12,11,5,64'h0fff,64'h07ff,12321,210,16418,457,12321,210);
    check_one_chain(1'b0,"ref FP mode on tail chain rejected",
      0,1,12,11,5,64'h0fff,64'h07ff,16417,210,12322,457,12321,210);
    check_one_chain(1'b0,"tail mode on ref chain rejected",
      0,0,16,16,5,64'hffff,64'hffff,16417,210,12322,457,16417,210);
    check_one_chain(1'b0,"unknown family rejected",
      0,2,12,11,5,64'h0fff,64'h07ff,12321,210,12322,457,12321,210);
    check_one_chain(1'b0,"ref shape != 16x16 rejected",
      0,0,16,11,5,64'hffff,64'h07ff,16417,210,16418,457,16417,210);
    check_one_chain(1'b0,"tail TM != 12 rejected",
      0,1,11,11,5,64'h07ff,64'h07ff,12321,210,12322,457,12321,210);
    check_one_chain(1'b0,"tail N == 0 rejected",
      0,1,12,0,5,64'h0fff,64'h0,12321,210,12322,457,12321,210);
    check_one_chain(1'b0,"tail N == 17 rejected",
      0,1,12,17,5,64'h0fff,64'h1ffff,12321,210,12322,457,12321,210);
    check_one_chain(1'b0,"ref TK2-only odd K rejected",
      0,0,16,16,5,64'hffff,64'hffff,16417,210,16450,457,16417,210);
    check_one_chain(1'b0,"zero K rejected",
      0,1,12,11,0,64'h0fff,64'h07ff,12321,210,12322,457,12321,210);
    check_one_chain(1'b0,"preload rejected",
      1,1,12,11,5,64'h0fff,64'h07ff,12321,210,12322,457,12321,210);
    $display("T024_PASS tb_cu_r5_tables checks=%0d",checks);$finish;
  end
endmodule
