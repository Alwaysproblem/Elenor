import V4Spec

/-! V4-06 formal specification for atomic dual-slot V4 (cn_cu_exec/v4) staging and commit
    discipline (`V4-06_v4_dual_slot_atomic`). Models concrete two-phase bind/attach transitions
    over exact A(0)->B(1) slot order, matching program_epoch, non-borrowing of R5/legacy
    commits, zero execution grant & zero retirements, exact shadow readback, and per-slot
    linked PC-window independence (Concern A). Imports sealed `V4Spec` without modifying it. -/
namespace CU.V4DualSlot
open CU.V4

inductive CommitKind where
  | legacy
  | r5
  | v4
  deriving DecidableEq

structure SlotEntry where
  slotId : Nat
  programId : Nat
  slotAddr : Nat
  epoch : Nat
  targetHash : Nat
  tableHash : Nat
  progressHash : Nat
  tableWords : Nat
  policyBytes : Nat
  textBytes : Nat
  semanticId : Nat
  pcWindowSalt : Nat
  kind : CommitKind
  counts : Counts
  validTable : Bool

structure LiveShadow where
  slot0 : SlotEntry
  slot1 : SlotEntry
  epoch : Nat
  targetHash : Nat

structure StagingState where
  live : Option LiveShadow
  bound : Option (SlotEntry × SlotEntry)
  executionGranted : Bool
  retirements : Nat

def initStaging : StagingState := ⟨none, none, false, 0⟩

def shapeBool (c : Counts) : Bool :=
  decide (1 ≤ c.bindings) &&
  decide (c.bindings ≤ c.actions) &&
  decide (c.actions ≤ 32) &&
  decide (1 ≤ c.views) &&
  decide (c.views ≤ 32) &&
  decide (3 * c.chains ≤ c.operations) &&
  decide (c.operations ≤ 32) &&
  decide (c.sourceLocks ≤ 32)

def fitsBool (policy text : Nat) (c : Counts) : Bool :=
  decide (0 < policy) &&
  decide (policy + 304 ≤ 8192) &&
  decide (0 < text) &&
  decide (text % 4 = 0) &&
  decide (2 * text ≤ 8192) &&
  shapeBool c

def kindAllowed (k : CommitKind) : Bool :=
  k == CommitKind.v4

def slotValidBool (slotIdx expectedEpoch expectedTarget : Nat) (e : SlotEntry) : Bool :=
  kindAllowed e.kind &&
  (e.slotId == slotIdx) &&
  (e.programId == slotIdx + 1) &&
  (e.slotAddr == 4096 * slotIdx) &&
  (e.epoch == expectedEpoch) &&
  (e.targetHash == expectedTarget) &&
  fitsBool e.policyBytes e.textBytes e.counts &&
  decide (36 ≤ words e.counts) &&
  decide (words e.counts ≤ 1501) &&
  (e.tableWords == words e.counts) &&
  e.validTable

def uploadMatchesPinBool (pin upload : SlotEntry) : Bool :=
  (upload.slotId == pin.slotId) &&
  (upload.programId == pin.programId) &&
  (upload.slotAddr == pin.slotAddr) &&
  (upload.epoch == pin.epoch) &&
  (upload.targetHash == pin.targetHash) &&
  (upload.tableHash == pin.tableHash) &&
  (upload.progressHash == pin.progressHash) &&
  (upload.tableWords == pin.tableWords) &&
  (upload.semanticId == pin.semanticId) &&
  (upload.kind == pin.kind)

def dualValidBool (expectedTarget : Nat) (a b : SlotEntry) : Bool :=
  (a.epoch == b.epoch) &&
  (a.semanticId == b.semanticId) &&
  slotValidBool 0 a.epoch expectedTarget a &&
  slotValidBool 1 a.epoch expectedTarget b

/-- Atomic dual-slot bind: validates both Slot A (0) and Slot B (1) in order before storing
    `bound`; any failure leaves the entire StagingState unchanged. -/
def bindAttempt (expectedTarget : Nat) (st : StagingState) (a b : SlotEntry) : StagingState :=
  if dualValidBool expectedTarget a b then
    { st with bound := some (a, b) }
  else
    st

/-- Atomic dual-slot attach: validates Slot A AND Slot B completely against the bound pins
    and V4 invariants before publishing `live`; any Slot-B failure preserves prior `live`
    (unstaged or already live) untouched and retires zero instructions. -/
def attachAttempt (expectedTarget : Nat) (st : StagingState) (ua ub : SlotEntry) : StagingState :=
  match st.bound with
  | none => st
  | some (ba, bb) =>
    let okA := slotValidBool 0 ua.epoch expectedTarget ua && uploadMatchesPinBool ba ua
    let okB := slotValidBool 1 ua.epoch expectedTarget ub && uploadMatchesPinBool bb ub &&
               (ua.epoch == ub.epoch) && (ua.semanticId == ub.semanticId)
    if okA && okB then
      { st with live := some ⟨ua, ub, ua.epoch, expectedTarget⟩ }
    else
      st

