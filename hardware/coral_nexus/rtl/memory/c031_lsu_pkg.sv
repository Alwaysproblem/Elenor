// C031 private RTL transport types. Geometry/capacities are sealed-input
// consumers in c029_params_pkg; these structs are not a new wire/silicon ABI.
`timescale 1ns/1ps
package c031_lsu_pkg;
  import c029_params_pkg::*;
  localparam int CTX_W = 32;
  localparam int RECORD_W = $clog2(LSU_CREDIT_CAP);
  localparam int BANK_W = $clog2(BANK_COUNT);
  localparam int ADDR_W = $clog2(BANK_BYTES);
  localparam int BEAT_W = $clog2(BANK_BYTES / DATA_BYTES + 1);
  localparam int TOKEN_W = $clog2(MSHR_ENTRIES);
  localparam int WAITER_W = $clog2(LSU_MSHR_WAITERS);
  localparam logic [1:0] COMPLETED = 2'd0, ISOLATED = 2'd1, FAULTED = 2'd2;
  localparam logic [3:0] ERR_NONE = 4'd0, ERR_OWNER = 4'd1, ERR_RANGE = 4'd2,
    ERR_PERMISSION = 4'd3, ERR_UNINITIALIZED = 4'd4, ERR_MEMORY = 4'd5;

  // C026 scalar identity: generation 16, sequence 32, subop 8. ctx_slot is
  // widened to an explicit transport word and range-checked before indexing.
  typedef struct packed {
    logic [31:0] ctx_slot;
    logic [15:0] ctx_generation;
    logic [31:0] owner_op_seq;
    logic [7:0] subop_id;
  } owner_t;

  // Immutable, trusted binding supplied by the Frame/descriptor owner, not
  // an arbitrary address/binding tuple carried by an untrusted scalar opcode.
  // Each window is installed only while its Context has no old obligations.
  // spm_base is a per-bank byte offset; stripes start at bank 0.
  typedef struct packed {
    logic valid, readable, writable, cached;
    logic [31:0] base, size, spm_base, stripe_bytes;
    logic [31:0] binding_id, binding_generation, binding_offset;
    logic [31:0] arena_generation, scope_epoch;
  } window_t;

  // One scalar memory instruction; byte_count is 1, 2 or 4, including
  // unaligned/cross-stripe accesses. Floating loads/stores use raw 4-byte bits.
  typedef struct packed {
    owner_t owner;
    logic [31:0] pc, address, data;
    logic [4:0] rd;
    logic [2:0] byte_count;
    logic write, unsigned_load, float_reg, fence;
  } request_t;

  typedef struct packed {
    owner_t owner;
    logic [31:0] pc, data;
    logic [4:0] rd;
    logic write, float_reg;
    logic [1:0] final_state;
    logic [3:0] error;
  } completion_t;

  // A bounded LSU record owns each read until the response handshake.
  // Reads may cross a cache line; the miss engine sequences both pieces.
  typedef struct packed {
    owner_t owner;
    logic [RECORD_W-1:0] record_id;
    logic [31:0] binding_id, binding_generation, offset;
    logic [31:0] arena_generation, scope_epoch, profile_generation;
    logic [2:0] byte_count;
  } cache_request_t;

  typedef struct packed {
    owner_t owner;
    logic [RECORD_W-1:0] record_id;
    logic [31:0] data;
    logic [1:0] final_state;
    logic [3:0] error;
  } cache_response_t;

  typedef struct packed {
    logic valid, write;
    logic [BANK_W-1:0] bank;
    logic [ADDR_W-1:0] address;
    logic [BEAT_W-1:0] beats;
    logic wmode, wvalid;
    logic [DATA_BYTES*8-1:0] wdata;
    logic [DATA_BYTES-1:0] wben;
    logic rready;
  } cache_port_request_t;

  typedef struct packed {
    logic ready, reject, wready, rvalid;
    logic [DATA_BYTES*8-1:0] rdata;
    logic [DATA_BYTES-1:0] rben;
    logic done, busy;
  } cache_port_response_t;

  typedef struct packed {
    logic [31:0] txn_id, slice_id, slice_count;
    logic [31:0] binding_id, binding_generation, binding_offset, length;
    logic [31:0] ctx_slot, ctx_generation, arena_generation, scope_epoch;
  } memory_request_t;
  typedef struct packed {
    logic [31:0] txn_id, slice_id, binding_generation, status;
    logic [LINE_BYTES*8-1:0] data;
  } memory_response_t;
  typedef struct packed {
    logic [31:0] txn_id, slice_id, slice_count;
    logic [1:0] final_state;
  } memory_terminal_t;

  // ---- C040d: second (non-scalar) SPM requester of the shared bank ----
  // Private transport widths derived from the sealed C029 geometry; not a
  // new wire/silicon ABI. The two bundles below mirror l1_bank's
  // per-Context compound acquire / write-beat / read-beat / finish
  // interface, so a non-scalar requester (mfe_l1_port) is muxed onto the
  // SAME bank port below the scalar record/credit bookkeeping. The requester
  // presents `valid` with the whole compound request until `ready` or
  // `reject`; an accepted request owns its port until its explicit
  // `fvalid`/`fin_generation` meets `fin_ack`.
  localparam int unsigned SPM_SEG_CNT_W = $clog2(BANK_COUNT + 1);
  localparam int unsigned SPM_LEN_W = $clog2(BANK_BYTES + 1);
  localparam int unsigned SPM_TXN_W = 64;         // private identity storage
  localparam int unsigned SPM_HOLDER_GEN_W = 64;  // private holder generation
  // mfe_local_rsp_t.status produced by mfe_l1_port (0 = complete; every
  // fault returns data = 0, never invented bytes). 1/3/5 equal the
  // c032_mfe_pkg error codes of the same meaning; 13 is local-only.
  localparam logic [3:0] SPM_STS_COMPLETE = 4'd0, SPM_STS_RANGE = 4'd1,
    SPM_STS_PLACEMENT = 4'd3, SPM_STS_MEMORY = 4'd5,
    SPM_STS_UNINITIALIZED = 4'd13;

  typedef struct packed {
    logic valid, write;
    logic [SPM_TXN_W-1:0] txn_id;
    logic [SPM_SEG_CNT_W-1:0] seg_count;
    logic [BANK_COUNT-1:0][BANK_W-1:0] seg_bank;
    logic [BANK_COUNT-1:0][ADDR_W-1:0] seg_addr;
    logic [BANK_COUNT-1:0][SPM_LEN_W-1:0] seg_len;
    logic wvalid;  // write beat offer (segment order, one DATA_BYTES beat per fire)
    logic [DATA_BYTES*8-1:0] wdata;
    logic rready;  // read beat consumption
    logic fvalid;  // explicit finish/release of the accepted holder
    logic [SPM_HOLDER_GEN_W-1:0] fin_generation;
  } spm_request_t;

  typedef struct packed {
    logic ready, reject, wready, rvalid, done;
    logic [2:0] reject_code;  // l1_bank request fault codes 1..6
    logic [SPM_HOLDER_GEN_W-1:0] generation;  // holder generation of an accept
    logic [SPM_TXN_W-1:0] rdata_txn, done_txn;
    logic [DATA_BYTES*8-1:0] rdata;
    logic [DATA_BYTES-1:0] rben;  // stored per-byte validity of the read beat
    logic fin_ready, fin_ack, fin_rej;
    logic [1:0] fin_code;
  } spm_response_t;

  // ---- C048: vector DBus -> shared SPM transport (private) ----
  // The Core's legacy DBus is a 32-byte row with a per-byte write mask; the
  // vector/tile engine reads the row it snoops and writes exactly the masked
  // bytes. These records are private RTL transport types (not a wire ABI):
  // the owner identity is carried with every transaction so the bridge never
  // derives an owner from an address, and the byte mask is honored exactly.
  localparam int unsigned VEC_BYTES = DATA_BYTES;
  localparam int unsigned VEC_SIZE_W = 6;  // 0..32
  typedef struct packed {
    owner_t owner;
    logic [31:0] pc, address;
    logic write;
    logic [VEC_SIZE_W-1:0] size;
    logic [VEC_BYTES*8-1:0] wdata;
    logic [VEC_BYTES-1:0] wmask;
  } vec_request_t;

  typedef struct packed {
    owner_t owner;
    logic [VEC_BYTES*8-1:0] data;
    logic [VEC_BYTES-1:0] bmask;  // bytes whose stored validity was observed
    logic [1:0] final_state;
    logic [3:0] error;
  } vec_response_t;

  // MFE Frame placement in the shared SPM banks, installed per Context by
  // the Frame/ledger owner (trusted, like window_t). Arena byte `o`
  // (mfe_local_req_t.local_offset) is placement byte p = o; stripe
  // si = p / stripe_bytes, bank = si % BANK_COUNT, row = si / BANK_COUNT,
  // bank address = spm_base[bank] + row * stripe_bytes + p % stripe_bytes.
  // The generations are the ledger's full wire words: a request carries
  // 32-bit fields, so a ledger generation above 2^32-1 matches nothing.
  typedef struct packed {
    logic valid;
    logic [63:0] ctx_generation, arena_generation;
    logic [31:0] reserved_bytes, stripe_bytes;
    logic [BANK_COUNT-1:0][31:0] spm_base;
  } mfe_frame_t;
endpackage
