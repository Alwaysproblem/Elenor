// cn_rvv_service_probe.inc — T011 Phase A passive RVV FALU service stream.
//
// Textually included inside cn_abi.cc under CN041_PROBE (after cn041_probe.inc).
// Emits <CN041_PROBE_DIR>/rvv_service.jsonl (schema cn_probe_rvv_service/v1)
// at the same P1 pre-edge sample point as cn041_probe_tick, whenever the
// compiled Tile carries an RVV FALU backend (cnpr_rvv_present != 0).
//
// Failure discipline mirrors cn041_probe.inc: any write error latches `err`,
// suppresses subsequent writes, and omits the completion trailer. `records`
// in the trailer counts the exact number of edge rows written (edges 1..N).

namespace {

// Called only with an enabled CN041_PROBE_DIR. A requested capture must
// either open on the native C2 geometry or fail the session at bp_begin.
bool cn_rvv_supply_open(CnSim* sim, const char* dir, const char* run) {
#if defined(CN_VME_NATIVE)
  const auto* rp = sim->top->rootp;
  if (!rp->coral_tile_scalar_top__DOT__cnpr_rvv_present ||
      !rp->coral_tile_scalar_top__DOT__cnpr_supply_geometry ||
      rp->coral_tile_scalar_top__DOT__cnpr_tile_id != 0 ||
      rp->coral_tile_scalar_top__DOT__cnpr_context_count != 2 ||
      rp->coral_tile_scalar_top__DOT__cnpr_rvv_dp_lanes != 3 ||
      rp->coral_tile_scalar_top__DOT__cnpr_rvv_rs_lanes != 2 ||
      rp->coral_tile_scalar_top__DOT__cnpr_rvv_vlenb != 16 || !sim->cfg.setup_count) {
    std::fprintf(stderr, "cn041 probe: rvv_supply requires a native C2 RVV setup\n");
    return false;
  }
  if (std::strlen(run) != 32 || std::strspn(run, "0123456789abcdef") != 32) {
    std::fprintf(stderr, "cn041 probe: CN_RVV_SUPPLY_RUN requires 32 lowercase hex digits\n");
    return false;
  }
  char path[4096];
  const int n = std::snprintf(path, sizeof(path), "%s/rvv_supply.jsonl", dir);
  if (n < 0 || size_t(n) >= sizeof(path)) {
    std::fprintf(stderr, "cn041 probe: rvv_supply path too long\n");
    return false;
  }
  auto& s = sim->rvv_service;
  s.supply_file = std::fopen(path, "wx");
  if (!s.supply_file) {
    std::fprintf(stderr, "cn041 probe: cannot create %s\n", path);
    return false;
  }
  // Both headers are written at the first P1 row with this retained token.
  std::memcpy(s.supply_run, run, sizeof(s.supply_run));
  return true;
#else
  std::fprintf(stderr, "cn041 probe: rvv_supply requires CN_VME_NATIVE\n");
  return false;
#endif
}

// The supply stream has already authenticated the native C2 geometry and
// the lowercase run token. Require both the provider and the actual DUT to
// be the original N3, not an R5 or differently sized execution variant.
bool cn_rvv_wait_open(CnSim* sim, const char* dir) {
#if defined(CN_CU_MULTI) && !defined(CN_CU_R5_EXEC)
  if (CN_CU_INSTANCES != 3 || sim->top->cu_hw_instances_o32 != 3 ||
      sim->top->cu_hw_tiles_o32 != 1 || sim->top->cu_hw_contexts_o32 != 2) {
    std::fprintf(stderr, "cn041 probe: rvv_wait requires one C2 N3 Tile\n");
    return false;
  }
  char path[4096];
  const int n = std::snprintf(path, sizeof(path), "%s/rvv_wait.jsonl", dir);
  if (n < 0 || size_t(n) >= sizeof(path)) {
    std::fprintf(stderr, "cn041 probe: rvv_wait path too long\n");
    return false;
  }
  auto& s = sim->rvv_service;
  s.wait_file = std::fopen(path, "wx");
  if (!s.wait_file) {
    std::fprintf(stderr, "cn041 probe: cannot create %s\n", path);
    return false;
  }
  s.wait_path = path;
  return true;
#else
  std::fprintf(stderr, "cn041 probe: rvv_wait requires original CN_CU_MULTI N3\n");
  return false;
#endif
}

bool cn_rvv_service_open(CnSim* sim, const char* dir) {
  auto* rp = sim->top->rootp;
  const char* run = std::getenv("CN_RVV_SUPPLY_RUN");
  const char* wait = std::getenv("CN_RVV_WAIT_RUN");
  if (wait && (!run || std::strcmp(wait, run) != 0)) {
    std::fprintf(stderr, "cn041 probe: CN_RVV_WAIT_RUN must match CN_RVV_SUPPLY_RUN\n");
    sim->rvv_service.wait_err = true;
    return false;
  }
  if (run && !cn_rvv_supply_open(sim, dir, run)) {
    sim->rvv_service.supply_err = true;
    return false;
  }
  if (wait && !cn_rvv_wait_open(sim, dir)) {
    sim->rvv_service.wait_err = true;
    return false;
  }
  if ((rp->coral_tile_scalar_top__DOT__cnpr_rvv_present & 1u) == 0u) {
    return true;
  }
  const uint32_t dp_lanes =
      static_cast<uint32_t>(rp->coral_tile_scalar_top__DOT__cnpr_rvv_dp_lanes);
  const uint32_t rs_lanes =
      static_cast<uint32_t>(rp->coral_tile_scalar_top__DOT__cnpr_rvv_rs_lanes);
  if (dp_lanes == 0u || dp_lanes > 16u || rs_lanes == 0u || rs_lanes > 16u) {
    std::fprintf(stderr, "cn041 probe: invalid rvv_service lane geometry (%u, %u)\n",
                 dp_lanes, rs_lanes);
    return false;
  }
  char path[4096];
  std::snprintf(path, sizeof(path), "%s/%s", dir, "rvv_service.jsonl");
  sim->rvv_service.file = std::fopen(path, wait ? "wx" : "w");
  if (sim->rvv_service.file == nullptr) {
    std::fprintf(stderr, "cn041 probe: cannot open %s for writing\n", path);
    return false;
  }
  sim->rvv_service.err = false;
  sim->rvv_service.records = 0;
  sim->rvv_service.dp_lanes = dp_lanes;
  sim->rvv_service.rs_lanes = rs_lanes;
  sim->rvv_service.vlenb =
      static_cast<uint32_t>(rp->coral_tile_scalar_top__DOT__cnpr_rvv_vlenb);
  sim->rvv_service.uop_err = false;
  sim->rvv_service.uop_records = 0;
  for (uint32_t c = 0; c < 4u; ++c) {
    for (uint32_t r = 0; r < 32u; ++r) {
      sim->rvv_service.slot_meta[c][r] = CnRvvFaluSlotMeta{};
    }
  }
  char uop_path[4096];
  std::snprintf(uop_path, sizeof(uop_path), "%s/%s", dir, "rvv_falu_uop.jsonl");
  sim->rvv_service.uop_file = std::fopen(uop_path, wait ? "wx" : "w");
  if (sim->rvv_service.uop_file == nullptr) {
    std::fprintf(stderr, "cn041 probe: cannot open %s for writing\n", uop_path);
    sim->rvv_service.uop_err = true;
  }
  return true;
}

void cn_rvv_service_write_header(CnSim* sim) {
  auto* rp = sim->top->rootp;
  if (sim->rvv_service.file != nullptr) {
    char hdr[256];
    std::snprintf(hdr, sizeof(hdr),
        "{\"schema\":\"cn_probe_rvv_service/v1\",\"tile\":%llu,"
        "\"dp_lanes\":%u,\"rs_lanes\":%u}",
        (unsigned long long)rp->coral_tile_scalar_top__DOT__cnpr_tile_id,
        sim->rvv_service.dp_lanes,
        sim->rvv_service.rs_lanes);
    uint64_t hdr_count = 0;
    cn041_write(sim->rvv_service.file, sim->rvv_service.err, hdr_count, hdr);
  }
  if (sim->rvv_service.uop_file != nullptr && !sim->rvv_service.uop_err) {
    char hdr[256];
    std::snprintf(hdr, sizeof(hdr),
        "{\"schema\":\"cn_probe_rvv_falu_uop/v1\",\"tile\":%llu,"
        "\"rs_lanes\":%u,\"vlenb\":%u}",
        (unsigned long long)rp->coral_tile_scalar_top__DOT__cnpr_tile_id,
        sim->rvv_service.rs_lanes,
        sim->rvv_service.vlenb);
    uint64_t hdr_count = 0;
    cn041_write(sim->rvv_service.uop_file, sim->rvv_service.uop_err, hdr_count, hdr);
  }
}

#if defined(CN_VME_NATIVE)
// Bounded, locale-independent JSON assembly. Reserve one byte for the NUL
// replaced by cn041_write's newline, and never commit a partial record.
struct RvvSupplyLine {
  char text[16 * 1024];
  char* next = text;
  char* const end = text + sizeof(text) - 1;

