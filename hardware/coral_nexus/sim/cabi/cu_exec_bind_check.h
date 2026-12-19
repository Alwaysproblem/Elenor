/* Internal to the N1 exec P0 path. Pass only a session's already attached
 * counted setups. This answers BIND identity, not whether a ticket may FINAL or
 * its slot is live. */
#ifndef CN_CU_EXEC_BIND_CHECK_H_
#define CN_CU_EXEC_BIND_CHECK_H_
#include "cn_abi.h"
#ifdef CN_CU_R5_STAGE
#include "cn_cu.h"
#endif
#ifdef __cplusplus
extern "C" {
#endif
int cn_exec_match_bind(const uint8_t* frame, size_t size,
                       const struct CnProgramSetup* counted, unsigned count);

#ifdef CN_CU_R5_STAGE
// Host-only records. No C padding, pointer or policy is part of PROGRAM text.
struct CnR5Pin {
  struct CnProgramSetup setup;
  uint8_t table_sha256[32], progress_sha256[32];
  uint32_t table_bytes, table_version;
};
struct CnR5Upload {
  struct CnCuEnvelope envelope;
  const uint8_t* table;
  uint8_t progress_sha256[32];
  uint32_t table_bytes, table_version;
};
int cn_exec_check_r5_table(const uint8_t* table, size_t bytes,
                           uint64_t text_bytes, unsigned instances);
int cn_exec_check_r5_exec_table(const uint8_t* table, size_t bytes,
                                uint64_t text_bytes, unsigned instances);
// The query returns the target, contract and predecessor digests, in order.
int bp_cu_r5_caps(uint32_t version, unsigned instances, uint8_t* out,
                  uint32_t bytes);
int bp_cu_r5_bind(struct CnSim* sim, uint32_t version, unsigned instances,
                  const struct CnCuTrustedCommit* commits, uint32_t commit_size,
                  const struct CnR5Pin* pins, uint32_t pin_size,
                  uint32_t count);
int bp_cu_r5_attach(struct CnSim* sim, uint32_t version,
                    const struct CnR5Upload* rows, uint32_t size,
                    uint32_t count);
int bp_cu_r5_read(struct CnSim* sim, uint32_t version, uint32_t slot,
                  uint8_t* out, uint32_t bytes);
#endif
#if defined(CN_CU_R5_EXEC) || defined(CN_CU_V4_EXEC)
struct CnCuExecCapsV1;
struct CnCuTrustedCommit;
struct CnR5Pin;
struct CnR5Upload;
int bp_cu_exec_bind_v3(uint32_t version, const struct CnCuExecCapsV1* expected,
                       uint32_t expected_bytes, const struct CnBeginCfg* cfg,
                       uint32_t cfg_bytes,
                       const struct CnCuTrustedCommit* commits,
                       uint32_t commit_size, const struct CnR5Pin* pins,
                       uint32_t pin_size, uint32_t count, struct CnSim** out);
int bp_cu_exec_attach_v3(struct CnSim* sim, uint32_t version,
                         const struct CnR5Upload* rows, uint32_t size,
                         uint32_t count);
#endif
#ifdef __cplusplus
}
#endif
#endif
