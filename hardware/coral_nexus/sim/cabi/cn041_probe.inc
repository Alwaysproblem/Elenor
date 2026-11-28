// cn041_probe.inc — C041 passive verification probe implementation.
//
// Textually included inside cn_abi.cc after the CnSim definition, guarded by
// CN041_PROBE (defined only for CN_TILE_SCALAR_TOP). Never a standalone
// translation unit.
//
// Everything written here is a real observed value read at the single P1
// pre-edge sample point of bp_tick — the exact same point where the ABI
// decides retire-lane acceptance — plus real SRAM contents of the shared
// l1_bank read from the Verilator model root. Nothing is reconstructed from
// the retire trace, no clock is advanced for observation, and no value is
// fabricated: x0 has no storage anywhere in the core, so the emitted
// gpr[0] is the probe-side architectural constant zero documented in the
// schema header, never sampled core state.
//
// Opt-in only: CN041_PROBE_DIR unset or empty disables everything (the only
// cost in ordinary runs is two branch checks per tick). When enabled, the
// producer is exactly this C ABI library inside the cosim process, so the
// sidecar files are never written by the Python side.
//
// Files (read-only outputs under the caller-provided fresh directory):
//   probes.txt      — cn_probe/v1 lifecycle + ledger records (W7 evidence)
//   arch_raw.jsonl  — cn_probe_arch/v1 per-owner architectural state
//   issue_raw.jsonl — cn_probe_issue/v1 dispatch acceptance + counters
//
// Failure discipline: a write failure disables further writes to that file
// and the trailer is then never emitted, so consumers must reject the file;
// an explicit diagnostic goes to stderr. No truncation is ever tolerated.

// constants shared with cn_abi.cc's anonymous namespace (kProbe* are declared
// there before the inclusion point).

namespace {

constexpr uint64_t kProbeUserBytesPerBank = 63488;  // SPM(65536)-RESERVED(2048)
constexpr uint32_t kLcOpRetire = 10;                // c040_endpoint_pkg L_RETIRE
constexpr uint32_t kLcRspRetired = 2;               // c040_endpoint_pkg L_RETIRED
constexpr uint32_t kCmdDrain = 1;                   // c033_event_pkg CMD_DRAIN
constexpr uint32_t kCmdFinish = 3;                  // c033_event_pkg CMD_FINISH

template <typename T>
void cn041_owner_words(const T& flat, uint32_t bit0, uint64_t w[8]) {
  for (uint32_t i = 0; i < 8; ++i) w[i] = cn041_bits(flat, bit0 + i * 64u, 64u);
}

// The owner JSON fragment in contract order (tile_id first); `w` is the
// LSB-first word decomposition defined in cn_abi.cc.
void cn041_owner_json(char* out, size_t len, const uint64_t w[8]) {
  std::snprintf(out, len,
      "\"tile_id\":%llu,\"ctx_slot\":%llu,\"ctx_generation\":%llu,"
      "\"launch_generation\":%llu,\"root_launch_generation\":%llu,"
      "\"dispatch_ordinal\":%llu,\"task_id\":%llu,\"context_handle\":%llu",
      (unsigned long long)w[7], (unsigned long long)w[6],
      (unsigned long long)w[5], (unsigned long long)w[4],
      (unsigned long long)w[3], (unsigned long long)w[2],
      (unsigned long long)w[1], (unsigned long long)w[0]);
}

// Compose the full owner of ticket `tix` exactly the way the endpoint's own
// ticket_owner() does: context_handle/task/dispatch/root/launch/generation
// from the per-ticket arrays, ctx_slot from tk_slot, tile_id fixed.
void cn041_ticket_owner_words(CnModel* top, uint32_t tix, uint64_t w[8]) {
  auto* rp = top->rootp;
  const uint32_t bit0 = tix * 64u;
  w[0] = cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_ep_tk_handle_flat, bit0, 64u);
  w[1] = cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_ep_tk_task_flat, bit0, 64u);
  w[2] = cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_ep_tk_dispatch_flat, bit0, 64u);
  w[3] = cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_ep_tk_root_flat, bit0, 64u);
  w[4] = cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_ep_tk_launch_flat, bit0, 64u);
  w[5] = cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_ep_tk_gen_flat, bit0, 64u);
  w[6] = cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_ep_tk_slot_flat, tix, 1u);
  w[7] = rp->coral_tile_scalar_top__DOT__cnpr_tile_id;
}

