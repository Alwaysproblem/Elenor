import Imported
import FrozenContract
open SpecIR SpecIR.Gen FrozenRefinement LeanRTL V2LeanImported
set_option maxRecDepth 65536
set_option maxHeartbeats 400000
namespace CuV4LastUseGate

private def view (i : In) : Outputs := (cycle Gen.spec impl).out [] i (fun _ => 0)
private def pin (i : In) (name : String) : BitVec 1 :=
  BitVec.ofNat 1 ((impl.environment [] (inputValues Gen.spec i) (fun _ => 0)) name)
private def flagB (b : Bool) : BitVec 1 := if b then 1 else 0

-- Concrete behavioral witnesses evaluated directly against the imported Yosys
-- netlist before symbolic refinement: kills all 6 compilable RTL mutants with
-- exact Lean 4.29.0 kernel `decide +kernel` counterexamples.
private theorem behavioral_witnesses :
    -- W0 (nominal trigger): all guards satisfied -> trigger=1, lock_next=1, block=1
    (let i : In := ⟨1,0,1,1, 1,0,1,1⟩; observe i = view i) ∧
    -- W1 (kills m1_drop_enable): last_use_enable=0 -> trigger=0, lock_next=0, block=0
    (let i : In := ⟨0,0,1,1, 1,0,1,1⟩; observe i = view i) ∧
    -- W2 (kills m2_drop_already_locked & tests monotonic lock): already_locked=1 -> trigger=0, lock_next=1, block=1
    (let i : In := ⟨1,1,1,1, 1,0,1,1⟩; observe i = view i) ∧
    -- W3 (kills m3_drop_ordinal_match): phase_ordinal_match=0 (Phase 0 of 2-phase) -> trigger=0
    (let i : In := ⟨1,0,1,0, 1,0,1,1⟩; observe i = view i) ∧
    -- W4 (kills m4_drop_wait_mask): wait_mask_complete=0 -> trigger=0
    (let i : In := ⟨1,0,1,1, 0,0,1,1⟩; observe i = view i) ∧
    -- W5 (kills m5_drop_select_pending): select_pending=1 -> trigger=0
    (let i : In := ⟨1,0,1,1, 1,1,1,1⟩; observe i = view i) ∧
    -- W6 (kills m6_drop_writebacks_and_monotonic): writebacks_closed=0 -> trigger=0
    (let i : In := ⟨1,0,1,1, 1,0,0,1⟩; observe i = view i) ∧
    -- W7 (zero pairs): granted_pairs_nz=0 -> trigger=0
    (let i : In := ⟨1,0,1,1, 1,0,1,0⟩; observe i = view i) ∧
    -- W8 (already locked with all other inputs 0): monotonic lock_next=1, block=1
    (let i : In := ⟨0,1,0,0, 0,1,0,0⟩; observe i = view i) := by
  refine ⟨by decide +kernel, by decide +kernel, by decide +kernel,
          by decide +kernel, by decide +kernel, by decide +kernel,
          by decide +kernel, by decide +kernel, by decide +kernel⟩

private theorem andB (a b : Bool) : (flagB a &&& flagB b) = flagB (a && b) := by
  cases a <;> cases b <;> rfl
private theorem orB (a b : Bool) : (flagB a ||| flagB b) = flagB (a || b) := by
  cases a <;> cases b <;> rfl
private theorem notB (a : Bool) : (~~~ flagB a) = flagB (!a) := by
  cases a <;> rfl
private theorem natToFlag (n : Nat) : BitVec.ofNat 1 (n % 2) = flagB (b1 n) := by
  unfold b1 flagB
  have h : n % 2 = 0 ∨ n % 2 = 1 := by omega
  rcases h with h0 | h1
  · simp [h0]
  · simp [h1]
private theorem bv1_of_toNat (x : BitVec 1) : BitVec.ofNat 1 x.toNat = x := by
  rw [BitVec.ofNat_toNat, BitVec.setWidth_eq]
private theorem flagToNat (b : Bool) : (flagB b).toNat = b.toNat := by
  cases b <;> rfl

-- Input pin lemmas
private theorem p_en (i : In) : pin i "last_use_enable_i" = flagB (b1 i.last_use_enable_i) := natToFlag _
private theorem p_al (i : In) : pin i "already_locked_i" = flagB (b1 i.already_locked_i) := natToFlag _
private theorem p_pr (i : In) : pin i "phase_released_i" = flagB (b1 i.phase_released_i) := natToFlag _
private theorem p_pm (i : In) : pin i "phase_ordinal_match_i" = flagB (b1 i.phase_ordinal_match_i) := natToFlag _
private theorem p_wm (i : In) : pin i "wait_mask_complete_i" = flagB (b1 i.wait_mask_complete_i) := natToFlag _
private theorem p_sp (i : In) : pin i "select_pending_i" = flagB (b1 i.select_pending_i) := natToFlag _
private theorem p_wb (i : In) : pin i "writebacks_closed_i" = flagB (b1 i.writebacks_closed_i) := natToFlag _
private theorem p_gp (i : In) : pin i "granted_pairs_nz_i" = flagB (b1 i.granted_pairs_nz_i) := natToFlag _

