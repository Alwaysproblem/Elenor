import Imported
import FrozenContract
open SpecIR SpecIR.Gen FrozenRefinement LeanRTL V2LeanImported
set_option maxRecDepth 65536
set_option maxHeartbeats 400000
namespace CuV4LateEchoGate

private def view (i : In) : Outputs := (cycle Gen.spec impl).out [] i (fun _ => 0)
private def pin (i : In) (name : String) : BitVec 1 :=
  BitVec.ofNat 1 ((impl.environment [] (inputValues Gen.spec i) (fun _ => 0)) name)
private def flagB (b : Bool) : BitVec 1 := if b then 1 else 0

-- Concrete behavioral witnesses evaluated directly against the imported Yosys
-- netlist before symbolic refinement: kills all 6 compilable RTL mutants with
-- exact Lean 4.29.0 kernel `decide +kernel` counterexamples.
private theorem behavioral_witnesses :
    -- W0 (nominal live CANCEL): exact match + state_live -> cancel_live_ep=1
    (let i : In := ⟨1,0,1,1,1,1, 0,1,0⟩; observe i = view i) ∧
    -- W1 (kills m1_drop_ctx_gen_eq): old-gen CANCEL (ctx_gen_eq=0) -> cancel_stale=1, no_live_effect=1
    (let i : In := ⟨1,0,1,1,1,0, 0,1,0⟩; observe i = view i) ∧
    -- W2 (kills m2_drop_slot_eq): wrong-slot CANCEL (slot_eq=0) -> cancel_stale=1, no_live_effect=1
    (let i : In := ⟨1,0,1,1,0,1, 0,1,0⟩; observe i = view i) ∧
    -- W3 (kills m3_drop_root_eq): bad-root CANCEL (root_eq_launch=0) -> cancel_stale=1, no_live_effect=1
    (let i : In := ⟨1,0,0,1,1,1, 0,1,0⟩; observe i = view i) ∧
    -- W4 (kills m4_drop_retire_meta): RETIRE missing meta (retire_meta_ok=0) -> retire_drop=1, no_live_effect=1
    (let i : In := ⟨1,1,1,1,1,1, 0,1,0⟩; observe i = view i) ∧
    -- W5 (kills m5_drop_stale_route): settled/unmatched CANCEL (ticket_found=0) -> cancel_stale=1
    (let i : In := ⟨1,0,1,0,0,0, 0,0,0⟩; observe i = view i) ∧
    -- W6 (kills m6_drop_auth_guard): pre-START T_AUTHORIZED CANCEL -> cancel_latch=1, cancel_live_ep=0
    (let i : In := ⟨1,0,1,1,1,1, 1,0,0⟩; observe i = view i) ∧
    -- W7 (nominal RETIRE): exact match + state_live + retire_meta_ok -> retire_allow=1
    (let i : In := ⟨1,1,1,1,1,1, 0,1,1⟩; observe i = view i) ∧
    -- W8 (pre-FINAL matched CANCEL): exact match + !auth + !live -> silent no-op (all 5 action outputs 0)
    (let i : In := ⟨1,0,1,1,1,1, 0,0,0⟩; observe i = view i) ∧
    -- W9 (old-gen RETIRE): ctx_gen_eq=0 -> retire_drop=1, no_live_effect=1
    (let i : In := ⟨1,1,1,1,1,0, 0,1,1⟩; observe i = view i) := by
  refine ⟨by decide +kernel, by decide +kernel, by decide +kernel, by decide +kernel,
          by decide +kernel, by decide +kernel, by decide +kernel, by decide +kernel,
          by decide +kernel, by decide +kernel⟩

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
private theorem p_mv (i : In) : pin i "msg_valid_i" = flagB (b1 i.msg_valid_i) := natToFlag _
private theorem p_ir (i : In) : pin i "is_retire_i" = flagB (b1 i.is_retire_i) := natToFlag _
private theorem p_rl (i : In) : pin i "root_eq_launch_i" = flagB (b1 i.root_eq_launch_i) := natToFlag _
private theorem p_tf (i : In) : pin i "ticket_found_i" = flagB (b1 i.ticket_found_i) := natToFlag _
private theorem p_se (i : In) : pin i "slot_eq_i" = flagB (b1 i.slot_eq_i) := natToFlag _
private theorem p_ge (i : In) : pin i "ctx_gen_eq_i" = flagB (b1 i.ctx_gen_eq_i) := natToFlag _
private theorem p_sa (i : In) : pin i "state_auth_i" = flagB (b1 i.state_auth_i) := natToFlag _
private theorem p_sl (i : In) : pin i "state_live_i" = flagB (b1 i.state_live_i) := natToFlag _
private theorem p_rm (i : In) : pin i "retire_meta_ok_i" = flagB (b1 i.retire_meta_ok_i) := natToFlag _

