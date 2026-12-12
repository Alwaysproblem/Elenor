// T012-A observation-only extension of the CU execution library. No DUT writes,
// clocks, queue credits or callbacks. A saturated capture stops writing, not executing.
#include <sstream>
#include <string>

struct CuEdgeCapture {
  FILE* file;
  std::string run;  // native runs use the manifest SHA-256 as their run key
  uint64_t edges, records, row_bytes, remaining;
  uint64_t count = 0;
  bool overflow = false;
  bool io_error = false;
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

template <typename T>
void cu_owner(std::ostream& out, const T& flat, unsigned base = 0) {
  uint64_t w[8];
  cn041_owner_words(flat, base, w);
  out << "{\"tile_id\":" << w[7] << ",\"ctx_slot\":" << w[6]
      << ",\"ctx_generation\":" << w[5] << ",\"task_key\":{\"launch_generation\":" << w[4]
      << ",\"root_launch_generation\":" << w[3] << ",\"dispatch_ordinal\":" << w[2]
      << ",\"task_id\":" << w[1] << ",\"context_handle\":" << w[0] << "}}";
}

void cu_capture_tick(CnSim* sim) {
  auto& c = *sim->cu_capture;
  if (c.io_error || c.overflow) return;
  const uint64_t edge = sim->posedges + 1;  // identical P1 ordinal to cn041_probe_tick
  if (edge >= c.edges || edge > UINT32_MAX || c.count >= c.records) {
    c.overflow = true;
    return;
  }
  auto* root = sim->top->rootp;
#define TAP(name) root->coral_tile_scalar_top__DOT__cncu_##name
  std::ostringstream out;
  out << "{\"edge\":" << edge << ",\"run\":\"" << c.run << "\",\"tile\":"
      << root->coral_tile_scalar_top__DOT__cnpr_tile_id << ",\"instance\":0,\"owner\":";
  if (TAP(chain_live)) cu_owner(out, TAP(lease_owner)); else out << "null";
  out << ",\"phase_generation\":";
  if (TAP(chain_live)) out << TAP(phase); else out << "null";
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
  out << "],\"compute\":[";
  comma = false;
  for (size_t b = 0; b < TAP(lanes).size(); ++b) {
    if (!TAP(lanes)[b]) continue;
    out << (comma ? "," : "") << "{\"stage\":\"bf16_pe_accept\",\"pe_block\":" << b
        << ",\"strip\":" << TAP(pe_strip)[b] << ",\"mt_index\":" << TAP(pe_mt)[b]
        << ",\"op_seq\":" << TAP(pe_seq)[b] << ",\"ctx_slot\":" << TAP(pe_slot)[b]
        << ",\"ctx_generation\":" << TAP(pe_gen)[b] << ",\"valid_lanes\":" << TAP(lanes)[b]
        << ",\"logical_chain\":" << +TAP(chain) << '}';
    comma = true;
  }
  out << "],\"transport\":[";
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
    } else {
      out << ",\"grant_generation\":" << TAP(phase) << ",\"instance_mask\":" << +TAP(grant_mask);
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
  // A durable W6 result can precede the last backend obligation.
  if (TAP(phase_release)) {
    start("phase_release", TAP(chain_tag), 0);
    out << ",\"grant_generation\":" << TAP(phase) << ",\"settled\":" << +TAP(settled) << '}';
  }
  out << "],\"vector\":";
  if (TAP(vec_start) || TAP(vec_rsp) || TAP(vec_blocked)) {
    const char* stage = TAP(vec_blocked) ? "held" : (TAP(vec_start) ? "request" : "response");
    out << "{\"stage\":\"" << stage << "\",\"write\":"
        << +TAP(vec_write) << ",\"ctx_slot\":" << TAP(vec_slot) << ",\"ctx_generation\":" << TAP(vec_gen)
        << ",\"op_seq\":" << TAP(vec_seq) << ",\"subop\":" << +TAP(vec_subop)
        << ",\"address\":" << TAP(vec_addr) << ",\"length\":" << TAP(vec_size);
    if (TAP(vec_rsp)) out << ",\"matched\":" << +TAP(vec_match) << ",\"status\":" << +TAP(vec_state);
    out << '}';
  } else out << "null";
  out << ",\"helper\":";
  if (TAP(order_wait) || TAP(fault)) {
    out << "{\"stage\":\"" << (TAP(fault) ? "fault" : "order_wait") << "\",\"op_seq\":" << TAP(helper_seq)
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
  out << '}';
#undef TAP
  const auto line = out.str();
  if (line.size() > c.row_bytes || line.size() > c.remaining) {
    c.overflow = true;
  } else if (std::fwrite(line.data(), 1, line.size(), c.file) != line.size() || std::fputc('\n', c.file) == EOF) {
    c.io_error = true;
  } else {
    ++c.count;
    c.remaining -= line.size();
  }
}

void cu_capture_close(CnSim* sim) {
  auto* c = sim->cu_capture;
  if (!c) return;
  if (!c->io_error && std::fflush(c->file) == 0) {
    std::fprintf(c->file, "{\"complete\":%s,\"records\":%llu%s}\n", c->overflow ? "false" : "true",
                 (unsigned long long)c->count, c->overflow ? ",\"overflow\":true,\"incomplete\":true" : "");
  }
  std::fclose(c->file);
  delete c;
  sim->cu_capture = nullptr;
}
}  // namespace

// Negotiation is handle-local, before the first accepted drive/tick. No change to the
// sealed functional ABI. The digest in the header binds the *effective* numeric limits.
extern "C" int bp_cu_capture_open_v1(CnSim* sim, const char* path, const uint8_t identity[32],
                                     uint64_t edges, uint64_t records, uint64_t row_bytes, uint64_t total) {
  if (!sim || !path || !*path || !identity || !edges || !records || !row_bytes || !total) return CN_ERR_ARGS;
  if (!sim->exec_session || sim->cu_capture || sim->drives || sim->ticks || sim->drive_frozen) return CN_ERR_STATE;
  const auto run = cu_hex_digest(identity);
  std::ostringstream req;
  req << "{\"max_edge_records\": " << records << ", \"max_edges\": " << edges
      << ", \"max_row_bytes\": " << row_bytes << ", \"max_total_bytes\": " << total << ", \"run\": \"" << run << "\"}";
  const auto bytes = req.str();
  uint8_t sha[32];
  cn_sha256(reinterpret_cast<const uint8_t*>(bytes.data()), bytes.size(), sha);
  FILE* f = std::fopen(path, "wx");  // never overwrite a prior window
  if (!f) return CN_ERR_ARGS;
  if (std::fprintf(f, "{\"schema\":\"cn_cu_edges/v1\",\"run_identity_digest\":\"%s\",\"capture_request_digest\":\"%s\"}\n",
                   run.c_str(), cu_hex_digest(sha).c_str()) < 0 || std::fflush(f) != 0) {
    std::fclose(f);
    return CN_ERR_ARGS;
  }
  sim->cu_capture = new CuEdgeCapture{f, run, edges, records, row_bytes, total};
  return CN_OK;
}
