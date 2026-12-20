import Imported
import FrozenContract
open SpecIR SpecIR.Gen FrozenRefinement LeanRTL V2LeanImported
set_option maxRecDepth 65536
set_option maxHeartbeats 400000
namespace CuV4N1SelectGate

private def view (i : In) : Outputs := (cycle Gen.spec impl).out [] i (fun _ => 0)
private def pin (i : In) (name : String) : BitVec 1 :=
  BitVec.ofNat 1 ((impl.environment [] (inputValues Gen.spec i) (fun _ => 0)) name)
private def pin6 (i : In) (name : String) : BitVec 6 :=
  BitVec.ofNat 6 ((impl.environment [] (inputValues Gen.spec i) (fun _ => 0)) name)
private def pin32 (i : In) (name : String) : BitVec 32 :=
  BitVec.ofNat 32 ((impl.environment [] (inputValues Gen.spec i) (fun _ => 0)) name)
private def flagB (b : Bool) : BitVec 1 := if b then 1 else 0

-- Concrete behavioral witnesses evaluated directly against the imported Yosys
-- netlist before symbolic refinement: kills all 6 compilable RTL mutants
-- with exact Lean kernel `decide +kernel` counterexamples (never timeout, never digest-only).
private theorem behavioral_witnesses :
    -- W1 (kills m1_allow_ambiguous_both_hit): both open banks hit -> ambiguous=1, match_valid=0, zero leakage
    (let i : In := ⟨1,1,0, 1,1, 0,0, 0,1, 100,101, 1,1⟩; observe i = view i) ∧
    -- W2 (kills m2_allow_closing_bank): bank 0 closing=1 -> match_valid=0, unmatched=1, zero leakage
    (let i : In := ⟨1,1,0, 1,1, 1,0, 0,1, 100,101, 1,0⟩; observe i = view i) ∧
    -- W3 (kills m3_force_bank0_output): bank 1 uniquely hit -> match_valid=1, bank=1, chain=ord1, txn=txn1
    (let i : In := ⟨1,1,0, 1,1, 0,0, 0,3, 100,205, 0,1⟩; observe i = view i) ∧
    -- W4 (kills m4_allow_select_csr): select_attempt=1 -> select_fault=1, match_valid=0, zero leakage
    (let i : In := ⟨1,1,1, 1,1, 0,0, 0,1, 100,101, 1,0⟩; observe i = view i) ∧
    -- W5 (kills m5_drop_same_ord_conflict): open0 & open1 with ord0==ord1 -> ambiguous=1, match_valid=0
    (let i : In := ⟨1,1,0, 1,1, 0,0, 2,2, 100,101, 1,0⟩; observe i = view i) ∧
    -- W6 (kills m6_drop_live_lease_or_pc): live_lease=0 or pc_valid=0 -> match_valid=0, unmatched=1
    (let i : In := ⟨0,1,0, 1,0, 0,0, 0,1, 100,101, 1,0⟩; observe i = view i) ∧
    (let i : In := ⟨1,0,0, 0,1, 0,0, 0,1, 100,101, 0,1⟩; observe i = view i) ∧
    -- W7 (positive bank 0 unique hit while bank 1 closing, and bank 1 unique hit alone)
    (let i : In := ⟨1,1,0, 1,1, 0,1, 5,1, 300,400, 1,1⟩; observe i = view i) ∧
    (let i : In := ⟨1,1,0, 0,1, 0,0, 0,7, 100,999, 0,1⟩; observe i = view i) := by
  refine ⟨by decide +kernel, by decide +kernel, by decide +kernel, by decide +kernel,
          by decide +kernel, by decide +kernel, by decide +kernel, by decide +kernel,
          by decide +kernel⟩

private theorem andB (a b : Bool) : (flagB a &&& flagB b) = flagB (a && b) := by
  cases a <;> cases b <;> rfl
private theorem orB (a b : Bool) : (flagB a ||| flagB b) = flagB (a || b) := by
  cases a <;> cases b <;> rfl
private theorem notB (a : Bool) : (~~~ flagB a) = flagB (!a) := by
  cases a <;> rfl
private theorem eq6B (a b : Nat) :
    (if BitVec.ofNat 6 (a % 64) = BitVec.ofNat 6 (b % 64) then (1 : BitVec 1) else 0) =
    flagB (decide (u6 a = u6 b)) := by
  unfold u6 flagB
  have ha : a % 64 < 64 := Nat.mod_lt _ (by decide)
  have hb : b % 64 < 64 := Nat.mod_lt _ (by decide)
  by_cases h : a % 64 = b % 64
  · simp [h]
  · have hne : BitVec.ofNat 6 (a % 64) ≠ BitVec.ofNat 6 (b % 64) := by
      intro heq
      have htn := congrArg BitVec.toNat heq
      simp [Nat.mod_eq_of_lt ha, Nat.mod_eq_of_lt hb] at htn
      exact h htn
    simp [h, hne]

