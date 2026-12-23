import Imported
import FrozenContract
open SpecIR SpecIR.Gen FrozenRefinement LeanRTL V2LeanImported
set_option maxRecDepth 65536
set_option maxHeartbeats 400000
namespace CuV4SupplyArbGate

private def view (i : In) : Outputs := (cycle Gen.spec impl).out [] i (fun _ => 0)
private def pin (i : In) (name : String) : BitVec 1 :=
  BitVec.ofNat 1 ((impl.environment [] (inputValues Gen.spec i) (fun _ => 0)) name)
private def flagB (b : Bool) : BitVec 1 := if b then 1 else 0

-- Concrete behavioral witnesses evaluated directly against the imported Yosys
-- netlist before symbolic refinement: kills all 6 compilable RTL mutants with
-- exact Lean 4.29.0 kernel `decide +kernel` counterexamples.
private theorem behavioral_witnesses :
    -- W0 (nominal c1 behind): enable=1, both_ready=1, c1_behind=1 -> hint=(1,1)
    (let i : In := ⟨1,1,0,1,0,0, 1,1,0⟩; observe i = view i) ∧
    -- W1 (kills m1_drop_streak_cap): streak_at_max=1, streak_ctx=1, c1_behind=1 -> hint=(0,0)
    (let i : In := ⟨1,1,0,1,1,1, 1,0,0⟩; observe i = view i) ∧
    -- W2 (kills m2_drop_dir_flip_guard): streak_at_max=1, streak_ctx=1, c0_behind=1 -> hint=(1,0)
    (let i : In := ⟨1,1,1,0,1,1, 1,0,0⟩; observe i = view i) ∧
    -- W3 (kills m3_drop_wrap_guard): streak_at_max=1, streak_ctx=1, accept_ctx=1 -> inc=0, load1=0, reset=0
    (let i : In := ⟨1,1,0,1,1,1, 1,1,0⟩; observe i = view i) ∧
    -- W4 (kills m4_drop_contradiction_guard): c0_behind=1, c1_behind=1 -> hint=(0,0)
    (let i : In := ⟨1,1,1,1,0,0, 0,0,0⟩; observe i = view i) ∧
    -- W5 (kills m5_drop_enable_clear_guard): enable=0, c1_behind=1 -> hint=(0,0), reset=1
    (let i : In := ⟨0,1,0,1,0,0, 1,1,0⟩; observe i = view i) ∧
    -- W6 (kills m6_drop_both_ready_gate): both_ready=0, accept=1 -> inc=0, load1=0, reset=0
    (let i : In := ⟨1,0,0,1,0,0, 1,1,0⟩; observe i = view i) ∧
    -- W7 (clear=1): clear=1, enable=1, c0_behind=1 -> hint=(0,0), reset=1
    (let i : In := ⟨1,1,1,0,0,0, 1,0,1⟩; observe i = view i) ∧
    -- W8 (symmetric c0 behind + inc): enable=1, both_ready=1, c0_behind=1, streak_ctx=0, accept_ctx=0
    (let i : In := ⟨1,1,1,0,0,0, 1,0,0⟩; observe i = view i) := by
  refine ⟨by decide +kernel, by decide +kernel, by decide +kernel, by decide +kernel,
          by decide +kernel, by decide +kernel, by decide +kernel, by decide +kernel,
          by decide +kernel⟩

private theorem andB (a b : Bool) : (flagB a &&& flagB b) = flagB (a && b) := by
  cases a <;> cases b <;> rfl
private theorem orB (a b : Bool) : (flagB a ||| flagB b) = flagB (a || b) := by
  cases a <;> cases b <;> rfl
private theorem xorB (a b : Bool) : (flagB a ^^^ flagB b) = flagB (a != b) := by
  cases a <;> cases b <;> rfl
private theorem notB (a : Bool) : (~~~ flagB a) = flagB (!a) := by
  cases a <;> rfl
private theorem notXorEq (a b : Bool) : (!(a != b)) = (a == b) := by
  cases a <;> cases b <;> rfl
private theorem muxB (c a b : Bool) :
    ((c && a) || (!c && b)) = (if c then a else b) := by
  cases c <;> cases a <;> cases b <;> rfl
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
private theorem p_en (i : In) : pin i "enable_i" = flagB (b1 i.enable_i) := natToFlag _
private theorem p_br (i : In) : pin i "both_ready_i" = flagB (b1 i.both_ready_i) := natToFlag _
private theorem p_c0 (i : In) : pin i "c0_behind_i" = flagB (b1 i.c0_behind_i) := natToFlag _
private theorem p_c1 (i : In) : pin i "c1_behind_i" = flagB (b1 i.c1_behind_i) := natToFlag _
private theorem p_sc (i : In) : pin i "streak_ctx_i" = flagB (b1 i.streak_ctx_i) := natToFlag _
private theorem p_sm (i : In) : pin i "streak_at_max_i" = flagB (b1 i.streak_at_max_i) := natToFlag _
private theorem p_ac (i : In) : pin i "accept_i" = flagB (b1 i.accept_i) := natToFlag _
private theorem p_ax (i : In) : pin i "accept_ctx_i" = flagB (b1 i.accept_ctx_i) := natToFlag _
private theorem p_cl (i : In) : pin i "clear_i" = flagB (b1 i.clear_i) := natToFlag _

