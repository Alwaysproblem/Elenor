/* cn_cu.h — independent CN CU capability/setup negotiation extension over the
 * C ABI v2 session (T002, transport receiver v1).
 *
 * This header is deliberately separate from `cn_abi.h` and `cn_vme.h`: the v2
 * session structures, the CN_VME_NATIVE extension and every legacy frame are
 * unchanged, and a library that is not built with `CN_CU_NATIVE` keeps the
 * exact previous behaviour (capability 0; every bp_cu_* call fails closed).
 * The extension is negotiated, never assumed.
 *
 * WHAT THIS IS. A versioned PROGRAM capability/setup envelope, negotiated over
 * the C ABI (a new entry-point family, exactly like the VME extension chose
 * `bp_vme_*`): it carries NO policy inside program text, borrows no legacy
 * reserved bits and reinterprets no old message. The negotiation is four
 * phases, with a strict trust split:
 *
 *   1. `bp_cu_caps` — version+size-checked capability query. Every struct
 *      output is guarded by the caller's expected ABI version and byte
 *      capacity; a mismatch refuses WITHOUT writing a single byte.
 *   2. `bp_cu_bind_commits` — the trusted LOADER side independently pins, per
 *      counted v2 trusted setup, the target commitment (canonical cu_target
 *      capabilities + digest) and the setup-policy commitment (typed policy
 *      bytes from cu_policy_contract.validate_setup_policy + digest). The
 *      receiver re-hashes both byte streams and matches every entry's
 *      identity against the setup table `bp_begin` already counted. An
 *      envelope NEVER supplies its own trust: digests inside the envelope
 *      packet are only ever COMPARED to this separately bound table.
 *   3. `bp_cu_attach` — the (untrusted-stream) envelope table. Each envelope
 *      must match one counted trusted setup on the FULL identity (program_id,
 *      version, package_hash, program_epoch = generation, slot_address) plus
 *      the verified placement, carry this build's library identity and
 *      provider-caps digests, use a supported entry class, and match the bound
 *      commitment's target and policy digests. The complete table validates
 *      BEFORE anything commits: any reject leaves the session functionally
 *      untouched.
 *   4. `bp_cu_status` — version+size-checked readback. `envelope_active` and
 *      the per-envelope slot facts are PASSIVE reads of the real Tile top
 *      (install_service is_ready/is_resident/is_slot_valid, program_bridge
 *      ident_* registers), never host counters: "same resident text and ready
 *      slot". Pre-install an envelope is staged but INACTIVE; installing the
 *      exact program makes it active; invalidation makes it inactive again.
 *
 * The committed state is a STAGING binding: execution is FAIL-CLOSED (entry
 * class 2 "uce" is a known, pending class and receiver v1 MUST reject it).
 * Nothing here launches a DUT program, and host acceptance of an envelope is
 * never a DUT launch. There is NO fallback from CU attach to bare v2
 * execution; `bp_cu_set_transport_only` additionally arms an explicit,
 * optional session-wide guard that refuses launch-class CTRL requests at
 * bp_drive (PROGRAM/install traffic still flows) for transport-only evidence
 * sessions. Legacy providers are unaffected: the guard exists only in
 * CN_CU_NATIVE builds and only when explicitly armed.
 *
 * SCOPE GAP (explicit, for review — not a self-signed PASS): receiver v1
 * binds identity, placement, target/policy/provider digests and real slot
 * facts. It does NOT enforce the typed policy's semantics (frame bounds,
 * L2 permissions, action tables, task pairs, events): those are validated
 * typed on the Python side and enforced by RTL only in T003/T004/T006/T007.
 * DUT execution eligibility is not granted by anything in this extension.
 *
 * Envelope byte layout (little-endian; header 304 bytes, then the body):
 *   off  size  field
 *   0    4     magic "CNCU" (0x43 0x4E 0x43 0x55)
 *   4    4     envelope_version u32 == 1
 *   8    4     total_bytes u32 == 304 + body_bytes (== byte_len exactly)
 *   12   2     entry_class u16 (1 capability_setup; 2 uce — pending)
 *   14   2     flags u16 == 0
 *   16   8     program_id u64            } must match one counted v2 trusted
 *   24   8     program_version u64       } setup (bp_begin) on the FULL set:
 *   32   32    package_hash              } id, version, package_hash, epoch,
 *   64   8     program_epoch u64 (generation)  slot, text placement, entry_pc
 *   72   8     slot_address u64
 *   80   8     text_base u64
 *   88   8     text_bytes u64
 *   96   32    text_sha256
 *   128  8     entry_pc u64
 *   136  64    expected_library_identity  sha256 over the RAW FILE BYTES of
 *                                          protocol/cn_protocol_v1.yaml (32)
 *                                          ++ protocol/generated/
 *                                          cn_layout.json (32)
 *   200  32    provider_caps_sha256       sha256(canonical provider caps JSON)
 *   232  32    target_caps_sha256         must equal the bound commitment's
 *                                        trusted cu_target digest
 *   264  32    policy_sha256              sha256(body); must equal the bound
 *                                        commitment's trusted policy digest
 *   296  4     body_bytes u32
 *   300  4     reserved0 u32 == 0
 *   304 ..    body — the canonical typed setup-policy JSON bytes
 *             (cu_policy_contract.validate_setup_policy output). Opaque to
 *             the receiver: digest-bound, never parsed, never executed.
 *
 * The authoritative contract — including the reject matrix, the canonical JSON
 * rule (json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8"))
 * byte-identical to the cu_target side), the provider-caps schema, the
 * commitment schema, the slot-fact lifecycle and the independently derived
 * known vector — is protocol/cu_setup_v1.json.
 */