  RvvSupplyLine& operator<<(std::string_view s) {
    if (next && s.size() <= size_t(end - next)) {
      std::memcpy(next, s.data(), s.size());
      next += s.size();
    } else {
      next = nullptr;
    }
    return *this;
  }
  RvvSupplyLine& operator<<(uint64_t n) {
    if (next) {
      const auto result = std::to_chars(next, end, n);
      next = result.ec == std::errc{} ? result.ptr : nullptr;
    }
    return *this;
  }

  // c031_lsu_pkg::owner_t = {slot32, generation16, sequence32, subop8}.
  template <typename T>
  void owner(const T& value) {
    *this << "{\"ctx\":" << cn041_bits(value, 56, 32)
          << ",\"gen\":" << cn041_bits(value, 40, 16)
          << ",\"seq\":" << cn041_bits(value, 8, 32)
          << ",\"sub\":" << cn041_bits(value, 0, 8);
  }
};

// H/G keep the unaffected stream at v1. J and JG label both streams.
const char* cn_rvv_trial_tag([[maybe_unused]] const CnSim* sim) {
#if defined(CN_RVV_TRIAL_N3)
  const auto* root = sim->top->rootp;
  const bool cfg = root->coral_tile_scalar_top__DOT__cnpr_rvv_cfg_trial;
  const bool read = root->coral_tile_scalar_top__DOT__cnpr_rvv_read_trial;
  const bool lsu = root->coral_tile_scalar_top__DOT__cnpr_rvv_lsu_trial;
  if (cfg && read) return ",\"trial\":\"HG\"";
  if (cfg) return ",\"trial\":\"H\"";
  if (read) return lsu ? ",\"trial\":\"JG\"" : ",\"trial\":\"G\"";
  if (lsu) return ",\"trial\":\"J\"";
#endif
  return "";
}

#define TAP(name) root->coral_tile_scalar_top__DOT__cnpr_supply_##name
void cn_rvv_supply_tick(CnSim* sim, uint64_t edge) {
  auto& s = sim->rvv_service;
  const auto* root = sim->top->rootp;
  auto bit = [](unsigned mask, unsigned i) { return (mask >> i) & 1u; };
  // A single nested launch/reply cannot represent multi-hot traffic or
  // traffic without a bus row. Never lose a transfer by priority-selecting.
  if (TAP(launch) == 3 || TAP(reply) == 3 ||
      (!TAP(bus_valid) && (TAP(launch) || TAP(reply)))) {
    s.supply_err = true;
    std::fprintf(stderr, "cn041 probe: unrepresentable W4 traffic at edge %llu\n",
                 (unsigned long long)edge);
    return;
  }
  // bp_tick checks all consumed selectors before every sample. A v3 supply
  // header only labels the LSU gate; its row stays v1 unless G is selected.
  const bool read_trial =
      root->coral_tile_scalar_top__DOT__cnpr_rvv_read_trial != 0u;
  if (edge == 1) {
#if defined(CN_RVV_TRIAL_N3)
    const bool lsu_trial = root->coral_tile_scalar_top__DOT__cnpr_rvv_lsu_trial;
#else
    constexpr bool lsu_trial = false;
#endif
    char header[192];
    std::snprintf(header, sizeof(header),
        "{\"schema\":\"cn_probe_rvv_supply/v%u\",\"run\":\"%s\",\"tile\":0,"
        "\"contexts\":2,\"banks\":16,\"dp_lanes\":3%s}",
        lsu_trial ? 3u : read_trial ? 2u : 1u, s.supply_run,
        (read_trial || lsu_trial) ? cn_rvv_trial_tag(sim) : "");
    uint64_t count = 0;
    if (!cn041_write(s.supply_file, s.supply_err, count, header) ||
        std::fflush(s.supply_file) != 0) {
      s.supply_err = true;
      return;
    }
  }
  RvvSupplyLine out;
  out << "{\"edge\":" << edge << ",\"lsu_valid\":" << TAP(lsu_valid)
      << ",\"lsu_ready\":" << TAP(lsu_ready) << ",\"dp\":[";
  bool comma = false;
  for (unsigned i = 0; i < s.dp_lanes; ++i) {
    if (!bit(TAP(dp_valid), i)) continue;
    if (comma) out << ",";
    out << "{\"lane\":" << i << ",\"ctx\":" << TAP(dp_ctx)[i]
        << ",\"tag\":" << TAP(dp_tag)[i] << ",\"pc\":" << TAP(dp_pc)[i]
        << ",\"idx\":" << TAP(dp_idx)[i] << ",\"last\":" << bit(TAP(dp_last), i)
        << ",\"falu\":" << bit(TAP(dp_falu), i) << ",\"raw_rob\":" << bit(TAP(raw_rob), i)
        << ",\"raw_lane\":" << bit(TAP(raw_lane), i) << ",\"vr_limit\":" << bit(TAP(vr_limit), i)
        << ",\"offer\":" << bit(TAP(offer), i) << ",\"rob_ready\":" << bit(TAP(rob_ready), i)
        << ",\"rs_ready\":" << bit(TAP(rs_ready), i) << ",\"fire\":" << bit(TAP(fire), i) << "}";
    comma = true;
  }
  out << "],\"bus\":";
  if (!TAP(bus_valid)) {
    out << "null";
  } else {
    out.owner(TAP(bus_owner));
    out << ",\"pc\":" << TAP(bus_pc) << ",\"addr\":" << TAP(bus_addr)
        << ",\"write\":" << TAP(bus_write) << ",\"mask\":" << TAP(bus_mask)
        << ",\"state\":" << TAP(state) << ",\"ready\":" << TAP(bus_ready) << ",\"launch\":";
    if (TAP(launch)) {
      const unsigned c = TAP(launch) >> 1;
      out.owner(TAP(launch_owner)[c]);
      out << ",\"pc\":" << TAP(launch_pc)[c] << ",\"addr\":" << TAP(launch_addr)[c]
          << ",\"write\":" << bit(TAP(launch_write), c) << ",\"mask\":" << TAP(launch_mask)[c]
          << ",\"ready\":" << bit(TAP(launch_ready), c) << "}";
    } else {
      out << "null";
    }
    out << ",\"reply\":";
    if (TAP(reply)) {
      const unsigned c = TAP(reply) >> 1;
#if defined(CN_CU_EXEC_N1)
      const unsigned injected = TAP(injected);
#else
      const unsigned injected = 0;
#endif
      out.owner(TAP(reply_owner)[c]);
      out << ",\"mask\":" << TAP(reply_mask)[c] << ",\"status\":" << TAP(reply_status)[c]
          << ",\"error\":" << TAP(reply_error)[c] << ",\"ready\":" << bit(TAP(reply_ready), c)
          << ",\"injected\":" << injected << ",\"data\":[";
      for (unsigned w = 0; w < 8; ++w) {
        if (w) out << ",";
        out << TAP(reply_data)[c][w];
      }
      out << "]}";
    } else {
      out << "null";
    }
    out << "}";
  }

  out << ",\"bank\":[";
  comma = false;
  for (unsigned c = 0; c < 2; ++c) {
    if (!bit(TAP(eligible) | TAP(selected) | TAP(held), c)) continue;
    if (comma) out << ",";
    out.owner(TAP(bank_owner)[c]);
    out << ",\"eligible\":" << bit(TAP(eligible), c) << ",\"selected\":" << bit(TAP(selected), c)
        << ",\"ready\":" << bit(TAP(bank_ready), c) << ",\"accepted\":" << bit(TAP(accepted), c)
        << ",\"held\":" << bit(TAP(held), c) << ",\"txn\":" << TAP(txn)[c]
        << ",\"epoch\":" << TAP(epoch)[c] << ",\"parts\":[";
    if (TAP(count)[c] > 4) {
      s.supply_err = true;
      std::fprintf(stderr, "cn041 probe: vector compound overflow at edge %llu\n",
                   (unsigned long long)edge);
      return;
    }
    for (unsigned p = 0; p < TAP(count)[c]; ++p) {
      if (p) out << ",";
      out << "[" << TAP(bank)[c][p] << "," << TAP(addr)[c][p] << "," << TAP(len)[c][p] << "]";
    }
    out << "],\"conflicts\":" << TAP(conflicts)[c] << ",\"data_fire\":" << bit(TAP(data_fire), c)
        << ",\"done\":" << bit(TAP(done), c) << ",\"finish\":" << bit(TAP(finish), c)
        << ",\"base\":" << TAP(base)[c] << ",\"spm\":" << TAP(spm)[c]
        << ",\"stripe\":" << TAP(stripe)[c] << "}";
    comma = true;
  }
  out << "],\"scalar\":[";
  comma = false;
  for (unsigned c = 0; c < 2; ++c) {
    if (!bit(TAP(scalar), c)) continue;
    if (comma) out << ",";
    out.owner(TAP(scalar_owner)[c]);
    out << ",\"pc\":" << TAP(scalar_pc)[c] << ",\"addr\":" << TAP(scalar_addr)[c]
        << ",\"write\":" << bit(TAP(scalar_write), c) << ",\"bytes\":" << TAP(scalar_bytes)[c]
        << ",\"ready\":" << bit(TAP(scalar_ready), c) << "}";
    comma = true;
  }
  out << "],\"response\":[";
  comma = false;
  for (unsigned c = 0; c < 2; ++c) {
    if (!bit(TAP(response), c)) continue;
    if (comma) out << ",";
    out.owner(TAP(response_owner)[c]);
    out << ",\"pc\":" << TAP(response_pc)[c] << ",\"write\":" << bit(TAP(response_write), c)
        << ",\"status\":" << TAP(response_status)[c] << ",\"error\":" << TAP(response_error)[c]
        << ",\"ready\":" << bit(TAP(response_ready), c) << "}";
    comma = true;
  }
  out << "],\"outstanding\":" << TAP(outstanding);
  if (read_trial) {
    // v2: the actual W4 gate and the read data after an accepted read beat.
    out << ",\"read_publish\":" << TAP(read_publish) << ",\"read_data\":";
    if (s.supply_read_pending) {
      out << "[";
      for (unsigned w = 0; w < 8; ++w) {
        if (w) out << ",";
        out << cn041_bits(TAP(bus_rdata), 32u * w, 32u);
      }
      out << "]";
    } else {
      out << "null";
    }
    // The next row owes the read data after a read beat accepted at this P1.
    s.supply_read_pending = TAP(bus_valid) && TAP(bus_ready) && !TAP(bus_write);
  }
  out << "}";
  if (!out.next) {
    s.supply_err = true;
    std::fprintf(stderr, "cn041 probe: rvv_supply row overflow at edge %llu\n",
                 (unsigned long long)edge);
    return;
  }
  *out.next = '\0';
  cn041_write(s.supply_file, s.supply_err, s.supply_records, out.text);
}
#undef TAP

#if defined(CN_CU_MULTI) && !defined(CN_CU_R5_EXEC)
void cn_rvv_wait_tick(CnSim* sim, uint64_t edge) {
  auto& s = sim->rvv_service;
  const auto* root = sim->top->rootp;
#define TAP(name) root->coral_tile_scalar_top__DOT__cnpr_##name
  const bool trial = TAP(rvv_cfg_trial);
  const bool lsu_trial = TAP(rvv_lsu_trial);
  if (!trial && (TAP(wait_release) || TAP(wait_bypass))) {
    s.wait_err = true;
    std::fprintf(stderr, "cn041 probe: unexpected RVV release in reference session\n");
    return;
  }
  if (!lsu_trial && TAP(wait_lsu_bypass)) {
    s.wait_err = true;
    std::fprintf(stderr, "cn041 probe: unexpected RVV LSU relief in reference session\n");
    return;
  }
  if (edge == 1) {
    char header[192];
    std::snprintf(header, sizeof(header),
        "{\"schema\":\"cn_probe_rvv_wait/v%u\",\"run\":\"%s\",\"tile\":0,"
        "\"contexts\":2,\"instances\":3%s}", lsu_trial ? 3u : trial ? 2u : 1u, s.supply_run,
        (trial || lsu_trial) ? cn_rvv_trial_tag(sim) : "");
    uint64_t count = 0;
    if (!cn041_write(s.wait_file, s.wait_err, count, header) ||
        std::fflush(s.wait_file) != 0) {
      s.wait_err = true;
      return;
    }
  }
  // The relief belongs to the Context C041 reports as issuing this bundle.
  const unsigned issue_ctx = TAP(core_issue_ctx) ? 1u : 0u;
  RvvSupplyLine out;
  out << "{\"edge\":" << edge << ",\"ctx\":[";
  for (unsigned c = 0; c < 2; ++c) {
    const auto bit = [c](unsigned mask) { return (mask >> c) & 1u; };
    if (c) out << ",";
    out << "{\"valid\":" << bit(TAP(wait_valid))
        << ",\"pc\":" << uint32_t(TAP(wait_pc) >> (32 * c))
        << ",\"inst\":" << uint32_t(TAP(wait_inst) >> (32 * c))
        << ",\"gen\":" << ((TAP(vme_ctx_gen_flat) >> (16 * c)) & 0xffffu)
        << ",\"seq\":" << uint32_t(TAP(nextopseq_flat) >> (32 * c))
        << ",\"advance\":" << bit(TAP(wait_advance))
        << ",\"rvv\":" << bit(TAP(wait_rvv)) << ",\"cfg\":" << bit(TAP(wait_cfg))
        << ",\"parked\":" << bit(TAP(wait_parked)) << ",\"pending\":" << bit(TAP(wait_pending))
        << ",\"gate\":" << ((TAP(wait_gate) >> (8 * c)) & 0xffu)
        << ",\"wait\":" << ((TAP(waitreason_flat) >> (3 * c)) & 7u)
        << ",\"lsu_space\":" << TAP(wait_lsu_space) << ",\"lsu_ready\":" << TAP(wait_lsu_ready)
        << ",\"rvv_space\":" << TAP(wait_rvv_space)
        << ",\"trap\":" << bit(TAP(wait_trap)) << ",\"flags\":" << bit(TAP(wait_flags));
    if (trial) {
      out << ",\"release\":" << bit(TAP(wait_release)) << ",\"bypass\":" << bit(TAP(wait_bypass));
    }
    if (lsu_trial) {
      out << ",\"lsu_bypass\":" << (c == issue_ctx ? TAP(wait_lsu_bypass) : 0u);
    }
    out << "}";
  }
#undef TAP
  out << "]}";
  if (!out.next) {
    s.wait_err = true;
    std::fprintf(stderr, "cn041 probe: rvv_wait row overflow at edge %llu\n",
                 (unsigned long long)edge);
    return;
  }
  *out.next = '\0';
  cn041_write(s.wait_file, s.wait_err, s.wait_records, out.text);
}
#endif
#endif  // CN_VME_NATIVE

void cn_rvv_service_tick(CnSim* sim) {
  if (!sim->probe.active || sim->rvv_service.file == nullptr || sim->rvv_service.err) {
    return;
  }
  auto* rp = sim->top->rootp;
  const uint64_t edge = sim->posedges + 1;
  const uint32_t dp_lanes = sim->rvv_service.dp_lanes;
  const uint32_t rs_lanes = sim->rvv_service.rs_lanes;
#if defined(CN_VME_NATIVE)
  if (sim->rvv_service.supply_file && !sim->rvv_service.supply_err) {
    cn_rvv_supply_tick(sim, edge);
  }
#if defined(CN_CU_MULTI) && !defined(CN_CU_R5_EXEC)
  if (sim->rvv_service.wait_file && !sim->rvv_service.wait_err) {
    cn_rvv_wait_tick(sim, edge);
  }
#endif
#endif

  const uint64_t o = cn041_bits(
      rp->coral_tile_scalar_top__DOT__cnpr_rvv_falu_offer, 0u, dp_lanes);
  const uint64_t g = cn041_bits(
      rp->coral_tile_scalar_top__DOT__cnpr_rvv_falu_gates, 0u, dp_lanes * 3u);
  const uint32_t e = (rp->coral_tile_scalar_top__DOT__cnpr_rvv_falu_ae & 1u) ? 1u : 0u;
  const uint64_t v = cn041_bits(
      rp->coral_tile_scalar_top__DOT__cnpr_rvv_falu_rs_vld, 0u, rs_lanes);
  const uint64_t p = cn041_bits(
      rp->coral_tile_scalar_top__DOT__cnpr_rvv_falu_pop, 0u, rs_lanes);
  const uint64_t q = cn041_bits(
      rp->coral_tile_scalar_top__DOT__cnpr_rvv_falu_unit_vld, 0u, rs_lanes);
  const uint64_t u = cn041_bits(
      rp->coral_tile_scalar_top__DOT__cnpr_rvv_falu_res_hs, 0u, rs_lanes * 2u);
  const uint64_t a = cn041_bits(
      rp->coral_tile_scalar_top__DOT__cnpr_rvv_falu_arb_grant, 0u, rs_lanes);

  char t_buf[128];
  char r_buf[128];
  char* tp = t_buf;
  char* rp_buf = r_buf;
  t_buf[0] = '\0';
  r_buf[0] = '\0';
  for (uint32_t k = 0; k < rs_lanes; ++k) {
    const uint32_t tk = static_cast<uint32_t>(
        cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_rvv_falu_uop_type, k * 4u, 4u));
    const uint32_t rk = static_cast<uint32_t>(
        cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_rvv_falu_uop_rdy, k * 4u, 4u));
    tp += std::snprintf(tp, static_cast<size_t>(t_buf + sizeof(t_buf) - tp),
                        "%s%u", k ? "," : "", tk);
    rp_buf += std::snprintf(rp_buf, static_cast<size_t>(r_buf + sizeof(r_buf) - rp_buf),
                            "%s%u", k ? "," : "", rk);
  }

  char line[512];
  std::snprintf(line, sizeof(line),
      "{\"edge\":%llu,\"o\":%llu,\"g\":%llu,\"e\":%u,\"v\":%llu,"
      "\"t\":[%s],\"r\":[%s],\"p\":%llu,\"q\":%llu,\"u\":%llu,\"a\":%llu}",
      (unsigned long long)edge, (unsigned long long)o, (unsigned long long)g,
      (unsigned)e, (unsigned long long)v, t_buf, r_buf,
      (unsigned long long)p, (unsigned long long)q,
      (unsigned long long)u, (unsigned long long)a);
  cn041_write(sim->rvv_service.file, sim->rvv_service.err,
              sim->rvv_service.records, line);

  // Passive per-uop FALU identity events (return first, then issue).
  if (sim->rvv_service.uop_file != nullptr && !sim->rvv_service.uop_err) {
    for (uint32_t k = 0; k < rs_lanes; ++k) {
      if (((u >> (2u * k)) & 3u) != 3u) continue;
      const uint32_t ret_ctx = static_cast<uint32_t>(
          cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_rvv_falu_ret_ctx, k * 8u, 8u));
      const uint32_t ret_gen = static_cast<uint32_t>(
          cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_rvv_falu_ret_gen, k * 16u, 16u));
      const uint32_t ret_seq = static_cast<uint32_t>(
          cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_rvv_falu_ret_seq, k * 32u, 32u));
      const uint32_t ret_rob = static_cast<uint32_t>(
          cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_rvv_falu_ret_rob, k * 8u, 8u));
      const uint32_t ret_last = static_cast<uint32_t>(
          cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_rvv_falu_ret_last, k, 1u));
      const uint32_t ret_act = static_cast<uint32_t>(
          cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_rvv_falu_ret_actmask, k * 16u, 16u));
      const uint32_t ret_sew = static_cast<uint32_t>(
          cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_rvv_falu_ret_sew, k * 4u, 4u));
      if (ret_ctx >= 4u || ret_rob >= 32u) {
        sim->rvv_service.uop_err = true;
        std::fprintf(stderr, "cn041 probe: falu return slot out of bounds (ctx=%u rob=%u)\n",
                     ret_ctx, ret_rob);
        break;
      }
      CnRvvFaluSlotMeta& meta = sim->rvv_service.slot_meta[ret_ctx][ret_rob];
      if (!meta.valid || meta.ctx_gen != ret_gen || meta.op_seq != ret_seq) {
        sim->rvv_service.uop_err = true;
        std::fprintf(stderr,
                     "cn041 probe: falu return metadata mismatch at edge %llu (ctx=%u rob=%u)\n",
                     (unsigned long long)edge, ret_ctx, ret_rob);
        break;
      }
      const uint32_t ret_uidx = meta.uop_idx;
      const uint32_t ret_type = meta.uop_type;
      meta.valid = false;
      std::snprintf(line, sizeof(line),
          "{\"edge\":%llu,\"event\":\"return\",\"unit\":%u,\"ctx_slot\":%u,"
          "\"ctx_generation\":%u,\"op_seq\":%u,\"rob_entry\":%u,\"uop_idx\":%u,"
          "\"last_uop\":%u,\"uop_type\":%u,\"active_byte_mask\":%u,\"sew\":%u}",
          (unsigned long long)edge, k, ret_ctx, ret_gen, ret_seq, ret_rob,
          ret_uidx, ret_last, ret_type, ret_act, ret_sew);
      cn041_write(sim->rvv_service.uop_file, sim->rvv_service.uop_err,
                  sim->rvv_service.uop_records, line);
    }
    for (uint32_t k = 0; k < rs_lanes && !sim->rvv_service.uop_err; ++k) {
      if (((q >> k) & 1u) == 0u) continue;
      const uint32_t iss_ctx = static_cast<uint32_t>(
          cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_rvv_falu_iss_ctx, k * 8u, 8u));
      const uint32_t iss_gen = static_cast<uint32_t>(
          cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_rvv_falu_iss_gen, k * 16u, 16u));
      const uint32_t iss_seq = static_cast<uint32_t>(
          cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_rvv_falu_iss_seq, k * 32u, 32u));
      const uint32_t iss_rob = static_cast<uint32_t>(
          cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_rvv_falu_iss_rob, k * 8u, 8u));
      const uint32_t iss_uidx = static_cast<uint32_t>(
          cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_rvv_falu_iss_uidx, k * 8u, 8u));
      const uint32_t iss_type = static_cast<uint32_t>(
          cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_rvv_falu_iss_type, k * 4u, 4u));
      const uint32_t iss_last = static_cast<uint32_t>(
          cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_rvv_falu_iss_last, k, 1u));
      const uint32_t iss_act = static_cast<uint32_t>(
          cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_rvv_falu_iss_actmask, k * 16u, 16u));
      const uint32_t iss_sew = static_cast<uint32_t>(
          cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_rvv_falu_iss_sew, k * 4u, 4u));
      if (iss_ctx >= 4u || iss_rob >= 32u) {
        sim->rvv_service.uop_err = true;
        std::fprintf(stderr, "cn041 probe: falu issue slot out of bounds (ctx=%u rob=%u)\n",
                     iss_ctx, iss_rob);
        break;
      }
      CnRvvFaluSlotMeta& meta = sim->rvv_service.slot_meta[iss_ctx][iss_rob];
      meta.valid = true;
      meta.ctx_gen = static_cast<uint16_t>(iss_gen);
      meta.op_seq = iss_seq;
      meta.uop_idx = static_cast<uint8_t>(iss_uidx);
      meta.uop_type = static_cast<uint8_t>(iss_type);
      std::snprintf(line, sizeof(line),
          "{\"edge\":%llu,\"event\":\"issue\",\"unit\":%u,\"ctx_slot\":%u,"
          "\"ctx_generation\":%u,\"op_seq\":%u,\"rob_entry\":%u,\"uop_idx\":%u,"
          "\"last_uop\":%u,\"uop_type\":%u,\"active_byte_mask\":%u,\"sew\":%u}",
          (unsigned long long)edge, k, iss_ctx, iss_gen, iss_seq, iss_rob,
          iss_uidx, iss_last, iss_type, iss_act, iss_sew);
      cn041_write(sim->rvv_service.uop_file, sim->rvv_service.uop_err,
                  sim->rvv_service.uop_records, line);
    }
  }
}

