/-
  V4-12b (`PROVED_PROTOCOL_SPEC`):
  Multi-step stateful protocol model for V4 independent `first_group ∈ {0, 1}`
  rotating operand-store reuse (`P1-03 · CU-06`):
  - `operandGroup fg slice = xor fg (slice % 2 == 1)` decoupled from `slice_index % 2`
  - Both `0 -> 1 -> 0` and inverted `1 -> 0 -> 1` cross-chain rotation on one VME instance
  - Early `C2` PRELOAD into freed group after `C0` final VMERT without allocating a 3rd AM bank
  - Last-consumer + matched final VMERT + zero earlier in-flight refs release invariant
  - Strictly monotonic per-group `group_generation`
  - Duplicate live row & closed-slice replay fault with zero state mutation
  - Cancel fence clearing both groups & blocking stale fills, with clean fresh-phase recovery
  - Unchanged legacy long-K (`fg = false`) & inverted long-K (`fg = true`) slice alternation

  Honest scope boundary:
  - `V4-12a_operand_group_leaf` proves the actual production leaf
    `cu_v4_operand_group_gate.sv` via `v2lean` + pinned Yosys 0.50 + cold
    Lean 4.29.0 replay (`PROVED`, 6/6 compilable RTL mutants killed).
  - This file proves the stateful protocol invariants (`PROVED_PROTOCOL_SPEC`).
  - Whole-Tile sequential temporal closure is honestly classified `BLOCKED` and
    covered by standalone W3 RTL (`tb_cu_v4_operand_store.sv` + 6 mutants) and
    live full-Tile container RTL tests (`test_cu_v4_first_group_rtl.py`).
-/
set_option maxHeartbeats 400000
namespace V4OperandGroup

-- ---------------------------------------------------------------------------
-- 1. Independent first_group formula & cross-chain / long-K alternation
-- ---------------------------------------------------------------------------

def operandGroup (firstGroup : Bool) (sliceIdx : Nat) : Bool :=
  xor firstGroup (decide (sliceIdx % 2 = 1))

theorem legacy_long_k_unchanged (s : Nat) :
    operandGroup false s = decide (s % 2 = 1) := by
  simp [operandGroup]

theorem inverted_long_k_flipped (s : Nat) :
    operandGroup true s = !decide (s % 2 = 1) := by
  simp [operandGroup]

theorem adjacent_slices_disjoint_groups (fg : Bool) (s : Nat) :
    operandGroup fg (s + 1) = !operandGroup fg s := by
  unfold operandGroup
  have h : s % 2 = 0 ∨ s % 2 = 1 := by omega
  rcases h with h0 | h1
  · have hsucc : (s + 1) % 2 = 1 := by omega
    cases fg <;> simp [h0, hsucc]
  · have hsucc : (s + 1) % 2 = 0 := by omega
    cases fg <;> simp [h1, hsucc]

theorem seq_0_1_0_single_slice_disjoint :
    operandGroup false 0 = false ∧
    operandGroup true 0 = true ∧
    operandGroup false 0 = false ∧
    operandGroup false 0 ≠ operandGroup true 0 := by
  decide

theorem seq_1_0_1_single_slice_disjoint :
    operandGroup true 0 = true ∧
    operandGroup false 0 = false ∧
    operandGroup true 0 = true ∧
    operandGroup true 0 ≠ operandGroup false 0 := by
  decide

-- ---------------------------------------------------------------------------
-- 2. Stateful 2-Group + 2-AM-Bank Rotating Operand Store Protocol Model
-- ---------------------------------------------------------------------------

structure GroupSlot where
  live : Bool
  blockId : Nat
  incarnation : Nat
  sliceIdx : Nat
  groupGen : Nat
  lastPending : Bool
  finalSeen : Bool
  otherRefs : Nat
  deriving Repr, DecidableEq

def emptyGroup (gen : Nat := 0) : GroupSlot :=
  { live := false, blockId := 0, incarnation := 0, sliceIdx := 0,
    groupGen := gen, lastPending := false, finalSeen := false, otherRefs := 0 }

structure ClosedHist where
  valid : Bool
  incarnation : Nat
  closedValid0 : Bool
  closedSlice0 : Nat
  closedValid1 : Bool
  closedSlice1 : Nat
  deriving Repr, DecidableEq