#ifndef CN_CU_H_
#define CN_CU_H_

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

struct CnSim; /* opaque session handle from cn_abi.h */

/* Extension revision. A library without `CN_CU_NATIVE` reports capability 0
 * from `bp_cu_caps`; no v2 or VME entry point changes meaning or layout. */
#define CN_CU_ABI_VERSION 1u
#define CN_CU_CAPABILITY 0x31554343u /* "CCU1" */

/* Entry classes (envelope byte offset 12). */
#define CN_CU_CLASS_CAPABILITY_SETUP       \
  1u /* staging; the only class v1 accepts \
      */
/* pending T003/T004/T007; v1 rejects */
#define CN_CU_CLASS_UCE_EXECUTE 2u
/* Bit b of the supported-class mask accepts class code b (bit 0 stays clear:
 * class 0 is not a class). Receiver v1 accepts class 1 only. */
#define CN_CU_CLASS_SUPPORTED_MASK 0x2u

/* Bounded negotiation table. */
#ifndef CN_CU_MAX_ENVELOPES
#define CN_CU_MAX_ENVELOPES 8u
#endif
#ifndef CN_CU_MAX_COMMITMENTS
#define CN_CU_MAX_COMMITMENTS 8u
#endif
#ifndef CN_CU_ENVELOPE_HEADER_BYTES
#define CN_CU_ENVELOPE_HEADER_BYTES 304u
#endif
#ifndef CN_CU_ENVELOPE_MAX_BYTES
#define CN_CU_ENVELOPE_MAX_BYTES 8192u
#endif
#ifndef CN_CU_TARGET_NAME_BYTES
#define CN_CU_TARGET_NAME_BYTES 48u /* NUL-terminated cu_target name */
#endif

/* Reject reasons (last_reject_reason; diagnostics, never functional state).
 * int-return mapping: ARGS-family -> CN_ERR_ARGS; ABI-family -> CN_ERR_ABI;
 * CN_CU_REJ_STATE -> CN_ERR_STATE. See protocol/cu_setup_v1.json for the
 * exact matrix. */
#define CN_CU_REJ_NONE 0u
#define CN_CU_REJ_ARGS 1u /* null/shape/version/size violations */
#define CN_CU_REJ_STATE 2u
#define CN_CU_REJ_TRUNCATED                         \
  3u /* byte_len/total_bytes/body_bytes mismatch or \
        length outside [header, max] */