void cn041_emit_l1_ledger(CnSim* sim, uint64_t edge) {
  auto* rp = sim->top->rootp;
  char line[4096];
  char held[640], bound[640], freeb[640];
  char* hp = held; char* bp = bound; char* fp = freeb;
  for (uint32_t b = 0; b < kProbeBanks; ++b) {
    const uint64_t h = cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_ep_dbg_held_bytes,
                                  b * kProbeByteAw, kProbeByteAw);
    const uint64_t bd = cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_ep_dbg_bound_bytes,
                                   b * kProbeByteAw, kProbeByteAw);
    const uint64_t fr = cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_ep_dbg_free_bytes,
                                   b * kProbeByteAw, kProbeByteAw);
    hp += std::sprintf(hp, "%s%llu", b ? "," : "", (unsigned long long)h);
    bp += std::sprintf(bp, "%s%llu", b ? "," : "", (unsigned long long)bd);
    fp += std::sprintf(fp, "%s%llu", b ? "," : "", (unsigned long long)fr);
  }
  std::snprintf(line, sizeof(line),
      "{\"edge\":%llu,\"tile\":%llu,\"phase\":\"P1\",\"event\":\"l1_ledger\","
      "\"pool_version\":%llu,\"held\":[%s],\"bound\":[%s],\"free\":[%s]}",
      (unsigned long long)edge,
      (unsigned long long)rp->coral_tile_scalar_top__DOT__cnpr_tile_id,
      (unsigned long long)rp->coral_tile_scalar_top__DOT__cnpr_ep_pool_version,
      held, bound, freeb);
  cn041_write(sim->probe.life, sim->probe.life_err, sim->probe.life_records, line);
}

// Sample the architecturally persisted frame bytes of context `c` at the
// drain edge: only bytes inside the real bank/start/bytes projection, each
// with its real validity bit. bank_addr is the bank-relative offset.
void cn041_emit_frame_bytes(CnSim* sim, uint64_t edge, uint32_t c) {
  auto* rp = sim->top->rootp;
  auto& pdata = rp->coral_tile_scalar_top__DOT__u_lsu__DOT__ubank__DOT__mem_data;
  auto& pbval = rp->coral_tile_scalar_top__DOT__u_lsu__DOT__ubank__DOT__mem_bval;
  char line[256];
  for (uint32_t b = 0; b < kProbeBanks; ++b) {
    const uint64_t base = cn041_bits(
        rp->coral_tile_scalar_top__DOT__cnpr_ep_place_bank_base_flat,
        (c * kProbeBanks + b) * kProbeByteAw, kProbeByteAw);
    const uint64_t bytes = cn041_bits(
        rp->coral_tile_scalar_top__DOT__cnpr_ep_place_bank_bytes_flat,
        (c * kProbeBanks + b) * kProbeByteAw, kProbeByteAw);
    for (uint64_t off = 0; off < bytes; ++off) {
      const uint64_t bank_addr = base + off;
      if (bank_addr >= kProbeBankBytes) break;  // projection never wraps
      const uint32_t word = (uint32_t)(bank_addr / kProbeDataBytes);
      const uint32_t byi = (uint32_t)(bank_addr % kProbeDataBytes);
      const uint32_t packed = pdata[b][word].data()[byi / 4u];
      const uint32_t byteval = (packed >> ((byi % 4u) * 8u)) & 0xFFu;
      const uint32_t valid = (pbval[b][word] >> byi) & 1u;
      std::snprintf(line, sizeof(line),
          "{\"edge\":%llu,\"event\":\"frame_byte\",\"ctx\":%u,\"bank\":%u,"
          "\"byte\":%llu,\"data\":%u,\"valid\":%u}",
          (unsigned long long)edge, c, b, (unsigned long long)bank_addr,
          byteval, valid);
      cn041_write(sim->probe.arch, sim->probe.arch_err, sim->probe.arch_records, line);
    }
  }
}

