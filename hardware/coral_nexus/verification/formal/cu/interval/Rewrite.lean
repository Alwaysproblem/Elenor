import Imported
import FrozenContract
open SpecIR SpecIR.Gen FrozenRefinement LeanRTL V2LeanImported
set_option maxRecDepth 65536
set_option maxHeartbeats 8000000
namespace CuInterval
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
private theorem eitherBit (p q : Prop) [Decidable p] [Decidable q] :
    nz (flag p) ||| nz (flag q) = flag (p ∨ q) := by
  by_cases hp : p <;> by_cases hq : q <;> simp +decide [hp, hq, nz, flag]
private theorem negBit (p : Prop) [Decidable p] :
    ~~~ (nz (flag p)) = flag (¬p) := by
  by_cases hp : p <;> simp +decide [hp, nz, flag]
private theorem extend (x : BitVec 32) : ((0 : BitVec 1) ++ x).toNat = x.toNat := by
  change (0 ||| x.toNat) = _; exact Nat.zero_or _
private theorem one (v : BitVec 1) : v = flag (v.toNat ≠ 0) := by
  have cases : ∀ x : BitVec 1, x = flag (x.toNat ≠ 0) := by decide +kernel
  exact cases v

-- Interpret the two unsigned additions independently, before any comparison.
private theorem req_end (i : In) :
    pin i 33 "req_end" = tot (pin i 32 "start_i") (pin i 32 "length_i") := by
  change BitVec.ofNat 33 (tot _ _).toNat = _; exact BitVec.ofNat_toNat _ _
private theorem old_end (i : In) :
    pin i 33 "old_end" = tot (pin i 32 "old_start_i") (pin i 32 "old_length_i") := by
  change BitVec.ofNat 33 (tot _ _).toNat = _; exact BitVec.ofNat_toNat _ _
private theorem w2 (i : In) : pin i 1 "w2" = flag ((pin i 33 "req_end").toNat ≤ 2^32) := by
  change BitVec.ofNat 1 ((~~~ (if (4294967296 : BitVec 33) < pin i 33 "req_end" then 1 else 0)) : BitVec 1).toNat = _
  rw [BitVec.ofNat_toNat, cmp]; rfl
private theorem w3 (i : In) : pin i 1 "w3" = flag ((pin i 33 "old_end").toNat ≤ 2^32) := by
  change BitVec.ofNat 1 ((~~~ (if (4294967296 : BitVec 33) < pin i 33 "old_end" then 1 else 0)) : BitVec 1).toNat = _
  rw [BitVec.ofNat_toNat, cmp]; rfl
private theorem w4 (i : In) : pin i 1 "w4" = flag ((pin i 33 "req_end").toNat ≤ (pin i 32 "old_start_i").toNat) := by
  change BitVec.ofNat 1 ((~~~ (if ((0 : BitVec 1) ++ pin i 32 "old_start_i") < pin i 33 "req_end" then 1 else 0)) : BitVec 1).toNat = _
  rw [BitVec.ofNat_toNat, cmp, extend, BitVec.setWidth_eq]
private theorem w5 (i : In) : pin i 1 "w5" = flag ((pin i 33 "old_end").toNat ≤ (pin i 32 "start_i").toNat) := by
  change BitVec.ofNat 1 ((~~~ (if ((0 : BitVec 1) ++ pin i 32 "start_i") < pin i 33 "old_end" then 1 else 0)) : BitVec 1).toNat = _
  rw [BitVec.ofNat_toNat, cmp, extend, BitVec.setWidth_eq]
private theorem w10 (i : In) : pin i 1 "w10" = flag ((pin i 32 "length_i").toNat ≠ 0) := by
  change BitVec.ofNat 1 ((~~~ (if pin i 32 "length_i" = 0 then 1 else 0)) : BitVec 1).toNat = _
  rw [BitVec.ofNat_toNat, zero_check, BitVec.setWidth_eq]
private theorem w11 (i : In) : pin i 1 "w11" = flag ((pin i 32 "old_length_i").toNat ≠ 0) := by
  change BitVec.ofNat 1 ((~~~ (if pin i 32 "old_length_i" = 0 then 1 else 0)) : BitVec 1).toNat = _
  rw [BitVec.ofNat_toNat, zero_check, BitVec.setWidth_eq]
private theorem w6 (i : In) : pin i 1 "w6" = ~~~ nz (pin i 1 "same_i") := by
  change BitVec.ofNat 1 (~~~ nz (pin i 1 "same_i")).toNat = _
  rw [BitVec.ofNat_toNat, BitVec.setWidth_eq]
