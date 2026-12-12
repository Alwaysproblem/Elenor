/* Internal to the N1 exec P0 path. Pass only a session's already attached
 * counted setups. This answers BIND identity, not whether a ticket may FINAL or
 * its slot is live. */
#ifndef CN_CU_EXEC_BIND_CHECK_H_
#define CN_CU_EXEC_BIND_CHECK_H_
#include "cn_abi.h"
#ifdef __cplusplus
extern "C" {
#endif
int cn_exec_match_bind(const uint8_t* frame, size_t size,
                       const struct CnProgramSetup* counted, unsigned count);
#ifdef __cplusplus
}
#endif
#endif
