/* T004 design-review candidate, NOT an exported symbol of the T002 v1 library.
 * Host native C ABI. The only cross-boundary byte layout is the table specified
 * below; no pointer, padding or native struct bytes are hashed. All methods use
 * CN_ERR_*.
 */
#ifndef CN_CU_EXEC_N1_CANDIDATE_H_
#define CN_CU_EXEC_N1_CANDIDATE_H_
#include <stdint.h>

#include "cn_abi.h"
#ifdef __cplusplus
extern "C" {
#endif

struct CnCuExecCapsV1 {
  uint32_t version, tile_count, context_count, physical_instance_count;
  uint8_t target_sha256[32], contract_sha256[32], t002_candidate_sha256[32];
};
/* Only the separate N1 provider implements this symbol. Wrong version/length
 * writes nothing. */
int bp_cu_exec_caps_v1(uint32_t version, struct CnCuExecCapsV1* out,
                       uint32_t out_bytes);

struct CnCuExecCommitV1 {
  struct CnProgramSetup
      setup; /* every counted setup field, not just slot or program id */
  uint8_t target_sha256[32], table_sha256[32];
  uint32_t table_bytes, reserved_zero;
};
/* Dedicated construction: exec mode is set before the session handle escapes.
 * No other mode can arm it. Bind all commits against cfg->setups bijectively
 * and atomically. Reject duplicate identity, placement, overlap, non-N1 target
 * and missing rows. No caller pointer survives the call. No RTL launch here. On
 * failure writes neither *out nor any state. Does not accept a handle returned
 * by bare bp_begin. */
int bp_cu_exec_bind_v1(uint32_t version, const struct CnCuExecCapsV1* expected,
                       uint32_t expected_bytes, const struct CnBeginCfg* cfg,
                       uint32_t cfg_bytes,
                       const struct CnCuExecCommitV1* commits, uint32_t count,
                       uint32_t commit_stride, struct CnSim** out);

struct CnCuExecUploadV1 {
  struct CnProgramSetup setup;
  const uint8_t* table;
  uint32_t table_bytes, reserved_zero;
};
/* Once before first drive/tick, all bound setups exactly once. Recompute each
 * hash over supplied bytes; lengths must equal the trusted commitments;
 * validate all rows and deep-copy the TABLES before publish. Partial success
 * forbidden. Success authorizes only shadow-table installation, never entry on
 * its own. */
int bp_cu_exec_attach_v1(struct CnSim* sim, uint32_t version,
                         const struct CnCuExecUploadV1* rows, uint32_t count,
                         uint32_t row_stride);

/* Exec-qualified P0: old bp_drive, bp_vme_attach and all v1 CU mutation APIs
 * refuse an exec handle. Conversely this entry refuses old/staging handles.
 * bp_tick/collect/status/layout/destroy retain the v2 transport discipline; an
 * exec session cannot tick before its successful attach and first
 * exec-qualified drive. Rebinding an existing session is not part of the
 * interface. */
int bp_cu_exec_drive_v1(struct CnSim* sim, uint32_t version,
                        const struct CnIoVec* io, uint32_t io_bytes);

/* Table bytes: concatenated little-endian uint64 values (NO native
 * header/packing). HEADER[6]: frame_bytes, stack_low, stack_top, task_pairs,
 * binding_count, action_count. BINDING[3] in binding ordinal order: readable,
 * writable, byte_length. ACTION[14] in selector order: inbound, outbound,
 * phase, chain, dynamic_range, binding, l2_offset, frame_offset, byte_length,
 * instances, logical_slot, bank, event, depends_mask. Exactly one of the first
 * four words is 1. All flags must be 0 or 1; unused fields zero. Each event
 * ordinal in [0,action_count) has one producer. Set bit k in depends_mask
 * denotes dependency on event k; unused high bits zero, graph acyclic. 32
 * selectors max per frozen budget. Both ends are relative, never physical
 * addresses. Each full-width binding extent is in [1,2^32].
 * Bounds/permissions/permissions per direction, Task budget, quotas, epoch and
 * range legality from cn_cu_setup_policy/v1 apply. Execution only checks
 * BF16-aligned nonempty intervals. The Loader proves Frame subregions from the
 * compiled program before constructing these action maxima. Nonempty stack
 * occupies [stack_low,stack_top) proven by actual ELF; aligned Frame+top
 * required. No stack: both top and low zero. No guess from the Frame end or
 * scratch byte count.
 */
#ifdef __cplusplus
}
#endif
#endif
