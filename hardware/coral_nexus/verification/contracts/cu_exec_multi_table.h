// Internal v2 Loader projection. All offsets are relative; no physical routing
// or runtime state is authorized by successful structural validation.
#pragma once
#include <cstring>

#include "cn_cu_exec_multi_table.h"
#include "cu_exec_n1_table.h"

namespace cu_exec_multi {
using cu_exec_n1::fits;
using cu_exec_n1::word;
constexpr size_t kMaxTableBytes =
    8 * (kHeader + kSlots * (kBindings + kActions + kOperations));
static_assert(kHeader == 7 && kBindings == cu_exec_n1::kBinding &&
              kActions == cu_exec_n1::kAction && kOperations == 9);
static_assert(kSlots == 32 && kMaxTableBytes / 8 < (1u << 10));

inline bool valid_operations(const uint8_t* rows, unsigned count,
                             unsigned chains, uint64_t text_bytes) {
  unsigned steps[kSlots] = {};
  for (unsigned i = 0; i < count; ++i) {
    const auto* row = rows + i * 8 * kOperations;
    const auto chain = word(row, 0), seed = word(row, 1), mac = word(row, 2),
               drain = word(row, 3), begin = word(row, 4), end = word(row, 5),
               mtype = word(row, 6), vtype = word(row, 7), group = word(row, 8);
    if (chain >= chains || seed > 1 || mac > 1 || drain > 1 ||
        seed + mac + drain != 1 || begin < 4 || begin >= end ||
        end > text_bytes || ((begin | end) & 3) || group >= kGroups ||
        (!mac && group))
      return false;
    bool permitted = false;
    for (const Mode& mode : kModes) {
      if (mode.mtype == mtype && mode.vtype == vtype && mode.mac == mac) {
        permitted = true;
        break;
      }
    }
    if (!permitted) return false;
    // Overlapping windows are legal: selectors name rows, not PC ranges.
    for (unsigned j = 0; j < i; ++j)
      if (!std::memcmp(rows + j * 8 * kOperations, row, 8 * kOperations))
        return false;
    steps[chain] |= seed | (mac << 1) | (drain << 2);
  }
  for (unsigned i = 0; i < chains; ++i)
    if (steps[i] != 7) return false;
  return true;
}

inline bool valid_table(const uint8_t* p, size_t size, uint64_t text_bytes) {
  if (!p || size < 8 * kHeader || text_bytes > kSlotBytes || (text_bytes & 3))
    return false;
  const auto frame = word(p, 0), low = word(p, 1), top = word(p, 2),
             pairs = word(p, 3), nb = word(p, 4), na = word(p, 5),
             no = word(p, 6);
  if (!frame || frame > kFrameLimit || low > top || top > frame || (top & 15) ||
      (low == top && top) || !pairs || pairs > kPairs || !nb || nb > kSlots ||
      !na || na > kSlots || !no || no > kSlots ||
      size != 8 * (kHeader + nb * kBindings + na * kActions + no * kOperations))
    return false;
  const auto* bindings = p + 8 * kHeader;
  for (unsigned i = 0; i < nb; ++i) {
    const auto* row = bindings + 8 * kBindings * i;
    const auto r = word(row, 0), w = word(row, 1), n = word(row, 2);
    if (r > 1 || w > 1 || r + w != 1 || !n || n > (uint64_t(1) << 32))
      return false;
  }
  const auto* row = bindings + 8 * kBindings * nb;
  unsigned chains = 0;
  bool have_phase = false;
  uint64_t deps[kSlots] = {}, produced = 0, used = 0;
  for (unsigned i = 0; i < na; ++i, row += 8 * kActions) {
    const auto in = word(row, 0), out = word(row, 1), phase = word(row, 2),
               chain = word(row, 3), dyn = word(row, 4), b = word(row, 5),
               ext = word(row, 6), loc = word(row, 7), n = word(row, 8),
               inst = word(row, 9), slot = word(row, 10), bank = word(row, 11),
               event = word(row, 12), after = word(row, 13);
    if (in > 1 || out > 1 || phase > 1 || chain > 1 || dyn > 1 ||
        in + out + phase + chain != 1 || event >= na || (after >> na) ||
        (produced & (uint64_t(1) << event)))
      return false;
    produced |= uint64_t(1) << event;
    deps[event] = after;
    if (in || out) {
      if (b >= nb || inst || slot || bank || ext > UINT32_MAX ||
          loc > UINT32_MAX || n > UINT32_MAX || ((ext | loc | n) & 1) ||
          !fits(loc, n, frame) || (low < top && loc < top && low < loc + n))
        return false;
      const auto* binding = bindings + 8 * kBindings * b;
      if (!word(binding, in ? 0 : 1) || !fits(ext, n, word(binding, 2)))
        return false;
      used |= uint64_t(1) << b;
    } else {
      if (b || ext || loc || n || dyn) return false;
      if (phase) {
        if (!inst || inst > pairs || slot || bank) return false;
        have_phase = true;
      } else {
        if (inst || slot >= pairs || bank >= kBanks) return false;
        ++chains;
      }
    }
  }
  if (!have_phase || used != (uint64_t(1) << nb) - 1) return false;
  uint64_t done = 0;
  while (done != produced) {
    const uint64_t before = done;
    for (unsigned i = 0; i < na; ++i)
      if (!(deps[i] & ~done)) done |= uint64_t(1) << i;
    if (before == done) return false;
  }
  return valid_operations(row, no, chains, text_bytes);
}
}  // namespace cu_exec_multi
