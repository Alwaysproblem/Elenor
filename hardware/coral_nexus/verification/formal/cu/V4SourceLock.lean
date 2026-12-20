/-
  V4-11b (`PROVED_PROTOCOL_SPEC`):
  Multi-step stateful protocol model for unified external/local source-lock
  authorization, ordinary-VLE bypass, single-table local byte provenance with
  unaligned scalar expansion and foreign-PC/MOVE clobber, 32-slot external MOVE
  pool decoupled from `event_id` with permanent `alloc_key` wait latch,
  `phase_closed_mask` + `sl_done_now` same-phase loop prefetch & reclamation,
  symmetric `temporal_excl_mask` with `spansOverlap`, age-ordered local
  `store_hold_o`, split cross-line 2-beat reassembly, and untaken-branch closure.

  Honest scope boundary:
  - `V4-11a_source_lock_leaf` proves the actual production leaf
    `cu_v4_source_lock_gate.sv` via `v2lean` + pinned Yosys 0.50 + cold
    Lean 4.29.0 replay (`PROVED`).
  - This file proves the stateful protocol-level invariants (`PROVED_PROTOCOL_SPEC`).
  - Whole-Tile sequential temporal closure is honestly classified `BLOCKED` and
    covered by standalone W3 RTL (`tb_cu_v4_operand_ingress.sv` + 6 mutants) and
    live full-Tile container RTL tests (`test_cu_v4_source_lock_rtl.py`).
-/
set_option maxHeartbeats 400000
namespace V4SourceLock

-- ---------------------------------------------------------------------------
-- 1. Single-table local byte provenance, unaligned stores, clobber & release
-- ---------------------------------------------------------------------------

structure ByteProv where
  valid : Bool
  pc : Nat
  deriving Repr, DecidableEq

abbrev LocTable := Nat → ByteProv

def emptyLocTable : LocTable := fun _ => ⟨false, 0⟩

def applyScalarStore (tbl : LocTable) (addr bc pc : Nat) (pcOk : Bool) : LocTable :=
  fun off =>
    if addr ≤ off ∧ off < addr + bc then
      if pcOk then ⟨true, pc⟩ else ⟨false, 0⟩
    else tbl off

def applyMoveClobber (tbl : LocTable) (lo hi : Nat) : LocTable :=
  fun off =>
    if lo ≤ off ∧ off < hi then ⟨false, (tbl off).pc⟩ else tbl off

def applyReleaseClear (tbl : LocTable) (lo hi : Nat) (keep : Nat → Bool) : LocTable :=
  fun off =>
    if lo ≤ off ∧ off < hi ∧ !(keep off) then ⟨false, (tbl off).pc⟩ else tbl off

def byteProvOk (tbl : LocTable) (off pcBeg pcEnd : Nat) : Prop :=
  (tbl off).valid = true ∧ pcBeg ≤ (tbl off).pc ∧ (tbl off).pc < pcEnd

def rowProvOk (tbl : LocTable) (rowLo rowHi pcBeg pcEnd : Nat) : Prop :=
  ∀ off, rowLo ≤ off → off < rowHi → byteProvOk tbl off pcBeg pcEnd

theorem unaligned_scalar_store_marks_all_bytes
    (tbl : LocTable) (addr bc pc pcBeg pcEnd : Nat)
    (hPcBeg : pcBeg ≤ pc) (hPcEnd : pc < pcEnd) :
    rowProvOk (applyScalarStore tbl addr bc pc true) addr (addr + bc) pcBeg pcEnd := by
  intro off hLo hHi
  unfold byteProvOk applyScalarStore
  have hIn : addr ≤ off ∧ off < addr + bc := ⟨hLo, hHi⟩
  simp [hIn, hPcBeg, hPcEnd]