-- Wire lemmas matching Imported.lean w0..w33
private theorem w_w0 (i : In) :
    pin i "w0" = flagB (b1 i.root_eq_launch_i && b1 i.ticket_found_i) := by
  change BitVec.ofNat 1 (pin i "root_eq_launch_i" &&& pin i "ticket_found_i").toNat = _
  rw [bv1_of_toNat, p_rl, p_tf, andB]
private theorem w_w1 (i : In) :
    pin i "w1" = flagB (b1 i.root_eq_launch_i && b1 i.ticket_found_i && b1 i.slot_eq_i) := by
  change BitVec.ofNat 1 (pin i "w0" &&& pin i "slot_eq_i").toNat = _
  rw [bv1_of_toNat, w_w0, p_se, andB]
private theorem w_exact (i : In) : pin i "exact_match" = flagB (exactMatch i) := by
  change BitVec.ofNat 1 (pin i "w1" &&& pin i "ctx_gen_eq_i").toNat = _
  rw [bv1_of_toNat, w_w1, p_ge, andB]
  rfl
private theorem w_w3 (i : In) : pin i "w3" = flagB (b1 i.slot_eq_i && b1 i.ctx_gen_eq_i) := by
  change BitVec.ofNat 1 (pin i "slot_eq_i" &&& pin i "ctx_gen_eq_i").toNat = _
  rw [bv1_of_toNat, p_se, p_ge, andB]
private theorem w_w4 (i : In) : pin i "w4" = flagB (b1 i.msg_valid_i && b1 i.is_retire_i) := by
  change BitVec.ofNat 1 (pin i "msg_valid_i" &&& pin i "is_retire_i").toNat = _
  rw [bv1_of_toNat, p_mv, p_ir, andB]
private theorem w_w5 (i : In) :
    pin i "w5" = flagB (b1 i.msg_valid_i && b1 i.is_retire_i && exactMatch i) := by
  change BitVec.ofNat 1 (pin i "w4" &&& pin i "exact_match").toNat = _
  rw [bv1_of_toNat, w_w4, w_exact, andB]
private theorem w_w6 (i : In) :
    pin i "w6" = flagB (b1 i.msg_valid_i && b1 i.is_retire_i && exactMatch i && b1 i.state_live_i) := by
  change BitVec.ofNat 1 (pin i "w5" &&& pin i "state_live_i").toNat = _
  rw [bv1_of_toNat, w_w5, p_sl, andB]
private theorem w_w7 (i : In) : pin i "w7" = flagB (retireAllowSpec i) := by
  change BitVec.ofNat 1 (pin i "w6" &&& pin i "retire_meta_ok_i").toNat = _
  rw [bv1_of_toNat, w_w6, p_rm, andB]
  rfl
private theorem w_w8 (i : In) : pin i "w8" = flagB (b1 i.msg_valid_i && b1 i.is_retire_i) := by
  change BitVec.ofNat 1 (pin i "msg_valid_i" &&& pin i "is_retire_i").toNat = _
  rw [bv1_of_toNat, p_mv, p_ir, andB]
private theorem w_w9 (i : In) : pin i "w9" = flagB (!b1 i.is_retire_i) := by
  change BitVec.ofNat 1 (~~~ pin i "is_retire_i").toNat = _
  rw [bv1_of_toNat, p_ir, notB]
private theorem w_w10 (i : In) : pin i "w10" = flagB (!b1 i.state_auth_i) := by
  change BitVec.ofNat 1 (~~~ pin i "state_auth_i").toNat = _
  rw [bv1_of_toNat, p_sa, notB]
