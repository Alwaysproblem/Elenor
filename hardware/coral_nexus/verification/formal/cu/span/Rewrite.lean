import Imported
import FrozenContract
open SpecIR SpecIR.Gen FrozenRefinement LeanRTL V2LeanImported
set_option maxRecDepth 65536
set_option maxHeartbeats 4000000
namespace CuSpan
private def pin (i : In) (w : Nat) (name : String) : BitVec w :=
  BitVec.ofNat w ((impl.environment [] (inputValues Gen.spec i) (fun _ => 0)) name)
private def flag (p : Prop) [Decidable p] : BitVec 1 := if p then 1 else 0
private def tot (a b : BitVec 32) : BitVec 33 := ((0 : BitVec 1) ++ a) + ((0 : BitVec 1) ++ b)
private theorem tot_nat (a b : BitVec 32) : (tot a b).toNat = a.toNat + b.toNat := by
  have ha := a.isLt; have hb := b.isLt
  have widen (x : BitVec 32) : ((0 : BitVec 1) ++ x).toNat = x.toNat := by
    change (0 ||| x.toNat) = _; exact Nat.zero_or _
  change (((0 : BitVec 1) ++ a).toNat + ((0 : BitVec 1) ++ b).toNat) % 2^33 = _
  rw [widen, widen]
  omega
private theorem cmp {w : Nat} (a b : BitVec w) :
    ~~~ (if b < a then (1 : BitVec 1) else 0) = flag (a.toNat ≤ b.toNat) := by
  change ~~~ (if b.toNat < a.toNat then (1 : BitVec 1) else 0) = _
  by_cases h : b.toNat < a.toNat
  · simp [h, flag, Nat.not_le.mpr h]
  · simp [h, flag, Nat.le_of_not_gt h]
private def nz (a : BitVec 1) := ~~~ (if a = 0 then (1 : BitVec 1) else 0)
private theorem both (p q : Prop) [Decidable p] [Decidable q] :
    nz (flag p) &&& nz (flag q) = flag (p ∧ q) := by
  by_cases hp : p <;> by_cases hq : q <;> simp +decide [hp, hq, nz, flag]
private theorem zero_check (a : BitVec 32) :
    ~~~ (if a = 0 then (1 : BitVec 1) else 0) = flag (a.toNat ≠ 0) := by
  by_cases h : a = 0
  · simp [h,flag]
  · have hn : a.toNat ≠ 0 := by intro n; apply h; exact BitVec.eq_of_toNat_eq n
    rw [if_neg h, flag, if_pos hn]; rfl
private theorem wcap (i : In) : pin i 33 "cap_end" = tot (pin i 32 "base_i") (pin i 32 "span_i") := by
  change BitVec.ofNat 33 (tot _ _).toNat = _; exact BitVec.ofNat_toNat _ _
private theorem wmove (i : In) : pin i 33 "move_end" = tot (pin i 32 "offset_i") (pin i 32 "length_i") := by
  change BitVec.ofNat 33 (tot _ _).toNat = _; exact BitVec.ofNat_toNat _ _
private theorem w2 (i : In) : pin i 1 "w2" = flag ((pin i 32 "base_i").toNat ≤ (pin i 32 "offset_i").toNat) := by
  change BitVec.ofNat 1 ((~~~ (if pin i 32 "offset_i" < pin i 32 "base_i" then 1 else 0)) : BitVec 1).toNat = _
  rw [BitVec.ofNat_toNat, cmp, BitVec.setWidth_eq]
private theorem w3 (i : In) : pin i 1 "w3" = flag ((pin i 33 "move_end").toNat ≤ (pin i 33 "cap_end").toNat) := by
  change BitVec.ofNat 1 ((~~~ (if pin i 33 "cap_end" < pin i 33 "move_end" then 1 else 0)) : BitVec 1).toNat = _
  rw [BitVec.ofNat_toNat, cmp, BitVec.setWidth_eq]
private theorem w4 (i : In) : pin i 1 "w4" = flag ((pin i 33 "extent_i").toNat ≤ 2^32) := by
  change BitVec.ofNat 1 ((~~~ (if (4294967296 : BitVec 33) < pin i 33 "extent_i" then 1 else 0)) : BitVec 1).toNat = _
  rw [BitVec.ofNat_toNat, cmp]; rfl
