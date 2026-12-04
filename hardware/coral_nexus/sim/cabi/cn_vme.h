/* cn_vme.h — independent CN VME execution extension over C ABI v2.
 *
 * This header is deliberately separate from `cn_abi.h`: the v2 session
 * structures, collect descriptors and retired-lane payloads are unchanged,
 * and a library that is not built with `CN_VME_NATIVE` keeps the exact v2
 * behaviour. The extension is negotiated, never assumed:
 *
 *   - `bp_vme_abi_info()` returns `CN_VME_ABI_VERSION` only when the loaded
 *     library was compiled with `CN_VME_NATIVE` (0 otherwise) and writes the
 *     same sealed 128-hex identity `sha256(cn_protocol_v1.yaml) ++
 *     sha256(cn_layout.json)` as `bp_abi_info()`.
 *   - `bp_vme_attach()` binds a bounded, identity-matched policy-word stream
 *     and text-relative asm-block range table to a trusted setup that the
 *     caller already handed to `bp_begin` under the same five-tuple
 *     `(program_id, version, package_hash, program_epoch, slot_address)`.
 *   - Policy words and ranges are presented by `bp_tick` on the DUT's own
 *     `policy_load_*` / `vme_range_*` handshakes at the single pre-edge
 *     sample point. Nothing here advances the clock; there is no sideband
 *     tick. A truncated stream simply never reaches the RTL commit word, so
 *     `vme_policy_store.sv` never activates it (activation is reported from
 *     the DUT's `slot_policy_active_o`, never inferred from the host count).
 *   - Per-task twin flag ledgers are latched from the DUT's own post-task
 *     snapshot and arrive as `CN_REC_VME_RESULT` collect records. The C side
 *     never derives a delta by subtracting two sticky accumulators.
 *
 * Text-relative asm ranges are half-open byte intervals `[begin, end)` inside
 * the verified program text; the RTL adds the installed slot's `text_base`
 * before comparing an instruction PC. Ranges must be 4-byte aligned (the
 * instruction boundary the range table enforces), strictly increasing and
 * non-overlapping. `first` starts (and resets) a pending table; only a table
 * whose final beat carries `last` commits, and the final beat is accepted only
 * when the accumulated beat count equals `range_load_count`.
 */

#ifndef CN_VME_H_
#define CN_VME_H_

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

struct CnSim; /* opaque session handle from cn_abi.h */

/* Extension revision. A library without `CN_VME_NATIVE` reports 0 from
 * `bp_vme_abi_info`; no v2 entry point changes meaning or layout. */
#define CN_VME_ABI_VERSION 1u
#define CN_VME_CAPABILITY 0x314d5643u /* "CVM1" */

/* Bounded host->Tile carriers. A stream that exceeds these bounds is refused
 * at attach; truncation inside the bound is presented verbatim and therefore
 * cannot activate a policy without the RTL commit word. */
#ifndef CN_VME_MAX_POLICY_WORDS
#define CN_VME_MAX_POLICY_WORDS 256u
#endif
#ifndef CN_VME_MAX_ASM_RANGES
#define CN_VME_MAX_ASM_RANGES 8u
#endif
#ifndef CN_VME_MAX_RESULT_LANES
#define CN_VME_MAX_RESULT_LANES 4u /* CONTEXT_COUNT upper bound (cs1_c2: 2) */
#endif

/* One text-relative, half-open asm-block interval. */
struct CnVmeRange {
  uint64_t begin;
  uint64_t end;
};

/* One identity-bound VME trusted setup. The identity/placement fields repeat
 * the v2 `CnProgramSetup` exactly; `bp_vme_attach` refuses any mismatch with
 * the already-counted v2 setup table. `policy_words` is the Loader-compiled
 * 64-bit setup-word stream (opcode in bits [63:56]); `asm_ranges` is the
 * sealed text-relative interval list. Both pointers are read only during the
 * attach call and deep-copied by the C side.
 */
struct CnVmeSetup {
  uint32_t abi_version; /* must equal CN_VME_ABI_VERSION */
  uint32_t reserved0;   /* must be 0 */
  uint64_t program_id;
  uint64_t version;
  uint8_t package_hash[32];
  uint64_t program_epoch;
  uint64_t slot_address; /* must equal the v2 trusted setup's slot_address */
  uint64_t text_base;    /* must equal the v2 trusted setup's text_base */
  uint64_t text_bytes;   /* must equal the v2 trusted setup's text_bytes */
  uint8_t text_sha256[32];
  uint64_t entry_pc; /* must equal the v2 trusted setup's entry_pc */
  const uint64_t* policy_words;
  uint32_t policy_word_count;
  uint32_t asm_range_count;
  const struct CnVmeRange* asm_ranges;
};

