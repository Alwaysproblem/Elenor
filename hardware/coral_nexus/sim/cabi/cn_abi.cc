/* cn_abi.cc — CN C ABI v2 multi-slot full-wire transport.
 * C025 links the protocol stub; C040a links the real control-owner unit top;
 * the C040e transport peer (CN_ABI_TRANSPORT_PEER) and the full oneTile top
 * (CN_TILE_SCALAR_TOP) additionally expose the native setup/handle/retirement
 * pins of the uniform full-top port contract.
 *
 * Phase discipline (W1 plan §9.1-§9.2):
 *   - bp_layout: pure read-only query of `cn_slot_table` (derived from
 * `cn_layout.json`); never mutates functional state and may be called
 * repeatedly.
 *   - bp_drive (P0): freezes per-slot inputs into preallocated channel buffers
 * without calling `eval()`. Mutating a G2T slot whose previous beat is still
 * stalled (`valid && !ready`) records `CN_EP_PAYLOAD_READY_MISMATCH` and
 * returns `CN_ERR_STATE`.
 *   - bp_tick (P1..P3):
 *       P1: apply frozen pins — G2T/T2G handshakes AND, on native-pin targets,
 * the current trusted-setup offer — `clk=0`, `eval()`, sample `g2t_ready`,
 * `t2g_valid`/`t2g_frame`, `setup_ready_o`, the program-handle sideband and
 * every retirement lane at the SOLE pre-edge handshake decision point. P2:
 * `clk=1`, `eval()` (the ONLY rising edge in the tick). P3: `clk=0`, `eval()`;
 * commit ONLY the P1-accepted set into the bounded collect ring. Outputs
 * asserted by the DUT at P2 are staged candidates for the NEXT tick only.
 *       The setup offer cursor advances ONLY on the actual P1
 * `setup_valid_i && setup_ready_o` handshake, and PROGRAM-channel input is
 * withheld from the DUT pins until the whole counted setup table has been
 * handshaken (never a hidden clock advance, never wire-derived setup data).
 *       If the P1-accepted record set would exceed the fixed ring capacity the
 * tick is REFUSED before any edge (`CN_ERR_RANGE`, drive stays frozen): the
 * caller collects and retries, so an overflow can never drop a record.
 *   - CN_VME_NATIVE extension (cn_vme.h): `bp_vme_attach` binds an
 * identity-matched policy-word stream and text-relative asm-range table to an
 * already-counted v2 setup. `bp_tick` presents at most one word/interval per
 * tick on the DUT's own valid&&ready handshake (no second clock, no sideband
 * progress) and latches each DUT task snapshot once as a CN_REC_VME_RESULT.
 * Policy/range activation is read back from the DUT's per-slot active pins,
 * never inferred from host counters; a truncated stream never activates. The
 * v2 structures, collect descriptor and retired-lane payload are unchanged.
 *   - bp_begin: validates the whole CnBeginCfg (tile_count == 1, known stub
 * flags, legacy/lifecycle fixture exclusivity, physical link tile_id range,
 * zeroed reserved fields, bounded counted setup table with representable
 * target fields) and fails closed by returning NULL; each session owns its own
 * VerilatedContext + DUT instance, so simultaneous independent Tile handles
 * are real, never shared (C040 multi-tile single sessions remain out of
 * scope).
 *   - bp_collect: copies committed records into caller's buffer (`CN_ERR_RANGE`
 * without truncation or loss when `buf_len` is too small; `CN_ERR_STATE` on
 * duplicate collect in the same tick; uncollected records survive across
 * subsequent `bp_drive -> bp_tick` cycles). On a catchable DUT fatal the
 * fatal tick's P1-accepted records are still committed first: a crash report
 * keeps every partial observation.
 */

#include "cn_abi.h"

#include <charconv>
#include <cstdlib>
#include <cstring>

#include "cn_vme.h"

#if (defined(CN_TILE_SCALAR_TOP) + defined(CN_ABI_TRANSPORT_PEER) + \
     defined(CN_CTRL_ENDPOINT_UNIT)) > 1
#error "cn_abi.cc: the CnModel compile-time selection is mutually exclusive"
#endif

#if defined(CN_TILE_SCALAR_TOP)
// One top module for both builds: CN_VME_NATIVE only adds the carrier and
// snapshot ports (and the native Core instantiation) under the define.
#include "Vcoral_tile_scalar_top.h"
using CnModel = Vcoral_tile_scalar_top;
#define CN_HAS_NATIVE_PINS 1
#define CN_TARGET_REAL 1
// the real Tile top exports the debug mirror under its uniform _64 pin name
#define CN_DBG_G2T_WORD0(top) ((top)->dbg_last_g2t_word0_64)
#elif defined(CN_ABI_TRANSPORT_PEER)
#include "Vcn_abi_transport_peer.h"
using CnModel = Vcn_abi_transport_peer;
#define CN_HAS_NATIVE_PINS 1
#define CN_TARGET_REAL 1
#elif defined(CN_CTRL_ENDPOINT_UNIT)
#include "Vcn_ctrl_endpoint_unit.h"
using CnModel = Vcn_ctrl_endpoint_unit;
#define CN_HAS_NATIVE_PINS 0
#define CN_TARGET_REAL 1
#else
#include "Vcn_protocol_stub.h"
using CnModel = Vcn_protocol_stub;
#define CN_HAS_NATIVE_PINS 0
#define CN_TARGET_REAL 0
#endif
#ifndef CN_DBG_G2T_WORD0
#define CN_DBG_G2T_WORD0(top) ((top)->dbg_last_g2t_word0)
#endif
#if defined(CN_VME_NATIVE) && !defined(CN_TILE_SCALAR_TOP)
#error "CN_VME_NATIVE requires CN_TILE_SCALAR_TOP (production oneTile VME pins)"
#endif
#include "cn_slot_table.h"
#include "verilated.h"

#if defined(CN_VME_NATIVE)
// The collect record's fixed payload buffer must hold one task snapshot; a
// protocol/layout regeneration that shrinks the frame would otherwise
// silently truncate the twin ledgers instead of failing the build.
static_assert(CN_VME_RESULT_BYTES <= CN_MAX_FRAME_BYTES,
              "CN_VME_RESULT_BYTES exceeds the collect record buffer");
#endif

#if defined(CN_TILE_SCALAR_TOP)
// C041 verification probe: the read-only taps pinned by
// rtl/top/c041_probe_inc.svh surface in the Verilator model root. Including
// the root header is compile-checked: any probe wire missing from the model
// fails this compilation loudly instead of being silently absent at runtime.
// The same scalar top keeps these taps under CN_VME_NATIVE.
#include "Vcoral_tile_scalar_top___024root.h"
#define CN041_PROBE 1
#endif

