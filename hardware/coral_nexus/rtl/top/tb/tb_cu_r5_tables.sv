// Exercise the physical stream, not a claim that these capacity probes fit a policy envelope.
`timescale 1ns/1ps
`include "cu_r5_slice.svh"
module tb_cu_r5_tables;
  import cu_r5_slice_pkg::*;
  bit clk,rst_n,setup,valid,slot;
  bit [10:0] idx,count;
  bit [63:0] data,epoch;
  bit [1:0] ready;
  wire [1:0] active,supported,stream_slots;
  source_t sources[2][10];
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
    .sources_o(sources),.stream_o(stream_slots),
    .inbound_events_o(),.outbound_events_o(),.chain_ordinal_o());

  bit m_rst_n,m_setup,m_valid,m_slot;
  bit [10:0] m_idx,m_count;
  bit [63:0] m_data;
  wire [1:0] m_active,m_supported,m_stream_slots;
  wire m_stream_ready,m_fault;
  source_t m_sources[2][10];
  cu_exec_tables #(.INSTANCES(3)) dut_m(
    .clk,.rst_n(m_rst_n),.exec_i(1'b1),.setup_fire_i(m_setup),.setup_pid_i(m_slot ? 64'd2 : 64'd1),
    .setup_ver_i(64'd7),.setup_epoch_i(64'h1_0000_0009),.setup_addr_i(m_slot ? 64'd4096 : 64'd0),
    .setup_hash_i(m_slot ? 256'd42 : 256'd41),.valid_i(m_valid),.ready_o(m_stream_ready),.slot_i(m_slot),
    .index_i(m_idx),.count_i(m_count),.word_i(m_data),.resident_i(2'b11),.ready_i(2'b11),.ident_valid_i(2'b11),
    .pid_i({64'd1,64'd2}),.ver_i({64'd7,64'd7}),.epoch_i({64'h1_0000_0009,64'h1_0000_0009}),
    .addr_i({64'd0,64'd4096}),.hash_i({256'd41,256'd42}),.active_o(m_active),.fault_o(m_fault),
    .query_slot_i(m_slot),.query_action_i(5'd0),.action_o(),.binding_o(),
    .action_valid_o(),.frame_o(),.stack_top_o(),.bindings_o(),.actions_o(),.pairs_o(),
    .stack_low_o(),.operations_o(),.views_o(),.chains_o(),
    .operation_o(),.operation_valid_o(),
    .operations(),.phase_ordinal_o(),
    .query_view_i(5'd0),.view_o(),.view_valid_o(),
    .query_chain_i(4'd0),.chain_o(),.chain_valid_o(),.supported_o(m_supported),
    .move_inbound_i(1'b1),.move_offset_i(32'd0),
    .move_len_i(32'd0),.move_pc_i(32'd0),.move_view_ok_o(),
    .sources_o(m_sources),.stream_o(m_stream_slots),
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
      ck(!fault && active==prior && !query_valid && !stream_slots[slot] && sources[slot][0]=='0,
         "no authority from a partial stream");
      ck(!operation_valid && !view_valid && !chain_valid && !move_ok,"partial row exposed");
      send_word(i,payload(i,views,chains));
    end
    ck(!fault && active==(prior | (slot ? 2'b01:2'b10)) && query_valid && !stream_slots[slot] &&
       !sources[slot][0].valid,"activation on exact final word");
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
      ck(!fault && !supported[0] && !query_valid && !stream_slots[0] && sources[0][0]=='0,
         "partial one-chain stream exposed");
      send_word(i,one_chain_word(i,preload_v,tail_v,m_v,n_v,k_v,mm_v,nm_v,
                                 seed_mt,seed_vt,mac_mt,mac_vt,drain_mt,drain_vt));
    end
    #1;
    ck(!fault && active==2'b10,why);
    ck(supported[0]==expect_ok && query_valid==expect_ok &&
       operation_valid==expect_ok && chain_valid==expect_ok &&
       !stream_slots[0] && !sources[0][0].valid,why);
  endtask

  typedef struct packed {
    logic [63:0] frame,stack_low,stack_top;
    logic [63:0] va_off,va_len,va_pc0,va_pc1,va_rd,va_wr;
    logic [63:0] vb_off,vb_len,vb_pc0,vb_pc1,vb_rd,vb_wr;
    logic [63:0] ph,preload,tail,m,n,k,mm,nm;
    logic [63:0] slice_k,a_view,b_view,a_off,b_off,a_stride,b_stride;
    logic [63:0] la0,la1,lb0,lb1;
    logic [63:0] seed_mt,seed_vt,mac_mt,mac_vt,drain_mt,drain_vt;
  } n1_cfg_t;

  function automatic n1_cfg_t default_ref_preload();
    n1_cfg_t c;
    c='0;
    c.frame=8192;
    c.va_off=64;c.va_len=1088;c.va_pc0=8;c.va_pc1=4096;c.va_rd=1;c.va_wr=0;
    c.vb_off=1280;c.vb_len=1088;c.vb_pc0=8;c.vb_pc1=4096;c.vb_rd=1;c.vb_wr=1;
    c.ph=0;c.preload=1;c.tail=0;c.m=16;c.n=16;c.k=32;c.mm=64'hffff;c.nm=64'hffff;
    c.slice_k=16;c.a_view=0;c.b_view=1;c.a_off=32;c.b_off=64;c.a_stride=32;c.b_stride=32;
    c.la0=8;c.la1=40;c.lb0=40;c.lb1=72;
    c.seed_mt=16417;c.seed_vt=210;c.mac_mt=16450;c.mac_vt=457;c.drain_mt=16417;c.drain_vt=210;
    return c;
  endfunction

  function automatic n1_cfg_t default_tail_preload();
    n1_cfg_t c;
    c='0;
    c.frame=8192;
    c.va_off=32;c.va_len=120;c.va_pc0=0;c.va_pc1=256;c.va_rd=1;c.va_wr=0;
    c.vb_off=256;c.vb_len=118;c.vb_pc0=0;c.vb_pc1=256;c.vb_rd=1;c.vb_wr=1;
    c.ph=0;c.preload=1;c.tail=1;c.m=12;c.n=11;c.k=5;c.mm=64'h0fff;c.nm=64'h07ff;
    c.slice_k=2;c.a_view=0;c.b_view=1;c.a_off=0;c.b_off=0;c.a_stride=24;c.b_stride=24;
    c.la0=0;c.la1=32;c.lb0=32;c.lb1=64;
    c.seed_mt=12321;c.seed_vt=210;c.mac_mt=12322;c.mac_vt=457;c.drain_mt=12321;c.drain_vt=210;
    return c;
  endfunction

  function automatic logic [63:0] n1_preload_word(input int pos,input n1_cfg_t c);
    int row_num,field_no;
    if (pos<9) begin
      case(pos)
        0:return c.frame;1:return c.stack_low;2:return c.stack_top;
        3,4,8:return 1;5,6:return 3;7:return 2;default:return 0;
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
        6:return row_num==0 ? c.seed_mt : (row_num==1 ? c.mac_mt : c.drain_mt);
        default:return row_num==0 ? c.seed_vt : (row_num==1 ? c.mac_vt : c.drain_vt);
      endcase
    end
    if (pos<84) begin
      case(pos-78)
        0:return c.va_off;1:return c.va_len;2:return c.va_pc0;
        3:return c.va_pc1;4:return c.va_rd;default:return c.va_wr;
      endcase
    end
    if (pos<90) begin
      case(pos-84)
        0:return c.vb_off;1:return c.vb_len;2:return c.vb_pc0;
        3:return c.vb_pc1;4:return c.vb_rd;default:return c.vb_wr;
      endcase
    end
    case(pos-90)
      0:return c.ph;1:return c.preload;2:return c.tail;3:return c.m;4:return c.n;
      5:return c.k;6:return c.mm;7:return c.nm;8:return c.slice_k;9:return c.a_view;
      10:return c.b_view;11:return c.a_off;12:return c.b_off;13:return c.a_stride;
      14:return c.b_stride;15:return c.la0;16:return c.la1;17:return c.lb0;default:return c.lb1;
    endcase
  endfunction

  task automatic check_n1_preload(input n1_cfg_t cfg,input bit expect_ok,input string why);
    restart();
    count=11'd109;
    for (int i=0;i<109;i++) begin
      ck(!fault && !supported[0] && !stream_slots[0] && sources[0][0]=='0,
         "partial preload stream exposed");
      send_word(i,n1_preload_word(i,cfg));
    end
    #1;
    ck(!fault && active==2'b10,why);
    ck(supported[0]==expect_ok && query_valid==expect_ok &&
       operation_valid==expect_ok && chain_valid==expect_ok,why);
    if (expect_ok && cfg.preload==64'd1) begin
      ck(stream_slots[0] && !stream_slots[1],why);
      ck(sources[0][0].valid && !sources[0][0].slot &&
         sources[0][0].phase==cfg.ph[5:0] && sources[0][0].k==cfg.k[31:0] &&
         sources[0][0].slice_k==cfg.slice_k[5:0],why);
      ck(sources[0][0].src[0].base==cfg.va_off[31:0]+cfg.a_off[31:0] &&
         sources[0][0].src[0].stride==cfg.a_stride[31:0] &&
         sources[0][0].src[0].pc_begin==cfg.la0[31:0] &&
         sources[0][0].src[0].pc_end==cfg.la1[31:0] &&
         sources[0][0].src[0].bytes=={cfg.m[4:0],1'b0} &&
         sources[0][0].src[0].writable==cfg.va_wr[0] &&
         sources[0][0].src[0].view_begin==cfg.va_pc0[31:0] &&
         sources[0][0].src[0].view_end==cfg.va_pc1[31:0],why);
      ck(sources[0][0].src[1].base==cfg.vb_off[31:0]+cfg.b_off[31:0] &&
         sources[0][0].src[1].stride==cfg.b_stride[31:0] &&
         sources[0][0].src[1].pc_begin==cfg.lb0[31:0] &&
         sources[0][0].src[1].pc_end==cfg.lb1[31:0] &&
         sources[0][0].src[1].bytes=={cfg.n[4:0],1'b0} &&
         sources[0][0].src[1].writable==cfg.vb_wr[0] &&
         sources[0][0].src[1].view_begin==cfg.vb_pc0[31:0] &&
         sources[0][0].src[1].view_end==cfg.vb_pc1[31:0],why);
      for (int c=1;c<10;c++) ck(sources[0][c]=='0,why);
    end else begin
      ck(!stream_slots[0] && sources[0][0]=='0,why);
    end
  endtask

  task automatic m_arm(input bit bank);
    m_slot=bank; m_setup=1;tick();m_setup=0;
  endtask
  task automatic m_restart;
    m_rst_n=0;m_valid=0;m_setup=0;tick();m_rst_n=1;m_arm(0);
  endtask
  task automatic m_send_word(input int pos,input logic [63:0] word_data);
    m_valid=1;m_idx=11'(pos);m_data=word_data;#1;
    ck(m_stream_ready,"multi open stream must accept words");tick();m_valid=0;
  endtask

  function automatic logic [63:0] multi_word(
    input int pos,input logic [63:0] phase_inst_v,slot0_v,slot1_v,op0_pc_v,
    input bit c0_pre,c1_pre
  );
    int row_num,field_no;
    if (pos<9) begin
      case(pos)
        0:return 31744;3,4,7,8:return 2;5:return 5;6:return 6;default:return 0;
      endcase
    end
    if (pos<15) begin
      row_num=(pos-9)/3;field_no=(pos-9)%3;
      case(field_no)
        0:return 1;2:return row_num==0 ? 64'd8192 : 64'd16384;default:return 0;
      endcase
    end
    if (pos<85) begin
      row_num=(pos-15)/14;field_no=(pos-15)%14;
      if (field_no==12) return 64'(row_num);
      if (row_num==0) return field_no==0 ? 64'd1 : (field_no==8 ? 64'd8192 : 64'd0);
      if (row_num==1) begin
        case(field_no)
          0,5:return 1;7:return 8192;8:return 16384;default:return 0;
        endcase
      end
      if (row_num==2) return field_no==2 ? 64'd1 : (field_no==9 ? phase_inst_v : 64'd0);
      if (row_num==3) begin
        case(field_no)
          3:return 1;10:return slot0_v;13:return 4;default:return 0;
        endcase
      end
      case(field_no)
        3:return 1;10:return slot1_v;13:return 4;default:return 0;
      endcase
    end
    if (pos<133) begin
      row_num=(pos-85)/8;field_no=(pos-85)%8;
      case(field_no)
        0:return 64'(row_num/3);
        1,2,3:return 64'(field_no==1+row_num%3);
        4:return op0_pc_v+64'(row_num)*4;
        5:return op0_pc_v+64'(row_num+1)*4;
        6:return row_num%3==1 ? 16450 : 16417;
        default:return row_num%3==1 ? 457 : 210;
      endcase
    end
    if (pos<139) begin
      case(pos-133)
        1:return 8192;3:return 4096;4:return 1;default:return 0;
      endcase
    end
    if (pos<145) begin
      case(pos-139)
        0:return 8192;1:return 16384;3:return 4096;4,5:return 1;default:return 0;
      endcase
    end
    row_num=(pos-145)/19;field_no=(pos-145)%19;
    case(field_no)
      0:return 0;
      1:return 64'(row_num==0 ? c0_pre : c1_pre);
      2:return 0;
      3,4:return 16;
      5:return 256;
      6,7:return 64'hffff;
      default: begin
        if (!(row_num==0 ? c0_pre : c1_pre)) return 0;
        case(field_no)
          8:return 32;9:return 0;10:return 1;
          11:return 0;12:return row_num==0 ? 64'd0 : 64'd8192;
          13,14:return 32;
          15:return row_num==0 ? 64'd16 : 64'd80;
          16:return row_num==0 ? 64'd48 : 64'd112;
          17:return row_num==0 ? 64'd48 : 64'd112;
          default:return row_num==0 ? 64'd80 : 64'd144;
        endcase
      end
    endcase
  endfunction

  task automatic send_multi_slot(
    input bit bank,input logic [63:0] phase_inst_v,slot0_v,slot1_v,op0_pc_v,
    input bit c0_pre,c1_pre
  );
    m_slot=bank;
    m_count=11'd183;
    for (int i=0;i<183;i++) begin
      ck(!m_fault && !m_supported[bank] && !m_stream_slots[bank] && m_sources[bank][0]=='0,
         "partial multi stream exposed");
      m_send_word(i,multi_word(i,phase_inst_v,slot0_v,slot1_v,op0_pc_v,c0_pre,c1_pre));
    end
    #1;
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
    begin
      n1_cfg_t cfg;
      // N1 positive preload: reference TK2, tail c048_tm12 strided, reference TK1 odd-K/odd-slice.
      check_n1_preload(default_ref_preload(),1'b1,"N1 ref TK2 preload accepted");
      check_n1_preload(default_tail_preload(),1'b1,"N1 c048_tm12 strided preload accepted");
      cfg=default_ref_preload();
      cfg.k=5;cfg.slice_k=3;cfg.mac_mt=16418;cfg.mac_vt=457;
      check_n1_preload(cfg,1'b1,"N1 ref TK1 odd-K odd-slice preload accepted");
      // N1 slot isolation: slot 0 VRF, slot 1 preload, then ready loss clears slot 1 only.
      restart();
      count=11'd103;
      for (int i=0;i<103;i++)
        send_word(i,one_chain_word(i,0,0,16,16,5,64'hffff,64'hffff,
                                   16417,210,16418,457,16417,210));
      arm(1);
      cfg=default_tail_preload();
      count=11'd109;
      for (int i=0;i<109;i++) send_word(i,n1_preload_word(i,cfg));
      #1;
      ck(!fault && supported==2'b11 && stream_slots==2'b10 &&
         !sources[0][0].valid && sources[1][0].valid &&
         sources[1][0].src[0].bytes==6'd24 && sources[1][0].src[1].bytes==6'd22,
         "physical A VRF and physical B preload kept distinct");
      ready=2'b10;#1;
      ck(supported==2'b01 && stream_slots==2'b00 && sources[1][0]=='0,
         "ready loss clears physical B preload immediately");
      // N1 negative preload checks: widths, VRF-nonzero, slice limits, odd TK2, views, stack,
      // span, stride, alignment, chain PC bounds/overlap, phase ordinal.
      cfg=default_ref_preload(); cfg.preload=64'h1_0000_0001;
      check_n1_preload(cfg,1'b0,"high-bit preload flag rejected");
      cfg=default_ref_preload();
      cfg.preload=0;cfg.a_view=0;cfg.b_view=0;cfg.a_off=0;cfg.b_off=0;
      cfg.a_stride=0;cfg.b_stride=0;cfg.la0=0;cfg.la1=0;cfg.lb0=0;cfg.lb1=0;
      check_n1_preload(cfg,1'b0,"VRF chain with nonzero slice_k rejected");
      cfg=default_ref_preload(); cfg.slice_k=0;
      check_n1_preload(cfg,1'b0,"zero slice_k rejected");
      cfg=default_ref_preload(); cfg.k=64;cfg.va_len=2080;cfg.vb_len=2112;cfg.slice_k=34;
      check_n1_preload(cfg,1'b0,"slice_k over 32 rejected");
      cfg=default_ref_preload(); cfg.k=16;cfg.slice_k=18;
      check_n1_preload(cfg,1'b0,"slice_k exceeding k rejected");
      cfg=default_ref_preload(); cfg.k=6;cfg.slice_k=3;
      check_n1_preload(cfg,1'b0,"odd slice_k under TK2-only rejected");
      cfg=default_ref_preload(); cfg.k=5;cfg.slice_k=2;
      check_n1_preload(cfg,1'b0,"odd k under TK2-only preload rejected");
      cfg=default_ref_preload(); cfg.a_view=2;
      check_n1_preload(cfg,1'b0,"out-of-range a_view rejected");
      cfg=default_ref_preload(); cfg.b_view=64'h1_0000_0001;
      check_n1_preload(cfg,1'b0,"high-bit b_view rejected");
      cfg=default_ref_preload(); cfg.va_rd=0;cfg.va_wr=1;
      check_n1_preload(cfg,1'b0,"non-readable a_view rejected");
      cfg=default_ref_preload(); cfg.vb_rd=0;cfg.vb_wr=1;
      check_n1_preload(cfg,1'b0,"non-readable b_view rejected");
      cfg=default_ref_preload(); cfg.stack_low=64;cfg.stack_top=128;
      check_n1_preload(cfg,1'b0,"preload view overlapping stack rejected");
      cfg=default_ref_preload(); cfg.a_off=64'h1_0000_0000;
      check_n1_preload(cfg,1'b0,"high-bit a_offset rejected");
      cfg=default_ref_preload(); cfg.b_stride=64'h1_0000_0020;
      check_n1_preload(cfg,1'b0,"high-bit b_stride rejected");
      cfg=default_ref_preload(); cfg.a_off=34;cfg.va_len=1056;
      check_n1_preload(cfg,1'b0,"preload A span exceeding view rejected");
      cfg=default_ref_preload(); cfg.b_off=66;
      check_n1_preload(cfg,1'b0,"preload B span exceeding view rejected");
      cfg=default_tail_preload(); cfg.a_stride=22;
      check_n1_preload(cfg,1'b0,"a_stride below 2*m rejected");
      cfg=default_tail_preload(); cfg.b_stride=20;
      check_n1_preload(cfg,1'b0,"b_stride below 2*n rejected");
      cfg=default_ref_preload(); cfg.a_off=33;
      check_n1_preload(cfg,1'b0,"odd a_offset rejected");
      cfg=default_ref_preload(); cfg.b_stride=33;cfg.vb_len=2048;
      check_n1_preload(cfg,1'b0,"odd b_stride rejected");
      cfg=default_ref_preload(); cfg.va_off=65;
      check_n1_preload(cfg,1'b0,"odd view offset rejected");
      cfg=default_ref_preload(); cfg.la0=10;
      check_n1_preload(cfg,1'b0,"unaligned load_a_begin rejected");
      cfg=default_ref_preload(); cfg.lb1=74;
      check_n1_preload(cfg,1'b0,"unaligned load_b_end rejected");
      cfg=default_ref_preload(); cfg.la0=40;cfg.la1=40;
      check_n1_preload(cfg,1'b0,"empty load_a PC range rejected");
      cfg=default_ref_preload(); cfg.la0=4;
      check_n1_preload(cfg,1'b0,"load_a_begin below view pc_begin rejected");
      cfg=default_tail_preload(); cfg.lb1=260;
      check_n1_preload(cfg,1'b0,"load_b_end above view pc_end rejected");
      cfg=default_ref_preload(); cfg.lb0=36;
      check_n1_preload(cfg,1'b0,"overlapping A/B preload PC ranges rejected");
      cfg=default_ref_preload(); cfg.ph=1;
      check_n1_preload(cfg,1'b0,"out-of-range chain phase rejected");

      // Multi (INSTANCES=3): dual preload, mixed preload/VRF, VRF-only, slot/PC/partial negatives.
      m_restart();
      send_multi_slot(1'b0,2,0,1,4,1'b1,1'b1);
      ck(!m_fault && m_active==2'b10 && m_supported==2'b01 && m_stream_slots==2'b01 &&
         m_sources[0][0].valid && !m_sources[0][0].slot &&
         m_sources[0][0].phase==6'd0 && m_sources[0][0].k==32'd256 &&
         m_sources[0][0].slice_k==6'd32 && m_sources[0][0].src[0].base==32'd0 &&
         m_sources[0][0].src[0].bytes==6'd32 && !m_sources[0][0].src[0].writable &&
         m_sources[0][0].src[1].base==32'd8192 && m_sources[0][0].src[1].bytes==6'd32 &&
         m_sources[0][0].src[1].writable &&
         m_sources[0][1].valid && m_sources[0][1].slot &&
         m_sources[0][1].src[0].base==32'd0 && m_sources[0][1].src[1].base==32'd16384 &&
         m_sources[0][1].src[0].pc_begin==32'd80 && m_sources[0][1].src[1].pc_end==32'd144,
         "multi dual shared-A preload accepted");
      m_arm(1'b1);
      send_multi_slot(1'b1,1,0,1,4,1'b1,1'b1);
      ck(!m_fault && m_active==2'b11 && m_supported==2'b01 && m_stream_slots==2'b01 &&
         m_sources[1][0]=='0 && m_sources[1][1]=='0,
         "multi chain slot exceeding phase instances rejected without disturbing slot 0");
      m_restart();
      send_multi_slot(1'b0,2,0,1,4,1'b1,1'b0);
      ck(!m_fault && m_active==2'b10 && m_supported==2'b01 && m_stream_slots==2'b01 &&
         m_sources[0][0].valid && !m_sources[0][0].slot &&
         !m_sources[0][1].valid && m_sources[0][1].slot &&
         m_sources[0][1].phase==6'd0 && m_sources[0][1].k==32'd256 &&
         m_sources[0][1].slice_k==6'd0 && m_sources[0][1].src=='0,
         "multi mixed preload+VRF preserves VRF logical_slot");
      m_restart();
      send_multi_slot(1'b0,2,0,1,4,1'b0,1'b1);
      ck(!m_fault && m_active==2'b10 && m_supported==2'b01 && m_stream_slots==2'b01 &&
         !m_sources[0][0].valid && !m_sources[0][0].slot && m_sources[0][0].src=='0 &&
         m_sources[0][1].valid && m_sources[0][1].slot,
         "multi mixed VRF+preload preserves both rows");
      m_restart();
      send_multi_slot(1'b0,2,0,1,4,1'b0,1'b0);
      ck(!m_fault && m_active==2'b10 && m_supported==2'b01 && m_stream_slots==2'b00 &&
         !m_sources[0][0].valid && !m_sources[0][0].slot &&
         !m_sources[0][1].valid && m_sources[0][1].slot,
         "multi VRF-only keeps stream_o low and slots intact");
      m_restart();
      send_multi_slot(1'b0,2,0,1,0,1'b1,1'b1);
      ck(!m_fault && m_active==2'b10 && m_supported==2'b00 && m_stream_slots==2'b00 &&
         m_sources[0][0]=='0 && m_sources[0][1]=='0,
         "multi op pc_begin below 4 rejected");
    end
    $display("T024_PASS tb_cu_r5_tables checks=%0d",checks);$finish;
  end
endmodule
