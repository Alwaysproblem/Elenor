import Std

/- A single active owner/phase/chain incarnation, no physical route chosen by software.
   Input dimensions are effective elements; accumulator transport is a physical 16-lane
   row. A MAC consumes only the authorized TN. A mask is the exact active low prefix.
   PC / generation equality, a live W1 reservation and E2 tag equality are assumptions
   to this abstract model, not outputs of the mode decoder. A flushed beat has no effect. -/
namespace R5Tail

inductive Mode | initial | cleared | fp | tk1 | tk2 | tailFP | tailK deriving DecidableEq
open Mode

def transition : Mode → Mode → Bool
  | initial, fp | initial, tailFP => true
  | cleared, fp | cleared, tk1 | cleared, tk2 | cleared, tailFP | cleared, tailK => true
  | fp, fp | fp, tk1 | fp, tk2 | tk1, fp | tk2, fp | tk1, tk2 | tk2, tk1 => true
  | tailFP, tailK | tailK, tailFP => true
  | fp, cleared | tk1, cleared | tk2, cleared | tailFP, cleared | tailK, cleared => true
  | _, _ => false

structure Shape where
  tail : Bool
  m : Nat
  n : Nat
  k : Nat
  rows : Nat
  columns : Nat

def shapeOK (s : Shape) : Bool :=
  s.m == (if s.tail then 12 else 16) && 0 < s.n && s.n ≤ 16 && 0 < s.k &&
  s.rows == 2 ^ s.m - 1 && s.columns == 2 ^ s.n - 1

structure State where
  seeded : Bool
  doneK : Nat
  rows : List Nat
  deriving DecidableEq

def initialState : State := ⟨false, 0, []⟩
inductive Parent | seed | mac (width : Nat) | drain (row : Nat)

def present (s : Shape) (q : State) (p : Parent) (authorized : Bool) : Option State :=
  if authorized && shapeOK s then
    match p with
    | .seed => if q.seeded then none else some ⟨true, 0, []⟩
    | .mac width =>
      if q.seeded && q.rows.isEmpty && (width == 1 || (!s.tail && width == 2)) && q.doneK + width ≤ s.k
      then some {q with doneK := q.doneK + width} else none
    | .drain row =>
      if q.seeded && q.doneK == s.k && row < s.m && !(q.rows.contains row)
      then some {q with rows := row :: q.rows} else none
  else none

def update (s : Shape) (q : State) (p : Parent) (fire authorized : Bool) : State :=
  if fire then (present s q p authorized).getD q else q

theorem stalled (s q p a) : update s q p false a = q := by rfl

theorem unauthorized (s q p f) : update s q p f false = q := by
  cases f <;> rfl

theorem noOverrun (s q w a r) (h : present s q (.mac w) a = some r) : r.doneK ≤ s.k := by
  simp [present] at h
  rw [← h.2.2]
  exact h.2.1.2

theorem exactDrain (s q row a r) (h : present s q (.drain row) a = some r) :
    q.doneK = s.k ∧ row < s.m ∧ row ∉ q.rows := by
  simp [present] at h
  exact ⟨h.2.1.1.1.2, h.2.1.1.2, h.2.1.2⟩

example : shapeOK ⟨true,12,11,5,4095,2047⟩ = true := by decide
example : 12 * 11 * 5 = 660 ∧ 2 * 12 * 11 = 264 := by decide
end R5Tail
