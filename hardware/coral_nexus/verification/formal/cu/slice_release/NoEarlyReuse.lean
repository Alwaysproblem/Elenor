import FrozenProof

/- Apply the checked production release gate to one live, uncancelled group.
   `remaining` starts at the actual fragment length. Only a consumed TK1 or
   TK2 advances the cursor. A held head, replay, or response is a zero step.
   This is the last_pending register correspondence, not a proof of the
   upstream scoreboard. The four other pins are unrestricted, including a
   premature final_seen. The last consumption edge itself is still protected. -/
namespace CuSliceRelease
open SpecIR FrozenRefinement

structure Beat where
  consume : Bool
  tk2 : Bool
  live : Nat
  kill : Nat
  finalSeen : Nat
  otherRefs : Nat

def delta (b : Beat) : Nat := if b.consume then (if b.tk2 then 2 else 1) else 0

def pins (left : Nat) (b : Beat) : Gen.In :=
  ⟨b.live, b.kill, if left = 0 then 1 else 0, b.finalSeen, b.otherRefs⟩

def samples : Nat → List Beat → List Gen.In
  | _, [] => []
  | left, b :: rest => pins left b :: samples (left - delta b) rest

private theorem blocked (left : Nat) (b : Beat) (h : 0 < left) :
    FrozenContract.spec.machine.out () (pins left b) = [("release_o", Val.bits 1 0)] := by
  simp [FrozenContract.spec, normalize, Gen.spec, Gen.observe, FrozenContract.normalizeInput,
        pins, Nat.ne_of_gt h, Val.mk]

private theorem blockedTrace (left : Nat) (xs : List Beat) (last : Beat)
    (h : (xs.map delta).sum < left) :
    specTrace FrozenContract.spec () (samples left (xs ++ [last])) =
      List.replicate (xs.length + 1) [("release_o", Val.bits 1 0)] := by
  induction xs generalizing left with
  | nil =>
    change FrozenContract.spec.machine.out () (pins left last) :: [] = _
    rw [blocked left last (by simpa using h)] <;> rfl
  | cons b rest ih =>
    simp only [List.map_cons, List.sum_cons] at h
    change FrozenContract.spec.machine.out () (pins left b) ::
        specTrace FrozenContract.spec () (samples (left - delta b) (rest ++ [last])) = _
    rw [blocked left b (by omega), ih (left - delta b) (by omega)] <;> rfl

theorem noEarlyReuse (initial : Oracle) (choices : Nat → Oracle)
    (rows : Nat) (xs : List Beat) (last : Beat) (h : (xs.map delta).sum < rows) :
    let m := FrozenContract.model V2LeanImported.impl
    All₂ OutputsRefine (List.replicate (xs.length + 1) [("release_o", Val.bits 1 0)])
      (m.traceFrom (m.initial initial) choices 0 (samples rows (xs ++ [last]))) := by
  rw [← blockedTrace rows xs last h]
  exact frozen_refinement.2 initial choices _
end CuSliceRelease

#print axioms CuSliceRelease.noEarlyReuse
