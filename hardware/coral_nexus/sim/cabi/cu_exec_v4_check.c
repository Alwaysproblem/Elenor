#include "cu_exec_v4_check.h"

#include <string.h>

#include "cn_sha256.h"
#include "cn_v4_stage.h"

static uint64_t v4_u64le(const uint8_t* bytes) {
  uint64_t value = 0u;
  for (unsigned i = 0u; i < 8u; ++i) {
    value |= (uint64_t)bytes[i] << (8u * i);
  }
  return value;
}

static int v4_fail(uint32_t* out_reason, uint32_t reason, int rc) {
  if (out_reason) *out_reason = reason;
  return rc;
}

static int v4_fits(uint64_t base, uint64_t len, uint64_t limit) {
  return len != 0u && base <= limit && len <= limit - base;
}

static int v4_span_within(uint64_t sub_off, uint64_t sub_len, uint64_t sup_off,
                          uint64_t sup_len) {
  return sub_len != 0u && sub_off >= sup_off &&
         (sub_off - sup_off) <= sup_len &&
         sub_len <= sup_len - (sub_off - sup_off);
}

static int v4_overlaps(uint64_t a0, uint64_t a1, uint64_t b0, uint64_t b1) {
  return a0 < b1 && b0 < a1;
}

struct CnV4Side {
  uint64_t pc0, pc1, base, stride, row, k, end;
};

static int v4_strided_overlaps(const struct CnV4Side* x,
                               const struct CnV4Side* y) {
  if (!v4_overlaps(x->base, x->end, y->base, y->end)) return 0;
  uint64_t rx = 0u, ry = 0u;
  if (x->base + x->row <= y->base) {
    rx = (y->base - x->base - x->row) / x->stride + 1u;
  } else if (y->base + y->row <= x->base) {
    ry = (x->base - y->base - y->row) / y->stride + 1u;
  }
  while (rx < x->k && ry < y->k) {
    const uint64_t a0 = x->base + rx * x->stride;
    const uint64_t a1 = a0 + x->row;
    const uint64_t b0 = y->base + ry * y->stride;
    const uint64_t b1 = b0 + y->row;
    if (v4_overlaps(a0, a1, b0, b1)) return 1;
    if (a1 <= b0) {
      ++rx;
    } else {
      ++ry;
    }
  }
  return 0;
}

static int v4_tk_fits(uint64_t len, uint32_t tk_mask) {
  return (tk_mask & (1u << 1)) || ((tk_mask & (1u << 2)) && !(len & 1u));
}

uint32_t cn_cu_rej_to_v4_reject(uint32_t cu_rej) {
  switch (cu_rej) {
    case CN_CU_REJ_NONE:
      return CN_V4_REJ_NONE;
    case CN_CU_REJ_ARGS:
    case CN_CU_REJ_FLAGS:
    case CN_CU_REJ_MAGIC:
    case CN_CU_REJ_CLASS_UNSUPPORTED:
    case CN_CU_REJ_CLASS_EXECUTE_PENDING:
    case CN_CU_REJ_TRANSPORT_ONLY:
      return CN_V4_REJ_WRONG_ABI_VERSION_OR_STRUCT_SIZE;
    case CN_CU_REJ_STATE:
    case CN_CU_REJ_TRUNCATED:
    case CN_CU_REJ_SLOT:
    case CN_CU_REJ_GENERATION:
    case CN_CU_REJ_BODY_DIGEST:
    case CN_CU_REJ_COMMIT_POLICY_DIGEST:
    case CN_CU_REJ_POLICY_MISMATCH:
      return CN_V4_REJ_PARTIAL_OUT_OF_ORDER_OR_SINGLE_SLOT_CORRUPT_UPLOAD;
    case CN_CU_REJ_VERSION:
      return CN_V4_REJ_MIXED_V1_V2_V3_V4_POLICY_OR_TABLE;
    case CN_CU_REJ_IDENTITY:
    case CN_CU_REJ_DUPLICATE:
    case CN_CU_REJ_COMMIT_UNBOUND:
      return CN_V4_REJ_UNCOUNTED_OR_DUPLICATE_SLOT_IDENTITY;
    case CN_CU_REJ_PLACEMENT:
      return CN_V4_REJ_PLACEMENT_OR_TEXT_SHA256_MISMATCH;
    case CN_CU_REJ_LIBRARY_DIGEST:
    case CN_CU_REJ_PROVIDER_CAPS_DIGEST:
      return CN_V4_REJ_LIBRARY_CAPS_OR_RECEIPT_MISMATCH;
    case CN_CU_REJ_COMMIT_TARGET_DIGEST:
    case CN_CU_REJ_TARGET_UNBOUND:
      return CN_V4_REJ_WRONG_TARGET_CONTRACT_OR_PREDECESSOR_DIGEST;
    default:
      return CN_V4_REJ_WRONG_ABI_VERSION_OR_STRUCT_SIZE;
  }
}