// Per-tick probe emission. Called from bp_tick at the sole P1 pre-edge sample
// point, after the ABI's own pre-edge handshake snapshot and before the P2
// rising edge. `edge` is the upcoming posedge ordinal (sim->posedges + 1),
// the same ordinal space as retire-lane metadata_value.
void cn041_probe_tick(CnSim* sim) {
  if (!sim->probe.active) return;
  CnModel* top = sim->top;
  auto* rp = top->rootp;
  const uint64_t edge = sim->posedges + 1;
  const uint64_t tile = rp->coral_tile_scalar_top__DOT__cnpr_tile_id;
  const uint32_t nctx = (uint32_t)rp->coral_tile_scalar_top__DOT__cnpr_context_count;
  char line[8192];
  char ownerbuf[640];
  if (rp->coral_tile_scalar_top__DOT__cnpr_t09_req_fire) {
    std::snprintf(line, sizeof(line),
        "{\"edge\":%llu,\"event\":\"scalar_load_accepted\",\"key\":%llu,\"pc\":%u}",
        (unsigned long long)edge, (unsigned long long)rp->coral_tile_scalar_top__DOT__cnpr_t09_req_key,
        unsigned(rp->coral_tile_scalar_top__DOT__cnpr_t09_req_pc));
    cn041_write(sim->probe.issue, sim->probe.issue_err, sim->probe.issue_records, line);
  }
  const unsigned hold_stage = rp->coral_tile_scalar_top__DOT__cnpr_t09_stage;
  if (hold_stage != 0) {
    std::snprintf(line, sizeof(line),
        "{\"edge\":%llu,\"event\":\"scalar_head_hold\",\"stage\":%u,\"rsp_key\":%llu,"
        "\"rsp_pc\":%u,\"data\":%u,\"head_live\":%u,\"head_key\":%llu,\"head_pc\":%u,\"inst\":%u}",
        (unsigned long long)edge, hold_stage, (unsigned long long)rp->coral_tile_scalar_top__DOT__cnpr_t09_rsp_key,
        unsigned(rp->coral_tile_scalar_top__DOT__cnpr_t09_rsp_pc),
        unsigned(rp->coral_tile_scalar_top__DOT__cnpr_t09_rsp_data),
        unsigned(rp->coral_tile_scalar_top__DOT__cnpr_t09_head_live),
        (unsigned long long)rp->coral_tile_scalar_top__DOT__cnpr_t09_head_key,
        unsigned(rp->coral_tile_scalar_top__DOT__cnpr_t09_head_pc),
        unsigned(rp->coral_tile_scalar_top__DOT__cnpr_t09_head_inst));
    cn041_write(sim->probe.issue, sim->probe.issue_err, sim->probe.issue_records, line);
  }

  // ---- lifecycle: CMD_DRAIN / CMD_FINISH acceptance (wire-verbatim) -------
  const bool cmd_fire = rp->coral_tile_scalar_top__DOT__cnpr_ep_cmd_valid &&
                        rp->coral_tile_scalar_top__DOT__cnpr_ep_cmd_ready &&
                        !rp->coral_tile_scalar_top__DOT__cnpr_ep_cmd_reject;
  const uint32_t cmd_kind = rp->coral_tile_scalar_top__DOT__cnpr_ep_cmd_kind;
  if (cmd_fire && cmd_kind == kCmdDrain) {
    uint64_t w[8];
    cn041_owner_words(rp->coral_tile_scalar_top__DOT__cnpr_ep_cmd_owner_flat, 0u, w);
    cn041_owner_json(ownerbuf, sizeof(ownerbuf), w);
    const uint64_t slot64 = w[6];
    const uint32_t slot = (uint32_t)slot64;
    const uint64_t evidence =
        (uint64_t)(rp->coral_tile_scalar_top__DOT__cnpr_ep_cmd_exec_drained ? 1u : 0u) |
        ((uint64_t)(rp->coral_tile_scalar_top__DOT__cnpr_ep_cmd_no_old_inflight ? 1u : 0u) << 1) |
        ((uint64_t)(rp->coral_tile_scalar_top__DOT__cnpr_ep_cmd_region_ended ? 1u : 0u) << 2);
    const uint64_t arena_gen =
        (slot64 < nctx)
            ? cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_ep_place_arena_gen_flat,
                         slot * 64u, 64u)
            : 0u;
    std::snprintf(line, sizeof(line),
        "{\"edge\":%llu,\"tile\":%llu,\"phase\":\"P1\",\"event\":\"exec_drained\","
        "\"owner\":{%s},\"arena_alloc_gen\":%llu,\"evidence\":%llu}",
        (unsigned long long)edge, (unsigned long long)tile, ownerbuf,
        (unsigned long long)arena_gen, (unsigned long long)evidence);
    cn041_write(sim->probe.life, sim->probe.life_err, sim->probe.life_records, line);

    // Architectural final state of the drained context, sampled at the exact
    // drain edge — after final writeback, before any reclaim/reset of the
    // register banks. The arena generation comes from the context's real
    // placement projection, never recomputed.
    if (slot64 < nctx) {
      std::snprintf(line, sizeof(line),
          "{\"edge\":%llu,\"event\":\"drain\",\"ctx\":%u,\"ctx_generation\":%llu}",
          (unsigned long long)edge, slot, (unsigned long long)w[5]);
      cn041_write(sim->probe.arch, sim->probe.arch_err, sim->probe.arch_records, line);
      // gpr: element [0] is the documented probe-side architectural zero.
      char* p = line;
      p += std::sprintf(p, "{\"edge\":%llu,\"event\":\"rf\",\"ctx\":%u,\"regs\":[",
                        (unsigned long long)edge, slot);
      for (uint32_t r = 0; r < 32; ++r) {
        p += std::sprintf(p, "%s%u", r ? "," : "",
                          (uint32_t)rp->coral_tile_scalar_top__DOT__cnpr_gpr_flat[slot][r]);
      }
      std::sprintf(p, "]}");
      cn041_write(sim->probe.arch, sim->probe.arch_err, sim->probe.arch_records, line);
      p = line;
      p += std::sprintf(p, "{\"edge\":%llu,\"event\":\"fpr\",\"ctx\":%u,\"regs\":[",
                        (unsigned long long)edge, slot);
      for (uint32_t r = 0; r < 32; ++r) {
        p += std::sprintf(p, "%s%u", r ? "," : "",
                          (uint32_t)rp->coral_tile_scalar_top__DOT__cnpr_fpr_flat[slot][r]);
      }
      std::sprintf(p, "]}");
      cn041_write(sim->probe.arch, sim->probe.arch_err, sim->probe.arch_records, line);
      const uint32_t fflags = rp->coral_tile_scalar_top__DOT__cnpr_fflags_flat[slot];
      const uint32_t frm = rp->coral_tile_scalar_top__DOT__cnpr_frm_flat[slot];
      std::snprintf(line, sizeof(line),
          "{\"edge\":%llu,\"event\":\"csr\",\"ctx\":%u,\"fflags\":%u,\"frm\":%u,"
          "\"fcsr\":%u}",
          (unsigned long long)edge, slot, fflags, frm, ((frm & 7u) << 5) | (fflags & 31u));
      cn041_write(sim->probe.arch, sim->probe.arch_err, sim->probe.arch_records, line);
      cn041_emit_frame_bytes(sim, edge, slot);
    } else {
      std::snprintf(line, sizeof(line),
          "{\"edge\":%llu,\"event\":\"drain_missing\",\"ctx_slot\":%u,"
          "\"reason\":\"owner ctx_slot out of context range\"}",
          (unsigned long long)edge, slot);
      cn041_write(sim->probe.arch, sim->probe.arch_err, sim->probe.arch_records, line);
    }
  }
  if (cmd_fire && cmd_kind == kCmdFinish) {
    uint64_t w[8];
    cn041_owner_words(rp->coral_tile_scalar_top__DOT__cnpr_ep_cmd_owner_flat, 0u, w);
    cn041_owner_json(ownerbuf, sizeof(ownerbuf), w);
    std::snprintf(line, sizeof(line),
        "{\"edge\":%llu,\"tile\":%llu,\"phase\":\"P1\",\"event\":\"completion_stored\","
        "\"owner\":{%s},\"status\":%u,\"first_fault_ref\":%llu}",
        (unsigned long long)edge, (unsigned long long)tile, ownerbuf,
        (uint32_t)rp->coral_tile_scalar_top__DOT__cnpr_ep_fin_status,
        (unsigned long long)rp->coral_tile_scalar_top__DOT__cnpr_ep_fin_ref);
    cn041_write(sim->probe.life, sim->probe.life_err, sim->probe.life_records, line);
  }

  // ---- lifecycle: ledger L_RETIRE -> L_RETIRED reply (local reclaim) ------
  if (rp->coral_tile_scalar_top__DOT__cnpr_ep_reply_fire &&
      rp->coral_tile_scalar_top__DOT__cnpr_ep_lc_op == kLcOpRetire &&
      rp->coral_tile_scalar_top__DOT__cnpr_ep_lg_rsp_code == kLcRspRetired) {
    const uint32_t tix = rp->coral_tile_scalar_top__DOT__cnpr_ep_lc_tix;
    uint64_t w[8];
    cn041_ticket_owner_words(top, tix, w);
    cn041_owner_json(ownerbuf, sizeof(ownerbuf), w);
    const uint64_t arena_gen = cn041_bits(
        rp->coral_tile_scalar_top__DOT__cnpr_ep_tk_arena_flat, tix * 64u, 64u);
    const uint64_t pver = rp->coral_tile_scalar_top__DOT__cnpr_ep_pool_version;
    std::snprintf(line, sizeof(line),
        "{\"edge\":%llu,\"tile\":%llu,\"phase\":\"P1\",\"event\":\"local_reclaim\","
        "\"owner\":{%s},\"arena_alloc_gen\":%llu,\"pool_version_after\":%llu}",
        (unsigned long long)edge, (unsigned long long)tile, ownerbuf,
        (unsigned long long)arena_gen, (unsigned long long)(pver + 1u));
    cn041_write(sim->probe.life, sim->probe.life_err, sim->probe.life_records, line);
  }

  // ---- lifecycle: per-bank l1_ledger, baseline then pool_version changes --
  const uint64_t pool_version = rp->coral_tile_scalar_top__DOT__cnpr_ep_pool_version;
  if (!sim->probe.ledger_baseline_written) {
    cn041_emit_l1_ledger(sim, edge);
    sim->probe.ledger_baseline_written = true;
  } else if (pool_version != sim->probe.prev_pool_version) {
    cn041_emit_l1_ledger(sim, edge);
  }
  sim->probe.prev_pool_version = pool_version;

  // ---- launch entries (arch): real entry start + window facts -------------
  for (uint32_t c = 0; c < nctx; ++c) {
    if (((rp->coral_tile_scalar_top__DOT__cnpr_entry_start_valid >> c) & 1u) == 0u) continue;
    sim->probe.first_issue_done[c] = false;
    const uint64_t pc = cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_entry_pc_flat, c * 32u, 32u);
    const uint64_t ctxgen = cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_ep_place_ctx_gen_flat, c * 64u, 64u);
    const uint64_t stripe = cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_ep_place_stripe_flat, c * 64u, 64u);
    const uint64_t reserved = cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_ep_place_reserved_flat, c * 64u, 64u);
    const uint64_t agen = cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_ep_place_arena_gen_flat, c * 64u, 64u);
    const uint64_t pvalid = cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_ep_place_valid_flat, c, 1u);
    const uint64_t firstseq = cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_nextopseq_flat, c * 32u, 32u);
    const uint32_t a0v = (rp->coral_tile_scalar_top__DOT__cnpr_launch_a0_valid >> c) & 1u;
    char bases[640]; char lens[640];
    char* bp2 = bases; char* lp2 = lens;
    for (uint32_t b = 0; b < kProbeBanks; ++b) {
      const uint64_t ba = cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_ep_place_bank_base_flat,
                                     (c * kProbeBanks + b) * kProbeByteAw, kProbeByteAw);
      const uint64_t bb = cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_ep_place_bank_bytes_flat,
                                     (c * kProbeBanks + b) * kProbeByteAw, kProbeByteAw);
      bp2 += std::sprintf(bp2, "%s%llu", b ? "," : "", (unsigned long long)ba);
      lp2 += std::sprintf(lp2, "%s%llu", b ? "," : "", (unsigned long long)bb);
    }
    uint64_t ow[8];
    cn041_owner_words(rp->coral_tile_scalar_top__DOT__cnpr_ep_ctx_owner_flat,
                      c * 512u, ow);
    cn041_owner_json(ownerbuf, sizeof(ownerbuf), ow);
    std::snprintf(line, sizeof(line),
        "{\"edge\":%llu,\"event\":\"launch\",\"ctx\":%u,\"ctx_generation\":%llu,"
        "\"owner\":{%s},\"pc\":%llu,\"a0_valid\":%u,\"a0\":%u,\"window_base\":[%s],"
        "\"window_bytes\":[%s],\"stripe\":%llu,\"reserved\":%llu,"
        "\"arena_generation\":%llu,\"place_valid\":%llu,\"first_owner_op_seq\":%llu,"
        "\"window_cpu_base\":%llu,\"window_valid\":%llu}",
        (unsigned long long)edge, c, (unsigned long long)ctxgen, ownerbuf,
        (unsigned long long)pc, a0v,
        (uint32_t)rp->coral_tile_scalar_top__DOT__cnpr_launch_a0_data,
        bases, lens, (unsigned long long)stripe, (unsigned long long)reserved,
        (unsigned long long)agen, (unsigned long long)pvalid,
        (unsigned long long)firstseq,
        (unsigned long long)cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_window_cpu_base, c*32u, 32u),
        (unsigned long long)cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_window_valid, c, 1u));
    cn041_write(sim->probe.arch, sim->probe.arch_err, sim->probe.arch_records, line);
  }

  // ---- issue acceptance boundary + counters (dense per tick) --------------
  const uint32_t issue_ctx = rp->coral_tile_scalar_top__DOT__cnpr_core_issue_ctx;
  const uint32_t dvalid = rp->coral_tile_scalar_top__DOT__cnpr_disp_valid;
  const uint32_t dready = rp->coral_tile_scalar_top__DOT__cnpr_disp_ready;
  {
    char lanes[2048];
    char* lp3 = lanes;
    uint32_t first_lane = 4;
    for (uint32_t l = 0; l < 4; ++l) {
      const uint32_t lv = (dvalid >> l) & 1u;
      const uint32_t lr = (dready >> l) & 1u;
      const uint64_t pc = cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_disp_pc_flat, l * 32u, 32u);
      const uint64_t inst = cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_disp_inst_flat, l * 32u, 32u);
      const uint64_t os = cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_disp_opseq_flat, l * 32u, 32u);
      lp3 += std::sprintf(lp3,
          "%s{\"lane\":%u,\"valid\":%u,\"ready\":%u,\"pc\":%llu,\"inst\":%llu,"
          "\"op_seq\":%llu}",
          l ? "," : "", l, lv, lr, (unsigned long long)pc,
          (unsigned long long)inst, (unsigned long long)os);
      if (lv && lr && first_lane == 4u) first_lane = l;
    }
    char ctxbuf[2048];
    char* cp2 = ctxbuf;
    for (uint32_t c = 0; c < nctx; ++c) {
      cp2 += std::sprintf(cp2,
          "%s{\"stall_event\":%llu,\"stall_region\":%llu,\"stall_fetch\":%llu,"
          "\"stall_csr\":%llu,\"stall_operand\":%llu,\"stall_dest\":%llu,"
          "\"stall_engine_queue\":%llu,\"n_retired\":%llu,\"rob_space\":%llu,"
          "\"next_op_seq\":%llu,\"wait_reason\":%llu,\"fetch_epoch\":%llu,\"launch_state_step\":%u}",
          c ? "," : "",
          (unsigned long long)cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_stall_event_flat, c * 16u, 16u),
          (unsigned long long)cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_stall_region_flat, c * 16u, 16u),
          (unsigned long long)cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_stall_fetch_flat, c * 16u, 16u),
          (unsigned long long)cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_stall_csr_flat, c * 16u, 16u),
          (unsigned long long)cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_stall_operand_flat, c * 16u, 16u),
          (unsigned long long)cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_stall_dest_flat, c * 16u, 16u),
          (unsigned long long)cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_stall_engineq_flat, c * 16u, 16u),
          (unsigned long long)cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_nretired_flat, c * 4u, 4u),
          (unsigned long long)cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_robspace_flat, c * 5u, 5u),
          (unsigned long long)cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_nextopseq_flat, c * 32u, 32u),
          (unsigned long long)cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_waitreason_flat, c * 3u, 3u),
          (unsigned long long)cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_fetchepoch_flat, c * 32u, 32u),
          unsigned(cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_launch_progress, c * 8u, 8u)));
    }
    std::snprintf(line, sizeof(line),
        "{\"edge\":%llu,\"event\":\"issue_edge\",\"issue_ctx\":%u,\"lanes\":[%s],"
        "\"counters\":{\"fetch_stale_rejected\":%u,\"stale_rf_rejected\":%u,"
        "\"stale_rob_rejected\":%u,\"ctx\":[%s]}}",
        (unsigned long long)edge, issue_ctx, lanes,
        (uint32_t)rp->coral_tile_scalar_top__DOT__cnpr_fetch_stale_rejected,
        (uint32_t)rp->coral_tile_scalar_top__DOT__cnpr_stale_rf_rejected,
        (uint32_t)rp->coral_tile_scalar_top__DOT__cnpr_stale_rob_rejected,
        ctxbuf);
    cn041_write(sim->probe.issue, sim->probe.issue_err, sim->probe.issue_records, line);

    // first issue per context: the first edge a lane actually fires while the
    // scheduler presents that context's bundle.
    if (first_lane != 4u && issue_ctx < nctx && !sim->probe.first_issue_done[issue_ctx]) {
      sim->probe.first_issue_done[issue_ctx] = true;
      const uint64_t pc = cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_disp_pc_flat,
                                     first_lane * 32u, 32u);
      const uint64_t inst = cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_disp_inst_flat,
                                       first_lane * 32u, 32u);
      std::snprintf(line, sizeof(line),
          "{\"edge\":%llu,\"event\":\"first_issue\",\"ctx\":%u,\"pc\":%llu,\"inst\":%llu}",
          (unsigned long long)edge, issue_ctx, (unsigned long long)pc,
          (unsigned long long)inst);
      cn041_write(sim->probe.issue, sim->probe.issue_err, sim->probe.issue_records, line);
    }
    // independent retire witness: the core's own per-context retired-lane
    // count at this edge (never derived from the ABI retire records).
    for (uint32_t c = 0; c < nctx; ++c) {
      const uint64_t nr = cn041_bits(rp->coral_tile_scalar_top__DOT__cnpr_nretired_flat, c * 4u, 4u);
      if (nr == 0u) continue;
      std::snprintf(line, sizeof(line),
          "{\"edge\":%llu,\"event\":\"retire_edge\",\"ctx\":%u,\"retire_lanes\":%llu}",
          (unsigned long long)edge, c, (unsigned long long)nr);
      cn041_write(sim->probe.issue, sim->probe.issue_err, sim->probe.issue_records, line);
    }
  }
}