private theorem natToFlag (n : Nat) : BitVec.ofNat 1 (n % 2) = flagB (b1 n) := by
  unfold b1 flagB
  have h : n % 2 = 0 ∨ n % 2 = 1 := by omega
  rcases h with h0 | h1
  · simp [h0]
  · simp [h1]

private theorem bv1_of_toNat (x : BitVec 1) : BitVec.ofNat 1 x.toNat = x := by
  rw [BitVec.ofNat_toNat, BitVec.setWidth_eq]
private theorem bv6_of_toNat (x : BitVec 6) : BitVec.ofNat 6 x.toNat = x := by
  rw [BitVec.ofNat_toNat, BitVec.setWidth_eq]
private theorem bv32_of_toNat (x : BitVec 32) : BitVec.ofNat 32 x.toNat = x := by
  rw [BitVec.ofNat_toNat, BitVec.setWidth_eq]
private theorem flagToNat (b : Bool) : (flagB b).toNat = b.toNat := by
  cases b <;> rfl
private theorem mux6 (c : Bool) (t e : BitVec 6) :
    (if flagB c = 1 then t else e) = (if c then t else e) := by
  cases c <;> rfl
private theorem mux32 (c : Bool) (t e : BitVec 32) :
    (if flagB c = 1 then t else e) = (if c then t else e) := by
  cases c <;> rfl

-- Input pin lemmas
private theorem p_live (i : In) : pin i "live_lease_i" = flagB (b1 i.live_lease_i) := natToFlag _
private theorem p_pcv (i : In) : pin i "pc_valid_i" = flagB (b1 i.pc_valid_i) := natToFlag _
private theorem p_sel (i : In) : pin i "select_attempt_i" = flagB (b1 i.select_attempt_i) := natToFlag _
private theorem p_o0 (i : In) : pin i "open0_i" = flagB (b1 i.open0_i) := natToFlag _
private theorem p_o1 (i : In) : pin i "open1_i" = flagB (b1 i.open1_i) := natToFlag _
private theorem p_c0 (i : In) : pin i "closing0_i" = flagB (b1 i.closing0_i) := natToFlag _
private theorem p_c1 (i : In) : pin i "closing1_i" = flagB (b1 i.closing1_i) := natToFlag _
private theorem p_h0 (i : In) : pin i "hit0_i" = flagB (b1 i.hit0_i) := natToFlag _
private theorem p_h1 (i : In) : pin i "hit1_i" = flagB (b1 i.hit1_i) := natToFlag _
private theorem p_ord0 (i : In) : pin6 i "ord0_i" = BitVec.ofNat 6 (i.ord0_i % 64) := rfl
private theorem p_ord1 (i : In) : pin6 i "ord1_i" = BitVec.ofNat 6 (i.ord1_i % 64) := rfl
private theorem p_txn0 (i : In) : pin32 i "txn0_i" = BitVec.ofNat 32 (i.txn0_i % (2 ^ 32)) := rfl
private theorem p_txn1 (i : In) : pin32 i "txn1_i" = BitVec.ofNat 32 (i.txn1_i % (2 ^ 32)) := rfl

-- Wire lemmas matching Imported.lean w0..w38
private theorem w_w0 (i : In) : pin i "w0" = flagB (b1 i.live_lease_i && b1 i.pc_valid_i) := by
  change BitVec.ofNat 1 (pin i "live_lease_i" &&& pin i "pc_valid_i").toNat = _
  rw [bv1_of_toNat, p_live, p_pcv, andB]
private theorem w_w1 (i : In) : pin i "w1" = flagB (b1 i.live_lease_i && b1 i.pc_valid_i) := by
  change BitVec.ofNat 1 (pin i "live_lease_i" &&& pin i "pc_valid_i").toNat = _
  rw [bv1_of_toNat, p_live, p_pcv, andB]
private theorem w_w2 (i : In) : pin i "w2" = flagB (b1 i.open0_i && b1 i.open1_i) := by
  change BitVec.ofNat 1 (pin i "open0_i" &&& pin i "open1_i").toNat = _
  rw [bv1_of_toNat, p_o0, p_o1, andB]
