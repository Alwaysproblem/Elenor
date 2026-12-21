// Shared execution provider: T004 N1 or the separately compiled T007 model.
//
// Textually included at file scope in cn_abi.cc and compiled ONLY under
// CN_CU_EXEC_N1. CN_CU_MULTI selects projection v2 (never inferred from table
// contents); both use the LP64 records in cu_exec_n1_candidate.h and the
// same exec-qualified P0. This preserves the session discipline the
// interface review authorized:
//
//   * bp_cu_exec_caps_v1   — sealed digests from the generated identity table;
//     the Tile/Context/instance counts are READ BACK from a real transient
//     model's cu_hw_*_o32 ports and cross-checked against the sealed build
//     constants (never the config's self-report). Wrong version/length writes
//     nothing.
//   * bp_cu_exec_bind_v1   — dedicated construction of an EXEC session. The
//     full 64-bit program_epoch survives (the N1 install path widened it); the
//     fixed A/B program ids, slot origin/geometry, text bounds and entry stay
//     strict. The selected ShadowTables owns the atomic bijective
//     commit binding; on any failure *out and every state stay untouched. No
//     RTL launch happens here.
//   * bp_cu_exec_attach_v1 — untrusted upload: deep copy, re-hash, full
//     structural validation, atomic publish of the shadow tables only.
//   * bp_cu_exec_drive_v1  — the exec-qualified P0. TASK_BIND frames are
//     identity-checked against the counted setups byte-for-byte
//     (cu_exec_bind_check.c) and TASK_COMMIT_FINAL frames against the real
//     cu_final_valid_o/cu_final_key_o W1 readback; a wrong one is refused with
//     zero side effect and never reaches RTL. Staging then reuses the exact
//     v2 drive path.
//
// Cross-mode isolation: bare bp_drive, bp_vme_attach and the v1 CU mutators
// refuse an exec handle (guards in their own bodies); these entries refuse
// every legacy/staging handle. The deep-copied A/B tables stream to the DUT on
// its own cu_table_* handshake, one word per tick, advancing ONLY on the real
// P1 valid&&ready fire, after the slot's counted setup beat.
//
// Headers are included from cn_abi.cc's CN_CU_EXEC_N1 block; this file is
// pure code, included after the C041 probe and before extern "C".

#if !defined(CN_CU_EXEC_N1)
#error "cu_exec_n1_provider.inc must only be compiled under CN_CU_EXEC_N1"
#endif