theorem foreign_pc_clobbers_local_provenance
    (tbl : LocTable) (rowLo rowHi pcBeg pcEnd addr bc fpc : Nat)
    (hForeign : fpc < pcBeg ∨ pcEnd ≤ fpc)
    (off : Nat) (hInRow : rowLo ≤ off ∧ off < rowHi)
    (hInStore : addr ≤ off ∧ off < addr + bc) :
    ¬ rowProvOk (applyScalarStore tbl addr bc fpc true) rowLo rowHi pcBeg pcEnd := by
  intro hOk
  have hB := hOk off hInRow.1 hInRow.2
  unfold byteProvOk applyScalarStore at hB
  simp [hInStore] at hB
  omega

theorem inbound_move_clobbers_local_provenance
    (tbl : LocTable) (rowLo rowHi pcBeg pcEnd mLo mHi : Nat)
    (off : Nat) (hInRow : rowLo ≤ off ∧ off < rowHi)
    (hInMove : mLo ≤ off ∧ off < mHi) :
    ¬ rowProvOk (applyMoveClobber tbl mLo mHi) rowLo rowHi pcBeg pcEnd := by
  intro hOk
  have hB := hOk off hInRow.1 hInRow.2
  unfold byteProvOk applyMoveClobber at hB
  simp [hInMove] at hB

theorem disjoint_store_preserves_local_provenance
    (tbl : LocTable) (rowLo rowHi pcBeg pcEnd addr bc pc : Nat) (pcOk : Bool)
    (hDisj : addr + bc ≤ rowLo ∨ rowHi ≤ addr)
    (hPrev : rowProvOk tbl rowLo rowHi pcBeg pcEnd) :
    rowProvOk (applyScalarStore tbl addr bc pc pcOk) rowLo rowHi pcBeg pcEnd := by
  intro off hLo hHi
  have hOut : ¬ (addr ≤ off ∧ off < addr + bc) := by omega
  unfold byteProvOk applyScalarStore
  simp [hOut]
  exact hPrev off hLo hHi

theorem shared_peer_release_preserves_unordered_peer_bytes
    (tbl : LocTable) (lo hi peerLo peerHi pcBeg pcEnd : Nat)
    (keep : Nat → Bool)
    (hKeepPeer : ∀ off, peerLo ≤ off → off < peerHi → keep off = true)
    (hPrev : rowProvOk tbl peerLo peerHi pcBeg pcEnd) :
    rowProvOk (applyReleaseClear tbl lo hi keep) peerLo peerHi pcBeg pcEnd := by
  intro off hLo hHi
  have hk := hKeepPeer off hLo hHi
  unfold byteProvOk applyReleaseClear
  simp [hk]
  exact hPrev off hLo hHi

theorem non_peer_release_clears_lock_bytes
    (tbl : LocTable) (lo hi pcBeg pcEnd : Nat) (keep : Nat → Bool)
    (off : Nat) (hIn : lo ≤ off ∧ off < hi) (hNoKeep : keep off = false) :
    ¬ byteProvOk (applyReleaseClear tbl lo hi keep) off pcBeg pcEnd := by
  intro hB
  unfold byteProvOk applyReleaseClear at hB
  simp [hIn, hNoKeep] at hB

-- ---------------------------------------------------------------------------
-- 2. 32-slot external MOVE pool decoupled from event_id + exact alloc_key latch
-- ---------------------------------------------------------------------------

structure EventKey where
  eventId : Nat
  seq : Nat
  evGen : Nat
  deriving Repr, DecidableEq

structure ExtSlot where
  valid : Bool
  waited : Bool
  key : EventKey
  deriving Repr, DecidableEq

def latchWait (s : ExtSlot) (relKey : EventKey) : ExtSlot :=
  if s.valid && decide (s.key = relKey) then { s with waited := true } else s

abbrev Pool := Nat → ExtSlot

def allocSlot (pool : Pool) (slotIdx : Nat) (k : EventKey) : Pool :=
  fun idx => if idx = slotIdx then ⟨true, false, k⟩ else pool idx

def applyWaitPool (pool : Pool) (relKey : EventKey) : Pool :=
  fun idx => latchWait (pool idx) relKey