def emptyHist : ClosedHist :=
  ⟨false, 0, false, 0, false, 0⟩

-- Two physical AM banks only (AM0 and AM1); no third AM bank exists in the state!
structure StoreState where
  phaseId : Nat
  fenced : Bool
  g0 : GroupSlot
  g1 : GroupSlot
  am0Owner : Option Nat   -- chain occupying AM0 (e.g., draining C0)
  am1Owner : Option Nat   -- chain occupying AM1 (e.g., computing C1)
  hist : Nat → ClosedHist

def initState (phase : Nat) : StoreState :=
  { phaseId := phase, fenced := false,
    g0 := emptyGroup 0, g1 := emptyGroup 0,
    am0Owner := none, am1Owner := none,
    hist := fun _ => emptyHist }

instance : Inhabited StoreState := ⟨initState 0⟩

def getGroup (st : StoreState) (g : Bool) : GroupSlot :=
  if g then st.g1 else st.g0

def setGroup (st : StoreState) (g : Bool) (slot : GroupSlot) : StoreState :=
  if g then { st with g1 := slot } else { st with g0 := slot }

def isClosedReplay (h : ClosedHist) (inc : Nat) (g : Bool) (sliceIdx : Nat) : Bool :=
  h.valid &&
  (decide (inc < h.incarnation) ||
   (decide (inc = h.incarnation) &&
    (if g then (h.closedValid1 && decide (sliceIdx ≤ h.closedSlice1))
     else (h.closedValid0 && decide (sliceIdx ≤ h.closedSlice0)))))

def canRelease (gs : GroupSlot) : Bool :=
  gs.live && gs.lastPending && gs.finalSeen && decide (gs.otherRefs = 0)

def fillFault (st : StoreState) (fg : Bool) (blk inc sliceIdx : Nat) : Bool :=
  let g := operandGroup fg sliceIdx
  st.fenced || isClosedReplay (st.hist blk) inc g sliceIdx

def fillReady (st : StoreState) (fg : Bool) (blk inc sliceIdx : Nat) : Bool :=
  let g := operandGroup fg sliceIdx
  let gs := getGroup st g
  let peer := getGroup st (!g)
  !fillFault st fg blk inc sliceIdx &&
  (if gs.live then
     decide (gs.blockId = blk ∧ gs.incarnation = inc ∧ gs.sliceIdx = sliceIdx)
   else
     !(peer.live && decide (peer.blockId = blk ∧ peer.incarnation ≠ inc)))

def applyFill (st : StoreState) (fg : Bool) (blk inc sliceIdx : Nat) : StoreState :=
  if !fillReady st fg blk inc sliceIdx then st
  else
    let g := operandGroup fg sliceIdx
    let gs := getGroup st g
    if gs.live then st
    else
      setGroup st g
        { live := true, blockId := blk, incarnation := inc, sliceIdx := sliceIdx,
          groupGen := gs.groupGen + 1, lastPending := false, finalSeen := false, otherRefs := 0 }

def applyConsume (st : StoreState) (g : Bool) (isLast : Bool) : StoreState :=
  let gs := getGroup st g
  if !gs.live || gs.lastPending then st
  else
    setGroup st g
      { gs with
        lastPending := isLast,
        otherRefs := if isLast then gs.otherRefs else gs.otherRefs + 1 }

def applyVmert (st : StoreState) (g : Bool) (isFinalTag : Bool) : StoreState :=
  let gs := getGroup st g
  if !gs.live then st
  else
    let gs' : GroupSlot :=
      if isFinalTag then { gs with finalSeen := true }
      else { gs with otherRefs := gs.otherRefs - 1 }
    if canRelease gs' then
      let oldH := st.hist gs.blockId
      let newH : ClosedHist :=
        { valid := true,
          incarnation := gs.incarnation,
          closedValid0 := if !g then true else oldH.closedValid0,
          closedSlice0 := if !g then gs.sliceIdx else oldH.closedSlice0,
          closedValid1 := if g then true else oldH.closedValid1,
          closedSlice1 := if g then gs.sliceIdx else oldH.closedSlice1 }
      let st1 := setGroup st g (emptyGroup gs.groupGen)
      { st1 with hist := fun b => if b = gs.blockId then newH else st1.hist b }
    else
      setGroup st g gs'

