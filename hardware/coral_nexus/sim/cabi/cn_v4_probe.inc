// V4-08: §6 strictly read-only P1 observation side-stream provider (cn_cu_v4_probe/v1).
//
// Included inside cn_abi.cc strictly under #if defined(CN_CU_V4_EXEC), after cn_cu_probe.inc.
// Emits 5 independently bounded side-streams inside <probe_dir>:
//   0: w4_payload.jsonl   (cn_cu_v4_w4_payload/v1)
//   1: w1_budget.jsonl    (cn_cu_v4_w1_budget/v1)
//   2: stall_and_am.jsonl (cn_cu_v4_stall_and_am/v1)
//   3: uce_issue.jsonl    (cn_cu_v4_uce_issue/v1)
//   4: mfe_w6.jsonl       (cn_cu_v4_mfe_w6/v1)
//
// Zero DUT writes, zero clocks, zero ready/arbitration perturbation. A saturated
// or failed stream stops writing without backpressuring the DUT or other streams.
// Define CN_V4_PROBE_FRAMING_ONLY to unit-test the exact pure bounded framing logic.

#include <cstdint>
#include <cstdio>
#include <cstring>
#include <sstream>
#include <string>

struct V4ProbeStream {
  FILE* file = nullptr;
  const char* name = nullptr;
  const char* schema = nullptr;
  std::string run;
  std::string request_digest;
  uint64_t max_edges = 0;
  uint64_t max_records = 0;
  uint64_t max_row_bytes = 0;
  uint64_t remaining_bytes = 0;
  uint64_t count = 0;
  bool overflow = false;
  bool io_error = false;
};

namespace {

constexpr uint32_t kV4ProbeStreamCount = 5u;

constexpr const char* kV4StreamNames[kV4ProbeStreamCount] = {
    "w4_payload", "w1_budget", "stall_and_am", "uce_issue", "mfe_w6",
};

constexpr const char* kV4StreamSchemas[kV4ProbeStreamCount] = {
    "cn_cu_v4_w4_payload/v1",
    "cn_cu_v4_w1_budget/v1",
    "cn_cu_v4_stall_and_am/v1",
    "cn_cu_v4_uce_issue/v1",
    "cn_cu_v4_mfe_w6/v1",
};

constexpr const char* kV4StallNames[10] = {
    "no_parent", "missing_row", "am_seed", "issue", "rs_rob",
    "return",    "vrf_lsu",     "bank",    "mfe",   "credit",
};

std::string v4_hex_u64(uint64_t v) {
  char buf[24];
  std::snprintf(buf, sizeof(buf), "0x%llx", (unsigned long long)v);
  return std::string(buf);
}

std::string v4_hex_u32(uint32_t v) {
  char buf[16];
  std::snprintf(buf, sizeof(buf), "0x%x", (unsigned)v);
  return std::string(buf);
}

std::string v4_hex_bytes_u32_le(const uint32_t* words, size_t nwords) {
  static constexpr char kHex[] = "0123456789abcdef";
  std::string out;
  out.reserve(nwords * 8u);
  for (size_t w = 0; w < nwords; ++w) {
    uint32_t v = words[w];
    for (unsigned b = 0; b < 4u; ++b) {
      uint8_t byte = static_cast<uint8_t>((v >> (8u * b)) & 0xffu);
      out.push_back(kHex[byte >> 4]);
      out.push_back(kHex[byte & 0x0fu]);
    }
  }
  return out;
}

// 32-bit saturating edge bound (2^32-1 accepted when max_edges >= 2^32; 2^32 overflows).
// Guards max_records >= count before subtraction.
bool v4_stream_edge_open(const V4ProbeStream& s, uint64_t edge, uint64_t rows) {
  if (s.io_error || s.overflow) return false;
  if (edge > UINT32_MAX || edge >= s.max_edges) return false;
  if (s.count > s.max_records) return false;
  return rows <= (s.max_records - s.count);
}

bool v4_stream_write_row(V4ProbeStream& s, const std::string& line) {
  if (s.io_error || s.overflow) return false;
  if (s.count >= s.max_records || line.size() > s.max_row_bytes ||
      line.size() > s.remaining_bytes) {
    s.overflow = true;
    return false;
  }
  if (std::fwrite(line.data(), 1, line.size(), s.file) != line.size() ||
      std::fputc('\n', s.file) == EOF) {
    s.io_error = true;
    return false;
  }
  s.count += 1u;
  s.remaining_bytes -= line.size();
  return true;
}

bool v4_stream_finish(V4ProbeStream& s, uint64_t last_edge) {
  if (s.file == nullptr) return true;
  if (last_edge > UINT32_MAX || last_edge >= s.max_edges) {
    s.overflow = true;
  }
  const bool complete = !s.overflow && !s.io_error;
  bool ok = !s.io_error && std::fflush(s.file) == 0 && !std::ferror(s.file);
  if (ok) {
    const uint64_t first_edge = (last_edge > 0u) ? 1u : 0u;
    if (complete) {
      ok = std::fprintf(
               s.file,
               "{\"complete\":true,\"records\":%llu,\"first_edge\":%llu,"
               "\"last_edge\":%llu,\"overflow\":false}\n",
               (unsigned long long)s.count, (unsigned long long)first_edge,
               (unsigned long long)last_edge) >= 0;
    } else {
      ok = std::fprintf(
               s.file,
               "{\"complete\":false,\"records\":%llu,\"first_edge\":%llu,"
               "\"last_edge\":%llu,\"overflow\":true,\"incomplete\":true}\n",
               (unsigned long long)s.count, (unsigned long long)first_edge,
               (unsigned long long)last_edge) >= 0;
    }
  }
  const bool closed = (std::fclose(s.file) == 0);
  s.file = nullptr;
  return closed && ok;
}

}  // namespace

#ifndef CN_V4_PROBE_FRAMING_ONLY

struct CuV4ProbeState {
  V4ProbeStream streams[kV4ProbeStreamCount]{};
  std::string run;
  uint32_t instances = 1u;
  uint64_t link_beat = 0u;
  uint8_t prev_prog_resident = 0u;
  uint8_t prev_prog_ready = 0u;
  bool residency_init = false;
  struct V4TxnOwner {
    bool valid = false;
    uint64_t txn = 0u;
    uint32_t ctx = 0u;
    uint64_t gen = 0u;
  };
  V4TxnOwner txn_map[256];
  struct V4TaskOwner {
    bool valid = false;
    uint64_t key[5] = {};
    uint32_t ctx = 0u;
    uint64_t gen = 0u;
  };
  V4TaskOwner task_map[16];
  uint32_t task_map_next = 0u;
  struct V4StagedPreload {
    bool valid = false;
    bool is_local = false;
    uint32_t lock_id = 0u;
    uint32_t side = 0u;
    uint32_t move_txn = 0u;
  };
  V4StagedPreload staged_preload[4];
  struct V4PopMeta {
    bool valid = false;
    bool has_txn = false;
    uint64_t tag = 0u;
    int chain = -1;
    int bank = -1;
    uint32_t txn = 0u;
  };
  V4PopMeta pop_meta[4][256];
  uint32_t pop_meta_next[4] = {};
  struct V4TxnChain {
    bool valid = false;
    uint32_t txn = 0u;
    int chain = -1;
    int bank = -1;
    int ctx = -1;
  };
  V4TxnChain txn_chain[256];
  uint32_t txn_chain_next = 0u;
};

