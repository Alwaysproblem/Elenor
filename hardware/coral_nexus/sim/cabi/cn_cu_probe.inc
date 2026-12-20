// T012-A observation-only extension of the CU execution library. No DUT writes,
// clocks, queue credits or callbacks. A saturated capture stops writing, not executing.
#include <sstream>
#include <string>

struct CuEdgeCapture {
  FILE* file;
  std::string run;  // native runs use the manifest SHA-256 as their run key
  std::string request;  // digest of the negotiated bounds charged to this stream
  uint64_t edges, records, row_bytes, remaining;
  uint64_t count = 0;
  bool overflow = false;
  bool io_error = false;
#ifndef CN_CU_MULTI
  CuEdgeCapture* dense = nullptr;  // T043-N companion of the same handle, at most one
#endif
};

namespace {
std::string cu_hex_digest(const uint8_t* data) {
  constexpr char hex[] = "0123456789abcdef";
  std::string value;
  for (unsigned i = 0; i < 32; ++i) {
    value += hex[data[i] >> 4];
    value += hex[data[i] & 15];
  }
  return value;
}

// Negotiation is handle-local and strictly before the first accepted drive/tick,
// shared by the v1 capture and its companion. No change to the sealed functional ABI.
bool cu_capture_fresh(const CnSim* sim) {
  return sim->exec_session && !sim->drives && !sim->ticks && !sim->drive_frozen;
}

// Exclusive create: neither a prior window nor the v1 file of the same handle
// can be opened a second time. The header is the v1 framing for the given schema.
FILE* cu_capture_file(const char* path, const char* schema, const std::string& run,
                      const std::string& request) {
  FILE* f = std::fopen(path, "wx");  // never overwrite a prior window
  if (!f) return nullptr;
  if (std::fprintf(f, "{\"schema\":\"%s\",\"run_identity_digest\":\"%s\",\"capture_request_digest\":\"%s\"}\n",
                   schema, run.c_str(), request.c_str()) < 0 ||
      std::fflush(f) != 0) {
    std::fclose(f);
    return nullptr;
  }
  return f;
}

// Every stream is charged to its own copy of the negotiated bounds.
bool cu_edge_open(const CuEdgeCapture& c, uint64_t edge, uint64_t rows) {
  return edge < c.edges && edge <= UINT32_MAX && rows <= c.records - c.count;
}

bool cu_write_row(CuEdgeCapture& c, const std::string& line) {
  if (line.size() > c.row_bytes || line.size() > c.remaining) {
    c.overflow = true;
    return false;
  }
  if (std::fwrite(line.data(), 1, line.size(), c.file) != line.size() ||
      std::fputc('\n', c.file) == EOF) {
    c.io_error = true;
    return false;
  }
  ++c.count;
  c.remaining -= line.size();
  return true;
}

// No trailer after a write failure: an untrusted file must not end in what
// looks like a controlled close.
bool cu_capture_finish(CuEdgeCapture& c, bool complete, bool overflow) {
  bool ok = !c.io_error && std::fflush(c.file) == 0 && !std::ferror(c.file);
  if (ok) {
    const char* extra = complete ? "" : (overflow ? ",\"overflow\":true,\"incomplete\":true" : ",\"incomplete\":true");
    ok = std::fprintf(c.file, "{\"complete\":%s,\"records\":%llu%s}\n", complete ? "true" : "false",
                      (unsigned long long)c.count, extra) >= 0;
  }
  return std::fclose(c.file) == 0 && ok;
}

template <typename T>
void cu_owner(std::ostream& out, const T& flat, unsigned base = 0) {
  uint64_t w[8];
  cn041_owner_words(flat, base, w);
  out << "{\"tile_id\":" << w[7] << ",\"ctx_slot\":" << w[6]
      << ",\"ctx_generation\":" << w[5] << ",\"task_key\":{\"launch_generation\":" << w[4]
      << ",\"root_launch_generation\":" << w[3] << ",\"dispatch_ordinal\":" << w[2]
      << ",\"task_id\":" << w[1] << ",\"context_handle\":" << w[0] << "}}";
}

#define TAP(name) root->coral_tile_scalar_top__DOT__cncu_##name

// Lane-ordered E2 tile accepts and mode checks (classes 4..8) of every Context,
// owned or not: a zero or multiply selected E2 route cannot vanish by filtering.
// The N1 companion keeps each event's identity and the result of its mode check,
// without the multi-instance routing payload.
template <typename Root, bool Dense = false>
bool cu_frontend_lanes(std::ostream& out, Root* root) {
  bool comma = false;
  for (size_t l = 0; l < TAP(e2_tag).size(); ++l) {
    if ((TAP(e2) >> l) & 1U) {
      out << (comma ? "," : "") << "{\"stage\":\"e2\",\"lane\":" << l
          << ",\"tag\":" << TAP(e2_tag)[l] << ",\"ctx_slot\":" << +TAP(e2_ctx)[l]
          << ",\"pc\":" << TAP(e2_pc)[l] << ",\"class\":" << +TAP(e2_class)[l];
      if constexpr (!Dense) {
        out << ",\"armed\":" << +TAP(e2_armed)[l] << ",\"operation\":" << +TAP(e2_select)[l]
            << ",\"operand_group\":" << +TAP(e2_group)[l] << ",\"instance_mask\":" << +TAP(e2_route)[l]
            << ",\"am_bank\":" << +TAP(e2_bank)[l] << ",\"move_key\":" << TAP(e2_txn)[l];
      }
      out << '}';
      comma = true;
    }
    if ((TAP(mode) >> l) & 1U) {
      out << (comma ? "," : "") << "{\"stage\":\"mode\",\"lane\":" << l
          << ",\"tag\":" << TAP(mode_tag)[l] << ",\"ctx_slot\":" << +TAP(mode_ctx)[l]
          << ",\"pc\":" << TAP(mode_pc)[l] << ",\"class\":" << +TAP(mode_class)[l]
          << ",\"accepted\":" << ((TAP(mode_ok) >> l) & 1U) << ",\"mt_index\":" << +TAP(mode_mt)[l]
          << ",\"mtype\":" << TAP(mtype)[l] << ",\"vtype\":" << TAP(vtype)[l];
      if constexpr (Dense) out << ",\"vl\":" << +TAP(mode_vl)[l];
      out << ",\"drain_row\":" << TAP(drain_row)[l] << '}';
      comma = true;
    }
  }
  return comma;
}

#ifdef CN_CU_MULTI
template <typename Words>
void cu_words(std::ostream& out, const Words& words) {
  out << '[';
  for (size_t w = 0; w < words.size(); ++w) {
    if (w) out << ',';
    out << words[w];
  }
  out << ']';
}

// Tile-wide buses appear once on instance zero, independently of their target.
template <typename Root>
void cu_frontend(std::ostream& out, Root* root) {
  out << ",\"active_mask\":" << +TAP(active) << ",\"release_mask\":" << +TAP(phase_release)
      << ",\"commit_mask\":" << +TAP(commit) << ",\"flag_mask\":" << +TAP(flags)
      << ",\"busy_mask\":" << +TAP(busy) << ",\"frontend\":[";
  bool comma = cu_frontend_lanes(out, root);
  for (size_t r = 0; r < TAP(rv_seq).size(); ++r) {
    if (!(TAP(rv_done) & (1U << r))) continue;
    out << (comma ? "," : "") << "{\"stage\":\"rv_done\",\"lane\":" << r
        << ",\"ctx_slot\":" << +TAP(rv_ctx)[r] << ",\"ctx_generation\":" << +TAP(rv_gen)[r]
        << ",\"op_seq\":" << TAP(rv_seq)[r] << '}';
    comma = true;
  }
  for (size_t c = 0; c < TAP(wait_ctx).size(); ++c) {
    if (!(TAP(wait_success) & (1U << c))) continue;
    out << (comma ? "," : "") << "{\"stage\":\"wait_success\",\"ctx_slot\":" << TAP(wait_ctx)[c]
        << ",\"ctx_generation\":" << TAP(wait_gen)[c] << ",\"logical_slot\":" << TAP(wait_slot)[c]
        << ",\"incarnation\":" << TAP(wait_inc)[c] << ",\"frame_generation\":" << TAP(wait_frame)[c] << '}';
    comma = true;
  }
  out << ']';
}

// P1 sample: inputs and handshakes refer to this edge, registered outputs
// to state already visible at it. Never infer a completion from a count drop.
template <typename Root>
void cu_closure(std::ostream& out, Root* root) {
  out << ",\"closure\":[";
  bool comma = false;
  auto start = [&](const char* stage) {
    out << (comma ? "," : "") << "{\"stage\":\"" << stage << '"';
    comma = true;
  };
  // c033_event_pkg::event_key_t: scope in the low two bits, then six
  // full words from seq up to tile_id. Do not narrow a generation to a tag.
  auto event = [&](const char* stage, const auto& key) {
    start(stage);
    auto word = [&](unsigned i) { return cn041_bits(key, 2 + i * 64, 64); };
    out << ",\"tile_id\":" << word(5) << ",\"ctx_slot\":" << word(4)
        << ",\"ctx_generation\":" << word(3) << ",\"logical_slot\":" << word(2)
        << ",\"frame_generation\":" << word(1) << ",\"incarnation\":" << word(0)
        << ",\"scope\":" << cn041_bits(key, 0, 2);
  };
  const size_t routes_per_ctx = TAP(route).size() / TAP(ticket_gen).size();
  const size_t slots_per_ctx = TAP(map).size() / TAP(ticket_gen).size();
  for (size_t c = 0; c < TAP(ticket_gen).size(); ++c) {
    const unsigned bit = 1U << c;
    start("state");
    out << ",\"ctx_slot\":" << c << ",\"ctx_generation\":" << TAP(ticket_gen)[c]
        << ",\"core_generation\":" << TAP(core_gen)[c] << ",\"busy\":" << TAP(close_busy)[c]
        << ",\"rob_space\":" << cn041_bits(root->coral_tile_scalar_top__DOT__cnpr_robspace_flat, 5 * c, 5)
        << ",\"flags\":" << TAP(close_flags)[c] << ",\"matrix_count\":" << +TAP(matrix_count)[c]
        << ",\"settle_count\":" << +TAP(settle_count)[c] << ",\"late_delta\":" << +TAP(late_delta)[c]
        << ",\"late_count\":" << TAP(late_count)[c] << '}';
    if (TAP(isolate) & bit) {
      start("isolate");
      out << ",\"ctx_slot\":" << c << ",\"tag\":" << TAP(isolate_tag)[c] << '}';
    }
    if (TAP(wait_release) & bit) {
      event("wait_release", TAP(release_key)[c]);
      out << ",\"ok\":" << ((TAP(wait_release_ok) >> c) & 1U) << '}';
    }
    auto phase = [&](const char* stage) {
      start(stage);
      out << ",\"ctx_slot\":" << c << ",\"ctx_generation\":" << TAP(lease_gen)[c]
          << ",\"phase_generation\":" << TAP(phase)[c];
    };
    if (TAP(phase_ack) & bit) {
      phase("phase_ack");
      out << '}';
    }
    // Walk source slots, not mapped instances: an orphaned END/abort
    // must remain visible to the checker even if its route is zero.
    for (size_t s = 0; s < routes_per_ctx; ++s) {
      const size_t i = routes_per_ctx * c + s;
      auto close = [&](unsigned abort) {
        phase("sf");
        out << ",\"logical_chain\":" << +TAP(chain)[i] << ",\"logical_slot\":" << s % slots_per_ctx
            << ",\"am_bank\":" << +TAP(am_bank)[i] << ",\"instance_mask\":" << +TAP(route)[i]
            << ",\"move_key\":" << TAP(chain_tag)[i] << ",\"abort\":" << abort << '}';
      };
      if (TAP(end)[i]) close(0);
      if (TAP(abort_chain)[i]) close(1);
    }
  }
  if (TAP(tracker_fault)) {
    start("tracker_fault");
    out << '}';
  }
  for (size_t l = 0; l < TAP(reject_tag).size(); ++l) {
    if (!(TAP(reject) & (1U << l))) continue;
    start("reject");
    out << ",\"lane\":" << l << ",\"ctx_slot\":" << +TAP(reject_ctx)[l]
        << ",\"ctx_generation\":" << TAP(reject_gen)[l] << ",\"tag\":" << TAP(reject_tag)[l] << '}';
  }
  if (TAP(bank_release)) {
    start("bank_release");
    out << ",\"move_key\":" << TAP(release_txn) << '}';
  }
  if (TAP(alloc)) {
    event("alloc", TAP(alloc_key));
    out << ",\"producer\":" << TAP(alloc_prod) << ",\"move_key\":" << TAP(alloc_tag)
        << ",\"kind\":" << +TAP(alloc_kind) << '}';
  }
  auto completion = [&](uint64_t producer, unsigned status, uint64_t error, bool source_zero) {
    out << ",\"producer\":" << producer << ",\"status\":" << status << ",\"error_code\":" << error
        << ",\"move_key\":";
    if (source_zero && TAP(offer) && TAP(pub_selected)) out << TAP(pub_tag);
    else out << "null";
  };
  if (TAP(offer) || TAP(stored) || TAP(refused) || TAP(collision)) {
    event("offer", TAP(offer_key));
    completion(TAP(offer_prod), TAP(offer_status), TAP(offer_error), true);
    out << ",\"tx\":" << +TAP(tx) << ",\"stored\":" << +TAP(stored)
        << ",\"refused\":" << +TAP(refused) << ",\"collision\":" << +TAP(collision) << '}';
  }
  if (TAP(w6_fire)) {
    event("w6", TAP(w6_key));
    completion(TAP(w6_prod), TAP(w6_status), TAP(w6_error), TAP(w6_source) == 1);
    out << ",\"source_mask\":" << +TAP(w6_source) << ",\"apply\":" << +TAP(w6_apply) << '}';
  }
  if (TAP(wait)) {
    event("wait", TAP(wait_key));
    out << ",\"park\":" << +TAP(wait_park) << ",\"ok\":" << +TAP(wait_ok)
        << ",\"fail\":" << +TAP(wait_fail) << '}';
  }
  for (size_t r = 0; r < TAP(rv_seq).size(); ++r) {
    if (!(TAP(stop) & (1U << r))) continue;
    start("stop");
    out << ",\"ctx_slot\":" << +TAP(rv_ctx)[r] << ",\"ctx_generation\":" << TAP(rv_gen)[r]
        << ",\"op_seq\":" << TAP(rv_seq)[r] << '}';
  }

#define CU_EP_TAP(name) root->coral_tile_scalar_top__DOT__cnpr_ep_##name
  auto task = [&](const char* stage, const auto& owner, unsigned offset = 0) {
    start(stage);
    out << ",\"owner\":";
    cu_owner(out, owner, offset);
  };
  auto command = [&](const char* stage) { task(stage, CU_EP_TAP(cmd_owner_flat)); };
  if (TAP(task_start)) {
    command("task_start");
    out << '}';
  }
  if (TAP(task_drain)) {
    command("task_drain");
    out << ",\"drain_seq\":" << TAP(task_seq) << ",\"exec_drained\":" << +CU_EP_TAP(cmd_exec_drained)
        << ",\"no_old_inflight\":" << +CU_EP_TAP(cmd_no_old_inflight)
        << ",\"region_ended\":" << +CU_EP_TAP(cmd_region_ended) << '}';
  }
  if (TAP(task_retire)) {
    command("task_retire");
    out << '}';
  }
  if (TAP(task_finish)) {
    command("task_finish");
    out << ",\"status\":" << +CU_EP_TAP(fin_status) << ",\"first_fault_ref\":" << CU_EP_TAP(fin_ref)
        << ",\"local_reclaimed\":" << +TAP(task_reclaimed) << ",\"w4_closed\":" << +TAP(task_w4) << '}';
  }
  if (CU_EP_TAP(cmd_reject)) {
    command("task_reject");
    out << '}';
  }
  if (TAP(task_abort)) {
    task("task_abort", TAP(abort_owner));
    out << ",\"status\":" << +TAP(abort_status) << ",\"first_fault_ref\":" << TAP(abort_ref) << '}';
  }
  if (TAP(task_msg)) {
    task("task_msg", TAP(msg_owner));
    out << ",\"completion\":" << +TAP(msg_completion) << ",\"status\":" << +TAP(msg_status)
        << ",\"first_fault_ref\":" << TAP(msg_ref) << ",\"drain_seq\":" << TAP(msg_seq)
        << ",\"fire\":" << +TAP(msg_ready) << '}';
  }
  if (TAP(retired)) {
    start("retired");
    out << ",\"ctx_slot\":" << TAP(retired_slot) << ",\"ctx_generation\":" << TAP(retired_gen)
        << ",\"frame_generation\":" << TAP(retired_frame) << '}';
  }
  if (TAP(task_clear)) {
    task("task_clear", CU_EP_TAP(ctx_owner_flat), 512U * TAP(clear_ctx));
    out << '}';
  }
#undef CU_EP_TAP
  out << ']';
}

template <typename Root>
void cu_operands(std::ostream& out, Root* root, size_t p) {
  const unsigned bit = 1U << p;
  auto key = [&](unsigned ctx, unsigned gen, uint64_t phase, unsigned block, unsigned group) {
    out << "\"ctx_slot\":" << ctx << ",\"ctx_generation\":" << gen
        << ",\"phase_generation\":" << phase << ",\"block\":" << block
        << ",\"operand_group\":" << group;
  };
  auto producer = [&](uint32_t txn, unsigned side, unsigned row, uint32_t seq) {
    out << ",\"move_key\":" << txn << ",\"side\":" << side << ",\"row\":" << row << ",\"op_seq\":" << seq;
  };
#if defined(CN_CU_R5_EXEC) || defined(CN_CU_V4_EXEC)
  // P1 state of this event's physical group, before allocation or release.
  auto fragment = [&](size_t g, uint64_t incarnation, uint32_t slice, unsigned slot, unsigned rows) {
    out << ",\"fragment\":{\"schema\":\"cn_cu_fragment/v1\",\"incarnation\":" << incarnation
        << ",\"slice_index\":" << slice << ",\"logical_slot\":" << slot << ",\"rows\":" << rows
        << ",\"group_generation\":" << TAP(group_generation)[p][g]
        << ",\"group_live\":" << +TAP(group_live)[p][g] << '}';
  };
#endif
  out << ",\"l_fire\":" << ((TAP(write_fire) >> p) & 1U) << ",\"L\":[";
  if (TAP(l_fire) & bit) {
    out << '{';
    key(TAP(l_ctx)[p], TAP(l_gen)[p], TAP(l_phase)[p], TAP(l_block)[p], TAP(l_group)[p]);
    producer(TAP(l_txn)[p], TAP(l_side)[p], TAP(l_row)[p], TAP(l_seq)[p]);
#if defined(CN_CU_R5_EXEC) || defined(CN_CU_V4_EXEC)
    fragment(TAP(l_group)[p], TAP(l_incarnation)[p], TAP(l_slice)[p], TAP(l_slot)[p], TAP(l_rows)[p]);
#endif
    out << ",\"word\":" << +TAP(l_word)[p] << ",\"data\":" << TAP(l_data)[p]
        << ",\"valid_bytes\":" << TAP(l_bytes)[p] << '}';
  }
  out << "],\"operand\":[";
  bool comma = false;
  auto start = [&](const char* stage) {
    out << (comma ? "," : "") << "{\"stage\":\"" << stage << "\",";
    comma = true;
  };
  if (TAP(fill_fire) & bit) {
    start("fill");
    key(TAP(fill_ctx)[p], TAP(fill_gen)[p], TAP(fill_phase)[p], TAP(fill_block)[p], TAP(fill_group)[p]);
    producer(TAP(fill_txn)[p], TAP(fill_side)[p], TAP(fill_row)[p], TAP(fill_seq)[p]);
#if defined(CN_CU_R5_EXEC) || defined(CN_CU_V4_EXEC)
    fragment(TAP(fill_group)[p], TAP(fill_incarnation)[p], TAP(fill_slice)[p], TAP(fill_slot)[p], TAP(fill_rows)[p]);
#endif
    out << ",\"half_release\":" << +TAP(half_release) << ",\"data\":";
    cu_words(out, TAP(fill_data)[p]);
    out << '}';
  }
  auto mac = [&](const char* stage) {
    start(stage);
    key(TAP(mac_ctx)[p], TAP(mac_gen)[p], TAP(mac_phase)[p], TAP(mac_block)[p], TAP(mac_group)[p]);
#if defined(CN_CU_R5_EXEC) || defined(CN_CU_V4_EXEC)
    fragment(TAP(mac_group)[p], TAP(mac_incarnation)[p], TAP(mac_slice)[p], TAP(mac_slot)[p], TAP(mac_rows)[p]);
#endif
    out << ",\"tag\":" << TAP(mac_tag)[p] << ",\"move_key\":" << TAP(mac_txn)[p]
        << ",\"step\":" << +TAP(mac_step)[p];
  };
  auto sources = [&](size_t g) {
    out << ",\"a_move_key\":" << TAP(group_a_txn)[p][g] << ",\"b_move_key\":" << TAP(group_b_txn)[p][g];
  };
  if ((TAP(operand_hold) | TAP(operand_wait)) & bit) {
    mac("hold");
    out << ",\"injected\":" << ((TAP(operand_hold) >> p) & 1U) << '}';
  }
  if (TAP(operand_consume) & bit) {
    mac("consume");
    sources(TAP(mac_group)[p]);
    out << ",\"a\":";
    cu_words(out, TAP(mac_a)[p]);
    out << ",\"b\":";
    cu_words(out, TAP(mac_b)[p]);
    out << ",\"vrf_a\":";
    cu_words(out, TAP(vrf_a)[p]);
    out << ",\"vrf_b\":";
    cu_words(out, TAP(vrf_b)[p]);
    out << '}';
  }
  for (size_t g = 0; g < TAP(group_tag)[p].size(); ++g) {
    if (!(TAP(operand_release)[p] & (1U << g))) continue;
    start("release");
    key(TAP(group_ctx)[p][g], TAP(group_gen)[p][g], TAP(group_phase)[p][g], TAP(group_block)[p][g], g);
#if defined(CN_CU_R5_EXEC) || defined(CN_CU_V4_EXEC)
    fragment(g, TAP(group_incarnation)[p][g], TAP(group_slice)[p][g], TAP(group_slot)[p][g], TAP(group_rows)[p][g]);
#endif
    out << ",\"tag\":" << TAP(group_tag)[p][g];
    sources(g);
    out << '}';
  }
  out << ']';
}

template <typename Root>
void cu_instance(std::ostream& out, Root* root, size_t p) {
  const unsigned bit = 1U << p;
  size_t slot = TAP(map).size();
  bool conflict = false;
  auto route = [](size_t s, size_t bank) { return 4 * (s / 2) + 2 * bank + s % 2; };
  for (size_t s = 0; s < TAP(map).size(); ++s) {
    for (size_t b = 0; b < 2; ++b) {
      const size_t i = route(s, b);
      if (TAP(route)[i]) {
        if (TAP(route)[i] != TAP(map)[s] || TAP(am_bank)[i] != b) conflict = true;
      } else if (TAP(end)[i] || TAP(abort_chain)[i] || TAP(closing)[i] || TAP(ack)[i] || TAP(published)[i]) {
        conflict = true;
      }
    }
    if (!(TAP(map)[s] & bit)) continue;
    if (slot != TAP(map).size() || TAP(map)[s] != bit) conflict = true;
    slot = s;
  }
  const bool mapped = slot != TAP(map).size();
  const size_t ctx = slot / 2;
  if (mapped) cu_owner(out, TAP(lease_owner)[ctx]); else out << "null";
  out << ",\"phase_generation\":";
  if (mapped) out << TAP(phase)[ctx]; else out << "null";
  out << ",\"logical_slot\":";
  if (mapped) out << slot % 2; else out << "null";
  out << ",\"chains\":[";
  for (size_t b = 0; b < 2; ++b) {
    if (b) out << ',';
    const size_t i = route(slot, b);
    if (!mapped || !TAP(route)[i]) {
      out << "null";
      continue;
    }
    out << "{\"logical_chain\":" << +TAP(chain)[i] << ",\"am_bank\":" << +TAP(am_bank)[i]
        << ",\"move_key\":" << TAP(chain_tag)[i] << ",\"end\":" << +TAP(end)[i]
        << ",\"closing\":" << +TAP(closing)[i] << ",\"terminal_ack\":" << +TAP(ack)[i]
        << ",\"published\":" << +TAP(published)[i];
    if (TAP(end)[i]) out << ",\"op_seq\":" << TAP(helper_seq);
    out << ",\"settled\":" << ((TAP(settled) >> ctx) & 1U) << '}';
  }
  out << "],\"bank_live\":" << +TAP(bank_live)[p] << ",\"conflict\":" << conflict
      << ",\"d_valid\":" << ((TAP(d_valid) >> p) & 1U) << ",\"d_ready\":" << ((TAP(d_ready) >> p) & 1U)
      << ",\"D\":[";
  if (TAP(d_fire) & bit) {
    const size_t i = route(slot, TAP(d_bank)[p]);
    out << "{\"am_bank\":" << +TAP(d_bank)[p] << ",\"move_key\":" << TAP(d_txn)[p]
        << ",\"row\":" << +TAP(d_row)[p] << ",\"column\":" << +TAP(d_col)[p]
        << ",\"row_beat\":" << +TAP(d_beat)[p] << ",\"data\":" << TAP(d_data)[p]
        << ",\"logical_chain\":";
    if (mapped && TAP(route)[i]) out << +TAP(chain)[i]; else out << "null";
    out << '}';
  }
  out << ']';
  cu_operands(out, root, p);
  out << ",\"compute\":[";
  bool comma = false;
  for (size_t b = 0; b < TAP(lanes)[p].size(); ++b) {
    if (!TAP(pe_mask)[p][b]) continue;
    out << (comma ? "," : "") << "{\"stage\":\"bf16_pe_accept\",\"pe_block\":" << b
        << ",\"strip\":" << TAP(pe_strip)[p][b] << ",\"mt_index\":" << TAP(pe_mt)[p][b]
        << ",\"tag\":" << TAP(pe_tag)[p][b] << ",\"mask\":" << TAP(pe_mask)[p][b]
        << ",\"valid_lanes\":" << TAP(lanes)[p][b];
    if (TAP(pe_stream)[p][b]) {
      out << ",\"a\":";
      cu_words(out, TAP(pe_a)[p][b]);
      out << ",\"b\":";
      cu_words(out, TAP(pe_b)[p][b]);
    }
    out << '}';
    comma = true;
  }
  out << "],\"pipeline\":[";
  comma = false;
  auto start = [&](const char* stage, uint64_t tag) {
    out << (comma ? "," : "") << "{\"stage\":\"" << stage << "\",\"tag\":" << tag;
    comma = true;
  };
  for (size_t k = 0; k < TAP(push_tag).size(); ++k) {
    if (!(TAP(push)[p] & (1U << k))) continue;
    start("rs_push", TAP(push_tag)[k]);
    out << ",\"lane\":" << k << ",\"child\":" << +TAP(push_child)[k] << '}';
  }
  for (size_t k = 0; k < TAP(pop_tag)[p].size(); ++k) {
    if (!(TAP(pop)[p] & (1U << k))) continue;
    start("rs_pop", TAP(pop_tag)[p][k]);
    out << ",\"lane\":" << k << ",\"child\":" << +TAP(pop_child)[p][k]
        << ",\"am_bank\":" << +TAP(pop_bank)[p] << ",\"move_key\":" << TAP(pop_txn)[p]
        << ",\"vl\":" << +TAP(pop_vl)[p][k] << ",\"row\":" << +TAP(pop_row)[p][k]
        << ",\"rob_key\":" << TAP(pop_key)[p][k] << '}';
  }
  auto payload = [&](unsigned write, const auto& data) {
    out << ",\"write\":" << write << ",\"data\":[" << data[0] << ',' << data[1]
        << ',' << data[2] << ',' << data[3] << "]}";
  };
  if (TAP(drain_valid) & bit) {
    start((TAP(drain_ready) & bit) ? "drain" : "drain_hold", TAP(drain_tag)[p]);
    out << ",\"child\":" << +TAP(drain_child)[p] << ",\"last\":" << +TAP(drain_last)[p]
        << ",\"rob_key\":" << TAP(drain_key)[p];
    payload(TAP(drain_write)[p], TAP(drain_data)[p]);
  }
  auto tagged = [&](const char* stage, unsigned mask, uint64_t tag) {
    if (!(mask & bit)) return;
    start(stage, tag);
    out << '}';
  };
  if (TAP(writeback) & bit) {
    start("writeback", TAP(writeback_tag)[p]);
    out << ",\"rob_key\":" << TAP(writeback_key)[p];
    payload(TAP(writeback_write)[p], TAP(writeback_data)[p]);
  }
  tagged("vmert", TAP(vmert), TAP(vmert_tag)[p]);
  tagged("commit", TAP(commit), TAP(commit_tag)[p]);
  tagged("settle", TAP(settle), TAP(settle_tag)[p]);
  tagged("retire", TAP(retire), TAP(retire_tag)[p]);
  for (size_t b = 0; b < TAP(fpexp_tag)[p].size(); ++b) {
    if (TAP(fpexp)[p] & (1U << b)) {
      start("fpexp", TAP(fpexp_tag)[p][b]);
      out << ",\"pe_block\":" << b << ",\"bits\":" << +TAP(fpexp_bits)[p][b]
          << ",\"ctx_slot\":" << +TAP(fpexp_owner)[p][b] << '}';
    }
    if (TAP(flags) & (1U << (p * TAP(fpexp_tag)[p].size() + b))) {
      start("flags", TAP(flags_tag)[p][b]);
      out << ",\"pe_block\":" << b << ",\"bits\":" << +TAP(flags_bits)[p][b] << '}';
    }
  }
  out << ']';
}
#endif

template <typename Root>
void cu_shared(std::ostream& out, Root* root) {
  out << ",\"entries\":[";
  bool comma = false;
  for (size_t slot = 0; slot < TAP(arena).size(); ++slot) {
    if (!(TAP(entry) & (1U << slot))) continue;
    out << (comma ? "," : "") << "{\"owner\":";
    cu_owner(out, root->coral_tile_scalar_top__DOT__cnpr_ep_ctx_owner_flat, slot * 512);
    out << ",\"frame_generation\":" << TAP(arena)[slot] << ",\"frame_base\":"
        << root->coral_tile_scalar_top__DOT__cnpr_launch_a0_data << '}';
    comma = true;
  }
#ifdef CN_CU_MULTI
  out << ']';
  cu_frontend(out, root);
  cu_closure(out, root);
  out << ",\"transport\":[";
#else
  out << "],\"compute\":[";
  comma = false;
  for (size_t b = 0; b < TAP(lanes).size(); ++b) {
    if (!TAP(lanes)[b]) continue;
    out << (comma ? "," : "") << "{\"stage\":\"bf16_pe_accept\",\"pe_block\":" << b
        << ",\"strip\":" << TAP(pe_strip)[b] << ",\"mt_index\":" << TAP(pe_mt)[b]
        << ",\"op_seq\":" << TAP(pe_seq)[b] << ",\"ctx_slot\":" << TAP(pe_slot)[b]
        << ",\"ctx_generation\":" << TAP(pe_gen)[b] << ",\"valid_lanes\":" << TAP(lanes)[b]
#ifdef CN_CU_V4_EXEC
        << ",\"logical_chain\":" << +TAP(v4_n1_pe_chain)[b] << '}';
#else
        << ",\"logical_chain\":" << +TAP(chain) << '}';
#endif
    comma = true;
  }
  out << "],\"transport\":[";
#endif
  comma = false;
  auto start = [&](const char* stage, uint32_t tag, int delta) {
    out << (comma ? "," : "") << "{\"stage\":\"" << stage << "\",\"move_key\":" << tag
        << ",\"credit_delta\":" << delta;
    comma = true;
  };
  if (TAP(submit) || TAP(control)) {
    start(TAP(submit) ? "submit" : (TAP(open_phase) ? "phase_open" : "chain_open"),
          TAP(submit_tag), TAP(submit) ? 1 : 0);
    out << ",\"logical_slot\":" << TAP(event) << ",\"incarnation\":" << TAP(inc)
        << ",\"action\":" << +TAP(phase_index) << ",\"op_seq\":" << TAP(helper_seq);
    out << ",\"owner\":";
    cu_owner(out, TAP(submit_owner));
    out << ",\"frame_generation\":" << TAP(submit_frame);
    if (TAP(submit)) {
      out << ",\"binding\":" << TAP(submit_binding) << ",\"binding_generation\":" << TAP(submit_bgen)
          << ",\"length\":" << TAP(submit_length) << ",\"l2_offset\":" << TAP(submit_l2)
          << ",\"frame_offset\":" << TAP(submit_local) << ",\"inbound\":" << +TAP(submit_in);
    } else if (TAP(open_phase)) {
      out << ",\"grant_generation\":" << TAP(grant_id);
#ifdef CN_CU_MULTI
      out << ",\"program_epoch\":" << TAP(epoch) << ",\"mapping\":[" << +TAP(first) << ',' << +TAP(second) << ']';
    } else {
      out << ",\"grant_generation\":" << TAP(grant_phase) << ",\"slot_mask\":" << +TAP(consume)
          << ",\"logical_chain\":" << +TAP(ordinal);
#else
    } else {
      out << ",\"grant_generation\":" << TAP(phase) << ",\"instance_mask\":" << +TAP(grant_mask);
#endif
    }
    out << '}';
  }
  auto leg = [&](const char* stage, unsigned r, unsigned status, bool matched, bool request = false) {
    if (!matched) {
      out << (comma ? "," : "") << "{\"stage\":\"" << stage << "\",\"unmatched\":true}";
      comma = true;
      return;
    }
    start(stage, TAP(parent)[r], 0);
    out << ",\"segment\":" << TAP(wire)[r] << ",\"ctx_slot\":" << TAP(slot)[r]
        << ",\"ctx_generation\":" << TAP(generation)[r] << ",\"frame_generation\":" << TAP(frame)[r]
        << ",\"binding\":" << TAP(binding)[r] << ",\"binding_generation\":" << TAP(bgen)[r]
        << ",\"inbound\":" << ((TAP(in) >> r) & 1U) << ",\"status\":" << status;
    // Only request handshakes own these offsets: r_moved may have advanced by the ACK.
    if (request)
      out << ",\"length\":" << TAP(length)[r] << ",\"l2_offset\":" << TAP(l2)[r]
          << ",\"frame_offset\":" << TAP(local)[r];
    out << '}';
  };
  if (TAP(remote_req)) leg("remote_req", TAP(req_pick), 0, true, true);
  if (TAP(remote_rsp)) leg("remote_rsp", TAP(rsp_pick), TAP(remote_status), TAP(remote_match));
  if (TAP(remote_ack)) leg("remote_ack", TAP(ack_pick), TAP(ack_status), true);
  if (TAP(local_req)) leg("local_req", TAP(lreq_pick), 0, true, true);
  if (TAP(bank_write)) leg("frame_write", TAP(lrsp_pick), 0, TAP(local_match));
  if (TAP(bank_read)) leg("frame_read", TAP(lrsp_pick), 0, TAP(local_match));
  if (TAP(local_rsp)) leg("local_rsp", TAP(lrsp_pick), TAP(local_status), TAP(local_match));
  if (TAP(cancel)) {
    start("cancel", TAP(cancel_tag), 0);
    out << '}';
  }
  if (TAP(term)) {
    start("move_terminal", TAP(term_tag), -1);
    out << ",\"status\":" << +TAP(term_state) << '}';
  }
#ifndef CN_CU_MULTI
  // A durable W6 result can precede the last backend obligation.
  if (TAP(phase_release)) {
    start("phase_release", TAP(chain_tag), 0);
    out << ",\"grant_generation\":" << TAP(phase) << ",\"settled\":" << +TAP(settled) << '}';
  }
#endif
  out << "],\"vector\":";
  if (TAP(vec_start) || TAP(vec_rsp) || TAP(vec_blocked)) {
    const char* stage = TAP(vec_blocked) ? "held" : (TAP(vec_start) ? "request" : "response");
    out << "{\"stage\":\"" << stage << "\",\"write\":"
        << +TAP(vec_write) << ",\"ctx_slot\":" << TAP(vec_slot) << ",\"ctx_generation\":" << TAP(vec_gen)
        << ",\"op_seq\":" << TAP(vec_seq) << ",\"subop\":" << +TAP(vec_subop)
        << ",\"address\":" << TAP(vec_addr) << ",\"length\":" << TAP(vec_size);
#if defined(CN_CU_R5_EXEC) || defined(CN_CU_V4_EXEC)
    if (TAP(vec_write) && (TAP(vec_start) || TAP(vec_blocked))) {
      out << ",\"mask\":" << TAP(vec_wmask)
          << ",\"interlock\":" << +TAP(vec_interlock)
          << ",\"injected\":" << +TAP(vec_store_injected);
    }
#endif
#ifdef CN_CU_MULTI
    if (!TAP(vec_write) && (TAP(vec_rsp) || TAP(vec_blocked))) {
      out << ",\"mask\":" << TAP(vec_mask) << ",\"data\":";
      cu_words(out, TAP(vec_data));
      if (TAP(vec_blocked)) out << ",\"injected\":" << +TAP(vec_injected);
    }
    if (TAP(vec_rsp) || (!TAP(vec_write) && TAP(vec_blocked)))
#else
#if defined(CN_CU_R5_EXEC) || defined(CN_CU_V4_EXEC)
    // N1 blocked cycles can precede response validity. Only sample the real handoff.
    if (TAP(vec_rsp) && !TAP(vec_write)) out << ",\"mask\":" << TAP(vec_mask);
#endif
    if (TAP(vec_rsp))
#endif
      out << ",\"matched\":" << +TAP(vec_match) << ",\"status\":" << +TAP(vec_state);
    out << '}';
  } else out << "null";
  out << ",\"helper\":";
  const char* helper = TAP(order_wait) ? "order_wait" : nullptr;
#ifdef CN_CU_MULTI
  if (TAP(half_wait)) helper = "half_wait";
#endif
  if (TAP(fault)) helper = "fault";
  if (helper) {
    out << "{\"stage\":\"" << helper << "\",\"op_seq\":" << TAP(helper_seq)
        << ",\"action\":" << +TAP(phase_index) << ",\"owner\":";
    cu_owner(out, TAP(submit_owner));
    out << '}';
  } else out << "null";
  out << ",\"terminal\":[";
  if (TAP(publish)) {
    out << "{\"token_kind\":\"w6_store\",\"logical_slot\":" << TAP(pub_slot)
        << ",\"incarnation\":" << TAP(pub_inc) << ",\"terminal_state\":\""
        << (TAP(pub_ok) ? "done" : "error") << "\",\"owner\":";
    cu_owner(out, TAP(pub_owner));
    out << '}';
  }
  out << "],\"phase_signal\":";
  if (TAP(phase_fire)) {
    out << "{\"index\":" << +TAP(phase_index) << ",\"owner\":";
    cu_owner(out, TAP(submit_owner));
    out << '}';
  } else out << "null";
}

#ifndef CN_CU_MULTI
// T043-N companion row of schema cn_cu_n1_pe/v1, N1 execution builds only: the
// same P1 sample and edge ordinal as the v1 row of this handle, with every
// physical BF16 block accept, its frontend parents and the latched lease fields.
template <typename Root>
void cu_dense_tick(CuEdgeCapture& d, Root* root, uint64_t edge) {
  if (d.io_error || d.overflow) return;
  if (!cu_edge_open(d, edge, 1)) {
    d.overflow = true;
    return;
  }
  std::ostringstream out;
  out << "{\"edge\":" << edge << ",\"run\":\"" << d.run << "\",\"tile\":"
      << root->coral_tile_scalar_top__DOT__cnpr_tile_id << ",\"instance\":0,\"owner\":";
  const bool live = TAP(chain_live);
  if (live) cu_owner(out, TAP(lease_owner)); else out << "null";
  out << ",\"phase_generation\":";
  if (live) out << TAP(phase); else out << "null";
  // The lease's latched chain key, never a static slot number.
  out << ",\"chain\":";
  if (!live) out << "null";
  else {
    out << "{\"logical_chain\":" << +TAP(chain) << ",\"am_bank\":" << +TAP(chain_bank)
        << ",\"move_key\":" << TAP(chain_tag) << ",\"logical_slot\":" << TAP(chain_slot)
        << ",\"incarnation\":" << TAP(chain_inc) << ",\"frame_generation\":" << TAP(chain_frame)
        << ",\"program_epoch\":" << TAP(chain_epoch) << '}';
  }
  out << ",\"frontend\":[";
  cu_frontend_lanes<Root, true>(out, root);
  // Every accepted BF16 block, even with a zero mask: an anomalous accept must
  // not vanish behind the v1 stream's lane-count filter.
  out << "],\"compute\":[";
  bool comma = false;
  for (size_t b = 0; b < TAP(pe_tag).size(); ++b) {
    if (!((TAP(pe_accept) >> b) & 1U)) continue;
    out << (comma ? "," : "") << "{\"pe_block\":" << b << ",\"strip\":" << TAP(pe_strip)[b]
        << ",\"mt_index\":" << TAP(pe_mt)[b] << ",\"tag\":" << TAP(pe_tag)[b]
        << ",\"mask\":" << TAP(pe_mask)[b] << ",\"valid_lanes\":" << TAP(lanes)[b] << '}';
    comma = true;
  }
  out << "]}";
  cu_write_row(d, out.str());
}
#endif

void cu_capture_tick(CnSim* sim) {
  auto* root = sim->top->rootp;
#ifdef CN_CU_MULTI
  // Sample the same P1 in both runs. TASK_COMPLETION crosses the link
  // before the endpoint has received its final local credit.
  sim->cu_closure_pending = false;
  for (size_t i = 0; i < TAP(close_busy).size(); ++i)
    sim->cu_closure_pending |= TAP(close_busy)[i] != 0;
#endif
  if (!sim->cu_capture) return;
  auto& c = *sim->cu_capture;
  const uint64_t edge = sim->posedges + 1;  // identical P1 ordinal to cn041_probe_tick
#ifndef CN_CU_MULTI
  // Same P1 sample as the v1 row. The companion keeps its own charge, so a
  // saturated or failed stream never silences the other.
  if (c.dense) cu_dense_tick(*c.dense, root, edge);
#endif
  if (c.io_error || c.overflow) return;
#ifdef CN_CU_MULTI
  const size_t instances = TAP(vmert_tag).size();
#else
  constexpr size_t instances = 1;
#endif
  if (!cu_edge_open(c, edge, instances)) {
    c.overflow = true;
    return;
  }
  for (size_t p = 0; p < instances; ++p) {
    std::ostringstream out;
    out << "{\"edge\":" << edge << ",\"run\":\"" << c.run << "\",\"tile\":"
        << root->coral_tile_scalar_top__DOT__cnpr_tile_id << ",\"instance\":" << p << ",\"owner\":";
#ifdef CN_CU_MULTI
    cu_instance(out, root, p);
#else
    if (TAP(chain_live)) cu_owner(out, TAP(lease_owner)); else out << "null";
    out << ",\"phase_generation\":";
    if (TAP(chain_live)) out << TAP(phase); else out << "null";
#endif
    if (!p) cu_shared(out, root);
    out << '}';
#undef TAP
    if (!cu_write_row(c, out.str())) return;
  }
}

void cu_capture_close(CnSim* sim) {
  auto* c = sim->cu_capture;
  if (!c) return;
  c->io_error = !cu_capture_finish(*c, !c->overflow, c->overflow);
#ifndef CN_CU_MULTI
  // The companion's trailer speaks for the diagnostic pair: a failure or
  // overflow of either stream leaves it incomplete.
  if (c->dense) {
    const bool overflow = c->overflow || c->dense->overflow;
    cu_capture_finish(*c->dense, !overflow && !c->io_error, overflow);
  }
  delete c->dense;
#endif
  delete c;
  sim->cu_capture = nullptr;
}
}  // namespace