int cn_exec_check_v4_table(const uint8_t* table, size_t bytes,
                           uint64_t text_bytes, unsigned instances,
                           uint32_t* out_reason) {
  enum {
    kHeader = 13u,
    kBinding = 3u,
    kAction = 14u,
    kOp = 8u,
    kView = 6u,
    kChain = 24u,
    kSourceLock = 8u,
    kMaxSlots = 32u,
    kMaxChains = 10u,
    kBanks = 2u,
  };
  if (out_reason) *out_reason = CN_V4_REJ_NONE;
  if (!table || instances < 1u || instances > 4u) {
    return v4_fail(out_reason, CN_V4_REJ_WRONG_ABI_VERSION_OR_STRUCT_SIZE,
                   CN_ERR_ARGS);
  }
  if (text_bytes < 4u || text_bytes > CN_V4_SLOT_TEXT_MAX) {
    return v4_fail(out_reason, CN_V4_REJ_TEXT_EXCEEDS_4096_SLOT_BYTES,
                   CN_ERR_RANGE);
  }
  if ((text_bytes & 3u) != 0u) {
    return v4_fail(out_reason, CN_V4_REJ_MISALIGNED_OR_OUT_OF_TEXT_PC_RANGE,
                   CN_ERR_RANGE);
  }
  if (bytes > CN_V4_TABLE_MAX) {
    return v4_fail(
        out_reason,
        CN_V4_REJ_TABLE_EXCEEDS_12008_BYTES_OR_1501_WORDS_OR_COUNT_CAP,
        CN_ERR_RANGE);
  }
  if (bytes < kHeader * 8u || (bytes & 7u) != 0u) {
    return v4_fail(out_reason, CN_V4_REJ_TRUNCATED_OR_TRAILING_TABLE_BYTES,
                   CN_ERR_RANGE);
  }

  const uint64_t frame = v4_u64le(table);
  const uint64_t low = v4_u64le(table + 8u);
  const uint64_t top = v4_u64le(table + 16u);
  const uint64_t pairs = v4_u64le(table + 24u);
  const uint64_t nb = v4_u64le(table + 32u);
  const uint64_t na = v4_u64le(table + 40u);
  const uint64_t no = v4_u64le(table + 48u);
  const uint64_t nv = v4_u64le(table + 56u);
  const uint64_t nc = v4_u64le(table + 64u);
  const uint64_t lu_en = v4_u64le(table + 72u);
  const uint64_t lu_ph = v4_u64le(table + 80u);
  const uint64_t lu_mask = v4_u64le(table + 88u);
  const uint64_t ns = v4_u64le(table + 96u);
  const uint64_t task_limit = instances <= 2u ? 1u : 2u;

  if (!frame || frame > CN_V4_FRAME_MAX || low > top || top > frame ||
      (top & 15u) != 0u || (low == top && top != 0u)) {
    return v4_fail(out_reason, CN_V4_REJ_VIEW_OUTSIDE_FRAME_OR_OVERLAPS_STACK,
                   CN_ERR_RANGE);
  }
  if (pairs > task_limit || !nb || nb > kMaxSlots || nb > na ||
      na > kMaxSlots || !nv || nv > kMaxSlots || no > kMaxSlots ||
      nc > kMaxChains || ns > kMaxSlots) {
    return v4_fail(
        out_reason,
        CN_V4_REJ_TABLE_EXCEEDS_12008_BYTES_OR_1501_WORDS_OR_COUNT_CAP,
        CN_ERR_RANGE);
  }
  if (lu_en > 1u) {
    return v4_fail(out_reason,
                   CN_V4_REJ_INVALID_LAST_USE_PHASE_OR_INCOMPLETE_WAIT_MASK,
                   CN_ERR_ABI);
  }
  if (pairs == 0u) {
    if (nc != 0u || no != 0u || lu_en != 0u || lu_ph != 0u || lu_mask != 0u ||
        ns != 0u) {
      return v4_fail(out_reason,
                     CN_V4_REJ_MATRIX_ROWS_OR_LAST_USE_WHEN_TASK_PAIRS_ZERO,
                     CN_ERR_ABI);
    }
  } else {
    if (nc == 0u || 3u * nc > no || nb + 1u + nc > na) {
      return v4_fail(out_reason,
                     CN_V4_REJ_MATRIX_ROWS_OR_LAST_USE_WHEN_TASK_PAIRS_ZERO,
                     CN_ERR_ABI);
    }
  }
  if (lu_en == 0u && (lu_ph != 0u || lu_mask != 0u)) {
    return v4_fail(out_reason,
                   CN_V4_REJ_INVALID_LAST_USE_PHASE_OR_INCOMPLETE_WAIT_MASK,
                   CN_ERR_ABI);
  }

  const uint64_t words = kHeader + kBinding * nb + kAction * na + kOp * no +
                         kView * nv + kChain * nc + kSourceLock * ns;
  if (words < CN_V4_TABLE_MIN_WORDS || words > CN_V4_TABLE_MAX_WORDS) {
    return v4_fail(
        out_reason,
        CN_V4_REJ_TABLE_EXCEEDS_12008_BYTES_OR_1501_WORDS_OR_COUNT_CAP,
        CN_ERR_RANGE);
  }
  if (bytes != (size_t)words * 8u) {
    return v4_fail(out_reason, CN_V4_REJ_TRUNCATED_OR_TRAILING_TABLE_BYTES,
                   CN_ERR_RANGE);
  }

  const uint8_t* bindings = table + kHeader * 8u;
  const uint8_t* actions = bindings + (size_t)nb * kBinding * 8u;
  const uint8_t* ops = actions + (size_t)na * kAction * 8u;
  const uint8_t* views = ops + (size_t)no * kOp * 8u;
  const uint8_t* chains = views + (size_t)nv * kView * 8u;
  const uint8_t* locks = chains + (size_t)nc * kChain * 8u;

  for (unsigned i = 0u; i < nb; ++i) {
    const uint8_t* b = bindings + (size_t)i * kBinding * 8u;
    const uint64_t r = v4_u64le(b);
    const uint64_t w = v4_u64le(b + 8u);
    const uint64_t n = v4_u64le(b + 16u);
    if (r > 1u || w > 1u || (r | w) == 0u) {
      return v4_fail(out_reason, CN_V4_REJ_WRONG_ABI_VERSION_OR_STRUCT_SIZE,
                     CN_ERR_ABI);
    }
    if (!n || n > ((uint64_t)1u << 32)) {
      return v4_fail(out_reason, CN_V4_REJ_VIEW_OUTSIDE_FRAME_OR_OVERLAPS_STACK,
                     CN_ERR_RANGE);
    }
  }

  for (unsigned i = 0u; i < nv; ++i) {
    const uint8_t* v = views + (size_t)i * kView * 8u;
    const uint64_t off = v4_u64le(v);
    const uint64_t len = v4_u64le(v + 8u);
    const uint64_t pc0 = v4_u64le(v + 16u);
    const uint64_t pc1 = v4_u64le(v + 24u);
    const uint64_t rd = v4_u64le(v + 32u);
    const uint64_t wr = v4_u64le(v + 40u);
    if (rd > 1u || wr > 1u || (rd | wr) == 0u) {
      return v4_fail(out_reason, CN_V4_REJ_VIEW_OUTSIDE_FRAME_OR_OVERLAPS_STACK,
                     CN_ERR_ABI);
    }
    if (off > UINT32_MAX || len > UINT32_MAX || !v4_fits(off, len, frame)) {
      return v4_fail(out_reason, CN_V4_REJ_VIEW_OUTSIDE_FRAME_OR_OVERLAPS_STACK,
                     CN_ERR_RANGE);
    }
    if (low < top && v4_overlaps(off, off + len, low, top)) {
      return v4_fail(out_reason, CN_V4_REJ_VIEW_OUTSIDE_FRAME_OR_OVERLAPS_STACK,
                     CN_ERR_RANGE);
    }
    if (pc0 >= pc1 || pc1 > text_bytes || ((pc0 | pc1) & 3u) != 0u) {
      return v4_fail(out_reason, CN_V4_REJ_MISALIGNED_OR_OUT_OF_TEXT_PC_RANGE,
                     CN_ERR_RANGE);
    }
  }

  uint64_t deps[kMaxSlots] = {0};
  uint64_t reach[kMaxSlots] = {0};
  uint64_t produced = 0u;
  uint64_t used_bindings = 0u;
  unsigned phase_event[kMaxSlots] = {0};
  uint64_t phase_inst[kMaxSlots] = {0};
  unsigned n_phases = 0u;
  unsigned chain_event[kMaxChains] = {0};
  uint64_t chain_slot[kMaxChains] = {0};
  unsigned n_chains = 0u;

  for (unsigned i = 0u; i < na; ++i) {
    const uint8_t* a = actions + (size_t)i * kAction * 8u;
    const uint64_t inb = v4_u64le(a);
    const uint64_t outb = v4_u64le(a + 8u);
    const uint64_t ph = v4_u64le(a + 16u);
    const uint64_t ch = v4_u64le(a + 24u);
    const uint64_t dyn = v4_u64le(a + 32u);
    const uint64_t b = v4_u64le(a + 40u);
    const uint64_t ext = v4_u64le(a + 48u);
    const uint64_t loc = v4_u64le(a + 56u);
    const uint64_t len = v4_u64le(a + 64u);
    const uint64_t inst = v4_u64le(a + 72u);
    const uint64_t slot = v4_u64le(a + 80u);
    const uint64_t bank = v4_u64le(a + 88u);
    const uint64_t ev = v4_u64le(a + 96u);
    const uint64_t after = v4_u64le(a + 104u);

    if (inb > 1u || outb > 1u || ph > 1u || ch > 1u || dyn > 1u ||
        inb + outb + ph + ch != 1u) {
      return v4_fail(out_reason, CN_V4_REJ_WRONG_ABI_VERSION_OR_STRUCT_SIZE,
                     CN_ERR_ABI);
    }
    if (ev >= na || (produced & ((uint64_t)1u << ev)) != 0u ||
        (after >> na) != 0u) {
      return v4_fail(out_reason, CN_V4_REJ_UNKNOWN_DUPLICATE_OR_CYCLIC_EVENT,
                     CN_ERR_ABI);
    }
    produced |= (uint64_t)1u << ev;
    deps[ev] = after;

    if (inb || outb) {
      if (inst || slot || bank) {
        return v4_fail(out_reason, CN_V4_REJ_WRONG_ABI_VERSION_OR_STRUCT_SIZE,
                       CN_ERR_ABI);
      }
      if (b >= nb || ext > UINT32_MAX || loc > UINT32_MAX || len > UINT32_MAX ||
          ((ext | loc | len) & 1u) != 0u || !v4_fits(loc, len, frame)) {
        return v4_fail(out_reason,
                       CN_V4_REJ_VIEW_OUTSIDE_FRAME_OR_OVERLAPS_STACK,
                       CN_ERR_RANGE);
      }
      if (low < top && v4_overlaps(loc, loc + len, low, top)) {
        return v4_fail(out_reason,
                       CN_V4_REJ_VIEW_OUTSIDE_FRAME_OR_OVERLAPS_STACK,
                       CN_ERR_RANGE);
      }
      const uint8_t* brow = bindings + (size_t)b * kBinding * 8u;
      if (!v4_u64le(brow + (inb ? 0u : 8u))) {
        return v4_fail(out_reason,
                       CN_V4_REJ_VIEW_OUTSIDE_FRAME_OR_OVERLAPS_STACK,
                       CN_ERR_ABI);
      }
      if (!v4_fits(ext, len, v4_u64le(brow + 16u))) {
        return v4_fail(out_reason,
                       CN_V4_REJ_VIEW_OUTSIDE_FRAME_OR_OVERLAPS_STACK,
                       CN_ERR_RANGE);
      }
      used_bindings |= (uint64_t)1u << b;
    } else if (ph) {
      if (pairs == 0u) {
        return v4_fail(out_reason,
                       CN_V4_REJ_MATRIX_ROWS_OR_LAST_USE_WHEN_TASK_PAIRS_ZERO,
                       CN_ERR_ABI);
      }
      if (dyn || b || ext || loc || len || slot || bank) {
        return v4_fail(out_reason, CN_V4_REJ_WRONG_ABI_VERSION_OR_STRUCT_SIZE,
                       CN_ERR_ABI);
      }
      if (!inst || inst > pairs) {
        return v4_fail(out_reason,
                       CN_V4_REJ_MATRIX_ROWS_OR_LAST_USE_WHEN_TASK_PAIRS_ZERO,
                       CN_ERR_RANGE);
      }
      phase_event[n_phases] = (unsigned)ev;
      phase_inst[n_phases] = inst;
      ++n_phases;
    } else {
      if (pairs == 0u) {
        return v4_fail(out_reason,
                       CN_V4_REJ_MATRIX_ROWS_OR_LAST_USE_WHEN_TASK_PAIRS_ZERO,
                       CN_ERR_ABI);
      }
      if (dyn || b || ext || loc || len || inst) {
        return v4_fail(out_reason, CN_V4_REJ_WRONG_ABI_VERSION_OR_STRUCT_SIZE,
                       CN_ERR_ABI);
      }
      if (slot >= pairs || bank >= kBanks || n_chains >= nc) {
        return v4_fail(out_reason,
                       CN_V4_REJ_MATRIX_ROWS_OR_LAST_USE_WHEN_TASK_PAIRS_ZERO,
                       CN_ERR_RANGE);
      }
      chain_event[n_chains] = (unsigned)ev;
      chain_slot[n_chains] = slot;
      ++n_chains;
    }
  }

  if (used_bindings != (((uint64_t)1u << nb) - 1u) || n_chains != nc ||
      (pairs > 0u && n_phases == 0u) || (pairs == 0u && n_phases != 0u)) {
    return v4_fail(out_reason,
                   CN_V4_REJ_MATRIX_ROWS_OR_LAST_USE_WHEN_TASK_PAIRS_ZERO,
                   CN_ERR_ABI);
  }

  uint64_t done = 0u;
  while (done != produced) {
    const uint64_t before = done;
    for (unsigned e = 0u; e < na; ++e) {
      if ((done & ((uint64_t)1u << e)) != 0u || (deps[e] & ~done) != 0u) {
        continue;
      }
      uint64_t r = deps[e];
      for (unsigned p = 0u; p < na; ++p) {
        if ((deps[e] & ((uint64_t)1u << p)) != 0u) r |= reach[p];
      }
      reach[e] = r;
      done |= (uint64_t)1u << e;
    }
    if (before == done) {
      return v4_fail(out_reason, CN_V4_REJ_UNKNOWN_DUPLICATE_OR_CYCLIC_EVENT,
                     CN_ERR_ABI);
    }
  }

  for (unsigned i = 0u; i < ns; ++i) {
    const uint8_t* lk = locks + (size_t)i * kSourceLock * 8u;
    const uint64_t pk = v4_u64le(lk);
    const uint64_t pref = v4_u64le(lk + 8u);
    const uint64_t v_idx = v4_u64le(lk + 16u);
    const uint64_t foff = v4_u64le(lk + 24u);
    const uint64_t flen = v4_u64le(lk + 32u);
    const uint64_t dm = v4_u64le(lk + 40u);
    const uint64_t cmask = v4_u64le(lk + 48u);
    const uint64_t ereads = v4_u64le(lk + 56u);

    if (pk > 1u || v_idx >= nv ||
        v4_u64le(views + (size_t)v_idx * kView * 8u + 32u) != 1u ||
        (dm >> na) != 0u || (cmask >> nc) != 0u || cmask == 0u ||
        ereads == 0u) {
      return v4_fail(out_reason,
                     CN_V4_REJ_INVALID_FIRST_GROUP_OR_SOURCE_LOCK_REFERENCE,
                     CN_ERR_ABI);
    }
    if (foff > UINT32_MAX || flen > UINT32_MAX || !v4_fits(foff, flen, frame) ||
        (low < top && v4_overlaps(foff, foff + flen, low, top))) {
      return v4_fail(out_reason, CN_V4_REJ_VIEW_OUTSIDE_FRAME_OR_OVERLAPS_STACK,
                     CN_ERR_RANGE);
    }
    const uint8_t* vrow = views + (size_t)v_idx * kView * 8u;
    if (!v4_span_within(foff, flen, v4_u64le(vrow), v4_u64le(vrow + 8u))) {
      return v4_fail(out_reason,
                     CN_V4_REJ_INVALID_FIRST_GROUP_OR_SOURCE_LOCK_REFERENCE,
                     CN_ERR_RANGE);
    }
    if (pk == 0u) {
      if (pref >= na) {
        return v4_fail(out_reason,
                       CN_V4_REJ_INVALID_FIRST_GROUP_OR_SOURCE_LOCK_REFERENCE,
                       CN_ERR_RANGE);
      }
      const uint8_t* arow = actions + (size_t)pref * kAction * 8u;
      const uint64_t a_ev = v4_u64le(arow + 96u);
      if (v4_u64le(arow) != 1u ||
          !v4_span_within(foff, flen, v4_u64le(arow + 56u),
                          v4_u64le(arow + 64u)) ||
          (dm & ((uint64_t)1u << a_ev)) == 0u) {
        return v4_fail(out_reason,
                       CN_V4_REJ_INVALID_FIRST_GROUP_OR_SOURCE_LOCK_REFERENCE,
                       CN_ERR_ABI);
      }
    } else {
      if (pref >= nv) {
        return v4_fail(out_reason,
                       CN_V4_REJ_INVALID_FIRST_GROUP_OR_SOURCE_LOCK_REFERENCE,
                       CN_ERR_RANGE);
      }
      const uint8_t* wvrow = views + (size_t)pref * kView * 8u;
      if (v4_u64le(wvrow + 40u) != 1u ||
          !v4_span_within(foff, flen, v4_u64le(wvrow), v4_u64le(wvrow + 8u))) {
        return v4_fail(out_reason,
                       CN_V4_REJ_INVALID_FIRST_GROUP_OR_SOURCE_LOCK_REFERENCE,
                       CN_ERR_ABI);
      }
    }
  }

  uint64_t phase_owned = 0u;
  uint64_t phase_ev_masks[kMaxSlots] = {0};
  unsigned ch_phase[kMaxChains] = {0};
  uint64_t ch_tail[kMaxChains] = {0};
  uint64_t ch_preload[kMaxChains] = {0};
  uint64_t ch_k[kMaxChains] = {0};
  uint64_t ch_slice_k[kMaxChains] = {0};
  struct CnV4Side ch_side[kMaxChains][2];
  memset(ch_side, 0, sizeof(ch_side));
  uint64_t actual_cmask[kMaxSlots] = {0};
  uint64_t actual_reads[kMaxSlots] = {0};

  for (unsigned c = 0u; c < nc; ++c) {
    const uint8_t* ch = chains + (size_t)c * kChain * 8u;
    const uint64_t ph = v4_u64le(ch);
    const uint64_t preload = v4_u64le(ch + 8u);
    const uint64_t tail = v4_u64le(ch + 16u);
    const uint64_t m = v4_u64le(ch + 24u);
    const uint64_t n = v4_u64le(ch + 32u);
    const uint64_t k = v4_u64le(ch + 40u);
    const uint64_t m_mask = v4_u64le(ch + 48u);
    const uint64_t n_mask = v4_u64le(ch + 56u);

    if (ph >= n_phases || chain_slot[c] >= phase_inst[ph]) {
      return v4_fail(out_reason,
                     CN_V4_REJ_INVALID_LAST_USE_PHASE_OR_INCOMPLETE_WAIT_MASK,
                     CN_ERR_RANGE);
    }
    if ((reach[chain_event[c]] & ((uint64_t)1u << phase_event[ph])) == 0u) {
      return v4_fail(out_reason, CN_V4_REJ_UNKNOWN_DUPLICATE_OR_CYCLIC_EVENT,
                     CN_ERR_ABI);
    }
    phase_owned |= (uint64_t)1u << ph;
    phase_ev_masks[ph] |= (uint64_t)1u << chain_event[c];
    if (preload > 1u || tail > 1u) {
      return v4_fail(out_reason,
                     CN_V4_REJ_INVALID_MODE_FAMILY_STEP_OR_DISABLED_MODE,
                     CN_ERR_ABI);
    }
    const uint64_t tm_max = tail ? 12u : 16u;
    if (!m || m > tm_max || !n || n > 16u || !k || k > UINT32_MAX) {
      return v4_fail(out_reason,
                     CN_V4_REJ_INVALID_MODE_FAMILY_STEP_OR_DISABLED_MODE,
                     CN_ERR_RANGE);
    }
    if (m_mask != (((uint64_t)1u << m) - 1u) ||
        n_mask != (((uint64_t)1u << n) - 1u)) {
      return v4_fail(out_reason,
                     CN_V4_REJ_INVALID_MODE_FAMILY_STEP_OR_DISABLED_MODE,
                     CN_ERR_ABI);
    }

    ch_phase[c] = (unsigned)ph;
    ch_tail[c] = tail;
    ch_preload[c] = preload;
    ch_k[c] = k;

    if (!preload) {
      for (unsigned w = 8u; w < kChain; ++w) {
        if (v4_u64le(ch + (size_t)w * 8u) != 0u) {
          return v4_fail(out_reason,
                         CN_V4_REJ_NONZERO_PRELOAD_FIELDS_ON_VRF_CHAIN,
                         CN_ERR_ABI);
        }
      }
      ch_slice_k[c] = 0u;
    } else {
      const uint64_t slice_k = v4_u64le(ch + 64u);
      const uint64_t a_view = v4_u64le(ch + 72u);
      const uint64_t b_view = v4_u64le(ch + 80u);
      const uint64_t a_off = v4_u64le(ch + 88u);
      const uint64_t b_off = v4_u64le(ch + 96u);
      const uint64_t a_stride = v4_u64le(ch + 104u);
      const uint64_t b_stride = v4_u64le(ch + 112u);
      const uint64_t la0 = v4_u64le(ch + 120u);
      const uint64_t la1 = v4_u64le(ch + 128u);
      const uint64_t lb0 = v4_u64le(ch + 136u);
      const uint64_t lb1 = v4_u64le(ch + 144u);
      const uint64_t fg = v4_u64le(ch + 152u);
      const uint64_t a_sk = v4_u64le(ch + 160u);
      const uint64_t a_sl = v4_u64le(ch + 168u);
      const uint64_t b_sk = v4_u64le(ch + 176u);
      const uint64_t b_sl = v4_u64le(ch + 184u);

      const uint64_t a_row = 2u * m;
      const uint64_t b_row = 2u * n;
      if (fg > 1u || a_sk > 1u || b_sk > 1u || a_sl >= ns || b_sl >= ns) {
        return v4_fail(out_reason,
                       CN_V4_REJ_INVALID_FIRST_GROUP_OR_SOURCE_LOCK_REFERENCE,
                       CN_ERR_ABI);
      }
      if (!slice_k || slice_k > 32u || slice_k > k ||
          slice_k * a_row > 1024u || slice_k * b_row > 1024u ||
          slice_k * (a_row + b_row) > 2048u || a_view >= nv || b_view >= nv) {
        return v4_fail(out_reason,
                       CN_V4_REJ_VIEW_OUTSIDE_FRAME_OR_OVERLAPS_STACK,
                       CN_ERR_RANGE);
      }
      const uint8_t* va = views + (size_t)a_view * kView * 8u;
      const uint8_t* vb = views + (size_t)b_view * kView * 8u;
      if (v4_u64le(va + 32u) != 1u || v4_u64le(vb + 32u) != 1u) {
        return v4_fail(out_reason,
                       CN_V4_REJ_VIEW_OUTSIDE_FRAME_OR_OVERLAPS_STACK,
                       CN_ERR_ABI);
      }
      if (a_off > UINT32_MAX || b_off > UINT32_MAX || a_stride > UINT32_MAX ||
          b_stride > UINT32_MAX || a_stride < a_row || b_stride < b_row ||
          ((a_off | b_off | a_stride | b_stride) & 1u) != 0u) {
        return v4_fail(out_reason,
                       CN_V4_REJ_VIEW_OUTSIDE_FRAME_OR_OVERLAPS_STACK,
                       CN_ERR_RANGE);
      }
      const uint64_t va_len = v4_u64le(va + 8u);
      const uint64_t vb_len = v4_u64le(vb + 8u);
      if (a_off > va_len || a_row > va_len - a_off ||
          (k > 1u && (k - 1u) > (va_len - a_off - a_row) / a_stride) ||
          b_off > vb_len || b_row > vb_len - b_off ||
          (k > 1u && (k - 1u) > (vb_len - b_off - b_row) / b_stride)) {
        return v4_fail(out_reason,
                       CN_V4_REJ_VIEW_OUTSIDE_FRAME_OR_OVERLAPS_STACK,
                       CN_ERR_RANGE);
      }
      const uint64_t va_pc0 = v4_u64le(va + 16u);
      const uint64_t va_pc1 = v4_u64le(va + 24u);
      const uint64_t vb_pc0 = v4_u64le(vb + 16u);
      const uint64_t vb_pc1 = v4_u64le(vb + 24u);
      if (la0 >= la1 || lb0 >= lb1 || ((la0 | la1 | lb0 | lb1) & 3u) != 0u ||
          la0 < va_pc0 || la1 > va_pc1 || lb0 < vb_pc0 || lb1 > vb_pc1) {
        return v4_fail(out_reason, CN_V4_REJ_MISALIGNED_OR_OUT_OF_TEXT_PC_RANGE,
                       CN_ERR_RANGE);
      }
      if (v4_overlaps(la0, la1, lb0, lb1)) {
        return v4_fail(out_reason,
                       CN_V4_REJ_INVALID_FIRST_GROUP_OR_SOURCE_LOCK_REFERENCE,
                       CN_ERR_ABI);
      }

      const uint64_t a_base = v4_u64le(va) + a_off;
      const uint64_t b_base = v4_u64le(vb) + b_off;
      const uint64_t a_span = (k - 1u) * a_stride + a_row;
      const uint64_t b_span = (k - 1u) * b_stride + b_row;
      if (((a_base | b_base) & 1u) != 0u) {
        return v4_fail(out_reason,
                       CN_V4_REJ_VIEW_OUTSIDE_FRAME_OR_OVERLAPS_STACK,
                       CN_ERR_RANGE);
      }

      const uint8_t* lka = locks + (size_t)a_sl * kSourceLock * 8u;
      const uint8_t* lkb = locks + (size_t)b_sl * kSourceLock * 8u;
      if (v4_u64le(lka) != a_sk || v4_u64le(lka + 16u) != a_view ||
          (v4_u64le(lka + 48u) & ((uint64_t)1u << c)) == 0u ||
          !v4_span_within(a_base, a_span, v4_u64le(lka + 24u),
                          v4_u64le(lka + 32u)) ||
          v4_u64le(lkb) != b_sk || v4_u64le(lkb + 16u) != b_view ||
          (v4_u64le(lkb + 48u) & ((uint64_t)1u << c)) == 0u ||
          !v4_span_within(b_base, b_span, v4_u64le(lkb + 24u),
                          v4_u64le(lkb + 32u))) {
        return v4_fail(out_reason,
                       CN_V4_REJ_INVALID_FIRST_GROUP_OR_SOURCE_LOCK_REFERENCE,
                       CN_ERR_ABI);
      }
      if (actual_reads[a_sl] > UINT64_MAX - k) {
        return v4_fail(out_reason,
                       CN_V4_REJ_INVALID_FIRST_GROUP_OR_SOURCE_LOCK_REFERENCE,
                       CN_ERR_RANGE);
      }
      actual_cmask[a_sl] |= (uint64_t)1u << c;
      actual_reads[a_sl] += k;
      if (actual_reads[b_sl] > UINT64_MAX - k) {
        return v4_fail(out_reason,
                       CN_V4_REJ_INVALID_FIRST_GROUP_OR_SOURCE_LOCK_REFERENCE,
                       CN_ERR_RANGE);
      }
      actual_cmask[b_sl] |= (uint64_t)1u << c;
      actual_reads[b_sl] += k;

      ch_slice_k[c] = slice_k;
      ch_side[c][0] =
          (struct CnV4Side){la0, la1, a_base, a_stride, a_row, k, a_base + a_span};
      ch_side[c][1] =
          (struct CnV4Side){lb0, lb1, b_base, b_stride, b_row, k, b_base + b_span};

      for (unsigned j = 0u; j < c; ++j) {
        if (!ch_preload[j] || ch_phase[j] != ch_phase[c]) continue;
        const int ordered =
            ((reach[chain_event[c]] & ((uint64_t)1u << chain_event[j])) != 0u) ||
            ((reach[chain_event[j]] & ((uint64_t)1u << chain_event[c])) != 0u);
        if (ordered) continue;
        for (unsigned s0 = 0u; s0 < 2u; ++s0) {
          for (unsigned s1 = 0u; s1 < 2u; ++s1) {
            if (v4_overlaps(ch_side[j][s0].pc0, ch_side[j][s0].pc1,
                            ch_side[c][s1].pc0, ch_side[c][s1].pc1) &&
                v4_strided_overlaps(&ch_side[j][s0], &ch_side[c][s1])) {
              return v4_fail(
                  out_reason,
                  CN_V4_REJ_INVALID_FIRST_GROUP_OR_SOURCE_LOCK_REFERENCE,
                  CN_ERR_ABI);
            }
          }
        }
      }
    }
  }

  for (unsigned sl = 0u; sl < ns; ++sl) {
    const uint8_t* lk = locks + (size_t)sl * kSourceLock * 8u;
    if (actual_cmask[sl] != v4_u64le(lk + 48u) ||
        actual_reads[sl] != v4_u64le(lk + 56u)) {
      return v4_fail(out_reason,
                     CN_V4_REJ_INVALID_FIRST_GROUP_OR_SOURCE_LOCK_REFERENCE,
                     CN_ERR_ABI);
    }
  }

  if (phase_owned != (((uint64_t)1u << n_phases) - 1u)) {
    return v4_fail(out_reason,
                   CN_V4_REJ_INVALID_LAST_USE_PHASE_OR_INCOMPLETE_WAIT_MASK,
                   CN_ERR_ABI);
  }
  if (lu_en == 1u) {
    if (n_phases == 0u || lu_ph != (uint64_t)(n_phases - 1u) ||
        lu_mask == 0u || lu_mask != phase_ev_masks[lu_ph]) {
      return v4_fail(out_reason,
                     CN_V4_REJ_INVALID_LAST_USE_PHASE_OR_INCOMPLETE_WAIT_MASK,
                     CN_ERR_ABI);
    }
  }

  unsigned ch_steps[kMaxChains] = {0};
  uint32_t ch_tk[kMaxChains] = {0};
  const uint64_t min_pc = instances == 1u ? 0u : 4u;
  const size_t n_modes = sizeof(kV4Modes) / sizeof(kV4Modes[0]);

  for (unsigned i = 0u; i < no; ++i) {
    const uint8_t* op = ops + (size_t)i * kOp * 8u;
    const uint64_t c = v4_u64le(op);
    const uint64_t seed = v4_u64le(op + 8u);
    const uint64_t mac = v4_u64le(op + 16u);
    const uint64_t drain = v4_u64le(op + 24u);
    const uint64_t pc0 = v4_u64le(op + 32u);
    const uint64_t pc1 = v4_u64le(op + 40u);
    const uint64_t mtype = v4_u64le(op + 48u);
    const uint64_t vtype = v4_u64le(op + 56u);

    if (c >= nc) {
      return v4_fail(out_reason,
                     CN_V4_REJ_INVALID_MODE_FAMILY_STEP_OR_DISABLED_MODE,
                     CN_ERR_RANGE);
    }
    if (seed > 1u || mac > 1u || drain > 1u || seed + mac + drain != 1u) {
      return v4_fail(out_reason,
                     CN_V4_REJ_INVALID_MODE_FAMILY_STEP_OR_DISABLED_MODE,
                     CN_ERR_ABI);
    }
    if (pc0 < min_pc || pc0 >= pc1 || pc1 > text_bytes ||
        ((pc0 | pc1) & 3u) != 0u) {
      return v4_fail(out_reason, CN_V4_REJ_MISALIGNED_OR_OUT_OF_TEXT_PC_RANGE,
                     CN_ERR_RANGE);
    }

    int mode_ok = 0;
    for (size_t mi = 0u; mi < n_modes; ++mi) {
      if (kV4Modes[mi].tail == ch_tail[c] && kV4Modes[mi].mac == mac &&
          kV4Modes[mi].mtype == mtype && kV4Modes[mi].vtype == vtype) {
        if (mac) {
          if (!kV4Modes[mi].tk || kV4Modes[mi].tk >= 32u) {
            return v4_fail(out_reason,
                           CN_V4_REJ_INVALID_MODE_FAMILY_STEP_OR_DISABLED_MODE,
                           CN_ERR_ABI);
          }
          ch_tk[c] |= (uint32_t)1u << (unsigned)kV4Modes[mi].tk;
        }
        mode_ok = 1;
        break;
      }
    }
    if (!mode_ok) {
      return v4_fail(out_reason,
                     CN_V4_REJ_INVALID_MODE_FAMILY_STEP_OR_DISABLED_MODE,
                     CN_ERR_ABI);
    }

    for (unsigned j = 0u; j < i; ++j) {
      const uint8_t* prev = ops + (size_t)j * kOp * 8u;
      if (memcmp(prev, op, kOp * 8u) == 0) {
        return v4_fail(out_reason,
                       CN_V4_REJ_INVALID_MODE_FAMILY_STEP_OR_DISABLED_MODE,
                       CN_ERR_ABI);
      }
      if (instances == 1u) {
        const uint64_t pc = v4_u64le(prev);
        if (ch_phase[pc] == ch_phase[c] && v4_u64le(prev + 8u) == seed &&
            v4_u64le(prev + 16u) == mac && v4_u64le(prev + 24u) == drain &&
            v4_overlaps(v4_u64le(prev + 32u), v4_u64le(prev + 40u), pc0, pc1)) {
          return v4_fail(out_reason, CN_V4_REJ_OVERLAPPING_N1_PARENT_PC_WINDOWS,
                         CN_ERR_ABI);
        }
      }
    }
    ch_steps[c] |=
        (unsigned)seed | ((unsigned)mac << 1) | ((unsigned)drain << 2);
  }

  for (unsigned c = 0u; c < nc; ++c) {
    if (ch_steps[c] != 7u || !v4_tk_fits(ch_k[c], ch_tk[c])) {
      return v4_fail(out_reason,
                     CN_V4_REJ_INVALID_MODE_FAMILY_STEP_OR_DISABLED_MODE,
                     CN_ERR_ABI);
    }
    if (ch_preload[c]) {
      const uint64_t tail_k = ((ch_k[c] - 1u) % ch_slice_k[c]) + 1u;
      if ((ch_slice_k[c] < ch_k[c] && !v4_tk_fits(ch_slice_k[c], ch_tk[c])) ||
          !v4_tk_fits(tail_k, ch_tk[c])) {
        return v4_fail(out_reason,
                       CN_V4_REJ_INVALID_MODE_FAMILY_STEP_OR_DISABLED_MODE,
                       CN_ERR_ABI);
      }
    }
  }
  return CN_OK;
}

