/* Direct 12x11x5 BF16 c048_tm12 tail matmul on multi-instance targets (CU_SELECT). */
#include "cu_fuse.inc"
#include "cu_multi.inc"
#include "cu_short_tail.inc"

CU_SHORT_TAIL cu_short_tail_multi, 1