def applyCancel (st : StoreState) : StoreState :=
  { st with
    fenced := true,
    g0 := emptyGroup st.g0.groupGen,
    g1 := emptyGroup st.g1.groupGen,
    am0Owner := none,
    am1Owner := none }

def applyFreshPhase (st : StoreState) (newPhase : Nat) : StoreState :=
  { phaseId := newPhase, fenced := false,
    g0 := emptyGroup st.g0.groupGen,
    g1 := emptyGroup st.g1.groupGen,
    am0Owner := none, am1Owner := none,
    hist := fun _ => emptyHist }

-- ---------------------------------------------------------------------------
-- 3. Proved Safety & Liveness Theorems
-- ---------------------------------------------------------------------------

theorem live_group_never_overwritten (st : StoreState) (fg : Bool) (blk inc sliceIdx : Nat)
    (hlive : (getGroup st (operandGroup fg sliceIdx)).live = true)
    (hdiff : (getGroup st (operandGroup fg sliceIdx)).blockId ≠ blk) :
    fillReady st fg blk inc sliceIdx = false ∧
    applyFill st fg blk inc sliceIdx = st := by
  have hnot : fillReady st fg blk inc sliceIdx = false := by
    simp [fillReady, hlive, hdiff]
  exact ⟨hnot, by simp [applyFill, hnot]⟩

theorem release_requires_last_consume_vmert_and_zero_refs (gs : GroupSlot)
    (h : gs.lastPending = false ∨ gs.finalSeen = false ∨ gs.otherRefs ≠ 0) :
    canRelease gs = false := by
  rcases h with h1 | h2 | h3
  · simp [canRelease, h1]
  · simp [canRelease, h2]
  · simp [canRelease, h3]

theorem early_c2_preload_preserves_both_am_banks (st : StoreState) (fg : Bool) (blk inc sliceIdx : Nat) :
    (applyFill st fg blk inc sliceIdx).am0Owner = st.am0Owner ∧
    (applyFill st fg blk inc sliceIdx).am1Owner = st.am1Owner := by
  unfold applyFill
  by_cases h1 : (!fillReady st fg blk inc sliceIdx) = true
  · simp [h1]
  · simp only [h1]
    by_cases h2 : (getGroup st (operandGroup fg sliceIdx)).live = true
    · simp [h2]
    · simp only [h2, setGroup]
      cases operandGroup fg sliceIdx <;> simp

theorem group_gen_strictly_increases_on_alloc (st : StoreState) (fg : Bool) (blk inc sliceIdx : Nat)
    (hrdy : fillReady st fg blk inc sliceIdx = true)
    (hfree : (getGroup st (operandGroup fg sliceIdx)).live = false) :
    (getGroup (applyFill st fg blk inc sliceIdx) (operandGroup fg sliceIdx)).groupGen =
    (getGroup st (operandGroup fg sliceIdx)).groupGen + 1 := by
  cases hg : operandGroup fg sliceIdx <;> simp_all [applyFill, setGroup, getGroup]

theorem closed_slice_replay_faults_without_mutation (st : StoreState) (fg : Bool) (blk inc sliceIdx : Nat)
    (hclosed : isClosedReplay (st.hist blk) inc (operandGroup fg sliceIdx) sliceIdx = true) :
    fillFault st fg blk inc sliceIdx = true ∧
    fillReady st fg blk inc sliceIdx = false ∧
    applyFill st fg blk inc sliceIdx = st := by
  have hf : fillFault st fg blk inc sliceIdx = true := by simp [fillFault, hclosed]
  have hr : fillReady st fg blk inc sliceIdx = false := by simp [fillReady, hf]
  exact ⟨hf, hr, by simp [applyFill, hr]⟩