void cn_rvv_service_close(CnSim* sim) {
  if (sim->rvv_service.file != nullptr) {
    if (sim->probe.active && !sim->rvv_service.err) {
      if (std::fflush(sim->rvv_service.file) != 0) {
        sim->rvv_service.err = true;
        std::fprintf(stderr, "cn041 probe: rvv_service flush failure, omitting trailer\n");
      } else {
        char trailer[192];
        std::snprintf(trailer, sizeof(trailer),
            "{\"event\":\"end\",\"records\":%llu,\"complete\":true}",
            (unsigned long long)sim->rvv_service.records);
        if (std::fprintf(sim->rvv_service.file, "%s\n", trailer) < 0) {
          sim->rvv_service.err = true;
          std::fprintf(stderr, "cn041 probe: rvv_service trailer write failure\n");
        }
      }
    }
    if (std::fflush(sim->rvv_service.file) != 0) sim->rvv_service.err = true;
    if (std::fclose(sim->rvv_service.file) != 0) sim->rvv_service.err = true;
    sim->rvv_service.file = nullptr;
  }
  if (sim->rvv_service.uop_file != nullptr) {
    if (sim->probe.active && !sim->rvv_service.uop_err) {
      if (std::fflush(sim->rvv_service.uop_file) != 0) {
        sim->rvv_service.uop_err = true;
        std::fprintf(stderr, "cn041 probe: rvv_falu_uop flush failure, omitting trailer\n");
      } else {
        char trailer[256];
        std::snprintf(trailer, sizeof(trailer),
            "{\"event\":\"end\",\"records\":%llu,\"first_edge\":1,"
            "\"last_edge\":%llu,\"complete\":true}",
            (unsigned long long)sim->rvv_service.uop_records,
            (unsigned long long)sim->posedges);
        if (std::fprintf(sim->rvv_service.uop_file, "%s\n", trailer) < 0) {
          sim->rvv_service.uop_err = true;
          std::fprintf(stderr, "cn041 probe: rvv_falu_uop trailer write failure\n");
        }
      }
    }
    if (std::fflush(sim->rvv_service.uop_file) != 0) sim->rvv_service.uop_err = true;
    if (std::fclose(sim->rvv_service.uop_file) != 0) sim->rvv_service.uop_err = true;
    sim->rvv_service.uop_file = nullptr;
  }
  auto& s = sim->rvv_service;
  if (s.supply_file) {
    // An accepted read beat owes exactly one following read-data sample.
    if (s.supply_read_pending) {
      s.supply_err = true;
      std::fprintf(stderr,
          "cn041 probe: rvv_supply ends before its trailing read-data sample\n");
    }
    if (sim->probe.active && !s.supply_err && !s.err && !s.uop_err &&
        !sim->probe.issue_err && sim->posedges && s.supply_records == sim->posedges &&
        s.records == sim->posedges && std::fflush(s.supply_file) == 0) {
      char trailer[192];
      std::snprintf(trailer, sizeof(trailer),
          "{\"event\":\"end\",\"complete\":true,\"records\":%llu,"
          "\"first_edge\":1,\"last_edge\":%llu}",
          (unsigned long long)s.supply_records, (unsigned long long)sim->posedges);
      uint64_t count = 0;
      cn041_write(s.supply_file, s.supply_err, count, trailer);
    } else {
      s.supply_err = true;
      std::fprintf(stderr, "cn041 probe: incomplete rvv_supply, omitting trailer\n");
    }
    if (std::fclose(s.supply_file) != 0) {
      s.supply_err = true;
      std::fprintf(stderr, "cn041 probe: rvv_supply close failure\n");
    }
    s.supply_file = nullptr;
    s.supply_read_pending = false;
  }
#if defined(CN_CU_MULTI) && !defined(CN_CU_R5_EXEC)
  if (s.wait_file) {
    bool trailer_started = false;
    if (sim->probe.active && !s.wait_err && !s.supply_err && !s.err && !s.uop_err &&
        !sim->probe.issue_err && !sim->probe.life_err && !sim->probe.arch_err &&
        !sim->probe.vme_region_err && sim->posedges && s.wait_records == sim->posedges &&
        s.supply_records == sim->posedges && s.records == sim->posedges &&
        std::fflush(s.wait_file) == 0) {
      char trailer[128];
      std::snprintf(trailer, sizeof(trailer),
          "{\"event\":\"end\",\"records\":%llu,\"complete\":true}",
          (unsigned long long)s.wait_records);
      uint64_t count = 0;
      trailer_started = true;
      cn041_write(s.wait_file, s.wait_err, count, trailer);
      if (std::fflush(s.wait_file) != 0 || std::ferror(s.wait_file)) s.wait_err = true;
    } else {
      s.wait_err = true;
      std::fprintf(stderr, "cn041 probe: incomplete rvv_wait, omitting trailer\n");
    }
    if (std::fclose(s.wait_file) != 0) {
      s.wait_err = true;
      std::fprintf(stderr, "cn041 probe: rvv_wait close failure\n");
    }
    s.wait_file = nullptr;
    // Even losing just the last newline could leave a parseable success
    // record. Discard our exclusively created file on a late write error.
    if (trailer_started && s.wait_err && std::remove(s.wait_path.c_str()) != 0) {
      std::fprintf(stderr, "cn041 probe: cannot discard failed %s\n", s.wait_path.c_str());
    }
  }
#endif
  sim->rvv_service.err = false;
  sim->rvv_service.records = 0;
  sim->rvv_service.dp_lanes = 0;
  sim->rvv_service.rs_lanes = 0;
  sim->rvv_service.uop_err = false;
  sim->rvv_service.uop_records = 0;
  sim->rvv_service.vlenb = 0;
}

}  // namespace
