import Init

/-! T002 review obligations. Natural counts, not a finite-width RTL implementation.
An accepted item must already own a reservation; a consumer may release only a durable
occupied record. No fairness, bounded latency, or particular FIFO depth is assumed. -/
namespace CU.CapacityReview

structure Ledger where
  occupied : Nat
  reserved : Nat

def Legal (cap : Nat) (s : Ledger) := s.occupied + s.reserved ≤ cap

def tick (s : Ledger) (consumed arrived admitted : Nat) : Ledger :=
  ⟨s.occupied - consumed + arrived, s.reserved - arrived + admitted⟩

/-- Completion converts a reservation to occupancy. It cannot be counted as a free credit.
Includes simultaneous completion, release and admission, and permanent downstream stall. -/
theorem reserve_before_issue (cap : Nat) (s : Ledger) (consumed arrived admitted : Nat)
    (old : Legal cap s) (visible : consumed ≤ s.occupied) (backed : arrived ≤ s.reserved)
    (admit : admitted ≤ cap - (s.occupied + s.reserved) + consumed) :
    Legal cap (tick s consumed arrived admitted) := by
  unfold Legal at *
  simp only [tick]
  omega

/-- At full capacity with no consumption even a completing producer cannot admit new work. -/
theorem stalled_full (cap : Nat) (s : Ledger) (q : Nat)
    (full : s.occupied + s.reserved = cap) (admit : s.occupied + s.reserved + q ≤ cap) : q = 0 := by omega

/-- A proposed whole-stage grant consumes no partial instance or pair credit on refusal. -/
def grant (limit pairCredit free demand : Nat) : Nat :=
  if demand > 0 ∧ demand ≤ limit ∧ demand ≤ pairCredit ∧ demand ≤ free then demand else 0

theorem no_partial_grant (limit pairs free demand : Nat) :
    grant limit pairs free demand = 0 ∨ grant limit pairs free demand = demand := by
  unfold grant
  split <;> simp_all

theorem no_overgrant (limit pairs free demand : Nat) :
    grant limit pairs free demand ≤ limit ∧ grant limit pairs free demand ≤ pairs ∧
    grant limit pairs free demand ≤ free := by
  unfold grant
  split <;> simp_all

-- Incorrectly treating a response arrival as a returned credit overbooks this one-entry store.
example : ¬ Legal 1 (tick ⟨0, 1⟩ 0 1 1) := by unfold Legal tick; decide

example : grant 1 2 2 2 = 0 := by decide
example : grant 2 2 3 2 = 2 := by decide
example : grant 2 2 1 2 = 0 := by decide
/-- Counts include outstanding reservations as well as stored but unconsumed records.
There is at most one terminal for each of two banks per instance, one for each
read move, write move, phase and Task per Context. No cross-pool lending. -/
theorem terminal_capacity (n contexts chains reads writes phases tasks : Nat)
    (hc : chains ≤ 2*n) (hr : reads ≤ contexts) (hw : writes ≤ contexts)
    (hp : phases ≤ contexts) (ht : tasks ≤ contexts) :
    chains + reads + writes + phases + tasks ≤ 2*n + 4*contexts := by omega

/-- A fully saturated return set witnesses tightness, not just an upper bound. -/
theorem one_fewer_terminal_is_insufficient (n : Nat) :
    ¬ (2*n + 2 + 2 + 2 + 2 ≤ 2*n + 8 - 1) := by omega

/-- Rows already in flight may all arrive during a permanent stall. Reserving
the entire block before starting means every prefix can land, with no free credit
until consumption. This is local to one instance; no second drain may start. -/
theorem stalled_drain_prefix (delivered : Nat) (h : delivered ≤ 16) :
    let after := tick ⟨0,16⟩ 0 delivered 0
    after.occupied = delivered ∧ after.reserved = 16-delivered ∧
      after.occupied + after.reserved = 16 := by
  dsimp [tick]
  exact ⟨by omega, by omega, by omega⟩

theorem full_block_bytes :
    (16*32 + 32*16)*2 = (2048 : Nat) ∧ 16*16*4 = (1024 : Nat) ∧
    16*(16*2) = (512 : Nat) := by decide

#print axioms terminal_capacity
#print axioms one_fewer_terminal_is_insufficient
#print axioms stalled_drain_prefix
#print axioms full_block_bytes
#print axioms reserve_before_issue
#print axioms stalled_full
#print axioms no_partial_grant
#print axioms no_overgrant
end CU.CapacityReview