private theorem w7 (i : In) : pin i 1 "w7" = nz (pin i 1 "w4") ||| nz (pin i 1 "w5") := by
  change BitVec.ofNat 1 (nz (pin i 1 "w4") ||| nz (pin i 1 "w5")).toNat = _
  rw [BitVec.ofNat_toNat, BitVec.setWidth_eq]
private theorem w8 (i : In) : pin i 1 "w8" = nz (pin i 1 "write_i") ||| nz (pin i 1 "old_write_i") := by
  change BitVec.ofNat 1 (nz (pin i 1 "write_i") ||| nz (pin i 1 "old_write_i")).toNat = _
  rw [BitVec.ofNat_toNat, BitVec.setWidth_eq]
private theorem w9 (i : In) : pin i 1 "w9" = nz (pin i 1 "w8") ||| nz (pin i 1 "old_mfe_i") := by
  change BitVec.ofNat 1 (nz (pin i 1 "w8") ||| nz (pin i 1 "old_mfe_i")).toNat = _
  rw [BitVec.ofNat_toNat, BitVec.setWidth_eq]
private theorem req_legal (i : In) : pin i 1 "req_legal" = nz (pin i 1 "w10") &&& nz (pin i 1 "w2") := by
  change BitVec.ofNat 1 (nz (pin i 1 "w10") &&& nz (pin i 1 "w2")).toNat = _
  rw [BitVec.ofNat_toNat, BitVec.setWidth_eq]
private theorem old_legal (i : In) : pin i 1 "old_legal" = nz (pin i 1 "w11") &&& nz (pin i 1 "w3") := by
  change BitVec.ofNat 1 (nz (pin i 1 "w11") &&& nz (pin i 1 "w3")).toNat = _
  rw [BitVec.ofNat_toNat, BitVec.setWidth_eq]
private theorem w14 (i : In) : pin i 1 "w14" = nz (pin i 1 "req_legal") &&& nz (pin i 1 "old_legal") := by
  change BitVec.ofNat 1 (nz (pin i 1 "req_legal") &&& nz (pin i 1 "old_legal")).toNat = _
  rw [BitVec.ofNat_toNat, BitVec.setWidth_eq]
private theorem w15 (i : In) : pin i 1 "w15" = nz (pin i 1 "live_i") &&& nz (pin i 1 "w9") := by
  change BitVec.ofNat 1 (nz (pin i 1 "live_i") &&& nz (pin i 1 "w9")).toNat = _
  rw [BitVec.ofNat_toNat, BitVec.setWidth_eq]
private theorem isApart (i : In) : pin i 1 "apart" = nz (pin i 1 "w14") &&& nz (pin i 1 "w7") := by
  change BitVec.ofNat 1 (nz (pin i 1 "w14") &&& nz (pin i 1 "w7")).toNat = _
  rw [BitVec.ofNat_toNat, BitVec.setWidth_eq]
private theorem w17 (i : In) : pin i 1 "w17" = nz (pin i 1 "known_i") &&& nz (pin i 1 "apart") := by
  change BitVec.ofNat 1 (nz (pin i 1 "known_i") &&& nz (pin i 1 "apart")).toNat = _
  rw [BitVec.ofNat_toNat, BitVec.setWidth_eq]
private theorem w18 (i : In) : pin i 1 "w18" = nz (pin i 1 "w6") ||| nz (pin i 1 "w17") := by
  change BitVec.ofNat 1 (nz (pin i 1 "w6") ||| nz (pin i 1 "w17")).toNat = _
  rw [BitVec.ofNat_toNat, BitVec.setWidth_eq]
private theorem disjoint (i : In) : pin i 1 "disjoint" = nz (pin i 1 "named_i") &&& nz (pin i 1 "w18") := by
  change BitVec.ofNat 1 (nz (pin i 1 "named_i") &&& nz (pin i 1 "w18")).toNat = _
  rw [BitVec.ofNat_toNat, BitVec.setWidth_eq]
private theorem w20 (i : In) : pin i 1 "w20" = ~~~ nz (pin i 1 "disjoint") := by
  change BitVec.ofNat 1 (~~~ nz (pin i 1 "disjoint")).toNat = _
  rw [BitVec.ofNat_toNat, BitVec.setWidth_eq]
private theorem w21 (i : In) : pin i 1 "w21" = nz (pin i 1 "w15") &&& nz (pin i 1 "w20") := by
  change BitVec.ofNat 1 (nz (pin i 1 "w15") &&& nz (pin i 1 "w20")).toNat = _
  rw [BitVec.ofNat_toNat, BitVec.setWidth_eq]
