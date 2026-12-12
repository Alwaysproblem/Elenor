// cn_rvv_service_probe.inc — T011 Phase A passive RVV FALU service stream.
//
// Textually included inside cn_abi.cc under CN041_PROBE (before cn041_probe.inc).
// Emits <CN041_PROBE_DIR>/rvv_service.jsonl (schema cn_probe_rvv_service/v1)
// at the same P1 pre-edge sample point as cn041_probe_tick, whenever the
// compiled Tile carries an RVV FALU backend (cnpr_rvv_present != 0).
//
// Failure discipline mirrors cn041_probe.inc: any write error latches `err`,
// suppresses subsequent writes, and omits the completion trailer. `records`
// in the trailer counts the exact number of edge rows written (edges 1..N).

namespace {

bool cn_rvv_service_open(CnSim* sim, const char* dir) {
  auto* rp = sim->top->rootp;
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
  sim->rvv_service.file = std::fopen(path, "w");
  if (sim->rvv_service.file == nullptr) {
    std::fprintf(stderr, "cn041 probe: cannot open %s for writing\n", path);
    return false;
  }
  sim->rvv_service.err = false;
  sim->rvv_service.records = 0;
  sim->rvv_service.dp_lanes = dp_lanes;
  sim->rvv_service.rs_lanes = rs_lanes;
  return true;
}

void cn_rvv_service_write_header(CnSim* sim) {
  if (sim->rvv_service.file == nullptr) return;
  auto* rp = sim->top->rootp;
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

void cn_rvv_service_tick(CnSim* sim) {
  if (!sim->probe.active || sim->rvv_service.file == nullptr || sim->rvv_service.err) {
    return;
  }
  auto* rp = sim->top->rootp;
  const uint64_t edge = sim->posedges + 1;
  const uint32_t dp_lanes = sim->rvv_service.dp_lanes;
  const uint32_t rs_lanes = sim->rvv_service.rs_lanes;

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
}

void cn_rvv_service_close(CnSim* sim) {
  if (sim->rvv_service.file == nullptr) return;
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
  std::fflush(sim->rvv_service.file);
  std::fclose(sim->rvv_service.file);
  sim->rvv_service.file = nullptr;
  sim->rvv_service.err = false;
  sim->rvv_service.records = 0;
  sim->rvv_service.dp_lanes = 0;
  sim->rvv_service.rs_lanes = 0;
}

}  // namespace
