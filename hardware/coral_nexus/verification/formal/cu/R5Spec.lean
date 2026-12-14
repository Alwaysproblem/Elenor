import CapacityReview

/- T019: candidate obligations, not a model of the W2/W3 implementation.
   Sizes are natural numbers BEFORE any cast. Owner includes the full TaskKey,
   Tile, Context and generation. Grant mapping is captured, not recomputed.
   An implementation that projects fewer bits must independently prove that
   no two live identities collide. Cancellation is not a credit release. -/
namespace CU.R5
open CU.CapacityReview

structure Counts where
  bindings : Nat
  actions : Nat
  operations : Nat
  views : Nat
  chains : Nat

def shape (c : Counts) : Prop :=
  1 ≤ c.bindings ∧ c.bindings ≤ c.actions ∧ c.actions ≤ 32 ∧
  1 ≤ c.views ∧ c.views ≤ 32 ∧ 3 * c.chains ≤ c.operations ∧ c.operations ≤ 32

def words (c : Counts) : Nat :=
  9 + 3*c.bindings + 14*c.actions + 8*c.operations + 6*c.views + 19*c.chains

def fits (policy text : Nat) (c : Counts) : Prop :=
  0 < policy ∧ policy + 304 ≤ 8192 ∧ 0 < text ∧ text % 4 = 0 ∧ 2*text ≤ 8192 ∧ shape c

abbrev Word := Fin (2^64)

/-- Identifiers are logical and do not define additional wire encodings. -/
structure ReadKey (Owner : Type) where
  owner : Owner
  phase : Word
  chain : Word
  incarnation : Word
  slot : Word
  side : Word
  block : Word
  fragment : Word
  group : Word
  generation : Word
  row : Word
  beat : Word

/-- Compare the owner and ordered full-width return words, not just group parity. -/
def key {Owner : Type} (r : ReadKey Owner) : Owner × List Nat :=
  (r.owner, [r.phase.val, r.chain.val, r.incarnation.val, r.slot.val, r.side.val,
    r.block.val, r.fragment.val, r.group.val, r.generation.val, r.row.val, r.beat.val])

def nextGeneration (g : Word) : Option Word :=
  if h : g.val + 1 < 2^64 then some ⟨g.val + 1, h⟩ else none

/-- An index can be recycled only after settlement. A fresh epoch at overflow
    needs a separate quiescence witness and is not enabled by this operation. -/
def reuse (g : Word) (unsettled : Nat) : Option Word :=
  if unsettled = 0 then nextGeneration g else none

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

/-- The target to be checked by cold replay. The independent bounds deliberately
    over-approximate reachable layouts; they do not grant a legal schedule. -/
def Obligations : Prop :=
  (∀ c policy text, fits policy text c →
    policy ≤ 7888 ∧ text ≤ 4096 ∧ c.chains ≤ 10 ∧ words c ≤ 1191 ∧
    8 * words c ≤ 9528 ∧ words c < 2^11) ∧
  (∀ a b : Fin 2, ∀ i j : Fin 1191,
    a.val * 1191 + i.val = b.val * 1191 + j.val → a = b ∧ i = j) ∧
  (∀ (Owner : Type) (a b : ReadKey Owner), key a = key b → a = b) ∧
  (∀ g g' outstanding, reuse g outstanding = some g' → outstanding = 0 ∧ g.val < g'.val) ∧
  (∀ n : Nat, 1 ≤ n → n ≤ 4 → ∀ s, Reach (2*n + 8) s →
    s.occupied + s.reserved ≤ 2*n + 8 ∧ s.occupied + s.reserved < 2^5) ∧
  (∀ delivered, delivered ≤ 16 →
    let s := advance ⟨0,16⟩ ⟨0,delivered,0⟩
    s.occupied = delivered ∧ s.occupied + s.reserved = 16 ∧ ¬safeStep 16 s ⟨0,0,1⟩)
end CU.R5