namespace {

constexpr uint32_t kChannelCount = CN_CHANNEL_COUNT;
constexpr uint32_t kWords32PerChannel =
    34u;  // 17 x 64-bit words = 136 bytes = 1088 bits
constexpr uint32_t kMaxCollectRecords = 256u;
constexpr uint32_t kProgramChannel = 2u;
constexpr uint32_t kRetirePayloadBytes = 64u;  // 16 little-endian u32 words

// C017 frame-layout constants needed by the transport message_seq checker
// (header words are always little-endian u64; word0 = generated type index,
// word2 = message_seq). The generated type index of MEM_REQ is 23
// (cn_messages.h CN_MSG_MEM_REQ); mem_op/length sit at byte offsets 88/96 of
// the 104-byte payload, i.e. frame bytes 120/128. MEM_OP_WRITE is 1
// (pipeline_validator/cosim/memory_service.py). Only these four numbers enter
// the driver; the rest of the generated header is consumed by the tools that
// rebuild the ABI hash, never duplicated here.
constexpr uint64_t kMsgMemReq = 23u;
constexpr uint64_t kMemOpWrite = 1u;
constexpr uint32_t kMemReqMemOpByte = 120u;
constexpr uint32_t kMemReqLengthByte = 128u;

struct G2tChannelBuf {
  bool valid = false;
  uint32_t slot_id = 0;
  uint32_t byte_len = 0;
  uint8_t bytes[CN_MAX_FRAME_BYTES]{};
};

struct RingRec {
  uint32_t slot_id = 0;
  uint32_t kind = 0;
  uint32_t byte_len = 0;
  uint32_t metadata_kind = 0;
  uint64_t metadata_value = 0;
  uint8_t bytes[CN_MAX_FRAME_BYTES]{};  // >= T2G beats and the 64B retire lane
};

int find_slot(uint32_t slot_id) {
  for (uint32_t i = 0; i < CN_SLOT_COUNT; ++i) {
    if (cn_slot_table[i].slot_id == slot_id) return static_cast<int>(i);
  }
  return -1;
}

uint32_t slot_for_link(uint32_t ch, uint32_t dir) {
  for (uint32_t i = 0; i < CN_SLOT_COUNT; ++i) {
    if (cn_slot_table[i].channel_index == ch &&
        cn_slot_table[i].dir_index == dir) {
      return cn_slot_table[i].slot_id;
    }
  }
  return 0;
}

uint32_t slot_len_for_link(uint32_t ch, uint32_t dir) {
  for (uint32_t i = 0; i < CN_SLOT_COUNT; ++i) {
    if (cn_slot_table[i].channel_index == ch &&
        cn_slot_table[i].dir_index == dir) {
      return cn_slot_table[i].len;
    }
  }
  return 0;
}

void write_g2t_channel_pins(CnModel* top, uint32_t ch,
                            const G2tChannelBuf& buf) {
  const uint32_t base_w32 = ch * kWords32PerChannel;
  for (uint32_t i = 0; i < kWords32PerChannel; ++i) {
    top->g2t_frame_flat[base_w32 + i] = 0u;
  }
  if (!buf.valid || buf.byte_len == 0) {
    return;
  }
  uint32_t n_w32 = (buf.byte_len + 3u) / 4u;
  if (n_w32 > kWords32PerChannel) n_w32 = kWords32PerChannel;
  for (uint32_t i = 0; i < n_w32; ++i) {
    uint32_t w = 0;
    const uint32_t off = i * 4u;
    const uint32_t rem = (buf.byte_len > off) ? (buf.byte_len - off) : 0u;
    const uint32_t copy_n = rem < 4u ? rem : 4u;
    std::memcpy(&w, buf.bytes + off, copy_n);
    top->g2t_frame_flat[base_w32 + i] = w;
  }
}

void read_t2g_channel_pins(const CnModel* top, uint32_t ch, uint32_t byte_len,
                           uint8_t* out) {
  const uint32_t base_w32 = ch * kWords32PerChannel;
  uint32_t n_w32 = (byte_len + 3u) / 4u;
  if (n_w32 > kWords32PerChannel) n_w32 = kWords32PerChannel;
  for (uint32_t i = 0; i < n_w32; ++i) {
    const uint32_t w = top->t2g_frame_flat[base_w32 + i];
    const uint32_t off = i * 4u;
    if (off >= byte_len) break;
    const uint32_t rem = byte_len - off;
    const uint32_t copy_n = rem < 4u ? rem : 4u;
    std::memcpy(out + off, &w, copy_n);
  }
}

uint32_t popcount5(uint32_t mask) {
  uint32_t c = 0;
  for (uint32_t i = 0; i < kChannelCount; ++i) {
    if ((mask >> i) & 1u) ++c;
  }
  return c;
}

#if CN_HAS_NATIVE_PINS
void write_digest_pin(uint32_t* pin, const uint8_t bytes[32]) {
  // Digest byte i sits at pin bit [8i +: 8]; the wide pin is little-endian
  // u32 words, so a straight byte copy reproduces the bit order on the host.
  std::memcpy(pin, bytes, 32u);
}

void apply_setup_pins(CnModel* top, const CnProgramSetup* setup) {
  static const uint8_t kZeroDigest[32] = {};
  if (setup == nullptr) {
    top->setup_valid_i = 0;
    top->setup_program_id_i64 = 0;
    top->setup_version_i64 = 0;
    write_digest_pin(&top->setup_package_hash_i256[0], kZeroDigest);
    top->setup_program_epoch_i64 = 0;
    top->setup_slot_i64 = 0;
    top->setup_text_base_i64 = 0;
    top->setup_text_len_i64 = 0;
    write_digest_pin(&top->setup_text_digest_i256[0], kZeroDigest);
    top->setup_entry_pc_i64 = 0;
    return;
  }
  top->setup_valid_i = 1;
  top->setup_program_id_i64 = setup->program_id;
  top->setup_version_i64 = setup->version;
  write_digest_pin(&top->setup_package_hash_i256[0], setup->package_hash);
  top->setup_program_epoch_i64 = setup->program_epoch;
  top->setup_slot_i64 = setup->slot_address;
  top->setup_text_base_i64 = setup->text_base;
  top->setup_text_len_i64 = setup->text_bytes;
  write_digest_pin(&top->setup_text_digest_i256[0], setup->text_sha256);
  top->setup_entry_pc_i64 = setup->entry_pc;
}

#if defined(CN_VME_NATIVE)
// ---------------------------------------------------------------------------
// CN_VME_NATIVE carrier pins (production oneTile only). Every stream beat is
// presented at the same sole P1 pre-edge sample as the v2 setup offer; the
// cursor advances only on the DUT's own valid&&ready handshake at P3. There is
// no second clock and no sideband progress.
// ---------------------------------------------------------------------------

void clear_vme_policy_pins(CnModel* top) {
  static const uint8_t kZeroHash[32] = {};
  top->policy_load_valid_i = 0;
  top->load_program_id_i = 0;
  top->load_version_i = 0;
  write_digest_pin(&top->load_package_hash_i[0], kZeroHash);
  top->load_program_epoch_i = 0;
  top->load_slot_addr_i = 0;
  top->policy_load_word_i = 0;
}

void apply_vme_policy_pins(CnModel* top, const CnVmeSetup* setup,
                           uint64_t word) {
  top->policy_load_valid_i = 1;
  top->load_program_id_i = setup->program_id;
  top->load_version_i = setup->version;
  write_digest_pin(&top->load_package_hash_i[0], setup->package_hash);
  top->load_program_epoch_i = setup->program_epoch;
  top->load_slot_addr_i = setup->slot_address;
  top->policy_load_word_i = word;
}

void clear_vme_range_pins(CnModel* top) {
  static const uint8_t kZeroHash[32] = {};
  top->range_load_valid_i = 0;
  top->range_load_program_id_i = 0;
  top->range_load_version_i = 0;
  write_digest_pin(&top->range_load_package_hash_i[0], kZeroHash);
  top->range_load_program_epoch_i = 0;
  top->range_load_slot_addr_i = 0;
  top->range_load_count_i = 0;
  top->range_begin_i = 0;
  top->range_end_i = 0;
  top->range_first_i = 0;
  top->range_last_i = 0;
}

void apply_vme_range_pins(CnModel* top, const CnVmeSetup* setup,
                          const CnVmeRange& range, bool first, bool last) {
  top->range_load_valid_i = 1;
  top->range_load_program_id_i = setup->program_id;
  top->range_load_version_i = setup->version;
  write_digest_pin(&top->range_load_package_hash_i[0], setup->package_hash);
  top->range_load_program_epoch_i = setup->program_epoch;
  top->range_load_slot_addr_i = setup->slot_address;
  top->range_load_count_i = setup->asm_range_count;
  top->range_begin_i = range.begin;
  top->range_end_i = range.end;
  top->range_first_i = first ? 1 : 0;
  top->range_last_i = last ? 1 : 0;
}

// One DUT-latched task snapshot. The level is held by the DUT until the next
// Task start, so the sole P1 sample of the following bp_tick observes every
// completed Task exactly once. No value here is derived by subtracting two
// sticky accumulators.
struct VmeSnapshot {
  bool valid = false;
  bool vme_valid = false;
  bool task_valid = false;
  uint64_t ctx_slot = 0;
  uint64_t ctx_generation = 0;
  uint64_t program_id = 0;
  uint64_t program_version = 0;
  uint64_t program_epoch = 0;
  uint64_t slot_address = 0;
  uint64_t task[5] = {};
  uint32_t vme_flags = 0;
  uint32_t rvv_flags = 0;
};

VmeSnapshot read_vme_snapshot(const CnModel* top) {
  VmeSnapshot s;
  s.valid = top->task_flags_valid_o != 0;
  if (!s.valid) return s;
  s.vme_valid = top->task_flags_vme_valid_o != 0;
  s.ctx_slot = static_cast<uint64_t>(top->task_flags_ctx_slot_o);
  s.ctx_generation = static_cast<uint64_t>(top->task_flags_ctx_generation_o);
  s.program_id = static_cast<uint64_t>(top->task_flags_program_id_o);
  s.program_version = static_cast<uint64_t>(top->task_flags_program_version_o);
  s.program_epoch = static_cast<uint64_t>(top->task_flags_program_epoch_o);
  s.slot_address = static_cast<uint64_t>(top->task_flags_slot_address_o);
  s.vme_flags = static_cast<uint32_t>(top->task_flags_vme_fflags_o);
  s.rvv_flags = static_cast<uint32_t>(top->task_flags_rvv_fflags_o);
  s.task_valid = top->task_flags_task_valid_o != 0;
  if (s.task_valid) {
    s.task[0] = static_cast<uint64_t>(top->task_flags_task_launch_generation_o);
    s.task[1] =
        static_cast<uint64_t>(top->task_flags_task_root_launch_generation_o);
    s.task[2] = static_cast<uint64_t>(top->task_flags_task_dispatch_ordinal_o);
    s.task[3] = static_cast<uint64_t>(top->task_flags_task_task_id_o);
    s.task[4] = static_cast<uint64_t>(top->task_flags_task_context_handle_o);
  }
  return s;
}

void write_vme_result_payload(uint8_t out[CN_VME_RESULT_BYTES],
                              const VmeSnapshot& s, uint64_t edge) {
  uint32_t w[CN_VME_RESULT_WORDS] = {};
  auto put64 = [&w](uint32_t at, uint64_t v) { std::memcpy(&w[at], &v, 8u); };
  w[0] = static_cast<uint32_t>(s.ctx_slot);
  w[1] = static_cast<uint32_t>(s.ctx_generation);
  w[2] = s.valid ? 1u : 0u;
  w[3] = s.vme_flags;
  w[4] = s.rvv_flags;
  w[5] = s.task_valid ? 1u : 0u;
  put64(6u, s.program_id);
  put64(8u, s.program_epoch);
  put64(10u, s.slot_address);
  put64(12u, s.program_version);
  put64(14u, s.task[0]);
  put64(16u, s.task[1]);
  put64(18u, s.task[2]);
  put64(20u, s.task[3]);
  put64(22u, s.task[4]);
  put64(24u, edge);
  w[26] = s.vme_valid ? 1u : 0u;
  std::memcpy(out, w, sizeof(w));
}
#endif  // CN_VME_NATIVE
#endif  // CN_HAS_NATIVE_PINS

uint64_t uint64_limit(uint32_t bits) {
  return bits >= 64u ? ~uint64_t{0} : ((uint64_t{1} << bits) - 1u);
}

bool setup_fields_representable(const CnProgramSetup& s) {
  if (s.program_id == 0u ||
      s.program_id > uint64_limit(CN_SETUP_PROG_ID_BITS)) {
    return false;
  }
  if (s.program_epoch > uint64_limit(CN_SETUP_EPOCH_BITS)) return false;
  if (s.text_base > uint64_limit(CN_SETUP_ADDR_BITS)) return false;
  if (s.text_bytes == 0u || s.text_bytes > CN_SETUP_SLOT_BYTES) return false;
  if ((s.text_base % CN_SETUP_SLOT_BYTES) != 0u) return false;
  if (s.slot_address != s.text_base) return false;
  if (s.entry_pc < s.text_base || s.entry_pc - s.text_base >= s.text_bytes) {
    return false;
  }
  return true;
}

}  // namespace