#ifdef CN_CU_MULTI
// Read-only verification extension, not an execution command or credit.
extern "C" int bp_cu_closure_pending_v1(CnSim* sim, uint32_t* pending) {
  if (!sim || !pending) return CN_ERR_ARGS;
  if (!sim->exec_session || !sim->posedges) return CN_ERR_STATE;
  *pending = sim->cu_closure_pending;
  return CN_OK;
}
#endif

// Negotiation is handle-local, before the first accepted drive/tick. No change to the
// sealed functional ABI. The digest in the header binds the *effective* numeric limits.
extern "C" int bp_cu_capture_open_v1(CnSim* sim, const char* path, const uint8_t identity[32],
                                     uint64_t edges, uint64_t records, uint64_t row_bytes, uint64_t total) {
  if (!sim || !path || !*path || !identity || !edges || !records || !row_bytes || !total) return CN_ERR_ARGS;
  if (!cu_capture_fresh(sim) || sim->cu_capture) return CN_ERR_STATE;
  const auto run = cu_hex_digest(identity);
  std::ostringstream req;
  req << "{\"max_edge_records\": " << records << ", \"max_edges\": " << edges
      << ", \"max_row_bytes\": " << row_bytes << ", \"max_total_bytes\": " << total << ", \"run\": \"" << run << "\"}";
  const auto bytes = req.str();
  uint8_t sha[32];
  cn_sha256(reinterpret_cast<const uint8_t*>(bytes.data()), bytes.size(), sha);
  const auto request = cu_hex_digest(sha);
  FILE* f = cu_capture_file(path, "cn_cu_edges/v1", run, request);
  if (!f) return CN_ERR_ARGS;
  sim->cu_capture = new CuEdgeCapture{f, run, request, edges, records, row_bytes, total};
  return CN_OK;
}

#ifndef CN_CU_MULTI
// T043-N read-only companion (passive/n1_pe.jsonl), N1 execution builds only.
// Diagnostic: opened explicitly for one run, never inferred from a library, a
// directory or a file. It exists only after the handle's v1 capture opened, on
// the same run identity and the same negotiated bounds, each stream charged
// separately. File I/O never gates execution.
extern "C" int bp_cu_n1_pe_open_v1(CnSim* sim, const char* path, const uint8_t identity[32]) {
  if (!sim || !path || !*path || !identity) return CN_ERR_ARGS;
  auto* c = sim->cu_capture;
  if (!cu_capture_fresh(sim) || !c || c->dense) return CN_ERR_STATE;
  if (cu_hex_digest(identity) != c->run) return CN_ERR_ARGS;  // not this handle's run
  FILE* f = cu_capture_file(path, "cn_cu_n1_pe/v1", c->run, c->request);  // "wx" also refuses the v1 file
  if (!f) return CN_ERR_ARGS;
  // No P1 has occurred yet: the entire negotiated payload budget remains.
  c->dense = new CuEdgeCapture{f, c->run, c->request, c->edges, c->records, c->row_bytes, c->remaining};
  return CN_OK;
}
#endif