// Open the three sidecar files when CN041_PROBE_DIR names a directory.
// Failure to open any requested file fails the session closed (bp_begin
// returns null): a silently missing probe would otherwise masquerade as a
// passing run without evidence.
bool cn041_probe_open(CnSim* sim) {
  const char* dir = std::getenv("CN041_PROBE_DIR");
  const char* delay = std::getenv("CN041_HOLD_SCALAR_LOAD_CYCLES");
  if (delay != nullptr && *delay != '\0') {
    const char* end = delay + std::strlen(delay);
    uint32_t cycles = 0;
    auto parsed = std::from_chars(delay, end, cycles);
    if (!dir || !*dir || parsed.ec != std::errc{} || parsed.ptr != end || cycles == 0 ||
        sim->top->rootp->coral_tile_scalar_top__DOT__cnpr_context_count != 2) return false;
    sim->top->t09_hold_load_cycles_i = cycles;
  }
  if (dir == nullptr || dir[0] == '\0') return true;
  auto open_one = [&](const char* name, FILE** out) -> bool {
    char path[4096];
    std::snprintf(path, sizeof(path), "%s/%s", dir, name);
    *out = std::fopen(path, "w");
    if (*out == nullptr) {
      std::fprintf(stderr, "cn041 probe: cannot open %s for writing\n", path);
      return false;
    }
    return true;
  };
  const bool ok = open_one("probes.txt", &sim->probe.life) &&
                  open_one("arch_raw.jsonl", &sim->probe.arch) &&
                  open_one("issue_raw.jsonl", &sim->probe.issue);
  if (!ok) {
    // no half-open probe: close whatever opened so nothing partially written
    // can masquerade as evidence.
    for (FILE** f : {&sim->probe.life, &sim->probe.arch, &sim->probe.issue}) {
      if (*f != nullptr) {
        std::fclose(*f);
        *f = nullptr;
      }
    }
    return false;
  }
  auto* rp = sim->top->rootp;
  char hdr[256];
  std::snprintf(hdr, sizeof(hdr),
      "{\"schema\":\"cn_probe/v1\",\"tile\":%llu,\"banks\":16,"
      "\"bank_bytes\":65536,\"user_bytes\":%llu}",
      (unsigned long long)rp->coral_tile_scalar_top__DOT__cnpr_tile_id,
      (unsigned long long)kProbeUserBytesPerBank);
  cn041_write(sim->probe.life, sim->probe.life_err, sim->probe.life_records, hdr);
  std::snprintf(hdr, sizeof(hdr),
      "{\"schema\":\"cn_probe_arch/v1\",\"tile\":%llu,\"gpr0_const_zero\":true,"
      "\"frame_byte_origin\":\"bank_addr\"}",
      (unsigned long long)rp->coral_tile_scalar_top__DOT__cnpr_tile_id);
  cn041_write(sim->probe.arch, sim->probe.arch_err, sim->probe.arch_records, hdr);
  std::snprintf(hdr, sizeof(hdr),
      "{\"schema\":\"cn_probe_issue/v1\",\"tile\":%llu,\"lanes\":4}",
      (unsigned long long)rp->coral_tile_scalar_top__DOT__cnpr_tile_id);
  cn041_write(sim->probe.issue, sim->probe.issue_err, sim->probe.issue_records, hdr);
  sim->probe.active = !sim->probe.life_err && !sim->probe.arch_err && !sim->probe.issue_err;
  if (!sim->probe.active) {
    std::fprintf(stderr, "cn041 probe: header write failure, probe disabled\n");
  }
  return true;
}