private theorem w5 (i : In) : pin i 1 "w5" = flag ((pin i 33 "cap_end").toNat ≤ (pin i 33 "extent_i").toNat) := by
  change BitVec.ofNat 1 ((~~~ (if pin i 33 "extent_i" < pin i 33 "cap_end" then 1 else 0)) : BitVec 1).toNat = _
  rw [BitVec.ofNat_toNat, cmp, BitVec.setWidth_eq]
private theorem w6 (i : In) : pin i 1 "w6" = flag ((pin i 32 "length_i").toNat ≠ 0) := by
  change BitVec.ofNat 1 ((~~~ (if pin i 32 "length_i" = 0 then 1 else 0)) : BitVec 1).toNat = _
  rw [BitVec.ofNat_toNat, zero_check, BitVec.setWidth_eq]
private theorem w7 (i : In) : pin i 1 "w7" = nz (pin i 1 "w6") &&& nz (pin i 1 "w2") := by
  change BitVec.ofNat 1 (nz _ &&& nz _).toNat = _; exact BitVec.ofNat_toNat _ _
private theorem w8 (i : In) : pin i 1 "w8" = nz (pin i 1 "w7") &&& nz (pin i 1 "w3") := by
  change BitVec.ofNat 1 (nz _ &&& nz _).toNat = _; exact BitVec.ofNat_toNat _ _
private theorem w9 (i : In) : pin i 1 "w9" = nz (pin i 1 "w8") &&& nz (pin i 1 "w5") := by
  change BitVec.ofNat 1 (nz _ &&& nz _).toNat = _; exact BitVec.ofNat_toNat _ _
private theorem w10 (i : In) : pin i 1 "w10" = nz (pin i 1 "w9") &&& nz (pin i 1 "w4") := by
  change BitVec.ofNat 1 (nz _ &&& nz _).toNat = _; exact BitVec.ofNat_toNat _ _
private theorem val_base (i : In) : (pin i 32 "base_i").toNat = i.base_i % 2^32 := by
  change (i.base_i % 2^32) % 2^32 = _; exact Nat.mod_mod _ _
private theorem val_span (i : In) : (pin i 32 "span_i").toNat = i.span_i % 2^32 := by
  change (i.span_i % 2^32) % 2^32 = _; exact Nat.mod_mod _ _
private theorem val_off (i : In) : (pin i 32 "offset_i").toNat = i.offset_i % 2^32 := by
  change (i.offset_i % 2^32) % 2^32 = _; exact Nat.mod_mod _ _
private theorem val_len (i : In) : (pin i 32 "length_i").toNat = i.length_i % 2^32 := by
  change (i.length_i % 2^32) % 2^32 = _; exact Nat.mod_mod _ _
private theorem val_ext (i : In) : (pin i 33 "extent_i").toNat = i.extent_i % 2^33 := by
  change (i.extent_i % 2^33) % 2^33 = _; exact Nat.mod_mod _ _

private theorem reported (p : Prop) [Decidable p] :
    (decide p).toNat % 2 = (flag p).toNat := by
  by_cases h : p <;> simp +decide [h,flag]

theorem correct : Refines FrozenContract.spec (FrozenContract.model impl) := by
  apply Certificate.refines
  refine {timebase := rfl, relation := fun _ _ => True, init := fun _ => trivial,
          step := fun _ _ _ _ _ => trivial, observe := ?_}
  intro _ t i o _
  let j := FrozenContract.normalizeInput i
  change OutputsRefine (observe j) [("inside_o",Val.bits 1 (pin j 1 "w10").toNat)]
  simp only [w10,w9,w8,w7,w6,w5,w4,w3,w2,wcap,wmove,tot_nat,both,val_len,val_base,val_span,val_off,val_ext]
  simp only [j,FrozenContract.normalizeInput,Nat.mod_mod,observe,permitted,OutputsRefine,all₂_cons,all₂_nil,ValueRefines,Val.mk]
  simp only [and_assoc, true_and, and_true]
  exact reported _
end CuSpan