theorem decoupled_pool_allows_same_event_overlap
    (pool : Pool) (s0 s1 : Nat) (hNe : s0 ≠ s1) (ev seq0 seq1 g : Nat) (hSeqNe : seq0 ≠ seq1) :
    let p1 := allocSlot (allocSlot pool s0 ⟨ev, seq0, g⟩) s1 ⟨ev, seq1, g⟩
    let p2 := applyWaitPool (applyWaitPool p1 ⟨ev, seq0, g⟩) ⟨ev, seq1, g⟩
    (p2 s0).valid = true ∧ (p2 s0).waited = true ∧
    (p2 s1).valid = true ∧ (p2 s1).waited = true := by
  have hSeqSym : seq1 ≠ seq0 := Ne.symm hSeqNe
  simp [allocSlot, applyWaitPool, latchWait, hNe, hSeqSym]

theorem wait_latch_permanent_across_resubmit
    (pool : Pool) (s0 s1 : Nat) (hNe : s0 ≠ s1) (k1 : EventKey)
    (hW0 : (pool s0).waited = true) :
    (allocSlot pool s1 k1 s0).waited = true := by
  simp [allocSlot, hNe, hW0]

theorem wait_release_matches_exact_key_only
    (s : ExtSlot) (relKey : EventKey) (hNe : s.key ≠ relKey) (hNotW : s.waited = false) :
    (latchWait s relKey).waited = false := by
  simp [latchWait, hNe, hNotW]

-- ---------------------------------------------------------------------------
-- 3. phase_closed_mask + sl_done_now: loop prefetch & untaken branch closure
-- ---------------------------------------------------------------------------

def moveOfferEligible (phaseClosed : Bool) : Bool := !phaseClosed
def canClaimNow (doneNow waited unclaimed : Bool) : Bool := !doneNow && waited && !unclaimed
def unclaimedActivePhaseProtect (inActPhase doneNow valid unclaimed : Bool) : Bool :=
  inActPhase && !doneNow && valid && unclaimed

theorem loop_prefetch_in_done_incarnation_eligible_and_deferred :
    moveOfferEligible false = true ∧
    canClaimNow true true false = false ∧
    unclaimedActivePhaseProtect true true true true = false ∧
    canClaimNow false true false = true ∧
    unclaimedActivePhaseProtect true false true true = true := by
  decide

def slotHasFutureElig (elig unclaimed : Nat → Bool) (lockPhase : Nat → Nat)
    (closedPhase : Nat → Bool) (locks : List Nat) : Bool :=
  locks.any (fun sl => elig sl && unclaimed sl && !closedPhase (lockPhase sl))

theorem closed_phase_reclaims_untaken_branch
    (elig unclaimed : Nat → Bool) (lockPhase : Nat → Nat) (closedPhase : Nat → Bool)
    (locks : List Nat)
    (hAllClosed : ∀ sl ∈ locks, elig sl = true → closedPhase (lockPhase sl) = true) :
    slotHasFutureElig elig unclaimed lockPhase closedPhase locks = false := by
  unfold slotHasFutureElig
  rw [List.any_eq_false]
  intro sl hMem
  cases hE : elig sl
  · simp
  · have hC := hAllClosed sl hMem hE
    simp [hC]

-- ---------------------------------------------------------------------------
-- 4. Symmetric temporal_excl_mask with spansOverlap
-- ---------------------------------------------------------------------------

def spansOverlap (lo1 hi1 lo2 hi2 : Nat) : Bool :=
  decide (lo1 < hi2 ∧ lo2 < hi1)

def temporalExcl (ov ca12 ca21 sameDynLoc : Bool) : Bool :=
  ov && (ca12 || ca21 || sameDynLoc)

