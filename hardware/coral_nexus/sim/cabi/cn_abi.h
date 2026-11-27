/* cn_abi.h — CN co-simulation C ABI v2, authoritative naming (C025 / W1-03,
 * C040e).
 *
 * Contract source:
 * design/coral_nexus_tile/implementation/W1_Boundary_Cosimulation_Plan.md §9.1
 * (bp_end / FREEZE_INDEX / cn_wire.h / CnWire.scala / libcn_sim naming is
 * OBSOLETE). ABI v2: local://c040e-abi-top-contract.md (typed collect records,
 * counted trusted setup, native handle/retirement pins, blob beats).
 *
 * Generated protocol artifacts consumed at build time:
 *   hardware/coral_nexus/protocol/generated/{cn_messages.h, cn_offsets.svh,
 * cn_layout.json} Python side: pipeline_validator/cosim/{abi.py, wire.py}
 * Libraries:   libcn_cosim.so (real Tile top, C040) / libcn_cosim_stub.so
 * (unit-only stub) / libcn_ctrl_endpoint_unit.so (C040a control unit) /
 * libcn_abi_transport_peer.so (C040e ABI transport peer, a unit RTL fixture
 * and never a CS1 target). Teardown:    bp_destroy.
 *
 * Single-threaded; Python is the sole time authority; C never calls back into
 * Python and never executes P4. Fixed-capacity buffers are preallocated by the
 * caller; the C side performs no steady-state allocation.
 */

#ifndef CN_ABI_H_
#define CN_ABI_H_

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define CN_ABI_VERSION 2u

/* Error codes (int return, 0 = success). */
#define CN_OK 0
#define CN_ERR_ARGS 1 /* invalid argument */
#define CN_ERR_STATE \
  2 /* call-order error: missing bp_drive, double collect, ... */
#define CN_ERR_RANGE                                                         \
  3 /* collect buffer too small / slot length exceeds capacity / tick would  \
       overflow the fixed collect ring (the tick is REFUSED before any edge; \
       collect first, then retry) */
#define CN_ERR_ABI 4 /* hash/layout verification failed */
#define CN_ERR_FATAL_DUT                                                   \
  5 /* catchable DUT fatal (uncatchable crash terminates the process). The \
       P1-accepted records of the fatal tick are committed and remain      \
       collectable: a crash report keeps every partial observation. */

/* Protocol error kinds reported through CnStatus.proto_err. */
#define CN_EP_NONE 0
#define CN_EP_PAYLOAD_READY_MISMATCH \
  1 /* payload mutated while valid&&!ready or post-edge mismatch */
#define CN_EP_SIDEBAND_MISMATCH                                       \
  2 /* program_handle_valid_o asserted alongside a beat that is not a \
       PROGRAM_INSTALL_ACK header, or the ACK completed without it */
#define CN_EP_RETIRE_LANE_RANGE \
  3 /* retire_valid_o asserted lanes beyond the build target's lane count */
#define CN_EP_T2G_BEAT_RANGE                                                  \
  4 /* a T2G beat handshake-completed with a word count outside the physical  \
       frame minimum (32 bytes) or above its channel's logical slot capacity: \
       the beat is malformed RTL output and must fail the run, never vanish */

/* Collect record kinds (CnCollect descriptor field `kind`). */
#define CN_REC_G2T_ACCEPT                                                    \
  1u /* a G2T beat (header or body) accepted at P1: byte_len is the accepted \
        wire byte length, zero trailing bytes */
#define CN_REC_T2G_BEAT                                                 \
  2u /* a T2G beat (header frame or raw blob body beat) accepted at P1, \
        followed by byte_len bytes read from the DUT T2G pins */
#define CN_REC_RETIRE                                                        \
  3u /* one native retirement lane accepted at P1: byte_len is 64, followed  \
        by the lane's 16 little-endian u32 words verbatim (ctx_slot,         \
        ctx_generation, op_seq, subop_id, pc, instruction, raw_debug_idx,    \
        scalar_data_low32, trap, flags_valid, fflags, vxsat, replace_fflags, \
        replace_vxsat, commits_frm, frm_value) */