def readShadow (st : StagingState) (slot : Fin 2) : Option SlotEntry :=
  match st.live with
  | none => none
  | some sh => if slot.val = 0 then some sh.slot0 else some sh.slot1

inductive StagingStep (expectedTarget : Nat) : StagingState → StagingState → Prop where
  | bind {st a b} :
      StagingStep expectedTarget st (bindAttempt expectedTarget st a b)
  | attach {st ua ub} :
      StagingStep expectedTarget st (attachAttempt expectedTarget st ua ub)

inductive ReachStaging (expectedTarget : Nat) : StagingState → Prop where
  | init : ReachStaging expectedTarget initStaging
  | step {s t} : ReachStaging expectedTarget s → StagingStep expectedTarget s t →
      ReachStaging expectedTarget t

def liveWellFormed (expectedTarget : Nat) (sh : LiveShadow) : Prop :=
  sh.slot0.kind = CommitKind.v4 ∧
  sh.slot1.kind = CommitKind.v4 ∧
  sh.slot0.kind ≠ CommitKind.r5 ∧
  sh.slot1.kind ≠ CommitKind.r5 ∧
  sh.slot0.kind ≠ CommitKind.legacy ∧
  sh.slot1.kind ≠ CommitKind.legacy ∧
  sh.slot0.programId = 1 ∧
  sh.slot1.programId = 2 ∧
  sh.slot0.slotAddr = 0 ∧
  sh.slot1.slotAddr = 4096 ∧
  sh.slot0.epoch = sh.epoch ∧
  sh.slot1.epoch = sh.epoch ∧
  sh.slot0.targetHash = expectedTarget ∧
  sh.slot1.targetHash = expectedTarget ∧
  sh.slot0.semanticId = sh.slot1.semanticId ∧
  36 ≤ sh.slot0.tableWords ∧ 8 * sh.slot0.tableWords ≤ 12008 ∧
  36 ≤ sh.slot1.tableWords ∧ 8 * sh.slot1.tableWords ≤ 12008

/-- Fixed formal obligations for V4-06_v4_dual_slot_atomic verified by cold Lean 4.29.0 replay. -/
def DualSlotObligations : Prop :=
  -- 1. Zero execution grant and zero retirements across all reachable staging states
  (∀ target st, ReachStaging target st →
    st.executionGranted = false ∧ st.retirements = 0) ∧
  -- 2. Every live dual-slot shadow obeys strict V4-only kind, A(0)->B(1) order, epoch/target
  --    matching, semantic equivalence, and exact 36..1501 word / <= 12008 B bounds
  (∀ target st sh, ReachStaging target st → st.live = some sh → liveWellFormed target sh) ∧
  -- 3. Atomic Slot-B failure preservation (both unstaged live=none and already-live live=some prev)
  (∀ target st ua ub,
    slotValidBool 1 ua.epoch target ub = false →
    (attachAttempt target st ua ub).live = st.live ∧
    (attachAttempt target st ua ub).executionGranted = st.executionGranted ∧
    (attachAttempt target st ua ub).retirements = st.retirements) ∧
  -- 4. Order sensitivity: reversed B->A slot placement is unconditionally refused
  (∀ target a b,
    a.slotId = 0 → a.programId = 1 → a.slotAddr = 0 →
    b.slotId = 1 → b.programId = 2 → b.slotAddr = 4096 →
    dualValidBool target b a = false) ∧
  -- 5. Zero R5Commit or legacy Commit borrowing in bind or attach
  (∀ target st a b,
    (a.kind = CommitKind.r5 ∨ b.kind = CommitKind.r5 ∨
     a.kind = CommitKind.legacy ∨ b.kind = CommitKind.legacy) →
    bindAttempt target st a b = st ∧ attachAttempt target st a b = st) ∧
  -- 6. Exact shadow readback after a valid bind + attach sequence
  (∀ target st a b,
    dualValidBool target a b = true →
    let st1 := bindAttempt target st a b
    let st2 := attachAttempt target st1 a b
    readShadow st2 ⟨0, by omega⟩ = some a ∧ readShadow st2 ⟨1, by omega⟩ = some b) ∧
  -- 7. Concern A witness: valid dual-slot release with distinct per-slot linked PC offsets succeeds
  (∃ target a b,
    a.pcWindowSalt ≠ b.pcWindowSalt ∧
    dualValidBool target a b = true ∧
    let st1 := bindAttempt target initStaging a b
    let st2 := attachAttempt target st1 a b
    readShadow st2 ⟨0, by omega⟩ = some a ∧ readShadow st2 ⟨1, by omega⟩ = some b)

end CU.V4DualSlot
