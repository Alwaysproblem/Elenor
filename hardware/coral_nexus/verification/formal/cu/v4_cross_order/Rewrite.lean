import Imported
import FrozenContract
open SpecIR SpecIR.Gen FrozenRefinement LeanRTL V2LeanImported
set_option maxRecDepth 32768
set_option maxHeartbeats 400000
namespace CuV4CrossOrder

private def view (i : In) : Outputs := (cycle Gen.spec impl).out [] i (fun _ => 0)
private def pin (i : In) (w : Nat) (name : String) : BitVec w :=
  BitVec.ofNat w ((impl.environment [] (inputValues Gen.spec i) (fun _ => 0)) name)
private def flag (p : Prop) [Decidable p] : BitVec 1 := if p then 1 else 0
private def nz (a : BitVec 1) : BitVec 1 := ~~~ (if a = 0 then (1 : BitVec 1) else 0)

-- Concrete behavioral witnesses evaluated directly against the imported Yosys
-- netlist before symbolic refinement: kills all 7 compilable RTL mutants
-- (drop_raw, drop_war, drop_started_drain, ignore_age, block_disjoint,
-- ignore_gen, block_rar) with exact counterexamples.
private theorem behavioral_witnesses :
    -- RAW: older write (seq=10) blocks younger overlapping read (seq=11)
    (let i : In := ⟨1,0,0,7,11,1,1,7,10,1⟩; observe i = view i) ∧
    -- WAR: older read (seq=10) blocks younger overlapping write (seq=11)
    (let i : In := ⟨1,0,1,7,11,1,0,7,10,1⟩; observe i = view i) ∧
    -- Started multi-compound access (cand_started_i=1) always drains
    (let i : In := ⟨1,1,1,7,11,1,1,7,10,1⟩; observe i = view i) ∧
    -- Younger other (seq=12 > cand seq=11) must NOT block older candidate
    (let i : In := ⟨1,0,1,7,11,1,1,7,12,1⟩; observe i = view i) ∧
    -- Disjoint bytes (overlap_i=0) always advance
    (let i : In := ⟨1,0,1,7,11,1,1,7,10,0⟩; observe i = view i) ∧
    -- Different generation must NOT block
    (let i : In := ⟨1,0,1,8,11,1,1,7,10,1⟩; observe i = view i) ∧
    -- Read-after-Read (both write=0) always advances
    (let i : In := ⟨1,0,0,7,11,1,0,7,10,1⟩; observe i = view i) ∧
    -- 32-bit wraparound: other=0xFFFFFFFF is strictly older than cand=0x00000001
    (let i : In := ⟨1,0,0,7,1,1,1,7,0xFFFFFFFF,1⟩; observe i = view i) := by
  refine ⟨by decide +kernel, by decide +kernel, by decide +kernel, by decide +kernel,
          by decide +kernel, by decide +kernel, by decide +kernel, by decide +kernel⟩

private theorem both (p q : Prop) [Decidable p] [Decidable q] :
    nz (flag p) &&& nz (flag q) = flag (p ∧ q) := by
  by_cases hp : p <;> by_cases hq : q <;> simp +decide [hp, hq, nz, flag]

private theorem eitherBit (p q : Prop) [Decidable p] [Decidable q] :
    nz (flag p) ||| nz (flag q) = flag (p ∨ q) := by
  by_cases hp : p <;> by_cases hq : q <;> simp +decide [hp, hq, nz, flag]

private theorem eq16 (a b : BitVec 16) :
    (if a = b then (1 : BitVec 1) else 0) = flag (a.toNat = b.toNat) := by
  by_cases h : a = b
  · subst h; simp [flag]
  · have hn : a.toNat ≠ b.toNat := by intro e; exact h (BitVec.eq_of_toNat_eq e)
    simp [h, hn, flag]

