// Standalone host C++17 driver for independent cn_cu_exec/v4 binary table and
// dual-slot atomic shadow staging verification.
#include <cstdint>
#include <fstream>
#include <iostream>
#include <sstream>
#include <string>
#include <vector>

#include "cu_exec_v4_table.h"

namespace {

bool read_file_bytes(const std::string& path, std::vector<uint8_t>& out) {
  std::ifstream in(path, std::ios::binary);
  if (!in) return false;
  out.assign(std::istreambuf_iterator<char>(in),
             std::istreambuf_iterator<char>());
  return true;
}

}  // namespace

int main(int argc, char** argv) {
  // Usage:
  //   cu_exec_v4_vectors single <instances> <text_bytes> <table.bin>
  //   cu_exec_v4_vectors dual <instances> <epoch_a> <text_a> <table_a.bin>
  //                           <epoch_b> <text_b> <table_b.bin>
  if (argc < 2) {
    std::cerr << "usage: single|dual ...\n";
    return 2;
  }
  const std::string mode = argv[1];
  if (mode == "single" && argc == 5) {
    const unsigned instances = static_cast<unsigned>(std::stoul(argv[2]));
    const uint64_t text_bytes = std::stoull(argv[3]);
    std::vector<uint8_t> data;
    if (!read_file_bytes(argv[4], data)) return 2;
    cu_exec_v4::DecodedHeader h;
    if (!cu_exec_v4::valid_table(data.data(), data.size(), instances,
                                 text_bytes, &h)) {
      std::cout << "{\"valid\":false}\n";
      return 1;
    }
    std::cout << "{\"valid\":true,\"words\":" << h.total_words
              << ",\"bytes\":" << data.size()
              << ",\"task_pairs\":" << h.task_pairs
              << ",\"chains\":" << h.chain_count
              << ",\"source_locks\":" << h.source_lock_count
              << ",\"last_use_enable\":" << h.last_use_enable
              << ",\"last_use_phase\":" << h.last_use_phase
              << ",\"last_use_wait_mask\":" << h.last_use_wait_mask << "}\n";
    return 0;
  }
  if (mode == "dual" && argc == 9) {
    const unsigned instances = static_cast<unsigned>(std::stoul(argv[2]));
    cu_exec_v4::ShadowTablesV4::SlotUpload a, b;
    a.slot_index = 0;
    a.instances = instances;
    a.program_epoch = std::stoull(argv[3]);
    a.text_bytes = std::stoull(argv[4]);
    b.slot_index = 1;
    b.instances = instances;
    b.program_epoch = std::stoull(argv[6]);
    b.text_bytes = std::stoull(argv[7]);
    if (!read_file_bytes(argv[5], a.table) ||
        !read_file_bytes(argv[8], b.table)) {
      return 2;
    }
    cu_exec_v4::ShadowTablesV4 store;
    const bool ok = store.attach_atomic(a, b);
    if (!ok) {
      // Must leave shadow untouched on any rejection (including bad slot B).
      if (store.attached() || !store.shadow(0).empty() ||
          !store.shadow(1).empty()) {
        std::cerr << "ATOMICITY_VIOLATION\n";
        return 3;
      }
      std::cout << "{\"attached\":false,\"live_untouched\":true}\n";
      return 1;
    }
    // Also verify a subsequent bad slot B upload leaves the prior live pair intact.
    auto bad_b = b;
    bad_b.program_epoch ^= (uint64_t(1) << 48);
    if (store.attach_atomic(a, bad_b) || store.live_epoch() != a.program_epoch ||
        store.shadow(0) != a.table || store.shadow(1) != b.table) {
      std::cerr << "ROLLBACK_VIOLATION\n";
      return 3;
    }
    std::cout << "{\"attached\":true,\"rollback_verified\":true,\"epoch\":"
              << store.live_epoch() << "}\n";
    return 0;
  }
  std::cerr << "invalid arguments\n";
  return 2;
}