#define CN_CU_REJ_MAGIC 4u
#define CN_CU_REJ_VERSION 5u
#define CN_CU_REJ_FLAGS 6u
#define CN_CU_REJ_CLASS_UNSUPPORTED 7u
#define CN_CU_REJ_CLASS_EXECUTE_PENDING 8u
#define CN_CU_REJ_IDENTITY 9u
#define CN_CU_REJ_SLOT 10u
#define CN_CU_REJ_GENERATION 11u
#define CN_CU_REJ_PLACEMENT 12u
#define CN_CU_REJ_LIBRARY_DIGEST 13u
#define CN_CU_REJ_PROVIDER_CAPS_DIGEST 14u
#define CN_CU_REJ_BODY_DIGEST 15u
#define CN_CU_REJ_DUPLICATE 16u
#define CN_CU_REJ_COMMIT_TARGET_DIGEST 17u /* bind: re-hash mismatch */
#define CN_CU_REJ_COMMIT_POLICY_DIGEST 18u /* bind: re-hash mismatch */
#define CN_CU_REJ_COMMIT_UNBOUND 19u /* attach: identity has no commitment */
#define CN_CU_REJ_TARGET_UNBOUND 20u /* attach: target digest != commitment */
#define CN_CU_REJ_POLICY_MISMATCH                                           \
  21u                                /* attach: policy digest != commitment \
                                      */
#define CN_CU_REJ_TRANSPORT_ONLY 22u /* drive: launch-class CTRL refused */

/* Version/size checking: every bp_cu_* entry point takes the caller's
 * expected ABI version and byte capacity up front and writes NOTHING when
 * either disagrees with the compiled library (zero side effect; canary
 * testable). Short outputs never partially overwrite a consumer struct. */

/* One complete envelope handed to bp_cu_attach. `bytes` is read only during
 * the call and deep-copied by the C side on the atomic commit. */
struct CnCuEnvelope {
  uint32_t abi_version; /* caller's expected CN_CU_ABI_VERSION */
  uint32_t reserved0;   /* must be 0 */
  const uint8_t* bytes; /* one complete envelope (header + body) */
  uint32_t byte_len;    /* exact envelope length; must equal total_bytes */
};

/* Implemented provider capability identity (the ACTUAL build shape; never a
 * future capacity). `provider_caps_sha256` is the sha256 of the canonical
 * provider-caps JSON sealed into the build; `contract_sha256` is the sha256
 * of protocol/cu_setup_v1.json at build time. Python recomputes the canonical
 * digest from THIS struct per the contract mapping AND against the published
 * caps file, and must find both equal. */
struct CnCuCaps {
  uint32_t abi_version;          /* CN_CU_ABI_VERSION */
  uint32_t capability;           /* CN_CU_CAPABILITY, or 0 when not built in */
  uint32_t session_abi_version;  /* underlying v2 CN_ABI_VERSION */
  uint32_t vme_ext_version;      /* 0 or CN_VME_ABI_VERSION (this build) */
  uint32_t cu_transport_version; /* 1 */
  uint32_t cu_execute_grant;     /* 0: execution fail-closed in receiver v1 */
  uint32_t tile_count;           /* 1 */
  uint32_t context_count;        /* compiled Context count */
  uint32_t physical_instance_count; /* compiled VME instance count */
  uint32_t supported_entry_class_mask;
  uint32_t max_envelopes;
  uint32_t envelope_max_bytes;
  uint32_t reserved0;
  char numeric_profile_id[32]; /* NUL-terminated */
  uint8_t provider_caps_sha256[32];
  uint8_t contract_sha256[32];
};

/* One trusted, Loader-supplied commitment pinned to a counted v2 trusted
 * setup. The receiver re-hashes both byte streams (`sha256(bytes)` must equal
 * the supplied digest) and requires the full identity to match one setup the
 * session already counted at bp_begin. The byte pointers are read only during
 * the bind call; the digests and identity are what get bound (the streams
 * themselves are not retained). */