namespace {

#if defined(CN_CU_R5_EXEC)
constexpr unsigned kCuExecSlots = 2u;  // A/B
constexpr unsigned kCuExecVersion = 3u;
constexpr unsigned kCuExecContexts = CN_CU_CONTEXT_COUNT;
constexpr unsigned kCuExecTiles = 1u;
constexpr unsigned kCuExecInstances = CN_CU_INSTANCES;
#elif defined(CN_CU_V4_EXEC)
constexpr unsigned kCuExecSlots = 2u;  // A/B
constexpr unsigned kCuExecVersion = CN_V4_ABI_VERSION;
constexpr unsigned kCuExecContexts = CN_CU_CONTEXT_COUNT;
constexpr unsigned kCuExecTiles = 1u;
constexpr unsigned kCuExecInstances = CN_CU_INSTANCES;
#elif defined(CN_CU_MULTI)
constexpr unsigned kCuExecSlots = cu_exec_n1::kProgramSlots;  // A/B
constexpr unsigned kCuExecVersion = cu_exec_multi::kVersion;
constexpr unsigned kCuExecContexts = cu_exec_multi::kContexts;
constexpr unsigned kCuExecTiles = cu_exec_multi::kTiles;
constexpr unsigned kCuExecInstances = cu_exec_multi::kInstances;
#else
constexpr unsigned kCuExecSlots = cu_exec_n1::kProgramSlots;  // A/B
constexpr unsigned kCuExecVersion = 1u;
constexpr unsigned kCuExecContexts = CN_CU_EXEC_N1_CONTEXTS;
constexpr unsigned kCuExecTiles = CN_CU_EXEC_N1_TILES;
constexpr unsigned kCuExecInstances = CN_CU_EXEC_N1_INSTANCES;
#endif

void cu_exec_clear_table_pins(CnModel* top) {
  top->cu_table_valid_i = 0;
  top->cu_table_slot_i = 0;
  top->cu_table_index_i = 0;
  top->cu_table_count_i = 0;
  top->cu_table_word_i64 = 0;
}

bool cu_exec_attached(const CnSim* sim) {
#if defined(CN_CU_R5_EXEC)
  return sim->exec_r5_attached;
#elif defined(CN_CU_V4_EXEC)
  return sim->exec_v4_attached;
#else
  return sim->exec_tables.attached();
#endif
}

uint32_t cu_exec_table_words(const CnSim* sim, unsigned slot) {
#if defined(CN_CU_R5_EXEC)
  return (sim->exec_r5_attached && slot < kCuExecSlots)
             ? (sim->exec_r5_pin[slot].table_bytes / 8u)
             : 0u;
#elif defined(CN_CU_V4_EXEC)
  return (sim->exec_v4_attached && slot < kCuExecSlots)
             ? (sim->exec_v4_pin[slot].table_bytes / 8u)
             : 0u;
#else
  return sim->exec_tables.table_words(slot);
#endif
}

// The Frame-relative LE word stream of one slot's deep-copied table.
uint64_t cu_exec_table_word(const CnSim* sim, unsigned slot, uint32_t index) {
#if defined(CN_CU_R5_EXEC)
  const uint8_t* p = sim->exec_r5_table[slot];
#elif defined(CN_CU_V4_EXEC)
  const uint8_t* p = sim->exec_v4_table[slot];
#else
  const uint8_t* p = sim->exec_tables.shadow(slot);
#endif
  uint64_t v = 0;
  for (unsigned b = 0; b < 8; ++b) v |= uint64_t(p[8u * index + b]) << (8u * b);
  return v;
}

// Real Tile port shape readback: combinational cu_hw_*_o32 after a settled
// eval. Never the config's self-report, never a compile-time define alone.
bool cu_exec_hw_shape_matches(const CnModel* top) {
  return top->cu_hw_tiles_o32 == kCuExecTiles &&
         top->cu_hw_contexts_o32 == kCuExecContexts &&
         top->cu_hw_instances_o32 == kCuExecInstances;
}

// The actual provider caps: sealed digests + the build's sealed shape. The
// caller's expectation is compared against THIS (never believed).
CnCuExecCapsV1 cu_exec_actual_caps() {
  CnCuExecCapsV1 caps{};
  caps.version = kCuExecVersion;
  caps.tile_count = kCuExecTiles;
  caps.context_count = kCuExecContexts;
  caps.physical_instance_count = kCuExecInstances;
#if defined(CN_CU_R5_EXEC)
  const uint8_t* row = kR5Staging[kCuExecInstances - 1u];
  std::memcpy(caps.target_sha256, row, 32u);
  std::memcpy(caps.contract_sha256, row + 32u, 32u);
  std::memcpy(caps.t002_candidate_sha256, row + 64u, 32u);
#elif defined(CN_CU_V4_EXEC)
  const uint8_t* row = kV4Staging[kCuExecInstances - 1u];
  std::memcpy(caps.target_sha256, row, 32u);
  std::memcpy(caps.contract_sha256, row + 32u, 32u);
  std::memcpy(caps.t002_candidate_sha256, row + 64u, 32u);
#elif defined(CN_CU_MULTI)
  std::memcpy(caps.target_sha256, cu_exec_multi::kTarget, 32u);
  std::memcpy(caps.contract_sha256, cu_exec_multi::kContract, 32u);
  std::memcpy(caps.t002_candidate_sha256, cu_exec_multi::kPredecessor, 32u);
#else
  std::memcpy(caps.target_sha256, kCuExecN1TargetCapsSha256, 32u);
  std::memcpy(caps.contract_sha256, kCuExecN1ContractSha256, 32u);
  std::memcpy(caps.t002_candidate_sha256, kCuExecN1T002CandidateSha256, 32u);
#endif
  return caps;
}

// FINAL ticket: cn_task_commit_final_t's 7 identity words in the cu_final_key
// order (ctx_slot is carried by the frame but not by the W1 key).
bool cu_exec_final_matches(const CnSim* sim, const uint8_t* frame, uint32_t len) {
  const uint32_t header = CN_HEADER_WORDS * CN_WORD_BYTES;
  if (frame == nullptr || len != header + sizeof(cn_task_commit_final_t)) return false;
  const uint8_t* body = frame + header;
  auto u64at = [body](uint32_t off) {
    uint64_t v = 0;
    for (unsigned b = 0; b < 8; ++b) v |= uint64_t(body[off + b]) << (8u * b);
    return v;
  };
  const uint64_t c = u64at(offsetof(cn_task_commit_final_t, ctx_slot));
  if (c >= kCuExecContexts || !(sim->top->cu_final_valid_o & (1u << c))) return false;
  const uint64_t key[] = {
      u64at(offsetof(cn_task_commit_final_t, launch_generation)),
      u64at(offsetof(cn_task_commit_final_t, root_launch_generation)),
      u64at(offsetof(cn_task_commit_final_t, dispatch_ordinal)),
      u64at(offsetof(cn_task_commit_final_t, task_id)),
      u64at(offsetof(cn_task_commit_final_t, context_handle)),
      u64at(offsetof(cn_task_commit_final_t, txn_id)),
      u64at(offsetof(cn_task_commit_final_t, ctx_generation)),
  };
  for (unsigned j = 0; j < 7; ++j) {
    if (cn041_bits(sim->top->cu_final_key_o, (c * 7u + j) * 64u, 64u) != key[j]) return false;
  }
  return true;
}

// Dedicated construction: mirrors bp_begin's allocation tail (deep-copied cfg,
// private context/model/ring, channel init, reset dance, opt-in probe) plus
// the exec-mode pins, held stable from construction — before any setup beat.
CnSim* cu_exec_new_session(const CnBeginCfg* cfg) {
  auto* sim = new (std::nothrow) CnSim();
  if (sim == nullptr) return nullptr;
  sim->cfg = *cfg;
  if (cfg->setup_count > 0u) {
    std::memcpy(sim->setups, cfg->setups, cfg->setup_count * sizeof(CnProgramSetup));
  }
  sim->cfg.setups = sim->setups;  // the retained copy, never a caller pointer
  sim->ctx = new (std::nothrow) VerilatedContext();
  sim->top = new (std::nothrow) CnModel(sim->ctx);
  sim->ring = new (std::nothrow) RingRec[kMaxCollectRecords]();
  if (sim->ctx == nullptr || sim->top == nullptr || sim->ring == nullptr) {
    bp_destroy(sim);
    return nullptr;
  }
  sim->ctx->debug(0);
  sim->ctx->randReset(0);
  for (uint32_t c = 0; c < kChannelCount; ++c) {
    sim->g2t[c].slot_id = slot_for_link(c, 0u);
    sim->t2g_ready_cfg[c] = 1u;
  }
  sim->top->clk = 0;
#if defined(CN041_PROBE)
  sim->top->t09_hold_load_cycles_i = 0;
  sim->top->store_completion_delay_cycles_i = 0;
  sim->top->t11_issue_ready_jitter_cycles_i = 0;
  sim->top->t11_issue_ready_jitter_seed_i = 0;
#endif
  sim->top->g2t_valid = 0;
  sim->top->g2t_words_flat = 0;
  for (uint32_t i = 0; i < kChannelCount * kWords32PerChannel; ++i) {
    sim->top->g2t_frame_flat[i] = 0u;
  }
  sim->top->t2g_ready = 0x1Fu;
  apply_setup_pins(sim->top, nullptr);
#if defined(CN_VME_NATIVE)
  sim->top->setup_vme_required_i = 0;
#endif
  // Exec-mode pins: stable from construction, before the first setup beat.
  sim->top->cu_exec_session_i = 1;
  sim->top->cu_bad_param_i = 0;
  sim->top->cu_bad_generation_i = 0;
  sim->top->cu_bad_direction_i = 0;
  sim->top->cu_test_action_i = 0;
  sim->top->cu_test_value_i = 0;
  sim->top->cu_read_hold_i = 0;
  sim->top->cu_write_hold_i = 0;
#if defined(CN_CU_MULTI) || defined(CN_CU_V4_EXEC)
  sim->top->cu_consume_hold_i = 0;
#endif
#if defined(CN_CU_V4_EXEC)
  sim->top->cu_v4_sread_hold_i = 0;
  sim->top->cu_v4_swrite_hold_i = 0;
  sim->top->cu_v4_vread_hold_i = 0;
  sim->top->cu_v4_lu_ready_i = 0;
#endif
  cu_exec_clear_table_pins(sim->top);
  sim->top->rst_n = 1;
  sim->top->eval();
  sim->top->rst_n = 0;
  sim->top->eval();
  sim->top->rst_n = 1;
  sim->top->eval();
  if (!cu_exec_hw_shape_matches(sim->top)) {
    bp_destroy(sim);
    return nullptr;  // the real Tile disagrees with the sealed shape: fail closed
  }
  sim->exec_session = true;
#if defined(CN041_PROBE)
  if (!cn041_probe_open(sim)) {
    bp_destroy(sim);
    return nullptr;
  }
#endif
  return sim;
}

}  // namespace