// Close out the sidecars: write the completion trailer first (only when no
// write failure occurred), flush and close. `records` in the trailer counts
// every line of the file, header and trailer included, so a consumer can
// verify the exact line count. A file without its trailer is evidence of
// truncation and must be rejected by every consumer.
void cn041_probe_close(CnSim* sim) {
  if (!sim->probe.active &&
      sim->probe.life == nullptr && sim->probe.arch == nullptr &&
      sim->probe.issue == nullptr) {
    return;
  }
  auto finish = [&](FILE* f, bool err, uint64_t count, bool active) {
    if (f == nullptr) return;
    if (active && !err) {
      char trailer[192];
      std::snprintf(trailer, sizeof(trailer),
          "{\"event\":\"end\",\"records\":%llu,\"complete\":true}",
          (unsigned long long)(count + 1u));
      std::fprintf(f, "%s\n", trailer);
    }
    std::fflush(f);
    std::fclose(f);
  };
  finish(sim->probe.life, sim->probe.life_err, sim->probe.life_records, sim->probe.active);
  finish(sim->probe.arch, sim->probe.arch_err, sim->probe.arch_records, sim->probe.active);
  finish(sim->probe.issue, sim->probe.issue_err, sim->probe.issue_records, sim->probe.active);
  sim->probe.life = nullptr;
  sim->probe.arch = nullptr;
  sim->probe.issue = nullptr;
  sim->probe.active = false;
}

}  // namespace