namespace {

#define V4_TAP(name) root->coral_tile_scalar_top__DOT__cncu_v4_##name
#define CU_TAP(name) root->coral_tile_scalar_top__DOT__cncu_##name
#define PR_TAP(name) root->coral_tile_scalar_top__DOT__cnpr_##name

template <typename T>
void v4_owner_from_512(std::ostream& out, const T& flat, unsigned base = 0u) {
  uint64_t w[8];
  cn041_owner_words(flat, base, w);
  out << "{\"tile_id\":" << w[7] << ",\"ctx_slot\":" << w[6]
      << ",\"ctx_generation\":\"" << v4_hex_u64(w[5])
      << "\",\"task_key\":{\"launch_generation\":\"" << v4_hex_u64(w[4])
      << "\",\"root_launch_generation\":\"" << v4_hex_u64(w[3])
      << "\",\"dispatch_ordinal\":\"" << v4_hex_u64(w[2])
      << "\",\"task_id\":\"" << v4_hex_u64(w[1])
      << "\",\"context_handle\":\"" << v4_hex_u64(w[0]) << "\"}}";
}

void v4_owner_explicit(std::ostream& out, uint64_t tile_id, uint64_t ctx_slot,
                       uint64_t ctx_gen, uint64_t lg, uint64_t rlg,
                       uint64_t dord, uint64_t tid, uint64_t ch) {
  out << "{\"tile_id\":" << tile_id << ",\"ctx_slot\":" << ctx_slot
      << ",\"ctx_generation\":\"" << v4_hex_u64(ctx_gen)
      << "\",\"task_key\":{\"launch_generation\":\"" << v4_hex_u64(lg)
      << "\",\"root_launch_generation\":\"" << v4_hex_u64(rlg)
      << "\",\"dispatch_ordinal\":\"" << v4_hex_u64(dord)
      << "\",\"task_id\":\"" << v4_hex_u64(tid)
      << "\",\"context_handle\":\"" << v4_hex_u64(ch) << "\"}}";
}

template <typename Root>
void v4_owner_for_ctx(std::ostream& out, Root* root, uint32_t ctx,
                      uint64_t gen_override, bool use_gen_override) {
  if (ctx < 2u) {
    uint64_t w[8];
    cn041_owner_words(PR_TAP(ep_ctx_owner_flat), ctx * 512u, w);
    if (!use_gen_override || (w[5] & 0xffffull) == (gen_override & 0xffffull)) {
      v4_owner_explicit(out, w[7], ctx, use_gen_override ? gen_override : w[5],
                        w[4], w[3], w[2], w[1], w[0]);
      return;
    }
  }
  v4_owner_explicit(out, PR_TAP(tile_id), ctx, gen_override, 0u, 0u, 0u, 0u, 0u);
}

template <typename T>
void v4_decode_lsu88(const T& raw, uint32_t& slot, uint16_t& gen,
                     uint32_t& seq, uint8_t& subop) {
  slot = static_cast<uint32_t>(cn041_bits(raw, 56u, 32u));
  gen = static_cast<uint16_t>(cn041_bits(raw, 40u, 16u));
  seq = static_cast<uint32_t>(cn041_bits(raw, 8u, 32u));
  subop = static_cast<uint8_t>(cn041_bits(raw, 0u, 8u));
}

template <typename Root>
uint64_t v4_frame_gen_for_ctx(Root* root, uint32_t ctx) {
  return (ctx < 2u) ? CU_TAP(arena)[ctx] : 0ull;
}

template <typename Root>
void v4_mfe_owner_for_slot(std::ostream& out, Root* root, unsigned r) {
  if (r < V4_TAP(mfe_owner).size() && ((V4_TAP(mfe_owner_hit) >> r) & 1U)) {
    v4_owner_from_512(out, V4_TAP(mfe_owner)[r]);
  } else if (r < CU_TAP(slot).size()) {
    v4_owner_for_ctx(out, root, CU_TAP(slot)[r], CU_TAP(generation)[r], true);
  } else {
    v4_owner_explicit(out, PR_TAP(tile_id), 0u, 0u, 0u, 0u, 0u, 0u, 0u);
  }
}

template <typename Root>
void v4_bank_holder_owner(std::ostream& out, Root* root, uint32_t c,
                          unsigned src, uint64_t& fgen_out) {
  fgen_out = v4_frame_gen_for_ctx(root, c);
  if (src == 2u) {
    uint32_t sl = 0; uint16_t gn = 0; uint32_t sq = 0; uint8_t sb = 0;
    v4_decode_lsu88(V4_TAP(bact_v_owner)[c], sl, gn, sq, sb);
    v4_owner_for_ctx(out, root, sl, gn, true);
  } else if (src == 1u) {
    fgen_out = V4_TAP(bact_mfe_agen)[c];
    const uint32_t mtxn = V4_TAP(bact_mfe_txn);
    for (size_t r = 0; r < CU_TAP(wire).size(); ++r) {
      if (CU_TAP(wire)[r] == mtxn && ((V4_TAP(mfe_owner_hit) >> r) & 1U)) {
        v4_owner_from_512(out, V4_TAP(mfe_owner)[r]);
        return;
      }
    }
    v4_owner_for_ctx(out, root, c, V4_TAP(bact_mfe_cgen)[c], true);
  } else {
    uint32_t sl = c; uint16_t gn = 0; uint32_t sq = 0; uint8_t sb = 0;
    if ((V4_TAP(bact_s_valid) >> c) & 1U) {
      v4_decode_lsu88(V4_TAP(bact_s_owner)[c], sl, gn, sq, sb);
      v4_owner_for_ctx(out, root, sl, gn, true);
    } else {
      v4_owner_for_ctx(out, root, c, 0u, false);
    }
  }
}

// ---- Stream 0: probe/w4_payload.jsonl (cn_cu_v4_w4_payload/v1) ----
template <typename Root>
void v4_tick_w4_payload(CuV4ProbeState& st, Root* root, uint64_t edge) {
  auto& s = st.streams[0];
  if (s.io_error || s.overflow) return;
  auto emit_row = [&](auto&& write_owner, uint64_t fgen, const char* kind,
                      uint64_t req_id, int bank, uint32_t addr,
                      uint64_t bmask, uint64_t ben, const std::string& phex,
                      unsigned rstat, unsigned vis, unsigned lrc,
                      const char* prod_kind = nullptr, int src_lock = -1,
                      bool has_mtxn = false, uint32_t mtxn = 0u,
                      const char* pside = nullptr) {
    if (!v4_stream_edge_open(s, edge, 1u)) {
      s.overflow = true;
      return;
    }
    std::ostringstream out;
    out << "{\"seq\":" << s.count << ",\"edge\":" << edge
        << ",\"run\":\"" << s.run << "\",\"owner\":";
    write_owner(out);
    out << ",\"frame_generation\":\"" << v4_hex_u64(fgen)
        << "\",\"path_kind\":\"" << kind
        << "\",\"req_id\":\"" << v4_hex_u64(req_id) << "\",\"bank\":";
    if (bank < 0) out << "null";
    else out << bank;
    out << ",\"addr\":" << addr
        << ",\"byte_mask\":\"" << v4_hex_u64(bmask)
        << "\",\"byte_enable\":\"" << v4_hex_u64(ben)
        << "\",\"payload_hex\":\"" << phex
        << "\",\"resp_status\":" << rstat
        << ",\"visible\":" << vis
        << ",\"last_reader_close\":" << lrc;
    if (prod_kind != nullptr) {
      out << ",\"producer_kind\":\"" << prod_kind << "\",\"source_lock_id\":";
      if (src_lock < 0) out << "null"; else out << src_lock;
      out << ",\"move_txn\":";
      if (!has_mtxn) out << "null"; else out << '"' << v4_hex_u32(mtxn) << '"';
      out << ",\"preload_side\":";
      if (pside == nullptr) out << "null"; else out << '"' << pside << '"';
    }
    out << '}';
    v4_stream_write_row(s, out.str());
  };

  for (uint32_t c = 0; c < 2u; ++c) {
    const unsigned bit = 1u << c;
    if (V4_TAP(sreq_fire) & bit) {
      uint32_t sl = c; uint16_t gn = 0; uint32_t sq = 0; uint8_t sb = 0;
      v4_decode_lsu88(V4_TAP(sreq_owner)[c], sl, gn, sq, sb);
      const unsigned bc = V4_TAP(sreq_bc)[c];
      const uint64_t bmask = (bc > 0u && bc <= 4u) ? ((1ull << bc) - 1ull) : 0ull;
      const uint32_t w0 = V4_TAP(sreq_data)[c];
      const bool is_wr = ((V4_TAP(sreq_write) >> c) & 1U) != 0U;
      const std::string phex = is_wr ? v4_hex_bytes_u32_le(&w0, 1u) : "";
      emit_row([&](std::ostream& o) { v4_owner_for_ctx(o, root, sl, gn, true); },
               v4_frame_gen_for_ctx(root, c), "scalar_req",
               (static_cast<uint64_t>(sq) << 8) | sb, -1, V4_TAP(sreq_addr)[c],
               bmask, is_wr ? bmask : 0ull, phex, 0u, 0u, 0u);
    }
    if (V4_TAP(srsp_fire) & bit) {
      uint32_t sl = c; uint16_t gn = 0; uint32_t sq = 0; uint8_t sb = 0;
      v4_decode_lsu88(V4_TAP(srsp_owner)[c], sl, gn, sq, sb);
      const uint32_t r0 = V4_TAP(srsp_data)[c];
      const bool is_wr = ((V4_TAP(srsp_write) >> c) & 1U) != 0U;
      const unsigned st_code = V4_TAP(srsp_status)[c];
      const unsigned vis = (is_wr && st_code == 0u) ? 1u : 0u;
      const std::string phex = is_wr ? "" : v4_hex_bytes_u32_le(&r0, 1u);
      emit_row([&](std::ostream& o) { v4_owner_for_ctx(o, root, sl, gn, true); },
               v4_frame_gen_for_ctx(root, c), "scalar_rsp",
               (static_cast<uint64_t>(sq) << 8) | sb, -1, V4_TAP(srsp_pc)[c],
               is_wr ? 0ull : 0xfull, is_wr ? 0ull : 0xfull, phex, st_code, vis, 0u);
    }
    if (V4_TAP(bw_fire) & bit) {
      const unsigned src = V4_TAP(bw_src)[c];
      uint32_t w[8];
      for (size_t i = 0; i < 8u; ++i) w[i] = V4_TAP(bw_data)[c][i];
      uint64_t fgen = 0;
      std::ostringstream own;
      v4_bank_holder_owner(own, root, c, src, fgen);
      const std::string own_str = own.str();
      const uint32_t en = V4_TAP(bw_en)[c];
      emit_row([&](std::ostream& o) { o << own_str; }, fgen, "bank_write",
               V4_TAP(bw_txn)[c], static_cast<int>(V4_TAP(bw_bank)[c]),
               V4_TAP(bw_addr)[c], en, en, v4_hex_bytes_u32_le(w, 8u), 0u, 1u, 0u);
    }
    if (V4_TAP(bri_fire) & bit) {
      const unsigned src = V4_TAP(bri_src)[c];
      uint64_t fgen = 0;
      std::ostringstream own;
      v4_bank_holder_owner(own, root, c, src, fgen);
      const std::string own_str = own.str();
      const uint32_t en = V4_TAP(bri_en)[c];
      emit_row([&](std::ostream& o) { o << own_str; }, fgen, "bank_read_issue",
               V4_TAP(bri_txn)[c], static_cast<int>(V4_TAP(bri_bank)[c]),
               V4_TAP(bri_addr)[c], en, en, "", 0u, 0u, 0u);
    }
    if (V4_TAP(brd_fire) & bit) {
      const unsigned src = V4_TAP(brd_src)[c];
      uint32_t w[8];
      for (size_t i = 0; i < 8u; ++i) w[i] = V4_TAP(brd_data)[c][i];
      uint64_t fgen = 0;
      std::ostringstream own;
      v4_bank_holder_owner(own, root, c, src, fgen);
      const std::string own_str = own.str();
      const uint32_t ben = V4_TAP(brd_ben)[c];
      // Delivery beat keyed solely by out_txn/out_data/out_ben/out_last (no post-advance bank/addr).
      emit_row([&](std::ostream& o) { o << own_str; }, fgen, "bank_read_deliver",
               V4_TAP(brd_txn)[c], -1, 0u, ben, ben,
               v4_hex_bytes_u32_le(w, 8u), 0u, 0u, 0u);
    }
    const bool vis_s = ((V4_TAP(store_vis_scalar) >> c) & 1U) != 0U;
    const bool vis_m = ((V4_TAP(store_vis_mfe) >> c) & 1U) != 0U;
    const bool vis_v = ((V4_TAP(store_vis_vec) >> c) & 1U) != 0U;
    if (vis_s || vis_m || vis_v) {
      const unsigned src = vis_v ? 2u : (vis_m ? 1u : 0u);
      uint64_t fgen = 0;
      std::ostringstream own;
      v4_bank_holder_owner(own, root, c, src, fgen);
      const std::string own_str = own.str();
      const uint32_t addr = vis_v ? V4_TAP(bact_v_addr)[c]
                                  : (vis_s ? V4_TAP(bact_s_addr)[c] : 0u);
      emit_row([&](std::ostream& o) { o << own_str; }, fgen, "store_visible",
               V4_TAP(bw_txn)[c], -1, addr, 0ull, 0ull, "", 0u, 1u, 0u);
    }
    if (V4_TAP(vreq_fire) & bit) {
      uint32_t sl = c; uint16_t gn = 0; uint32_t sq = 0; uint8_t sb = 0;
      v4_decode_lsu88(V4_TAP(vreq_owner)[c], sl, gn, sq, sb);
      const bool is_wr = ((V4_TAP(vreq_write) >> c) & 1U) != 0U;
      uint32_t w[8];
      for (size_t i = 0; i < 8u; ++i) w[i] = V4_TAP(vreq_wdata)[c][i];
      const uint32_t wm = V4_TAP(vreq_wmask)[c];
      emit_row([&](std::ostream& o) { v4_owner_for_ctx(o, root, sl, gn, true); },
               v4_frame_gen_for_ctx(root, c), "vec_req",
               (static_cast<uint64_t>(sq) << 8) | sb, -1, V4_TAP(vreq_addr)[c],
               wm, is_wr ? wm : 0u, is_wr ? v4_hex_bytes_u32_le(w, 8u) : "",
               0u, 0u, 0u);
    }
    if (V4_TAP(vrsp_fire) & bit) {
      uint32_t sl = c; uint16_t gn = 0; uint32_t sq = 0; uint8_t sb = 0;
      v4_decode_lsu88(V4_TAP(vrsp_owner)[c], sl, gn, sq, sb);
      const bool is_wr = ((V4_TAP(vrsp_write) >> c) & 1U) != 0U;
      const unsigned st_code = V4_TAP(vrsp_status)[c];
      uint32_t w[8];
      for (size_t i = 0; i < 8u; ++i) w[i] = V4_TAP(vrsp_data)[c][i];
      const uint32_t bm = V4_TAP(vrsp_bmask)[c];
      const bool is_pre = (!is_wr) && (V4_TAP(rsp_is_preload) != 0) &&
                          (static_cast<uint32_t>(V4_TAP(rsp_ctx)) == c);
      const unsigned lrc = (is_pre && V4_TAP(half_release)) ? 1u : 0u;
      const char* pkind = nullptr;
      int slock = -1;
      bool has_mtxn = false;
      uint32_t mtxn = 0u;
      const char* pside = nullptr;
      if (!is_wr) {
        if (is_pre) {
          const bool loc = (V4_TAP(rsp_src_kind) != 0);
          pkind = loc ? "local_frame" : "external_move";
          slock = static_cast<int>(V4_TAP(rsp_src_lock));
          has_mtxn = true;
          mtxn = loc ? 0u : static_cast<uint32_t>(V4_TAP(rsp_move_txn));
          pside = (V4_TAP(rsp_side) != 0) ? "B" : "A";
        } else {
          pkind = "bypass";
        }
      }
      emit_row([&](std::ostream& o) { v4_owner_for_ctx(o, root, sl, gn, true); },
               v4_frame_gen_for_ctx(root, c), "vec_rsp",
               (static_cast<uint64_t>(sq) << 8) | sb, -1, V4_TAP(vrsp_addr)[c],
               bm, bm, is_wr ? "" : v4_hex_bytes_u32_le(w, 8u), st_code,
               (is_wr && st_code == 0u) ? 1u : 0u, lrc,
               pkind, slock, has_mtxn, mtxn, pside);
    }
  }

  // PE / VRF operand consumption rows (distinguishing preload vs VRF payload).
#ifdef CN_CU_MULTI
  for (uint32_t p = 0; p < st.instances; ++p) {
    if (!((CU_TAP(operand_consume) >> p) & 1U)) continue;
    const uint32_t c = CU_TAP(mac_ctx)[p];
    const uint32_t gn = CU_TAP(mac_gen)[p];
    uint32_t words[32];
    const size_t te = CU_TAP(mac_a)[p].size();
    for (size_t i = 0; i < te && i < 16u; ++i) words[i] = CU_TAP(mac_a)[p][i];
    for (size_t i = 0; i < te && i < 16u; ++i) words[16u + i] = CU_TAP(mac_b)[p][i];
    const unsigned lrc = (CU_TAP(operand_release)[p] != 0U) ? 1u : 0u;
    emit_row([&](std::ostream& o) { v4_owner_for_ctx(o, root, c, gn, true); },
             v4_frame_gen_for_ctx(root, c), "pe_consume",
             CU_TAP(mac_tag)[p], static_cast<int>(p), 0u,
             0xffffffffffffffffull, 0xffffffffffffffffull,
             v4_hex_bytes_u32_le(words, 32u), 0u, 0u, lrc);
  }
#else
  if (V4_TAP(n1_consume)) {
    const uint64_t tag = V4_TAP(n1_consume_tag);
    const uint32_t c = static_cast<uint32_t>(tag & 1ull);
    const uint64_t gn = (tag >> V4_TAP(tag_gen_lsb)) & 0xffffull;
    uint32_t words[32];
    const size_t te = V4_TAP(n1_mac_a).size();
    for (size_t i = 0; i < te && i < 16u; ++i) words[i] = V4_TAP(n1_mac_a)[i];
    for (size_t i = 0; i < te && i < 16u; ++i) words[16u + i] = V4_TAP(n1_mac_b)[i];
    emit_row([&](std::ostream& o) { v4_owner_for_ctx(o, root, c, gn, true); },
             v4_frame_gen_for_ctx(root, c), "pe_consume",
             tag, 0, 0u, 0xffffffffffffffffull, 0xffffffffffffffffull,
             v4_hex_bytes_u32_le(words, 32u), 0u, 0u, 0u);
  }
#endif
}

template <typename Root, typename Words>
void v4_decode_w1_frame(CuV4ProbeState& st, Root* root, const Words& w, bool is_g2t,
                        bool& has_owner, uint32_t& out_ctx, uint64_t& out_gen,
                        bool& has_gen, uint64_t& out_tkey) {
  has_owner = false;
  out_ctx = 0u;
  out_gen = 0u;
  has_gen = false;
  out_tkey = w[1];
  const uint64_t mtype = w[0];
  if (mtype >= static_cast<uint64_t>(CN_MSG_COUNT)) return;
  const cn_msg_t& desc = cn_msgs[mtype];
  if (desc.txn >= 0 && (CN_HEADER_WORDS + desc.txn) < 17) {
    out_tkey = w[CN_HEADER_WORDS + desc.txn];
  }
  if (desc.ctx_slot >= 0 && (CN_HEADER_WORDS + desc.ctx_slot) < 17) {
    has_owner = true;
    out_ctx = static_cast<uint32_t>(w[CN_HEADER_WORDS + desc.ctx_slot]);
    if (desc.ctx_gen >= 0 && (CN_HEADER_WORDS + desc.ctx_gen) < 17) {
      out_gen = w[CN_HEADER_WORDS + desc.ctx_gen];
      has_gen = true;
    }
    if (is_g2t) {
      if (desc.txn >= 0) {
        auto& ent = st.txn_map[out_tkey & 0xffu];
        ent.valid = true;
        ent.txn = out_tkey;
        ent.ctx = out_ctx;
        ent.gen = out_gen;
      }
      if (mtype == CN_MSG_TASK_COMMIT || mtype == CN_MSG_TASK_COMMIT_FINAL ||
          mtype == CN_MSG_RETIRE) {
        auto& tent = st.task_map[st.task_map_next & 15u];
        st.task_map_next += 1u;
        tent.valid = true;
        for (unsigned k = 0; k < 5u; ++k) tent.key[k] = w[CN_HEADER_WORDS + k];
        tent.ctx = out_ctx;
        tent.gen = out_gen;
      }
    }
    return;
  }
  if (!is_g2t && mtype == CN_MSG_ACK) {
    const uint64_t txn = w[CN_HEADER_WORDS + 0];
    out_tkey = txn;
    const auto& ent = st.txn_map[txn & 0xffu];
    if (ent.valid && ent.txn == txn) {
      has_owner = true;
      out_ctx = ent.ctx;
      out_gen = ent.gen;
      has_gen = true;
    }
    return;
  }
  if (!is_g2t && (mtype == CN_MSG_TASK_COMPLETION || mtype == CN_MSG_PHASE_SIGNAL)) {
    out_tkey = w[CN_HEADER_WORDS + 3];
    for (uint32_t c = 0; c < 2u; ++c) {
      uint64_t ow[8];
      cn041_owner_words(PR_TAP(ep_ctx_owner_flat), c * 512u, ow);
      if (ow[4] == w[CN_HEADER_WORDS + 0] && ow[3] == w[CN_HEADER_WORDS + 1] &&
          ow[2] == w[CN_HEADER_WORDS + 2] && ow[1] == w[CN_HEADER_WORDS + 3] &&
          ow[0] == w[CN_HEADER_WORDS + 4]) {
        has_owner = true;
        out_ctx = c;
        out_gen = ow[5];
        has_gen = true;
        return;
      }
    }
    for (unsigned idx = 0; idx < 16u; ++idx) {
      const auto& tent = st.task_map[idx];
      if (!tent.valid) continue;
      bool eq = true;
      for (unsigned k = 0; k < 5u; ++k) {
        if (tent.key[k] != w[CN_HEADER_WORDS + k]) {
          eq = false;
          break;
        }
      }
      if (eq) {
        has_owner = true;
        out_ctx = tent.ctx;
        out_gen = tent.gen;
        has_gen = true;
        return;
      }
    }
  }
}

// ---- Stream 1: probe/w1_budget.jsonl (cn_cu_v4_w1_budget/v1) ----
template <typename Root>
void v4_tick_w1_budget(CuV4ProbeState& st, Root* root, uint64_t edge) {
  auto& s = st.streams[1];
  if (s.io_error || s.overflow) return;
  uint32_t res_pairs = 0u;
  uint32_t res_terms = 0u;
  for (uint32_t c = 0; c < 2u; ++c) {
    if ((V4_TAP(ctx_live) >> c) & 1U) {
      const uint32_t locked = (V4_TAP(last_use_locked) >> c) & 1U;
      const uint32_t tp = locked ? 0u : V4_TAP(task_pairs)[c];
      res_pairs += tp;
      res_terms += 4u + 2u * tp;
    }
  }
  const uint32_t cap_pairs = st.instances;
  const uint32_t cap_terms = 2u * cap_pairs + 8u;
  const uint32_t free_pairs = (res_pairs <= cap_pairs) ? (cap_pairs - res_pairs) : 0u;
  const uint32_t free_terms = (res_terms <= cap_terms) ? (cap_terms - res_terms) : 0u;

  auto emit_w1 = [&](int64_t lb, auto&& write_owner, const char* kind,
                     uint64_t epoch, uint64_t tkey, uint32_t gmask, unsigned lul) {
    if (!v4_stream_edge_open(s, edge, 1u)) {
      s.overflow = true;
      return;
    }
    std::ostringstream out;
    out << "{\"seq\":" << s.count << ",\"edge\":" << edge << ",\"link_beat\":";
    if (lb < 0) out << "null";
    else out << lb;
    out << ",\"run\":\"" << s.run << "\",\"owner\":";
    write_owner(out);
    out << ",\"event_kind\":\"" << kind
        << "\",\"program_epoch\":\"" << v4_hex_u64(epoch)
        << "\",\"ticket_key\":\"" << v4_hex_u64(tkey)
        << "\",\"reserved_pairs\":" << res_pairs
        << ",\"free_pairs\":" << free_pairs
        << ",\"reserved_terminals\":" << res_terms
        << ",\"free_terminals\":" << free_terms
        << ",\"phase_grant_mask\":\"" << v4_hex_u32(gmask)
        << "\",\"last_use_locked\":" << lul << '}';
    v4_stream_write_row(s, out.str());
  };

  auto emit_link_beat = [&](const auto& words, bool is_g2t, const char* kind) {
    const uint64_t lb = st.link_beat++;
    bool has_owner = false;
    uint32_t ctx = 0u;
    uint64_t gen = 0u;
    bool has_gen = false;
    uint64_t tkey = 0u;
    v4_decode_w1_frame(st, root, words, is_g2t, has_owner, ctx, gen, has_gen, tkey);
    const bool valid_ctx = has_owner && (ctx < 2u);
    const uint64_t ep = valid_ctx ? V4_TAP(ctx_epoch)[ctx] : 0ull;
    const uint32_t gm = valid_ctx ? V4_TAP(phase_grant_mask)[ctx] : 0u;
    const unsigned lu = valid_ctx ? ((V4_TAP(last_use_locked) >> ctx) & 1U) : 0u;
    emit_w1(static_cast<int64_t>(lb),
            [&](std::ostream& o) {
              if (!has_owner) o << "null";
              else v4_owner_for_ctx(o, root, ctx, gen, has_gen);
            },
            kind, ep, tkey, gm, lu);
  };

  if (V4_TAP(g2t_ctrl_fire)) {
    emit_link_beat(V4_TAP(g2t_ctrl_w), true, "tile_g2t_ctrl");
  }
  if (V4_TAP(t2g_ctrl_fire)) {
    emit_link_beat(V4_TAP(t2g_ctrl_w), false, "tile_t2g_ctrl");
  }
  if (V4_TAP(t2g_evt_fire)) {
    emit_link_beat(V4_TAP(t2g_evt_w), false, "tile_t2g_evt");
  }
  if (V4_TAP(g2t_prog_fire)) {
    const uint64_t lb = st.link_beat++;
    emit_w1(static_cast<int64_t>(lb),
            [&](std::ostream& o) { v4_owner_explicit(o, PR_TAP(tile_id), 0u, 0u, 0u, 0u, 0u, 0u, 0u); },
            "tile_prog_g2t", V4_TAP(prog_ident_epoch)[0], V4_TAP(g2t_prog_w1), 0u, 0u);
  }
  if (V4_TAP(t2g_prog_fire)) {
    const uint64_t lb = st.link_beat++;
    emit_w1(static_cast<int64_t>(lb),
            [&](std::ostream& o) { v4_owner_explicit(o, PR_TAP(tile_id), 0u, 0u, 0u, 0u, 0u, 0u, 0u); },
            "tile_prog_t2g", V4_TAP(prog_ident_epoch)[0], V4_TAP(t2g_prog_w1), 0u, 0u);
  }
  if (V4_TAP(prog_setup_fire)) {
    emit_w1(-1,
            [&](std::ostream& o) { v4_owner_explicit(o, PR_TAP(tile_id), 0u, 0u, 0u, 0u, 0u, 0u, 0u); },
            "tile_prog_setup", V4_TAP(prog_setup_epoch), V4_TAP(prog_setup_slot), 0u, 0u);
  }
  const uint8_t cur_res = static_cast<uint8_t>(V4_TAP(prog_resident));
  const uint8_t cur_rdy = static_cast<uint8_t>(V4_TAP(prog_ready));
  if (!st.residency_init || cur_res != st.prev_prog_resident || cur_rdy != st.prev_prog_ready) {
    st.residency_init = true;
    st.prev_prog_resident = cur_res;
    st.prev_prog_ready = cur_rdy;
    const uint64_t ep = (cur_res & 2u) ? V4_TAP(prog_ident_epoch)[1] : V4_TAP(prog_ident_epoch)[0];
    emit_w1(-1,
            [&](std::ostream& o) { v4_owner_explicit(o, PR_TAP(tile_id), 0u, 0u, 0u, 0u, 0u, 0u, 0u); },
            "tile_prog_residency", ep,
            (static_cast<uint64_t>(cur_res) << 8) | cur_rdy, 0u, 0u);
  }
  for (uint32_t c = 0; c < 2u; ++c) {
    if ((V4_TAP(phase_open_vec) >> c) & 1U) {
      emit_w1(-1,
              [&](std::ostream& o) { v4_owner_for_ctx(o, root, c, 0u, false); },
              "tile_phase_open", V4_TAP(ctx_epoch)[c], CU_TAP(grant_id),
              V4_TAP(phase_grant_mask)[c], (V4_TAP(last_use_locked) >> c) & 1U);
    }
    if ((V4_TAP(phase_rel_vec) >> c) & 1U) {
      emit_w1(-1,
              [&](std::ostream& o) { v4_owner_for_ctx(o, root, c, 0u, false); },
              "tile_phase_release", V4_TAP(ctx_epoch)[c], 0ull,
              V4_TAP(phase_grant_mask)[c], (V4_TAP(last_use_locked) >> c) & 1U);
    }
  }
  if (V4_TAP(lu_fire)) {
    const uint32_t lslot = static_cast<uint32_t>(V4_TAP(lu_ctx_slot));
    emit_w1(-1,
            [&](std::ostream& o) {
              v4_owner_for_ctx(o, root, lslot, V4_TAP(lu_ctx_gen), true);
            },
            "tile_matrix_last_use_commit", V4_TAP(lu_prog_epoch),
            V4_TAP(lu_ticket_key), 0u, 1u);
  }
  if (V4_TAP(retired_fire)) {
    const uint32_t rslot = static_cast<uint32_t>(V4_TAP(retired_slot));
    emit_w1(-1,
            [&](std::ostream& o) { v4_owner_for_ctx(o, root, rslot, V4_TAP(retired_gen), true); },
            "tile_retire", (rslot < 2u) ? V4_TAP(ctx_epoch)[rslot] : 0ull,
            V4_TAP(retired_arena), 0u, 0u);
  }
}

#ifdef CN_CU_MULTI
void v4_record_txn_chain(CuV4ProbeState& st, uint32_t txn, int chain, int bank, int ctx) {
  for (size_t i = 0; i < 256u; ++i) {
    if (st.txn_chain[i].valid && st.txn_chain[i].txn == txn) {
      st.txn_chain[i].chain = chain;
      st.txn_chain[i].bank = bank;
      st.txn_chain[i].ctx = ctx;
      return;
    }
  }
  auto& ent = st.txn_chain[st.txn_chain_next & 255u];
  st.txn_chain_next += 1u;
  ent.valid = true;
  ent.txn = txn;
  ent.chain = chain;
  ent.bank = bank;
  ent.ctx = ctx;
}

template <typename Root>
void v4_refresh_chain_table(CuV4ProbeState& st, Root* root) {
  for (uint32_t c = 0; c < 2u; ++c) {
    for (uint32_t s = 0; s < 4u; ++s) {
      if (V4_TAP(chain_started)[c][s]) {
        v4_record_txn_chain(st, static_cast<uint32_t>(V4_TAP(chain_tag)[c][s]),
                            static_cast<int>(V4_TAP(chain_num)[c][s]),
                            static_cast<int>(V4_TAP(chain_bank)[c][s]),
                            static_cast<int>(c));
      }
    }
  }
}

template <typename Root>
bool v4_lookup_chain_by_txn(const CuV4ProbeState& st, Root* root, uint32_t txn,
                            int& out_chain, int& out_bank, int& out_ctx) {
  for (uint32_t c = 0; c < 2u; ++c) {
    for (uint32_t s = 0; s < 4u; ++s) {
      if (V4_TAP(chain_started)[c][s] &&
          static_cast<uint32_t>(V4_TAP(chain_tag)[c][s]) == txn) {
        out_chain = static_cast<int>(V4_TAP(chain_num)[c][s]);
        out_bank = static_cast<int>(V4_TAP(chain_bank)[c][s]);
        out_ctx = static_cast<int>(c);
        return true;
      }
    }
  }
  for (size_t i = 0; i < 256u; ++i) {
    if (st.txn_chain[i].valid && st.txn_chain[i].txn == txn) {
      out_chain = st.txn_chain[i].chain;
      out_bank = st.txn_chain[i].bank;
      out_ctx = st.txn_chain[i].ctx;
      return true;
    }
  }
  return false;
}

void v4_record_pop_meta(CuV4ProbeState& st, uint32_t p, uint64_t tag,
                        int chain, int bank, uint32_t txn) {
  if (p >= 4u) return;
  for (size_t i = 0; i < 256u; ++i) {
    if (st.pop_meta[p][i].valid && st.pop_meta[p][i].tag == tag) {
      if (chain >= 0 || st.pop_meta[p][i].chain < 0) st.pop_meta[p][i].chain = chain;
      if (bank >= 0) st.pop_meta[p][i].bank = bank;
      st.pop_meta[p][i].txn = txn;
      st.pop_meta[p][i].has_txn = true;
      return;
    }
  }
  auto& ent = st.pop_meta[p][st.pop_meta_next[p] & 255u];
  st.pop_meta_next[p] += 1u;
  ent.valid = true;
  ent.has_txn = true;
  ent.tag = tag;
  ent.chain = chain;
  ent.bank = bank;
  ent.txn = txn;
}

const CuV4ProbeState::V4PopMeta* v4_find_pop_meta(const CuV4ProbeState& st,
                                                  uint32_t p, uint64_t tag) {
  if (p >= 4u) return nullptr;
  for (size_t i = 0; i < 256u; ++i) {
    if (st.pop_meta[p][i].valid && st.pop_meta[p][i].tag == tag) {
      return &st.pop_meta[p][i];
    }
  }
  return nullptr;
}
#endif

template <typename ArrA, typename ArrB>
std::string v4_pe_extra_json(uint64_t pe_tag, uint32_t pe_strip,
                             const ArrA& pe_a, const ArrB& pe_b) {
  std::ostringstream ex;
  ex << ",\"parent_tag\":\"" << v4_hex_u64(pe_tag)
     << "\",\"pe_strip\":" << pe_strip << ",\"pe_a\":[";
  for (size_t i = 0; i < pe_a.size(); ++i) {
    if (i > 0u) ex << ',';
    ex << static_cast<uint32_t>(pe_a[i]);
  }
  ex << "],\"pe_b\":[";
  for (size_t j = 0; j < pe_b.size(); ++j) {
    if (j > 0u) ex << ',';
    ex << static_cast<uint32_t>(pe_b[j]);
  }
  ex << ']';
  return ex.str();
}

// ---- Stream 2: probe/stall_and_am.jsonl (cn_cu_v4_stall_and_am/v1) ----
template <typename Root>
void v4_tick_stall_and_am(CuV4ProbeState& st, Root* root, uint64_t edge) {
  auto& s = st.streams[2];
  if (s.io_error || s.overflow) return;

#ifdef CN_CU_MULTI
  v4_refresh_chain_table(st, root);
  for (size_t l = 0; l < CU_TAP(e2_tag).size(); ++l) {
    if (!((CU_TAP(e2) >> l) & 1U)) continue;
    const uint64_t e2_tag = CU_TAP(e2_tag)[l];
    const uint32_t e2_route = static_cast<uint32_t>(CU_TAP(e2_route)[l]);
    const int e2_bk = static_cast<int>(CU_TAP(e2_bank)[l]);
    const uint32_t e2_txn = static_cast<uint32_t>(CU_TAP(e2_txn)[l]);
    int e2_ch = -1;
    int lu_bk = -1;
    int lu_ctx = -1;
    v4_lookup_chain_by_txn(st, root, e2_txn, e2_ch, lu_bk, lu_ctx);
    for (uint32_t p = 0; p < st.instances && p < 4u; ++p) {
      if ((e2_route >> p) & 1u) {
        v4_record_pop_meta(st, p, e2_tag, e2_ch, e2_bk, e2_txn);
      }
    }
  }
  for (uint32_t p = 0; p < st.instances && p < 4u; ++p) {
    const uint32_t pop_mask = static_cast<uint32_t>(CU_TAP(pop)[p]);
    if (pop_mask == 0u) continue;
    const int pop_bk = static_cast<int>(CU_TAP(pop_bank)[p]);
    const uint32_t pop_txn = static_cast<uint32_t>(CU_TAP(pop_txn)[p]);
    int pop_ch = -1;
    int lu_bk = -1;
    int lu_ctx = -1;
    v4_lookup_chain_by_txn(st, root, pop_txn, pop_ch, lu_bk, lu_ctx);
    const size_t nch = CU_TAP(pop_tag)[p].size();
    for (size_t k = 0; k < nch; ++k) {
      if ((pop_mask >> k) & 1u) {
        v4_record_pop_meta(st, p, CU_TAP(pop_tag)[p][k], pop_ch, pop_bk, pop_txn);
      }
    }
  }
#endif

  auto write_stall_array = [](std::ostream& out, uint32_t mask10) {
    out << '[';
    bool comma = false;
    for (unsigned b = 0; b < 10u; ++b) {
      if ((mask10 >> b) & 1u) {
        if (comma) out << ',';
        out << '"' << kV4StallNames[b] << '"';
        comma = true;
      }
    }
    out << ']';
  };

  for (uint32_t p = 0; p < st.instances; ++p) {
    const bool mapped = ((V4_TAP(inst_mapped) >> p) & 1U) != 0U;
    const uint32_t owner_c = V4_TAP(inst_ctx)[p] ? 1u : 0u;
    const uint32_t stall_mask = static_cast<uint32_t>(V4_TAP(stall_bits)[p][0]) & 0x3ffu;
    bool emitted = false;

    auto emit_st = [&](auto&& write_owner, int chain, int bank, int ogrp,
                       uint64_t ggen, int kcur, uint64_t amask, uint32_t eff,
                       const char* kind, int drow, uint32_t dword,
                       int pe_blk, unsigned diag_zc, uint32_t smask,
                       const char* prod_kind = nullptr, int src_lock = -1,
                       bool has_mtxn = false, uint32_t mtxn = 0u,
                       const char* pside = nullptr,
                       const std::string& extra_json = "") {
      if (!v4_stream_edge_open(s, edge, 1u)) {
        s.overflow = true;
        return;
      }
      emitted = true;
      std::ostringstream out;
      out << "{\"seq\":" << s.count << ",\"edge\":" << edge
          << ",\"run\":\"" << s.run << "\",\"instance\":" << p << ",\"owner\":";
      write_owner(out);
      out << ",\"chain\":";
      if (chain < 0) out << "null"; else out << chain;
      out << ",\"bank\":";
      if (bank < 0) out << "null"; else out << bank;
      out << ",\"operand_group\":";
      if (ogrp < 0) out << "null"; else out << ogrp;
      out << ",\"group_generation\":\"" << v4_hex_u64(ggen) << "\",\"k_cursor\":";
      if (kcur < 0) out << "null"; else out << kcur;
      out << ",\"active_mask\":\"" << v4_hex_u64(amask)
          << "\",\"effective_work\":" << eff
          << ",\"source_delivery_kind\":\"" << kind << "\",\"drain_row\":";
      if (drow < 0) out << "null"; else out << drow;
      out << ",\"drain_word\":\"" << v4_hex_u32(dword) << "\",\"stall_bits\":";
      write_stall_array(out, smask);
      out << ",\"stall_mask\":\"" << v4_hex_u32(smask) << "\",\"pe_block\":";
      if (pe_blk < 0) out << "null"; else out << pe_blk;
      out << ",\"diag_zero_or_cancel\":" << diag_zc;
      if (prod_kind != nullptr) {
        out << ",\"producer_kind\":\"" << prod_kind << "\",\"source_lock_id\":";
        if (src_lock < 0) out << "null"; else out << src_lock;
        out << ",\"move_txn\":";
        if (!has_mtxn) out << "null"; else out << '"' << v4_hex_u32(mtxn) << '"';
        out << ",\"preload_side\":";
        if (pside == nullptr) out << "null"; else out << '"' << pside << '"';
      }
      if (!extra_json.empty()) {
        out << extra_json;
      }
      out << '}';
      v4_stream_write_row(s, out.str());
    };

#ifdef CN_CU_MULTI
    const unsigned bit = 1u << p;
    if (CU_TAP(fill_fire) & bit) {
      const uint32_t fc = CU_TAP(fill_ctx)[p];
      const uint32_t fg = CU_TAP(fill_group)[p];
      const bool pre_ok = (V4_TAP(fill_is_preload) != 0);
      const bool loc = pre_ok ? (V4_TAP(fill_src_kind) != 0) : (CU_TAP(fill_txn)[p] == 0u);
      const int slock = pre_ok ? static_cast<int>(V4_TAP(fill_src_lock)) : -1;
      const uint32_t mtxn = loc ? 0u : static_cast<uint32_t>(CU_TAP(fill_txn)[p]);
      const uint32_t fside = CU_TAP(fill_side)[p] ? 1u : 0u;
      if (p < 4u) {
        st.staged_preload[p] = {true, loc, pre_ok ? static_cast<uint32_t>(slock) : 0u, fside, mtxn};
      }
      emit_st([&](std::ostream& o) { v4_owner_for_ctx(o, root, fc, CU_TAP(fill_gen)[p], true); },
              static_cast<int>(CU_TAP(fill_block)[p]), -1, static_cast<int>(fg),
              V4_TAP(inst_ggen)[p][fg], static_cast<int>(CU_TAP(fill_row)[p]),
              0ull, 0u, "preload_fill", -1, 0u, -1, 0u, stall_mask,
              loc ? "local_frame" : "external_move", slock, true, mtxn, fside ? "B" : "A");
    }
    if (CU_TAP(l_fire) & bit) {
      const uint32_t lc = CU_TAP(l_ctx)[p];
      const uint32_t lg = CU_TAP(l_group)[p];
      const bool has_st = (p < 4u) && st.staged_preload[p].valid;
      const bool loc = has_st ? st.staged_preload[p].is_local : (CU_TAP(l_txn)[p] == 0u);
      const int slock = has_st ? static_cast<int>(st.staged_preload[p].lock_id) : -1;
      const uint32_t mtxn = loc ? 0u : static_cast<uint32_t>(CU_TAP(l_txn)[p]);
      const uint32_t lside = CU_TAP(l_side)[p] ? 1u : 0u;
      emit_st([&](std::ostream& o) { v4_owner_for_ctx(o, root, lc, CU_TAP(l_gen)[p], true); },
              static_cast<int>(CU_TAP(l_block)[p]), -1, static_cast<int>(lg),
              V4_TAP(inst_ggen)[p][lg], static_cast<int>(CU_TAP(l_row)[p]),
              0ull, 0u, "preload_l_write", -1, CU_TAP(l_data)[p], -1, 0u, stall_mask,
              loc ? "local_frame" : "external_move", slock, true, mtxn, lside ? "B" : "A");
    }
#else
    if (V4_TAP(n1_fill_fire)) {
      const uint32_t fc = V4_TAP(n1_fill_ctx) ? 1u : 0u;
      const uint32_t fg = V4_TAP(n1_fill_group) ? 1u : 0u;
      const bool pre_ok = (V4_TAP(fill_is_preload) != 0);
      const bool loc = pre_ok ? (V4_TAP(fill_src_kind) != 0) : (V4_TAP(n1_fill_txn) == 0u);
      const int slock = pre_ok ? static_cast<int>(V4_TAP(fill_src_lock)) : -1;
      const uint32_t mtxn = loc ? 0u : static_cast<uint32_t>(V4_TAP(n1_fill_txn));
      const uint32_t fside = V4_TAP(n1_fill_side) ? 1u : 0u;
      st.staged_preload[0] = {true, loc, pre_ok ? static_cast<uint32_t>(slock) : 0u, fside, mtxn};
      emit_st([&](std::ostream& o) { v4_owner_for_ctx(o, root, fc, V4_TAP(n1_fill_gen), true); },
              static_cast<int>(V4_TAP(n1_fill_block)), -1, static_cast<int>(fg),
              V4_TAP(inst_ggen)[0][fg], static_cast<int>(V4_TAP(n1_fill_row)),
              0ull, 0u, "preload_fill", -1, 0u, -1, 0u, stall_mask,
              loc ? "local_frame" : "external_move", slock, true, mtxn, fside ? "B" : "A");
    }
    if (V4_TAP(n1_l_fire)) {
      const uint32_t lc = V4_TAP(n1_l_ctx) ? 1u : 0u;
      const uint32_t lg = V4_TAP(n1_l_group) ? 1u : 0u;
      const bool has_st = st.staged_preload[0].valid;
      const bool loc = has_st ? st.staged_preload[0].is_local : (V4_TAP(n1_l_txn) == 0u);
      const int slock = has_st ? static_cast<int>(st.staged_preload[0].lock_id) : -1;
      const uint32_t mtxn = loc ? 0u : static_cast<uint32_t>(V4_TAP(n1_l_txn));
      const uint32_t lside = V4_TAP(n1_l_side) ? 1u : 0u;
      std::ostringstream lex;
      lex << ",\"l_word\":" << static_cast<uint32_t>(V4_TAP(n1_l_word))
          << ",\"l_slice\":" << static_cast<uint32_t>(V4_TAP(n1_l_slice))
          << ",\"l_incarnation\":\"" << v4_hex_u64(V4_TAP(n1_l_incarnation)) << '"';
      emit_st([&](std::ostream& o) { v4_owner_for_ctx(o, root, lc, V4_TAP(n1_l_gen), true); },
              static_cast<int>(V4_TAP(n1_l_block)), -1, static_cast<int>(lg),
              V4_TAP(inst_ggen)[0][lg], static_cast<int>(V4_TAP(n1_l_row)),
              0ull, 0u, "preload_l_write", -1, V4_TAP(n1_l_data), -1, 0u, stall_mask,
              loc ? "local_frame" : "external_move", slock, true, mtxn, lside ? "B" : "A",
              lex.str());
    }
#endif

    // PE blocks classified directly by LeanHardware-proved cu_v4_probe_pack leaf.
    const size_t nblk = V4_TAP(pe_eff)[p].size();
    for (size_t b = 0; b < nblk; ++b) {
      const bool eff = V4_TAP(pe_eff)[p][b] != 0;
      const bool diag = V4_TAP(pe_diag)[p][b] != 0;
      if (!eff && !diag) continue;
      const bool is_pre = V4_TAP(pe_preload)[p][b] != 0;
      const char* kind = eff ? (is_pre ? "preload_mac" : "vrf_mac") : "diag_zero_or_cancel";
      const uint64_t rmask = V4_TAP(pe_raw_mask)[p][b];
      const uint32_t lanes = V4_TAP(pe_eff_lanes)[p][b];
      const uint32_t bsmask = static_cast<uint32_t>(V4_TAP(stall_bits)[p][b]) & 0x3ffu;
#ifdef CN_CU_MULTI
      const uint32_t grp = is_pre ? (V4_TAP(pe_group)[p][b] ? 1u : 0u)
                                  : (CU_TAP(mac_group)[p] ? 1u : 0u);
      const uint64_t ggen = is_pre ? static_cast<uint64_t>(V4_TAP(pe_ggen)[p][b])
                                   : V4_TAP(inst_ggen)[p][grp];
      const uint64_t pe_tag = CU_TAP(pe_tag)[p][b];
      const auto* pm = v4_find_pop_meta(st, p, pe_tag);
      int ch = static_cast<int>(CU_TAP(mac_block)[p]);
      if (is_pre) {
        ch = static_cast<int>(V4_TAP(pe_block)[p][b]);
      } else if (pm != nullptr && pm->chain >= 0) {
        ch = pm->chain;
      } else if (pm != nullptr && pm->has_txn) {
        int lu_ch = -1;
        int lu_bk = -1;
        int lu_ctx = -1;
        if (v4_lookup_chain_by_txn(st, root, pm->txn, lu_ch, lu_bk, lu_ctx) && lu_ch >= 0) {
          ch = lu_ch;
        }
      }
      const int bk = (pm != nullptr && pm->bank >= 0)
                         ? pm->bank
                         : static_cast<int>(CU_TAP(pop_bank)[p]);
      const uint32_t tag_ctx = static_cast<uint32_t>(pe_tag & 1ull);
      const uint64_t tag_gen = (pe_tag >> V4_TAP(tag_gen_lsb)) & 0xffffull;
      const std::string pex = v4_pe_extra_json(
          pe_tag, static_cast<uint32_t>(CU_TAP(pe_strip)[p][b]),
          CU_TAP(pe_a)[p][b], CU_TAP(pe_b)[p][b]);
      emit_st([&](std::ostream& o) { v4_owner_for_ctx(o, root, tag_ctx, tag_gen, true); },
              ch, bk, static_cast<int>(grp), ggen,
              static_cast<int>(V4_TAP(inst_cursor)[p][grp]), rmask, lanes,
              kind, -1, 0u, static_cast<int>(b), diag ? 1u : 0u, bsmask,
              nullptr, -1, false, 0u, nullptr, pex);
#else
      const uint32_t grp = is_pre ? (V4_TAP(pe_group)[0][b] ? 1u : 0u)
                                  : (V4_TAP(n1_mac_group) ? 1u : 0u);
      const uint64_t ggen = is_pre ? static_cast<uint64_t>(V4_TAP(pe_ggen)[0][b])
                                   : V4_TAP(inst_ggen)[0][grp];
      const int ch = is_pre ? static_cast<int>(V4_TAP(pe_block)[0][b])
                            : static_cast<int>(V4_TAP(n1_pe_chain)[b]);
      const uint64_t pe_tag = CU_TAP(pe_tag)[b];
      const uint32_t tag_ctx = static_cast<uint32_t>(pe_tag & 1ull);
      const uint64_t tag_gen = (pe_tag >> V4_TAP(tag_gen_lsb)) & 0xffffull;
      const std::string pex = v4_pe_extra_json(
          pe_tag, static_cast<uint32_t>(CU_TAP(pe_strip)[b]),
          V4_TAP(n1_pe_a)[b], V4_TAP(n1_pe_b)[b]);
      emit_st([&](std::ostream& o) { v4_owner_for_ctx(o, root, tag_ctx, tag_gen, true); },
              ch, static_cast<int>(V4_TAP(n1_pe_bank)[b]),
              static_cast<int>(grp), ggen,
              static_cast<int>(V4_TAP(inst_cursor)[0][grp]), rmask, lanes,
              kind, -1, 0u, static_cast<int>(b), diag ? 1u : 0u, bsmask,
              nullptr, -1, false, 0u, nullptr, pex);
#endif
    }

    // AM drain beat (32-bit cu_am_readout beat on BOTH MULTI and V4 N=1 dual-AM).
#ifdef CN_CU_MULTI
    if (CU_TAP(d_fire) & bit) {
      const uint32_t dtxn = static_cast<uint32_t>(CU_TAP(d_txn)[p]);
      int d_ch = -1;
      int d_bk_lu = -1;
      int d_ctx_lu = -1;
      v4_lookup_chain_by_txn(st, root, dtxn, d_ch, d_bk_lu, d_ctx_lu);
      const std::string dex = ",\"drain_txn\":\"" + v4_hex_u32(dtxn) + "\"";
      emit_st([&](std::ostream& o) {
                if (mapped) v4_owner_for_ctx(o, root, owner_c, 0u, false);
                else o << "null";
              },
              d_ch, static_cast<int>(CU_TAP(d_bank)[p]), -1, 0ull, -1, 0ull, 0u,
              "am_drain", static_cast<int>(CU_TAP(d_row)[p]), CU_TAP(d_data)[p],
              -1, 0u, stall_mask, nullptr, -1, false, 0u, nullptr, dex);
    }
#else
    if (V4_TAP(n1_d_fire)) {
      const bool dhit = V4_TAP(n1_d_hit) != 0;
      const uint32_t dctx = dhit ? (V4_TAP(n1_d_ctx) ? 1u : 0u) : owner_c;
      const uint64_t dgen = V4_TAP(n1_d_gen);
      const std::string dex =
          ",\"drain_txn\":\"" + v4_hex_u32(static_cast<uint32_t>(V4_TAP(n1_d_txn))) + "\"";
      emit_st([&](std::ostream& o) {
                if (dhit) v4_owner_for_ctx(o, root, dctx, dgen, true);
                else if (mapped) v4_owner_for_ctx(o, root, owner_c, 0u, false);
                else o << "null";
              },
              dhit ? static_cast<int>(V4_TAP(n1_d_chain)) : -1,
              static_cast<int>(V4_TAP(n1_d_bank)),
              -1, 0ull, -1, 0ull, 0u, "am_drain",
              static_cast<int>(V4_TAP(n1_d_row)), V4_TAP(n1_d_data),
              -1, 0u, stall_mask, nullptr, -1, false, 0u, nullptr, dex);
    }
#endif

    // At most ONE stall_only row per leased/mapped instance per edge (zero 4x block inflation).
    if (!emitted && mapped && (V4_TAP(any_stall)[p][0] != 0)) {
      emit_st([&](std::ostream& o) { v4_owner_for_ctx(o, root, owner_c, 0u, false); },
              -1, -1, -1, 0ull, -1, 0ull, 0u, "stall_only", -1, 0u, -1, 0u, stall_mask);
    }
  }
}

// ---- Stream 3: probe/uce_issue.jsonl (cn_cu_v4_uce_issue/v1) ----
template <typename Root>
void v4_tick_uce_issue(CuV4ProbeState& st, CnSim* sim, Root* root, uint64_t edge) {
  auto& s = st.streams[3];
  if (s.io_error || s.overflow) return;
  const uint32_t seq_lsb = V4_TAP(tag_seq_lsb);
  const uint32_t gen_lsb = V4_TAP(tag_gen_lsb);

  auto emit_uce = [&](uint32_t lane, auto&& write_owner, const char* stage,
                      uint32_t op_seq, bool has_pc, uint32_t pc,
                      bool has_insn, uint32_t insn, bool has_tag, uint64_t ptag,
                      const char* vr, const char* ret_src = nullptr) {
    if (!v4_stream_edge_open(s, edge, 1u)) {
      s.overflow = true;
      return;
    }
    std::ostringstream out;
    out << "{\"seq\":" << s.count << ",\"edge\":" << edge
        << ",\"run\":\"" << s.run << "\",\"lane\":" << lane << ",\"owner\":";
    write_owner(out);
    out << ",\"stage\":\"" << stage << "\",\"op_seq\":" << op_seq << ",\"pc\":";
    if (has_pc) out << '"' << v4_hex_u32(pc) << '"'; else out << "null";
    out << ",\"insn_word\":";
    if (has_insn) out << '"' << v4_hex_u32(insn) << '"'; else out << "null";
    out << ",\"parent_tag\":";
    if (has_tag) out << '"' << v4_hex_u64(ptag) << '"'; else out << "null";
    out << ",\"valid_ready\":\"" << vr << '"';
    if (ret_src != nullptr) out << ",\"return_source\":\"" << ret_src << '"';
    out << '}';
    v4_stream_write_row(s, out.str());
  };

  // 1. Dispatch issue (valid && ready) and stall (valid && !ready).
  const uint32_t issue_ctx = PR_TAP(core_issue_ctx);
  const uint32_t dvalid = PR_TAP(disp_valid);
  const uint32_t dready = PR_TAP(disp_ready);
  for (uint32_t l = 0; l < 4u; ++l) {
    if (!((dvalid >> l) & 1u)) continue;
    const bool rdy = ((dready >> l) & 1u) != 0u;
    const uint32_t pc = static_cast<uint32_t>(cn041_bits(PR_TAP(disp_pc_flat), l * 32u, 32u));
    const uint32_t insn = static_cast<uint32_t>(cn041_bits(PR_TAP(disp_inst_flat), l * 32u, 32u));
    const uint32_t opseq = static_cast<uint32_t>(cn041_bits(PR_TAP(disp_opseq_flat), l * 32u, 32u));
    emit_uce(l, [&](std::ostream& o) { v4_owner_for_ctx(o, root, issue_ctx, 0u, false); },
             rdy ? "issue" : "stall", opseq, true, pc, true, insn, false, 0ull,
             rdy ? "11" : "10");
  }

  // 2. E2 tile accepts.
  for (size_t l = 0; l < CU_TAP(e2_tag).size(); ++l) {
    if (!((CU_TAP(e2) >> l) & 1U)) continue;
    const uint64_t tag = CU_TAP(e2_tag)[l];
    const uint32_t c = CU_TAP(e2_ctx)[l] ? 1u : 0u;
    const uint32_t opseq = static_cast<uint32_t>((tag >> seq_lsb) & 0xffffffffull);
    const uint64_t gen = (tag >> gen_lsb) & 0xffffull;
    emit_uce(static_cast<uint32_t>(l),
             [&](std::ostream& o) { v4_owner_for_ctx(o, root, c, gen, true); },
             "e2_accept", opseq, true, CU_TAP(e2_pc)[l], false, 0u, true, tag, "11");
  }

  // 3. Engine returns (scalar LSU, vector LSU, non-VME RVV PU, VME vmert/drain).
  for (uint32_t c = 0; c < 2u; ++c) {
    const unsigned bit = 1u << c;
    if (V4_TAP(srsp_fire) & bit) {
      uint32_t sl = c; uint16_t gn = 0; uint32_t sq = 0; uint8_t sb = 0;
      v4_decode_lsu88(V4_TAP(srsp_owner)[c], sl, gn, sq, sb);
      emit_uce(c, [&](std::ostream& o) { v4_owner_for_ctx(o, root, sl, gn, true); },
               "return", sq, true, V4_TAP(srsp_pc)[c], false, 0u, false, 0ull,
               "11", "scalar_lsu");
    }
    if (V4_TAP(vrsp_fire) & bit) {
      uint32_t sl = c; uint16_t gn = 0; uint32_t sq = 0; uint8_t sb = 0;
      v4_decode_lsu88(V4_TAP(vrsp_owner)[c], sl, gn, sq, sb);
      emit_uce(2u + c, [&](std::ostream& o) { v4_owner_for_ctx(o, root, sl, gn, true); },
               "return", sq, true, V4_TAP(bact_v_pc)[c], false, 0u, false, 0ull,
               "11", "vec_lsu");
    }
  }
  for (size_t u = 0; u < V4_TAP(rvv_pu_tag).size(); ++u) {
    if (!((V4_TAP(rvv_pu_fire) >> u) & 1U)) continue;
    const uint64_t tag = V4_TAP(rvv_pu_tag)[u];
    const uint32_t c = V4_TAP(rvv_pu_ctx)[u];
    const uint32_t opseq = static_cast<uint32_t>((tag >> seq_lsb) & 0xffffffffull);
    const uint64_t gen = (tag >> gen_lsb) & 0xffffull;
    emit_uce(static_cast<uint32_t>(u),
             [&](std::ostream& o) { v4_owner_for_ctx(o, root, c, gen, true); },
             "return", opseq, false, 0u, false, 0u, true, tag, "11", "rvv_pu");
  }
#ifdef CN_CU_MULTI
  for (uint32_t p = 0; p < st.instances; ++p) {
    const unsigned bit = 1u << p;
    if (CU_TAP(vmert) & bit) {
      const uint64_t tag = CU_TAP(vmert_tag)[p];
      const uint32_t c = static_cast<uint32_t>(tag & 1ull);
      const uint32_t opseq = static_cast<uint32_t>((tag >> seq_lsb) & 0xffffffffull);
      const uint64_t gen = (tag >> gen_lsb) & 0xffffull;
      emit_uce(p, [&](std::ostream& o) { v4_owner_for_ctx(o, root, c, gen, true); },
               "return", opseq, false, 0u, false, 0u, true, tag, "11", "vme_rt");
    }
    if (CU_TAP(writeback) & bit) {
      const uint64_t tag = CU_TAP(writeback_tag)[p];
      const uint32_t c = static_cast<uint32_t>(tag & 1ull);
      const uint32_t opseq = static_cast<uint32_t>((tag >> seq_lsb) & 0xffffffffull);
      const uint64_t gen = (tag >> gen_lsb) & 0xffffull;
      emit_uce(p, [&](std::ostream& o) { v4_owner_for_ctx(o, root, c, gen, true); },
               "return", opseq, false, 0u, false, 0u, true, tag, "11", "vme_drain");
    }
  }
#else
  if (V4_TAP(n1_vmert)) {
    const uint64_t tag = V4_TAP(n1_vmert_tag);
    const uint32_t c = static_cast<uint32_t>(tag & 1ull);
    const uint32_t opseq = static_cast<uint32_t>((tag >> seq_lsb) & 0xffffffffull);
    const uint64_t gen = (tag >> gen_lsb) & 0xffffull;
    emit_uce(0u, [&](std::ostream& o) { v4_owner_for_ctx(o, root, c, gen, true); },
             "return", opseq, false, 0u, false, 0u, true, tag, "11", "vme_rt");
  }
  if (V4_TAP(n1_drain_fire)) {
    const uint64_t tag = V4_TAP(n1_drain_tag);
    const uint32_t c = static_cast<uint32_t>(tag & 1ull);
    const uint32_t opseq = static_cast<uint32_t>((tag >> seq_lsb) & 0xffffffffull);
    const uint64_t gen = (tag >> gen_lsb) & 0xffffull;
    emit_uce(0u, [&](std::ostream& o) { v4_owner_for_ctx(o, root, c, gen, true); },
             "return", opseq, false, 0u, false, 0u, true, tag, "11", "vme_drain");
  }
#endif

  // 4. Architectural retirements (exact same P1 snapshot as bp_tick).
  const uint32_t rvalid = sim->top->retire_valid_o;
  for (uint32_t slot = 0; slot < 16u; ++slot) {
    if (!((rvalid >> slot) & 1u)) continue;
    const uint32_t base = slot * 512u;
    const uint32_t ctx = static_cast<uint32_t>(cn041_bits(sim->top->retire_records_o, base + 0u, 32u));
    const uint32_t gen = static_cast<uint32_t>(cn041_bits(sim->top->retire_records_o, base + 32u, 32u));
    const uint32_t opseq = static_cast<uint32_t>(cn041_bits(sim->top->retire_records_o, base + 64u, 32u));
    const uint32_t pc = static_cast<uint32_t>(cn041_bits(sim->top->retire_records_o, base + 128u, 32u));
    const uint32_t insn = static_cast<uint32_t>(cn041_bits(sim->top->retire_records_o, base + 160u, 32u));
    emit_uce(slot % 4u, [&](std::ostream& o) { v4_owner_for_ctx(o, root, ctx, gen, true); },
             "retire", opseq, true, pc, true, insn, false, 0ull, "11");
  }
}

// ---- Stream 4: probe/mfe_w6.jsonl (cn_cu_v4_mfe_w6/v1) ----
template <typename Root>
void v4_tick_mfe_w6(CuV4ProbeState& st, Root* root, uint64_t edge) {
  auto& s = st.streams[4];
  if (s.io_error || s.overflow) return;

  auto emit_mw = [&](auto&& write_owner, uint32_t sel, uint64_t txnid,
                     const char* kind, const char* dir, uint32_t foff,
                     uint32_t l2off, uint32_t blen, unsigned rack,
                     uint64_t term_id, uint32_t w6st, bool has_wev, uint64_t wev) {
    if (!v4_stream_edge_open(s, edge, 1u)) {
      s.overflow = true;
      return;
    }
    std::ostringstream out;
    out << "{\"seq\":" << s.count << ",\"edge\":" << edge
        << ",\"run\":\"" << s.run << "\",\"owner\":";
    write_owner(out);
    out << ",\"selector\":" << sel
        << ",\"txn_id\":\"" << v4_hex_u64(txnid)
        << "\",\"event_kind\":\"" << kind
        << "\",\"direction\":\"" << dir
        << "\",\"frame_offset\":" << foff
        << ",\"l2_offset\":" << l2off
        << ",\"byte_length\":" << blen
        << ",\"remote_ack\":" << rack
        << ",\"terminal_id\":\"" << v4_hex_u64(term_id)
        << "\",\"w6_state\":" << w6st << ",\"wait_event\":";
    if (has_wev) out << '"' << v4_hex_u64(wev) << '"'; else out << "null";
    out << '}';
    v4_stream_write_row(s, out.str());
  };

  auto ev_pack = [](const auto& key) -> uint64_t {
    const uint64_t slot = cn041_bits(key, 2u + 2u * 64u, 64u);
    const uint64_t inc = cn041_bits(key, 2u + 0u * 64u, 64u);
    return ((slot & 0xffffffffull) << 32) | (inc & 0xffffffffull);
  };

  if (CU_TAP(submit)) {
    const bool inb = CU_TAP(submit_in) != 0;
    emit_mw([&](std::ostream& o) { v4_owner_from_512(o, CU_TAP(submit_owner)); },
            CU_TAP(phase_index), CU_TAP(submit_tag), "submit",
            inb ? "inbound" : "outbound", CU_TAP(submit_local),
            CU_TAP(submit_l2), CU_TAP(submit_length), 0u,
            ((CU_TAP(event) & 0xffffffffull) << 32) | (CU_TAP(inc) & 0xffffffffull),
            0u, false, 0ull);
  }
  if (CU_TAP(remote_req)) {
    const unsigned r = CU_TAP(req_pick);
    const bool inb = ((CU_TAP(in) >> r) & 1U) != 0U;
    emit_mw([&](std::ostream& o) { v4_mfe_owner_for_slot(o, root, r); },
            r, CU_TAP(parent)[r], "seg_req", inb ? "inbound" : "outbound",
            CU_TAP(local)[r], CU_TAP(l2)[r], CU_TAP(length)[r], 0u,
            CU_TAP(wire)[r], 0u, false, 0ull);
  }
  if (CU_TAP(local_req)) {
    const unsigned r = CU_TAP(lreq_pick);
    const bool inb = ((CU_TAP(in) >> r) & 1U) != 0U;
    emit_mw([&](std::ostream& o) { v4_mfe_owner_for_slot(o, root, r); },
            r, CU_TAP(parent)[r], "seg_req", inb ? "inbound" : "outbound",
            CU_TAP(local)[r], CU_TAP(l2)[r], CU_TAP(length)[r], 0u,
            CU_TAP(wire)[r], 0u, false, 0ull);
  }
  if (CU_TAP(remote_rsp) && CU_TAP(remote_match)) {
    const unsigned r = CU_TAP(rsp_pick);
    const bool inb = ((CU_TAP(in) >> r) & 1U) != 0U;
    const bool ok_wr = (!inb) && (CU_TAP(remote_status) == 0u);
    // P1 pre-edge: r_moved has NOT incremented yet -> pre-increment segment offsets.
    // Outbound write response with status==0 is the exact once-per-segment remote_write_ack.
    emit_mw([&](std::ostream& o) { v4_mfe_owner_for_slot(o, root, r); },
            r, CU_TAP(parent)[r], ok_wr ? "remote_write_ack" : "seg_resp",
            inb ? "inbound" : "outbound",
            V4_TAP(mfe_local)[r] + V4_TAP(mfe_moved)[r],
            V4_TAP(mfe_boff)[r] + V4_TAP(mfe_moved)[r],
            CU_TAP(length)[r], ok_wr ? 1u : 0u,
            CU_TAP(wire)[r], CU_TAP(remote_status), false, 0ull);
  }
  if (CU_TAP(local_rsp) && CU_TAP(local_match)) {
    const unsigned r = CU_TAP(lrsp_pick);
    const bool inb = ((CU_TAP(in) >> r) & 1U) != 0U;
    emit_mw([&](std::ostream& o) { v4_mfe_owner_for_slot(o, root, r); },
            r, CU_TAP(parent)[r], "local_close", inb ? "inbound" : "outbound",
            V4_TAP(mfe_local)[r] + V4_TAP(mfe_moved)[r],
            V4_TAP(mfe_boff)[r] + V4_TAP(mfe_moved)[r],
            CU_TAP(length)[r], 0u, CU_TAP(wire)[r], CU_TAP(local_status),
            false, 0ull);
  }
  if (CU_TAP(remote_ack)) {
    const unsigned r = CU_TAP(ack_pick);
    const bool inb = ((CU_TAP(in) >> r) & 1U) != 0U;
    // MFE TERMINAL_ACK wire handshake (T2G): NEVER remote_write_ack and NEVER remote_ack=1.
    emit_mw([&](std::ostream& o) { v4_mfe_owner_for_slot(o, root, r); },
            r, CU_TAP(parent)[r], "seg_resp", inb ? "inbound" : "outbound",
            V4_TAP(mfe_local)[r], V4_TAP(mfe_boff)[r], V4_TAP(mfe_moved)[r],
            0u, CU_TAP(wire)[r], CU_TAP(ack_status), false, 0ull);
  }
  if (V4_TAP(w6_alloc)) {
    emit_mw([&](std::ostream& o) { v4_owner_from_512(o, V4_TAP(w6_alloc_owner)); },
            0u, V4_TAP(w6_alloc_tag), "terminal_alloc", "control",
            0u, 0u, 0u, 0u, ev_pack(V4_TAP(w6_alloc_key)), 0u, false, 0ull);
  }
  if (V4_TAP(w6_fire)) {
    const unsigned src = V4_TAP(w6_source);
    const uint64_t tid = ev_pack(V4_TAP(w6_key));
    const uint32_t kctx = static_cast<uint32_t>(cn041_bits(V4_TAP(w6_key), 2u + 4u * 64u, 64u));
    const uint64_t kgen = cn041_bits(V4_TAP(w6_key), 2u + 3u * 64u, 64u);
    emit_mw([&](std::ostream& o) {
              if ((src & 1u) != 0u) v4_owner_from_512(o, V4_TAP(w6_pub_owner));
              else v4_owner_for_ctx(o, root, kctx, kgen, true);
            },
            src, ((src & 1u) != 0u) ? V4_TAP(w6_pub_tag) : 0u, "terminal_store", "control",
            0u, 0u, 0u, 0u, tid, V4_TAP(w6_status), false, 0ull);
  }
  if (V4_TAP(w6_wait_park)) {
    const uint64_t wev = ev_pack(V4_TAP(w6_wait_key));
    emit_mw([&](std::ostream& o) { v4_owner_from_512(o, V4_TAP(w6_wait_owner)); },
            V4_TAP(w6_wait_ctx) ? 1u : 0u, 0ull, "wait_park", "control",
            0u, 0u, 0u, 0u, wev, 1u, true, wev);
  }
  for (uint32_t c = 0; c < 2u; ++c) {
    if (!((V4_TAP(w6_wait_rel) >> c) & 1U)) continue;
    const uint64_t wev = ev_pack(V4_TAP(w6_wait_rel_key)[c]);
    const unsigned ok = (V4_TAP(w6_wait_rel_ok) >> c) & 1U;
    emit_mw([&](std::ostream& o) { v4_owner_from_512(o, V4_TAP(w6_wait_rel_owner)[c]); },
            c, 0ull, "wait_release", "control", 0u, 0u, 0u, 0u, wev, ok, true, wev);
  }
}

void cu_v4_probe_tick(CnSim* sim) {
  auto* st = sim->v4_probe;
  if (!st) return;
  auto* root = sim->top->rootp;
  const uint64_t edge = sim->posedges + 1u;
  v4_tick_w4_payload(*st, root, edge);
  v4_tick_w1_budget(*st, root, edge);
  v4_tick_stall_and_am(*st, root, edge);
  v4_tick_uce_issue(*st, sim, root, edge);
  v4_tick_mfe_w6(*st, root, edge);
}

void cu_v4_probe_close(CnSim* sim) {
  auto* st = sim->v4_probe;
  if (!st) return;
  for (uint32_t i = 0; i < kV4ProbeStreamCount; ++i) {
    v4_stream_finish(st->streams[i], sim->posedges);
  }
  delete st;
  sim->v4_probe = nullptr;
}

bool v4_valid_host_w1_event_kind(const char* kind) {
  if (!kind || !*kind) return false;
  static constexpr const char* kAllowed[] = {
      "group_plan", "group_hold", "group_bind", "group_final", "group_queue",
      "group_admit", "group_last_use_receipt", "group_last_use_ack",
      "group_cancel", "group_retire", "group_rollback",
  };
  for (const char* a : kAllowed) {
    if (std::strcmp(kind, a) == 0) return true;
  }
  return false;
}

#undef V4_TAP
#undef CU_TAP
#undef PR_TAP

}  // namespace