/* Collect record metadata kinds (descriptor field `metadata_kind`). */
#define CN_META_NONE 0u
#define CN_META_INSTALL_HANDLE                                              \
  1u /* metadata_value is the ACTUAL install_service ack_handle, sampled on \
        the program_handle pins together with the PROGRAM_INSTALL_ACK frame \
        at the same P1; never inferred */
#define CN_META_RETIRE_EDGE                                                 \
  2u /* metadata_value is the accepting edge ordinal: the DUT posedge_count \
        after the edge that consumed this retirement lane */

/* CnBeginCfg.stub_flags unit-stub test flags (rejected by production tops and
 * by every real RTL target). Legacy transport fixtures (0x01..0x04) and the
 * lifecycle fixture (0x08..0x40) are mutually exclusive: the ABI fails closed
 * on unknown bits or invalid combinations at bp_begin. */
#define CN_STUB_FLAG_CORRUPT_T2G \
  0x01u /* legacy: flip bit 0 of DUT T2G payload word 0 */
#define CN_STUB_FLAG_EMIT_MEM_REQ \
  0x02u /* legacy: emit a full 136-byte MEM_REQ on MEMORY T2G at tick 0 */
#define CN_STUB_FLAG_GLITCH_PAYLOAD \
  0x04u /* legacy: corrupt post-edge G2T snapshot inside stub */
#define CN_STUB_FLAG_LIFECYCLE                                             \
  0x08u /* explicit unit lifecycle fixture (C035): finite-state admission, \
           rollback, cancel and retirement on real C017 CTRL/EVENT frames */
#define CN_STUB_FLAG_FAIL_HOLD                                               \
  0x10u /* lifecycle: the FIRST otherwise-valid TASK_COMMIT is rejected once \
           with ACK(FAULT); zero hold is established (safe retry) */
#define CN_STUB_FLAG_INPUT_RELEASED                                \
  0x20u /* lifecycle: every admitted task is seeded with the early \
           input-release phase (exactly one PHASE_SIGNAL per task) */
#define CN_STUB_FLAG_FAIL_FINAL                                              \
  0x40u /* lifecycle: the FIRST valid TASK_COMMIT_FINAL is authorized, then  \
           the local installation fails: ACK(FAULT), never a phase signal or \
           success; closure is cancel -> drain -> RETIRE -> terminal */
#define CN_STUB_FLAG_SEQ_FLIP                                                \
  0x80u /* mutation fixture: the FIRST T2G frame emitted per channel carries \
           message_seq+1 (skips one sequence number); proves the driver's    \
           contiguous-sequence detection cannot pass falsely */
#define CN_STUB_FLAG_KNOWN_MASK 0xffu

#define CN_STUB_MAX_LIFECYCLE_TILES \
  4u /* highest physical link id + 1 a lifecycle session may claim */

/* Build-target bounds for the trusted-setup table (overridable at compile
 * time; defaults follow the sealed cs1 install-service geometry). */
#ifndef CN_MAX_SETUPS
#define CN_MAX_SETUPS 8u /* trusted-setup table capacity (SETUP_SLOTS) */
#endif
#ifndef CN_SETUP_PROG_ID_BITS
#define CN_SETUP_PROG_ID_BITS 8u /* C030 PROG_ID_W */
#endif
#ifndef CN_SETUP_EPOCH_BITS
#define CN_SETUP_EPOCH_BITS 32u /* C030 EPOCH_W */
#endif
#ifndef CN_SETUP_ADDR_BITS
#define CN_SETUP_ADDR_BITS 32u /* C030 ADDR_W */
#endif
#ifndef CN_SETUP_SLOT_BYTES
#define CN_SETUP_SLOT_BYTES 4096u /* one pre-linked program slot */
#endif
#ifndef CN_RETIRE_LANES
#define CN_RETIRE_LANES 16u /* real Context count x native retirement lanes */
#endif
#if CN_RETIRE_LANES > 16u
#error "retire_valid_o is 16 bits: lanes beyond 15 cannot be represented"
#endif

