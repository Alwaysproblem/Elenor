import CapacityReview

/-! V4-02 formal specification for cn_cu_setup_policy/v4, cn_cu_exec/v4, unified source locks,
    independent first_group rotation, N=1 dual-bank unique-parent windows, and W1 MATRIX_LAST_USE
    credit conservation. Natural counts are proved before any cast; interface proof grants no
    execution, physical N-way availability, D-variant, or W7 performance authority. -/
namespace CU.V4
open CU.CapacityReview

structure Counts where
  bindings : Nat
  actions : Nat
  operations : Nat
  views : Nat
  chains : Nat
  sourceLocks : Nat

def shape (c : Counts) : Prop :=
  1 ≤ c.bindings ∧ c.bindings ≤ c.actions ∧ c.actions ≤ 32 ∧
  1 ≤ c.views ∧ c.views ≤ 32 ∧ 3 * c.chains ≤ c.operations ∧ c.operations ≤ 32 ∧
  c.sourceLocks ≤ 32

def words (c : Counts) : Nat :=
  13 + 3 * c.bindings + 14 * c.actions + 8 * c.operations +
  6 * c.views + 24 * c.chains + 8 * c.sourceLocks

/-- Three independent size domains: policy envelope (7888 B), ITCM slot text (4096 B),
    and binary exec table counts (max 1501 words / 12008 B). -/
def fits (policy text : Nat) (c : Counts) : Prop :=
  0 < policy ∧ policy + 304 ≤ 8192 ∧
  0 < text ∧ text % 4 = 0 ∧ 2 * text ≤ 8192 ∧
  shape c

abbrev Word := Fin (2 ^ 64)

inductive ProducerKind where
  | externalMove
  | localFrame
  deriving DecidableEq

/-- Unified external/local source lock identity key (Plan §4.2). -/
structure SourceLockKey (Owner : Type) where
  owner : Owner
  frameGen : Word
  view : Word
  epoch : Word
  producerKind : ProducerKind
  producerVersion : Word
  offset : Word
  len : Word

def sourceKey {Owner : Type} (k : SourceLockKey Owner) :
    Owner × ProducerKind × List Nat :=
  (k.owner, k.producerKind,
    [k.frameGen.val, k.view.val, k.epoch.val, k.producerVersion.val, k.offset.val, k.len.val])

/-- Independent first_group rotation (P1-03): g = (first_group + slice_index) mod 2. -/
def groupOf (firstGroup slice : Nat) : Nat :=
  (firstGroup + slice) % 2

/-- Non-substitutable operand group identity tuple (Plan §4.3). -/
structure GroupKey (Owner : Type) where
  owner : Owner
  block : Word
  chainIncarnation : Word
  sliceIndex : Word
  groupGen : Word

def groupTuple {Owner : Type} (g : GroupKey Owner) : Owner × List Nat :=
  (g.owner, [g.block.val, g.chainIncarnation.val, g.sliceIndex.val, g.groupGen.val])

/-- N=1 dual-bank parent authorization window without SELECT CSR (P1-04). -/
structure ParentWindow where
  phase : Nat
  step : Nat
  bank : Fin 2
  pcBegin : Nat
  pcEnd : Nat

def windowContains (w : ParentWindow) (phase step pc : Nat) : Prop :=
  w.phase = phase ∧ w.step = step ∧ w.pcBegin ≤ pc ∧ pc < w.pcEnd

def disjointSamePhaseStep (a b : ParentWindow) : Prop :=
  a.phase = b.phase → a.step = b.step → (a.pcEnd ≤ b.pcBegin ∨ b.pcEnd ≤ a.pcBegin)

/-- Generation advancement with strict settlement gate and no silent wrap. -/
def nextGeneration (g : Word) : Option Word :=
  if h : g.val + 1 < 2 ^ 64 then some ⟨g.val + 1, h⟩ else none

def reuse (g : Word) (unsettled : Nat) : Option Word :=
  if unsettled = 0 then nextGeneration g else none

/-- Two-Context W1 ticket state tracking base credits (4) + matrix pairs (2 credits/pair)
    and irreversible MATRIX_LAST_USE receipt accounting (P2-01). -/
structure SlotTicket where
  occupied : Bool
  generation : Nat
  activePairs : Nat
  lastUseLocked : Bool
  lastUseAcked : Bool
  finalPhase : Nat
  deriving DecidableEq

def slotPairs (s : SlotTicket) : Nat :=
  if s.occupied then s.activePairs else 0

def slotTerminals (s : SlotTicket) : Nat :=
  if s.occupied then 4 + 2 * s.activePairs else 0

structure W1State where
  slot0 : SlotTicket
  slot1 : SlotTicket

def emptySlot : SlotTicket := ⟨false, 0, 0, false, false, 0⟩
def initW1 : W1State := ⟨emptySlot, emptySlot⟩

def totalPairs (st : W1State) : Nat := slotPairs st.slot0 + slotPairs st.slot1
def totalTerminals (st : W1State) : Nat := slotTerminals st.slot0 + slotTerminals st.slot1

def w1Safe (n : Nat) (st : W1State) : Prop :=
  totalPairs st ≤ n ∧ totalTerminals st ≤ 2 * n + 8 ∧ totalTerminals st < 2 ^ 5

/-- Apply a MATRIX_LAST_USE receipt to one slot ticket: requires occupied, positive activePairs,
    matching generation, exact finalPhase, and not already locked; duplicates are no-ops.
    Scope note: multi-cycle unacknowledged MATRIX_LAST_USE vs cancel/rollback race is proved in V4-15. -/
