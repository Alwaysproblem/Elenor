import Imported
import FrozenContract
open SpecIR SpecIR.Gen FrozenRefinement LeanRTL V2LeanImported
set_option maxRecDepth 65536
set_option maxHeartbeats 8000000
namespace TerminalCredit

private def pin (i : In) (w : Nat) (name : String) : BitVec w :=
  BitVec.ofNat w ((impl.environment [] (inputValues Gen.spec i) (fun _ => 0)) name)

private def flag (p : Prop) [Decidable p] : BitVec 1 := if p then 1 else 0

private theorem reported (p : Prop) [Decidable p] :
    (decide p).toNat % 2 = (flag p).toNat := by
  by_cases h : p <;> simp +decide [h, flag]

private theorem val_claims_i (i : In) : (pin i 7 "claims_i").toNat = i.claims_i % 2^7 := by
  change (i.claims_i % 2^7) % 2^7 = _; exact Nat.mod_mod _ _

private theorem val_limit_i (i : In) : (pin i 7 "limit_i").toNat = i.limit_i % 2^7 := by
  change (i.limit_i % 2^7) % 2^7 = _; exact Nat.mod_mod _ _

private theorem wire0 (i : In) : pin i 1 "w0" = flag (i.claims_i % 2^7 < i.limit_i % 2^7) := by
  change BitVec.ofNat 1 (if pin i 7 "claims_i" < pin i 7 "limit_i" then (1 : BitVec 1) else 0).toNat = _
  rw [BitVec.ofNat_toNat]
  change flag ((pin i 7 "claims_i").toNat < (pin i 7 "limit_i").toNat) = _
  rw [val_claims_i, val_limit_i]

theorem correct : Refines FrozenContract.spec (FrozenContract.model impl) := by
  apply Certificate.refines
  refine {timebase := rfl, relation := fun _ _ => True, init := fun _ => trivial,
          step := fun _ _ _ _ _ => trivial, observe := ?_}
  intro _ t i o _
  let j := FrozenContract.normalizeInput i
  change OutputsRefine (observe j) [("available_o", Val.bits 1 (pin j 1 "w0").toNat)]
  simp only [wire0, j, FrozenContract.normalizeInput, Nat.mod_mod, observe,
    OutputsRefine, all₂_cons, all₂_nil, ValueRefines, Val.mk, true_and, and_true]
  exact reported _
end TerminalCredit