int cn_exec_check_v4_exec_table(const uint8_t* table, size_t bytes,
                                uint64_t text_bytes, unsigned instances,
                                uint32_t* out_reason) {
  enum {
    kHeader = 13u,
    kBinding = 3u,
    kAction = 14u,
    kOp = 8u,
    kView = 6u,
    kChain = 24u,
    kMaxChains = 10u,
  };
  const int base_rc =
      cn_exec_check_v4_table(table, bytes, text_bytes, instances, out_reason);
  if (base_rc != CN_OK) return base_rc;

  const uint64_t nb = v4_u64le(table + 32u);
  const uint64_t na = v4_u64le(table + 40u);
  const uint64_t no = v4_u64le(table + 48u);
  const uint64_t nv = v4_u64le(table + 56u);
  const uint64_t nc = v4_u64le(table + 64u);
  const uint64_t lu_en = v4_u64le(table + 72u);

  if (lu_en != 0u) {
    return v4_fail(out_reason, CN_V4_REJ_UNWIRED_CAPABILITY, CN_ERR_ABI);
  }

  const uint8_t* bindings = table + kHeader * 8u;
  const uint8_t* actions = bindings + (size_t)nb * kBinding * 8u;
  const uint8_t* ops = actions + (size_t)na * kAction * 8u;
  const uint8_t* views = ops + (size_t)no * kOp * 8u;
  const uint8_t* chains = views + (size_t)nv * kView * 8u;

  if (instances == 1u) {
    for (unsigned i = 0u; i < na; ++i) {
      const uint8_t* a = actions + (size_t)i * kAction * 8u;
      if (v4_u64le(a + 24u) != 0u && v4_u64le(a + 88u) != 0u) {
        return v4_fail(out_reason, CN_V4_REJ_UNWIRED_CAPABILITY, CN_ERR_ABI);
      }
    }
  }

  uint64_t ch_tail[kMaxChains] = {0};
  uint64_t phase_seen = 0u;
  for (unsigned c = 0u; c < nc; ++c) {
    const uint8_t* ch = chains + (size_t)c * kChain * 8u;
    const uint64_t ph = v4_u64le(ch);
    const uint64_t preload = v4_u64le(ch + 8u);
    const uint64_t tail = v4_u64le(ch + 16u);
    const uint64_t m = v4_u64le(ch + 24u);
    const uint64_t n = v4_u64le(ch + 32u);
    const uint64_t first_group = v4_u64le(ch + 152u);
    if (preload != 0u && first_group != 0u) {
      return v4_fail(out_reason, CN_V4_REJ_UNWIRED_CAPABILITY, CN_ERR_ABI);
    }
    if (tail ? (m != 12u) : (m != 16u || n != 16u)) {
      return v4_fail(out_reason, CN_V4_REJ_UNWIRED_CAPABILITY, CN_ERR_ABI);
    }
    if (instances == 1u) {
      if ((phase_seen & ((uint64_t)1u << ph)) != 0u) {
        return v4_fail(out_reason, CN_V4_REJ_UNWIRED_CAPABILITY, CN_ERR_ABI);
      }
      phase_seen |= (uint64_t)1u << ph;
    }
    ch_tail[c] = tail;
  }

  const size_t n_modes = sizeof(kV4Modes) / sizeof(kV4Modes[0]);
  for (unsigned i = 0u; i < no; ++i) {
    const uint8_t* op = ops + (size_t)i * kOp * 8u;
    const uint64_t c = v4_u64le(op);
    const uint64_t mac = v4_u64le(op + 16u);
    if (!mac) continue;
    const uint64_t mtype = v4_u64le(op + 48u);
    const uint64_t vtype = v4_u64le(op + 56u);
    for (size_t mi = 0u; mi < n_modes; ++mi) {
      if (kV4Modes[mi].tail == ch_tail[c] && kV4Modes[mi].mac == 1u &&
          kV4Modes[mi].mtype == mtype && kV4Modes[mi].vtype == vtype) {
        if (kV4Modes[mi].tk != 1u && (ch_tail[c] || kV4Modes[mi].tk != 2u)) {
          return v4_fail(out_reason, CN_V4_REJ_UNWIRED_CAPABILITY, CN_ERR_ABI);
        }
        break;
      }
    }
  }
  if (out_reason) *out_reason = CN_V4_REJ_NONE;
  return CN_OK;
}

