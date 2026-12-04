// vme_decl_carrier.sv — C048 native declaration carrier decoder.
//
// The ONLY supported software form is `csrrwi x0, <one of the five allocated
// mregion CSRs>, uimm` (SYSTEM opcode 0x73, funct3 5, rd = x0):
//   START / END           uimm must be 0
//   FIRST/CONTINUE/FINAL  uimm is the sealed chain id (validated by the policy
//                         store / decl front, not encoded into a bitfield here)
// Any other access shape to these addresses is rejected (fault pulse, no
// declaration). The CSR numbers come from protocol/generated/cn_offsets.svh;
// the caller passes them in so no address is typed twice.
//
// The beat is the Core's ACCEPTED declaration-carrier presentation with the real
// Context slot, generation, PC and op_seq of that instruction. No declaration is
// manufactured at top level: declarations are consumed by vme_region_lease /
// vme_decl_front exactly as C045 specifies (write = pending, E1/E2 ownership).
`timescale 1ns/1ps
module vme_decl_carrier
  import vme_region_pkg::*;
#(
  parameter int unsigned CONTEXT_COUNT = 2,
  parameter int unsigned GEN_W         = 16,
  parameter logic [11:0]   CSR_START   = 12'h7ca,
  parameter logic [11:0]   CSR_END     = 12'h7cb,
  parameter logic [11:0]   CSR_FIRST   = 12'h7cc,
  parameter logic [11:0]   CSR_CONTINUE= 12'h7cd,
  parameter logic [11:0]   CSR_FINAL   = 12'h7ce
) (
  input  logic                              clk_i,
  input  logic                              rst_ni,

  // One accepted carrier per Context. `carrier_valid_i[c]` means the Core
  // accepted this instruction; metadata is that instruction's own owner/PC.
  input  logic [CONTEXT_COUNT-1:0]          carrier_valid_i,
  input  logic [CONTEXT_COUNT-1:0][31:0]    carrier_inst_i,
  input  logic [CONTEXT_COUNT-1:0][GEN_W-1:0] carrier_ctx_gen_i,
  input  logic [CONTEXT_COUNT-1:0][31:0]    carrier_pc_i,
  input  logic [CONTEXT_COUNT-1:0][31:0]    carrier_op_seq_i,

  // Declaration writes to C044 lease / C045 decl front.
  output logic [CONTEXT_COUNT-1:0]          decl_wr_valid_o,
  output logic [CONTEXT_COUNT-1:0][2:0]     decl_wr_kind_o,
  output logic [CONTEXT_COUNT-1:0][7:0]     decl_wr_chain_id_o,
  output logic [CONTEXT_COUNT-1:0]          end_accept_o,

  // A rejected carrier is a protocol fault; no declaration and no END is issued.
  output logic                              fault_valid_o,
  output logic [7:0]                        fault_code_o,
  output logic [7:0]                        fault_ctx_o
);

  localparam logic [7:0] F_BAD_FORM   = 8'd1;
  localparam logic [7:0] F_BAD_UIMM   = 8'd2;

  logic [CONTEXT_COUNT-1:0] dec_ok;
  logic [CONTEXT_COUNT-1:0] dec_bad;
  logic [CONTEXT_COUNT-1:0][2:0] dec_kind;
  logic [CONTEXT_COUNT-1:0][7:0] dec_cid;
  logic [CONTEXT_COUNT-1:0] dec_end;
  logic [CONTEXT_COUNT-1:0][7:0] dec_fault;

  always_comb begin
    for (int c = 0; c < CONTEXT_COUNT; c++) begin : dec
      automatic logic [6:0]  opcode;
      automatic logic [2:0]  funct3;
      automatic logic [4:0]  rd;
      automatic logic [11:0] csr;
      automatic logic [4:0]  uimm;
      automatic logic        hit;
      automatic logic [2:0]  kind;
      automatic logic        uimm_ok;

      opcode = carrier_inst_i[c][6:0];
      funct3 = carrier_inst_i[c][14:12];
      rd     = carrier_inst_i[c][11:7];
      csr    = carrier_inst_i[c][31:20];
      uimm   = carrier_inst_i[c][19:15];

      hit      = 1'b0;
      kind     = DECL_NONE;
      uimm_ok  = 1'b1;
      if (csr == CSR_START) begin
        hit = 1'b1; kind = DECL_REGION_START;
      end else if (csr == CSR_END) begin
        hit = 1'b1; kind = DECL_REGION_END;
      end else if (csr == CSR_FIRST) begin
        hit = 1'b1; kind = DECL_CHAIN_FIRST;
      end else if (csr == CSR_CONTINUE) begin
        hit = 1'b1; kind = DECL_CHAIN_CONTINUE;
      end else if (csr == CSR_FINAL) begin
        hit = 1'b1; kind = DECL_CHAIN_FINAL;
      end

      dec_ok[c]    = 1'b0;
      dec_bad[c]   = 1'b0;
      dec_kind[c]  = kind;
      dec_cid[c]   = 8'(uimm);
      dec_end[c]   = 1'b0;
      dec_fault[c] = '0;

      if (carrier_valid_i[c] && hit) begin
        // exactly CSRRWI rd=x0: SYSTEM, funct3=101, rd=x0
        if ((opcode != 7'b1110011) || (funct3 != 3'b101) || (rd != 5'd0)) begin
          dec_bad[c]   = 1'b1;
          dec_fault[c] = F_BAD_FORM;
        end else begin
          if ((kind == DECL_REGION_START) || (kind == DECL_REGION_END)) begin
            uimm_ok = (uimm == 5'd0);
          end
          if (!uimm_ok) begin
            dec_bad[c]   = 1'b1;
            dec_fault[c] = F_BAD_UIMM;
          end else begin
            dec_ok[c]  = 1'b1;
            dec_end[c] = (kind == DECL_REGION_END);
          end
        end
      end
    end
  end

  assign decl_wr_valid_o    = dec_ok;
  assign decl_wr_kind_o     = dec_kind;
  assign decl_wr_chain_id_o = dec_cid;
  assign end_accept_o       = dec_end;

  always_comb begin
    fault_valid_o = 1'b0;
    fault_code_o  = '0;
    fault_ctx_o   = '0;
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      if (dec_bad[c] && !fault_valid_o) begin
        fault_valid_o = 1'b1;
        fault_code_o  = dec_fault[c];
        fault_ctx_o   = 8'(c);
      end
    end
  end

  // Context generation/PC/op_seq are the carrier's own identity; they are kept
  // on the boundary so the integrator can attribute audit/fault records without
  // re-deriving them from a fetch PC or the current running Context.
  logic unused_ok;
  assign unused_ok = &{1'b0, carrier_ctx_gen_i, carrier_pc_i, carrier_op_seq_i};

endmodule
