// CPU-only transaction driver for the production multi table reader. The
// supplied expected caps, commitments and upload bytes are independent inputs.
#include <algorithm>

#include "cu_exec_multi_store.h"

extern "C" int receive(const CnCuExecCapsV1* caps, const CnBeginCfg* cfg,
                       const CnCuExecCommitV1* commits,
                       const CnCuExecUploadV1* uploads) {
  using namespace cu_exec_multi;
  Commitments batch;
  auto bind = [&] {
    return ShadowTables::bind(*cfg, commits, 2, sizeof(*commits), *caps, batch);
  };
  int rc = bind();
  if (rc != CN_OK) return batch.used ? -1 : rc;
  if (bind() != CN_ERR_STATE) return -2;
  ShadowTables store;
  store.install(batch);
  CnCuExecUploadV1 rows[] = {uploads[0], uploads[1]};
  auto attach = [&] { return store.attach(rows, 2, sizeof(*rows)); };
  auto empty = [&] {
    return !store.attached() && !store.shadow(0) && !store.shadow(1);
  };
  if (!empty()) return -3;
  // A late error cannot publish the first row. Exercise every retry against
  // the same store, including a full-width epoch difference in slot B.
  rows[1].setup.program_epoch ^= uint64_t(1) << 48;
  if (attach() != CN_ERR_ABI || !empty()) return -4;
  rows[1] = uploads[0];
  if (attach() != CN_ERR_ABI || !empty()) return -5;
  rows[1] = uploads[1];
  std::swap(rows[0], rows[1]);
  rc = attach();
  if (rc != CN_OK) return empty() ? rc : -6;
  if (attach() != CN_ERR_STATE) return -7;
  for (unsigned i = 0; i < 2; ++i) {
    const auto* copy = store.shadow(i);
    if (!copy || copy == uploads[i].table ||
        store.table_words(i) * 8 != uploads[i].table_bytes ||
        std::memcmp(copy, uploads[i].table, uploads[i].table_bytes))
      return -8;
  }
  return CN_OK;
}