-- Wire lemmas matching Imported.lean w0..w24
private theorem w_w0 (i : In) : pin i "w0" = flagB (!b1 i.clear_i) := by
  change BitVec.ofNat 1 (~~~ pin i "clear_i").toNat = _
  rw [bv1_of_toNat, p_cl, notB]
private theorem w_w1 (i : In) : pin i "w1" = flagB (!b1 i.enable_i) := by
  change BitVec.ofNat 1 (~~~ pin i "enable_i").toNat = _
  rw [bv1_of_toNat, p_en, notB]
private theorem w_w2 (i : In) : pin i "w2" = flagB (!b1 i.streak_at_max_i) := by
  change BitVec.ofNat 1 (~~~ pin i "streak_at_max_i").toNat = _
  rw [bv1_of_toNat, p_sm, notB]
private theorem w_w3 (i : In) : pin i "w3" = flagB (nextResetSpec i) := by
  change BitVec.ofNat 1 (pin i "clear_i" ||| pin i "w1").toNat = _
  rw [bv1_of_toNat, p_cl, w_w1, orB]; rfl
private theorem w_w4 (i : In) : pin i "w4" = flagB (b1 i.c0_behind_i != b1 i.c1_behind_i) := by
  change BitVec.ofNat 1 (pin i "c0_behind_i" ^^^ pin i "c1_behind_i").toNat = _
  rw [bv1_of_toNat, p_c0, p_c1, xorB]
private theorem w_w5 (i : In) : pin i "w5" = flagB (wantCtx i != b1 i.streak_ctx_i) := by
  change BitVec.ofNat 1 (pin i "c1_behind_i" ^^^ pin i "streak_ctx_i").toNat = _
  rw [bv1_of_toNat, p_c1, p_sc, xorB]; rfl
private theorem w_w6 (i : In) : pin i "w6" = flagB (!sameCtx i) := by
  change BitVec.ofNat 1 (pin i "accept_ctx_i" ^^^ pin i "streak_ctx_i").toNat = _
  rw [bv1_of_toNat, p_ax, p_sc, xorB]
  unfold sameCtx
  cases b1 i.accept_ctx_i <;> cases b1 i.streak_ctx_i <;> rfl
private theorem w_w7 (i : In) : pin i "w7" = flagB (b1 i.enable_i && !b1 i.clear_i) := by
  change BitVec.ofNat 1 (pin i "enable_i" &&& pin i "w0").toNat = _
  rw [bv1_of_toNat, p_en, w_w0, andB]
private theorem w_want_valid (i : In) : pin i "want_valid" = flagB (wantValid i) := by
  change BitVec.ofNat 1 (pin i "w7" &&& pin i "w4").toNat = _
  rw [bv1_of_toNat, w_w7, w_w4, andB]; rfl
private theorem w_want_eq (i : In) : pin i "want_eq_streak" = flagB (wantCtx i == b1 i.streak_ctx_i) := by
  change BitVec.ofNat 1 (~~~ pin i "w5").toNat = _
  rw [bv1_of_toNat, w_w5, notB, notXorEq]
private theorem w_w10 (i : In) : pin i "w10" = flagB (!nextResetSpec i) := by
  change BitVec.ofNat 1 (~~~ pin i "w3").toNat = _
  rw [bv1_of_toNat, w_w3, notB]
private theorem w_same_ctx (i : In) : pin i "same_ctx" = flagB (sameCtx i) := by
  change BitVec.ofNat 1 (~~~ pin i "w6").toNat = _
  rw [bv1_of_toNat, w_w6, notB, Bool.not_not]
private theorem w_capped (i : In) : pin i "capped" = flagB (capped i) := by
  change BitVec.ofNat 1 (pin i "streak_at_max_i" &&& pin i "want_eq_streak").toNat = _
  rw [bv1_of_toNat, p_sm, w_want_eq, andB]; rfl
private theorem w_w13 (i : In) : pin i "w13" = flagB (!nextResetSpec i && b1 i.both_ready_i) := by
  change BitVec.ofNat 1 (pin i "w10" &&& pin i "both_ready_i").toNat = _
  rw [bv1_of_toNat, w_w10, p_br, andB]
private theorem w_contested (i : In) : pin i "contested_accept" = flagB (contestedAccept i) := by
  change BitVec.ofNat 1 (pin i "w13" &&& pin i "accept_i").toNat = _
  rw [bv1_of_toNat, w_w13, p_ac, andB]; rfl
