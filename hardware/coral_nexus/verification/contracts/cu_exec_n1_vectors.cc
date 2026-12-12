// Offline candidate consumer; real projected bytes supplied by the test, no
// simulated DUT.
#include <algorithm>
#include <vector>

#include "cu_exec_n1_store.h"
using namespace cu_exec_n1;
extern "C" int check_table(const uint8_t* p, size_t n, const uint8_t* expected,
                           uint64_t limit) {
  uint8_t digest[32];
  cn_sha256(p, n, digest);
  return !std::memcmp(digest, expected, 32) && valid_table(p, n, limit);
}
extern "C" int check_store(const uint8_t* data, size_t len,
                           const uint8_t* independent,
                           const CnProgramSetup* setups, const uint8_t* target,
                           uint64_t frame_limit) {
  std::vector<uint8_t> buf(data, data + len);
  std::array<SlotGeometry, 2> geometry{
      {{1, 0, 4096}, {2, 4096, 4096}}};  // independently fixed A/B vectors
  CnBeginCfg cfg{};
  cfg.tile_count = 1;
  cfg.abi_version = CN_ABI_VERSION;
  cfg.setups = setups;
  cfg.setup_count = 2;
  CnCuExecCapsV1 caps{};
  caps.version = 1;
  caps.tile_count = 1;
  caps.physical_instance_count = 1;
  caps.context_count = 2;
  std::memcpy(caps.target_sha256, target, 32);
  CnCuExecCommitV1 c[2]{};
  CnCuExecUploadV1 u[2]{};
  for (unsigned j = 0; j < 2; ++j) {
    c[j].setup = setups[j];
    u[j].setup = setups[j];
    c[j].table_bytes = u[j].table_bytes = len;
    u[j].table = buf.data();
    std::memcpy(c[j].target_sha256, target, 32);
    std::memcpy(c[j].table_sha256, independent, 32);
  }
  ShadowTables s;
  auto bind = [&](const CnCuExecCapsV1& exp) {
    return s.bind(cfg, c, 2, sizeof(*c), geometry, caps, exp, frame_limit);
  };
  auto attach = [&] { return s.attach(u, 2, sizeof(*u)); };
  if (attach() != CN_ERR_STATE) return 1;
  auto mismatch = caps;
  mismatch.contract_sha256[3] ^= 1;
  if (bind(mismatch) != CN_ERR_ABI) return 2;
  mismatch = caps;
  mismatch.target_sha256[7] ^= 1;
  if (bind(mismatch) != CN_ERR_ABI) return 3;
  mismatch = caps;
  mismatch.t002_candidate_sha256[5] ^= 1;
  if (bind(mismatch) != CN_ERR_ABI) return 4;
  c[1].setup.program_epoch ^= 1;
  if (bind(caps) != CN_ERR_ABI) return 5;
  c[1].setup = setups[1];
  c[1].setup.slot_address = setups[0].slot_address;
  if (bind(caps) != CN_ERR_RANGE) return 6;
  c[1].setup = setups[1];
  c[1].setup = c[0].setup;
  if (bind(caps) != CN_ERR_RANGE) return 7;
  c[1].setup = setups[1];
  if (bind(caps) != CN_OK || bind(caps) != CN_ERR_STATE) return 8;
  if (s.shadow(0) || s.shadow(1)) return 9;
  u[1].setup.text_sha256[7] ^= 1;
  if (attach() != CN_ERR_ABI || s.shadow(0)) return 10;
  u[1].setup = setups[1];
  --u[1].table_bytes;
  if (attach() != CN_ERR_ABI || s.shadow(0)) return 11;
  ++u[1].table_bytes;
  buf.back() ^= 1;
  if (attach() != CN_ERR_ABI || s.shadow(1)) return 12;
  buf.back() ^= 1;
  std::swap(u[0], u[1]);
  if (attach() != CN_OK || attach() != CN_ERR_STATE) return 13;
  std::fill(buf.begin(), buf.end(), 0);  // must retain no caller pointers
  for (unsigned j = 0; j < 2; ++j)
    if (!s.shadow(j) || std::memcmp(s.shadow(j), data, len)) return 14;
  return 0;
}
