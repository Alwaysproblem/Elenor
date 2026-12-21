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
#include <string_view>

#include "cn_cu.h"
#include "cn_sha256.h"
#if defined(CN_CU_MULTI)
#include "cn_cu_multi_transport.h"
#elif defined(CN_CU_NATIVE)
#include "cn_cu_table.h"
#endif
#ifdef CN_CU_R5_STAGE
#include "cn_r5_stage.h"
#include "cu_exec_bind_check.h"
#endif
#ifdef CN_CU_V4_STAGE
#include "cn_v4_stage.h"
#include "cu_exec_v4_check.h"
#endif
#if defined(CN_CU_EXEC_N1)
// Dedicated execution providers share the host records and P0 transport.
// Only the matching shadow reader and projection identity may be selected.
#if !defined(CN_VME_NATIVE) || !defined(CN_CU_NATIVE)
#error \
    "CN_CU_EXEC_N1 requires CN_VME_NATIVE (carriers) and CN_CU_NATIVE (v1 receiver guards)"
#endif
#include <new>

#include "cn_messages.h"
#include "cu_exec_bind_check.h"
#if defined(CN_CU_R5_EXEC) && defined(CN_CU_V4_EXEC)
#error "CN_CU_R5_EXEC and CN_CU_V4_EXEC are mutually exclusive"
#endif
#if defined(CN_CU_R5_EXEC)
#if !defined(CN_CU_R5_STAGE) || !defined(CN_CU_INSTANCES)
#error "CN_CU_R5_EXEC requires CN_CU_R5_STAGE and CN_CU_INSTANCES"
#endif
#include "cu_exec_n1_candidate.h"
static_assert(CN_CU_INSTANCES >= 1 && CN_CU_INSTANCES <= 4 &&
              CN_CU_VME_INSTANCES == CN_CU_INSTANCES &&
              CN_CU_CONTEXT_COUNT == 2u);
#elif defined(CN_CU_V4_EXEC)
#if !defined(CN_CU_V4_STAGE) || !defined(CN_CU_INSTANCES)
#error "CN_CU_V4_EXEC requires CN_CU_V4_STAGE and CN_CU_INSTANCES"
#endif
#include "cu_exec_n1_candidate.h"
static_assert(CN_CU_INSTANCES >= 1 && CN_CU_INSTANCES <= 4 &&
              CN_CU_VME_INSTANCES == CN_CU_INSTANCES &&
              CN_CU_CONTEXT_COUNT == 2u);
#elif defined(CN_CU_MULTI)
#include "cu_exec_multi_store.h"
static_assert(CN_CU_INSTANCES == cu_exec_multi::kInstances &&
              CN_CU_VME_INSTANCES == cu_exec_multi::kInstances &&
              CN_CU_CONTEXT_COUNT == cu_exec_multi::kContexts);
using CuExecTables = cu_exec_multi::ShadowTables;
#else
#include "cn_cu_exec_n1_table.h"
#include "cu_exec_n1_store.h"
using CuExecTables = cu_exec_n1::ShadowTables;
#endif
#endif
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
#if defined(CN_CU_NATIVE) && !defined(CN_TILE_SCALAR_TOP)
#error \
    "CN_CU_NATIVE requires CN_TILE_SCALAR_TOP (production oneTile negotiation receiver)"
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