#if defined(CN041_PROBE)
// Probe session state (defined before CnSim so the session embeds it).
struct Cn041ProbeState {
  bool active = false;
  FILE* arch = nullptr;
  FILE* issue = nullptr;
  FILE* life = nullptr;
  bool arch_err = false;
  bool issue_err = false;
  bool life_err = false;
  uint64_t arch_records = 0;
  uint64_t issue_records = 0;
  uint64_t life_records = 0;
  uint64_t prev_pool_version = 0;
  bool ledger_baseline_written = false;
  bool first_issue_done[4]{};
  // C041 T-11: the issue-resource gate is enabled (CN041_ISSUE_READY_JITTER_*
  // set); the dense issue_edge record then carries the opt-in `t11` object.
  bool t11 = false;
  bool banked_register = false;
};
#endif

// Defined at global scope to match `struct CnSim` forward declaration in
// `cn_abi.h`.
struct CnSim {
  CnBeginCfg cfg{};
  CnProgramSetup setups[CN_MAX_SETUPS]{};
  uint32_t setup_cursor = 0;
  // ---- CN_VME_NATIVE extension state (independent of the v2 layout) ----
  CnVmeSetup vme_setups[CN_MAX_SETUPS]{};
  uint64_t vme_policy_words[CN_MAX_SETUPS][CN_VME_MAX_POLICY_WORDS]{};
  CnVmeRange vme_ranges[CN_MAX_SETUPS][CN_VME_MAX_ASM_RANGES]{};
  uint32_t vme_policy_cursor[CN_MAX_SETUPS]{};
  uint32_t vme_range_cursor[CN_MAX_SETUPS]{};
  // Locked stream index (CN_MAX_SETUPS = none). A carrier stream is never
  // preempted mid-way: attach order is unrelated to the v2 setup order, so a
  // later-eligible setup must wait for the current stream's final beat.
  uint32_t vme_policy_stream = CN_MAX_SETUPS;
  uint32_t vme_range_stream = CN_MAX_SETUPS;
  uint32_t vme_setup_count = 0;
  uint32_t vme_v2_index[CN_MAX_SETUPS]{};
  bool vme_attached = false;
  uint64_t vme_policy_words_handshaken = 0;
  uint64_t vme_range_beats_handshaken = 0;
  uint32_t vme_policy_streams_complete = 0;
  uint32_t vme_range_streams_complete = 0;
  uint32_t vme_policy_active = 0;
  uint32_t vme_ranges_active = 0;
  uint32_t vme_results = 0;
  bool vme_result_seen[CN_VME_MAX_RESULT_LANES]{};
  uint64_t vme_result_key[CN_VME_MAX_RESULT_LANES][5]{};
  VerilatedContext* ctx = nullptr;
  CnModel* top = nullptr;
  G2tChannelBuf g2t[kChannelCount]{};
  bool g2t_stalled[kChannelCount]{};  // true when previous tick left `valid &&
                                      // !ready`
  uint8_t t2g_ready_cfg[kChannelCount]{};
  RingRec* ring = nullptr;
  uint32_t ring_count = 0;
  bool drive_frozen = false;
  bool collect_armed = false;
  uint64_t ticks = 0;
  uint64_t posedges = 0;
  uint64_t drives = 0;
  uint64_t collects = 0;
  uint64_t accepted = 0;
  uint64_t returned = 0;
  uint64_t retire_count = 0;
  uint32_t fatal_code = 0;
  uint32_t proto_err = 0;
  uint32_t seq_gap_seen = 0;
  // T2G transport message_seq tracking per C017 ("per (tile, channel,
  // direction), contiguous from 0"). A beat is a header unless a MEM_REQ
  // WRITE blob from the same channel is still streaming; a MEM_RSP data blob
  // never flows T2G and every other T2G message type declares its blob length
  // in the header, so this classification is exact, never guessed.
  uint64_t t2g_expect_seq[kChannelCount]{};
  uint64_t t2g_blob_remaining[kChannelCount]{};
  uint64_t staged_after_p3 = 0;
#if defined(CN041_PROBE)
  Cn041ProbeState probe{};
#endif
};

#if defined(CN041_PROBE)
namespace {

// ---------------------------------------------------------------------------
// C041 passive verification probe (opt-in via CN041_PROBE_DIR).
//
// Everything written here is a real observed value read at the single P1
// pre-edge sample point of bp_tick — the same point where the ABI decides
// retire-lane acceptance — or real SRAM contents of the shared L1 bank read
// from the model root. x0 has no storage; its value is the architectural
// constant zero.
//
// Failure discipline: a write failure disables further writes for that file
// (the trailer is then never emitted, so consumers reject the file), and an
// explicit diagnostic goes to stderr. Ordinary runs (CN041_PROBE_DIR unset)
// never touch this code path beyond two branch checks per tick.
// ---------------------------------------------------------------------------

constexpr uint32_t kProbeBanks = 16;
constexpr uint32_t kProbeBankBytes = 65536;
constexpr uint32_t kProbeDataBytes = 32;
constexpr uint32_t kProbeWordsPerBank = kProbeBankBytes / kProbeDataBytes;
constexpr uint32_t kProbeByteAw = 17;  // BYTE_AW in c029_params_pkg
constexpr uint32_t kProbeTickets = 16;
constexpr uint32_t kProbeMaxCtx = 4;  // CONTEXT_COUNT upper bound (cs1_c2: 2)

// Uniform bit extraction from any trivially-copyable member image: Verilator
// packs bits little-endian in memory for scalars, VlWide and VlUnpacked
// elements, so bit k always lives in byte (k/8) bit (k%8).
template <typename T>
uint64_t cn041_bits(const T& v, uint32_t lsb, uint32_t width) {
  const auto* img = reinterpret_cast<const unsigned char*>(&v);
  uint64_t out = 0;
  for (uint32_t i = 0; i < width; ++i) {
    const uint32_t bit = lsb + i;
    const uint8_t byte = (bit / 8u < sizeof(T)) ? img[bit / 8u] : 0;
    if ((byte >> (bit % 8u)) & 1u) out |= (1ull << i);
  }
  return out;
}

bool cn041_write(FILE* f, bool& err, uint64_t& count, const char* line) {
  if (err || f == nullptr) return false;
  if (std::fprintf(f, "%s\n", line) < 0) {
    err = true;
    std::fprintf(stderr, "cn041 probe: write failure, file output disabled\n");
    return false;
  }
  count += 1;
  return true;
}

// owner_t packing (c033_event_pkg, packed struct: the LAST declared member
// occupies the least significant bits). Confirmed bit offsets from LSB:
//   context_handle 0:63, task_id 64:127, dispatch_ordinal 128:191,
//   root_launch_generation 192:255, launch_generation 256:319,
//   ctx_generation 320:383, ctx_slot 384:447, tile_id 448:511.

}  // namespace
#endif  // CN041_PROBE