def applyLastUse (s : SlotTicket) (gen phase : Nat) : SlotTicket :=
  if s.occupied && (s.activePairs > 0) && (gen == s.generation) &&
     (phase == s.finalPhase) && !s.lastUseLocked then
    { s with activePairs := 0, lastUseLocked := true, lastUseAcked := true }
  else
    s

/-- Atomic cancel or retire clears the slot completely regardless of prior lastUse state. -/
def clearSlot (s : SlotTicket) : SlotTicket :=
  { emptySlot with generation := s.generation + 1 }

/-- Legal W1 transitions for N in 1..4 across the two fixed Context slots. -/
inductive W1Step (n : Nat) : W1State → W1State → Prop where
  | admit0 {st pairs finalPhase} :
      st.slot0.occupied = false →
      pairs ≤ (if n ≤ 2 then 1 else 2) →
      pairs + slotPairs st.slot1 ≤ n →
      (4 + 2 * pairs) + slotTerminals st.slot1 ≤ 2 * n + 8 →
      W1Step n st
        { st with slot0 := ⟨true, st.slot0.generation + 1, pairs, false, false, finalPhase⟩ }
  | admit1 {st pairs finalPhase} :
      st.slot1.occupied = false →
      pairs ≤ (if n ≤ 2 then 1 else 2) →
      slotPairs st.slot0 + pairs ≤ n →
      slotTerminals st.slot0 + (4 + 2 * pairs) ≤ 2 * n + 8 →
      W1Step n st
        { st with slot1 := ⟨true, st.slot1.generation + 1, pairs, false, false, finalPhase⟩ }
  | lastUse0 {st gen phase} :
      W1Step n st { st with slot0 := applyLastUse st.slot0 gen phase }
  | lastUse1 {st gen phase} :
      W1Step n st { st with slot1 := applyLastUse st.slot1 gen phase }
  | retireOrCancel0 {st} :
      W1Step n st { st with slot0 := clearSlot st.slot0 }
  | retireOrCancel1 {st} :
      W1Step n st { st with slot1 := clearSlot st.slot1 }

inductive ReachW1 (n : Nat) : W1State → Prop where
  | init : ReachW1 n initW1
  | step {a b} : ReachW1 n a → W1Step n a b → ReachW1 n b

structure Traffic where
  consumed : Nat
  arrived : Nat
  issued : Nat

def safeStep (capacity : Nat) (s : Ledger) (t : Traffic) : Prop :=
  t.consumed ≤ s.occupied ∧ t.arrived ≤ s.reserved ∧
  s.occupied + s.reserved + t.issued ≤ capacity + t.consumed

def advance (s : Ledger) (t : Traffic) : Ledger := tick s t.consumed t.arrived t.issued

inductive Reach (capacity : Nat) : Ledger → Prop where
  | reset : Reach capacity ⟨0, 0⟩
  | step {s t} : Reach capacity s → safeStep capacity s t → Reach capacity (advance s t)

/-- Fixed formal obligations checked by independent cold Lean 4.29.0 replay. -/
def Obligations : Prop :=
  -- 1. Three independent size domains and 11-bit table word index/count bound
  (∀ c policy text, fits policy text c →
    policy ≤ 7888 ∧ text ≤ 4096 ∧ c.chains ≤ 10 ∧
    words c ≤ 1501 ∧ 8 * words c ≤ 12008 ∧ words c < 2 ^ 11) ∧
  -- 2. Dual-slot table word offset injectivity
  (∀ a b : Fin 2, ∀ i j : Fin 1501,
    a.val * 1501 + i.val = b.val * 1501 + j.val → a = b ∧ i = j) ∧
  -- 3. Unified external/local source lock key injectivity (external vs local never collide)
  (∀ (Owner : Type) (a b : SourceLockKey Owner), sourceKey a = sourceKey b → a = b) ∧
  -- 4. Independent first_group alternation and GroupKey injectivity
  (∀ fg slice, groupOf fg slice < 2 ∧ groupOf fg slice ≠ groupOf fg (slice + 1)) ∧
  (∀ (Owner : Type) (a b : GroupKey Owner), groupTuple a = groupTuple b → a = b) ∧
  -- 5. N=1 dual-bank unique-parent window disambiguation without SELECT CSR
  (∀ a b : ParentWindow, ∀ phase step pc,
    disjointSamePhaseStep a b →
    windowContains a phase step pc → windowContains b phase step pc → False) ∧
  -- 6. Generation reuse requires full settlement and strictly increases without silent wrap
  (∀ g g' unsettled, reuse g unsettled = some g' → unsettled = 0 ∧ g.val < g'.val) ∧
  -- 7. Terminal ledger (reserved + occupied <= 2*N + 8 < 2^5) and 16-row non-stallable drain prefix
  (∀ n : Nat, 1 ≤ n → n ≤ 4 → ∀ s, Reach (2 * n + 8) s →
    s.occupied + s.reserved ≤ 2 * n + 8 ∧ s.occupied + s.reserved < 2 ^ 5) ∧
  (∀ delivered, delivered ≤ 16 →
    let s := advance ⟨0, 16⟩ ⟨0, delivered, 0⟩
    s.occupied = delivered ∧ s.occupied + s.reserved = 16 ∧ ¬safeStep 16 s ⟨0, 0, 1⟩) ∧
  -- 8. W1 MATRIX_LAST_USE credit conservation, idempotence, and intermediate-phase safety
  (∀ n, 1 ≤ n → n ≤ 4 → ∀ st, ReachW1 n st → w1Safe n st) ∧
  (∀ s gen phase, phase ≠ s.finalPhase → applyLastUse s gen phase = s) ∧
  (∀ s gen phase, applyLastUse (applyLastUse s gen phase) gen phase = applyLastUse s gen phase) ∧
  (∀ s gen phase, gen ≠ s.generation → applyLastUse s gen phase = s)

end CU.V4