private theorem w_w15 (i : In) : pin i "w15" = flagB (nextLoad1Spec i) := by
  change BitVec.ofNat 1 (pin i "contested_accept" &&& pin i "w6").toNat = _
  rw [bv1_of_toNat, w_contested, w_w6, andB]; rfl
private theorem w_w16 (i : In) : pin i "w16" = flagB (contestedAccept i && sameCtx i) := by
  change BitVec.ofNat 1 (pin i "contested_accept" &&& pin i "same_ctx").toNat = _
  rw [bv1_of_toNat, w_contested, w_same_ctx, andB]
private theorem w_w17 (i : In) : pin i "w17" = flagB (nextIncSpec i) := by
  change BitVec.ofNat 1 (pin i "w16" &&& pin i "w2").toNat = _
  rw [bv1_of_toNat, w_w16, w_w2, andB]; rfl
private theorem w_w18 (i : In) : pin i "w18" = flagB (nextLoad1Spec i && b1 i.accept_ctx_i) := by
  change BitVec.ofNat 1 (pin i "w15" &&& pin i "accept_ctx_i").toNat = _
  rw [bv1_of_toNat, w_w15, p_ax, andB]
private theorem w_w19 (i : In) : pin i "w19" = flagB (!capped i) := by
  change BitVec.ofNat 1 (~~~ pin i "capped").toNat = _
  rw [bv1_of_toNat, w_capped, notB]
private theorem w_w20 (i : In) : pin i "w20" = flagB (!nextLoad1Spec i) := by
  change BitVec.ofNat 1 (~~~ pin i "w15").toNat = _
  rw [bv1_of_toNat, w_w15, notB]
private theorem w_w21 (i : In) : pin i "w21" = flagB (hintValidSpec i) := by
  change BitVec.ofNat 1 (pin i "want_valid" &&& pin i "w19").toNat = _
  rw [bv1_of_toNat, w_want_valid, w_w19, andB]; rfl
private theorem w_w22 (i : In) : pin i "w22" = flagB (hintCtxSpec i) := by
  change BitVec.ofNat 1 (pin i "w21" &&& pin i "c1_behind_i").toNat = _
  rw [bv1_of_toNat, w_w21, p_c1, andB]; rfl
private theorem w_w23 (i : In) : pin i "w23" = flagB (!nextLoad1Spec i && b1 i.streak_ctx_i) := by
  change BitVec.ofNat 1 (pin i "w20" &&& pin i "streak_ctx_i").toNat = _
  rw [bv1_of_toNat, w_w20, p_sc, andB]
private theorem w_w24 (i : In) : pin i "w24" = flagB (nextStreakCtxSpec i) := by
  change BitVec.ofNat 1 (pin i "w18" ||| pin i "w23").toNat = _
  rw [bv1_of_toNat, w_w18, w_w23, orB, muxB]; rfl

private theorem vr_bool (b : Bool) : ValueRefines (Val.mk 1 b.toNat) (Val.bits 1 (flagB b).toNat) := by
  rw [flagToNat]; cases b <;> exact ⟨rfl, rfl⟩

theorem correct : Refines FrozenContract.spec (FrozenContract.model impl) := by
  have _w := behavioral_witnesses
  have _t1 := hint_independent_of_arb_obs
  have _t2 := streak_cap_enforced
  have _t3 := direction_flip_allowed_at_max
  have _t4 := contradiction_fails_neutral
  have _t5 := disabled_or_clear_neutral
  have _t6 := streak_actions_mutually_exclusive
  have _t7 := streak_max_holds_no_wrap
  have _t8 := uncontested_freezes_streak
  have _t9 := ctx_symmetry
  apply Certificate.refines
  refine {timebase := rfl, relation := fun _ _ => True, init := fun _ => trivial,
          step := fun _ _ _ _ _ => trivial, observe := ?_}
  intro _ t i o _
  let j := FrozenContract.normalizeInput i
  change OutputsRefine (observe j)
    [("hint_valid_o", Val.bits 1 (pin j "w21").toNat),
     ("hint_ctx_o", Val.bits 1 (pin j "w22").toNat),
     ("next_streak_reset_o", Val.bits 1 (pin j "w3").toNat),
     ("next_streak_inc_o", Val.bits 1 (pin j "w17").toNat),
     ("next_streak_load1_o", Val.bits 1 (pin j "w15").toNat),
     ("next_streak_ctx_o", Val.bits 1 (pin j "w24").toNat)]
  rw [w_w21, w_w22, w_w3, w_w17, w_w15, w_w24]
  simp only [observe, OutputsRefine, all₂_cons, all₂_nil, true_and, and_true]
  exact ⟨vr_bool _, vr_bool _, vr_bool _, vr_bool _, vr_bool _, vr_bool _⟩

end CuV4SupplyArbGate