namespace {

uint32_t serialized_collect_bytes(const CnSim* sim) {
  uint32_t total = 8u;  // record_count (u32) + total_bytes (u32)
  for (uint32_t i = 0; i < sim->ring_count; ++i) {
    const RingRec& r = sim->ring[i];
    total += 24u;  // fixed descriptor
    if (r.kind != CN_REC_G2T_ACCEPT) total += r.byte_len;
  }
  return total;
}

}  // namespace

#if defined(CN041_PROBE)
// The probe implementation shares this translation unit's anonymous
// namespace by textual inclusion; it reads only real observed model state.
#include "cn041_probe.inc"
#endif

extern "C" {

uint32_t bp_abi_info(uint8_t out_hash[129]) {
  if (out_hash == nullptr) return CN_ABI_VERSION;
  std::memcpy(out_hash, kAbiHash128, 129);
  return CN_ABI_VERSION;
}

struct CnSim* bp_begin(const struct CnBeginCfg* cfg) {
  if (cfg == nullptr || cfg->abi_version != CN_ABI_VERSION ||
      cfg->tile_count != 1u) {
    return nullptr;
  }
  // Fail closed on unsupported session configuration: unknown flag bits,
  // mixed legacy/lifecycle fixture flags, an out-of-range physical link id,
  // nonzero reserved fields, or a malformed trusted-setup table.
  const uint8_t flags = cfg->stub_flags;
  const uint32_t tile_id = cfg->tile_id;
  if (cfg->cfg_reserved != 0u || cfg->cfg_reserved2 != 0u) {
    return nullptr;
  }
  if (cfg->setup_count > CN_MAX_SETUPS) return nullptr;
  if (cfg->setup_count > 0u && cfg->setups == nullptr) return nullptr;
  for (uint32_t i = 0; i < cfg->setup_count; ++i) {
    if (!setup_fields_representable(cfg->setups[i])) return nullptr;
    for (uint32_t j = i + 1; j < cfg->setup_count; ++j) {
      const CnProgramSetup& a = cfg->setups[i];
      const CnProgramSetup& b = cfg->setups[j];
      // The trusted-setup table is keyed by the FULL identity (epoch
      // included); a duplicate key would be a conflicting re-write, which the
      // Tile treats as a protocol fault — fail closed here instead.
      if (a.program_id == b.program_id && a.version == b.version &&
          a.program_epoch == b.program_epoch &&
          std::memcmp(a.package_hash, b.package_hash, 32u) == 0) {
        return nullptr;
      }
    }
  }
#if CN_TARGET_REAL
  // Real RTL targets have real owners, not the stub's injection pins.
  // Unsupported configuration is never ignored; the trusted-setup table is
  // the only session input they accept.
  if (flags != 0u || tile_id != 0u || cfg->ready_seed != 0u ||
      cfg->inject_fatal_at_tick != -1 || cfg->inject_abort_at_tick != -1 ||
      cfg->trace != 0u) {
    return nullptr;
  }
#else
  if (cfg->setup_count != 0u) {
    return nullptr;  // the unit stub has no native setup/retire/handle pins
  }
  const uint8_t legacy_flags = CN_STUB_FLAG_CORRUPT_T2G |
                               CN_STUB_FLAG_EMIT_MEM_REQ |
                               CN_STUB_FLAG_GLITCH_PAYLOAD;
  if ((flags & ~CN_STUB_FLAG_KNOWN_MASK) != 0u) return nullptr;
  if ((flags & legacy_flags) != 0u && (flags & CN_STUB_FLAG_LIFECYCLE) != 0u) {
    return nullptr;
  }
  if ((flags & (CN_STUB_FLAG_FAIL_HOLD | CN_STUB_FLAG_INPUT_RELEASED |
                CN_STUB_FLAG_FAIL_FINAL)) != 0u &&
      (flags & CN_STUB_FLAG_LIFECYCLE) == 0u) {
    return nullptr;
  }
  if ((flags & CN_STUB_FLAG_LIFECYCLE) != 0u) {
    if (tile_id >= CN_STUB_MAX_LIFECYCLE_TILES) return nullptr;
  } else if (tile_id != 0u) {
    return nullptr;
  }
#endif
#if !CN_HAS_NATIVE_PINS
  if (cfg->setup_count != 0u) return nullptr;
#endif
  auto* sim = new (std::nothrow) CnSim();
  if (sim == nullptr) return nullptr;
  sim->cfg = *cfg;
  if (cfg->setup_count > 0u) {
    std::memcpy(sim->setups, cfg->setups,
                cfg->setup_count * sizeof(CnProgramSetup));
  }
  // The retained copy is the internal deep copy, never a caller pointer.
  sim->cfg.setups = sim->setups;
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
#if CN_HAS_NATIVE_PINS
  apply_setup_pins(sim->top, nullptr);
#endif
#if !CN_TARGET_REAL
  sim->top->cfg_ready_seed = cfg->ready_seed;
  sim->top->cfg_inject_fatal_at_tick =
      (cfg->inject_fatal_at_tick < 0)
          ? 0xFFFFFFFFu
          : static_cast<uint32_t>(cfg->inject_fatal_at_tick);
  sim->top->cfg_inject_abort_at_tick =
      (cfg->inject_abort_at_tick < 0)
          ? 0xFFFFFFFFu
          : static_cast<uint32_t>(cfg->inject_abort_at_tick);
  sim->top->cfg_corrupt_t2g = (flags & CN_STUB_FLAG_CORRUPT_T2G) ? 1u : 0u;
  sim->top->cfg_emit_mem_req = (flags & CN_STUB_FLAG_EMIT_MEM_REQ) ? 1u : 0u;
  sim->top->cfg_glitch_payload =
      (flags & CN_STUB_FLAG_GLITCH_PAYLOAD) ? 1u : 0u;
  sim->top->cfg_lifecycle = (flags & CN_STUB_FLAG_LIFECYCLE) ? 1u : 0u;
  sim->top->cfg_fail_hold = (flags & CN_STUB_FLAG_FAIL_HOLD) ? 1u : 0u;
  sim->top->cfg_fail_final = (flags & CN_STUB_FLAG_FAIL_FINAL) ? 1u : 0u;
  sim->top->cfg_input_released =
      (flags & CN_STUB_FLAG_INPUT_RELEASED) ? 1u : 0u;
  sim->top->cfg_seq_flip = (flags & CN_STUB_FLAG_SEQ_FLIP) ? 1u : 0u;
  sim->top->cfg_tile_id = tile_id;
#endif
  // Drive a real 1 -> 0 -> 1 `rst_n` transition so `always @(posedge clk or
  // negedge rst_n)` fires without advancing `posedge_count`. bp_begin never
  // clocks functional state.
  sim->top->rst_n = 1;
  sim->top->eval();
  sim->top->rst_n = 0;
  sim->top->eval();
  sim->top->rst_n = 1;
  sim->top->eval();
#if defined(CN041_PROBE)
  // Probe sidecar setup is part of the opt-in session open: an explicitly
  // requested but unwritable probe directory fails the session closed rather
  // than silently producing no evidence.
  if (!cn041_probe_open(sim)) {
    delete sim->top;
    delete sim->ctx;
    delete[] sim->ring;
    delete sim;
    return nullptr;
  }
#endif
  return sim;
}

int bp_layout(struct CnSim* sim, struct CnSlotLayout* slabs, uint32_t count) {
  if (sim == nullptr || slabs == nullptr) return CN_ERR_ARGS;
  if (count < CN_SLOT_COUNT) return CN_ERR_RANGE;
  for (uint32_t i = 0; i < CN_SLOT_COUNT; ++i) {
    slabs[i].slot_id = cn_slot_table[i].slot_id;
    slabs[i].offset = cn_slot_table[i].offset;
    slabs[i].len = cn_slot_table[i].len;
  }
  return CN_OK;
}

int bp_drive(struct CnSim* sim, const struct CnIoVec* vec) {
  if (sim == nullptr || vec == nullptr) return CN_ERR_ARGS;
  if (sim->fatal_code != 0) return CN_ERR_FATAL_DUT;
  if (vec->slot_count > 0 && vec->slots == nullptr) return CN_ERR_ARGS;

  for (uint32_t i = 0; i < vec->slot_count; ++i) {
    const struct CnSlot* s = &vec->slots[i];
    const int idx = find_slot(s->slot_id);
    if (idx < 0) return CN_ERR_ARGS;
    const CnSlotSpec& spec = cn_slot_table[idx];
    if (s->len > 0 && s->bytes == nullptr) return CN_ERR_ARGS;
    if (s->len > spec.len) return CN_ERR_RANGE;

    const uint32_t ch = spec.channel_index;
    if (spec.dir_index == 0u) {
      // G2T slot: one beat per drive, a whole number of 64-bit words when
      // non-empty. The transport is exact-length word streaming: blob beats
      // legitimately run shorter than one frame header, so no larger minimum
      // may exist here (C040e: padding a 16-byte tail chunk up to 32 bytes
      // corrupted the Tile-side stream).
      if (s->len != 0 && (s->len % 8u != 0)) {
        return CN_ERR_ARGS;
      }
      if (sim->g2t_stalled[ch]) {
        // Payload stability invariant: while `valid && !ready`, payload must
        // remain byte-identical!
        if (s->len != sim->g2t[ch].byte_len ||
            (s->len > 0 &&
             std::memcmp(sim->g2t[ch].bytes, s->bytes, s->len) != 0)) {
          sim->proto_err = CN_EP_PAYLOAD_READY_MISMATCH;
          return CN_ERR_STATE;
        }
      } else if (s->len == 0) {
        sim->g2t[ch].valid = false;
        sim->g2t[ch].byte_len = 0;
      } else {
        sim->g2t[ch].valid = true;
        sim->g2t[ch].slot_id = spec.slot_id;
        sim->g2t[ch].byte_len = s->len;
        std::memcpy(sim->g2t[ch].bytes, s->bytes, s->len);
      }
    } else {
      // T2G slot: optional 1-byte ready control (`0` = backpressure T2G,
      // non-zero = ready).
      if (s->len == 1u) {
        sim->t2g_ready_cfg[ch] = (s->bytes[0] != 0u) ? 1u : 0u;
      } else if (s->len != 0u) {
        return CN_ERR_ARGS;
      }
    }
  }

  sim->drive_frozen = true;
  sim->drives += 1;
  return CN_OK;
}

int bp_tick(struct CnSim* sim) {
  if (sim == nullptr) return CN_ERR_ARGS;
  if (!sim->drive_frozen) return CN_ERR_STATE;
  if (sim->fatal_code != 0) return CN_ERR_FATAL_DUT;

  CnModel* top = sim->top;
#if defined(CN_VME_NATIVE)
  uint32_t vme_policy_idx = 0;
  bool vme_policy_valid = false;
  uint32_t vme_range_idx = 0;
  bool vme_range_valid = false;
  bool vme_range_first = false;
  bool vme_range_last = false;
  VmeSnapshot vme_snapshot{};
  bool vme_result_new = false;
  uint32_t vme_result_lane = 0;
  uint64_t vme_result_edge = 0;
  uint64_t vme_result_key[5]{};
  bool vme_result_range_error = false;
  VmeSnapshot vme_post{};
  bool vme_post_range_error = false;
#endif
#if CN_HAS_NATIVE_PINS
  const bool setup_incomplete = sim->setup_cursor < sim->cfg.setup_count;
#else
  const bool setup_incomplete = false;
#endif

  // ---- P1: apply frozen P0 pins, `clk = 0`, `eval()`, sole pre-edge handshake
  // sample ----
  uint32_t g2t_valid_mask = 0;
  uint32_t g2t_words_packed = 0;
  uint32_t t2g_ready_mask = 0;
  for (uint32_t c = 0; c < kChannelCount; ++c) {
    // PROGRAM input waits until the trusted setup table completes: the frame
    // stays frozen in the P0 buffer but never reaches the DUT pins.
    const bool gated =
        setup_incomplete && c == kProgramChannel && sim->g2t[c].valid;
    if (sim->g2t[c].valid && !gated) {
      g2t_valid_mask |= (1u << c);
      const uint32_t words = (sim->g2t[c].byte_len / 8u) & 0x1Fu;
      g2t_words_packed |= (words << (c * 5u));
    }
    if (sim->t2g_ready_cfg[c]) {
      t2g_ready_mask |= (1u << c);
    }
    write_g2t_channel_pins(top, c, sim->g2t[c]);
  }
  top->clk = 0;
  top->g2t_valid = g2t_valid_mask;
  top->g2t_words_flat = g2t_words_packed;
  top->t2g_ready = t2g_ready_mask;
#if CN_HAS_NATIVE_PINS
  apply_setup_pins(
      top, setup_incomplete ? &sim->setups[sim->setup_cursor] : nullptr);
#endif
#if defined(CN_VME_NATIVE)
  // At most one policy word and one range beat per tick. A carrier is only
  // offered after the v2 trusted setup it is bound to has actually
  // handshaken, so an unbound stream can never be staged under a live slot.
  // The selected stream is LOCKED until its final beat handshakes: attach
  // order is unrelated to the v2 setup order, so re-scanning every tick would
  // let a newly-eligible setup preempt a partially streamed first beat (the
  // range table then faults F_SEQUENCE).
  if (sim->vme_policy_stream != CN_MAX_SETUPS &&
      sim->vme_policy_cursor[sim->vme_policy_stream] >=
          sim->vme_setups[sim->vme_policy_stream].policy_word_count) {
    sim->vme_policy_stream = CN_MAX_SETUPS;
  }
  if (sim->vme_policy_stream == CN_MAX_SETUPS) {
    for (uint32_t i = 0; i < sim->vme_setup_count; ++i) {
      if (sim->vme_v2_index[i] >= sim->setup_cursor) continue;
      if (sim->vme_policy_cursor[i] >= sim->vme_setups[i].policy_word_count) {
        continue;
      }
      sim->vme_policy_stream = i;
      break;
    }
  }
  if (sim->vme_policy_stream != CN_MAX_SETUPS) {
    vme_policy_idx = sim->vme_policy_stream;
    vme_policy_valid = true;
    apply_vme_policy_pins(
        top, &sim->vme_setups[vme_policy_idx],
        sim->vme_policy_words[vme_policy_idx]
                             [sim->vme_policy_cursor[vme_policy_idx]]);
  } else {
    clear_vme_policy_pins(top);
  }

  if (sim->vme_range_stream != CN_MAX_SETUPS &&
      sim->vme_range_cursor[sim->vme_range_stream] >=
          sim->vme_setups[sim->vme_range_stream].asm_range_count) {
    sim->vme_range_stream = CN_MAX_SETUPS;
  }
  if (sim->vme_range_stream == CN_MAX_SETUPS) {
    for (uint32_t i = 0; i < sim->vme_setup_count; ++i) {
      if (sim->vme_v2_index[i] >= sim->setup_cursor) continue;
      if (sim->vme_range_cursor[i] >= sim->vme_setups[i].asm_range_count) {
        continue;
      }
      sim->vme_range_stream = i;
      break;
    }
  }
  if (sim->vme_range_stream != CN_MAX_SETUPS) {
    vme_range_idx = sim->vme_range_stream;
    vme_range_valid = true;
    vme_range_first = sim->vme_range_cursor[vme_range_idx] == 0u;
    vme_range_last = (sim->vme_range_cursor[vme_range_idx] + 1u ==
                      sim->vme_setups[vme_range_idx].asm_range_count);
    apply_vme_range_pins(
        top, &sim->vme_setups[vme_range_idx],
        sim->vme_ranges[vme_range_idx][sim->vme_range_cursor[vme_range_idx]],
        vme_range_first, vme_range_last);
  } else {
    clear_vme_range_pins(top);
  }
#endif
  top->eval();

  bool p1_g2t_acc[kChannelCount]{};
  uint64_t p1_ctrl_word0 = 0;
  if (sim->g2t[0].valid && sim->g2t[0].byte_len >= 8u) {
    std::memcpy(&p1_ctrl_word0, sim->g2t[0].bytes, 8u);
  }
  const uint32_t p1_g2t_ready = top->g2t_ready;
  const uint32_t p1_t2g_valid = top->t2g_valid;
  const uint32_t p1_t2g_words_flat = top->t2g_words_flat;
#if CN_HAS_NATIVE_PINS
  const bool p1_setup_fire = setup_incomplete && (top->setup_ready_o != 0u);
  const uint32_t p1_handle_valid = top->program_handle_valid_o ? 1u : 0u;
  const uint64_t p1_handle = top->program_handle_o64;
  const uint32_t p1_retire_valid = top->retire_valid_o & 0xFFFFu;
  uint32_t p1_retire_snapshot[16][16];
  for (uint32_t lane = 0; lane < 16u; ++lane) {
    if ((p1_retire_valid >> lane) & 1u) {
      for (uint32_t w = 0; w < 16u; ++w) {
        p1_retire_snapshot[lane][w] = top->retire_records_o[lane * 16u + w];
      }
    }
  }
#endif
#if defined(CN_VME_NATIVE)
  const bool p1_policy_fire =
      vme_policy_valid && (top->policy_load_ready_o != 0u);
  const bool p1_range_fire = vme_range_valid && (top->range_load_ready_o != 0u);
  // The snapshot is a DUT level latched after the Task's reliable completion
  // window. The observing tick is one edge after that window; posedge_count
  // at this P1 is exactly the completing edge ordinal.
  vme_result_edge = static_cast<uint64_t>(top->posedge_count);
  const bool p1_vme_collision = top->task_flags_collision_o != 0;
  vme_snapshot = read_vme_snapshot(top);
  if (sim->vme_attached && vme_snapshot.valid) {
    if (vme_snapshot.ctx_slot >= CN_VME_MAX_RESULT_LANES) {
      vme_result_range_error = true;
    } else {
      vme_result_lane = static_cast<uint32_t>(vme_snapshot.ctx_slot);
      vme_result_key[0] = vme_snapshot.ctx_generation;
      vme_result_key[1] = vme_snapshot.program_id;
      vme_result_key[2] = vme_snapshot.program_epoch;
      vme_result_key[3] = vme_snapshot.slot_address;
      vme_result_key[4] = vme_snapshot.program_version;
      bool same = sim->vme_result_seen[vme_result_lane];
      for (uint32_t k = 0; k < 5u; ++k) {
        if (sim->vme_result_key[vme_result_lane][k] != vme_result_key[k]) {
          same = false;
        }
      }
      vme_result_new = !same;
    }
  }
#endif

  // First pass: count the P1-accepted records so a ring that cannot hold the
  // WHOLE accepting set refuses the tick BEFORE any edge (never a drop).
  bool p1_bad_t2g_geometry = false;
  uint32_t n_records = 0;
  bool p1_t2g_acc[kChannelCount]{};
  uint32_t p1_t2g_len[kChannelCount]{};
  for (uint32_t c = 0; c < kChannelCount; ++c) {
    const bool gv = ((g2t_valid_mask >> c) & 1u) != 0;
    const bool gr = ((p1_g2t_ready >> c) & 1u) != 0;
    p1_g2t_acc[c] = gv && gr;
    if (p1_g2t_acc[c]) n_records += 1u;

    const bool tv = ((p1_t2g_valid >> c) & 1u) != 0;
    const bool tr = ((t2g_ready_mask >> c) & 1u) != 0;
    if (tv && tr) {
      const uint32_t words = (p1_t2g_words_flat >> (c * 5u)) & 0x1Fu;
      const uint32_t byte_len = words * 8u;
      const uint32_t cap = slot_len_for_link(c, 1u);
      // Geometry depends on what this beat is: outside a blob it is a frame
      // header (the sealed minimum header is 4 words = 32 bytes); inside a
      // blob it is exact-length word streaming of any word count down to one.
      const bool in_blob = sim->t2g_blob_remaining[c] > 0u;
      const uint32_t min_len = in_blob ? 8u : 32u;
      p1_t2g_acc[c] = (byte_len >= min_len && byte_len <= cap);
      p1_t2g_len[c] = byte_len;
      if (p1_t2g_acc[c]) n_records += 1u;
      if (!p1_t2g_acc[c]) {
        // The handshake consumed a beat whose geometry is malformed RTL output
        // (a header beat below the 4-word frame minimum, a blob beat that is
        // not at least one word, or either above this channel's logical slot
        // capacity). It must fail the run loudly, never vanish.
        p1_bad_t2g_geometry = true;
      }
    }
  }
#if CN_HAS_NATIVE_PINS
  uint32_t n_retire = 0;
  for (uint32_t lane = 0; lane < 16u; ++lane) {
    if ((p1_retire_valid >> lane) & 1u) n_retire += 1u;
  }
  n_records += n_retire;
#endif
#if defined(CN_VME_NATIVE)
  if (vme_result_new) n_records += 1u;
  // A Task may complete on THIS tick's edge (the final step of a run); its
  // snapshot registers are visible only at P3, so reserve one slot for the
  // post-edge sample. The reservation is conservative, never a drop.
  if (sim->vme_attached) n_records += 1u;
#endif
  if (sim->ring_count + n_records > kMaxCollectRecords) {
    // REFUSED before the edge: drive inputs stay frozen, the model is
    // un-clocked, and no record can be lost. Collect, then retry bp_tick.
    return CN_ERR_RANGE;
  }

  // Second pass: write the P1 samples directly into their ring slots (not yet
  // committed; the P3 commit is the single atomic publication point).
  const uint32_t cursor = sim->ring_count;
  uint32_t n_pend = 0;
  for (uint32_t c = 0; c < kChannelCount; ++c) {
    if (p1_g2t_acc[c]) {
      RingRec& rec = sim->ring[cursor + n_pend];
      rec.slot_id = sim->g2t[c].slot_id;
      rec.kind = CN_REC_G2T_ACCEPT;
      rec.byte_len = sim->g2t[c].byte_len;
      rec.metadata_kind = CN_META_NONE;
      rec.metadata_value = 0;
      n_pend += 1u;
    }
    if (p1_t2g_acc[c]) {
      RingRec& rec = sim->ring[cursor + n_pend];
      rec.slot_id = slot_for_link(c, 1u);
      rec.kind = CN_REC_T2G_BEAT;
      rec.byte_len = p1_t2g_len[c];
      rec.metadata_kind = CN_META_NONE;
      rec.metadata_value = 0;
#if CN_HAS_NATIVE_PINS
      if (c == kProgramChannel && p1_handle_valid != 0u) {
        // The ACTUAL install_service ack_handle, sampled on the sideband pins
        // together with this same frame at this same P1 — never inferred.
        rec.metadata_kind = CN_META_INSTALL_HANDLE;
        rec.metadata_value = p1_handle;
      }
#endif
      read_t2g_channel_pins(top, c, p1_t2g_len[c], rec.bytes);
      // Transport message_seq continuity (C017): every accepted T2G beat that
      // is a frame header carries the next contiguous sequence number for its
      // channel. A gap or replay is latched into seq_gap_seen; tracking then
      // resynchronizes to seq+1 so one mutation fires exactly once instead of
      // poisoning the remainder of the run.
      if (sim->t2g_blob_remaining[c] > 0u) {
        sim->t2g_blob_remaining[c] -=
            (sim->t2g_blob_remaining[c] < p1_t2g_len[c])
                ? sim->t2g_blob_remaining[c]
                : p1_t2g_len[c];
      } else if (p1_t2g_len[c] >= 8u) {
        uint64_t seq = 0;
        uint64_t mtype = 0;
        // C017 header words are little-endian u64; memcpy onto this
        // little-endian host preserves them verbatim.
        std::memcpy(&mtype, rec.bytes, 8u);
        std::memcpy(&seq, rec.bytes + 16u, 8u);
        if (seq != sim->t2g_expect_seq[c]) sim->seq_gap_seen = 1u;
        sim->t2g_expect_seq[c] = seq + 1u;
        if (mtype == kMsgMemReq && p1_t2g_len[c] > kMemReqLengthByte) {
          uint64_t mem_op = 0;
          uint64_t hlen = 0;
          std::memcpy(&mem_op, rec.bytes + kMemReqMemOpByte, 8u);
          std::memcpy(&hlen, rec.bytes + kMemReqLengthByte, 8u);
          if (mem_op == kMemOpWrite && hlen > 0u) {
            sim->t2g_blob_remaining[c] =
                (hlen > 4096u) ? 4096u : hlen;  // slot-cap clamp, never a wrap
          }
        }
      }
      n_pend += 1u;
    }
  }
#if CN_HAS_NATIVE_PINS
  for (uint32_t lane = 0; lane < 16u; ++lane) {
    if (((p1_retire_valid >> lane) & 1u) == 0u) continue;
    RingRec& rec = sim->ring[cursor + n_pend];
    rec.slot_id = lane;
    rec.kind = CN_REC_RETIRE;
    rec.byte_len = kRetirePayloadBytes;
    rec.metadata_kind = CN_META_RETIRE_EDGE;  // ordinal filled at the P3 commit
    rec.metadata_value = 0;
    std::memcpy(rec.bytes, p1_retire_snapshot[lane], kRetirePayloadBytes);
    n_pend += 1u;
  }
#endif
#if defined(CN_VME_NATIVE)
  if (vme_result_new) {
    RingRec& rec = sim->ring[cursor + n_pend];
    rec.slot_id = vme_result_lane;
    rec.kind = CN_REC_VME_RESULT;
    rec.byte_len = CN_VME_RESULT_BYTES;
    rec.metadata_kind = CN_META_VME_RESULT_EDGE;
    rec.metadata_value = vme_result_edge;
    write_vme_result_payload(rec.bytes, vme_snapshot, vme_result_edge);
    n_pend += 1u;
  }
#endif
#if defined(CN041_PROBE)
  // C041 passive verification probe: read-only sample of real model state at
  // this exact P1 pre-edge point (the same instant the ABI samples the
  // retire lanes). Never advances the clock, never writes DUT state.
  cn041_probe_tick(sim);
#endif

  // ---- P2: single rising clock edge ----
  top->clk = 1;
  top->eval();
  sim->posedges += 1;

  // ---- P3: `clk = 0`, `eval()`, commit ONLY the P1-accepted set ----
  top->clk = 0;
  top->eval();

#if defined(CN_VME_NATIVE)
  // Carrier cursors advance only on the DUT's own P1 valid&&ready handshake.
  if (p1_policy_fire) {
    sim->vme_policy_cursor[vme_policy_idx] += 1u;
    sim->vme_policy_words_handshaken += 1u;
    if (sim->vme_policy_cursor[vme_policy_idx] ==
        sim->vme_setups[vme_policy_idx].policy_word_count) {
      sim->vme_policy_streams_complete += 1u;
      sim->vme_policy_stream = CN_MAX_SETUPS;  // release the lock only here
    }
  }
  if (p1_range_fire) {
    sim->vme_range_cursor[vme_range_idx] += 1u;
    sim->vme_range_beats_handshaken += 1u;
    if (sim->vme_range_cursor[vme_range_idx] ==
        sim->vme_setups[vme_range_idx].asm_range_count) {
      sim->vme_range_streams_complete += 1u;
      sim->vme_range_stream = CN_MAX_SETUPS;  // release the lock only here
    }
  }
  // Activation is the DUT's own per-program-slot bit, never a host count: a
  // truncated policy/range stream never reaches the RTL commit, so these stay
  // 0 even after every supplied beat was handshaken.
  sim->vme_policy_active = static_cast<uint32_t>(top->vme_policy_active_o);
  sim->vme_ranges_active = static_cast<uint32_t>(top->vme_range_active_o);
  // Collision is sticky until the next Task start, so sampling it here (after
  // the edge) also catches a second successful snapshot latched by this tick.
  const bool p3_vme_collision = top->task_flags_collision_o != 0;
  if (vme_result_new) {
    sim->vme_result_seen[vme_result_lane] = true;
    for (uint32_t k = 0; k < 5u; ++k) {
      sim->vme_result_key[vme_result_lane][k] = vme_result_key[k];
    }
    sim->vme_results += 1u;
  }
#endif

  // Retire metadata: the ACTUAL accepting edge ordinal, the DUT's own
  // posedge_count after this edge (a 1-based count of edges since reset).
  for (uint32_t i = 0; i < n_pend; ++i) {
    RingRec& rec = sim->ring[cursor + i];
    if (rec.kind == CN_REC_RETIRE) {
      rec.metadata_value = top->posedge_count;
    }
  }
#if defined(CN_VME_NATIVE)
  // Post-edge snapshot: catches a Task that completed on this very tick's
  // edge (the caller may stop after this tick). Same DUT register, same
  // dedup key as the P1 sample; never a host-derived value.
  vme_post = read_vme_snapshot(top);
  if (sim->vme_attached && vme_post.valid) {
    if (vme_post.ctx_slot >= CN_VME_MAX_RESULT_LANES) {
      vme_post_range_error = true;
    } else {
      const uint32_t lane = static_cast<uint32_t>(vme_post.ctx_slot);
      uint64_t key[5] = {vme_post.ctx_generation, vme_post.program_id,
                         vme_post.program_epoch, vme_post.slot_address,
                         vme_post.program_version};
      bool same = sim->vme_result_seen[lane];
      for (uint32_t k = 0; k < 5u; ++k) {
        if (sim->vme_result_key[lane][k] != key[k]) same = false;
      }
      if (!same) {
        const uint64_t edge = static_cast<uint64_t>(top->posedge_count);
        RingRec& rec = sim->ring[cursor + n_pend];
        rec.slot_id = lane;
        rec.kind = CN_REC_VME_RESULT;
        rec.byte_len = CN_VME_RESULT_BYTES;
        rec.metadata_kind = CN_META_VME_RESULT_EDGE;
        rec.metadata_value = edge;
        write_vme_result_payload(rec.bytes, vme_post, edge);
        n_pend += 1u;
        sim->vme_result_seen[lane] = true;
        for (uint32_t k = 0; k < 5u; ++k) {
          sim->vme_result_key[lane][k] = key[k];
        }
        sim->vme_results += 1u;
      }
    }
  }
#endif
  sim->ring_count += n_pend;
  for (uint32_t i = 0; i < n_pend; ++i) {
    RingRec& rec = sim->ring[cursor + i];
    if (rec.kind == CN_REC_RETIRE) sim->retire_count += 1u;
  }
  uint32_t proto_now = CN_EP_NONE;
#if CN_HAS_NATIVE_PINS
  if ((p1_retire_valid & ~((1u << CN_RETIRE_LANES) - 1u)) != 0u) {
    proto_now = CN_EP_RETIRE_LANE_RANGE;
  }
#if defined(CN_VME_NATIVE)
  if ((vme_result_range_error || vme_post_range_error) &&
      proto_now == CN_EP_NONE) {
    proto_now = CN_EP_VME_RESULT_RANGE;
  }
  if ((p1_vme_collision || p3_vme_collision) && proto_now == CN_EP_NONE) {
    proto_now = CN_EP_VME_SNAPSHOT_COLLISION;
  }
#endif
  const bool p1_prog_tv = ((p1_t2g_valid >> kProgramChannel) & 1u) != 0;
  if (p1_handle_valid != 0u && !p1_prog_tv) {
    // The sideband is contractually held stable alongside a complete
    // PROGRAM_INSTALL_ACK frame; asserting it over an idle channel is never
    // legal and must not be silently ignored.
    proto_now = CN_EP_SIDEBAND_MISMATCH;
  }
#endif

#if CN_HAS_NATIVE_PINS
  if (p1_setup_fire) {
    sim->setup_cursor += 1u;
  }
#endif

  if (p1_bad_t2g_geometry) {
    proto_now = CN_EP_T2G_BEAT_RANGE;  // malformed output geometry outranks
                                       // later checks
  }
  uint32_t err = CN_OK;
  if (p1_g2t_acc[0] && CN_DBG_G2T_WORD0(top) != p1_ctrl_word0 &&
      proto_now == CN_EP_NONE) {
    proto_now = CN_EP_PAYLOAD_READY_MISMATCH;
  }
  for (uint32_t c = 0; c < kChannelCount; ++c) {
    if (p1_g2t_acc[c]) {
      sim->g2t[c].valid = false;
      sim->g2t[c].byte_len = 0;
      sim->g2t_stalled[c] = false;
      sim->accepted += 1;
    } else if (sim->g2t[c].valid) {
      sim->g2t_stalled[c] = true;
    } else {
      sim->g2t_stalled[c] = false;
    }
    if (p1_t2g_acc[c]) sim->accepted += 1;
  }
  if (proto_now != CN_EP_NONE) {
    sim->proto_err = proto_now;
    err = CN_ERR_STATE;
  }

  // Any `top->t2g_valid` asserted at P2 is ONLY a next-tick staged candidate,
  // never committed now.
  sim->staged_after_p3 = popcount5(top->t2g_valid);

  if (top->fatal_code != 0) {
    sim->fatal_code = top->fatal_code;
    sim->drive_frozen = false;
    // The fatal tick's P1-accepted records are committed above and stay
    // collectable: a crash report keeps every partial observation.
    sim->collect_armed = true;
    return CN_ERR_FATAL_DUT;
  }
  if (err != CN_OK) {
    sim->drive_frozen = false;
    sim->collect_armed = true;
    return err;
  }

  sim->ticks += 1;
  sim->drive_frozen = false;
  sim->collect_armed = true;
  return CN_OK;
}

int bp_collect(struct CnSim* sim, const struct CnCollect* out) {
  if (sim == nullptr || out == nullptr) return CN_ERR_ARGS;
  if (!sim->collect_armed) return CN_ERR_STATE;
  const uint32_t needed = serialized_collect_bytes(sim);
  if (out->buf == nullptr) return CN_ERR_ARGS;
  if (out->buf_len < needed)
    return CN_ERR_RANGE;  // never truncate, preserve ring

  const uint32_t count = sim->ring_count;
  std::memcpy(out->buf + 0, &count, 4u);
  std::memcpy(out->buf + 4, &needed, 4u);
  uint32_t cursor = 8u;
  for (uint32_t i = 0; i < count; ++i) {
    const RingRec& r = sim->ring[i];
    std::memcpy(out->buf + cursor, &r.slot_id, 4u);
    std::memcpy(out->buf + cursor + 4u, &r.kind, 4u);
    std::memcpy(out->buf + cursor + 8u, &r.byte_len, 4u);
    std::memcpy(out->buf + cursor + 12u, &r.metadata_kind, 4u);
    std::memcpy(out->buf + cursor + 16u, &r.metadata_value, 8u);
    cursor += 24u;
    if (r.kind != CN_REC_G2T_ACCEPT && r.byte_len > 0) {
      std::memcpy(out->buf + cursor, r.bytes, r.byte_len);
      cursor += r.byte_len;
    }
    sim->returned += 1;
  }
  sim->ring_count = 0;
  sim->collect_armed = false;
  sim->collects += 1;
  return CN_OK;
}

int bp_status(struct CnSim* sim, struct CnStatus* out) {
  if (sim == nullptr || out == nullptr) return CN_ERR_ARGS;
  uint32_t fatal = sim->fatal_code;
  uint64_t posedges = sim->posedges;
  if (sim->top != nullptr) {
    if (sim->top->fatal_code != 0) fatal = sim->top->fatal_code;
    posedges = sim->top->posedge_count;
  }
  out->abi_version = CN_ABI_VERSION;
  out->fatal_code = fatal;
  out->proto_err = sim->proto_err;
  out->message_seq_gap_seen = sim->seq_gap_seen;
  out->accepted_but_unreturned_credit = static_cast<uint32_t>(sim->ring_count);
  out->setup_committed = sim->setup_cursor;
  out->setup_total = sim->cfg.setup_count;
  out->reserved = 0;
  out->tick_count = sim->ticks;
  out->posedge_count = posedges;
  out->drive_count = sim->drives;
  out->collect_count = sim->collects;
  out->accepted_beats = sim->accepted;
  out->returned_beats = sim->returned;
  out->staged_pending = sim->staged_after_p3;
  out->retire_records = sim->retire_count;
  return CN_OK;
}

uint32_t bp_vme_abi_info(uint8_t out_hash[129]) {
  if (out_hash != nullptr) {
    std::memcpy(out_hash, kAbiHash128, 129u);
  }
#if defined(CN_VME_NATIVE)
  return CN_VME_ABI_VERSION;
#else
  return 0u;
#endif
}

int bp_vme_attach(struct CnSim* sim, const struct CnVmeSetup* setups,
                  uint32_t count) {
  if (sim == nullptr) return CN_ERR_ARGS;
  if (count > 0u && setups == nullptr) return CN_ERR_ARGS;
  if (count > CN_MAX_SETUPS) return CN_ERR_ARGS;
  if (sim->ticks != 0u || sim->posedges != 0u) return CN_ERR_STATE;
#if !defined(CN_VME_NATIVE)
  (void)setups;
  (void)count;
  return CN_ERR_ABI;  // capability 0: the v2-only library has no carriers
#else
  if (sim->vme_attached) return CN_ERR_STATE;
  uint32_t v2_index[CN_MAX_SETUPS]{};
  // Validate everything before mutating the session: a rejected attach leaves
  // the v2 session untouched.
  for (uint32_t i = 0; i < count; ++i) {
    const CnVmeSetup& v = setups[i];
    if (v.abi_version != CN_VME_ABI_VERSION || v.reserved0 != 0u) {
      return CN_ERR_ARGS;
    }
    if (v.policy_words == nullptr || v.policy_word_count == 0u ||
        v.policy_word_count > CN_VME_MAX_POLICY_WORDS) {
      return CN_ERR_ARGS;
    }
    if (v.asm_ranges == nullptr || v.asm_range_count == 0u ||
        v.asm_range_count > CN_VME_MAX_ASM_RANGES) {
      return CN_ERR_ARGS;
    }
    // The carrier is bound to an ALREADY-counted v2 trusted setup on the full
    // five-tuple plus the verified placement/digest/entry.
    int match = -1;
    for (uint32_t j = 0; j < sim->cfg.setup_count; ++j) {
      const CnProgramSetup& s = sim->setups[j];
      if (s.program_id == v.program_id && s.version == v.version &&
          s.program_epoch == v.program_epoch &&
          s.slot_address == v.slot_address &&
          std::memcmp(s.package_hash, v.package_hash, 32u) == 0) {
        match = static_cast<int>(j);
        break;
      }
    }
    if (match < 0) return CN_ERR_ABI;
    const CnProgramSetup& s = sim->setups[match];
    if (s.text_base != v.text_base || s.text_bytes != v.text_bytes ||
        s.entry_pc != v.entry_pc ||
        std::memcmp(s.text_sha256, v.text_sha256, 32u) != 0) {
      return CN_ERR_ABI;
    }
    for (uint32_t j = 0; j < i; ++j) {
      if (setups[j].program_id == v.program_id &&
          setups[j].version == v.version &&
          setups[j].program_epoch == v.program_epoch &&
          setups[j].slot_address == v.slot_address &&
          std::memcmp(setups[j].package_hash, v.package_hash, 32u) == 0) {
        return CN_ERR_ARGS;
      }
    }
    uint64_t prev_end = 0u;
    for (uint32_t r = 0; r < v.asm_range_count; ++r) {
      const CnVmeRange& range = v.asm_ranges[r];
      if (range.begin >= range.end || range.end > v.text_bytes ||
          range.begin < prev_end || (range.begin & 3u) != 0u ||
          (range.end & 3u) != 0u) {
        return CN_ERR_ARGS;  // text-relative, 4-byte aligned, ordered, disjoint
      }
      prev_end = range.end;
    }
    v2_index[i] = static_cast<uint32_t>(match);
  }
  for (uint32_t i = 0; i < count; ++i) {
    const CnVmeSetup& v = setups[i];
    std::memcpy(sim->vme_policy_words[i], v.policy_words,
                v.policy_word_count * sizeof(uint64_t));
    std::memcpy(sim->vme_ranges[i], v.asm_ranges,
                v.asm_range_count * sizeof(CnVmeRange));
    sim->vme_setups[i] = v;  // scalars + identity bytes
    sim->vme_setups[i].policy_words = sim->vme_policy_words[i];
    sim->vme_setups[i].asm_ranges = sim->vme_ranges[i];
    sim->vme_v2_index[i] = v2_index[i];
  }
  sim->vme_setup_count = count;
  sim->vme_policy_stream = CN_MAX_SETUPS;
  sim->vme_range_stream = CN_MAX_SETUPS;
  sim->vme_attached = true;
  return CN_OK;
#endif
}

int bp_vme_status(struct CnSim* sim, struct CnVmeStatus* out) {
  if (sim == nullptr || out == nullptr) return CN_ERR_ARGS;
  std::memset(out, 0, sizeof(*out));
  out->abi_version = CN_VME_ABI_VERSION;
#if defined(CN_VME_NATIVE)
  out->capability = CN_VME_CAPABILITY;
  out->setup_total = sim->cfg.setup_count;
  out->setup_attached = sim->vme_setup_count;
  out->policy_streams_complete = sim->vme_policy_streams_complete;
  out->range_streams_complete = sim->vme_range_streams_complete;
  out->policy_active = sim->vme_policy_active;
  out->ranges_active = sim->vme_ranges_active;
  out->results_observed = sim->vme_results;
  out->policy_words_handshaken = sim->vme_policy_words_handshaken;
  out->range_beats_handshaken = sim->vme_range_beats_handshaken;
  out->tick_count = sim->ticks;
#endif
  return CN_OK;
}

void bp_destroy(struct CnSim* sim) {
  if (sim == nullptr) return;
#if defined(CN041_PROBE)
  cn041_probe_close(sim);
#endif
  delete sim->top;
  delete sim->ctx;
  delete[] sim->ring;
  delete sim;
}

}  // extern "C"