/* Read-only extension status. `policy_active` and `ranges_active` are the
 * DUT's own per-program-slot activation bits; `*_streams_complete` counts
 * streams whose full host list was handshaken, never trust. A truncated
 * policy stream leaves `policy_active` at 0 even after every supplied word
 * was handshaken. */
struct CnVmeStatus {
  uint32_t abi_version;
  uint32_t capability;
  uint32_t setup_total;    /* the v2 trusted setup table size */
  uint32_t setup_attached; /* entries accepted by bp_vme_attach */
  uint32_t policy_streams_complete;
  uint32_t range_streams_complete;
  uint32_t policy_active; /* DUT slot_policy_active_o bitmask */
  uint32_t ranges_active; /* DUT range-table active bitmask */
  uint32_t results_observed;
  uint32_t reserved;
  uint64_t policy_words_handshaken;
  uint64_t range_beats_handshaken;
  uint64_t tick_count;
};

/* Collect-record kind + metadata kind added by the extension. A v2-only
 * client never sees these; they are only emitted by a CN_VME_NATIVE session.
 * `byte_len == CN_VME_RESULT_BYTES`; the payload is 32 little-endian u32
 * words:
 *   [0]  ctx_slot
 *   [1]  ctx_generation
 *   [2]  flags_valid           (1 = both ledgers latched for this task)
 *   [3]  vme_flags             (bit4 NV, bit3 ?, bit2 OF, bit1 ?, bit0 ?) —
 *                               FLG-01: only 5'b10100 may ever be set
 *   [4]  rvv_flags             (full IEEE {NV,DZ,OF,UF,NX})
 *   [5]  task_key_valid
 *   [6..7]   program_id        u64
 *   [8..9]   program_epoch     u64
 *   [10..11] slot_address      u64
 *   [12..13] version           u64
 *   [14..15] task.launch_generation
 *   [16..17] task.root_launch_generation
 *   [18..19] task.dispatch_ordinal
 *   [20..21] task.task_id
 *   [22..23] task.context_handle
 *   [24..25] accepting edge ordinal (DUT posedge_count)
 *   [26]     vme_valid (1 = the VME ledger is meaningful for this Task)
 *   [27..31] zero
 */
#define CN_REC_VME_RESULT 4u
#define CN_META_VME_RESULT_EDGE 3u
#define CN_VME_RESULT_WORDS 32u
#define CN_VME_RESULT_BYTES (CN_VME_RESULT_WORDS * 4u)

/* Extension-only CnStatus.proto_err values. */
#define CN_EP_VME_RESULT_RANGE 5u
/* A second successful Task snapshot arrived while the previous one was still
 * held (task_flags_collision_o). The held snapshot is the FIRST task; the
 * second was not observed. The tick fails closed: a run with an unobserved
 * task snapshot can never be graded as success. */
#define CN_EP_VME_SNAPSHOT_COLLISION 6u

/* (E0) Extension negotiation. Returns CN_VME_ABI_VERSION when the library was
 * built with CN_VME_NATIVE, otherwise 0. `out_hash` (may be NULL) always
 * receives the sealed 128-hex v2 identity, NUL-terminated at byte 128. */
uint32_t bp_vme_abi_info(uint8_t out_hash[129]);

/* (E1) Bind the extension carriers. Call after `bp_begin` and before the first
 * `bp_tick`; `bp_begin` itself is unchanged. Every entry must match one
 * already-counted v2 trusted setup on the full five-tuple plus
 * text_base/text_bytes/text_sha256/entry_pc. Returns:
 *   CN_OK              accepted and deep-copied
 *   CN_ERR_ABI         library not built with CN_VME_NATIVE (capability 0),
 *                      or a library/session identity mismatch
 *   CN_ERR_ARGS        malformed entry: unknown reserved, wrong abi_version,
 *                      non-64-bit/empty/oversized policy stream, empty or
 *                      oversized range table, decreasing/overlapping/out-of-
 *                      text ranges, duplicate identity
 *   CN_ERR_STATE       a tick already advanced (attach after first bp_tick) */
int bp_vme_attach(struct CnSim* sim, const struct CnVmeSetup* setups,
                  uint32_t count);

/* (E2) Read-only extension status; never mutates functional state. */
int bp_vme_status(struct CnSim* sim, struct CnVmeStatus* out);

#ifdef __cplusplus
} /* extern "C" */
#endif

#endif /* CN_VME_H_ */
