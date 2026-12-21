/* Host-only V4 (cn_cu_exec/v4) binary table checker and atomic dual-slot shadow
 * store. Separate from frozen cn_cu.h and R5 cu_exec_bind_check.{h,c}; no C
 * padding, pointer, or policy JSON is part of PROGRAM text. */
#ifndef CN_CU_EXEC_V4_CHECK_H_
#define CN_CU_EXEC_V4_CHECK_H_

#include <stddef.h>
#include <stdint.h>

#include "cn_abi.h"
#include "cn_cu.h"

#ifdef __cplusplus
extern "C" {
#endif

#define CN_V4_ABI_VERSION 4u
#define CN_V4_SLOTS 2u
#define CN_V4_TABLE_MIN_WORDS 36u
#define CN_V4_TABLE_MAX_WORDS 1501u
#define CN_V4_TABLE_MIN_BYTES (CN_V4_TABLE_MIN_WORDS * 8u)
#define CN_V4_TABLE_MAX_BYTES (CN_V4_TABLE_MAX_WORDS * 8u)
#define CN_V4_POLICY_MAX_BYTES 7888u
#define CN_V4_SLOT_TEXT_MAX 4096u
#define CN_V4_FRAME_MAX 31744u

/* Exact 1-to-1 mirror of cu_exec_v4.json host_staging_and_atomic_refusal
 * refusal_classes (1..20), plus CN_V4_REJ_NONE (0). */
enum CnV4RejectClass {
  CN_V4_REJ_NONE = 0u,
  CN_V4_REJ_WRONG_ABI_VERSION_OR_STRUCT_SIZE = 1u,
  CN_V4_REJ_LIBRARY_CAPS_OR_RECEIPT_MISMATCH = 2u,
  CN_V4_REJ_WRONG_TARGET_CONTRACT_OR_PREDECESSOR_DIGEST = 3u,
  CN_V4_REJ_UNCOUNTED_OR_DUPLICATE_SLOT_IDENTITY = 4u,
  CN_V4_REJ_PLACEMENT_OR_TEXT_SHA256_MISMATCH = 5u,
  CN_V4_REJ_PARTIAL_OUT_OF_ORDER_OR_SINGLE_SLOT_CORRUPT_UPLOAD = 6u,
  CN_V4_REJ_POLICY_BODY_EXCEEDS_7888_BYTES = 7u,
  CN_V4_REJ_TABLE_EXCEEDS_12008_BYTES_OR_1501_WORDS_OR_COUNT_CAP = 8u,
  CN_V4_REJ_TEXT_EXCEEDS_4096_SLOT_BYTES = 9u,
  CN_V4_REJ_TRUNCATED_OR_TRAILING_TABLE_BYTES = 10u,
  CN_V4_REJ_MIXED_V1_V2_V3_V4_POLICY_OR_TABLE = 11u,
  CN_V4_REJ_NONZERO_PRELOAD_FIELDS_ON_VRF_CHAIN = 12u,
  CN_V4_REJ_MATRIX_ROWS_OR_LAST_USE_WHEN_TASK_PAIRS_ZERO = 13u,
  CN_V4_REJ_INVALID_FIRST_GROUP_OR_SOURCE_LOCK_REFERENCE = 14u,
  CN_V4_REJ_INVALID_LAST_USE_PHASE_OR_INCOMPLETE_WAIT_MASK = 15u,
  CN_V4_REJ_INVALID_MODE_FAMILY_STEP_OR_DISABLED_MODE = 16u,
  CN_V4_REJ_VIEW_OUTSIDE_FRAME_OR_OVERLAPS_STACK = 17u,
  CN_V4_REJ_MISALIGNED_OR_OUT_OF_TEXT_PC_RANGE = 18u,
  CN_V4_REJ_OVERLAPPING_N1_PARENT_PC_WINDOWS = 19u,
  CN_V4_REJ_UNKNOWN_DUPLICATE_OR_CYCLIC_EVENT = 20u,
  /* Exec-only refusal class (V4-07): valid staging table uses a capability
   * not yet wired in the live V4 execution provider. Never emitted by
   * cn_exec_check_v4_table. */
  CN_V4_REJ_UNWIRED_CAPABILITY = 21u,
};

/* Dedicated V4 pin and upload records (never reuse CnR5Pin / CnR5Upload).
 * Explicit reserved0/reserved1 keep LP64 sizes exact with zero tail padding. */
struct CnV4Pin {
  struct CnProgramSetup setup;
  uint8_t table_sha256[32];
  uint8_t progress_sha256[32];
  uint32_t table_bytes;
  uint32_t table_version;
  uint32_t reserved0;
  uint32_t reserved1;
};

struct CnV4Upload {
  struct CnCuEnvelope envelope;
  const uint8_t* table;
  uint8_t progress_sha256[32];
  uint32_t table_bytes;
  uint32_t table_version;
  uint32_t reserved0;
  uint32_t reserved1;
};

/* V4-15 functional MATRIX_LAST_USE receipt (17 logical u64 words + edge_ordinal = 18 u64 = 144B). */
struct CnV4LastUseReceiptV1 {
  uint64_t schema_version;
  uint64_t launch_generation;
  uint64_t root_launch_generation;
  uint64_t dispatch_ordinal;
  uint64_t task_id;
  uint64_t context_handle;
  uint64_t tile_id;
  uint64_t ctx_slot;
  uint64_t ctx_generation;
  uint64_t program_epoch;
  uint64_t frame_generation;
  uint64_t phase_generation;
  uint64_t ticket_key;
  uint64_t release_seq;
  uint64_t granted_pairs;
  uint64_t released_pairs;
  uint64_t released_terminal_credits;
  uint64_t edge_ordinal;
};

/* V4-16 read-only late-echo drop/reject counters and invalidated-slot epoch mask (64B). */
struct CnV4EchoCountersV1 {
  uint64_t stale_cancels;
  uint64_t stale_retires;
  uint64_t stale_mem_rsps;
  uint64_t reset_req_rejects;
  uint64_t wire_ev_refused;
  uint64_t cancel_faults;
  uint64_t inv_epoch_mask;
  uint64_t reserved0;
};

/* V4-16 read-only physical Frame bank-range placement snapshot for one Context (64B). */
struct CnV4FramePlaceV1 {
  uint32_t valid;
  uint32_t ctx_slot;
  uint64_t ctx_generation;
  uint64_t arena_generation;
  uint32_t bank_base[4];
  uint32_t bank_bytes[4];
  uint64_t reserved0;
};

#if defined(__cplusplus)
static_assert(sizeof(struct CnV4Pin) == 200u, "CnV4Pin LP64 size");
static_assert(sizeof(struct CnV4Upload) == 80u, "CnV4Upload LP64 size");
static_assert(sizeof(struct CnV4LastUseReceiptV1) == 144u,
              "CnV4LastUseReceiptV1 LP64 size");
static_assert(sizeof(struct CnV4EchoCountersV1) == 64u,
              "CnV4EchoCountersV1 LP64 size");
static_assert(sizeof(struct CnV4FramePlaceV1) == 64u,
              "CnV4FramePlaceV1 LP64 size");
#else
_Static_assert(sizeof(struct CnV4Pin) == 200u, "CnV4Pin LP64 size");
_Static_assert(sizeof(struct CnV4Upload) == 80u, "CnV4Upload LP64 size");
_Static_assert(sizeof(struct CnV4LastUseReceiptV1) == 144u,
               "CnV4LastUseReceiptV1 LP64 size");
_Static_assert(sizeof(struct CnV4EchoCountersV1) == 64u,
               "CnV4EchoCountersV1 LP64 size");
_Static_assert(sizeof(struct CnV4FramePlaceV1) == 64u,
               "CnV4FramePlaceV1 LP64 size");
#endif

/* Pure-C11 binary table checker for cn_cu_exec/v4. Sets *out_reason when non-NULL. */
int cn_exec_check_v4_table(const uint8_t* table, size_t bytes,
                           uint64_t text_bytes, unsigned instances,
                           uint32_t* out_reason);

/* Exec-only V4 table checker: runs cn_exec_check_v4_table first, then refuses
 * capabilities not yet wired in V4-07 live execution with
 * CN_V4_REJ_UNWIRED_CAPABILITY (21) and CN_ERR_ABI. */
int cn_exec_check_v4_exec_table(const uint8_t* table, size_t bytes,
                                uint64_t text_bytes, unsigned instances,
                                uint32_t* out_reason);

/* Translate cn_cu.h CN_CU_REJ_* diagnostics to CnV4RejectClass. */
uint32_t cn_cu_rej_to_v4_reject(uint32_t cu_rej);

/* Standalone multi-epoch atomic dual-slot shadow store (validates Slot A then
 * Slot B completely into staging buffers before mutating live state). */
struct CnV4ShadowStore {
  uint32_t bound;
  uint32_t attached;
  uint32_t instances;
  uint32_t last_reject;
  uint64_t bound_epoch;
  uint64_t live_epoch;
  uint64_t retirements;
  uint8_t bound_target_sha256[32];
  uint8_t live_target_sha256[32];
  struct CnV4Pin bound_pins[CN_V4_SLOTS];
  struct CnV4Pin live_pins[CN_V4_SLOTS];
  uint8_t live_tables[CN_V4_SLOTS][CN_V4_TABLE_MAX_BYTES];
};

void cn_v4_store_init(struct CnV4ShadowStore* store);
int cn_v4_store_bind(struct CnV4ShadowStore* store, uint32_t version,
                     unsigned instances, const uint8_t target_sha256[32],
                     const struct CnV4Pin* pins, uint32_t pin_size,
                     uint32_t count);
int cn_v4_store_attach(struct CnV4ShadowStore* store, uint32_t version,
                       const struct CnV4Upload* rows, uint32_t row_size,
                       uint32_t count);
int cn_v4_store_read(const struct CnV4ShadowStore* store, uint32_t version,
                     uint32_t slot, uint8_t* out, uint32_t bytes);
uint32_t cn_v4_store_last_reject(const struct CnV4ShadowStore* store);
uint32_t cn_v4_store_attached(const struct CnV4ShadowStore* store);
uint64_t cn_v4_store_live_epoch(const struct CnV4ShadowStore* store);
uint64_t cn_v4_store_retirements(const struct CnV4ShadowStore* store);

#ifdef CN_CU_V4_STAGE
/* Live launch-disabled C2 transport staging API (never grants execution).
 * bp_cu_v4_caps writes 96 bytes: target_caps[32] || contract[32] || predecessor[32]. */
int bp_cu_v4_caps(uint32_t version, unsigned instances, uint8_t* out,
                  uint32_t bytes);
int bp_cu_v4_bind(struct CnSim* sim, uint32_t version, unsigned instances,
                  const struct CnCuTrustedCommit* commits, uint32_t commit_size,
                  const struct CnV4Pin* pins, uint32_t pin_size,
                  uint32_t count);
int bp_cu_v4_attach(struct CnSim* sim, uint32_t version,
                    const struct CnV4Upload* rows, uint32_t size,
                    uint32_t count);
int bp_cu_v4_read(struct CnSim* sim, uint32_t version, uint32_t slot,
                  uint8_t* out, uint32_t bytes);
int bp_cu_v4_last_reject(struct CnSim* sim, uint32_t version,
                         uint32_t* out_reason);
#endif
#ifdef CN_CU_V4_EXEC
struct CnCuExecCapsV1;
int bp_cu_exec_bind_v4(uint32_t version, const struct CnCuExecCapsV1* expected,
                       uint32_t expected_bytes, const struct CnBeginCfg* cfg,
                       uint32_t cfg_bytes,
                       const struct CnCuTrustedCommit* commits,
                       uint32_t commit_size, const struct CnV4Pin* pins,
                       uint32_t pin_size, uint32_t count, struct CnSim** out);
int bp_cu_exec_attach_v4(struct CnSim* sim, uint32_t version,
                         const struct CnV4Upload* rows, uint32_t size,
                         uint32_t count);
int bp_cu_v4_last_use_pop_v1(struct CnSim* sim, uint32_t version,
                             struct CnV4LastUseReceiptV1* out,
                             uint32_t out_bytes, uint32_t* out_valid);
int bp_cu_v4_echo_counters_v1(struct CnSim* sim, uint32_t version,
                              struct CnV4EchoCountersV1* out,
                              uint32_t out_bytes);
int bp_cu_v4_frame_place_v1(struct CnSim* sim, uint32_t version,
                            uint32_t ctx_slot, struct CnV4FramePlaceV1* out,
                            uint32_t out_bytes);
#endif

#ifdef __cplusplus
}
#endif

#endif /* CN_CU_EXEC_V4_CHECK_H_ */