private theorem w_w3 (i : In) : pin i "w3" = flagB (decide (u6 i.ord0_i = u6 i.ord1_i)) := by
  change BitVec.ofNat 1 (if pin6 i "ord0_i" = pin6 i "ord1_i" then (1 : BitVec 1) else 0).toNat = _
  rw [bv1_of_toNat, p_ord0, p_ord1, eq6B]
private theorem w_w4 (i : In) : pin i "w4" = flagB (!b1 i.select_attempt_i) := by
  change BitVec.ofNat 1 (~~~ pin i "select_attempt_i").toNat = _
  rw [bv1_of_toNat, p_sel, notB]
private theorem w_w5 (i : In) : pin i "w5" = flagB (!b1 i.closing0_i) := by
  change BitVec.ofNat 1 (~~~ pin i "closing0_i").toNat = _
  rw [bv1_of_toNat, p_c0, notB]
private theorem w_w6 (i : In) : pin i "w6" = flagB (!b1 i.select_attempt_i) := by
  change BitVec.ofNat 1 (~~~ pin i "select_attempt_i").toNat = _
  rw [bv1_of_toNat, p_sel, notB]
private theorem w_w7 (i : In) : pin i "w7" = flagB (!b1 i.closing1_i) := by
  change BitVec.ofNat 1 (~~~ pin i "closing1_i").toNat = _
  rw [bv1_of_toNat, p_c1, notB]
private theorem w_w8 (i : In) : pin i "w8" = flagB (!b1 i.select_attempt_i) := by
  change BitVec.ofNat 1 (~~~ pin i "select_attempt_i").toNat = _
  rw [bv1_of_toNat, p_sel, notB]
private theorem w_w9 (i : In) : pin i "w9" = flagB (!b1 i.select_attempt_i) := by
  change BitVec.ofNat 1 (~~~ pin i "select_attempt_i").toNat = _
  rw [bv1_of_toNat, p_sel, notB]
private theorem w_w10 (i : In) :
    pin i "w10" = flagB ((b1 i.live_lease_i && b1 i.pc_valid_i) && !b1 i.select_attempt_i) := by
  change BitVec.ofNat 1 (pin i "w0" &&& pin i "w4").toNat = _
  rw [bv1_of_toNat, w_w0, w_w4, andB]
private theorem w_w11 (i : In) :
    pin i "w11" = flagB (((b1 i.live_lease_i && b1 i.pc_valid_i) && !b1 i.select_attempt_i) && b1 i.open0_i) := by
  change BitVec.ofNat 1 (pin i "w10" &&& pin i "open0_i").toNat = _
  rw [bv1_of_toNat, w_w10, p_o0, andB]
private theorem w_w12 (i : In) :
    pin i "w12" = flagB ((((b1 i.live_lease_i && b1 i.pc_valid_i) && !b1 i.select_attempt_i) && b1 i.open0_i) && !b1 i.closing0_i) := by
  change BitVec.ofNat 1 (pin i "w11" &&& pin i "w5").toNat = _
  rw [bv1_of_toNat, w_w11, w_w5, andB]
private theorem w_elig0 (i : In) : pin i "elig0" = flagB (elig0Spec i) := by
  change BitVec.ofNat 1 (pin i "w12" &&& pin i "hit0_i").toNat = _
  rw [bv1_of_toNat, w_w12, p_h0, andB]; rfl
private theorem w_w14 (i : In) :
    pin i "w14" = flagB ((b1 i.live_lease_i && b1 i.pc_valid_i) && !b1 i.select_attempt_i) := by
  change BitVec.ofNat 1 (pin i "w1" &&& pin i "w6").toNat = _
  rw [bv1_of_toNat, w_w1, w_w6, andB]
private theorem w_w15 (i : In) :
    pin i "w15" = flagB (((b1 i.live_lease_i && b1 i.pc_valid_i) && !b1 i.select_attempt_i) && b1 i.open1_i) := by
  change BitVec.ofNat 1 (pin i "w14" &&& pin i "open1_i").toNat = _
  rw [bv1_of_toNat, w_w14, p_o1, andB]
private theorem w_w16 (i : In) :
    pin i "w16" = flagB ((((b1 i.live_lease_i && b1 i.pc_valid_i) && !b1 i.select_attempt_i) && b1 i.open1_i) && !b1 i.closing1_i) := by
  change BitVec.ofNat 1 (pin i "w15" &&& pin i "w7").toNat = _
  rw [bv1_of_toNat, w_w15, w_w7, andB]
