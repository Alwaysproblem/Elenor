#include "cu_exec_bind_check.h"

#include <string.h>

#include "cn_messages.h"

static uint64_t u64le(const uint8_t* bytes) {
  uint64_t value = 0;
  for (unsigned i = 0; i < 8; ++i) value |= (uint64_t)bytes[i] << (8 * i);
  return value;
}

int cn_exec_match_bind(const uint8_t* frame, size_t size,
                       const struct CnProgramSetup* counted, unsigned count) {
  const size_t header = CN_HEADER_WORDS * CN_WORD_BYTES;
  if (!counted || !count || count > 2 || !frame) return CN_ERR_ARGS;
  if (size != header + sizeof(cn_task_bind_t)) return CN_ERR_RANGE;
  if (u64le(frame) != CN_MSG_TASK_BIND ||
      u64le(frame + 8) != sizeof(cn_task_bind_t) / CN_WORD_BYTES ||
      u64le(frame + 24))
    return CN_ERR_ABI;
  const uint8_t* body = frame + header;
  const uint64_t pid = u64le(body + offsetof(cn_task_bind_t, program_id));
  const uint64_t ver = u64le(body + offsetof(cn_task_bind_t, version));
  const uint64_t epoch = u64le(body + offsetof(cn_task_bind_t, program_epoch));
  const uint8_t* hash = body + offsetof(cn_task_bind_t, package_hash);
  unsigned hits = 0;
  for (unsigned i = 0; i < count; ++i) {
    const struct CnProgramSetup* s = &counted[i];
    hits += s->program_id == pid && s->version == ver &&
            s->program_epoch == epoch &&
            !memcmp(s->package_hash, hash, sizeof(s->package_hash));
  }
  return hits == 1 ? CN_OK : CN_ERR_ABI;
}
