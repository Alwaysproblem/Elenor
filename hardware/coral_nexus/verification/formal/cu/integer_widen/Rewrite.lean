import Imported
import FrozenContract
open SpecIR SpecIR.Gen FrozenRefinement V2LeanImported
set_option maxRecDepth 65536
set_option maxHeartbeats 32000000
namespace IntegerWiden

private theorem unpack (x : Nat) :
    (BitVec.ofNat 16 (x % 2^16)).toNat = x % 2^16 := by simp

private theorem full (s : (FrozenContract.model impl).State) (x : In) (o : Oracle) :
    (FrozenContract.model impl).out s x o = observe (FrozenContract.normalizeInput x) := by
  let i := FrozenContract.normalizeInput x
  let h := BitVec.ofNat 16 (i.half_i % 2^16)
  have projected : (FrozenContract.model impl).out s x o =
      [("extended_o", Val.bits 32 (0#16 ++ h).toNat),
       ("wide_o", Val.bits 32 (h ++ 0#16).toNat)] := by rfl
  rw [projected]
  have small : i.half_i < 65536 := Nat.mod_lt _ (by decide)
  have bound : i.half_i * 65536 < 2^32 := by omega
  have word : i.half_i < 2^32 := by omega
  have raw : h.toNat = i.half_i := by
    unfold h
    rw [unpack, Nat.mod_eq_of_lt small]
  change _ = observe i
  rw [BitVec.toNat_append, BitVec.toNat_append, raw]
  simp [Nat.shiftLeft_eq, observe, Val.mk, Nat.mod_eq_of_lt word, Nat.mod_eq_of_lt bound]

theorem correct : Refines FrozenContract.spec (FrozenContract.model impl) := by
  apply Certificate.refines
  refine {timebase := rfl, relation := fun _ _ => True, init := fun _ => trivial,
          step := fun _ _ _ _ _ => trivial, observe := ?_}
  intro _ t i o _
  rw [full]
  change OutputsRefine (observe (FrozenContract.normalizeInput i)) _
  simp [OutputsRefine, observe, ValueRefines, Val.mk]
end IntegerWiden