private theorem w_elig1 (i : In) : pin i "elig1" = flagB (elig1Spec i) := by
  change BitVec.ofNat 1 (pin i "w16" &&& pin i "hit1_i").toNat = _
  rw [bv1_of_toNat, w_w16, p_h1, andB]; rfl
private theorem w_same_ord (i : In) : pin i "same_ord" = flagB (sameOrdSpec i) := by
  change BitVec.ofNat 1 (pin i "w2" &&& pin i "w3").toNat = _
  rw [bv1_of_toNat, w_w2, w_w3, andB]; rfl
private theorem w_w19 (i : In) : pin i "w19" = flagB (elig0Spec i && elig1Spec i) := by
  change BitVec.ofNat 1 (pin i "elig0" &&& pin i "elig1").toNat = _
  rw [bv1_of_toNat, w_elig0, w_elig1, andB]
private theorem w_w20 (i : In) : pin i "w20" = flagB (!elig1Spec i) := by
  change BitVec.ofNat 1 (~~~ pin i "elig1").toNat = _
  rw [bv1_of_toNat, w_elig1, notB]
private theorem w_w21 (i : In) : pin i "w21" = flagB (!sameOrdSpec i) := by
  change BitVec.ofNat 1 (~~~ pin i "same_ord").toNat = _
  rw [bv1_of_toNat, w_same_ord, notB]
private theorem w_w22 (i : In) : pin i "w22" = flagB (!elig0Spec i) := by
  change BitVec.ofNat 1 (~~~ pin i "elig0").toNat = _
  rw [bv1_of_toNat, w_elig0, notB]
private theorem w_w23 (i : In) : pin i "w23" = flagB (!sameOrdSpec i) := by
  change BitVec.ofNat 1 (~~~ pin i "same_ord").toNat = _
  rw [bv1_of_toNat, w_same_ord, notB]
private theorem w_w24 (i : In) : pin i "w24" = flagB ((elig0Spec i && elig1Spec i) || sameOrdSpec i) := by
  change BitVec.ofNat 1 (pin i "w19" ||| pin i "same_ord").toNat = _
  rw [bv1_of_toNat, w_w19, w_same_ord, orB]
private theorem w_w25 (i : In) : pin i "w25" = flagB (ambiguousSpec i) := by
  change BitVec.ofNat 1 (pin i "w8" &&& pin i "w24").toNat = _
  rw [bv1_of_toNat, w_w8, w_w24, andB]; rfl
private theorem w_w26 (i : In) : pin i "w26" = flagB (elig0Spec i && !elig1Spec i) := by
  change BitVec.ofNat 1 (pin i "elig0" &&& pin i "w20").toNat = _
  rw [bv1_of_toNat, w_elig0, w_w20, andB]
private theorem w_u0 (i : In) : pin i "u0" = flagB (u0Spec i) := by
  change BitVec.ofNat 1 (pin i "w26" &&& pin i "w21").toNat = _
  rw [bv1_of_toNat, w_w26, w_w21, andB]; rfl
private theorem w_w28 (i : In) : pin i "w28" = flagB (elig1Spec i && !elig0Spec i) := by
  change BitVec.ofNat 1 (pin i "elig1" &&& pin i "w22").toNat = _
  rw [bv1_of_toNat, w_elig1, w_w22, andB]
private theorem w_u1 (i : In) : pin i "u1" = flagB (u1Spec i) := by
  change BitVec.ofNat 1 (pin i "w28" &&& pin i "w23").toNat = _
  rw [bv1_of_toNat, w_w28, w_w23, andB]; rfl
private theorem w_w30 (i : In) : pin i "w30" = flagB (!ambiguousSpec i) := by
  change BitVec.ofNat 1 (~~~ pin i "w25").toNat = _
  rw [bv1_of_toNat, w_w25, notB]
private theorem w_w31 (i : In) : pin i "w31" = flagB (matchValidSpec i) := by
  change BitVec.ofNat 1 (pin i "u0" ||| pin i "u1").toNat = _
  rw [bv1_of_toNat, w_u0, w_u1, orB]; rfl
private theorem w_w32 (i : In) :
    pin6 i "w32" = (if u0Spec i then BitVec.ofNat 6 (i.ord0_i % 64) else BitVec.ofNat 6 0) := by
  change BitVec.ofNat 6 (if pin i "u0" = 1 then pin6 i "ord0_i" else BitVec.ofNat 6 0).toNat = _
  rw [bv6_of_toNat, w_u0, p_ord0, mux6]
