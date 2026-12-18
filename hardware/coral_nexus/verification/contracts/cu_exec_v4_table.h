// Independent C++17 decoder and atomic dual-slot shadow validator for cn_cu_exec/v4.
// Mirrors hardware/coral_nexus/protocol/cu_exec_v4.json without any Python dependency.
#pragma once

#include <array>
#include <cstddef>
#include <cstdint>
#include <cstring>
#include <vector>

namespace cu_exec_v4 {

constexpr size_t kHeaderWords = 13;
constexpr size_t kBindingWords = 3;
constexpr size_t kActionWords = 14;
constexpr size_t kOperationWords = 8;
constexpr size_t kViewWords = 6;
constexpr size_t kChainWords = 24;
constexpr size_t kSourceLockWords = 8;

constexpr size_t kMaxBindings = 32;
constexpr size_t kMaxActions = 32;
constexpr size_t kMaxOperations = 32;
constexpr size_t kMaxViews = 32;
constexpr size_t kMaxChains = 10;
constexpr size_t kMaxSourceLocks = 32;

constexpr size_t kMinTableWords = 36;
constexpr size_t kMaxTableWords = 1501;
constexpr size_t kMaxTableBytes = kMaxTableWords * 8;
constexpr uint64_t kFrameLimit = 31744;
constexpr uint64_t kSlotBytes = 4096;
constexpr uint64_t kU32Max = 0xffffffffULL;

static_assert(kMaxTableWords ==
              kHeaderWords + kMaxBindings * kBindingWords +
                  kMaxActions * kActionWords + kMaxOperations * kOperationWords +
                  kMaxViews * kViewWords + kMaxChains * kChainWords +
                  kMaxSourceLocks * kSourceLockWords);
static_assert(kMaxTableWords < (1u << 11));
static_assert(kMaxTableBytes == 12008);

inline uint64_t read_u64_le(const uint8_t* p, size_t word_index) {
  uint64_t v = 0;
  std::memcpy(&v, p + word_index * 8, 8);
  return v;
}

inline bool fits(uint64_t off, uint64_t len, uint64_t limit) {
  return len > 0 && off <= limit && len <= limit - off;
}

inline bool span_within(uint64_t sub_off, uint64_t sub_len, uint64_t sup_off,
                        uint64_t sup_len) {
  return sub_len > 0 && sub_off >= sup_off &&
         (sub_off - sup_off) <= sup_len &&
         sub_len <= sup_len - (sub_off - sup_off);
}

inline bool overlaps_stack(uint64_t off, uint64_t len, uint64_t stack_low,
                           uint64_t stack_top) {
  return stack_low < stack_top && off < stack_top && stack_low < off + len;
}

inline bool valid_mode(uint64_t is_tm12, uint64_t is_seed, uint64_t is_mac,
                       uint64_t is_drain, uint64_t mtype, uint64_t vtype) {
  if (is_tm12 == 0) {
    if (is_seed || is_drain) return mtype == 16417 && vtype == 210;
    if (is_mac) {
      return (mtype == 16418 || mtype == 16450) && vtype == 457;
    }
    return false;
  }
  if (is_tm12 == 1) {
    if (is_seed || is_drain) return mtype == 12321 && vtype == 210;
    if (is_mac) return mtype == 12322 && vtype == 457;
    return false;
  }
  return false;
}

struct DecodedHeader {
  uint64_t frame_bytes = 0;
  uint64_t stack_low = 0;
  uint64_t stack_top = 0;
  uint64_t task_pairs = 0;
  uint64_t binding_count = 0;
  uint64_t action_count = 0;
  uint64_t operation_count = 0;
  uint64_t view_count = 0;
  uint64_t chain_count = 0;
  uint64_t last_use_enable = 0;
  uint64_t last_use_phase = 0;
  uint64_t last_use_wait_mask = 0;
  uint64_t source_lock_count = 0;
  size_t total_words = 0;
};

inline bool valid_table(const uint8_t* p, size_t size, unsigned instances,
                        uint64_t text_bytes, DecodedHeader* out = nullptr) {
  if (!p || instances < 1 || instances > 4 || size < kHeaderWords * 8 ||
      (size & 7) || size > kMaxTableBytes || text_bytes < 4 ||
      text_bytes > kSlotBytes || (text_bytes & 3)) {
    return false;
  }
  const unsigned task_limit = (instances <= 2) ? 1u : 2u;
  DecodedHeader h;
  h.frame_bytes = read_u64_le(p, 0);
  h.stack_low = read_u64_le(p, 1);
  h.stack_top = read_u64_le(p, 2);
  h.task_pairs = read_u64_le(p, 3);
  h.binding_count = read_u64_le(p, 4);
  h.action_count = read_u64_le(p, 5);
  h.operation_count = read_u64_le(p, 6);
  h.view_count = read_u64_le(p, 7);
  h.chain_count = read_u64_le(p, 8);
  h.last_use_enable = read_u64_le(p, 9);
  h.last_use_phase = read_u64_le(p, 10);
  h.last_use_wait_mask = read_u64_le(p, 11);
  h.source_lock_count = read_u64_le(p, 12);

  if (h.frame_bytes == 0 || h.frame_bytes > kFrameLimit ||
      h.stack_low > h.stack_top || h.stack_top > h.frame_bytes ||
      (h.stack_top & 15) || (h.stack_low == h.stack_top && h.stack_top != 0) ||
      h.task_pairs > task_limit || h.binding_count == 0 ||
      h.binding_count > h.action_count || h.action_count > kMaxActions ||
      h.view_count == 0 || h.view_count > kMaxViews ||
      h.chain_count > kMaxChains || h.operation_count > kMaxOperations ||
      h.source_lock_count > kMaxSourceLocks || h.last_use_enable > 1) {
    return false;
  }
  if (h.task_pairs == 0) {
    if (h.operation_count || h.chain_count || h.last_use_enable ||
        h.last_use_phase || h.last_use_wait_mask || h.source_lock_count) {
      return false;
    }
  } else {
    if (h.chain_count == 0 || h.operation_count < 3 * h.chain_count) {
      return false;
    }
  }
  if (h.last_use_enable == 0 && (h.last_use_phase || h.last_use_wait_mask)) {
    return false;
  }

  h.total_words = kHeaderWords + h.binding_count * kBindingWords +
                  h.action_count * kActionWords +
                  h.operation_count * kOperationWords +
                  h.view_count * kViewWords + h.chain_count * kChainWords +
                  h.source_lock_count * kSourceLockWords;
  if (h.total_words < kMinTableWords || h.total_words > kMaxTableWords ||
      size != h.total_words * 8) {
    return false;
  }

  const uint8_t* bindings = p + kHeaderWords * 8;
  const uint8_t* actions = bindings + h.binding_count * kBindingWords * 8;
  const uint8_t* ops = actions + h.action_count * kActionWords * 8;
  const uint8_t* views = ops + h.operation_count * kOperationWords * 8;
  const uint8_t* chains = views + h.view_count * kViewWords * 8;
  const uint8_t* locks = chains + h.chain_count * kChainWords * 8;

  for (size_t i = 0; i < h.binding_count; ++i) {
    const uint8_t* row = bindings + i * kBindingWords * 8;
    const uint64_t r = read_u64_le(row, 0);
    const uint64_t w = read_u64_le(row, 1);
    const uint64_t blen = read_u64_le(row, 2);
    if (r > 1 || w > 1 || (r + w) == 0 || blen == 0 ||
        blen > (uint64_t(1) << 32)) {
      return false;
    }
  }

  for (size_t i = 0; i < h.view_count; ++i) {
    const uint8_t* row = views + i * kViewWords * 8;
    const uint64_t off = read_u64_le(row, 0);
    const uint64_t blen = read_u64_le(row, 1);
    const uint64_t pcb = read_u64_le(row, 2);
    const uint64_t pce = read_u64_le(row, 3);
    const uint64_t r = read_u64_le(row, 4);
    const uint64_t w = read_u64_le(row, 5);
    if (!fits(off, blen, h.frame_bytes) ||
        (h.stack_low < h.stack_top && off < h.stack_top &&
         h.stack_low < off + blen) ||
        pcb >= pce || pce > text_bytes || ((pcb | pce) & 3) || r > 1 || w > 1 ||
        (r + w) == 0) {
      return false;
    }
  }

  uint64_t produced = 0;
  uint64_t used_b = 0;
  uint64_t deps[kMaxActions] = {};
  std::array<uint64_t, kMaxActions> phase_instances = {};
  std::array<uint64_t, kMaxActions> phase_events = {};
  uint64_t phase_count = 0;
  std::array<uint64_t, kMaxChains> chain_slots = {};
  std::array<uint64_t, kMaxChains> chain_events = {};
  size_t seen_chains = 0;
  for (size_t i = 0; i < h.action_count; ++i) {
    const uint8_t* row = actions + i * kActionWords * 8;
    const uint64_t inb = read_u64_le(row, 0);
    const uint64_t outb = read_u64_le(row, 1);
    const uint64_t ph = read_u64_le(row, 2);
    const uint64_t ch = read_u64_le(row, 3);
    const uint64_t dyn = read_u64_le(row, 4);
    const uint64_t b = read_u64_le(row, 5);
    const uint64_t l2o = read_u64_le(row, 6);
    const uint64_t fro = read_u64_le(row, 7);
    const uint64_t blen = read_u64_le(row, 8);
    const uint64_t inst = read_u64_le(row, 9);
    const uint64_t slot = read_u64_le(row, 10);
    const uint64_t bank = read_u64_le(row, 11);
    const uint64_t ev = read_u64_le(row, 12);
    const uint64_t dm = read_u64_le(row, 13);
    if (inb > 1 || outb > 1 || ph > 1 || ch > 1 || dyn > 1 ||
        (inb + outb + ph + ch) != 1 || ev >= h.action_count ||
        (dm >> h.action_count) != 0 || (produced & (uint64_t(1) << ev))) {
      return false;
    }
    produced |= (uint64_t(1) << ev);
    deps[ev] = dm;
    if (inb || outb) {
      if (b >= h.binding_count || inst || slot || bank || l2o > kU32Max ||
          fro > kU32Max || blen > kU32Max || ((l2o | fro | blen) & 1) ||
          !fits(fro, blen, h.frame_bytes) ||
          overlaps_stack(fro, blen, h.stack_low, h.stack_top)) {
        return false;
      }
      const uint8_t* brow = bindings + b * kBindingWords * 8;
      if (!read_u64_le(brow, inb ? 0 : 1) ||
          !fits(l2o, blen, read_u64_le(brow, 2))) {
        return false;
      }
      used_b |= (uint64_t(1) << b);
    } else if (ph) {
      if (h.task_pairs == 0 || inst == 0 || inst > h.task_pairs || dyn || b ||
          l2o || fro || blen || slot || bank) {
        return false;
      }
      phase_instances[phase_count] = inst;
      phase_events[phase_count] = ev;
      ++phase_count;
    } else {
      if (h.task_pairs == 0 || slot >= h.task_pairs || bank > 1 || dyn || b ||
          l2o || fro || blen || inst || seen_chains >= h.chain_count) {
        return false;
      }
      chain_slots[seen_chains] = slot;
      chain_events[seen_chains++] = ev;
    }
  }
  const uint64_t all_b =
      (h.binding_count == 64) ? ~uint64_t(0) : ((uint64_t(1) << h.binding_count) - 1);
  if (used_b != all_b || seen_chains != h.chain_count) return false;

  uint64_t done = 0;
  while (done != produced) {
    const uint64_t before = done;
    for (size_t i = 0; i < h.action_count; ++i) {
      if (!(deps[i] & ~done)) done |= (uint64_t(1) << i);
    }
    if (done == before) return false;
  }

  std::array<uint64_t, kMaxActions> trans_deps = {};
  for (size_t i = 0; i < h.action_count; ++i) trans_deps[i] = deps[i];
  bool changed = true;
  while (changed) {
    changed = false;
    for (size_t i = 0; i < h.action_count; ++i) {
      uint64_t nxt = trans_deps[i];
      for (size_t j = 0; j < h.action_count; ++j) {
        if (trans_deps[i] & (uint64_t(1) << j)) nxt |= trans_deps[j];
      }
      if (nxt != trans_deps[i]) {
        trans_deps[i] = nxt;
        changed = true;
      }
    }
  }

  for (size_t i = 0; i < h.source_lock_count; ++i) {
    const uint8_t* row = locks + i * kSourceLockWords * 8;
    const uint64_t pk = read_u64_le(row, 0);
    const uint64_t pref = read_u64_le(row, 1);
    const uint64_t v_idx = read_u64_le(row, 2);
    const uint64_t foff = read_u64_le(row, 3);
    const uint64_t flen = read_u64_le(row, 4);
    const uint64_t dm = read_u64_le(row, 5);
    const uint64_t cmask = read_u64_le(row, 6);
    const uint64_t ereads = read_u64_le(row, 7);
    if (pk > 1 || v_idx >= h.view_count ||
        read_u64_le(views + v_idx * kViewWords * 8, 4) != 1 ||
        !fits(foff, flen, h.frame_bytes) ||
        overlaps_stack(foff, flen, h.stack_low, h.stack_top) ||
        (dm >> h.action_count) != 0 || (cmask >> h.chain_count) != 0 ||
        cmask == 0 || ereads == 0) {
      return false;
    }
    const uint8_t* vrow = views + v_idx * kViewWords * 8;
    if (!span_within(foff, flen, read_u64_le(vrow, 0), read_u64_le(vrow, 1))) {
      return false;
    }
    if (pk == 0) {
      if (pref >= h.action_count) return false;
      const uint8_t* arow = actions + pref * kActionWords * 8;
      if (read_u64_le(arow, 0) != 1 ||
          !span_within(foff, flen, read_u64_le(arow, 7),
                       read_u64_le(arow, 8))) {
        return false;
      }
    } else {
      if (pref >= h.view_count) return false;
      const uint8_t* wvrow = views + pref * kViewWords * 8;
      if (read_u64_le(wvrow, 5) != 1 ||
          !span_within(foff, flen, read_u64_le(wvrow, 0),
                       read_u64_le(wvrow, 1))) {
        return false;
      }
    }
  }

  std::array<uint64_t, kMaxActions> phase_ev_masks = {};
  std::array<uint64_t, kMaxChains> chain_phase = {};
  std::array<uint64_t, kMaxChains> chain_tm12 = {};
  for (size_t i = 0; i < h.chain_count; ++i) {
    const uint8_t* row = chains + i * kChainWords * 8;
    const uint64_t ph = read_u64_le(row, 0);
    const uint64_t pre = read_u64_le(row, 1);
    const uint64_t tm12 = read_u64_le(row, 2);
    const uint64_t m = read_u64_le(row, 3);
    const uint64_t n = read_u64_le(row, 4);
    const uint64_t k = read_u64_le(row, 5);
    const uint64_t mm = read_u64_le(row, 6);
    const uint64_t nm = read_u64_le(row, 7);
    const uint64_t tm_max = tm12 ? 12 : 16;
    if (ph >= phase_count || chain_slots[i] >= phase_instances[ph] ||
        !(trans_deps[chain_events[i]] & (uint64_t(1) << phase_events[ph])) ||
        pre > 1 || tm12 > 1 || m == 0 || m > tm_max || n == 0 || n > 16 ||
        k == 0 || k > kU32Max || mm != ((uint64_t(1) << m) - 1) ||
        nm != ((uint64_t(1) << n) - 1)) {
      return false;
    }
    chain_phase[i] = ph;
    chain_tm12[i] = tm12;
    phase_ev_masks[ph] |= (uint64_t(1) << chain_events[i]);
    if (pre == 0) {
      for (size_t w = 8; w < kChainWords; ++w) {
        if (read_u64_le(row, w) != 0) return false;
      }
    } else {
      const uint64_t sk = read_u64_le(row, 8);
      const uint64_t av = read_u64_le(row, 9);
      const uint64_t bv = read_u64_le(row, 10);
      const uint64_t ao = read_u64_le(row, 11);
      const uint64_t bo = read_u64_le(row, 12);
      const uint64_t ast = read_u64_le(row, 13);
      const uint64_t bst = read_u64_le(row, 14);
      const uint64_t lab = read_u64_le(row, 15);
      const uint64_t lae = read_u64_le(row, 16);
      const uint64_t lbb = read_u64_le(row, 17);
      const uint64_t lbe = read_u64_le(row, 18);
      const uint64_t fg = read_u64_le(row, 19);
      const uint64_t ask = read_u64_le(row, 20);
      const uint64_t asl = read_u64_le(row, 21);
      const uint64_t bsk = read_u64_le(row, 22);
      const uint64_t bsl = read_u64_le(row, 23);
      if (sk == 0 || sk > 32 || sk > k || sk * 2 * m > 1024 ||
          sk * 2 * n > 1024 || av >= h.view_count || bv >= h.view_count ||
          read_u64_le(views + av * kViewWords * 8, 4) != 1 ||
          read_u64_le(views + bv * kViewWords * 8, 4) != 1 || fg > 1 ||
          ask > 1 || bsk > 1 || asl >= h.source_lock_count ||
          bsl >= h.source_lock_count || (lab < lbe && lbb < lae)) {
        return false;
      }
      auto check_side = [&](uint64_t vi, uint64_t off, uint64_t stride,
                            uint64_t dim, uint64_t lb, uint64_t le,
                            uint64_t skind, uint64_t slock) -> bool {
        const uint8_t* vrow = views + vi * kViewWords * 8;
        const uint64_t voff = read_u64_le(vrow, 0);
        const uint64_t vlen = read_u64_le(vrow, 1);
        const uint64_t vpcb = read_u64_le(vrow, 2);
        const uint64_t vpce = read_u64_le(vrow, 3);
        const uint64_t row_b = 2 * dim;
        if (stride < row_b || ((off | stride) & 1) || off > vlen ||
            row_b > vlen - off || (k - 1) > (vlen - off - row_b) / stride ||
            lb < vpcb || lb >= le || le > vpce || ((lb | le) & 3)) {
          return false;
        }
        const uint8_t* lk = locks + slock * kSourceLockWords * 8;
        const uint64_t side_foff = voff + off;
        const uint64_t side_span = (k - 1) * stride + row_b;
        if (read_u64_le(lk, 0) != skind || read_u64_le(lk, 2) != vi ||
            !(read_u64_le(lk, 6) & (uint64_t(1) << i)) ||
            !span_within(side_foff, side_span, read_u64_le(lk, 3),
                         read_u64_le(lk, 4))) {
          return false;
        }
        return true;
      };
      if (!check_side(av, ao, ast, m, lab, lae, ask, asl) ||
          !check_side(bv, bo, bst, n, lbb, lbe, bsk, bsl)) {
        return false;
      }
    }
  }

  for (size_t p = 0; p < phase_count; ++p) {
    if (phase_ev_masks[p] == 0) return false;
  }

  if (h.last_use_enable) {
    if (phase_count == 0 || h.last_use_phase != phase_count - 1 ||
        h.last_use_wait_mask == 0 ||
        h.last_use_wait_mask != phase_ev_masks[h.last_use_phase]) {
      return false;
    }
  }

  std::array<unsigned, kMaxChains> step_bits = {};
  const uint64_t min_pc = (instances == 1) ? 0 : 4;
  for (size_t i = 0; i < h.operation_count; ++i) {
    const uint8_t* row = ops + i * kOperationWords * 8;
    const uint64_t c = read_u64_le(row, 0);
    const uint64_t is_s = read_u64_le(row, 1);
    const uint64_t is_m = read_u64_le(row, 2);
    const uint64_t is_d = read_u64_le(row, 3);
    const uint64_t pcb = read_u64_le(row, 4);
    const uint64_t pce = read_u64_le(row, 5);
    const uint64_t mt = read_u64_le(row, 6);
    const uint64_t vt = read_u64_le(row, 7);
    if (c >= h.chain_count || is_s > 1 || is_m > 1 || is_d > 1 ||
        (is_s + is_m + is_d) != 1 || pcb < min_pc || pcb >= pce ||
        pce > text_bytes || ((pcb | pce) & 3) ||
        !valid_mode(chain_tm12[c], is_s, is_m, is_d, mt, vt)) {
      return false;
    }
    const unsigned bit = is_s ? 1u : (is_m ? 2u : 4u);
    step_bits[c] |= bit;
    for (size_t j = 0; j < i; ++j) {
      const uint8_t* prev = ops + j * kOperationWords * 8;
      if (std::memcmp(prev, row, kOperationWords * 8) == 0) return false;
      if (instances == 1) {
        const uint64_t pc = read_u64_le(prev, 0);
        const unsigned pbit = read_u64_le(prev, 1) ? 1u
                            : (read_u64_le(prev, 2) ? 2u : 4u);
        if (chain_phase[pc] == chain_phase[c] && pbit == bit) {
          const uint64_t ob = read_u64_le(prev, 4);
          const uint64_t oe = read_u64_le(prev, 5);
          if (pcb < oe && ob < pce) return false;
        }
      }
    }
  }
  for (size_t c = 0; c < h.chain_count; ++c) {
    if (step_bits[c] != 7u) return false;
  }

  if (out) *out = h;
  return true;
}

class ShadowTablesV4 {
 public:
  struct SlotUpload {
    unsigned slot_index = 0;
    uint64_t program_epoch = 0;
    unsigned instances = 0;
    uint64_t text_bytes = 0;
    std::vector<uint8_t> table;
  };

  bool attached() const { return attached_; }
  uint64_t live_epoch() const { return live_epoch_; }
  const std::vector<uint8_t>& shadow(unsigned idx) const { return slots_[idx]; }

  // Atomic dual-slot attach: validates A(0) then B(1) before mutating live state.
  bool attach_atomic(const SlotUpload& a, const SlotUpload& b) {
    if (a.slot_index != 0 || b.slot_index != 1 ||
        a.program_epoch != b.program_epoch || a.instances != b.instances) {
      return false;
    }
    DecodedHeader ha, hb;
    if (!valid_table(a.table.data(), a.table.size(), a.instances, a.text_bytes,
                     &ha) ||
        !valid_table(b.table.data(), b.table.size(), b.instances, b.text_bytes,
                     &hb)) {
      return false;
    }
    slots_[0] = a.table;
    slots_[1] = b.table;
    live_epoch_ = a.program_epoch;
    attached_ = true;
    return true;
  }

 private:
  bool attached_ = false;
  uint64_t live_epoch_ = 0;
  std::array<std::vector<uint8_t>, 2> slots_;
};

}  // namespace cu_exec_v4