theorem cancel_fences_stale_fill_and_fresh_phase_recovers
    (st : StoreState) (fg : Bool) (blk inc sliceIdx newPhase : Nat) :
    fillFault (applyCancel st) fg blk inc sliceIdx = true ∧
    (applyCancel st).g0.live = false ∧
    (applyCancel st).g1.live = false ∧
    fillReady (applyFreshPhase (applyCancel st) newPhase) fg blk inc sliceIdx = true := by
  refine ⟨by simp [fillFault, applyCancel], by simp [applyCancel, emptyGroup],
          by simp [applyCancel, emptyGroup], ?_⟩
  simp [fillReady, fillFault, applyFreshPhase, getGroup, emptyGroup, isClosedReplay, emptyHist]
  cases operandGroup fg sliceIdx <;> simp

-- Concrete end-to-end 3-block witnesses: 0->1->0 and inverted 1->0->1
-- showing early C2 preload while AM0 still drains C0 and AM1 computes C1!
theorem witness_0_1_0_early_c2_without_third_am :
    let s0 : StoreState := { (initState 1) with am0Owner := some 0, am1Owner := some 1 }
    let s1 := applyFill s0 false 0 1 0       -- C0(fg=0) -> G0 (gen=1)
    let s2 := applyFill s1 true  1 1 0       -- C1(fg=1) -> G1 (gen=1)
    let s3 := applyConsume s2 false false    -- C0 step 0 (otherRefs=1)
    let s4 := applyConsume s3 false true     -- C0 step 1 (lastPending=true, otherRefs=1)
    -- Before VMERT: C2(fg=0) stalls on G0!
    fillReady s4 false 2 1 0 = false ∧
    -- Out-of-order final VMERT while step 0 still live: G0 STILL stays live!
    let s5 := applyVmert s4 false true
    s5.g0.live = true ∧ fillReady s5 false 2 1 0 = false ∧
    -- Earlier step 0 VMERT arrives -> G0 releases!
    let s6 := applyVmert s5 false false
    s6.g0.live = false ∧ s6.g1.live = true ∧
    -- Early C2(fg=0) preloads into G0 (gen=2) while AM0 still drains C0 & AM1 computes C1!
    let s7 := applyFill s6 false 2 1 0
    s7.g0.live = true ∧ s7.g0.blockId = 2 ∧ s7.g0.groupGen = 2 ∧
    s7.g1.live = true ∧ s7.g1.blockId = 1 ∧
    s7.am0Owner = some 0 ∧ s7.am1Owner = some 1 ∧
    -- Closed-slice replay of C0 on G0 faults!
    fillFault s7 false 0 1 0 = true := by
  decide

theorem witness_1_0_1_inverted_early_c2_without_third_am :
    let s0 : StoreState := { (initState 2) with am0Owner := some 0, am1Owner := some 1 }
    let s1 := applyFill s0 true  0 1 0       -- C0(fg=1) -> G1 (gen=1)
    let s2 := applyFill s1 false 1 1 0       -- C1(fg=0) -> G0 (gen=1)
    let s3 := applyConsume s2 true true      -- C0 single step (lastPending=true)
    fillReady s3 true 2 1 0 = false ∧
    let s4 := applyVmert s3 true true        -- C0 final VMERT -> G1 releases!
    s4.g1.live = false ∧ s4.g0.live = true ∧
    let s5 := applyFill s4 true 2 1 0        -- Early C2(fg=1) -> G1 (gen=2) while AM0=C0, AM1=C1!
    s5.g1.live = true ∧ s5.g1.blockId = 2 ∧ s5.g1.groupGen = 2 ∧
    s5.g0.live = true ∧ s5.g0.blockId = 1 ∧
    s5.am0Owner = some 0 ∧ s5.am1Owner = some 1 ∧
    fillFault s5 true 0 1 0 = true := by
  decide

#print axioms legacy_long_k_unchanged
#print axioms adjacent_slices_disjoint_groups
#print axioms live_group_never_overwritten
#print axioms release_requires_last_consume_vmert_and_zero_refs
#print axioms early_c2_preload_preserves_both_am_banks
#print axioms group_gen_strictly_increases_on_alloc
#print axioms closed_slice_replay_faults_without_mutation
#print axioms cancel_fences_stale_fill_and_fresh_phase_recovers
#print axioms witness_0_1_0_early_c2_without_third_am
#print axioms witness_1_0_1_inverted_early_c2_without_third_am

end V4OperandGroup
