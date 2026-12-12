// Pre-seal native consumer of the exact LE table in cu_exec_n1_candidate.h.
// No heap, unaligned loads, DUT pins or mutation of the input. Not an execution
// grant.
#ifndef CN_CU_EXEC_N1_TABLE_H_
#define CN_CU_EXEC_N1_TABLE_H_
#include <cstddef>
#include <cstdint>

namespace cu_exec_n1 {
constexpr size_t kHeader = 6, kBinding = 3, kAction = 14;
constexpr unsigned kSlots = 32;  // T002 action/event selector capacity
inline uint64_t word(const uint8_t* p, size_t i) {
  uint64_t v = 0;
  for (unsigned j = 0; j < 8; ++j) v |= uint64_t(p[8 * i + j]) << (8 * j);
  return v;
}
inline bool fits(uint64_t base, uint64_t n, uint64_t limit) {
  return n != 0 && base <= limit && n <= limit - base;
}
inline bool valid_table(const uint8_t* p, size_t size, uint64_t frame_limit) {
  if (!p || size < 8 * kHeader) return false;
  const auto frame = word(p, 0), low = word(p, 1), top = word(p, 2),
             pairs = word(p, 3), nb = word(p, 4), na = word(p, 5);
  if (!frame || frame > UINT32_MAX || frame > frame_limit || low > top ||
      top > frame || (top & 15) || (low == top && top != 0) || pairs > 1 ||
      nb == 0 || nb > kSlots || na == 0 || na > kSlots ||
      size != 8 * (kHeader + kBinding * nb + kAction * na))
    return false;
  const uint8_t* bindings = p + 8 * kHeader;
  for (unsigned i = 0; i < nb; ++i) {
    const uint8_t* b = bindings + 8 * kBinding * i;
    const auto r = word(b, 0), w = word(b, 1), n = word(b, 2);
    if (r > 1 || w > 1 || r + w != 1 || !n || n > (uint64_t(1) << 32))
      return false;  // T003 disjoint BF16 views
  }
  const uint8_t* a = bindings + 8 * kBinding * nb;
  uint64_t deps[kSlots] = {}, produced = 0, used = 0;
  for (unsigned i = 0; i < na; ++i, a += 8 * kAction) {
    const auto in = word(a, 0), out = word(a, 1), phase = word(a, 2),
               chain = word(a, 3), dyn = word(a, 4);
    const auto b = word(a, 5), ext = word(a, 6), loc = word(a, 7),
               n = word(a, 8), inst = word(a, 9);
    const auto slot = word(a, 10), bank = word(a, 11), event = word(a, 12),
               after = word(a, 13);
    if (in > 1 || out > 1 || phase > 1 || chain > 1 || dyn > 1 ||
        in + out + phase + chain != 1 || event >= na ||
        (produced & (uint64_t(1) << event)) || (after >> na) != 0)
      return false;
    produced |= uint64_t(1) << event;
    deps[event] = after;
    if (in || out) {
      if (b >= nb || inst || slot || bank || ext > UINT32_MAX ||
          loc > UINT32_MAX || n > UINT32_MAX || ((ext | loc | n) & 1) ||
          !fits(loc, n, frame))
        return false;
      const uint8_t* binding = bindings + 8 * kBinding * b;
      if (!word(binding, in ? 0 : 1) || !fits(ext, n, word(binding, 2)))
        return false;
      if (low < top && loc < top && low < loc + n)
        return false;  // authorized movers may not alias the stack
      used |= uint64_t(1) << b;
    } else {
      if (b || ext || loc || n || dyn) return false;
      if (phase && (inst != 1 || inst > pairs || slot || bank)) return false;
      if (chain && (inst || slot >= pairs || bank >= 2))
        return false;  // logical selector, not physical grant
    }
  }
  if (used != ((uint64_t(1) << nb) - 1)) return false;
  uint64_t done = 0;
  while (done != produced) {
    uint64_t before = done;
    for (unsigned i = 0; i < na; ++i)
      if (!(deps[i] & ~done)) done |= uint64_t(1) << i;
    if (before == done) return false;
  }
  return true;
}
}  // namespace cu_exec_n1
#endif