private theorem val_start_i (i : In) : (pin i 32 "start_i").toNat = i.start_i % 2^32 := by
  change (i.start_i % 2^32) % 2^32 = _; exact Nat.mod_mod _ _
private theorem val_length_i (i : In) : (pin i 32 "length_i").toNat = i.length_i % 2^32 := by
  change (i.length_i % 2^32) % 2^32 = _; exact Nat.mod_mod _ _
private theorem val_old_start_i (i : In) : (pin i 32 "old_start_i").toNat = i.old_start_i % 2^32 := by
  change (i.old_start_i % 2^32) % 2^32 = _; exact Nat.mod_mod _ _
private theorem val_old_length_i (i : In) : (pin i 32 "old_length_i").toNat = i.old_length_i % 2^32 := by
  change (i.old_length_i % 2^32) % 2^32 = _; exact Nat.mod_mod _ _
private theorem val_live_i (i : In) : pin i 1 "live_i" = flag (i.live_i % 2 ≠ 0) := by
  rw [one (pin i 1 "live_i")]
  have h : (pin i 1 "live_i").toNat = i.live_i % 2 := Nat.mod_mod _ _
  rw [h]
private theorem val_write_i (i : In) : pin i 1 "write_i" = flag (i.write_i % 2 ≠ 0) := by
  rw [one (pin i 1 "write_i")]
  have h : (pin i 1 "write_i").toNat = i.write_i % 2 := Nat.mod_mod _ _
  rw [h]
private theorem val_old_write_i (i : In) : pin i 1 "old_write_i" = flag (i.old_write_i % 2 ≠ 0) := by
  rw [one (pin i 1 "old_write_i")]
  have h : (pin i 1 "old_write_i").toNat = i.old_write_i % 2 := Nat.mod_mod _ _
  rw [h]
private theorem val_old_mfe_i (i : In) : pin i 1 "old_mfe_i" = flag (i.old_mfe_i % 2 ≠ 0) := by
  rw [one (pin i 1 "old_mfe_i")]
  have h : (pin i 1 "old_mfe_i").toNat = i.old_mfe_i % 2 := Nat.mod_mod _ _
  rw [h]
private theorem val_named_i (i : In) : pin i 1 "named_i" = flag (i.named_i % 2 ≠ 0) := by
  rw [one (pin i 1 "named_i")]
  have h : (pin i 1 "named_i").toNat = i.named_i % 2 := Nat.mod_mod _ _
  rw [h]
private theorem val_same_i (i : In) : pin i 1 "same_i" = flag (i.same_i % 2 ≠ 0) := by
  rw [one (pin i 1 "same_i")]
  have h : (pin i 1 "same_i").toNat = i.same_i % 2 := Nat.mod_mod _ _
  rw [h]
private theorem val_known_i (i : In) : pin i 1 "known_i" = flag (i.known_i % 2 ≠ 0) := by
  rw [one (pin i 1 "known_i")]
  have h : (pin i 1 "known_i").toNat = i.known_i % 2 := Nat.mod_mod _ _
  rw [h]
private theorem reported (p : Prop) [Decidable p] :
    (decide p).toNat % 2 = (flag p).toNat := by
  by_cases h : p <;> simp +decide [h,flag]

theorem correct : Refines FrozenContract.spec (FrozenContract.model impl) := by
  apply Certificate.refines
  refine {timebase := rfl, relation := fun _ _ => True, init := fun _ => trivial,
          step := fun _ _ _ _ _ => trivial, observe := ?_}
  intro _ t i o _
  let j := FrozenContract.normalizeInput i
  change OutputsRefine (observe j) [("hazard_o", Val.bits 1 (pin j 1 "w21").toNat)]
  simp only [w21,w20,disjoint,w18,w17,isApart,w15,w14,req_legal,old_legal,w11,w10,w9,w8,w7,w6,
    w5,w4,w3,w2,req_end,old_end,tot_nat,val_start_i,val_length_i,val_old_start_i,val_old_length_i,
    val_live_i,val_write_i,val_old_write_i,val_old_mfe_i,val_named_i,val_same_i,val_known_i,
    both,eitherBit,negBit]
  have doubleNeg (n : Nat) : (¬ ¬ n = 0) ↔ n = 0 := by omega
  simp only [j,FrozenContract.normalizeInput,Nat.mod_mod,observe,blocked,apart,OutputsRefine,
    all₂_cons,all₂_nil,ValueRefines,Val.mk,true_and,and_true,ne_eq,doubleNeg]
  simp only [or_assoc,and_assoc,and_left_comm]
  exact reported _
end CuInterval