extern "C" {

// Verification-only, one directed input experiment per fresh exec session.
// No access to DUT state, traces, functional credits or program storage.
int bp_cu_exercise_v1(CnSim* sim, const char* kind, uint32_t action,
                      uint32_t value, uint32_t hold_cycles) {
  if (!sim || !kind || action >= 32) return CN_ERR_ARGS;
  if (!sim->exec_session || !cu_exec_attached(sim) || sim->ticks || sim->drives ||
      sim->drive_frozen) return CN_ERR_STATE;
  auto* top = sim->top;
  if (top->cu_bad_param_i || top->cu_bad_generation_i || top->cu_bad_direction_i ||
      top->cu_read_hold_i || top->cu_write_hold_i) return CN_ERR_STATE;
#if defined(CN_CU_MULTI) || defined(CN_CU_V4_EXEC)
  if (top->cu_consume_hold_i) return CN_ERR_STATE;
#endif
#if defined(CN_CU_V4_EXEC)
  if (top->cu_v4_sread_hold_i || top->cu_v4_swrite_hold_i ||
      top->cu_v4_vread_hold_i || sim->v4_lu_hold_rem) {
    return CN_ERR_STATE;
  }
#endif
#if defined(CN_CU_R5_EXEC) || defined(CN_CU_V4_EXEC)
  if (sim->exec_table_hold_rem || sim->exec_bad_gen_hold) return CN_ERR_STATE;
#endif
  if (std::strcmp(kind, "l2_offset") == 0) top->cu_bad_param_i = 1;
  else if (std::strcmp(kind, "frame_offset") == 0) top->cu_bad_param_i = 2;
  else if (std::strcmp(kind, "length") == 0) top->cu_bad_param_i = 4;
  else if (std::strcmp(kind, "stale_generation") == 0) {
#if defined(CN_CU_R5_EXEC) || defined(CN_CU_V4_EXEC)
    if (hold_cycles) {
      if (value != 1u) return CN_ERR_ARGS;
      sim->exec_bad_gen_hold = hold_cycles;
    }
#endif
    top->cu_bad_generation_i = 1;
  } else if (std::strcmp(kind, "write_readonly") == 0) top->cu_bad_direction_i = 1;
  else if (hold_cycles && std::strcmp(kind, "hold_read") == 0) top->cu_read_hold_i = hold_cycles;
  else if (hold_cycles && std::strcmp(kind, "hold_write") == 0) top->cu_write_hold_i = hold_cycles;
#if defined(CN_CU_MULTI) || defined(CN_CU_V4_EXEC)
  else if (hold_cycles && std::strcmp(kind, "hold_consume") == 0) top->cu_consume_hold_i = hold_cycles;
#endif
#if defined(CN_CU_R5_EXEC) || defined(CN_CU_V4_EXEC)
  else if (std::strcmp(kind, "hold_table") == 0) {
    if (action >= kCuExecSlots || value != 0u || !hold_cycles) return CN_ERR_ARGS;
    sim->exec_table_hold_slot = action;
    sim->exec_table_hold_rem = hold_cycles;
    return CN_OK;
  }
#endif
#if defined(CN_CU_V4_EXEC)
  else if (hold_cycles && action < kCuExecContexts && std::strcmp(kind, "hold_scalar_read") == 0) {
    top->cu_v4_sread_hold_i = hold_cycles;
  } else if (hold_cycles && action < kCuExecContexts && std::strcmp(kind, "hold_scalar_write") == 0) {
    top->cu_v4_swrite_hold_i = hold_cycles;
  } else if (hold_cycles && action < kCuExecContexts && std::strcmp(kind, "hold_vec_read") == 0) {
    top->cu_v4_vread_hold_i = hold_cycles;
  } else if (std::strcmp(kind, "hold_last_use") == 0) {
    if (!hold_cycles || action != 0u || value != 0u) return CN_ERR_ARGS;
    sim->v4_lu_hold_rem = hold_cycles;
    return CN_OK;
  }
#endif
  else return CN_ERR_ARGS;
  top->cu_test_action_i = action;
  top->cu_test_value_i = value;
  return CN_OK;
}

int bp_cu_exec_caps_v1(uint32_t version, struct CnCuExecCapsV1* out,
                       uint32_t out_bytes) {
  // Version+size discipline: on ANY disagreement nothing is written.
  if (version != kCuExecVersion) return CN_ERR_ABI;
  if (out == nullptr) return CN_ERR_ARGS;
  if (out_bytes != sizeof(struct CnCuExecCapsV1)) return CN_ERR_RANGE;
  // Counts come from a REAL transient model's ports, cross-checked against the
  // sealed build constants; digests come from the generated identity table.
  VerilatedContext ctx;
  ctx.debug(0);
  ctx.randReset(0);
  CnModel top(&ctx);
  top.clk = 0;
#if defined(CN_CU_V4_EXEC)
  top.cu_v4_lu_ready_i = 0;
#endif
  top.rst_n = 1;
  top.eval();
  top.rst_n = 0;
  top.eval();
  top.rst_n = 1;
  top.eval();
  if (!cu_exec_hw_shape_matches(&top)) return CN_ERR_ABI;
  CnCuExecCapsV1 caps = cu_exec_actual_caps();
  caps.tile_count = top.cu_hw_tiles_o32;
  caps.context_count = top.cu_hw_contexts_o32;
  caps.physical_instance_count = top.cu_hw_instances_o32;
  *out = caps;
  return CN_OK;
}

#if defined(CN_CU_R5_EXEC)
int bp_cu_exec_bind_v1(uint32_t version, const struct CnCuExecCapsV1* expected,
                       uint32_t expected_bytes, const struct CnBeginCfg* cfg,
                       uint32_t cfg_bytes,
                       const struct CnCuExecCommitV1* commits, uint32_t count,
                       uint32_t commit_stride, struct CnSim** out) {
  (void)version;
  (void)expected;
  (void)expected_bytes;
  (void)cfg;
  (void)cfg_bytes;
  (void)commits;
  (void)count;
  (void)commit_stride;
  (void)out;
  return CN_ERR_ABI;
}

int bp_cu_exec_attach_v1(struct CnSim* sim, uint32_t version,
                         const struct CnCuExecUploadV1* rows, uint32_t count,
                         uint32_t row_stride) {
  (void)sim;
  (void)version;
  (void)rows;
  (void)count;
  (void)row_stride;
  return CN_ERR_ABI;
}

int bp_cu_exec_bind_v3(uint32_t version, const struct CnCuExecCapsV1* expected,
                       uint32_t expected_bytes, const struct CnBeginCfg* cfg,
                       uint32_t cfg_bytes,
                       const struct CnCuTrustedCommit* commits,
                       uint32_t commit_size, const struct CnR5Pin* pins,
                       uint32_t pin_size, uint32_t count, struct CnSim** out) {
  if (out == nullptr) return CN_ERR_ARGS;
  if (version != kCuExecVersion) return CN_ERR_ABI;
  if (expected == nullptr || expected_bytes != sizeof(struct CnCuExecCapsV1)) {
    return CN_ERR_ABI;
  }
  if (cfg == nullptr || cfg_bytes != sizeof(struct CnBeginCfg)) return CN_ERR_ABI;
  if (commits == nullptr || pins == nullptr || count != kCuExecSlots ||
      commit_size != sizeof(struct CnCuTrustedCommit) ||
      pin_size != sizeof(struct CnR5Pin)) {
    return CN_ERR_ARGS;
  }
  const CnCuExecCapsV1 actual = cu_exec_actual_caps();
  if (expected->version != actual.version ||
      expected->tile_count != actual.tile_count ||
      expected->context_count != actual.context_count ||
      expected->physical_instance_count != actual.physical_instance_count ||
      std::memcmp(expected->target_sha256, actual.target_sha256, 32u) != 0 ||
      std::memcmp(expected->contract_sha256, actual.contract_sha256, 32u) != 0 ||
      std::memcmp(expected->t002_candidate_sha256,
                  actual.t002_candidate_sha256, 32u) != 0) {
    return CN_ERR_ABI;
  }
  if (cfg->abi_version != CN_ABI_VERSION || cfg->tile_count != 1u ||
      cfg->stub_flags != 0u || cfg->tile_id != 0u || cfg->ready_seed != 0u ||
      cfg->inject_fatal_at_tick != -1 || cfg->inject_abort_at_tick != -1 ||
      cfg->trace != 0u || cfg->cfg_reserved != 0u || cfg->cfg_reserved2 != 0u ||
      cfg->setups == nullptr || cfg->setup_count != count) {
    return CN_ERR_ARGS;
  }
  const int pin_rc = cu_r5_validate_pins(cfg->setups, commits, pins, count,
                                         version, kCuExecInstances);
  if (pin_rc != CN_OK) return pin_rc;
  CnCuBoundCommit parsed_commits[kCuExecSlots]{};
  const CuRejectInfo commit_res = cu_validate_commits(
      cfg->setups, cfg->setup_count, CN_CU_ABI_VERSION, commit_size, commits,
      count, true, parsed_commits);
  if (commit_res.rc != CN_OK) return commit_res.rc;
  CnSim* sim = cu_exec_new_session(cfg);
  if (sim == nullptr) return CN_ERR_FATAL_DUT;
  std::memcpy(sim->exec_r5_commits, parsed_commits, sizeof(parsed_commits));
  std::memcpy(sim->exec_r5_pin, pins, sizeof(sim->exec_r5_pin));
  sim->exec_r5_bound = true;
  sim->exec_r5_attached = false;
  for (unsigned s = 0; s < kCuExecSlots; ++s) {
    sim->exec_v2_index[s] = s;
    sim->exec_table_cursor[s] = 0u;
  }
  sim->exec_table_stream = kCuExecSlots;
  *out = sim;
  return CN_OK;
}

int bp_cu_exec_attach_v3(struct CnSim* sim, uint32_t version,
                         const struct CnR5Upload* rows, uint32_t size,
                         uint32_t count) {
  if (sim == nullptr || rows == nullptr || size != sizeof(struct CnR5Upload) ||
      count != kCuExecSlots) {
    return CN_ERR_ARGS;
  }
  if (!sim->exec_session || !sim->exec_r5_bound || sim->exec_r5_attached ||
      sim->ticks || sim->drives || sim->drive_frozen) {
    return CN_ERR_STATE;
  }
  if (version != kCuExecVersion) return CN_ERR_ABI;
  uint8_t tmp_tables[kCuExecSlots][CN_R5_TABLE_MAX];
  CnCuEnvelope envelopes[kCuExecSlots];
  const int trc = cu_r5_validate_tables(sim->exec_r5_pin, rows, count, version,
                                        kCuExecInstances, true, tmp_tables,
                                        envelopes);
  if (trc != CN_OK) return trc;
  CnCuCommitted parsed_envelopes[kCuExecSlots]{};
  const CuRejectInfo env_res = cu_validate_envelopes(
      sim->setups, sim->cfg.setup_count, sim->exec_r5_commits, kCuExecSlots,
      CN_CU_ABI_VERSION, sizeof(struct CnCuEnvelope), envelopes, count, true,
      parsed_envelopes);
  if (env_res.rc != CN_OK) return env_res.rc;
  for (unsigned s = 0; s < kCuExecSlots; ++s) {
    std::memcpy(sim->exec_r5_table[s], tmp_tables[s],
                sim->exec_r5_pin[s].table_bytes);
    sim->exec_table_cursor[s] = 0u;
  }
  sim->exec_table_stream = kCuExecSlots;
  sim->exec_r5_attached = true;
  return CN_OK;
}
#elif defined(CN_CU_V4_EXEC)
int bp_cu_exec_bind_v1(uint32_t version, const struct CnCuExecCapsV1* expected,
                       uint32_t expected_bytes, const struct CnBeginCfg* cfg,
                       uint32_t cfg_bytes,
                       const struct CnCuExecCommitV1* commits, uint32_t count,
                       uint32_t commit_stride, struct CnSim** out) {
  (void)version;
  (void)expected;
  (void)expected_bytes;
  (void)cfg;
  (void)cfg_bytes;
  (void)commits;
  (void)count;
  (void)commit_stride;
  (void)out;
  return CN_ERR_ABI;
}

int bp_cu_exec_attach_v1(struct CnSim* sim, uint32_t version,
                         const struct CnCuExecUploadV1* rows, uint32_t count,
                         uint32_t row_stride) {
  (void)sim;
  (void)version;
  (void)rows;
  (void)count;
  (void)row_stride;
  return CN_ERR_ABI;
}

int bp_cu_exec_bind_v3(uint32_t version, const struct CnCuExecCapsV1* expected,
                       uint32_t expected_bytes, const struct CnBeginCfg* cfg,
                       uint32_t cfg_bytes,
                       const struct CnCuTrustedCommit* commits,
                       uint32_t commit_size, const struct CnR5Pin* pins,
                       uint32_t pin_size, uint32_t count, struct CnSim** out) {
  (void)version;
  (void)expected;
  (void)expected_bytes;
  (void)cfg;
  (void)cfg_bytes;
  (void)commits;
  (void)commit_size;
  (void)pins;
  (void)pin_size;
  (void)count;
  (void)out;
  return CN_ERR_ABI;
}

int bp_cu_exec_attach_v3(struct CnSim* sim, uint32_t version,
                         const struct CnR5Upload* rows, uint32_t size,
                         uint32_t count) {
  (void)sim;
  (void)version;
  (void)rows;
  (void)size;
  (void)count;
  return CN_ERR_ABI;
}

int bp_cu_exec_bind_v4(uint32_t version, const struct CnCuExecCapsV1* expected,
                       uint32_t expected_bytes, const struct CnBeginCfg* cfg,
                       uint32_t cfg_bytes,
                       const struct CnCuTrustedCommit* commits,
                       uint32_t commit_size, const struct CnV4Pin* pins,
                       uint32_t pin_size, uint32_t count, struct CnSim** out) {
  if (out == nullptr) return CN_ERR_ARGS;
  if (version != kCuExecVersion) return CN_ERR_ABI;
  if (expected == nullptr || expected_bytes != sizeof(struct CnCuExecCapsV1)) {
    return CN_ERR_ABI;
  }
  if (cfg == nullptr || cfg_bytes != sizeof(struct CnBeginCfg)) return CN_ERR_ABI;
  if (commits == nullptr || pins == nullptr || count != kCuExecSlots ||
      commit_size != sizeof(struct CnCuTrustedCommit) ||
      pin_size != sizeof(struct CnV4Pin)) {
    return CN_ERR_ARGS;
  }
  const CnCuExecCapsV1 actual = cu_exec_actual_caps();
  if (expected->version != actual.version ||
      expected->tile_count != actual.tile_count ||
      expected->context_count != actual.context_count ||
      expected->physical_instance_count != actual.physical_instance_count ||
      std::memcmp(expected->target_sha256, actual.target_sha256, 32u) != 0 ||
      std::memcmp(expected->contract_sha256, actual.contract_sha256, 32u) != 0 ||
      std::memcmp(expected->t002_candidate_sha256,
                  actual.t002_candidate_sha256, 32u) != 0) {
    return CN_ERR_ABI;
  }
  if (cfg->abi_version != CN_ABI_VERSION || cfg->tile_count != 1u ||
      cfg->stub_flags != 0u || cfg->tile_id != 0u || cfg->ready_seed != 0u ||
      cfg->inject_fatal_at_tick != -1 || cfg->inject_abort_at_tick != -1 ||
      cfg->trace != 0u || cfg->cfg_reserved != 0u || cfg->cfg_reserved2 != 0u ||
      cfg->setups == nullptr || cfg->setup_count != count) {
    return CN_ERR_ARGS;
  }
  uint32_t reason = CN_V4_REJ_NONE;
  const int pin_rc = cu_v4_validate_pins(cfg->setups, commits, pins, count,
                                         version, kCuExecInstances, &reason);
  if (pin_rc != CN_OK) return pin_rc;
  CnCuBoundCommit parsed_commits[kCuExecSlots]{};
  const CuRejectInfo commit_res = cu_validate_commits_v(
      cfg->setups, cfg->setup_count, CN_CU_ABI_VERSION, commit_size, commits,
      count, 4u, parsed_commits);
  if (commit_res.rc != CN_OK) return commit_res.rc;
  CnSim* sim = cu_exec_new_session(cfg);
  if (sim == nullptr) return CN_ERR_FATAL_DUT;
  std::memcpy(sim->exec_v4_commits, parsed_commits, sizeof(parsed_commits));
  std::memcpy(sim->exec_v4_pin, pins, sizeof(sim->exec_v4_pin));
  sim->exec_v4_bound = true;
  sim->exec_v4_attached = false;
  sim->v4_last_reject = CN_V4_REJ_NONE;
  for (unsigned s = 0; s < kCuExecSlots; ++s) {
    sim->exec_v2_index[s] = s;
    sim->exec_table_cursor[s] = 0u;
  }
  sim->exec_table_stream = kCuExecSlots;
  *out = sim;
  return CN_OK;
}

int bp_cu_exec_attach_v4(struct CnSim* sim, uint32_t version,
                         const struct CnV4Upload* rows, uint32_t size,
                         uint32_t count) {
  if (sim == nullptr) return CN_ERR_ARGS;
  if (!sim->exec_session || !sim->exec_v4_bound || sim->exec_v4_attached ||
      sim->ticks || sim->drives || sim->drive_frozen) {
    return CN_ERR_STATE;
  }
  if (version != kCuExecVersion) {
    sim->v4_last_reject = CN_V4_REJ_MIXED_V1_V2_V3_V4_POLICY_OR_TABLE;
    return CN_ERR_ABI;
  }
  if (rows == nullptr || size != sizeof(struct CnV4Upload)) {
    sim->v4_last_reject = CN_V4_REJ_WRONG_ABI_VERSION_OR_STRUCT_SIZE;
    return CN_ERR_ARGS;
  }
  if (count != kCuExecSlots) {
    sim->v4_last_reject =
        CN_V4_REJ_PARTIAL_OUT_OF_ORDER_OR_SINGLE_SLOT_CORRUPT_UPLOAD;
    return CN_ERR_ARGS;
  }
  uint8_t tmp_tables[kCuExecSlots][CN_V4_TABLE_MAX];
  CnCuEnvelope envelopes[kCuExecSlots];
  uint32_t reason = CN_V4_REJ_NONE;
  const int trc = cu_v4_validate_tables(sim->exec_v4_pin, rows, count, version,
                                        kCuExecInstances, true, tmp_tables,
                                        envelopes, &reason);
  if (trc != CN_OK) {
    sim->v4_last_reject = reason;
    return trc;
  }
  CnCuCommitted parsed_envelopes[kCuExecSlots]{};
  const CuRejectInfo env_res = cu_validate_envelopes(
      sim->setups, sim->cfg.setup_count, sim->exec_v4_commits, kCuExecSlots,
      CN_CU_ABI_VERSION, sizeof(struct CnCuEnvelope), envelopes, count, true,
      parsed_envelopes);
  if (env_res.rc != CN_OK) {
    sim->v4_last_reject = cn_cu_rej_to_v4_reject(env_res.reason);
    return env_res.rc;
  }
  for (unsigned s = 0; s < kCuExecSlots; ++s) {
    std::memcpy(sim->exec_v4_table[s], tmp_tables[s],
                sim->exec_v4_pin[s].table_bytes);
    sim->exec_table_cursor[s] = 0u;
  }
  sim->exec_table_stream = kCuExecSlots;
  sim->exec_v4_attached = true;
  sim->v4_last_reject = CN_V4_REJ_NONE;
  return CN_OK;
}
#else
int bp_cu_exec_bind_v1(uint32_t version, const struct CnCuExecCapsV1* expected,
                       uint32_t expected_bytes, const struct CnBeginCfg* cfg,
                       uint32_t cfg_bytes,
                       const struct CnCuExecCommitV1* commits, uint32_t count,
                       uint32_t commit_stride, struct CnSim** out) {
  if (out == nullptr) return CN_ERR_ARGS;
  // Nothing is written on any failure — neither *out nor any session state.
  if (version != kCuExecVersion) return CN_ERR_ABI;
  if (expected == nullptr || expected_bytes != sizeof(struct CnCuExecCapsV1)) {
    return CN_ERR_ABI;
  }
  if (cfg == nullptr || cfg_bytes != sizeof(struct CnBeginCfg)) return CN_ERR_ABI;
  if (commits == nullptr || count == 0u || count > kCuExecSlots) {
    return CN_ERR_ARGS;
  }
  // A real production target session: no stub fixtures, no injection, no tile
  // identity, and the counted setup table covers every commit bijectively.
  if (cfg->abi_version != CN_ABI_VERSION || cfg->tile_count != 1u ||
      cfg->stub_flags != 0u || cfg->tile_id != 0u || cfg->ready_seed != 0u ||
      cfg->inject_fatal_at_tick != -1 || cfg->inject_abort_at_tick != -1 ||
      cfg->trace != 0u || cfg->cfg_reserved != 0u || cfg->cfg_reserved2 != 0u ||
      cfg->setups == nullptr || cfg->setup_count != count) {
    return CN_ERR_ARGS;
  }
  // Strict per-setup validation with the FULL 64-bit program_epoch preserved
  // (the N1 install path carries it end to end; the legacy 32-bit CS1 pin
  // limit must NOT silently drop a signed epoch). Ids, slot origin/geometry,
  // text bounds and entry stay strict.
  for (uint32_t i = 0; i < count; ++i) {
    const CnProgramSetup& su = cfg->setups[i];
    if (su.program_id == 0u) return CN_ERR_RANGE;
    if (su.text_base % CN_SETUP_SLOT_BYTES != 0u) return CN_ERR_RANGE;
    if (su.slot_address != su.text_base) return CN_ERR_RANGE;
    if (su.text_bytes == 0u || su.text_bytes > CN_SETUP_SLOT_BYTES ||
        (su.text_bytes & 3u) != 0u) {
      return CN_ERR_RANGE;
    }
    if (su.entry_pc < su.text_base || su.entry_pc - su.text_base >= su.text_bytes) {
      return CN_ERR_RANGE;
    }
  }
  // The signed store owns the atomic bijective binding: geometry (fixed A/B
  // program ids and origins), target/contract/predecessor digests, trusted
  // table lengths and the full counted identity.
#if defined(CN_CU_MULTI)
  cu_exec_multi::Commitments tables;
  int rc = CuExecTables::bind(*cfg, commits, count, commit_stride, *expected, tables);
#else
  CnCuExecCapsV1 actual = cu_exec_actual_caps();
  std::array<cu_exec_n1::SlotGeometry, kCuExecSlots> geometry{{
      {CN_CU_EXEC_N1_PROG_ID_A, 0, CN_CU_EXEC_N1_SLOT_BYTES},
      {CN_CU_EXEC_N1_PROG_ID_B, CN_CU_EXEC_N1_SLOT_BYTES, CN_CU_EXEC_N1_SLOT_BYTES},
  }};
  cu_exec_n1::ShadowTables tables;
  int rc = tables.bind(*cfg, commits, count, commit_stride, geometry, actual,
                       *expected, CN_CU_EXEC_N1_FRAME_LIMIT);
#endif
  if (rc != CN_OK) return rc;
  CnSim* sim = cu_exec_new_session(cfg);
  if (sim == nullptr) return CN_ERR_FATAL_DUT;
#if defined(CN_CU_MULTI)
  sim->exec_tables.install(tables);
#else
  sim->exec_tables = tables;  // publish the validated commitments
#endif
  for (unsigned s = 0; s < kCuExecSlots; ++s) {
    sim->exec_v2_index[s] = CN_MAX_SETUPS;
    const CnCuExecCommitV1* c = sim->exec_tables.commit(s);
    if (c == nullptr) continue;
    for (uint32_t j = 0; j < sim->cfg.setup_count; ++j) {
      if (cu_exec_n1::same(c->setup, sim->setups[j])) {
        sim->exec_v2_index[s] = j;  // unique: the store proved bijectivity
        break;
      }
    }
  }
  sim->exec_table_stream = kCuExecSlots;
  *out = sim;
  return CN_OK;
}

int bp_cu_exec_attach_v1(struct CnSim* sim, uint32_t version,
                         const struct CnCuExecUploadV1* rows, uint32_t count,
                         uint32_t row_stride) {
  if (sim == nullptr) return CN_ERR_ARGS;
  if (!sim->exec_session) {
    return CN_ERR_STATE;  // legacy/transport-only handles never transition
  }
  if (version != kCuExecVersion) return CN_ERR_ABI;
  int rc = sim->exec_tables.attach(rows, count, row_stride);
  if (rc == CN_OK) {
    // The shadow tables are installed, not launched: the word stream starts
    // from zero and only ever advances on the DUT's own handshake.
    sim->exec_table_stream = kCuExecSlots;
    for (unsigned s = 0; s < kCuExecSlots; ++s) sim->exec_table_cursor[s] = 0u;
  }
  return rc;
}
#endif

int bp_cu_exec_drive_v1(struct CnSim* sim, uint32_t version,
                        const struct CnIoVec* io, uint32_t io_bytes) {
  if (sim == nullptr || io == nullptr) return CN_ERR_ARGS;
  if (!sim->exec_session) return CN_ERR_STATE;  // refuses old/staging handles
  if (version != 1u || io_bytes != sizeof(struct CnIoVec)) return CN_ERR_ABI;
  if (sim->fatal_code != 0) return CN_ERR_FATAL_DUT;
  if (!cu_exec_attached(sim)) {
    return CN_ERR_STATE;  // attach once, before the first drive/tick
  }
  if (io->slot_count > 0 && io->slots == nullptr) return CN_ERR_ARGS;
  // Zero-side-effect pre-scan of every CTRL header beat in the batch. A wrong
  // BIND identity or a FINAL ticket the real W1 never bound is refused before
  // anything is staged; PLAN/HOLD stay compensable (group-side precheck and
  // TICKET_ROLLBACK own that path).
  for (uint32_t i = 0; i < io->slot_count; ++i) {
    const struct CnSlot* s = &io->slots[i];
    const int gidx = find_slot(s->slot_id);
    if (gidx < 0) return CN_ERR_ARGS;
    const CnSlotSpec& gspec = cn_slot_table[gidx];
    if (s->len > 0u && s->bytes == nullptr) return CN_ERR_ARGS;
    if (gspec.channel_index != 0u || gspec.dir_index != 0u || s->len < 8u) {
      continue;  // only CTRL G2T header beats carry a message type
    }
    const uint32_t msg_type = cu_ld32(s->bytes);
    if (msg_type == CN_MSG_TASK_BIND) {
      if (cn_exec_match_bind(s->bytes, s->len, sim->setups,
                             sim->cfg.setup_count) != CN_OK) {
        return CN_ERR_ARGS;  // wrong BIND never reaches RTL
      }
    } else if (msg_type == CN_MSG_TASK_COMMIT_FINAL) {
      if (!cu_exec_final_matches(sim, s->bytes, s->len)) {
        return CN_ERR_ARGS;  // only a ticket the real W1 actually bound
      }
    }
  }
  return stage_drive_batch(sim, io);
}

#if defined(CN_CU_V4_EXEC)
int bp_cu_v4_last_use_pop_v1(struct CnSim* sim, uint32_t version,
                             struct CnV4LastUseReceiptV1* out,
                             uint32_t out_bytes, uint32_t* out_valid) {
  if (sim == nullptr || out == nullptr || out_valid == nullptr) {
    return CN_ERR_ARGS;
  }
  if (version != CN_V4_ABI_VERSION) return CN_ERR_ABI;
  if (out_bytes != sizeof(struct CnV4LastUseReceiptV1)) return CN_ERR_RANGE;
  if (!sim->exec_session) return CN_ERR_STATE;
  if (sim->v4_lu_count == 0u) {
    *out_valid = 0u;
    return CN_OK;
  }
  *out = sim->v4_lu_ring[sim->v4_lu_head];
  sim->v4_lu_head = (sim->v4_lu_head + 1u) & 7u;
  sim->v4_lu_count -= 1u;
  *out_valid = 1u;
  return CN_OK;
}

int bp_cu_v4_echo_counters_v1(struct CnSim* sim, uint32_t version,
                              struct CnV4EchoCountersV1* out,
                              uint32_t out_bytes) {
  if (sim == nullptr || out == nullptr) return CN_ERR_ARGS;
  if (version != CN_V4_ABI_VERSION) return CN_ERR_ABI;
  if (out_bytes != sizeof(struct CnV4EchoCountersV1)) return CN_ERR_RANGE;
  if (!sim->exec_session || sim->top == nullptr) return CN_ERR_STATE;
  std::memset(out, 0, sizeof(*out));
  out->stale_cancels = static_cast<uint64_t>(sim->top->cu_v4_stale_cancels_o);
  out->stale_retires = static_cast<uint64_t>(sim->top->cu_v4_stale_retires_o);
  out->stale_mem_rsps = static_cast<uint64_t>(sim->top->cu_v4_stale_mem_rsps_o);
  out->reset_req_rejects = static_cast<uint64_t>(sim->top->cu_v4_reset_req_rejects_o);
  out->wire_ev_refused = static_cast<uint64_t>(sim->top->cu_v4_wire_ev_refused_o);
  out->cancel_faults = static_cast<uint64_t>(sim->top->cu_v4_cancel_faults_o);
  out->inv_epoch_mask = static_cast<uint64_t>(sim->top->cu_v4_inv_epoch_mask_o);
  out->reserved0 = 0u;
  return CN_OK;
}

int bp_cu_v4_frame_place_v1(struct CnSim* sim, uint32_t version,
                            uint32_t ctx_slot, struct CnV4FramePlaceV1* out,
                            uint32_t out_bytes) {
  if (sim == nullptr || out == nullptr) return CN_ERR_ARGS;
  if (version != CN_V4_ABI_VERSION) return CN_ERR_ABI;
  if (out_bytes != sizeof(struct CnV4FramePlaceV1)) return CN_ERR_RANGE;
  if (ctx_slot >= CN_CU_CONTEXT_COUNT) return CN_ERR_RANGE;
  if (!sim->exec_session || sim->top == nullptr) return CN_ERR_STATE;
  std::memset(out, 0, sizeof(*out));
  const auto* root = sim->top->rootp;
  out->valid = static_cast<uint32_t>((root->coral_tile_scalar_top__DOT__cncu_v4_place_valid >> ctx_slot) & 1u);
  out->ctx_slot = ctx_slot;
  out->ctx_generation = static_cast<uint64_t>(
      root->coral_tile_scalar_top__DOT__cncu_v4_place_ctx_gen[ctx_slot]);
  out->arena_generation = static_cast<uint64_t>(
      root->coral_tile_scalar_top__DOT__cncu_v4_place_arena_gen[ctx_slot]);
  for (uint32_t b = 0; b < 4u; ++b) {
    out->bank_base[b] = static_cast<uint32_t>(
        root->coral_tile_scalar_top__DOT__cncu_v4_place_bank_base[ctx_slot][b]);
    out->bank_bytes[b] = static_cast<uint32_t>(
        root->coral_tile_scalar_top__DOT__cncu_v4_place_bank_bytes[ctx_slot][b]);
  }
  out->reserved0 = 0u;
  return CN_OK;
}
#endif

}  // extern "C"