// One Context's DUT snapshot at its completion edge.
struct VmeSnapshot {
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

VmeSnapshot read_vme_snapshot(const CnModel* top, uint32_t lane) {
  VmeSnapshot s;
  s.vme_valid = ((top->task_flags_vme_valid_o >> lane) & 1u) != 0;
  s.ctx_slot = lane;
  s.ctx_generation = top->task_flags_ctx_generation_o[lane];
  s.program_id = top->task_flags_program_id_o[lane];
  s.program_version = top->task_flags_program_version_o[lane];
  s.program_epoch = top->task_flags_program_epoch_o[lane];
  s.slot_address = top->task_flags_slot_address_o[lane];
  s.vme_flags = top->task_flags_vme_fflags_o[lane];
  s.rvv_flags = top->task_flags_rvv_fflags_o[lane];
  s.task_valid = ((top->task_flags_task_valid_o >> lane) & 1u) != 0;
  if (s.task_valid) {
    s.task[0] = top->task_flags_task_launch_generation_o[lane];
    s.task[1] = top->task_flags_task_root_launch_generation_o[lane];
    s.task[2] = top->task_flags_task_dispatch_ordinal_o[lane];
    s.task[3] = top->task_flags_task_task_id_o[lane];
    s.task[4] = top->task_flags_task_context_handle_o[lane];
  }
  return s;
}

void write_vme_result_payload(uint8_t out[CN_VME_RESULT_BYTES],
                              const VmeSnapshot& s, uint64_t edge) {
  uint32_t w[CN_VME_RESULT_WORDS] = {};
  auto put64 = [&w](uint32_t at, uint64_t v) { std::memcpy(&w[at], &v, 8u); };
  w[0] = static_cast<uint32_t>(s.ctx_slot);
  w[1] = static_cast<uint32_t>(s.ctx_generation);
  w[2] = 1u;  // emitted only on this lane's DUT task_flags_valid_o strobe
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
#if defined(CN_CU_R5_EXEC)
  FILE* r5_entry = nullptr;
  bool r5_entry_err = false;
  uint64_t r5_entry_records = 0;
#elif defined(CN_CU_V4_EXEC)
  FILE* v4_entry = nullptr;
  bool v4_entry_err = false;
  uint64_t v4_entry_records = 0;
#endif
#if defined(CN_VME_NATIVE)
  FILE* vme_region = nullptr;
  bool vme_region_err = false;
  uint64_t vme_region_records = 0;
  uint8_t prev_final_store_vis = 0;
  uint8_t prev_mv_out_ready = 0;
  bool inst_state_init = false;
  uint8_t prev_inst_busy = 0;
  uint8_t prev_inst_owner = 0;
  uint64_t prev_inst_region_id = 0;
#endif
  uint64_t prev_pool_version = 0;
  bool ledger_baseline_written = false;
  bool first_issue_done[4]{};
  // C041 T-11: the issue-resource gate is enabled (CN041_ISSUE_READY_JITTER_*
  // set); the dense issue_edge record then carries the opt-in `t11` object.
  bool t11 = false;
  bool banked_register = false;
};

struct CnRvvFaluSlotMeta {
  bool valid = false;
  uint16_t ctx_gen = 0;
  uint32_t op_seq = 0;
  uint8_t uop_idx = 0;
  uint8_t uop_type = 0;
};

struct CnRvvServiceProbeState {
  FILE* file = nullptr;
  bool err = false;
  uint64_t records = 0;
  uint32_t dp_lanes = 0;
  uint32_t rs_lanes = 0;
  // AT-06 passive per-uop FALU identity sidecar (rvv_falu_uop.jsonl).
  FILE* uop_file = nullptr;
  bool uop_err = false;
  uint64_t uop_records = 0;
  uint32_t vlenb = 0;
  CnRvvFaluSlotMeta slot_meta[4][32]{};
  // T037: an explicitly requested, dense pre-edge stream.
  FILE* supply_file = nullptr;
  bool supply_err = false;
  uint64_t supply_records = 0;
};
#endif

// Defined at global scope to match `struct CnSim` forward declaration in
// `cn_abi.h`.
#if defined(CN_CU_EXEC_N1)
struct CuEdgeCapture;
#if defined(CN_CU_V4_EXEC)
struct CuV4ProbeState;
#endif
#endif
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
  bool setup_requires_vme[CN_MAX_SETUPS]{};
  bool vme_attached = false;
  uint64_t vme_policy_words_handshaken = 0;
  uint64_t vme_range_beats_handshaken = 0;
  uint32_t vme_policy_streams_complete = 0;
  uint32_t vme_range_streams_complete = 0;
  uint32_t vme_policy_active = 0;
  uint32_t vme_ranges_active = 0;
  uint32_t vme_results = 0;
#if defined(CN_CU_NATIVE)
  // ---- CN_CU_NATIVE extension state (independent of the v2 layout) ----
  // Both tables exist only after fully validated atomic commits: rejects
  // never write here (zero functional side effect), and the reject
  // bookkeeping below is diagnostics, never negotiation state.
  CnCuBoundCommit cu_commits[CN_CU_MAX_COMMITMENTS]{};
  uint32_t cu_commit_count = 0;
  bool cu_commits_bound = false;
  CnCuCommitted cu_committed[CN_CU_MAX_ENVELOPES]{};
  uint32_t cu_committed_count = 0;
  bool cu_attached = false;
  uint32_t cu_attach_calls = 0;
  uint32_t cu_bind_calls = 0;
  uint32_t cu_reject_count = 0;
  uint32_t cu_last_reject = CN_CU_REJ_NONE;
  bool cu_transport_only = false;
#ifdef CN_CU_R5_STAGE
  unsigned r5_target = 0;  // target being staged, NOT the physical VME count
  CnR5Pin r5_pin[2]{};
  uint8_t r5_table[2][CN_R5_TABLE_MAX]{};
#endif
#ifdef CN_CU_V4_STAGE
  unsigned v4_target = 0;  // target being staged, NOT the physical VME count
  CnV4Pin v4_pin[2]{};
  uint8_t v4_table[2][CN_V4_TABLE_MAX]{};
  uint32_t v4_last_reject = CN_V4_REJ_NONE;
#endif
#if defined(CN_CU_EXEC_N1)
  // ---- CN_CU_EXEC_N1 extension state (dedicated exec sessions only) ----
  // exec_session is set ONLY by bp_cu_exec_bind_v1's dedicated construction,
  // before the handle escapes; no session ever transitions in either
  // direction. The shadow tables hold the deep-copied A/B streams.
  bool exec_session = false;
#if defined(CN_CU_R5_EXEC)
  CnCuBoundCommit exec_r5_commits[2]{};
  CnR5Pin exec_r5_pin[2]{};
  uint8_t exec_r5_table[2][CN_R5_TABLE_MAX]{};
  bool exec_r5_bound = false;
  bool exec_r5_attached = false;
  uint32_t exec_table_hold_slot = 2;
  uint32_t exec_table_hold_rem = 0;
  uint32_t exec_bad_gen_hold = 0;
#elif defined(CN_CU_V4_EXEC)
  CnCuBoundCommit exec_v4_commits[2]{};
  CnV4Pin exec_v4_pin[2]{};
  uint8_t exec_v4_table[2][CN_V4_TABLE_MAX]{};
  bool exec_v4_bound = false;
  bool exec_v4_attached = false;
  uint32_t exec_table_hold_slot = 2;
  uint32_t exec_table_hold_rem = 0;
  uint32_t exec_bad_gen_hold = 0;
  CnV4LastUseReceiptV1 v4_lu_ring[8]{};
  uint32_t v4_lu_head = 0;
  uint32_t v4_lu_count = 0;
  uint32_t v4_lu_hold_rem = 0;
  bool v4_inv_epoch_seen = false;
  uint64_t v4_last_inv_run_gen = 0;
#else
  CuExecTables exec_tables{};
#endif
  uint32_t exec_v2_index[2] = {};  // geometry slot -> counted v2 setup index
  uint32_t exec_table_stream = 2;  // locked stream; 2 = none
  uint32_t exec_table_cursor[2] = {};
  uint64_t exec_table_words_fired = 0;
  CuEdgeCapture* cu_capture = nullptr;  // absent in normal runs
#if defined(CN_CU_V4_EXEC)
  CuV4ProbeState* v4_probe = nullptr;  // V4 §6 side-streams, absent in normal runs
#endif
#if defined(CN_CU_MULTI)
  bool cu_closure_pending = false;
#endif
#endif
#endif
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
  CnRvvServiceProbeState rvv_service{};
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
namespace {
void cn041_probe_close(CnSim* sim);
bool cn_rvv_service_open(CnSim* sim, const char* dir);
void cn_rvv_service_write_header(CnSim* sim);
void cn_rvv_service_close(CnSim* sim);
}  // namespace
#include "cn041_probe.inc"
#include "cn_rvv_service_probe.inc"
#endif
#if defined(CN_CU_NATIVE)
struct CuRejectInfo {
  uint32_t reason;
  int rc;
};
#endif
#if defined(CN_CU_EXEC_N1)
// Host entry points shared by the execution variants.
extern "C" {
static uint32_t cu_ld32(const uint8_t* p);
static int stage_drive_batch(CnSim* sim, const CnIoVec* vec);
#if defined(CN_CU_R5_EXEC) || defined(CN_CU_V4_EXEC)
static CuRejectInfo cu_validate_envelopes(
    const CnProgramSetup* setups, uint32_t setup_count,
    const CnCuBoundCommit* bound_commits, uint32_t bound_commit_count,
    uint32_t expected_abi_version, uint32_t envelope_struct_bytes,
    const CnCuEnvelope* envelopes, uint32_t count, bool ordered_slots,
    CnCuCommitted* parsed_out);
#endif
#if defined(CN_CU_R5_EXEC)
static CuRejectInfo cu_validate_commits(const CnProgramSetup* setups,
                                        uint32_t setup_count,
                                        uint32_t expected_abi_version,
                                        uint32_t commit_struct_bytes,
                                        const CnCuTrustedCommit* commits,
                                        uint32_t count, bool r5,
                                        CnCuBoundCommit* parsed_out);
static int cu_r5_validate_pins(const CnProgramSetup* setups,
                               const CnCuTrustedCommit* commits,
                               const CnR5Pin* pins, uint32_t count,
                               uint32_t version, unsigned instances);
static int cu_r5_validate_tables(const CnR5Pin* pins, const CnR5Upload* rows,
                                 uint32_t count, uint32_t version,
                                 unsigned instances, bool exec_only,
                                 uint8_t staging_tables[2][CN_R5_TABLE_MAX],
                                 CnCuEnvelope* envelopes_out);
#elif defined(CN_CU_V4_EXEC)
static CuRejectInfo cu_validate_commits_v(const CnProgramSetup* setups,
                                          uint32_t setup_count,
                                          uint32_t expected_abi_version,
                                          uint32_t commit_struct_bytes,
                                          const CnCuTrustedCommit* commits,
                                          uint32_t count,
                                          uint32_t expected_policy_version,
                                          CnCuBoundCommit* parsed_out);
static int cu_v4_validate_pins(const CnProgramSetup* setups,
                               const CnCuTrustedCommit* commits,
                               const CnV4Pin* pins, uint32_t count,
                               uint32_t version, unsigned instances,
                               uint32_t* out_reason);
static int cu_v4_validate_tables(const CnV4Pin* pins, const CnV4Upload* rows,
                                 uint32_t count, uint32_t version,
                                 unsigned instances, bool exec_only,
                                 uint8_t staging_tables[2][CN_V4_TABLE_MAX],
                                 CnCuEnvelope* envelopes_out,
                                 uint32_t* out_reason);
#endif
}
#include "cn_cu_probe.inc"
#if defined(CN_CU_V4_EXEC)
#include "cn_v4_probe.inc"
#endif
#include "cu_exec_n1_provider.inc"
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
#if defined(CN_VME_NATIVE)
  sim->top->setup_vme_required_i = 0;
#endif
#if defined(CN_CU_V4_EXEC)
  sim->top->cu_v4_sread_hold_i = 0;
  sim->top->cu_v4_swrite_hold_i = 0;
  sim->top->cu_v4_vread_hold_i = 0;
  sim->top->cu_v4_lu_ready_i = 0;
#endif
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

#if defined(CN_CU_NATIVE)
static uint32_t cu_ld32(const uint8_t* p);  // defined in the CU section
#endif

// The v2 P0 staging path, shared verbatim by bp_drive and the exec-qualified
// bp_cu_exec_drive_v1 (which only adds a zero-side-effect pre-scan): freeze
// per-slot inputs into the preallocated channel buffers without eval().
static int stage_drive_batch(CnSim* sim, const struct CnIoVec* vec) {
  if (sim == nullptr || vec == nullptr) return CN_ERR_ARGS;
  if (sim->fatal_code != 0) return CN_ERR_FATAL_DUT;
  if (vec->slot_count > 0 && vec->slots == nullptr) return CN_ERR_ARGS;
#if defined(CN_CU_NATIVE)
  // Transport-only guard (optional, armed via bp_cu_set_transport_only):
  // refuse launch-class CTRL G2T frames BEFORE staging anything. The whole
  // batch is pre-scanned so a refusal has zero side effect even when launch
  // and non-launch beats share one drive. PROGRAM install traffic and every
  // non-launch frame are untouched.
  if (sim->cu_transport_only) {
    for (uint32_t i = 0; i < vec->slot_count; ++i) {
      const struct CnSlot* s = &vec->slots[i];
      const int gidx = find_slot(s->slot_id);
      if (gidx < 0) return CN_ERR_ARGS;
      const CnSlotSpec& gspec = cn_slot_table[gidx];
      if (s->len > 0u && s->bytes == nullptr) return CN_ERR_ARGS;
      if (gspec.channel_index != 0u || gspec.dir_index != 0u || s->len < 8u) {
        continue;  // only CTRL G2T header beats carry a message type
      }
      const uint32_t msg_type = cu_ld32(s->bytes);
      if (msg_type == CN_CU_LAUNCH_TYPE_RUN_BEGIN ||
          msg_type == CN_CU_LAUNCH_TYPE_TASK_PLAN ||
          msg_type == CN_CU_LAUNCH_TYPE_TASK_COMMIT ||
          msg_type == CN_CU_LAUNCH_TYPE_TASK_COMMIT_FINAL) {
        sim->cu_reject_count += 1u;
        sim->cu_last_reject = CN_CU_REJ_TRANSPORT_ONLY;
        return CN_ERR_ARGS;
      }
    }
  }
#endif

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

int bp_drive(struct CnSim* sim, const struct CnIoVec* vec) {
#if defined(CN_CU_EXEC_N1)
  // Bare v2 P0 refuses an exec handle: normal launches in an exec session go
  // through the exec-qualified bp_cu_exec_drive_v1 only.
  if (sim != nullptr && sim->exec_session) return CN_ERR_STATE;
#endif
  return stage_drive_batch(sim, vec);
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
  constexpr uint32_t kResultLanes = sizeof(top->task_flags_program_id_o) /
                                    sizeof(top->task_flags_program_id_o[0]);
  static_assert(kResultLanes <= CN_VME_MAX_RESULT_LANES);
#if defined(CN_CU_EXEC_N1)
  const bool collect_task_flags = sim->vme_attached || sim->exec_session;
#else
  const bool collect_task_flags = sim->vme_attached;
#endif
#if defined(CN_CU_EXEC_N1)
  uint32_t exec_table_slot = 0;
  bool exec_table_valid = false;
#if defined(CN_CU_R5_EXEC) || defined(CN_CU_V4_EXEC)
  bool p1_exec_table_hold = false;
#endif
#endif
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
  // Stable with the trusted setup beat, even before either carrier's first
  // word. Native capability is per library; this requirement is per setup.
  top->setup_vme_required_i =
      setup_incomplete && sim->setup_requires_vme[sim->setup_cursor];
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
#if defined(CN_CU_EXEC_N1)
  // cu_exec_session_i is stable from construction, before the first setup
  // beat; a legacy session in this library holds it deasserted. The A/B
  // table stream offers at most one word per tick and only after that slot's
  // counted setup beat (cu_exec_tables counts a slot from its setup fire).
#if defined(CN_CU_R5_EXEC) || defined(CN_CU_V4_EXEC)
  if (sim->exec_session && sim->exec_bad_gen_hold > 0u &&
      sim->ticks >= sim->exec_bad_gen_hold) {
    top->cu_bad_generation_i = 0;
    top->cu_test_value_i = 0;
  }
#endif
  top->cu_exec_session_i = sim->exec_session ? 1 : 0;
  if (sim->exec_session && cu_exec_attached(sim)) {
    auto is_held = [sim](unsigned s) -> bool {
#if defined(CN_CU_R5_EXEC) || defined(CN_CU_V4_EXEC)
      const uint32_t words = cu_exec_table_words(sim, s);
      return sim->exec_table_hold_rem > 0u && s == sim->exec_table_hold_slot &&
             words > 0u && sim->exec_table_cursor[s] + 1u == words;
#else
      (void)sim;
      (void)s;
      return false;
#endif
    };
    if (sim->exec_table_stream < 2 &&
        (sim->exec_table_cursor[sim->exec_table_stream] >=
             cu_exec_table_words(sim, sim->exec_table_stream) ||
         is_held(sim->exec_table_stream))) {
      sim->exec_table_stream = 2;
    }
    if (sim->exec_table_stream == 2) {
      for (unsigned s = 0; s < 2; ++s) {
        const uint32_t words = cu_exec_table_words(sim, s);
        if (words == 0) continue;  // no table bound
        if (sim->exec_table_cursor[s] >= words) {
          continue;  // fully streamed
        }
        if (sim->exec_v2_index[s] >= sim->setup_cursor) continue;
        if (is_held(s)) continue;
        sim->exec_table_stream = s;
        break;
      }
    }
    if (sim->exec_table_stream < 2) {
      exec_table_slot = sim->exec_table_stream;
      exec_table_valid = true;
      top->cu_table_valid_i = 1;
      top->cu_table_slot_i = exec_table_slot;
      top->cu_table_index_i = sim->exec_table_cursor[exec_table_slot];
      top->cu_table_count_i = cu_exec_table_words(sim, exec_table_slot);
      top->cu_table_word_i64 = cu_exec_table_word(
          sim, exec_table_slot, sim->exec_table_cursor[exec_table_slot]);
    } else {
#if defined(CN_CU_R5_EXEC) || defined(CN_CU_V4_EXEC)
      const unsigned hs = sim->exec_table_hold_slot;
      if (hs < 2 && is_held(hs) && sim->exec_v2_index[hs] < sim->setup_cursor) {
        p1_exec_table_hold = true;
      }
#endif
      cu_exec_clear_table_pins(top);
    }
  } else {
    cu_exec_clear_table_pins(top);
  }
#endif
#if defined(CN_CU_V4_EXEC)
  const bool v4_lu_ready_now =
      sim->exec_session && (sim->v4_lu_count < 8u) && (sim->v4_lu_hold_rem == 0u);
  top->cu_v4_lu_ready_i = v4_lu_ready_now ? 1u : 0u;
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
#if defined(CN_CU_V4_EXEC)
  const bool p1_lu_fire =
      v4_lu_ready_now && (top->cu_v4_lu_valid_o != 0u);
  const bool p1_lu_held =
      sim->exec_session && (top->cu_v4_lu_valid_o != 0u) && (sim->v4_lu_hold_rem > 0u);
  CnV4LastUseReceiptV1 p1_lu_rec{};
  if (p1_lu_fire) {
    p1_lu_rec.schema_version = top->cu_v4_lu_schema_ver_o;
    p1_lu_rec.launch_generation = top->cu_v4_lu_launch_gen_o;
    p1_lu_rec.root_launch_generation = top->cu_v4_lu_root_launch_gen_o;
    p1_lu_rec.dispatch_ordinal = top->cu_v4_lu_dispatch_ord_o;
    p1_lu_rec.task_id = top->cu_v4_lu_task_id_o;
    p1_lu_rec.context_handle = top->cu_v4_lu_ctx_handle_o;
    p1_lu_rec.tile_id = top->cu_v4_lu_tile_id_o;
    p1_lu_rec.ctx_slot = top->cu_v4_lu_ctx_slot_o;
    p1_lu_rec.ctx_generation = top->cu_v4_lu_ctx_gen_o;
    p1_lu_rec.program_epoch = top->cu_v4_lu_prog_epoch_o;
    p1_lu_rec.frame_generation = top->cu_v4_lu_frame_gen_o;
    p1_lu_rec.phase_generation = top->cu_v4_lu_phase_gen_o;
    p1_lu_rec.ticket_key = top->cu_v4_lu_ticket_key_o;
    p1_lu_rec.release_seq = top->cu_v4_lu_release_seq_o;
    p1_lu_rec.granted_pairs = top->cu_v4_lu_granted_pairs_o;
    p1_lu_rec.released_pairs = top->cu_v4_lu_released_pairs_o;
    p1_lu_rec.released_terminal_credits = top->cu_v4_lu_released_terms_o;
    p1_lu_rec.edge_ordinal = 0u;
  }
#endif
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
#if defined(CN_CU_EXEC_N1)
  const bool p1_exec_table_fire =
      exec_table_valid && (top->cu_table_ready_o != 0u);
#endif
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
  // Any subset of the native Contexts may close on this edge. Refuse before
  // clocking unless their whole set of post-edge records will fit.
  if (collect_task_flags) n_records += kResultLanes;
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
#if defined(CN_CU_V4_EXEC)
        // V4-16: On real T2G CTRL RESET_PHASE_ACK(phase=4 INVALIDATE_RESIDENCY)
        // for a new run_generation, advance sim->setups[j].program_epoch += 1
        // strictly for physical slots whose bit is set in top->cu_v4_inv_epoch_mask_o.
        if (sim->exec_session && c == 0u && mtype == 37u && p1_t2g_len[c] >= 64u) {
          uint64_t rphase = 0;
          uint64_t rgen = 0;
          std::memcpy(&rphase, rec.bytes + 32u, 8u);
          std::memcpy(&rgen, rec.bytes + 40u, 8u);
          if (rphase == 4u &&
              (!sim->v4_inv_epoch_seen || rgen > sim->v4_last_inv_run_gen)) {
            const uint32_t mask = static_cast<uint32_t>(top->cu_v4_inv_epoch_mask_o);
            for (uint32_t j = 0; j < sim->cfg.setup_count; ++j) {
              const uint32_t slot =
                  static_cast<uint32_t>(sim->setups[j].slot_address / CN_SETUP_SLOT_BYTES);
              if (slot < 32u && ((mask >> slot) & 1u) != 0u) {
                sim->setups[j].program_epoch += 1u;
              }
            }
            sim->v4_inv_epoch_seen = true;
            sim->v4_last_inv_run_gen = rgen;
          }
        }
#endif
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
#if defined(CN041_PROBE)
  // C041 passive verification probe: read-only sample of real model state at
  // this exact P1 pre-edge point (the same instant the ABI samples the
  // retire lanes). Never advances the clock, never writes DUT state.
  cn041_probe_tick(sim);
  cn_rvv_service_tick(sim);
#endif
#if defined(CN_CU_EXEC_N1)
  cu_capture_tick(sim);
#if defined(CN_CU_V4_EXEC)
  cu_v4_probe_tick(sim);
#endif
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
#if defined(CN_CU_EXEC_N1)
  // The table cursor advances only on the DUT's own P1 valid&&ready fire.
  if (p1_exec_table_fire) {
    sim->exec_table_cursor[exec_table_slot] += 1u;
    sim->exec_table_words_fired += 1u;
    if (sim->exec_table_cursor[exec_table_slot] >=
        cu_exec_table_words(sim, exec_table_slot)) {
      sim->exec_table_stream = 2;  // release the lock only here
    }
  }
#if defined(CN_CU_R5_EXEC) || defined(CN_CU_V4_EXEC)
  if (p1_exec_table_hold && sim->exec_table_hold_rem > 0u) {
    sim->exec_table_hold_rem -= 1u;
  }
#endif
#if defined(CN_CU_V4_EXEC)
  if (p1_lu_held && sim->v4_lu_hold_rem > 0u) {
    sim->v4_lu_hold_rem -= 1u;
  }
  if (p1_lu_fire && sim->v4_lu_count < 8u) {
    p1_lu_rec.edge_ordinal = static_cast<uint64_t>(top->posedge_count);
    const uint32_t tail = (sim->v4_lu_head + sim->v4_lu_count) & 7u;
    sim->v4_lu_ring[tail] = p1_lu_rec;
    sim->v4_lu_count += 1u;
  }
#endif
#endif
  // Activation is the DUT's own per-program-slot bit, never a host count: a
  // truncated policy/range stream never reaches the RTL commit, so these stay
  // 0 even after every supplied beat was handshaken.
  sim->vme_policy_active = static_cast<uint32_t>(top->vme_policy_active_o);
  sim->vme_ranges_active = static_cast<uint32_t>(top->vme_range_active_o);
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
  // Completion strobes are created by THIS rising edge; a level held in the
  // flags window is not a second event. No host-side identity deduplication.
  const uint32_t result_mask = top->task_flags_valid_o;
  if (collect_task_flags) {
    for (uint32_t lane = 0; lane < kResultLanes; ++lane) {
      if (!(result_mask & (1u << lane))) continue;
      const uint64_t edge = static_cast<uint64_t>(top->posedge_count);
      RingRec& rec = sim->ring[cursor + n_pend++];
      rec.slot_id = lane;
      rec.kind = CN_REC_VME_RESULT;
      rec.byte_len = CN_VME_RESULT_BYTES;
      rec.metadata_kind = CN_META_VME_RESULT_EDGE;
      rec.metadata_value = edge;
      write_vme_result_payload(rec.bytes, read_vme_snapshot(top, lane), edge);
      sim->vme_results += 1u;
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
  if (top->task_flags_collision_o && proto_now == CN_EP_NONE) {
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
#if defined(CN_CU_EXEC_N1)
  if (sim->exec_session) return CN_ERR_STATE;  // carriers refuse exec handles
#endif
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
    sim->setup_requires_vme[v2_index[i]] = true;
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

// ===========================================================================
// CN CU capability/setup negotiation extension (cn_cu.h; T002 transport
// receiver v1). Staging only: nothing here launches a DUT program, the
// pending UCE execution class fails closed before any digest or identity
// work, and trust NEVER originates in the envelope packet: target and policy
// digests are only ever COMPARED against the separately bound, Loader-side
// commitment table (bp_cu_bind_commits), whose entries are themselves pinned
// to setups bp_begin already counted. Every reject leaves the session
// functionally untouched.
// ===========================================================================

#if defined(CN_CU_NATIVE)
// Receiver-internal parse helpers (unused, and not compiled, in v2-only
// builds: the extension entry points below fail closed there).
static uint16_t cu_ld16(const uint8_t* p) {
  return static_cast<uint16_t>(static_cast<uint16_t>(p[0]) |
                               (static_cast<uint16_t>(p[1]) << 8));
}

static uint32_t cu_ld32(const uint8_t* p) {
  return static_cast<uint32_t>(p[0]) | (static_cast<uint32_t>(p[1]) << 8) |
         (static_cast<uint32_t>(p[2]) << 16) |
         (static_cast<uint32_t>(p[3]) << 24);
}

static uint64_t cu_ld64(const uint8_t* p) {
  return static_cast<uint64_t>(cu_ld32(p)) |
         (static_cast<uint64_t>(cu_ld32(p + 4)) << 32);
}

static int cu_hex_nibble(char c) {
  if (c >= '0' && c <= '9') return c - '0';
  if (c >= 'a' && c <= 'f') return c - 'a' + 10;
  if (c >= 'A' && c <= 'F') return c - 'A' + 10;
  return -1;
}

static bool cu_hex_to_bytes(const char* hex, uint32_t hex_chars, uint8_t* out) {
  for (uint32_t i = 0; i < hex_chars; i += 2u) {
    const int hi = cu_hex_nibble(hex[i]);
    const int lo = cu_hex_nibble(hex[i + 1u]);
    if (hi < 0 || lo < 0) return false;
    out[i / 2u] = static_cast<uint8_t>((hi << 4) | lo);
  }
  return true;
}

#endif  // CN_CU_NATIVE

// Passive slot-fact readback for the CU status: the REAL Tile top's
// install_service is_ready/is_resident/is_slot_valid bits and program_bridge
// ident_* registers decide whether a committed envelope's setup identity is
// "same resident text and ready slot". Never a host counter; never a write.
#if defined(CN_CU_NATIVE) && defined(CN041_PROBE)
static void cu_read_slot_facts(const CnSim* sim, CnCuCommitted* c) {
  const auto* root = sim->top->rootp;
  for (uint32_t s = 0; s < CN_CU_PROG_SLOTS; ++s) {
    if (((root->coral_tile_scalar_top__DOT__u_prog_bridge__DOT__ident_valid >>
          s) &
         1u) == 0u) {
      continue;
    }
    if (((root->coral_tile_scalar_top__DOT__is_slot_valid >> s) & 1u) == 0u) {
      continue;
    }
    const auto& pid =
        root->coral_tile_scalar_top__DOT__u_prog_bridge__DOT__ident_pid[s];
    const auto& ver =
        root->coral_tile_scalar_top__DOT__u_prog_bridge__DOT__ident_ver[s];
    const auto& epoch =
        root->coral_tile_scalar_top__DOT__u_prog_bridge__DOT__ident_epoch[s];
    const auto& addr =
        root->coral_tile_scalar_top__DOT__u_prog_bridge__DOT__ident_addr[s];
    if (pid != c->program_id || ver != c->program_version ||
        epoch != c->program_epoch || addr != c->slot_address) {
      continue;
    }
    // ident_hash is the resident program's package hash: 256 bits, byte i at
    // bit [8i +: 8] (the same little-endian word packing the setup pins use).
    const auto& hash =
        root->coral_tile_scalar_top__DOT__u_prog_bridge__DOT__ident_hash[s];
    bool hash_ok = true;
    for (uint32_t w = 0; w < 8u && hash_ok; ++w) {
      const uint32_t exp =
          static_cast<uint32_t>(c->package_hash[w * 4u]) |
          (static_cast<uint32_t>(c->package_hash[w * 4u + 1u]) << 8) |
          (static_cast<uint32_t>(c->package_hash[w * 4u + 2u]) << 16) |
          (static_cast<uint32_t>(c->package_hash[w * 4u + 3u]) << 24);
      if (hash[w] != exp) hash_ok = false;
    }
    if (!hash_ok) continue;
    c->slot_identity_match = 1u;
    if ((root->coral_tile_scalar_top__DOT__is_resident >> s) & 1u) {
      c->slot_resident = 1u;
    }
    if ((root->coral_tile_scalar_top__DOT__is_ready >> s) & 1u) {
      c->slot_ready = 1u;
    }
    if (c->slot_resident != 0u && c->slot_ready != 0u) break;
  }
  c->envelope_active =
      (c->slot_identity_match && c->slot_resident && c->slot_ready) ? 1u : 0u;
}
#endif
int bp_cu_caps(uint32_t expected_abi_version, struct CnCuCaps* out_caps,
               uint32_t out_caps_bytes, uint8_t* out_hash,
               uint32_t out_hash_bytes, uint32_t* out_version) {
  if (out_version == nullptr) return CN_ERR_ARGS;
  // Version+size discipline: on ANY disagreement below, nothing is written —
  // including *out_version (the caller's canary must observe it untouched).
  if (expected_abi_version != CN_CU_ABI_VERSION) return CN_ERR_ABI;
  if (out_caps != nullptr && out_caps_bytes < sizeof(struct CnCuCaps)) {
    return CN_ERR_RANGE;
  }
  if (out_hash != nullptr && out_hash_bytes < 129u) {
    return CN_ERR_RANGE;
  }
  if (out_caps == nullptr && out_hash == nullptr && out_caps_bytes == 0u &&
      out_hash_bytes == 0u) {
    // version-only probe: allowed, nothing else to write
  }
#if defined(CN_CU_NATIVE)
  // CU identity = sha256(cn_protocol_v1.yaml) ++ sha256(cu_setup_v1.json):
  // the sealed v2 protocol identity extended by this contract's digest, both
  // from build-time generated tables (never runtime self-report).
  if (out_hash != nullptr) {
    std::memcpy(out_hash, kAbiHash128, 64u);
    std::memcpy(out_hash + 64u, kCuContractSha256, 65u);
  }
  if (out_caps != nullptr) {
    std::memset(out_caps, 0, sizeof(*out_caps));
    out_caps->abi_version = CN_CU_ABI_VERSION;
    out_caps->capability = CN_CU_CAPABILITY;
    out_caps->session_abi_version = CN_ABI_VERSION;
#if defined(CN_VME_NATIVE)
    out_caps->vme_ext_version = CN_VME_ABI_VERSION;
#endif
    out_caps->cu_transport_version = 1u;
    out_caps->cu_execute_grant = 0u;  // receiver v1 grants no execution
    out_caps->tile_count = 1u;
    out_caps->context_count = CN_CU_CONTEXT_COUNT;
    out_caps->physical_instance_count = CN_CU_VME_INSTANCES;
    out_caps->supported_entry_class_mask = CN_CU_CLASS_SUPPORTED_MASK;
    out_caps->max_envelopes = CN_CU_MAX_ENVELOPES;
    out_caps->envelope_max_bytes = CN_CU_ENVELOPE_MAX_BYTES;
    std::strncpy(out_caps->numeric_profile_id, CN_CU_NUMERIC_PROFILE_ID,
                 sizeof(out_caps->numeric_profile_id) - 1u);
    std::memcpy(out_caps->provider_caps_sha256, kCuProviderCapsSha256, 32u);
    if (!cu_hex_to_bytes(kCuContractSha256, 64u, out_caps->contract_sha256)) {
      return CN_ERR_ABI;  // generated table corrupt: fail closed
    }
  }
  *out_version = CN_CU_ABI_VERSION;
  return CN_OK;
#else
  // Not compiled in: capability 0 and the base v2 identity only. A caller
  // MUST treat version 0 as "no CU authority" and never trust the hash.
  if (out_hash != nullptr) {
    std::memcpy(out_hash, kAbiHash128, 129u);
  }
  if (out_caps != nullptr) {
    std::memset(out_caps, 0, sizeof(*out_caps));
    out_caps->abi_version = CN_CU_ABI_VERSION;
    out_caps->session_abi_version = CN_ABI_VERSION;
  }
  *out_version = 0u;
  return CN_OK;
#endif
}

#if defined(CN_CU_NATIVE)
// Does this commit identity equal this counted v2 trusted setup on the FULL
// set (id, version, package_hash, epoch=generation, slot)?
static bool cu_commit_matches_setup(const CnCuTrustedCommit& c,
                                    const CnProgramSetup& s) {
  return c.program_id == s.program_id && c.program_version == s.version &&
         c.program_epoch == s.program_epoch &&
         c.slot_address == s.slot_address &&
         std::memcmp(c.package_hash, s.package_hash, 32u) == 0;
}

// The trusted Loader supplies compact, sorted JSON. Inspect only the
// top-level version discriminator: a string or nested key is not authority.
// Policy semantics are checked on the typed side and the table independently.
static bool cu_policy_version(const CnCuTrustedCommit& c,
                              uint32_t expected_version) {
  std::string_view body(reinterpret_cast<const char*>(c.policy_json),
                        c.policy_bytes);
  if (body.empty() || body.front() != '{' || body.back() != '}') return false;
  unsigned depth = 0;
  bool found = false;
  for (size_t i = 0; i < body.size(); ++i) {
    const char ch = body[i];
    if (ch == '{' || ch == '[') {
      ++depth;
    } else if (ch == '}' || ch == ']') {
      if (!depth || (--depth == 0 && i + 1 != body.size())) return false;
    } else if (ch == '"') {
      const auto start = i;
      for (++i; i < body.size() && body[i] != '"'; ++i)
        if (body[i] == '\\') ++i;
      if (i >= body.size()) return false;
      if (depth != 1 || i + 1 == body.size() || body[i + 1] != ':' ||
          body.substr(start, i - start + 1) != "\"schema\"")
        continue;
      if (found) return false;
      found = true;
      const auto value = body.substr(i + 2);
      constexpr std::string_view prefix = "\"cn_cu_setup_policy/v";
      if (value.size() < prefix.size() + 3 ||
          value.substr(0, prefix.size()) != prefix ||
          value[prefix.size() + 1] != '"' || value[prefix.size() + 2] != ',')
        return false;
      const char version = value[prefix.size()];
      if (expected_version == 3u) {
        if (version != '3') return false;
      } else if (expected_version == 4u) {
        if (version != '4') return false;
      } else {
        if (version != '1' && version != '2') return false;
      }
    }
  }
  return found && depth == 0;
}
#endif

#if defined(CN_CU_NATIVE)
static CuRejectInfo cu_validate_commits_v(const CnProgramSetup* setups,
                                          uint32_t setup_count,
                                          uint32_t expected_abi_version,
                                          uint32_t commit_struct_bytes,
                                          const CnCuTrustedCommit* commits,
                                          uint32_t count,
                                          uint32_t expected_policy_version,
                                          CnCuBoundCommit* parsed_out) {
  if (expected_abi_version != CN_CU_ABI_VERSION ||
      commit_struct_bytes != sizeof(struct CnCuTrustedCommit)) {
    return {CN_CU_REJ_ARGS, CN_ERR_ARGS};
  }
  if (count == 0u || commits == nullptr || count > CN_CU_MAX_COMMITMENTS) {
    return {CN_CU_REJ_ARGS, CN_ERR_ARGS};
  }
  for (uint32_t i = 0; i < count; ++i) {
    const CnCuTrustedCommit& c = commits[i];
    if (c.abi_version != CN_CU_ABI_VERSION || c.reserved0 != 0u ||
        c.reserved1 != 0u || c.reserved2 != 0u) {
      return {CN_CU_REJ_ARGS, CN_ERR_ARGS};
    }
    if (c.target_capabilities_json == nullptr ||
        c.target_capabilities_bytes == 0u ||
        c.target_capabilities_bytes > CN_CU_ENVELOPE_MAX_BYTES ||
        c.policy_json == nullptr || c.policy_bytes == 0u ||
        c.policy_bytes > CN_CU_ENVELOPE_MAX_BYTES) {
      return {CN_CU_REJ_ARGS, CN_ERR_ARGS};
    }
    if (c.target_name[0] == '\0' ||
        c.target_name[CN_CU_TARGET_NAME_BYTES - 1u] != '\0') {
      return {CN_CU_REJ_ARGS, CN_ERR_ARGS};  // NUL-terminated name
    }
    // The receiver re-derives BOTH digests from the supplied byte streams:
    // a Loader that mislabels its own commitment is refused, not trusted.
    {
      uint8_t sha[32];
      cn_sha256(c.target_capabilities_json, c.target_capabilities_bytes, sha);
      if (std::memcmp(sha, c.target_caps_sha256, 32u) != 0) {
        return {CN_CU_REJ_COMMIT_TARGET_DIGEST, CN_ERR_ABI};
      }
      cn_sha256(c.policy_json, c.policy_bytes, sha);
      if (std::memcmp(sha, c.policy_sha256, 32u) != 0) {
        return {CN_CU_REJ_COMMIT_POLICY_DIGEST, CN_ERR_ABI};
      }
    }
    if (!cu_policy_version(c, expected_policy_version))
      return {CN_CU_REJ_VERSION, CN_ERR_ABI};
    // The commitment is pinned to a setup already counted (full identity);
    // a commitment for an unknown setup is refused.
    int match = -1;
    for (uint32_t j = 0; j < setup_count; ++j) {
      if (cu_commit_matches_setup(c, setups[j])) {
        match = static_cast<int>(j);
        break;
      }
    }
    if (match < 0) {
      return {CN_CU_REJ_IDENTITY, CN_ERR_ABI};
    }
    for (uint32_t j = 0; j < i; ++j) {
      if (parsed_out[j].v2_setup_index == static_cast<uint32_t>(match)) {
        return {CN_CU_REJ_DUPLICATE, CN_ERR_ARGS};
      }
    }
    parsed_out[i].program_id = c.program_id;
    parsed_out[i].program_version = c.program_version;
    parsed_out[i].program_epoch = c.program_epoch;
    parsed_out[i].slot_address = c.slot_address;
    parsed_out[i].v2_setup_index = static_cast<uint32_t>(match);
    parsed_out[i].reserved0 = 0u;
    std::memcpy(parsed_out[i].target_name, c.target_name,
                CN_CU_TARGET_NAME_BYTES);
    std::memcpy(parsed_out[i].target_caps_sha256, c.target_caps_sha256, 32u);
    std::memcpy(parsed_out[i].policy_sha256, c.policy_sha256, 32u);
  }
  return {CN_CU_REJ_NONE, CN_OK};
}

static CuRejectInfo cu_validate_commits(const CnProgramSetup* setups,
                                        uint32_t setup_count,
                                        uint32_t expected_abi_version,
                                        uint32_t commit_struct_bytes,
                                        const CnCuTrustedCommit* commits,
                                        uint32_t count, bool r5,
                                        CnCuBoundCommit* parsed_out) {
  return cu_validate_commits_v(setups, setup_count, expected_abi_version,
                               commit_struct_bytes, commits, count,
                               r5 ? 3u : 0u, parsed_out);
}

static CuRejectInfo cu_validate_envelopes(
    const CnProgramSetup* setups, uint32_t setup_count,
    const CnCuBoundCommit* bound_commits, uint32_t bound_commit_count,
    uint32_t expected_abi_version, uint32_t envelope_struct_bytes,
    const CnCuEnvelope* envelopes, uint32_t count, bool ordered_slots,
    CnCuCommitted* parsed_out) {
  if (expected_abi_version != CN_CU_ABI_VERSION ||
      envelope_struct_bytes != sizeof(struct CnCuEnvelope)) {
    return {CN_CU_REJ_ARGS, CN_ERR_ARGS};
  }
  if (count == 0u || envelopes == nullptr || count > CN_CU_MAX_ENVELOPES) {
    return {CN_CU_REJ_ARGS, CN_ERR_ARGS};
  }
  for (uint32_t i = 0; i < count; ++i) {
    const CnCuEnvelope& e = envelopes[i];
    if (e.abi_version != CN_CU_ABI_VERSION || e.reserved0 != 0u ||
        e.bytes == nullptr) {
      return {CN_CU_REJ_ARGS, CN_ERR_ARGS};
    }
    if (e.byte_len < CN_CU_ENVELOPE_HEADER_BYTES ||
        e.byte_len > CN_CU_ENVELOPE_MAX_BYTES) {
      return {CN_CU_REJ_TRUNCATED, CN_ERR_ARGS};
    }
    const uint8_t* b = e.bytes;
    if (b[0] != 0x43u || b[1] != 0x4Eu || b[2] != 0x43u || b[3] != 0x55u) {
      return {CN_CU_REJ_MAGIC, CN_ERR_ARGS};  // "CNCU"
    }
    const uint32_t envelope_version = cu_ld32(b + 4);
    if (envelope_version != 1u) {
      return {CN_CU_REJ_VERSION, CN_ERR_ARGS};
    }
    const uint32_t total_bytes = cu_ld32(b + 8);
    const uint16_t entry_class = cu_ld16(b + 12);
    const uint16_t flags = cu_ld16(b + 14);
    const uint32_t body_bytes = cu_ld32(b + 296);
    const uint32_t reserved0 = cu_ld32(b + 300);
    if (total_bytes != e.byte_len ||
        body_bytes != e.byte_len - CN_CU_ENVELOPE_HEADER_BYTES) {
      return {CN_CU_REJ_TRUNCATED, CN_ERR_ARGS};
    }
    if (flags != 0u || reserved0 != 0u) {
      return {CN_CU_REJ_FLAGS, CN_ERR_ARGS};
    }
    // Entry class: receiver v1 accepts ONLY capability_setup staging. The
    // pending UCE execution class fails closed BEFORE digest or identity
    // work; unknown codes are equally refused.
    if (entry_class == CN_CU_CLASS_UCE_EXECUTE) {
      return {CN_CU_REJ_CLASS_EXECUTE_PENDING, CN_ERR_ARGS};
    }
    if (entry_class != CN_CU_CLASS_CAPABILITY_SETUP) {
      return {CN_CU_REJ_CLASS_UNSUPPORTED, CN_ERR_ARGS};
    }
    // Library identity: the envelope must carry the sealed v2 identity
    // sha256(cn_protocol_v1.yaml) || sha256(cn_layout.json) as raw bytes
    // (both digests are over the RAW FILE BYTES of those artifacts).
    {
      uint8_t expected[64];
      if (!cu_hex_to_bytes(kAbiHash128, 128u, expected) ||
          std::memcmp(b + 136, expected, 64u) != 0) {
        return {CN_CU_REJ_LIBRARY_DIGEST, CN_ERR_ABI};
      }
    }
    if (std::memcmp(b + 200, kCuProviderCapsSha256, 32u) != 0) {
      return {CN_CU_REJ_PROVIDER_CAPS_DIGEST, CN_ERR_ABI};
    }
    // Policy body: digest-bound, never parsed, never executed.
    {
      uint8_t body_sha[32];
      cn_sha256(b + CN_CU_ENVELOPE_HEADER_BYTES, body_bytes, body_sha);
      if (std::memcmp(b + 264, body_sha, 32u) != 0) {
        return {CN_CU_REJ_BODY_DIGEST, CN_ERR_ARGS};
      }
    }
    // Full-identity match against a counted v2 trusted setup.
    // Scanning prefers a full match; the fallback reporting order is
    // documented in protocol/cu_setup_v1.json: identity triple -> slot ->
    // generation (program_epoch) -> placement.
    const uint64_t env_program_id = cu_ld64(b + 16);
    const uint64_t env_program_version = cu_ld64(b + 24);
    const uint64_t env_epoch = cu_ld64(b + 64);
    const uint64_t env_slot = cu_ld64(b + 72);
    const uint64_t env_text_base = cu_ld64(b + 80);
    const uint64_t env_text_bytes = cu_ld64(b + 88);
    const uint64_t env_entry_pc = cu_ld64(b + 128);
    int full = -1;
    uint32_t triple = 0;
    bool slot_ok = false;
    bool gen_ok = false;
    for (uint32_t j = 0; j < setup_count && full < 0; ++j) {
      const CnProgramSetup& s = setups[j];
      if (s.program_id != env_program_id || s.version != env_program_version ||
          std::memcmp(s.package_hash, b + 32, 32u) != 0) {
        continue;
      }
      triple += 1;
      if (s.slot_address == env_slot) slot_ok = true;
      if (s.program_epoch == env_epoch) gen_ok = true;
      if (s.slot_address == env_slot && s.program_epoch == env_epoch &&
          s.text_base == env_text_base && s.text_bytes == env_text_bytes &&
          s.entry_pc == env_entry_pc &&
          std::memcmp(s.text_sha256, b + 96, 32u) == 0) {
        full = static_cast<int>(j);
      }
    }
    if (full < 0) {
      if (triple == 0) return {CN_CU_REJ_IDENTITY, CN_ERR_ABI};
      if (!slot_ok) return {CN_CU_REJ_SLOT, CN_ERR_ABI};
      if (!gen_ok) return {CN_CU_REJ_GENERATION, CN_ERR_ABI};
      return {CN_CU_REJ_PLACEMENT, CN_ERR_ABI};
    }
    // Commitment match: the envelope's target/policy digests must equal the
    // SEPARATELY bound trusted commitment pinned to this exact setup. A
    // second field in the same packet is never believed.
    int commit = -1;
    for (uint32_t j = 0; j < bound_commit_count; ++j) {
      if (bound_commits[j].v2_setup_index == static_cast<uint32_t>(full)) {
        commit = static_cast<int>(j);
        break;
      }
    }
    if (commit < 0) {
      return {CN_CU_REJ_COMMIT_UNBOUND, CN_ERR_ABI};
    }
    const CnCuBoundCommit& bc = bound_commits[commit];
    if (std::memcmp(b + 232, bc.target_caps_sha256, 32u) != 0) {
      return {CN_CU_REJ_TARGET_UNBOUND, CN_ERR_ABI};
    }
    if (std::memcmp(b + 264, bc.policy_sha256, 32u) != 0) {
      return {CN_CU_REJ_POLICY_MISMATCH, CN_ERR_ABI};
    }
    if (ordered_slots && static_cast<uint32_t>(full) != i) {
      return {CN_CU_REJ_SLOT, CN_ERR_ABI};
    }
    for (uint32_t j = 0; j < i; ++j) {
      if (parsed_out[j].v2_setup_index == static_cast<uint32_t>(full)) {
        return {CN_CU_REJ_DUPLICATE, CN_ERR_ARGS};
      }
    }
    parsed_out[i].program_id = env_program_id;
    std::memcpy(parsed_out[i].package_hash, b + 32, 32u);
    parsed_out[i].program_version = env_program_version;
    parsed_out[i].program_epoch = env_epoch;
    parsed_out[i].slot_address = env_slot;
    parsed_out[i].v2_setup_index = static_cast<uint32_t>(full);
    parsed_out[i].entry_class = entry_class;
    parsed_out[i].execution_granted = 0u;  // staging grants nothing, always
    parsed_out[i].reserved0 = 0u;
    std::memcpy(parsed_out[i].target_caps_sha256, b + 232, 32u);
    std::memcpy(parsed_out[i].policy_sha256, b + 264, 32u);
    std::memcpy(parsed_out[i].provider_caps_sha256, b + 200, 32u);
  }
  return {CN_CU_REJ_NONE, CN_OK};
}
#endif

static int cu_bind_impl(struct CnSim* sim, uint32_t expected_abi_version,
                        uint32_t commit_struct_bytes,
                        const struct CnCuTrustedCommit* commits, uint32_t count,
                        uint32_t expected_policy_version) {
  if (sim == nullptr) return CN_ERR_ARGS;
#if defined(CN_CU_EXEC_N1)
  if (sim->exec_session) return CN_ERR_ARGS;  // v1 mutator on an exec handle
#endif
#if !defined(CN_CU_NATIVE)
  (void)expected_abi_version;
  (void)commit_struct_bytes;
  (void)commits;
  (void)count;
  (void)expected_policy_version;
  return CN_ERR_ABI;  // capability 0: this build has no CU receiver
#else
  auto rejected = [sim](uint32_t reason, int rc) {
    sim->cu_bind_calls += 1u;
    sim->cu_reject_count += 1u;
    sim->cu_last_reject = reason;
    return rc;
  };
  sim->cu_bind_calls += 1u;
  if (expected_abi_version != CN_CU_ABI_VERSION ||
      commit_struct_bytes != sizeof(struct CnCuTrustedCommit)) {
    return rejected(CN_CU_REJ_ARGS, CN_ERR_ARGS);
  }
  if (count == 0u || commits == nullptr || count > CN_CU_MAX_COMMITMENTS) {
    return rejected(CN_CU_REJ_ARGS, CN_ERR_ARGS);
  }
  if (sim->ticks != 0u || sim->posedges != 0u) {
    return rejected(CN_CU_REJ_STATE, CN_ERR_STATE);
  }
  if (sim->cu_commits_bound || sim->cu_attached) {
    return rejected(CN_CU_REJ_STATE, CN_ERR_STATE);  // one bind per session
  }
  if (!sim->cu_transport_only) {
    // UNBYPASSABLE on the CU transport library: a trusted commitment may
    // only be bound in a session whose launch-class CTRL guard is armed, so
    // a bound identity can never be used to launch through v2 routing.
    return rejected(CN_CU_REJ_TRANSPORT_ONLY, CN_ERR_STATE);
  }
  CnCuBoundCommit parsed[CN_CU_MAX_COMMITMENTS]{};
  const CuRejectInfo res = cu_validate_commits_v(
      sim->setups, sim->cfg.setup_count, expected_abi_version,
      commit_struct_bytes, commits, count, expected_policy_version, parsed);
  if (res.rc != CN_OK) return rejected(res.reason, res.rc);
  // Atomic commit: the whole validated table lands at once.
  for (uint32_t i = 0; i < count; ++i) {
    sim->cu_commits[i] = parsed[i];
  }
  sim->cu_commit_count = count;
  sim->cu_commits_bound = true;
  return CN_OK;
#endif
}

int bp_cu_bind_commits(struct CnSim* sim, uint32_t expected_abi_version,
                       uint32_t commit_struct_bytes,
                       const struct CnCuTrustedCommit* commits,
                       uint32_t count) {
#ifdef CN_CU_V4_STAGE
  if (sim && sim->v4_target) {
    sim->v4_last_reject = CN_V4_REJ_MIXED_V1_V2_V3_V4_POLICY_OR_TABLE;
    return CN_ERR_STATE;
  }
#endif
  return cu_bind_impl(sim, expected_abi_version, commit_struct_bytes, commits,
                      count, 0u);
}

static int cu_attach_impl(struct CnSim* sim, uint32_t expected_abi_version,
                          uint32_t envelope_struct_bytes,
                          const struct CnCuEnvelope* envelopes,
                          uint32_t count) {
  if (sim == nullptr) return CN_ERR_ARGS;
#if defined(CN_CU_EXEC_N1)
  if (sim->exec_session) return CN_ERR_ARGS;  // v1 mutator on an exec handle
#endif
#if !defined(CN_CU_NATIVE)
  (void)expected_abi_version;
  (void)envelope_struct_bytes;
  (void)envelopes;
  (void)count;
  return CN_ERR_ABI;  // capability 0: this build has no CU receiver
#else
  auto rejected = [sim](uint32_t reason, int rc) {
    sim->cu_attach_calls += 1u;
    sim->cu_reject_count += 1u;
    sim->cu_last_reject = reason;
    return rc;
  };
  sim->cu_attach_calls += 1u;
  if (expected_abi_version != CN_CU_ABI_VERSION ||
      envelope_struct_bytes != sizeof(struct CnCuEnvelope)) {
    return rejected(CN_CU_REJ_ARGS, CN_ERR_ARGS);
  }
  if (count == 0u || envelopes == nullptr || count > CN_CU_MAX_ENVELOPES) {
    return rejected(CN_CU_REJ_ARGS, CN_ERR_ARGS);
  }
  if (sim->ticks != 0u || sim->posedges != 0u) {
    return rejected(CN_CU_REJ_STATE, CN_ERR_STATE);
  }
  if (sim->cu_attached) {
    return rejected(CN_CU_REJ_STATE, CN_ERR_STATE);  // one negotiation
  }
  if (!sim->cu_commits_bound) {
    // No trusted commitments: every envelope would be self-certifying.
    return rejected(CN_CU_REJ_COMMIT_UNBOUND, CN_ERR_ABI);
  }
  CnCuCommitted parsed[CN_CU_MAX_ENVELOPES]{};
  bool ordered_slots = false;
#ifdef CN_CU_R5_STAGE
  if (sim->r5_target != 0u) ordered_slots = true;
#endif
#ifdef CN_CU_V4_STAGE
  if (sim->v4_target != 0u) ordered_slots = true;
#endif
  const CuRejectInfo res = cu_validate_envelopes(
      sim->setups, sim->cfg.setup_count, sim->cu_commits, sim->cu_commit_count,
      expected_abi_version, envelope_struct_bytes, envelopes, count,
      ordered_slots, parsed);
  if (res.rc != CN_OK) return rejected(res.reason, res.rc);
  // Atomic commit: the whole validated table lands at once.
  for (uint32_t i = 0; i < count; ++i) {
    sim->cu_committed[i] = parsed[i];
  }
  sim->cu_committed_count = count;
  sim->cu_attached = true;
  return CN_OK;
#endif
}

int bp_cu_attach(struct CnSim* sim, uint32_t expected_abi_version,
                 uint32_t envelope_struct_bytes,
                 const struct CnCuEnvelope* envelopes, uint32_t count) {
#ifdef CN_CU_R5_STAGE
  if (sim && sim->r5_target) return CN_ERR_STATE;
#endif
#ifdef CN_CU_V4_STAGE
  if (sim && sim->v4_target) {
    sim->v4_last_reject = CN_V4_REJ_MIXED_V1_V2_V3_V4_POLICY_OR_TABLE;
    return CN_ERR_STATE;
  }
#endif
  return cu_attach_impl(sim, expected_abi_version, envelope_struct_bytes,
                        envelopes, count);
}

#ifdef CN_CU_R5_STAGE
static int cu_r5_validate_pins(const CnProgramSetup* setups,
                               const CnCuTrustedCommit* commits,
                               const CnR5Pin* pins, uint32_t count,
                               uint32_t version, unsigned instances) {
  const char* names[] = {"cu_c2_n1", "cu_c2_n2", "cu_c2_n3", "cu_c2_n4"};
  for (uint32_t i = 0; i < count; ++i) {
    const auto& s = setups[i];
    const auto& p = pins[i];
    const auto& c = commits[i];
    if (p.table_version != version || p.table_bytes > CN_R5_TABLE_MAX ||
        !p.table_bytes || p.table_bytes % 8 || s.program_id != i + 1 ||
        s.slot_address != 4096u * i || s.text_base != s.slot_address ||
        !s.text_bytes || s.text_bytes > 4096 ||
        (s.text_bytes | s.entry_pc) % 4 || s.entry_pc < s.text_base ||
        s.entry_pc - s.text_base >= s.text_bytes ||
        !cu_commit_matches_setup(c, s) ||
        !cu_commit_matches_setup(c, p.setup) ||
        p.setup.text_base != s.text_base ||
        p.setup.text_bytes != s.text_bytes || p.setup.entry_pc != s.entry_pc ||
        std::memcmp(p.setup.text_sha256, s.text_sha256, 32) ||
        std::strncmp(c.target_name, names[instances - 1],
                     sizeof(c.target_name)) ||
        std::memcmp(c.target_caps_sha256, kR5Staging[instances - 1], 32) ||
        c.policy_bytes > CN_CU_ENVELOPE_MAX_BYTES - CN_CU_ENVELOPE_HEADER_BYTES)
      return CN_ERR_ABI;
  }
  return CN_OK;
}

static int cu_r5_validate_tables(const CnR5Pin* pins, const CnR5Upload* rows,
                                 uint32_t count, uint32_t version,
                                 unsigned instances, bool exec_only,
                                 uint8_t staging_tables[2][CN_R5_TABLE_MAX],
                                 CnCuEnvelope* envelopes_out) {
  for (uint32_t i = 0; i < count; ++i) {
    const auto& r = rows[i];
    const auto& pin = pins[i];
    if (!r.table || r.table_version != version ||
        r.table_bytes != pin.table_bytes || r.table_bytes > CN_R5_TABLE_MAX ||
        std::memcmp(pin.progress_sha256, r.progress_sha256, 32))
      return CN_ERR_ABI;
    std::memcpy(staging_tables[i], r.table, r.table_bytes);
    uint8_t digest[32];
    cn_sha256(staging_tables[i], r.table_bytes, digest);
    if (std::memcmp(pin.table_sha256, digest, sizeof(digest)))
      return CN_ERR_ABI;
    const int rc =
        exec_only
            ? cn_exec_check_r5_exec_table(staging_tables[i], r.table_bytes,
                                          pin.setup.text_bytes, instances)
            : cn_exec_check_r5_table(staging_tables[i], r.table_bytes,
                                     pin.setup.text_bytes, instances);
    if (rc != CN_OK) return rc;
    envelopes_out[i] = r.envelope;
  }
  return CN_OK;
}

int bp_cu_r5_caps(uint32_t version, unsigned instances, uint8_t* out,
                  uint32_t bytes) {
  if (version != 3 || !instances || instances > 4) return CN_ERR_ABI;
  if (!out || bytes != sizeof(kR5Staging[0])) return CN_ERR_ARGS;
  std::memcpy(out, kR5Staging[instances - 1], bytes);
  return CN_OK;
}

int bp_cu_r5_bind(CnSim* sim, uint32_t version, unsigned instances,
                  const CnCuTrustedCommit* commits, uint32_t commit_size,
                  const CnR5Pin* pins, uint32_t pin_size, uint32_t count) {
  if (!sim) return CN_ERR_ARGS;
#if defined(CN_CU_EXEC_N1)
  if (sim->exec_session) return CN_ERR_STATE;
#endif
#ifdef CN_CU_V4_STAGE
  if (sim->v4_target) {
    sim->v4_last_reject = CN_V4_REJ_MIXED_V1_V2_V3_V4_POLICY_OR_TABLE;
    return CN_ERR_STATE;
  }
#endif
  if (!commits || !pins || count != 2 || sim->cfg.setup_count != 2 ||
      pin_size != sizeof(CnR5Pin) || commit_size != sizeof(CnCuTrustedCommit))
    return CN_ERR_ARGS;
  if (version != 3 || !instances || instances > 4) return CN_ERR_ABI;
  if (sim->drives || !sim->cu_transport_only) return CN_ERR_STATE;
  const int pin_rc = cu_r5_validate_pins(sim->setups, commits, pins, count,
                                         version, instances);
  if (pin_rc != CN_OK) return pin_rc;
  // This also verifies the counted epoch, policy and target digests. No
  // operation below can reject after the trusted commitments are stored.
  const int rc =
      cu_bind_impl(sim, CN_CU_ABI_VERSION, commit_size, commits, count, 3u);
  if (rc != CN_OK) return rc;
  std::memcpy(sim->r5_pin, pins, sizeof(sim->r5_pin));
  sim->r5_target = instances;
  return CN_OK;
}

int bp_cu_r5_attach(CnSim* sim, uint32_t version, const CnR5Upload* rows,
                    uint32_t size, uint32_t count) {
  if (!sim) return CN_ERR_ARGS;
#if defined(CN_CU_EXEC_N1)
  if (sim->exec_session) return CN_ERR_STATE;
#endif
#ifdef CN_CU_V4_STAGE
  if (sim->v4_target) {
    sim->v4_last_reject = CN_V4_REJ_MIXED_V1_V2_V3_V4_POLICY_OR_TABLE;
    return CN_ERR_STATE;
  }
#endif
  if (!rows || size != sizeof(CnR5Upload) || count != 2) return CN_ERR_ARGS;
  if (!sim->r5_target || sim->cu_attached || sim->drives) return CN_ERR_STATE;
  if (version != 3) return CN_ERR_ABI;
  uint8_t tmp_tables[2][CN_R5_TABLE_MAX];
  CnCuEnvelope envelopes[2];
  const int trc =
      cu_r5_validate_tables(sim->r5_pin, rows, count, version, sim->r5_target,
                            false, tmp_tables, envelopes);
  if (trc != CN_OK) return trc;
  const int rc = cu_attach_impl(sim, CN_CU_ABI_VERSION, sizeof(CnCuEnvelope),
                                envelopes, count);
  if (rc != CN_OK) return rc;
  // Single-threaded ABI: both envelopes and both tables become observable
  // together. No untrusted pointers survive and there is no execution path.
  for (uint32_t i = 0; i < count; ++i)
    std::memcpy(sim->r5_table[i], tmp_tables[i], sim->r5_pin[i].table_bytes);
  return CN_OK;
}

int bp_cu_r5_read(CnSim* sim, uint32_t version, uint32_t slot, uint8_t* out,
                  uint32_t bytes) {
  if (!sim || !out || slot >= 2) return CN_ERR_ARGS;
  if (version != 3) return CN_ERR_ABI;
#if defined(CN_CU_R5_EXEC)
  if (sim->exec_session) {
    if (!sim->exec_r5_attached) return CN_ERR_STATE;
    if (bytes != sim->exec_r5_pin[slot].table_bytes) return CN_ERR_RANGE;
    std::memcpy(out, sim->exec_r5_table[slot], bytes);
    return CN_OK;
  }
#endif
  if (!sim->r5_target || !sim->cu_attached) return CN_ERR_STATE;
  if (bytes != sim->r5_pin[slot].table_bytes) return CN_ERR_RANGE;
  std::memcpy(out, sim->r5_table[slot], bytes);
  return CN_OK;
}
#endif

#ifdef CN_CU_V4_STAGE
static int cu_v4_validate_pins(const CnProgramSetup* setups,
                               const CnCuTrustedCommit* commits,
                               const CnV4Pin* pins, uint32_t count,
                               uint32_t version, unsigned instances,
                               uint32_t* out_reason) {
  static const char* const kNames[] = {"cu_c2_n1", "cu_c2_n2", "cu_c2_n3",
                                       "cu_c2_n4"};
  if (count != CN_V4_SLOTS) {
    *out_reason = CN_V4_REJ_PARTIAL_OUT_OF_ORDER_OR_SINGLE_SLOT_CORRUPT_UPLOAD;
    return CN_ERR_ARGS;
  }
  if (setups[0].program_epoch != setups[1].program_epoch) {
    *out_reason = CN_V4_REJ_UNCOUNTED_OR_DUPLICATE_SLOT_IDENTITY;
    return CN_ERR_ABI;
  }
  for (uint32_t i = 0u; i < count; ++i) {
    const auto& s = setups[i];
    const auto& p = pins[i];
    const auto& c = commits[i];
    if (p.reserved0 != 0u || p.reserved1 != 0u) {
      *out_reason = CN_V4_REJ_WRONG_ABI_VERSION_OR_STRUCT_SIZE;
      return CN_ERR_ARGS;
    }
    if (p.table_version != version) {
      *out_reason = CN_V4_REJ_MIXED_V1_V2_V3_V4_POLICY_OR_TABLE;
      return CN_ERR_ABI;
    }
    if (p.table_bytes > CN_V4_TABLE_MAX) {
      *out_reason = CN_V4_REJ_TABLE_EXCEEDS_12008_BYTES_OR_1501_WORDS_OR_COUNT_CAP;
      return CN_ERR_ABI;
    }
    if (p.table_bytes < CN_V4_TABLE_MIN_BYTES || (p.table_bytes % 8u) != 0u) {
      *out_reason = CN_V4_REJ_TRUNCATED_OR_TRAILING_TABLE_BYTES;
      return CN_ERR_ABI;
    }
    if (s.text_bytes == 0u || s.text_bytes > CN_V4_SLOT_TEXT_MAX) {
      *out_reason = CN_V4_REJ_TEXT_EXCEEDS_4096_SLOT_BYTES;
      return CN_ERR_ABI;
    }
    if (s.program_id != i + 1u || s.slot_address != 4096u * i ||
        !cu_commit_matches_setup(c, s) ||
        !cu_commit_matches_setup(c, p.setup)) {
      *out_reason = CN_V4_REJ_UNCOUNTED_OR_DUPLICATE_SLOT_IDENTITY;
      return CN_ERR_ABI;
    }
    if (s.text_base != s.slot_address || ((s.text_bytes | s.entry_pc) % 4u) != 0u ||
        s.entry_pc < s.text_base || s.entry_pc - s.text_base >= s.text_bytes ||
        p.setup.text_base != s.text_base ||
        p.setup.text_bytes != s.text_bytes || p.setup.entry_pc != s.entry_pc ||
        std::memcmp(p.setup.text_sha256, s.text_sha256, 32u) != 0) {
      *out_reason = CN_V4_REJ_PLACEMENT_OR_TEXT_SHA256_MISMATCH;
      return CN_ERR_ABI;
    }
    if (std::strncmp(c.target_name, kNames[instances - 1u],
                     sizeof(c.target_name)) != 0 ||
        std::memcmp(c.target_caps_sha256, kV4Staging[instances - 1u], 32u) != 0) {
      *out_reason = CN_V4_REJ_WRONG_TARGET_CONTRACT_OR_PREDECESSOR_DIGEST;
      return CN_ERR_ABI;
    }
    if (c.policy_bytes > CN_V4_POLICY_MAX_BYTES) {
      *out_reason = CN_V4_REJ_POLICY_BODY_EXCEEDS_7888_BYTES;
      return CN_ERR_ABI;
    }
  }
  *out_reason = CN_V4_REJ_NONE;
  return CN_OK;
}

static int cu_v4_validate_tables(const CnV4Pin* pins, const CnV4Upload* rows,
                                 uint32_t count, uint32_t version,
                                 unsigned instances, bool exec_only,
                                 uint8_t staging_tables[2][CN_V4_TABLE_MAX],
                                 CnCuEnvelope* envelopes_out,
                                 uint32_t* out_reason) {
  for (uint32_t i = 0u; i < count; ++i) {
    const auto& r = rows[i];
    const auto& pin = pins[i];
    if (r.reserved0 != 0u || r.reserved1 != 0u) {
      *out_reason = CN_V4_REJ_WRONG_ABI_VERSION_OR_STRUCT_SIZE;
      return CN_ERR_ARGS;
    }
    if (!r.table) {
      *out_reason = CN_V4_REJ_PARTIAL_OUT_OF_ORDER_OR_SINGLE_SLOT_CORRUPT_UPLOAD;
      return CN_ERR_ABI;
    }
    if (r.table_version != version) {
      *out_reason = CN_V4_REJ_MIXED_V1_V2_V3_V4_POLICY_OR_TABLE;
      return CN_ERR_ABI;
    }
    if (r.table_bytes > CN_V4_TABLE_MAX) {
      *out_reason = CN_V4_REJ_TABLE_EXCEEDS_12008_BYTES_OR_1501_WORDS_OR_COUNT_CAP;
      return CN_ERR_ABI;
    }
    if (r.table_bytes != pin.table_bytes) {
      *out_reason = CN_V4_REJ_TRUNCATED_OR_TRAILING_TABLE_BYTES;
      return CN_ERR_ABI;
    }
    if (std::memcmp(pin.progress_sha256, r.progress_sha256, 32u) != 0) {
      *out_reason = CN_V4_REJ_PARTIAL_OUT_OF_ORDER_OR_SINGLE_SLOT_CORRUPT_UPLOAD;
      return CN_ERR_ABI;
    }
    std::memcpy(staging_tables[i], r.table, r.table_bytes);
    uint8_t digest[32];
    cn_sha256(staging_tables[i], r.table_bytes, digest);
    if (std::memcmp(pin.table_sha256, digest, sizeof(digest)) != 0) {
      *out_reason = CN_V4_REJ_PARTIAL_OUT_OF_ORDER_OR_SINGLE_SLOT_CORRUPT_UPLOAD;
      return CN_ERR_ABI;
    }
    uint32_t reason = CN_V4_REJ_NONE;
    const int rc =
        exec_only
            ? cn_exec_check_v4_exec_table(staging_tables[i], r.table_bytes,
                                          pin.setup.text_bytes, instances,
                                          &reason)
            : cn_exec_check_v4_table(staging_tables[i], r.table_bytes,
                                     pin.setup.text_bytes, instances, &reason);
    if (rc != CN_OK) {
      *out_reason = reason;
      return rc;
    }
    envelopes_out[i] = r.envelope;
  }
  *out_reason = CN_V4_REJ_NONE;
  return CN_OK;
}

int bp_cu_v4_caps(uint32_t version, unsigned instances, uint8_t* out,
                  uint32_t bytes) {
  if (version != CN_V4_ABI_VERSION || !instances || instances > 4u)
    return CN_ERR_ABI;
  if (!out || bytes != sizeof(kV4Staging[0])) return CN_ERR_ARGS;
  std::memcpy(out, kV4Staging[instances - 1u], bytes);
  return CN_OK;
}

int bp_cu_v4_bind(CnSim* sim, uint32_t version, unsigned instances,
                  const CnCuTrustedCommit* commits, uint32_t commit_size,
                  const CnV4Pin* pins, uint32_t pin_size, uint32_t count) {
  if (!sim) return CN_ERR_ARGS;
#if defined(CN_CU_EXEC_N1)
  if (sim->exec_session) return CN_ERR_STATE;
#endif
  if (version != CN_V4_ABI_VERSION) {
    sim->v4_last_reject = CN_V4_REJ_WRONG_ABI_VERSION_OR_STRUCT_SIZE;
    return CN_ERR_ABI;
  }
#ifdef CN_CU_R5_STAGE
  if (sim->r5_target) {
    sim->v4_last_reject = CN_V4_REJ_MIXED_V1_V2_V3_V4_POLICY_OR_TABLE;
    return CN_ERR_STATE;
  }
#endif
  if (!commits || !pins || pin_size != sizeof(CnV4Pin) ||
      commit_size != sizeof(CnCuTrustedCommit)) {
    sim->v4_last_reject = CN_V4_REJ_WRONG_ABI_VERSION_OR_STRUCT_SIZE;
    return CN_ERR_ARGS;
  }
  if (count != CN_V4_SLOTS || sim->cfg.setup_count != CN_V4_SLOTS) {
    sim->v4_last_reject = CN_V4_REJ_PARTIAL_OUT_OF_ORDER_OR_SINGLE_SLOT_CORRUPT_UPLOAD;
    return CN_ERR_ARGS;
  }
  if (!instances || instances > 4u) {
    sim->v4_last_reject = CN_V4_REJ_WRONG_TARGET_CONTRACT_OR_PREDECESSOR_DIGEST;
    return CN_ERR_ABI;
  }
  if (sim->cu_commits_bound && !sim->v4_target) {
    sim->v4_last_reject = CN_V4_REJ_MIXED_V1_V2_V3_V4_POLICY_OR_TABLE;
    return CN_ERR_STATE;
  }
  if (!sim->cu_transport_only) {
    sim->v4_last_reject = CN_V4_REJ_LIBRARY_CAPS_OR_RECEIPT_MISMATCH;
    return CN_ERR_STATE;
  }
  if (sim->v4_target || sim->cu_attached || sim->drives) {
    sim->v4_last_reject = CN_V4_REJ_PARTIAL_OUT_OF_ORDER_OR_SINGLE_SLOT_CORRUPT_UPLOAD;
    return CN_ERR_STATE;
  }
  uint32_t reason = CN_V4_REJ_NONE;
  const int pin_rc = cu_v4_validate_pins(sim->setups, commits, pins, count,
                                         version, instances, &reason);
  if (pin_rc != CN_OK) {
    sim->v4_last_reject = reason;
    return pin_rc;
  }
  const int rc =
      cu_bind_impl(sim, CN_CU_ABI_VERSION, commit_size, commits, count, 4u);
  if (rc != CN_OK) {
    sim->v4_last_reject = cn_cu_rej_to_v4_reject(sim->cu_last_reject);
    return rc;
  }
  std::memcpy(sim->v4_pin, pins, sizeof(sim->v4_pin));
  sim->v4_target = instances;
  sim->v4_last_reject = CN_V4_REJ_NONE;
  return CN_OK;
}

int bp_cu_v4_attach(CnSim* sim, uint32_t version, const CnV4Upload* rows,
                    uint32_t size, uint32_t count) {
  if (!sim) return CN_ERR_ARGS;
#if defined(CN_CU_EXEC_N1)
  if (sim->exec_session) return CN_ERR_STATE;
#endif
  if (version != CN_V4_ABI_VERSION) {
    sim->v4_last_reject = CN_V4_REJ_WRONG_ABI_VERSION_OR_STRUCT_SIZE;
    return CN_ERR_ABI;
  }
#ifdef CN_CU_R5_STAGE
  if (sim->r5_target) {
    sim->v4_last_reject = CN_V4_REJ_MIXED_V1_V2_V3_V4_POLICY_OR_TABLE;
    return CN_ERR_STATE;
  }
#endif
  if (!rows || size != sizeof(CnV4Upload)) {
    sim->v4_last_reject = CN_V4_REJ_WRONG_ABI_VERSION_OR_STRUCT_SIZE;
    return CN_ERR_ARGS;
  }
  if (count != CN_V4_SLOTS) {
    sim->v4_last_reject = CN_V4_REJ_PARTIAL_OUT_OF_ORDER_OR_SINGLE_SLOT_CORRUPT_UPLOAD;
    return CN_ERR_ARGS;
  }
  if (sim->cu_commits_bound && !sim->v4_target) {
    sim->v4_last_reject = CN_V4_REJ_MIXED_V1_V2_V3_V4_POLICY_OR_TABLE;
    return CN_ERR_STATE;
  }
  if (!sim->v4_target || sim->cu_attached || sim->drives) {
    sim->v4_last_reject = CN_V4_REJ_PARTIAL_OUT_OF_ORDER_OR_SINGLE_SLOT_CORRUPT_UPLOAD;
    return CN_ERR_STATE;
  }
  uint8_t tmp_tables[CN_V4_SLOTS][CN_V4_TABLE_MAX];
  CnCuEnvelope envelopes[CN_V4_SLOTS];
  uint32_t reason = CN_V4_REJ_NONE;
  const int trc =
      cu_v4_validate_tables(sim->v4_pin, rows, count, version, sim->v4_target,
                            false, tmp_tables, envelopes, &reason);
  if (trc != CN_OK) {
    sim->v4_last_reject = reason;
    return trc;
  }
  const int rc = cu_attach_impl(sim, CN_CU_ABI_VERSION, sizeof(CnCuEnvelope),
                                envelopes, count);
  if (rc != CN_OK) {
    sim->v4_last_reject = cn_cu_rej_to_v4_reject(sim->cu_last_reject);
    return rc;
  }
  for (uint32_t i = 0u; i < count; ++i)
    std::memcpy(sim->v4_table[i], tmp_tables[i], sim->v4_pin[i].table_bytes);
  sim->v4_last_reject = CN_V4_REJ_NONE;
  return CN_OK;
}

int bp_cu_v4_read(CnSim* sim, uint32_t version, uint32_t slot, uint8_t* out,
                  uint32_t bytes) {
  if (!sim || !out || slot >= CN_V4_SLOTS) return CN_ERR_ARGS;
  if (version != CN_V4_ABI_VERSION) return CN_ERR_ABI;
#if defined(CN_CU_V4_EXEC)
  if (sim->exec_session) {
    if (!sim->exec_v4_attached) return CN_ERR_STATE;
    if (bytes != sim->exec_v4_pin[slot].table_bytes) return CN_ERR_RANGE;
    std::memcpy(out, sim->exec_v4_table[slot], bytes);
    return CN_OK;
  }
#endif
  if (!sim->v4_target || !sim->cu_attached) return CN_ERR_STATE;
  if (bytes != sim->v4_pin[slot].table_bytes) return CN_ERR_RANGE;
  std::memcpy(out, sim->v4_table[slot], bytes);
  return CN_OK;
}

int bp_cu_v4_last_reject(CnSim* sim, uint32_t version, uint32_t* out_reason) {
  if (!sim || !out_reason) return CN_ERR_ARGS;
  if (version != CN_V4_ABI_VERSION) return CN_ERR_ABI;
  *out_reason = sim->v4_last_reject;
  return CN_OK;
}
#endif

int bp_cu_status(struct CnSim* sim, uint32_t expected_abi_version,
                 struct CnCuStatus* out, uint32_t out_bytes) {
  if (sim == nullptr) return CN_ERR_ARGS;
  if (expected_abi_version != CN_CU_ABI_VERSION) return CN_ERR_ABI;
  if (out == nullptr || out_bytes < sizeof(struct CnCuStatus)) {
    return CN_ERR_RANGE;  // writes nothing: short outputs never overwrite
  }
  std::memset(out, 0, sizeof(*out));
  out->abi_version = CN_CU_ABI_VERSION;
#if defined(CN_CU_NATIVE)
  out->capability = CN_CU_CAPABILITY;
  out->envelope_committed = sim->cu_committed_count;
  out->v2_setup_total = sim->cfg.setup_count;
  out->v2_setup_handshaken = sim->setup_cursor;  // handshake mirror ONLY
  out->execute_grant_supported = 0u;
  out->transport_only_armed = sim->cu_transport_only ? 1u : 0u;
  uint32_t active = 0;
  for (uint32_t i = 0; i < sim->cu_committed_count; ++i) {
    out->committed[i] = sim->cu_committed[i];
#if defined(CN041_PROBE)
    cu_read_slot_facts(sim, &out->committed[i]);
#endif
    if (out->committed[i].envelope_active != 0u) active += 1u;
  }
  out->envelope_active = active;
  out->commitments_bound = sim->cu_commit_count;
  for (uint32_t i = 0; i < sim->cu_commit_count; ++i) {
    out->commitments[i] = sim->cu_commits[i];
  }
  out->attach_calls = sim->cu_attach_calls;
  out->reject_count = sim->cu_reject_count;
  out->last_reject_reason = sim->cu_last_reject;
#endif
  return CN_OK;
}

int bp_cu_set_transport_only(struct CnSim* sim, uint32_t expected_abi_version) {
  if (sim == nullptr) return CN_ERR_ARGS;
#if !defined(CN_CU_NATIVE)
  (void)expected_abi_version;
  return CN_ERR_ABI;  // capability 0: no CU guard in this build
#else
  if (expected_abi_version != CN_CU_ABI_VERSION) return CN_ERR_ABI;
#if defined(CN_CU_EXEC_N1)
  if (sim->exec_session) return CN_ERR_STATE;  // exec sessions never arm this
#endif
  // A drive can stage a launch before the first edge. Never arm over such an
  // offer, including a valid CTRL slot left by a partially rejected v2 batch.
  if (sim->ticks || sim->posedges || sim->drives || sim->g2t[0].valid)
    return CN_ERR_STATE;
  if (sim->cu_transport_only) return CN_ERR_STATE;  // one-way, already armed
  sim->cu_transport_only = true;
  return CN_OK;
#endif
}

void bp_destroy(struct CnSim* sim) {
  if (sim == nullptr) return;
#if defined(CN_CU_EXEC_N1)
#if defined(CN_CU_V4_EXEC)
  cu_v4_probe_close(sim);
#endif
  cu_capture_close(sim);
#endif
#if defined(CN041_PROBE)
  cn041_probe_close(sim);
#endif
  delete sim->top;
  delete sim->ctx;
  delete[] sim->ring;
  delete sim;
}

}  // extern "C"