void cn_v4_store_init(struct CnV4ShadowStore* store) {
  if (!store) return;
  memset(store, 0, sizeof(*store));
}

int cn_v4_store_bind(struct CnV4ShadowStore* store, uint32_t version,
                     unsigned instances, const uint8_t target_sha256[32],
                     const struct CnV4Pin* pins, uint32_t pin_size,
                     uint32_t count) {
  if (!store || !target_sha256 || !pins) {
    if (store) store->last_reject = CN_V4_REJ_WRONG_ABI_VERSION_OR_STRUCT_SIZE;
    return CN_ERR_ARGS;
  }
  if (version != CN_V4_ABI_VERSION) {
    store->last_reject = CN_V4_REJ_MIXED_V1_V2_V3_V4_POLICY_OR_TABLE;
    return CN_ERR_ABI;
  }
  if (pin_size != sizeof(struct CnV4Pin) || instances < 1u || instances > 4u) {
    store->last_reject = CN_V4_REJ_WRONG_ABI_VERSION_OR_STRUCT_SIZE;
    return CN_ERR_ARGS;
  }
  if (count != CN_V4_SLOTS) {
    store->last_reject =
        CN_V4_REJ_PARTIAL_OUT_OF_ORDER_OR_SINGLE_SLOT_CORRUPT_UPLOAD;
    return CN_ERR_ARGS;
  }
  const uint64_t epoch = pins[0].setup.program_epoch;
  if (pins[1].setup.program_epoch != epoch) {
    store->last_reject =
        CN_V4_REJ_PARTIAL_OUT_OF_ORDER_OR_SINGLE_SLOT_CORRUPT_UPLOAD;
    return CN_ERR_ABI;
  }
  for (uint32_t i = 0u; i < CN_V4_SLOTS; ++i) {
    const struct CnV4Pin* p = &pins[i];
    const struct CnProgramSetup* s = &p->setup;
    if (p->reserved0 != 0u || p->reserved1 != 0u) {
      store->last_reject = CN_V4_REJ_WRONG_ABI_VERSION_OR_STRUCT_SIZE;
      return CN_ERR_ARGS;
    }
    if (p->table_version != CN_V4_ABI_VERSION) {
      store->last_reject = CN_V4_REJ_MIXED_V1_V2_V3_V4_POLICY_OR_TABLE;
      return CN_ERR_ABI;
    }
    if (p->table_bytes > CN_V4_TABLE_MAX_BYTES) {
      store->last_reject =
          CN_V4_REJ_TABLE_EXCEEDS_12008_BYTES_OR_1501_WORDS_OR_COUNT_CAP;
      return CN_ERR_RANGE;
    }
    if (p->table_bytes < CN_V4_TABLE_MIN_BYTES || (p->table_bytes & 7u) != 0u) {
      store->last_reject = CN_V4_REJ_TRUNCATED_OR_TRAILING_TABLE_BYTES;
      return CN_ERR_RANGE;
    }
    if (s->program_id != (uint64_t)(i + 1u) ||
        s->slot_address != (uint64_t)(4096u * i)) {
      store->last_reject =
          CN_V4_REJ_PARTIAL_OUT_OF_ORDER_OR_SINGLE_SLOT_CORRUPT_UPLOAD;
      return CN_ERR_ABI;
    }
    if (s->text_base != s->slot_address) {
      store->last_reject = CN_V4_REJ_PLACEMENT_OR_TEXT_SHA256_MISMATCH;
      return CN_ERR_ABI;
    }
    if (s->text_bytes < 4u || s->text_bytes > CN_V4_SLOT_TEXT_MAX) {
      store->last_reject = CN_V4_REJ_TEXT_EXCEEDS_4096_SLOT_BYTES;
      return CN_ERR_RANGE;
    }
    if (((s->text_bytes | s->entry_pc) & 3u) != 0u ||
        s->entry_pc < s->text_base ||
        s->entry_pc - s->text_base >= s->text_bytes) {
      store->last_reject = CN_V4_REJ_MISALIGNED_OR_OUT_OF_TEXT_PC_RANGE;
      return CN_ERR_RANGE;
    }
  }
  store->instances = instances;
  store->bound_epoch = epoch;
  memcpy(store->bound_target_sha256, target_sha256, 32u);
  memcpy(store->bound_pins, pins, sizeof(store->bound_pins));
  store->bound = 1u;
  store->last_reject = CN_V4_REJ_NONE;
  return CN_OK;
}