private theorem w_w33 (i : In) :
    pin6 i "w33" = BitVec.ofNat 6 (chainSpec i) := by
  change BitVec.ofNat 6 (if pin i "u1" = 1 then pin6 i "ord1_i" else pin6 i "w32").toNat = _
  rw [bv6_of_toNat, w_u1, p_ord1, w_w32, mux6]
  unfold chainSpec u6
  cases u1Spec i <;> cases u0Spec i <;> rfl
private theorem w_w34 (i : In) :
    pin32 i "w34" = (if u0Spec i then BitVec.ofNat 32 (i.txn0_i % (2 ^ 32)) else BitVec.ofNat 32 0) := by
  change BitVec.ofNat 32 (if pin i "u0" = 1 then pin32 i "txn0_i" else BitVec.ofNat 32 0).toNat = _
  rw [bv32_of_toNat, w_u0, p_txn0, mux32]
private theorem w_w35 (i : In) :
    pin32 i "w35" = BitVec.ofNat 32 (txnSpec i) := by
  change BitVec.ofNat 32 (if pin i "u1" = 1 then pin32 i "txn1_i" else pin32 i "w34").toNat = _
  rw [bv32_of_toNat, w_u1, p_txn1, w_w34, mux32]
  unfold txnSpec u32
  cases u1Spec i <;> cases u0Spec i <;> rfl
private theorem w_w36 (i : In) : pin i "w36" = flagB (!matchValidSpec i) := by
  change BitVec.ofNat 1 (~~~ pin i "w31").toNat = _
  rw [bv1_of_toNat, w_w31, notB]
private theorem w_w37 (i : In) : pin i "w37" = flagB (!matchValidSpec i && !ambiguousSpec i) := by
  change BitVec.ofNat 1 (pin i "w36" &&& pin i "w30").toNat = _
  rw [bv1_of_toNat, w_w36, w_w30, andB]
private theorem w_w38 (i : In) : pin i "w38" = flagB (unmatchedSpec i) := by
  change BitVec.ofNat 1 (pin i "w37" &&& pin i "w9").toNat = _
  rw [bv1_of_toNat, w_w37, w_w9, andB]; rfl

private theorem vr_bool (b : Bool) : ValueRefines (Val.mk 1 b.toNat) (Val.bits 1 (flagB b).toNat) := by
  rw [flagToNat]; cases b <;> exact ⟨rfl, rfl⟩
private theorem vr_u6 (n : Nat) : ValueRefines (Val.mk 6 n) (Val.bits 6 (BitVec.ofNat 6 n).toNat) := by
  unfold Val.mk; simp [BitVec.toNat_ofNat]; exact ⟨rfl, rfl⟩
private theorem vr_u32 (n : Nat) : ValueRefines (Val.mk 32 n) (Val.bits 32 (BitVec.ofNat 32 n).toNat) := by
  unfold Val.mk; simp [BitVec.toNat_ofNat]; exact ⟨rfl, rfl⟩

theorem correct : Refines FrozenContract.spec (FrozenContract.model impl) := by
  have _w := behavioral_witnesses
  have _t1 := select_attempt_always_faults_and_blocks
  have _t2 := match_valid_requires_unique_eligible
  have _t3 := zero_leakage_when_unmatched
  have _t4 := closing_bank_excluded
  have _t5 := unique_bank_projects_exact_chain_and_txn
  apply Certificate.refines
  refine {timebase := rfl, relation := fun _ _ => True, init := fun _ => trivial,
          step := fun _ _ _ _ _ => trivial, observe := ?_}
  intro _ t i o _
  let j := FrozenContract.normalizeInput i
  change OutputsRefine (observe j)
    [("match_valid_o", Val.bits 1 (pin j "w31").toNat),
     ("bank_o", Val.bits 1 (pin j "u1").toNat),
     ("chain_o", Val.bits 6 (pin6 j "w33").toNat),
     ("txn_o", Val.bits 32 (pin32 j "w35").toNat),
     ("ambiguous_o", Val.bits 1 (pin j "w25").toNat),
     ("unmatched_o", Val.bits 1 (pin j "w38").toNat),
     ("select_fault_o", Val.bits 1 (pin j "select_attempt_i").toNat)]
  rw [w_w31, w_u1, w_w33, w_w35, w_w25, w_w38, p_sel]
  simp only [observe, bankSpec, selectFaultSpec, OutputsRefine, all₂_cons, all₂_nil, true_and, and_true]
  exact ⟨vr_bool _, vr_bool _, vr_u6 _, vr_u32 _, vr_bool _, vr_bool _, vr_bool _⟩

end CuV4N1SelectGate