theorem spansOverlap_sym (lo1 hi1 lo2 hi2 : Nat) :
    spansOverlap lo1 hi1 lo2 hi2 = spansOverlap lo2 hi2 lo1 hi1 := by
  unfold spansOverlap
  by_cases h : lo1 < hi2 ∧ lo2 < hi1
  · simp [h]
  · have h' : ¬ (lo2 < hi1 ∧ lo1 < hi2) := fun ⟨a, b⟩ => h ⟨b, a⟩
    simp [h, h']

theorem temporalExcl_sym (ov ca12 ca21 sameDynLoc : Bool) :
    temporalExcl ov ca12 ca21 sameDynLoc = temporalExcl ov ca21 ca12 sameDynLoc := by
  cases ov <;> cases ca12 <;> cases ca21 <;> cases sameDynLoc <;> rfl

theorem disjoint_cross_phase_spans_never_excluded (ca12 ca21 sameDynLoc : Bool) :
    temporalExcl false ca12 ca21 sameDynLoc = false := by
  simp [temporalExcl]

theorem concurrent_unordered_same_phase_subslice_allowed (ov : Bool) :
    temporalExcl ov false false false = false := by
  simp [temporalExcl]

theorem identical_dynamic_overlap_excluded (ca12 ca21 : Bool) :
    temporalExcl true ca12 ca21 true = true := by
  simp [temporalExcl]

-- ---------------------------------------------------------------------------
-- 5. Age-ordered local store_hold_o: deadlock-freedom vs WAR safety
-- ---------------------------------------------------------------------------

def modDiff32 (b a : Nat) : Nat :=
  (b % 2^32 + 2^32 - a % 2^32) % 2^32

def opOlder (a b : Nat) : Bool :=
  decide (modDiff32 b a ≠ 0 ∧ modDiff32 b a < 2^31)

def localStoreBlock (active : Bool) (storeSeq firstReadSeq : Nat) : Bool :=
  active && !opOlder storeSeq firstReadSeq

theorem opOlder_antisym (a b : Nat) (h : opOlder a b = true) :
    opOlder b a = false := by
  unfold opOlder modDiff32 at h ⊢
  rw [decide_eq_true_eq] at h
  rw [decide_eq_false_iff_not]
  omega

theorem older_producer_store_never_deadlocks (storeSeq firstReadSeq : Nat)
    (hOlder : opOlder storeSeq firstReadSeq = true) :
    localStoreBlock true storeSeq firstReadSeq = false := by
  simp [localStoreBlock, hOlder]

theorem younger_war_store_always_blocked (storeSeq firstReadSeq : Nat)
    (hYounger : opOlder firstReadSeq storeSeq = true) :
    localStoreBlock true storeSeq firstReadSeq = true := by
  have hNot : opOlder storeSeq firstReadSeq = false := opOlder_antisym firstReadSeq storeSeq hYounger
  simp [localStoreBlock, hNot]

-- ---------------------------------------------------------------------------
-- 6. Split cross-line 2-beat reassembly (order-independent exact byte identity)
-- ---------------------------------------------------------------------------

def splitAssemble (loLine hiLine : Nat → Nat) (off n0 rowBytes : Nat) : Nat → Nat :=
  fun b =>
    if b < n0 then loLine (off + b)
    else if b < rowBytes then hiLine (b - n0)
    else 0

theorem split_reassembly_exact (mem : Nat → Nat) (lineBase off rowBytes : Nat)
    (hOff : 0 < off ∧ off < 32) :
    let n0 := 32 - off
    let loLine := fun k => mem (lineBase + k)
    let hiLine := fun k => mem (lineBase + 32 + k)
    ∀ b, b < rowBytes → splitAssemble loLine hiLine off n0 rowBytes b = mem (lineBase + off + b) := by
  intro n0 loLine hiLine b hB
  unfold splitAssemble
  by_cases h0 : b < n0
  · simp [h0, loLine, Nat.add_assoc]
  · simp only [h0, ↓reduceIte, hB, hiLine]
    congr 1
    omega

theorem split_reassembly_zero_pads_upper_bytes (loLine hiLine : Nat → Nat) (off n0 rowBytes b : Nat)
    (hUpper : rowBytes ≤ b) (hN0 : n0 ≤ rowBytes) :
    splitAssemble loLine hiLine off n0 rowBytes b = 0 := by
  unfold splitAssemble
  have h1 : ¬ (b < n0) := by omega
  have h2 : ¬ (b < rowBytes) := by omega
  simp [h1, h2]

end V4SourceLock