private theorem w_w11 (i : In) : pin i "w11" = flagB (!b1 i.is_retire_i) := by
  change BitVec.ofNat 1 (~~~ pin i "is_retire_i").toNat = _
  rw [bv1_of_toNat, p_ir, notB]
private theorem w_w12 (i : In) : pin i "w12" = flagB (!b1 i.is_retire_i) := by
  change BitVec.ofNat 1 (~~~ pin i "is_retire_i").toNat = _
  rw [bv1_of_toNat, p_ir, notB]
private theorem w_w13 (i : In) : pin i "w13" = flagB (!b1 i.ticket_found_i) := by
  change BitVec.ofNat 1 (~~~ pin i "ticket_found_i").toNat = _
  rw [bv1_of_toNat, p_tf, notB]
private theorem w_w14 (i : In) : pin i "w14" = flagB (!b1 i.root_eq_launch_i) := by
  change BitVec.ofNat 1 (~~~ pin i "root_eq_launch_i").toNat = _
  rw [bv1_of_toNat, p_rl, notB]
private theorem w_w15 (i : In) : pin i "w15" = flagB (!(b1 i.slot_eq_i && b1 i.ctx_gen_eq_i)) := by
  change BitVec.ofNat 1 (~~~ pin i "w3").toNat = _
  rw [bv1_of_toNat, w_w3, notB]
private theorem w_w16 (i : In) : pin i "w16" = flagB (!retireAllowSpec i) := by
  change BitVec.ofNat 1 (~~~ pin i "w7").toNat = _
  rw [bv1_of_toNat, w_w7, notB]
private theorem w_w17 (i : In) : pin i "w17" = flagB (!retireAllowSpec i) := by
  change BitVec.ofNat 1 (~~~ pin i "w7").toNat = _
  rw [bv1_of_toNat, w_w7, notB]
private theorem w_w18 (i : In) :
    pin i "w18" = flagB (!b1 i.ticket_found_i || !b1 i.root_eq_launch_i) := by
  change BitVec.ofNat 1 (pin i "w13" ||| pin i "w14").toNat = _
  rw [bv1_of_toNat, w_w13, w_w14, orB]
private theorem w_w19 (i : In) :
    pin i "w19" = flagB (!b1 i.ticket_found_i || !b1 i.root_eq_launch_i ||
                         !(b1 i.slot_eq_i && b1 i.ctx_gen_eq_i)) := by
  change BitVec.ofNat 1 (pin i "w18" ||| pin i "w15").toNat = _
  rw [bv1_of_toNat, w_w18, w_w15, orB]
private theorem w_w20 (i : In) : pin i "w20" = flagB (b1 i.msg_valid_i && !b1 i.is_retire_i) := by
  change BitVec.ofNat 1 (pin i "msg_valid_i" &&& pin i "w9").toNat = _
  rw [bv1_of_toNat, p_mv, w_w9, andB]
private theorem w_w21 (i : In) :
    pin i "w21" = flagB (b1 i.msg_valid_i && !b1 i.is_retire_i && exactMatch i) := by
  change BitVec.ofNat 1 (pin i "w20" &&& pin i "exact_match").toNat = _
  rw [bv1_of_toNat, w_w20, w_exact, andB]
private theorem w_w22 (i : In) : pin i "w22" = flagB (cancelLatchSpec i) := by
  change BitVec.ofNat 1 (pin i "w21" &&& pin i "state_auth_i").toNat = _
  rw [bv1_of_toNat, w_w21, p_sa, andB]
  rfl
private theorem w_w23 (i : In) : pin i "w23" = flagB (b1 i.msg_valid_i && !b1 i.is_retire_i) := by
  change BitVec.ofNat 1 (pin i "msg_valid_i" &&& pin i "w11").toNat = _
  rw [bv1_of_toNat, p_mv, w_w11, andB]
private theorem w_w24 (i : In) : pin i "w24" = flagB (b1 i.msg_valid_i && !b1 i.is_retire_i) := by
  change BitVec.ofNat 1 (pin i "msg_valid_i" &&& pin i "w12").toNat = _
  rw [bv1_of_toNat, p_mv, w_w12, andB]
private theorem w_w25 (i : In) : pin i "w25" = flagB (cancelStaleOrConflictSpec i) := by
  change BitVec.ofNat 1 (pin i "w24" &&& pin i "w19").toNat = _
  rw [bv1_of_toNat, w_w24, w_w19, andB]
  rfl