// Read-only V4 §6 side-stream capture opener: strictly before P0 drive/tick,
// independent per-stream negotiated bounds, atomic exclusive-create ("wx").
extern "C" int bp_cu_v4_probe_open_v1(CnSim* sim, const char* probe_dir,
                                      const uint8_t identity[32],
                                      const uint64_t* stream_limits,
                                      uint32_t stream_count) {
  if (!sim || !probe_dir || !*probe_dir || !identity || !stream_limits ||
      stream_count != kV4ProbeStreamCount) {
    return CN_ERR_ARGS;
  }
  if (!cu_capture_fresh(sim) || sim->v4_probe != nullptr) {
    return CN_ERR_STATE;
  }
  const std::string run = cu_hex_digest(identity);
  if (sim->cu_capture != nullptr && sim->cu_capture->run != run) {
    return CN_ERR_ARGS;
  }
  for (uint32_t i = 0; i < kV4ProbeStreamCount * 4u; ++i) {
    if (stream_limits[i] == 0u) return CN_ERR_ARGS;
  }
  auto* st = new CuV4ProbeState();
  st->run = run;
  st->instances = sim->top->cu_hw_instances_o32;
  std::string opened_paths[kV4ProbeStreamCount];
  bool ok = true;
  for (uint32_t i = 0; i < kV4ProbeStreamCount; ++i) {
    const uint64_t max_edges = stream_limits[i * 4u + 0u];
    const uint64_t max_recs = stream_limits[i * 4u + 1u];
    const uint64_t max_row = stream_limits[i * 4u + 2u];
    const uint64_t max_total = stream_limits[i * 4u + 3u];
    std::ostringstream req;
    req << "{\"max_edge_records\": " << max_recs
        << ", \"max_edges\": " << max_edges
        << ", \"max_row_bytes\": " << max_row
        << ", \"max_total_bytes\": " << max_total
        << ", \"run\": \"" << run
        << "\", \"stream\": \"" << kV4StreamNames[i] << "\"}";
    const std::string req_bytes = req.str();
    uint8_t sha[32];
    cn_sha256(reinterpret_cast<const uint8_t*>(req_bytes.data()),
              req_bytes.size(), sha);
    const std::string req_digest = cu_hex_digest(sha);
    const std::string path = std::string(probe_dir) + "/" + kV4StreamNames[i] + ".jsonl";
    FILE* f = std::fopen(path.c_str(), "wx");
    if (!f) {
      ok = false;
      break;
    }
    opened_paths[i] = path;
    if (std::fprintf(
            f,
            "{\"schema\":\"%s\",\"family\":\"cn_cu_v4_probe/v1\",\"stream\":\"%s\","
            "\"run_identity_digest\":\"%s\",\"capture_request_digest\":\"%s\","
            "\"tile\":0,\"contexts\":2,\"instances\":%u}\n",
            kV4StreamSchemas[i], kV4StreamNames[i], run.c_str(),
            req_digest.c_str(), st->instances) < 0 ||
        std::fflush(f) != 0) {
      std::fclose(f);
      ok = false;
      break;
    }
    auto& s = st->streams[i];
    s.file = f;
    s.name = kV4StreamNames[i];
    s.schema = kV4StreamSchemas[i];
    s.run = run;
    s.request_digest = req_digest;
    s.max_edges = max_edges;
    s.max_records = max_recs;
    s.max_row_bytes = max_row;
    s.remaining_bytes = max_total;
  }
  if (!ok) {
    for (uint32_t i = 0; i < kV4ProbeStreamCount; ++i) {
      if (st->streams[i].file != nullptr) {
        std::fclose(st->streams[i].file);
        st->streams[i].file = nullptr;
      }
      if (!opened_paths[i].empty()) {
        std::remove(opened_paths[i].c_str());
      }
    }
    delete st;
    return CN_ERR_ARGS;
  }
  sim->v4_probe = st;
  return CN_OK;
}

