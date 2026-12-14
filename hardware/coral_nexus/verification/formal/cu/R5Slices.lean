import Std

/- One ordered output chain; owner, phase, slot and incarnation remain fixed.
   `issued` is a static program prefix, not permission to overwrite the array.
   Actual reuse additionally requires the last consumer's matching return and
   quiescence of every old reference, independently of the source read fence. -/
namespace R5Slices

structure Fragment where
  index : Nat
  first : Nat
  stop : Nat
  deriving DecidableEq

def fragment (k width index : Nat) : Fragment :=
  ⟨index, index * width, min k ((index + 1) * width)⟩

def consume (f : Fragment) (cursor step : Nat) (bothReady : Bool) : Option Nat :=
  if bothReady && (step == 1 || step == 2) && f.first ≤ cursor && cursor + step ≤ f.stop then
    some (cursor + step)
  else none

theorem adjacent {k w i : Nat} (h : (i + 1) * w < k) :
    (fragment k w i).stop = (fragment k w (i+1)).first := by
  exact Nat.min_eq_right (Nat.le_of_lt h)

theorem progress {k w i cursor step next : Nat} {ready : Bool}
    (h : consume (fragment k w i) cursor step ready = some next) :
    ready = true ∧ i*w ≤ cursor ∧ cursor < next ∧ next = cursor+step ∧
      next ≤ (i+1)*w ∧ next ≤ k := by
  simp [consume, fragment] at h
  rcases h with ⟨⟨⟨⟨hr, hs⟩, hfirst⟩, hend⟩, hn⟩
  exact ⟨hr, hfirst, by omega, hn.symm, by omega, by omega⟩

theorem current_next_distinct (i : Nat) : i % 2 ≠ (i + 1) % 2 := by omega

theorem alternating_reuse (i : Nat) : (i + 2) % 2 = i % 2 ∧ (i + 2) / 2 = i / 2 + 1 := by omega

structure Group where
  generation : Nat
  issued : Nat
  returned : Nat
  lastTag : Nat
  references : Nat

def reuse (g : Group) (f : Fragment) (tag : Nat) : Option Nat :=
  if g.issued = f.stop ∧ g.returned = g.issued ∧ g.lastTag = tag ∧ g.references = 0 then
    some (g.generation + 1)
  else none

theorem reuse_closed {g f tag gen} (h : reuse g f tag = some gen) :
    g.issued = f.stop ∧ g.returned = f.stop ∧ tag = g.lastTag ∧
      g.references = 0 ∧ gen > g.generation := by
  simp [reuse] at h
  rcases h with ⟨⟨a,b,c,d⟩,e⟩
  exact ⟨a, b.trans a, c.symm, d, by omega⟩

example : consume (fragment 5 2 2) 4 2 true = none := by decide
example : consume (fragment 5 2 2) 4 1 true = some 5 := by decide
example : reuse ⟨1,32,31,70,0⟩ (fragment 256 32 0) 70 = none := by decide
end R5Slices