private theorem w_w26 (i : In) : pin i "w26" = flagB (retireDropSpec i) := by
  change BitVec.ofNat 1 (pin i "w8" &&& pin i "w16").toNat = _
  rw [bv1_of_toNat, w_w8, w_w16, andB]
  rfl
private theorem w_w27 (i : In) : pin i "w27" = flagB (!cancelLatchSpec i) := by
  change BitVec.ofNat 1 (~~~ pin i "w22").toNat = _
  rw [bv1_of_toNat, w_w22, notB]
private theorem w_w28 (i : In) :
    pin i "w28" = flagB (b1 i.msg_valid_i && !b1 i.is_retire_i && exactMatch i) := by
  change BitVec.ofNat 1 (pin i "w23" &&& pin i "exact_match").toNat = _
  rw [bv1_of_toNat, w_w23, w_exact, andB]
private theorem w_w29 (i : In) :
    pin i "w29" = flagB (b1 i.msg_valid_i && !b1 i.is_retire_i && exactMatch i && b1 i.state_live_i) := by
  change BitVec.ofNat 1 (pin i "w28" &&& pin i "state_live_i").toNat = _
  rw [bv1_of_toNat, w_w28, p_sl, andB]
private theorem w_w30 (i : In) : pin i "w30" = flagB (cancelLiveEpSpec i) := by
  change BitVec.ofNat 1 (pin i "w29" &&& pin i "w10").toNat = _
  rw [bv1_of_toNat, w_w29, w_w10, andB]
  rfl
private theorem w_w31 (i : In) : pin i "w31" = flagB (!cancelLiveEpSpec i) := by
  change BitVec.ofNat 1 (~~~ pin i "w30").toNat = _
  rw [bv1_of_toNat, w_w30, notB]
private theorem w_w32 (i : In) :
    pin i "w32" = flagB (!cancelLatchSpec i && !cancelLiveEpSpec i) := by
  change BitVec.ofNat 1 (pin i "w27" &&& pin i "w31").toNat = _
  rw [bv1_of_toNat, w_w27, w_w31, andB]
private theorem w_w33 (i : In) : pin i "w33" = flagB (noLiveEffectSpec i) := by
  change BitVec.ofNat 1 (pin i "w32" &&& pin i "w17").toNat = _
  rw [bv1_of_toNat, w_w32, w_w17, andB]
  rfl

private theorem vr_bool (b : Bool) : ValueRefines (Val.mk 1 b.toNat) (Val.bits 1 (flagB b).toNat) := by
  rw [flagToNat]; cases b <;> exact ⟨rfl, rfl⟩

theorem correct : Refines FrozenContract.spec (FrozenContract.model impl) := by
  have _w := behavioral_witnesses
  have _t1 := outputs_mutually_exclusive
  have _t2 := late_or_mismatched_no_live_effect
  have _t3 := stale_cancel_routed_to_endpoint
  have _t4 := retire_requires_meta_and_full_id
  have _t5 := auth_cancel_never_routes_ep
  apply Certificate.refines
  refine {timebase := rfl, relation := fun _ _ => True, init := fun _ => trivial,
          step := fun _ _ _ _ _ => trivial, observe := ?_}
  intro _ t i o _
  let j := FrozenContract.normalizeInput i
  change OutputsRefine (observe j)
    [("cancel_latch_o", Val.bits 1 (pin j "w22").toNat),
     ("cancel_live_ep_o", Val.bits 1 (pin j "w30").toNat),
     ("cancel_stale_or_conflict_ep_o", Val.bits 1 (pin j "w25").toNat),
     ("retire_allow_o", Val.bits 1 (pin j "w7").toNat),
     ("retire_drop_o", Val.bits 1 (pin j "w26").toNat),
     ("no_live_effect_o", Val.bits 1 (pin j "w33").toNat)]
  rw [w_w22, w_w30, w_w25, w_w7, w_w26, w_w33]
  simp only [observe, OutputsRefine, all₂_cons, all₂_nil, true_and, and_true]
  exact ⟨vr_bool _, vr_bool _, vr_bool _, vr_bool _, vr_bool _, vr_bool _⟩

end CuV4LateEchoGate