// Read-only host Group W1 observation event logger into w1_budget.jsonl.
// Never mutates DUT state, clocks, or credits; stream overflow returns CN_OK (no backpressure).
extern "C" int bp_cu_v4_probe_w1_event_v1(
    CnSim* sim, int64_t link_beat, uint64_t ctx_slot, uint64_t ctx_gen,
    uint64_t launch_gen, uint64_t root_launch_gen, uint64_t dispatch_ord,
    uint64_t task_id, uint64_t ctx_handle, const char* event_kind,
    uint64_t program_epoch, uint64_t ticket_key, uint32_t reserved_pairs,
    uint32_t free_pairs, uint32_t reserved_terminals, uint32_t free_terminals,
    uint32_t phase_grant_mask, uint32_t last_use_locked, int64_t host_cycle) {
  if (!sim || !sim->v4_probe) return CN_ERR_STATE;
  if (!v4_valid_host_w1_event_kind(event_kind)) return CN_ERR_ARGS;
  auto& s = sim->v4_probe->streams[1];
  if (s.io_error || s.overflow) return CN_OK;
  const bool unmapped = (link_beat < 0);
  if (!unmapped) {
    const uint64_t e = sim->posedges;
    if (e == 0u || !v4_stream_edge_open(s, e, 1u)) {
      if (e > 0u) s.overflow = true;
      return (e == 0u) ? CN_ERR_ARGS : CN_OK;
    }
  } else {
    if (host_cycle < 0) return CN_ERR_ARGS;
    if (s.count >= s.max_records) {
      s.overflow = true;
      return CN_OK;
    }
  }
  std::ostringstream out;
  out << "{\"seq\":" << s.count << ",\"edge\":";
  if (unmapped) out << "null,\"link_beat\":null";
  else out << sim->posedges << ",\"link_beat\":" << link_beat;
  out << ",\"run\":\"" << s.run << "\",\"owner\":";
  v4_owner_explicit(out, 0u, ctx_slot, ctx_gen, launch_gen, root_launch_gen,
                    dispatch_ord, task_id, ctx_handle);
  out << ",\"event_kind\":\"" << event_kind
      << "\",\"program_epoch\":\"" << v4_hex_u64(program_epoch)
      << "\",\"ticket_key\":\"" << v4_hex_u64(ticket_key)
      << "\",\"reserved_pairs\":" << reserved_pairs
      << ",\"free_pairs\":" << free_pairs
      << ",\"reserved_terminals\":" << reserved_terminals
      << ",\"free_terminals\":" << free_terminals
      << ",\"phase_grant_mask\":\"" << v4_hex_u32(phase_grant_mask)
      << "\",\"last_use_locked\":" << (last_use_locked ? 1u : 0u);
  if (unmapped) out << ",\"host_cycle\":" << host_cycle;
  out << '}';
  v4_stream_write_row(s, out.str());
  return CN_OK;
}

#endif  // CN_V4_PROBE_FRAMING_ONLY