struct CnCuTrustedCommit {
  uint32_t abi_version; /* CN_CU_ABI_VERSION */
  uint32_t reserved0;   /* must be 0 */
  uint64_t program_id;
  uint64_t program_version;
  uint8_t package_hash[32];
  uint64_t program_epoch; /* generation */
  uint64_t slot_address;
  char target_name[CN_CU_TARGET_NAME_BYTES]; /* NUL-terminated */
  const uint8_t* target_capabilities_json;   /* canonical cu_target bytes */
  uint32_t target_capabilities_bytes;
  uint32_t reserved1;             /* must be 0 */
  uint8_t target_caps_sha256[32]; /* Loader-computed; receiver re-verifies */
  const uint8_t* policy_json;     /* canonical typed setup-policy bytes */
  uint32_t policy_bytes;
  uint32_t reserved2;        /* must be 0 */
  uint8_t policy_sha256[32]; /* Loader-computed; receiver re-verifies */
};

/* One atomically committed envelope (read-only readback). The digests are
 * bound SEPARATELY at commit: `target_caps_sha256` and `policy_sha256` come
 * from the separately bound trusted commitment, `provider_caps_sha256` is the
 * implemented shape the receiver verified. `execution_granted` is always 0 in
 * receiver v1 — staging grants nothing.
 *
 * SLOT FACTS are passive reads of the REAL Tile top (install_service
 * is_ready/is_resident/is_slot_valid and program_bridge ident_* registers),
 * never host counters: `slot_identity_match` means some PROG slot's
 * ident_{pid,ver,epoch,addr,hash} equals this envelope's full setup identity
 * while ident_valid and is_slot_valid are asserted for it; `slot_resident`
 * and `slot_ready` report is_resident/is_ready on an identity-matched slot.
 * `envelope_active` = identity_match && resident && ready: "same resident
 * text and ready slot". Pre-install the envelope is staged but INACTIVE;
 * installing the exact program makes it active; invalidation clears the DUT
 * facts and active follows. */
struct CnCuCommitted {
  uint64_t program_id;
  uint64_t program_version;
  uint64_t program_epoch;
  uint64_t slot_address;
  uint32_t v2_setup_index; /* matched counted trusted-setup index */
  uint32_t entry_class;
  uint32_t execution_granted;   /* always 0 in v1 */
  uint32_t slot_identity_match; /* DUT ident_* == envelope identity */
  uint32_t slot_resident;       /* DUT is_resident on a matched slot */
  uint32_t slot_ready;          /* DUT is_ready on a matched slot */
  uint32_t envelope_active;     /* match && resident && ready (DUT facts) */
  uint32_t reserved0;
  uint8_t package_hash[32]; /* identity compared against ident_hash */
  uint8_t target_caps_sha256[32];
  uint8_t policy_sha256[32];
  uint8_t provider_caps_sha256[32];
};

/* Read-only readback of one bound trusted commitment. */
struct CnCuBoundCommit {
  uint64_t program_id;
  uint64_t program_version;
  uint64_t program_epoch;
  uint64_t slot_address;
  uint32_t v2_setup_index;
  uint32_t reserved0;
  char target_name[CN_CU_TARGET_NAME_BYTES];
  uint8_t target_caps_sha256[32];
  uint8_t policy_sha256[32];
};

/* Read-only negotiation status. `v2_setup_handshaken` is the trusted-setup
 * OFFER cursor (the handshake the DUT performed on the setup pins; the same
 * value CnStatus.setup_committed reports) — it certifies the handshake only
 * and is explicitly NOT slot readiness. `envelope_active` counts committed
 * envelopes whose DUT slot facts report the same resident text and ready
 * slot. The reject bookkeeping fields are diagnostics: a rejected attach or
 * bind has ZERO functional side effect. */
