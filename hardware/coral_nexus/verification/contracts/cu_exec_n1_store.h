// Native pre-seal reference for the new ABI: compare untrusted uploads to a
// separate Loader commitment. This stores only shadow bytes. Slot residency,
// DUT acknowledgments and launch are NOT modeled here.
#ifndef CN_CU_EXEC_N1_STORE_H_
#define CN_CU_EXEC_N1_STORE_H_
#include <array>
#include <cstring>

#include "cn_sha256.h"
#include "cu_exec_n1_candidate.h"
#include "cu_exec_n1_table.h"
namespace cu_exec_n1 {
constexpr unsigned kProgramSlots = 2;  // T003 linked A/B slots
constexpr size_t kMaxTableBytes = 8 * (kHeader + kSlots * (kBinding + kAction));
struct SlotGeometry {
  uint64_t program_id, text_base, capacity;
};
inline bool same(const CnProgramSetup& a, const CnProgramSetup& b) {
  return a.program_id == b.program_id && a.version == b.version &&
         a.program_epoch == b.program_epoch &&
         a.slot_address == b.slot_address && a.text_base == b.text_base &&
         a.text_bytes == b.text_bytes && a.entry_pc == b.entry_pc &&
         !std::memcmp(a.package_hash, b.package_hash, 32) &&
         !std::memcmp(a.text_sha256, b.text_sha256, 32);
}
// Caller must provide the actual record from its qualified build, not a copy of
// the expectation.
inline bool compatible(const CnCuExecCapsV1& actual,
                       const CnCuExecCapsV1& expected) {
  return actual.version == 1 && actual.tile_count == 1 &&
         actual.context_count == 2 && actual.physical_instance_count == 1 &&
         expected.version == actual.version &&
         expected.tile_count == actual.tile_count &&
         expected.context_count == actual.context_count &&
         expected.physical_instance_count == actual.physical_instance_count &&
         !std::memcmp(actual.target_sha256, expected.target_sha256, 32) &&
         !std::memcmp(actual.contract_sha256, expected.contract_sha256, 32) &&
         !std::memcmp(actual.t002_candidate_sha256,
                      expected.t002_candidate_sha256, 32);
}
class ShadowTables {
 public:
  // geometry, target and Frame limit belong to the qualified provider build,
  // never to the upload.
  int bind(const CnBeginCfg& cfg, const CnCuExecCommitV1* commits,
           uint32_t count, uint32_t stride,
           const std::array<SlotGeometry, kProgramSlots>& geometry,
           const CnCuExecCapsV1& actual, const CnCuExecCapsV1& expected,
           uint64_t frame_limit) {
    if (count_ || attached_) return CN_ERR_STATE;
    if (!compatible(actual, expected) || cfg.abi_version != CN_ABI_VERSION ||
        stride != sizeof(*commits))
      return CN_ERR_ABI;
    if (cfg.tile_count != 1 || cfg.tile_id || !commits || !cfg.setups ||
        !count || count > kProgramSlots || count != cfg.setup_count ||
        !frame_limit)
      return CN_ERR_ARGS;
    std::array<CnCuExecCommitV1, kProgramSlots> tmp{};
    unsigned used = 0;
    for (unsigned i = 0; i < count; ++i) {
      const auto& c = commits[i];
      const auto& su = c.setup;
      if (c.reserved_zero || c.table_bytes < 8 * kHeader ||
          c.table_bytes > kMaxTableBytes || c.table_bytes % 8 ||
          std::memcmp(c.target_sha256, actual.target_sha256, 32))
        return CN_ERR_ABI;
      unsigned j = 0;
      while (j < kProgramSlots && geometry[j].program_id != su.program_id) ++j;
      if (j == kProgramSlots || (used & (1u << j)) ||
          su.text_base != geometry[j].text_base ||
          su.slot_address != su.text_base || !su.text_bytes ||
          su.text_bytes > geometry[j].capacity || (su.text_bytes & 3) ||
          su.entry_pc != su.text_base)
        return CN_ERR_RANGE;
      unsigned matches = 0;
      for (unsigned k = 0; k < count; ++k) matches += same(su, cfg.setups[k]);
      if (matches != 1) return CN_ERR_ABI;
      tmp[j] = c;
      used |= 1u << j;
    }
    commits_ = tmp;
    used_ = used;
    limit_ = frame_limit;
    count_ = count;
    return CN_OK;
  }
  int attach(const CnCuExecUploadV1* rows, uint32_t count, uint32_t stride) {
    if (!count_ || attached_) return CN_ERR_STATE;
    if (stride != sizeof(*rows)) return CN_ERR_ABI;
    if (!rows || count != count_) return CN_ERR_ARGS;
    unsigned seen = 0;
    for (unsigned i = 0; i < count; ++i) {
      const auto& row = rows[i];
      unsigned j = 0;
      while (j < kProgramSlots &&
             (!(used_ & (1u << j)) || !same(row.setup, commits_[j].setup)))
        ++j;
      if (j == kProgramSlots || (seen & (1u << j)) || row.reserved_zero ||
          !row.table || row.table_bytes != commits_[j].table_bytes)
        return CN_ERR_ABI;
      // An unsuccessful call cannot publish any slot; retries must overwrite
      // ALL selected rows.
      auto* copy = tables_[j].data();
      std::memcpy(copy, row.table, row.table_bytes);
      uint8_t digest[32];
      cn_sha256(copy, row.table_bytes, digest);
      if (std::memcmp(digest, commits_[j].table_sha256, 32)) return CN_ERR_ABI;
      if (!valid_table(copy, row.table_bytes, limit_)) return CN_ERR_RANGE;
      seen |= 1u << j;
    }
    attached_ = true;
    return CN_OK;
  }
  // A successful call exposes a read-only copy for the RTL table programmer,
  // NOT a READY/entry signal.
  const uint8_t* shadow(unsigned slot) const {
    return attached_ && slot < kProgramSlots && (used_ & (1u << slot))
               ? tables_[slot].data()
               : nullptr;
  }
  // Read-only production accessors (no behavior change): the provider queries
  // the bound state without ever publishing or mutating anything.
  bool attached() const { return attached_; }
  const CnCuExecCommitV1* commit(unsigned slot) const {
    return slot < kProgramSlots && (used_ & (1u << slot)) ? &commits_[slot] : nullptr;
  }
  uint32_t table_words(unsigned slot) const {
    return slot < kProgramSlots && (used_ & (1u << slot))
               ? commits_[slot].table_bytes / 8u
               : 0u;
  }

 private:
  unsigned count_ = 0, used_ = 0;
  uint64_t limit_ = 0;
  bool attached_ = false;
  std::array<CnCuExecCommitV1, kProgramSlots> commits_{};
  std::array<std::array<uint8_t, kMaxTableBytes>, kProgramSlots> tables_{};
};
}  // namespace cu_exec_n1
#endif
