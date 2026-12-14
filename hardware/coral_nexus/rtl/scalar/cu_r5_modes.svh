// Module-local state ids, not ABI encodings. The exact authorized word pairs and
// transitions are checked against w3_vme_mode_tables_v1.json and w5_c048_mode_tables_v1.json.
localparam logic [2:0] R5_NONE=3'd0;
localparam logic [2:0] R5_CLEAR=3'd1;
localparam logic [2:0] R5_FP=3'd2;
localparam logic [2:0] R5_TK1=3'd3;
localparam logic [2:0] R5_TK2=3'd4;
localparam logic [2:0] R5_TAIL_FP=3'd5;
localparam logic [2:0] R5_TAIL_K=3'd6;

function automatic logic [2:0] cu_r5_mode(input logic [31:0] mt,vt);
  case ({mt,vt})
    {32'd16417,32'd210}:return R5_FP;
    {32'd16418,32'd457}:return R5_TK1;
    {32'd16450,32'd457}:return R5_TK2;
    {32'd12321,32'd210}:return R5_TAIL_FP;
    {32'd12322,32'd457}:return R5_TAIL_K;
    default:return R5_NONE;
  endcase
endfunction

function automatic logic cu_r5_transition(input logic [2:0] prior,next_mode);
  case ({prior,next_mode})
    {R5_NONE,R5_FP}:return 1'b1;
    {R5_FP,R5_TK1}:return 1'b1;
    {R5_FP,R5_TK2}:return 1'b1;
    {R5_TK1,R5_FP}:return 1'b1;
    {R5_TK2,R5_FP}:return 1'b1;
    {R5_TK1,R5_TK2}:return 1'b1;
    {R5_TK2,R5_TK1}:return 1'b1;
    {R5_FP,R5_FP}:return 1'b1;
    {R5_FP,R5_CLEAR}:return 1'b1;
    {R5_TK1,R5_CLEAR}:return 1'b1;
    {R5_TK2,R5_CLEAR}:return 1'b1;
    {R5_CLEAR,R5_FP}:return 1'b1;
    {R5_CLEAR,R5_TK1}:return 1'b1;
    {R5_CLEAR,R5_TK2}:return 1'b1;
    {R5_NONE,R5_TAIL_FP}:return 1'b1;
    {R5_TAIL_FP,R5_TAIL_K}:return 1'b1;
    {R5_TAIL_K,R5_TAIL_FP}:return 1'b1;
    {R5_TAIL_FP,R5_CLEAR}:return 1'b1;
    {R5_TAIL_K,R5_CLEAR}:return 1'b1;
    {R5_CLEAR,R5_TAIL_FP}:return 1'b1;
    {R5_CLEAR,R5_TAIL_K}:return 1'b1;
    default:return 1'b0;
  endcase
endfunction
