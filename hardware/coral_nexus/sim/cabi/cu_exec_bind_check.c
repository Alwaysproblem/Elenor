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

#ifdef CN_CU_R5_STAGE
#include "cn_r5_stage.h"

static int r5_fits(uint64_t base, uint64_t len, uint64_t limit) {
  return len != 0u && base <= limit && len <= limit - base;
}

static int r5_overlaps(uint64_t a0, uint64_t a1, uint64_t b0, uint64_t b1) {
  return a0 < b1 && b0 < a1;
}

struct CnR5Side {
  uint64_t pc0, pc1, base, stride, row, k, end;
};

static int r5_strided_overlaps(const struct CnR5Side* x,
                               const struct CnR5Side* y) {
  if (!r5_overlaps(x->base, x->end, y->base, y->end)) return 0;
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
    if (r5_overlaps(a0, a1, b0, b1)) return 1;
    if (a1 <= b0) {
      ++rx;
    } else {
      ++ry;
    }
  }
  return 0;
}

static int r5_tk_fits(uint64_t len, uint32_t tk_mask) {
  // R5 admits only single and paired K steps. No padding is implicit.
  return (tk_mask & (1u << 1)) || ((tk_mask & (1u << 2)) && !(len & 1u));
}

static int r5_check_table(const uint8_t* table, size_t bytes,
                          uint64_t text_bytes, unsigned instances,
                          int exec_only) {
  enum {
    kHeader = 9u,
    kBinding = 3u,
    kAction = 14u,
    kOp = 8u,
    kView = 6u,
    kChain = 19u,
    kSlots = 32u,
    kMaxChains = 10u,
    kBanks = 2u,
    kSlotBytes = 4096u,
    kFrameLimit = 31744u,
  };
  if (!table || instances < 1u || instances > 4u) return CN_ERR_ARGS;
  if (text_bytes < 4u || text_bytes > kSlotBytes || (text_bytes & 3u))
    return CN_ERR_RANGE;
  if (bytes < kHeader * 8u || bytes > CN_R5_TABLE_MAX || (bytes & 7u))
    return CN_ERR_RANGE;

  const uint64_t frame = u64le(table);
  const uint64_t low = u64le(table + 8u);
  const uint64_t top = u64le(table + 16u);
  const uint64_t pairs = u64le(table + 24u);
  const uint64_t nb = u64le(table + 32u);
  const uint64_t na = u64le(table + 40u);
  const uint64_t no = u64le(table + 48u);
  const uint64_t nv = u64le(table + 56u);
  const uint64_t nc = u64le(table + 64u);
  const uint64_t task_limit = instances <= 2u ? 1u : 2u;

  if (!frame || frame > kFrameLimit || low > top || top > frame ||
      (top & 15u) || (low == top && top != 0u) || pairs > task_limit || !nb ||
      nb > kSlots || nb > na || na > kSlots || !nv || nv > kSlots ||
      no > kSlots || nc > kMaxChains)
    return CN_ERR_RANGE;
  if (pairs == 0u) {
    if (nc != 0u || no != 0u) return CN_ERR_ABI;
  } else {
    if (nc == 0u || 3u * nc > no || nb + 1u + nc > na) return CN_ERR_ABI;
  }
  const uint64_t words = kHeader + kBinding * nb + kAction * na + kOp * no +
                         kView * nv + kChain * nc;
  if (bytes != (size_t)words * 8u) return CN_ERR_RANGE;

  const uint8_t* bindings = table + kHeader * 8u;
  const uint8_t* actions = bindings + (size_t)nb * kBinding * 8u;
  const uint8_t* ops = actions + (size_t)na * kAction * 8u;
  const uint8_t* views = ops + (size_t)no * kOp * 8u;
  const uint8_t* chains = views + (size_t)nv * kView * 8u;

  for (unsigned i = 0u; i < nb; ++i) {
    const uint8_t* b = bindings + (size_t)i * kBinding * 8u;
    const uint64_t r = u64le(b);
    const uint64_t w = u64le(b + 8u);
    const uint64_t n = u64le(b + 16u);
    if (r > 1u || w > 1u || (r | w) == 0u) return CN_ERR_ABI;
    if (!n || n > ((uint64_t)1u << 32)) return CN_ERR_RANGE;
  }

  for (unsigned i = 0u; i < nv; ++i) {
    const uint8_t* v = views + (size_t)i * kView * 8u;
    const uint64_t off = u64le(v);
    const uint64_t len = u64le(v + 8u);
    const uint64_t pc0 = u64le(v + 16u);
    const uint64_t pc1 = u64le(v + 24u);
    const uint64_t rd = u64le(v + 32u);
    const uint64_t wr = u64le(v + 40u);
    if (rd > 1u || wr > 1u || (rd | wr) == 0u) return CN_ERR_ABI;
    if (off > UINT32_MAX || len > UINT32_MAX || !r5_fits(off, len, frame))
      return CN_ERR_RANGE;
    if (low < top && r5_overlaps(off, off + len, low, top)) return CN_ERR_RANGE;
    if (pc0 >= pc1 || pc1 > text_bytes || ((pc0 | pc1) & 3u))
      return CN_ERR_RANGE;
    for (unsigned j = 0u; j < i; ++j) {
      if (!memcmp(views + (size_t)j * kView * 8u, v, kView * 8u))
        return CN_ERR_ABI;
    }
  }

  uint64_t deps[kSlots] = {0};
  uint64_t reach[kSlots] = {0};
  uint64_t produced = 0u;
  uint64_t used_bindings = 0u;
  unsigned phase_event[kSlots] = {0};
  uint64_t phase_inst[kSlots] = {0};
  unsigned n_phases = 0u;
  unsigned chain_event[kMaxChains] = {0};
  uint64_t chain_slot[kMaxChains] = {0};
  unsigned n_chains = 0u;

  for (unsigned i = 0u; i < na; ++i) {
    const uint8_t* a = actions + (size_t)i * kAction * 8u;
    const uint64_t in = u64le(a);
    const uint64_t out = u64le(a + 8u);
    const uint64_t phase = u64le(a + 16u);
    const uint64_t chain = u64le(a + 24u);
    const uint64_t dyn = u64le(a + 32u);
    const uint64_t b = u64le(a + 40u);
    const uint64_t ext = u64le(a + 48u);
    const uint64_t loc = u64le(a + 56u);
    const uint64_t len = u64le(a + 64u);
    const uint64_t inst = u64le(a + 72u);
    const uint64_t slot = u64le(a + 80u);
    const uint64_t bank = u64le(a + 88u);
    const uint64_t ev = u64le(a + 96u);
    const uint64_t after = u64le(a + 104u);

    if (in > 1u || out > 1u || phase > 1u || chain > 1u || dyn > 1u ||
        in + out + phase + chain != 1u)
      return CN_ERR_ABI;
    if (ev >= na) return CN_ERR_RANGE;
    if ((produced & ((uint64_t)1u << ev)) || (after >> na) != 0u)
      return CN_ERR_ABI;
    produced |= (uint64_t)1u << ev;
    deps[ev] = after;

    if (in || out) {
      if (inst || slot || bank) return CN_ERR_ABI;
      if (b >= nb || ext > UINT32_MAX || loc > UINT32_MAX || len > UINT32_MAX ||
          ((ext | loc | len) & 1u) || !r5_fits(loc, len, frame))
        return CN_ERR_RANGE;
      if (low < top && r5_overlaps(loc, loc + len, low, top))
        return CN_ERR_RANGE;
      const uint8_t* brow = bindings + (size_t)b * kBinding * 8u;
      if (!u64le(brow + (in ? 0u : 8u))) return CN_ERR_ABI;
      if (!r5_fits(ext, len, u64le(brow + 16u))) return CN_ERR_RANGE;

      int view_ok = 0;
      for (unsigned vi = 0u; vi < nv; ++vi) {
        const uint8_t* v = views + (size_t)vi * kView * 8u;
        if (!u64le(v + (in ? 40u : 32u))) continue;
        const uint64_t voff = u64le(v);
        const uint64_t vlen = u64le(v + 8u);
        if (!dyn) {
          if (voff <= loc && loc + len <= voff + vlen) {
            view_ok = 1;
            break;
          }
        } else {
          const uint64_t lo = loc > voff ? loc : voff;
          const uint64_t hi =
              (loc + len) < (voff + vlen) ? (loc + len) : (voff + vlen);
          const uint64_t lo_a = (lo + 1u) & ~(uint64_t)1u;
          const uint64_t hi_a = hi & ~(uint64_t)1u;
          if (lo < hi && lo_a < hi_a && hi_a - lo_a >= 2u) {
            view_ok = 1;
            break;
          }
        }
      }
      if (!view_ok) return CN_ERR_ABI;
      used_bindings |= (uint64_t)1u << b;
    } else if (phase) {
      if (pairs == 0u || dyn || b || ext || loc || len || slot || bank)
        return CN_ERR_ABI;
      if (!inst || inst > pairs) return CN_ERR_RANGE;
      phase_event[n_phases] = (unsigned)ev;
      phase_inst[n_phases] = inst;
      ++n_phases;
    } else {
      if (pairs == 0u || dyn || b || ext || loc || len || inst)
        return CN_ERR_ABI;
      if (slot >= pairs || bank >= kBanks || n_chains >= nc)
        return CN_ERR_RANGE;
      chain_event[n_chains] = (unsigned)ev;
      chain_slot[n_chains] = slot;
      ++n_chains;
    }
  }

  if (used_bindings != (((uint64_t)1u << nb) - 1u) || n_chains != nc ||
      (pairs > 0u && n_phases == 0u) || (pairs == 0u && n_phases != 0u))
    return CN_ERR_ABI;

  uint64_t done = 0u;
  while (done != produced) {
    const uint64_t before = done;
    for (unsigned e = 0u; e < na; ++e) {
      if ((done & ((uint64_t)1u << e)) || (deps[e] & ~done)) continue;
      uint64_t r = deps[e];
      for (unsigned p = 0u; p < na; ++p) {
        if (deps[e] & ((uint64_t)1u << p)) r |= reach[p];
      }
      reach[e] = r;
      done |= (uint64_t)1u << e;
    }
    if (before == done) return CN_ERR_ABI;
  }

  uint64_t phase_owned = 0u;
  unsigned ch_phase[kMaxChains] = {0};
  uint64_t ch_tail[kMaxChains] = {0};
  uint64_t ch_preload[kMaxChains] = {0};
  uint64_t ch_k[kMaxChains] = {0};
  uint64_t ch_slice_k[kMaxChains] = {0};
  struct CnR5Side ch_side[kMaxChains][2];
  memset(ch_side, 0, sizeof(ch_side));

  for (unsigned c = 0u; c < nc; ++c) {
    const uint8_t* ch = chains + (size_t)c * kChain * 8u;
    const uint64_t ph = u64le(ch);
    const uint64_t preload = u64le(ch + 8u);
    const uint64_t tail = u64le(ch + 16u);
    const uint64_t m = u64le(ch + 24u);
    const uint64_t n = u64le(ch + 32u);
    const uint64_t k = u64le(ch + 40u);
    const uint64_t m_mask = u64le(ch + 48u);
    const uint64_t n_mask = u64le(ch + 56u);
    const uint64_t slice_k = u64le(ch + 64u);
    const uint64_t a_view = u64le(ch + 72u);
    const uint64_t b_view = u64le(ch + 80u);
    const uint64_t a_off = u64le(ch + 88u);
    const uint64_t b_off = u64le(ch + 96u);
    const uint64_t a_stride = u64le(ch + 104u);
    const uint64_t b_stride = u64le(ch + 112u);
    const uint64_t la0 = u64le(ch + 120u);
    const uint64_t la1 = u64le(ch + 128u);
    const uint64_t lb0 = u64le(ch + 136u);
    const uint64_t lb1 = u64le(ch + 144u);

    if (ph >= n_phases || chain_slot[c] >= phase_inst[ph]) return CN_ERR_RANGE;
    if (!(reach[chain_event[c]] & ((uint64_t)1u << phase_event[ph])))
      return CN_ERR_ABI;
    phase_owned |= (uint64_t)1u << ph;
    if (preload > 1u || tail > 1u) return CN_ERR_ABI;
    if (exec_only && (preload || (tail ? (m != 12u) : (m != 16u || n != 16u))))
      return CN_ERR_ABI;

    const uint64_t tm_max = tail ? 12u : 16u;
    if (!m || m > tm_max || !n || n > 16u || !k || k > UINT32_MAX)
      return CN_ERR_RANGE;
    if (m_mask != (((uint64_t)1u << m) - 1u) ||
        n_mask != (((uint64_t)1u << n) - 1u))
      return CN_ERR_ABI;

    ch_phase[c] = (unsigned)ph;
    ch_tail[c] = tail;
    ch_preload[c] = preload;
    ch_k[c] = k;
    ch_slice_k[c] = slice_k;

    if (!preload) {
      for (unsigned w = 8u; w < kChain; ++w) {
        if (u64le(ch + w * 8u) != 0u) return CN_ERR_ABI;
      }
    } else {
      const uint64_t a_row = 2u * m;
      const uint64_t b_row = 2u * n;
      if (!slice_k || slice_k > 32u || slice_k > k || slice_k * a_row > 1024u ||
          slice_k * b_row > 1024u || a_view >= nv || b_view >= nv)
        return CN_ERR_RANGE;
      const uint8_t* va = views + (size_t)a_view * kView * 8u;
      const uint8_t* vb = views + (size_t)b_view * kView * 8u;
      if (!u64le(va + 32u) || !u64le(vb + 32u)) return CN_ERR_ABI;
      if (a_off > UINT32_MAX || b_off > UINT32_MAX || a_stride > UINT32_MAX ||
          b_stride > UINT32_MAX || a_stride < a_row || b_stride < b_row ||
          ((a_off | b_off | a_stride | b_stride) & 1u))
        return CN_ERR_RANGE;
      const uint64_t va_len = u64le(va + 8u);
      const uint64_t vb_len = u64le(vb + 8u);
      if (a_off > va_len || a_row > va_len - a_off ||
          (k > 1u && (k - 1u) > (va_len - a_off - a_row) / a_stride) ||
          b_off > vb_len || b_row > vb_len - b_off ||
          (k > 1u && (k - 1u) > (vb_len - b_off - b_row) / b_stride))
        return CN_ERR_RANGE;
      const uint64_t va_pc0 = u64le(va + 16u);
      const uint64_t va_pc1 = u64le(va + 24u);
      const uint64_t vb_pc0 = u64le(vb + 16u);
      const uint64_t vb_pc1 = u64le(vb + 24u);
      if (la0 >= la1 || lb0 >= lb1 || ((la0 | la1 | lb0 | lb1) & 3u) ||
          la0 < va_pc0 || la1 > va_pc1 || lb0 < vb_pc0 || lb1 > vb_pc1)
        return CN_ERR_RANGE;
      if (r5_overlaps(la0, la1, lb0, lb1)) return CN_ERR_ABI;

      const uint64_t a_base = u64le(va) + a_off;
      const uint64_t b_base = u64le(vb) + b_off;
      if ((a_base | b_base) & 1u) return CN_ERR_RANGE;
      ch_side[c][0] = (struct CnR5Side){
          la0,
          la1,
          a_base,
          a_stride,
          a_row,
          k,
          a_base + (k - 1u) * a_stride + a_row,
      };
      ch_side[c][1] = (struct CnR5Side){
          lb0,
          lb1,
          b_base,
          b_stride,
          b_row,
          k,
          b_base + (k - 1u) * b_stride + b_row,
      };

      for (unsigned j = 0u; j < c; ++j) {
        if (!ch_preload[j] || ch_phase[j] != ch_phase[c]) continue;
        const int ordered =
            ((reach[chain_event[c]] & ((uint64_t)1u << chain_event[j])) !=
             0u) ||
            ((reach[chain_event[j]] & ((uint64_t)1u << chain_event[c])) != 0u);
        if (ordered) continue;
        for (unsigned s0 = 0u; s0 < 2u; ++s0) {
          for (unsigned s1 = 0u; s1 < 2u; ++s1) {
            if (r5_overlaps(ch_side[j][s0].pc0, ch_side[j][s0].pc1,
                            ch_side[c][s1].pc0, ch_side[c][s1].pc1) &&
                r5_strided_overlaps(&ch_side[j][s0], &ch_side[c][s1]))
              return CN_ERR_ABI;
          }
        }
      }
    }
  }

  if (phase_owned != (((uint64_t)1u << n_phases) - 1u)) return CN_ERR_ABI;

  unsigned ch_steps[kMaxChains] = {0};
  uint32_t ch_tk[kMaxChains] = {0};
  const uint64_t min_pc = instances == 1u ? 0u : 4u;
  const size_t n_modes = sizeof(kR5Modes) / sizeof(kR5Modes[0]);

  for (unsigned i = 0u; i < no; ++i) {
    const uint8_t* op = ops + (size_t)i * kOp * 8u;
    const uint64_t c = u64le(op);
    const uint64_t seed = u64le(op + 8u);
    const uint64_t mac = u64le(op + 16u);
    const uint64_t drain = u64le(op + 24u);
    const uint64_t pc0 = u64le(op + 32u);
    const uint64_t pc1 = u64le(op + 40u);
    const uint64_t mtype = u64le(op + 48u);
    const uint64_t vtype = u64le(op + 56u);

    if (c >= nc) return CN_ERR_RANGE;
    if (seed > 1u || mac > 1u || drain > 1u || seed + mac + drain != 1u)
      return CN_ERR_ABI;
    if (pc0 < min_pc || pc0 >= pc1 || pc1 > text_bytes || ((pc0 | pc1) & 3u))
      return CN_ERR_RANGE;

    int mode_ok = 0;
    for (size_t mi = 0u; mi < n_modes; ++mi) {
      if (kR5Modes[mi].tail == ch_tail[c] && kR5Modes[mi].mac == mac &&
          kR5Modes[mi].mtype == mtype && kR5Modes[mi].vtype == vtype) {
        if (mac) {
          if (!kR5Modes[mi].tk || kR5Modes[mi].tk >= 32u) return CN_ERR_ABI;
          if (exec_only &&
              (kR5Modes[mi].tk != 1u && (ch_tail[c] || kR5Modes[mi].tk != 2u)))
            return CN_ERR_ABI;
          ch_tk[c] |= 1u << (unsigned)kR5Modes[mi].tk;
        }
        mode_ok = 1;
        break;
      }
    }
    if (!mode_ok) return CN_ERR_ABI;

    for (unsigned j = 0u; j < i; ++j) {
      const uint8_t* prev = ops + (size_t)j * kOp * 8u;
      if (!memcmp(prev, op, kOp * 8u)) return CN_ERR_ABI;
      if (instances == 1u) {
        const uint64_t pc = u64le(prev);
        if (ch_phase[pc] == ch_phase[c] && u64le(prev + 8u) == seed &&
            u64le(prev + 16u) == mac && u64le(prev + 24u) == drain &&
            r5_overlaps(u64le(prev + 32u), u64le(prev + 40u), pc0, pc1))
          return CN_ERR_ABI;
      }
    }
    ch_steps[c] |=
        (unsigned)seed | ((unsigned)mac << 1) | ((unsigned)drain << 2);
  }

  for (unsigned c = 0u; c < nc; ++c) {
    if (ch_steps[c] != 7u || !r5_tk_fits(ch_k[c], ch_tk[c])) return CN_ERR_ABI;
    if (ch_preload[c]) {
      const uint64_t tail_k = ((ch_k[c] - 1u) % ch_slice_k[c]) + 1u;
      if ((ch_slice_k[c] < ch_k[c] && !r5_tk_fits(ch_slice_k[c], ch_tk[c])) ||
          !r5_tk_fits(tail_k, ch_tk[c]))
        return CN_ERR_ABI;
    }
  }
  return CN_OK;
}

int cn_exec_check_r5_table(const uint8_t* table, size_t bytes,
                           uint64_t text_bytes, unsigned instances) {
  return r5_check_table(table, bytes, text_bytes, instances, 0);
}

int cn_exec_check_r5_exec_table(const uint8_t* table, size_t bytes,
                                uint64_t text_bytes, unsigned instances) {
  return r5_check_table(table, bytes, text_bytes, instances, 1);
}
#endif