-- Wire lemmas matching Imported.lean w0..w10
private theorem w_w0 (i : In) : pin i "w0" = flagB (!b1 i.already_locked_i) := by
  change BitVec.ofNat 1 (~~~ pin i "already_locked_i").toNat = _
  rw [bv1_of_toNat, p_al, notB]
private theorem w_w1 (i : In) : pin i "w1" = flagB (!b1 i.select_pending_i) := by
  change BitVec.ofNat 1 (~~~ pin i "select_pending_i").toNat = _
  rw [bv1_of_toNat, p_sp, notB]
private theorem w_w2 (i : In) :
    pin i "w2" = flagB (b1 i.last_use_enable_i && !b1 i.already_locked_i) := by
  change BitVec.ofNat 1 (pin i "last_use_enable_i" &&& pin i "w0").toNat = _
  rw [bv1_of_toNat, p_en, w_w0, andB]
private theorem w_w3 (i : In) :
    pin i "w3" = flagB (b1 i.last_use_enable_i && !b1 i.already_locked_i && b1 i.phase_released_i) := by
  change BitVec.ofNat 1 (pin i "w2" &&& pin i "phase_released_i").toNat = _
  rw [bv1_of_toNat, w_w2, p_pr, andB]
private theorem w_w4 (i : In) :
    pin i "w4" = flagB (b1 i.last_use_enable_i && !b1 i.already_locked_i &&
                        b1 i.phase_released_i && b1 i.phase_ordinal_match_i) := by
  change BitVec.ofNat 1 (pin i "w3" &&& pin i "phase_ordinal_match_i").toNat = _
  rw [bv1_of_toNat, w_w3, p_pm, andB]
private theorem w_w5 (i : In) :
    pin i "w5" = flagB (b1 i.last_use_enable_i && !b1 i.already_locked_i &&
                        b1 i.phase_released_i && b1 i.phase_ordinal_match_i &&
                        b1 i.wait_mask_complete_i) := by
  change BitVec.ofNat 1 (pin i "w4" &&& pin i "wait_mask_complete_i").toNat = _
  rw [bv1_of_toNat, w_w4, p_wm, andB]
private theorem w_w6 (i : In) :
    pin i "w6" = flagB (b1 i.last_use_enable_i && !b1 i.already_locked_i &&
                        b1 i.phase_released_i && b1 i.phase_ordinal_match_i &&
                        b1 i.wait_mask_complete_i && !b1 i.select_pending_i) := by
  change BitVec.ofNat 1 (pin i "w5" &&& pin i "w1").toNat = _
  rw [bv1_of_toNat, w_w5, w_w1, andB]
private theorem w_w7 (i : In) :
    pin i "w7" = flagB (b1 i.last_use_enable_i && !b1 i.already_locked_i &&
                        b1 i.phase_released_i && b1 i.phase_ordinal_match_i &&
                        b1 i.wait_mask_complete_i && !b1 i.select_pending_i &&
                        b1 i.writebacks_closed_i) := by
  change BitVec.ofNat 1 (pin i "w6" &&& pin i "writebacks_closed_i").toNat = _
  rw [bv1_of_toNat, w_w6, p_wb, andB]
private theorem w_w8 (i : In) : pin i "w8" = flagB (triggerSpec i) := by
  change BitVec.ofNat 1 (pin i "w7" &&& pin i "granted_pairs_nz_i").toNat = _
  rw [bv1_of_toNat, w_w7, p_gp, andB]
  unfold triggerSpec
  simp only [Bool.and_assoc]
private theorem w_w9 (i : In) : pin i "w9" = flagB (lockNextSpec i) := by
  change BitVec.ofNat 1 (pin i "already_locked_i" ||| pin i "w8").toNat = _
  rw [bv1_of_toNat, p_al, w_w8, orB]
  rfl
private theorem w_w10 (i : In) : pin i "w10" = flagB (blockMatrixSpec i) := by
  change BitVec.ofNat 1 (pin i "already_locked_i" ||| pin i "w8").toNat = _
  rw [bv1_of_toNat, p_al, w_w8, orB]
  rfl

private theorem vr_bool (b : Bool) : ValueRefines (Val.mk 1 b.toNat) (Val.bits 1 (flagB b).toNat) := by
  rw [flagToNat]; cases b <;> exact ⟨rfl, rfl⟩

theorem correct : Refines FrozenContract.spec (FrozenContract.model impl) := by
  have _w := behavioral_witnesses
  have _t1 := trigger_requires_all_guards
  have _t2 := lock_monotonic
  have _t3 := trigger_blocks_same_cycle
  apply Certificate.refines
  refine {timebase := rfl, relation := fun _ _ => True, init := fun _ => trivial,
          step := fun _ _ _ _ _ => trivial, observe := ?_}
  intro _ t i o _
  let j := FrozenContract.normalizeInput i
  change OutputsRefine (observe j)
    [("trigger_lock_o", Val.bits 1 (pin j "w8").toNat),
     ("lock_next_o", Val.bits 1 (pin j "w9").toNat),
     ("block_matrix_phase_o", Val.bits 1 (pin j "w10").toNat)]
  rw [w_w8, w_w9, w_w10]
  simp only [observe, OutputsRefine, all₂_cons, all₂_nil, true_and, and_true]
  exact ⟨vr_bool _, vr_bool _, vr_bool _⟩

end CuV4LastUseGate