struct CnSim; /* opaque handle: C side is the sole owner */

/* One tile x channel x direction port slot; the slot table is generated from
 * protocol/generated/cn_layout.json (never hand-written).
 * For G2T slots: `bytes[0..len)` carries one beat — a complete wire.pack
 * header frame or one raw blob body beat (`len == 0` clears idle). Every beat
 * is 8-byte aligned and at least 32 bytes (the physical frame minimum); blob
 * final beats are zero-padded, and the padding is neither data nor hash input.
 * For T2G slots: optional 1-byte flow-control override (`len ==
 * 1`: `bytes[0] == 0` lowers `t2g_ready` for that channel on the upcoming tick;
 * `bytes[0] != 0` raises `t2g_ready`). */
struct CnSlot {
  uint32_t slot_id;
  const uint8_t* bytes; /* caller memory; consumed/copied inside bp_drive */
  uint32_t len; /* byte length; exceeding slot capacity -> CN_ERR_RANGE */
};

/* bp_drive input batch (caller-allocated; the C side copies within the call).
 */
struct CnIoVec {
  struct CnSlot* slots;
  uint32_t slot_count;
};

/* bp_collect output buffer (caller-allocated; C copies accepted records in).
 * Binary layout written into `buf`:
 *   uint32_t record_count;
 *   uint32_t total_bytes_written;
 *   followed by `record_count` records, each a fixed 24-byte descriptor:
 *     uint32_t slot_id;       (G2T/T2G wire slot; a retirement lane index)
 *     uint32_t kind;          (CN_REC_*)
 *     uint32_t byte_len;      (wire/payload bytes of this record)
 *     uint32_t metadata_kind; (CN_META_*)
 *     uint64_t metadata_value;
 *   followed by byte_len bytes only for CN_REC_T2G_BEAT / CN_REC_RETIRE
 *   records; a CN_REC_G2T_ACCEPT receipt carries byte_len but zero trailing
 *   bytes. */
struct CnCollect {
  uint8_t* buf;
  uint32_t buf_len;
};

/* One slot's shared-slab geometry (read-only query; never mutates functional
 * state). */
struct CnSlotLayout {
  uint32_t slot_id;
  uint32_t offset;
  uint32_t len;
};

/* One trusted program setup, copied at bp_begin. Every value originates in a
 * verified package/ELF (never in incoming PROGRAM wire or blob data): the
 * full ProgramIdentity, the pre-linked placement, the measured text digest
 * and the entry PC. */
struct CnProgramSetup {
  uint64_t program_id;
  uint64_t version;
  uint8_t package_hash[32]; /* byte i at pin bit [8i +: 8] */
  uint64_t program_epoch;
  uint64_t slot_address; /* pre-linked slot address; must equal text_base */
  uint64_t text_base;    /* slot-aligned SRAM offset */
  uint64_t text_bytes;
  uint8_t text_sha256[32]; /* byte i at pin bit [8i +: 8] */
  uint64_t entry_pc;       /* inside [text_base, text_base + text_bytes) */
};

/* Session configuration; bp_begin deep-copies the whole struct AND the counted
 * setup array, retaining no caller pointer. */
struct CnBeginCfg {
  uint32_t abi_version; /* must equal CN_ABI_VERSION */
  uint32_t tile_count;  /* must equal 1 */
  uint32_t ready_seed;  /* deterministic ready-lowering seed (stub only) */
  int32_t
      inject_fatal_at_tick; /* -1 = never; else catchable fatal at that tick */
  int32_t inject_abort_at_tick; /* -1 = never; else process-level crash at that
                                   tick */
  uint8_t trace;                /* 0 = no VCD */
  uint8_t stub_flags;           /* unit-stub test flags (0 in normal runs) */
  uint16_t cfg_reserved;        /* must be 0 */
  uint32_t tile_id;             /* physical link tile_id (lifecycle sessions:
                                   < CN_STUB_MAX_LIFECYCLE_TILES; every other
                                   session: must be 0 — the ABI never guesses
                                   or invents a tile identity) */
  uint32_t setup_count;         /* 0..CN_MAX_SETUPS; > 0 requires `setups` */
  uint32_t cfg_reserved2;       /* must be 0 */
  const struct CnProgramSetup* setups; /* copied at bp_begin, never retained */
};

