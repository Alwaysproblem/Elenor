// One store per exec handle. Use the exact same counted setup and host record
// layouts as T004; never delegate a v2 table to the v1 policy reader.
#pragma once
#include "cu_exec_multi_table.h"
#include "cu_exec_n1_store.h"

namespace cu_exec_multi {
using cu_exec_n1::kProgramSlots;
using cu_exec_n1::same;
static_assert(kSlotBytes == CN_SETUP_SLOT_BYTES && kProgramSlots == 2);

inline bool compatible(const CnCuExecCapsV1& caps) {
  return caps.version == kVersion && caps.tile_count == kTiles &&
         caps.context_count == kContexts &&
         caps.physical_instance_count == kInstances &&
         !std::memcmp(caps.target_sha256, kTarget, sizeof(kTarget)) &&
         !std::memcmp(caps.contract_sha256, kContract, sizeof(kContract)) &&
         !std::memcmp(caps.t002_candidate_sha256, kPredecessor,
                      sizeof(kPredecessor));
}

struct Commitments {
  std::array<CnCuExecCommitV1, kProgramSlots> rows{};
  unsigned used = 0, count = 0;
};

class ShadowTables {
 public:
  static int bind(const CnBeginCfg& cfg, const CnCuExecCommitV1* commits,
                  uint32_t count, uint32_t stride,
                  const CnCuExecCapsV1& expected, Commitments& out) {
    if (out.used) return CN_ERR_STATE;
    if (!compatible(expected) || cfg.abi_version != CN_ABI_VERSION ||
        stride != sizeof(*commits))
      return CN_ERR_ABI;
    if (cfg.tile_count != kTiles || cfg.tile_id || !cfg.setups || !commits ||
        !count || count > kProgramSlots || count != cfg.setup_count)
      return CN_ERR_ARGS;
    unsigned used = 0;
    unsigned slots[kProgramSlots];
    for (unsigned i = 0; i < count; ++i) {
      const auto& row = commits[i];
      const auto& setup = row.setup;
      if (row.reserved_zero ||
          std::memcmp(row.target_sha256, kTarget, sizeof(kTarget)) ||
          (row.table_bytes & 7) || row.table_bytes > kMaxTableBytes ||
          row.table_bytes <
              8 * (kHeader + kBindings + 3 * kActions + 3 * kOperations))
        return CN_ERR_ABI;
      // T003 A/B are linked with program IDs 1,2 at consecutive slot origins.
      if (!setup.program_id || setup.program_id > kProgramSlots)
        return CN_ERR_RANGE;
      const unsigned slot = setup.program_id - 1;
      if ((used & (1u << slot)) || setup.slot_address != slot * kSlotBytes ||
          setup.text_base != setup.slot_address ||
          setup.entry_pc != setup.text_base || setup.text_bytes < 8 ||
          setup.text_bytes > kSlotBytes || (setup.text_bytes & 3))
        return CN_ERR_RANGE;
      unsigned matches = 0;
      for (unsigned j = 0; j < count; ++j)
        matches += same(setup, cfg.setups[j]);
      if (matches != 1) return CN_ERR_ABI;
      slots[i] = slot;
      used |= 1u << slot;
    }
    // Do not write even private commitment bytes on a failed bind.
    for (unsigned i = 0; i < count; ++i) out.rows[slots[i]] = commits[i];
    out.used = used;
    out.count = count;
    return CN_OK;
  }

  // Called only by the private constructor path, before the handle escapes.
  void install(const Commitments& commits) { commits_ = commits; }

  int attach(const CnCuExecUploadV1* rows, uint32_t count, uint32_t stride) {
    if (!commits_.used || attached_) return CN_ERR_STATE;
    if (stride != sizeof(*rows)) return CN_ERR_ABI;
    if (!rows || count != commits_.count) return CN_ERR_ARGS;
    unsigned seen = 0;
    for (unsigned i = 0; i < count; ++i) {
      const auto& row = rows[i];
      if (!row.setup.program_id || row.setup.program_id > kProgramSlots)
        return CN_ERR_ABI;
      const unsigned slot = row.setup.program_id - 1;
      const auto* bound = commit(slot);
      if (!bound || (seen & (1u << slot)) || row.reserved_zero || !row.table ||
          !same(row.setup, bound->setup) ||
          row.table_bytes != bound->table_bytes)
        return CN_ERR_ABI;
      auto* copy = tables_[slot].data();
      std::memcpy(copy, row.table, row.table_bytes);
      uint8_t digest[32];
      cn_sha256(copy, row.table_bytes, digest);
      if (std::memcmp(digest, bound->table_sha256, sizeof(digest)))
        return CN_ERR_ABI;
      if (!valid_table(copy, row.table_bytes, bound->setup.text_bytes))
        return CN_ERR_RANGE;
      seen |= 1u << slot;
    }
    attached_ = true;
    return CN_OK;
  }

  bool attached() const { return attached_; }
  const CnCuExecCommitV1* commit(unsigned slot) const {
    return slot < kProgramSlots && (commits_.used & (1u << slot))
               ? &commits_.rows[slot]
               : nullptr;
  }
  const uint8_t* shadow(unsigned slot) const {
    return attached_ && commit(slot) ? tables_[slot].data() : nullptr;
  }
  uint32_t table_words(unsigned slot) const {
    const auto* row = commit(slot);
    return row ? row->table_bytes / 8 : 0;
  }

 private:
  Commitments commits_;
  bool attached_ = false;
  std::array<std::array<uint8_t, kMaxTableBytes>, kProgramSlots> tables_;
};
}  // namespace cu_exec_multi