struct CnCuStatus {
  uint32_t abi_version;
  uint32_t capability;
  uint32_t envelope_committed;  /* staged count */
  uint32_t envelope_active;     /* DUT slot facts present */
  uint32_t v2_setup_handshaken; /* trusted-setup handshake mirror */
  uint32_t v2_setup_total;
  uint32_t execute_grant_supported; /* 0 */
  uint32_t commitments_bound;
  uint32_t transport_only_armed; /* bp_cu_set_transport_only state */
  uint32_t attach_calls;         /* diagnostics */
  uint32_t reject_count;         /* diagnostics */
  uint32_t last_reject_reason;   /* diagnostics */
  struct CnCuCommitted committed[CN_CU_MAX_ENVELOPES];
  struct CnCuBoundCommit commitments[CN_CU_MAX_COMMITMENTS];
};

/* (E0) Version+size-checked capability query. `expected_abi_version` must
 * equal CN_CU_ABI_VERSION; `out_caps_bytes`/`out_hash_bytes` must cover the
 * compiled struct / 129 hash bytes when the corresponding pointer is non-NULL
 * (pass NULL with 0 to skip either). On any disagreement the call returns
 * CN_ERR_ABI/CN_ERR_ARGS/CN_ERR_RANGE and writes NOTHING. On CN_OK,
 * `*out_version` is 1 when the library was built with CN_CU_NATIVE and 0
 * otherwise (a capability-0 library writes the base v2 identity only and
 * MUST NOT be treated as a CU authority). When built in, `out_hash` receives
 * 128 hex chars = sha256(cn_protocol_v1.yaml) ++ sha256(cu_setup_v1.json). */
int bp_cu_caps(uint32_t expected_abi_version, struct CnCuCaps* out_caps,
               uint32_t out_caps_bytes, uint8_t* out_hash,
               uint32_t out_hash_bytes, uint32_t* out_version);

/* (E1) Atomically bind the trusted commitment table. Call after `bp_begin`,
 * before the first `bp_tick` and before `bp_cu_attach`; exactly one
 * successful bind per session. Every entry must match one already-counted v2
 * trusted setup on the full identity (program_id, version, package_hash,
 * program_epoch = generation, slot_address), and the receiver must re-derive
 * both supplied digests from the supplied byte streams. The whole table
 * validates BEFORE anything is committed: any reject leaves the session
 * functionally untouched. */
int bp_cu_bind_commits(struct CnSim* sim, uint32_t expected_abi_version,
                       uint32_t commit_struct_bytes,
                       const struct CnCuTrustedCommit* commits, uint32_t count);

/* (E1b) Arm the optional transport-only guard for this session: afterwards
 * bp_drive REFUSES launch-class CTRL G2T frames (the generated type indexes
 * sealed from cn_layout.json: RUN_BEGIN / TASK_PLAN / TASK_COMMIT /
 * TASK_COMMIT_FINAL) with CN_ERR_ARGS before anything is staged, while
 * PROGRAM-channel install traffic and every non-launch frame still flow.
 * Call after bp_begin and before the first tick; one-way (there is no
 * disarm); refuses on a non-CN_CU_NATIVE build. */
int bp_cu_set_transport_only(struct CnSim* sim, uint32_t expected_abi_version);

/* (E2) Atomically accept a table of versioned PROGRAM capability/setup
 * envelopes (the untrusted stream). Requires a prior successful bind. Every
 * envelope must match one counted v2 trusted setup on the full identity plus
 * placement, carry this build's library identity and provider-caps digests,
 * use a supported entry class, and equal the matched commitment's target and
 * policy digests. Pending UCE execution fails closed before any other check.
 * Returns CN_OK / CN_ERR_ARGS / CN_ERR_ABI / CN_ERR_STATE (see the reject
 * matrix via bp_cu_status). */
int bp_cu_attach(struct CnSim* sim, uint32_t expected_abi_version,
                 uint32_t envelope_struct_bytes,
                 const struct CnCuEnvelope* envelopes, uint32_t count);

/* (E3) Version+size-checked read-only status; never mutates state and writes
 * nothing on a size/version mismatch. */
int bp_cu_status(struct CnSim* sim, uint32_t expected_abi_version,
                 struct CnCuStatus* out, uint32_t out_bytes);

#ifdef __cplusplus
} /* extern "C" */
#endif

#endif /* CN_CU_H_ */