/* Read-only status POD; readable at any time without mutating functional state.
 */
struct CnStatus {
  uint32_t abi_version;
  uint32_t fatal_code;
  uint32_t proto_err;
  uint32_t message_seq_gap_seen;
  uint32_t accepted_but_unreturned_credit;
  uint32_t
      setup_committed;  /* trusted setups the Tile has actually handshaken */
  uint32_t setup_total; /* trusted setups this session owes the Tile */
  uint32_t reserved;
  uint64_t tick_count;
  uint64_t posedge_count;
  uint64_t drive_count;
  uint64_t collect_count;
  uint64_t accepted_beats;
  uint64_t returned_beats;
  uint64_t staged_pending;
  uint64_t retire_records; /* retirement lane records committed so far */
};

/* (0) ABI/protocol identity: returns CN_ABI_VERSION and fills out_hash with 128
 * hex chars = sha256(cn_protocol_v1.yaml) ++ sha256(cn_layout.json),
 * NUL-terminated at byte 128. */
uint32_t bp_abi_info(uint8_t out_hash[129]);

/* (1) Session start: deep-copies cfg AND the counted setup array, allocates
 * the model and all fixed-capacity storage (zero steady-state allocation
 * afterwards). Returns NULL on invalid arguments / missing dependencies:
 * unknown flag bits, mixed fixtures, out-of-range tile identity, nonzero
 * reserved fields, an over-long or malformed setup table (over-wide identity
 * or epoch fields, unaligned text_base, slot_address != text_base, empty or
 * over-slot text, entry outside the text, duplicate full identity keys), or a
 * nonzero setup_count on a target without native setup pins. bp_begin does not
 * clock functional state. */
struct CnSim* bp_begin(const struct CnBeginCfg* cfg);

/* (2) Read-only layout query: fills `slabs[0..CN_SLOT_COUNT)` without mutating
 * functional state. */
int bp_layout(struct CnSim* sim, struct CnSlotLayout* slabs, uint32_t count);

/* (3) P0, alone: once per tick, BEFORE bp_tick; freezes drive inputs without
 * evaluating or changing model state. bp_tick without a prior bp_drive ->
 * CN_ERR_STATE. */
int bp_drive(struct CnSim* sim, const struct CnIoVec* vec);

/* (4) P1..P3: eval + sole pre-edge handshake decision + exactly one rising edge
 * + eval committing only the P1-accepted set (staged outputs are next-tick
 * candidates only). No drive, no P4. The trusted-setup offer advances its
 * cursor ONLY on the actual P1 setup_valid_i && setup_ready_o handshake, and
 * PROGRAM-channel input is withheld until the whole counted table has been
 * handshaken. If the P1-accepted set would not fit the fixed collect ring the
 * tick is REFUSED before any edge (CN_ERR_RANGE): collect first, then retry —
 * records are never dropped. */
int bp_tick(struct CnSim* sim);

/* (5) Between P3 and P4 (at most once per tick): copies committed P1-accepted
 * records into `out`; insufficient `buf_len` -> CN_ERR_RANGE without truncation
 * or loss. */
int bp_collect(struct CnSim* sim, const struct CnCollect* out);

/* (6) Non-blocking read-only status export. */
int bp_status(struct CnSim* sim, struct CnStatus* out);

/* (7) Teardown: frees everything the C side owns. */
void bp_destroy(struct CnSim* sim);

#ifdef __cplusplus
} /* extern "C" */
#endif

#endif /* CN_ABI_H_ */
