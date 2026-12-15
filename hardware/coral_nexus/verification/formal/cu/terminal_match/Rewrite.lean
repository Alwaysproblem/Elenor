import Imported
import FrozenContract
open SpecIR SpecIR.Gen FrozenRefinement LeanRTL V2LeanImported
set_option maxRecDepth 65536
set_option maxHeartbeats 8000000
namespace TerminalMatch

private def pin (i : In) (w : Nat) (name : String) : BitVec w :=
  BitVec.ofNat w ((impl.environment [] (inputValues Gen.spec i) (fun _ => 0)) name)

private def flag (p : Prop) [Decidable p] : BitVec 1 := if p then 1 else 0

private theorem reported (p : Prop) [Decidable p] :
    (decide p).toNat % 2 = (flag p).toNat := by
  by_cases h : p <;> simp +decide [h, flag]

private theorem compare (a b : BitVec w) :
    (if a = b then (1 : BitVec 1) else 0) = flag (a.toNat = b.toNat) := by
  by_cases h : a = b
  · simp [h, flag]
  · have different : a.toNat ≠ b.toNat := fun eq => h (BitVec.eq_of_toNat_eq eq)
    simp [h, different, flag]

private theorem val_owner_i (i : In) : (pin i 512 "owner_i").toNat = i.owner_i % 2^512 := by
  change (i.owner_i % 2^512) % 2^512 = _; exact Nat.mod_mod _ _

private theorem val_actor_i (i : In) : (pin i 512 "actor_i").toNat = i.actor_i % 2^512 := by
  change (i.actor_i % 2^512) % 2^512 = _; exact Nat.mod_mod _ _

private theorem val_key_i (i : In) : (pin i 386 "key_i").toNat = i.key_i % 2^386 := by
  change (i.key_i % 2^386) % 2^386 = _; exact Nat.mod_mod _ _

private theorem val_release_i (i : In) : (pin i 386 "release_i").toNat = i.release_i % 2^386 := by
  change (i.release_i % 2^386) % 2^386 = _; exact Nat.mod_mod _ _

private theorem val_binding_i (i : In) : (pin i 33 "binding_i").toNat = i.binding_i % 2^33 := by
  change (i.binding_i % 2^33) % 2^33 = _; exact Nat.mod_mod _ _

private theorem val_return_i (i : In) : (pin i 33 "return_i").toNat = i.return_i % 2^33 := by
  change (i.return_i % 2^33) % 2^33 = _; exact Nat.mod_mod _ _

private theorem wire0 (i : In) : pin i 1 "w0" = flag (i.owner_i % 2^512 = i.actor_i % 2^512) := by
  change BitVec.ofNat 1 (if pin i 512 "owner_i" = pin i 512 "actor_i" then (1 : BitVec 1) else 0).toNat = _
  rw [BitVec.ofNat_toNat, compare]
  rw [val_owner_i, val_actor_i, BitVec.setWidth_eq]

private theorem wire1 (i : In) : pin i 1 "w1" = flag (i.key_i % 2^386 = i.release_i % 2^386) := by
  change BitVec.ofNat 1 (if pin i 386 "key_i" = pin i 386 "release_i" then (1 : BitVec 1) else 0).toNat = _
  rw [BitVec.ofNat_toNat, compare]
  rw [val_key_i, val_release_i, BitVec.setWidth_eq]

private theorem wire2 (i : In) : pin i 1 "w2" = flag (i.binding_i % 2^33 = i.return_i % 2^33) := by
  change BitVec.ofNat 1 (if pin i 33 "binding_i" = pin i 33 "return_i" then (1 : BitVec 1) else 0).toNat = _
  rw [BitVec.ofNat_toNat, compare]
  rw [val_binding_i, val_return_i, BitVec.setWidth_eq]

theorem correct : Refines FrozenContract.spec (FrozenContract.model impl) := by
  apply Certificate.refines
  refine {timebase := rfl, relation := fun _ _ => True, init := fun _ => trivial,
          step := fun _ _ _ _ _ => trivial, observe := ?_}
  intro _ t i o _
  let j := FrozenContract.normalizeInput i
  change OutputsRefine (observe j) [("owner_match_o", Val.bits 1 (pin j 1 "w0").toNat),
    ("release_match_o", Val.bits 1 (pin j 1 "w1").toNat),
    ("terminal_match_o", Val.bits 1 (pin j 1 "w2").toNat)]
  simp only [wire0, wire1, wire2, j, FrozenContract.normalizeInput, Nat.mod_mod, observe,
    OutputsRefine, all₂_cons, all₂_nil, ValueRefines, Val.mk, true_and, and_true]
  exact ⟨reported _, reported _, reported _⟩
end TerminalMatch