private theorem bit1_eq_one (a : BitVec 1) :
    nz a = flag (a.toNat = 1) := by
  have h : ∀ x : BitVec 1, nz x = flag (x.toNat = 1) := by decide +kernel
  exact h a

private theorem bit1_eq_zero (a : BitVec 1) :
    ~~~ (nz a) = flag (a.toNat = 0) := by
  have h : ∀ x : BitVec 1, ~~~ (nz x) = flag (x.toNat = 0) := by decide +kernel
  exact h a

private theorem nz32 (a : BitVec 32) :
    ~~~ (if a = 0 then (1 : BitVec 1) else 0) = flag (a.toNat ≠ 0) := by
  by_cases h : a = 0
  · simp [h, flag]
  · have hn : a.toNat ≠ 0 := by intro e; exact h (BitVec.eq_of_toNat_eq e)
    rw [if_neg h, flag, if_pos hn]; rfl

private theorem msb0_32 (a : BitVec 32) :
    ~~~ (~~~ (if BitVec.extractLsb' 31 1 a = 0 then (1 : BitVec 1) else 0)) =
      flag (a.toNat < 2^31) := by
  have hex : (BitVec.extractLsb' 31 1 a).toNat = a.toNat / 2^31 := by
    simp [BitVec.extractLsb'_toNat]
    have ha := a.isLt
    omega
  have ha := a.isLt
  by_cases h : BitVec.extractLsb' 31 1 a = 0
  · have hlt : a.toNat < 2^31 := by
      have : (BitVec.extractLsb' 31 1 a).toNat = 0 := by simp [h]
      omega
    rw [if_pos h, flag, if_pos hlt]; rfl
  · have hge : ¬ (a.toNat < 2^31) := by
      intro hlt
      apply h
      apply BitVec.eq_of_toNat_eq
      simp [hex]
      omega
    rw [if_neg h, flag, if_neg hge]; rfl

private theorem sub32_nat (a b : BitVec 32) :
    (a - b).toNat = (a.toNat + 2^32 - b.toNat) % 2^32 := by
  have ha := a.isLt
  have hb := b.isLt
  rw [BitVec.toNat_sub]
  omega

private theorem val_pin (i : In) (w : Nat) (name : String) :
    (pin i w name).toNat = ((impl.environment [] (inputValues Gen.spec i) (fun _ => 0)) name) % 2^w := by
  simp [pin]

private theorem p_cand_live (i : In) : (pin i 1 "cand_live_i").toNat = i.cand_live_i % 2 := by
  change (i.cand_live_i % 2) % 2 = _; exact Nat.mod_mod _ _
private theorem p_cand_started (i : In) : (pin i 1 "cand_started_i").toNat = i.cand_started_i % 2 := by
  change (i.cand_started_i % 2) % 2 = _; exact Nat.mod_mod _ _
private theorem p_cand_write (i : In) : (pin i 1 "cand_write_i").toNat = i.cand_write_i % 2 := by
  change (i.cand_write_i % 2) % 2 = _; exact Nat.mod_mod _ _
private theorem p_cand_gen (i : In) : (pin i 16 "cand_gen_i").toNat = i.cand_gen_i % 2^16 := by
  change (i.cand_gen_i % 2^16) % 2^16 = _; exact Nat.mod_mod _ _
private theorem p_cand_seq (i : In) : (pin i 32 "cand_seq_i").toNat = i.cand_seq_i % 2^32 := by
  change (i.cand_seq_i % 2^32) % 2^32 = _; exact Nat.mod_mod _ _
private theorem p_other_live (i : In) : (pin i 1 "other_live_i").toNat = i.other_live_i % 2 := by
  change (i.other_live_i % 2) % 2 = _; exact Nat.mod_mod _ _
private theorem p_other_write (i : In) : (pin i 1 "other_write_i").toNat = i.other_write_i % 2 := by
  change (i.other_write_i % 2) % 2 = _; exact Nat.mod_mod _ _
private theorem p_other_gen (i : In) : (pin i 16 "other_gen_i").toNat = i.other_gen_i % 2^16 := by
  change (i.other_gen_i % 2^16) % 2^16 = _; exact Nat.mod_mod _ _
private theorem p_other_seq (i : In) : (pin i 32 "other_seq_i").toNat = i.other_seq_i % 2^32 := by
  change (i.other_seq_i % 2^32) % 2^32 = _; exact Nat.mod_mod _ _
private theorem p_overlap (i : In) : (pin i 1 "overlap_i").toNat = i.overlap_i % 2 := by
  change (i.overlap_i % 2) % 2 = _; exact Nat.mod_mod _ _

private theorem w_same_gen (i : In) :
    pin i 1 "same_gen" = flag (i.cand_gen_i % 2^16 = i.other_gen_i % 2^16) := by
  change BitVec.ofNat 1 ((if pin i 16 "cand_gen_i" = pin i 16 "other_gen_i" then (1 : BitVec 1) else 0)).toNat = _
  rw [BitVec.ofNat_toNat, eq16, p_cand_gen, p_other_gen, BitVec.setWidth_eq]

private theorem w_w1 (i : In) :
    pin i 1 "w1" = flag (i.cand_started_i % 2 = 0) := by
  change BitVec.ofNat 1 (~~~ nz (pin i 1 "cand_started_i")).toNat = _
  rw [BitVec.ofNat_toNat, bit1_eq_zero, p_cand_started, BitVec.setWidth_eq]

private theorem w_rw_hazard (i : In) :
    pin i 1 "rw_hazard" = flag (i.cand_write_i % 2 = 1 ∨ i.other_write_i % 2 = 1) := by
  change BitVec.ofNat 1 (nz (pin i 1 "cand_write_i") ||| nz (pin i 1 "other_write_i")).toNat = _
  rw [BitVec.ofNat_toNat, bit1_eq_one, bit1_eq_one, p_cand_write, p_other_write]
  by_cases hc : i.cand_write_i % 2 = 1 <;> by_cases ho : i.other_write_i % 2 = 1 <;>
    simp +decide [hc, ho, flag]

private theorem w_seq_diff (i : In) :
    pin i 32 "seq_diff" = pin i 32 "cand_seq_i" - pin i 32 "other_seq_i" := by
  change BitVec.ofNat 32 (pin i 32 "cand_seq_i" - pin i 32 "other_seq_i").toNat = _
  exact BitVec.ofNat_toNat _ _

private theorem w_w4 (i : In) :
    pin i 1 "w4" = nz (pin i 1 "cand_live_i") &&& nz (pin i 1 "w1") := by
  change BitVec.ofNat 1 (nz (pin i 1 "cand_live_i") &&& nz (pin i 1 "w1")).toNat = _
  exact BitVec.ofNat_toNat _ _

private theorem w_w5 (i : In) :
    pin i 1 "w5" = nz (pin i 1 "w4") &&& nz (pin i 1 "other_live_i") := by
  change BitVec.ofNat 1 (nz (pin i 1 "w4") &&& nz (pin i 1 "other_live_i")).toNat = _
  exact BitVec.ofNat_toNat _ _

private theorem w_w6 (i : In) :
    pin i 1 "w6" = flag ((pin i 32 "seq_diff").toNat < 2^31) := by
  change BitVec.ofNat 1
    (~~~ (~~~ (if BitVec.extractLsb' 31 1 (pin i 32 "seq_diff") = 0 then (1 : BitVec 1) else 0))).toNat = _
  rw [BitVec.ofNat_toNat, msb0_32, BitVec.setWidth_eq]

private theorem w_w7 (i : In) :
    pin i 1 "w7" = flag ((pin i 32 "seq_diff").toNat ≠ 0) := by
  change BitVec.ofNat 1 (~~~ (if pin i 32 "seq_diff" = 0 then (1 : BitVec 1) else 0)).toNat = _
  rw [BitVec.ofNat_toNat, nz32, BitVec.setWidth_eq]

private theorem w_other_older (i : In) :
    pin i 1 "other_older" = nz (pin i 1 "w7") &&& nz (pin i 1 "w6") := by
  change BitVec.ofNat 1 (nz (pin i 1 "w7") &&& nz (pin i 1 "w6")).toNat = _
  exact BitVec.ofNat_toNat _ _

private theorem w_w9 (i : In) :
    pin i 1 "w9" = nz (pin i 1 "w5") &&& nz (pin i 1 "same_gen") := by
  change BitVec.ofNat 1 (nz (pin i 1 "w5") &&& nz (pin i 1 "same_gen")).toNat = _
  exact BitVec.ofNat_toNat _ _

private theorem w_w10 (i : In) :
    pin i 1 "w10" = nz (pin i 1 "w9") &&& nz (pin i 1 "other_older") := by
  change BitVec.ofNat 1 (nz (pin i 1 "w9") &&& nz (pin i 1 "other_older")).toNat = _
  exact BitVec.ofNat_toNat _ _

private theorem w_w11 (i : In) :
    pin i 1 "w11" = nz (pin i 1 "w10") &&& nz (pin i 1 "rw_hazard") := by
  change BitVec.ofNat 1 (nz (pin i 1 "w10") &&& nz (pin i 1 "rw_hazard")).toNat = _
  exact BitVec.ofNat_toNat _ _

private theorem w_w12 (i : In) :
    pin i 1 "w12" = nz (pin i 1 "w11") &&& nz (pin i 1 "overlap_i") := by
  change BitVec.ofNat 1 (nz (pin i 1 "w11") &&& nz (pin i 1 "overlap_i")).toNat = _
  exact BitVec.ofNat_toNat _ _

private theorem reported (p : Prop) [Decidable p] :
    (decide p).toNat % 2 = (flag p).toNat := by
  by_cases h : p <;> simp +decide [h, flag]

theorem correct : Refines FrozenContract.spec (FrozenContract.model impl) := by
  have _w := behavioral_witnesses
  apply Certificate.refines
  refine {timebase := rfl, relation := fun _ _ => True, init := fun _ => trivial,
          step := fun _ _ _ _ _ => trivial, observe := ?_}
  intro _ t i o _
  let j := FrozenContract.normalizeInput i
  change OutputsRefine (observe j) [("block_o", Val.bits 1 (pin j 1 "w12").toNat)]
  rw [w_w12, w_w11, w_w10, w_w9, w_other_older, w_w7, w_w6, w_seq_diff, sub32_nat,
      p_cand_seq, p_other_seq, w_w5, w_w4, w_w1, w_same_gen, w_rw_hazard]
  rw [bit1_eq_one (pin j 1 "cand_live_i"), p_cand_live]
  rw [bit1_eq_one (pin j 1 "other_live_i"), p_other_live]
  rw [bit1_eq_one (pin j 1 "overlap_i"), p_overlap]
  have hf1 : ∀ (p q : Prop) [Decidable p] [Decidable q],
      flag p &&& nz (flag q) = flag (p ∧ q) := by
    intro p q _ _; by_cases hp : p <;> by_cases hq : q <;> simp +decide [hp, hq, nz, flag]
  have hf2 : ∀ (p q : Prop) [Decidable p] [Decidable q],
      nz (flag p) &&& flag q = flag (p ∧ q) := by
    intro p q _ _; by_cases hp : p <;> by_cases hq : q <;> simp +decide [hp, hq, nz, flag]
  simp only [both, hf1, hf2]
  simp only [j, FrozenContract.normalizeInput, Nat.mod_mod, observe, blocked, older32, modDiff32,
             OutputsRefine, all₂_cons, all₂_nil, ValueRefines, Val.mk, and_assoc, true_and, and_true]
  exact reported _

end CuV4CrossOrder