int cn_v4_store_attach(struct CnV4ShadowStore* store, uint32_t version,
                       const struct CnV4Upload* rows, uint32_t row_size,
                       uint32_t count) {
  if (!store || !rows) {
    if (store) store->last_reject = CN_V4_REJ_WRONG_ABI_VERSION_OR_STRUCT_SIZE;
    return CN_ERR_ARGS;
  }
  if (!store->bound) {
    store->last_reject = CN_V4_REJ_UNCOUNTED_OR_DUPLICATE_SLOT_IDENTITY;
    return CN_ERR_STATE;
  }
  if (version != CN_V4_ABI_VERSION) {
    store->last_reject = CN_V4_REJ_MIXED_V1_V2_V3_V4_POLICY_OR_TABLE;
    return CN_ERR_ABI;
  }
  if (row_size != sizeof(struct CnV4Upload)) {
    store->last_reject = CN_V4_REJ_WRONG_ABI_VERSION_OR_STRUCT_SIZE;
    return CN_ERR_ARGS;
  }
  if (count != CN_V4_SLOTS) {
    store->last_reject =
        CN_V4_REJ_PARTIAL_OUT_OF_ORDER_OR_SINGLE_SLOT_CORRUPT_UPLOAD;
    return CN_ERR_ARGS;
  }

  uint8_t tmp_tables[CN_V4_SLOTS][CN_V4_TABLE_MAX_BYTES];
  for (uint32_t i = 0u; i < CN_V4_SLOTS; ++i) {
    const struct CnV4Upload* r = &rows[i];
    const struct CnV4Pin* pin = &store->bound_pins[i];
    if (r->reserved0 != 0u || r->reserved1 != 0u) {
      store->last_reject = CN_V4_REJ_WRONG_ABI_VERSION_OR_STRUCT_SIZE;
      return CN_ERR_ARGS;
    }
    if (r->table_version != CN_V4_ABI_VERSION) {
      store->last_reject = CN_V4_REJ_MIXED_V1_V2_V3_V4_POLICY_OR_TABLE;
      return CN_ERR_ABI;
    }
    if (!r->table) {
      store->last_reject =
          CN_V4_REJ_PARTIAL_OUT_OF_ORDER_OR_SINGLE_SLOT_CORRUPT_UPLOAD;
      return CN_ERR_ARGS;
    }
    if (r->table_bytes > CN_V4_TABLE_MAX_BYTES) {
      store->last_reject =
          CN_V4_REJ_TABLE_EXCEEDS_12008_BYTES_OR_1501_WORDS_OR_COUNT_CAP;
      return CN_ERR_RANGE;
    }
    if (r->table_bytes != pin->table_bytes) {
      store->last_reject = CN_V4_REJ_TRUNCATED_OR_TRAILING_TABLE_BYTES;
      return CN_ERR_RANGE;
    }
    if (memcmp(pin->progress_sha256, r->progress_sha256, 32u) != 0) {
      store->last_reject =
          CN_V4_REJ_PARTIAL_OUT_OF_ORDER_OR_SINGLE_SLOT_CORRUPT_UPLOAD;
      return CN_ERR_ABI;
    }
    memcpy(tmp_tables[i], r->table, r->table_bytes);
    uint8_t digest[32];
    cn_sha256(tmp_tables[i], r->table_bytes, digest);
    if (memcmp(pin->table_sha256, digest, 32u) != 0) {
      store->last_reject =
          CN_V4_REJ_PARTIAL_OUT_OF_ORDER_OR_SINGLE_SLOT_CORRUPT_UPLOAD;
      return CN_ERR_ABI;
    }
    uint32_t reason = CN_V4_REJ_NONE;
    const int rc = cn_exec_check_v4_table(
        tmp_tables[i], r->table_bytes, pin->setup.text_bytes, store->instances,
        &reason);
    if (rc != CN_OK) {
      store->last_reject = reason;
      return rc;
    }
  }

  /* Atomic publication: both slots validated completely before mutating live. */
  for (uint32_t i = 0u; i < CN_V4_SLOTS; ++i) {
    memcpy(store->live_tables[i], tmp_tables[i],
           store->bound_pins[i].table_bytes);
    store->live_pins[i] = store->bound_pins[i];
  }
  memcpy(store->live_target_sha256, store->bound_target_sha256, 32u);
  store->live_epoch = store->bound_epoch;
  store->attached = 1u;
  store->last_reject = CN_V4_REJ_NONE;
  return CN_OK;
}

int cn_v4_store_read(const struct CnV4ShadowStore* store, uint32_t version,
                     uint32_t slot, uint8_t* out, uint32_t bytes) {
  if (!store || !out || slot >= CN_V4_SLOTS) return CN_ERR_ARGS;
  if (version != CN_V4_ABI_VERSION) return CN_ERR_ABI;
  if (!store->attached) return CN_ERR_STATE;
  if (bytes != store->live_pins[slot].table_bytes) return CN_ERR_RANGE;
  memcpy(out, store->live_tables[slot], bytes);
  return CN_OK;
}

uint32_t cn_v4_store_last_reject(const struct CnV4ShadowStore* store) {
  return store ? store->last_reject : CN_V4_REJ_WRONG_ABI_VERSION_OR_STRUCT_SIZE;
}

uint32_t cn_v4_store_attached(const struct CnV4ShadowStore* store) {
  return store ? store->attached : 0u;
}

uint64_t cn_v4_store_live_epoch(const struct CnV4ShadowStore* store) {
  return store ? store->live_epoch : 0u;
}

uint64_t cn_v4_store_retirements(const struct CnV4ShadowStore* store) {
  return store ? store->retirements : 0u;
}
