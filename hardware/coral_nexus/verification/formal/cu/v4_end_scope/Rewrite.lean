import Imported
import FrozenContract
open SpecIR SpecIR.Gen FrozenRefinement LeanRTL V2LeanImported
set_option maxRecDepth 65536
set_option maxHeartbeats 400000
namespace CuV4EndGate

private def view (i : In) : Outputs := (cycle Gen.spec impl).out [] i (fun _ => 0)
private def pin (i : In) (name : String) : BitVec 1 :=
  BitVec.ofNat 1 ((impl.environment [] (inputValues Gen.spec i) (fun _ => 0)) name)
private def flagB (b : Bool) : BitVec 1 := if b then 1 else 0

-- Concrete behavioral witnesses evaluated directly against the imported Yosys
-- netlist before symbolic refinement: kills all 6 compilable RTL mutants
-- with exact Lean kernel `decide +kernel` counterexamples (never timeout, never digest-only).
private theorem behavioral_witnesses :
    -- W1 (kills m1_drop_store_fence): store_fence_closed=0 -> end_ready=0 even with all other end inputs valid
    (let i : In := ⟨1,1,0,1, 1,1,0, 0,0, 0,0,0, 1,0,1,0, 0,0,0,0, 1,1,1,0,1⟩; observe i = view i) ∧
    -- W2 (kills m2_drop_mfe_conflict): mfe_conflict=1 -> end_ready=0
    (let i : In := ⟨1,1,0,1, 1,1,1, 1,0, 0,0,0, 1,0,1,0, 0,0,0,0, 1,1,1,0,1⟩; observe i = view i) ∧
    -- W3 (kills m3_drop_chain_engine): chain_engine_closed=0 -> end_ready=0
    (let i : In := ⟨1,1,0,1, 0,1,1, 0,0, 0,0,0, 1,0,1,0, 0,0,0,0, 1,1,1,0,1⟩; observe i = view i) ∧
    -- W4 (kills m4_block_on_disjoint_mfe): disjoint prefetch in flight (mfe_disjoint=1, any_ctx_mfe=1) -> end_ready=1, abort_ready=0
    (let i : In := ⟨1,1,0,1, 1,1,1, 0,0, 1,0,0, 1,0,1,0, 1,1,1,1, 1,1,1,1,1⟩; observe i = view i) ∧
    -- W5 (kills m5_block_on_peer_mfe): peer Context MFE in flight (peer_mfe=1) -> end_ready=1
    (let i : In := ⟨1,1,0,1, 1,1,1, 0,0, 0,1,0, 1,0,1,0, 1,1,1,1, 1,1,1,0,1⟩; observe i = view i) ∧
    -- W6 (kills m6_narrow_abort_ready): cancel with any_ctx_mfe_inflight=1 -> abort_ready=0, phase_settle_ok=0
    (let i : In := ⟨1,1,0,1, 1,1,1, 0,0, 1,0,0, 1,1,1,0, 1,1,1,1, 1,1,1,1,1⟩; observe i = view i) ∧
    -- W7 (sibling MAC busy + disjoint + peer MFE all 1, global_engine_closed=0) -> end_ready=1, phase_settle_ok=0, abort_ready=0
    (let i : In := ⟨1,1,0,1, 1,1,1, 0,0, 1,1,1, 1,0,1,0, 1,1,1,1, 1,0,0,1,1⟩; observe i = view i) ∧
    -- W8 (dep_mfe_inflight=1, chain_operand_closed=0, placement_ok=0, live=0) -> end_ready=0
    (let i : In := ⟨1,1,0,1, 1,1,1, 0,1, 0,0,0, 1,0,1,0, 0,0,0,0, 1,1,1,0,1⟩; observe i = view i) ∧
    (let i : In := ⟨1,1,0,1, 1,0,1, 0,0, 0,0,0, 1,0,1,0, 0,0,0,0, 1,1,1,0,1⟩; observe i = view i) ∧
    -- W9 (cancel deadlock-free): cancelling=1, phase_durable=1, abort_ready=1 -> phase_settle_ok=1, bank_reopen_ok=0
    (let i : In := ⟨1,1,0,1, 1,1,1, 0,0, 0,0,0, 1,1,1,0, 1,1,1,1, 1,1,1,0,1⟩; observe i = view i) ∧
    -- W10 (bank reopen requires closing & published & waited & !already_open & slot_open_or_sibling_running)
    (let i : In := ⟨1,1,0,1, 1,1,1, 0,0, 0,0,0, 1,0,1,0, 1,1,1,0, 1,1,1,0,1⟩; observe i = view i) ∧
    (let i : In := ⟨1,1,0,1, 1,1,1, 0,0, 0,0,0, 1,0,0,0, 1,1,1,1, 1,1,1,0,1⟩; observe i = view i) := by
  refine ⟨by decide +kernel, by decide +kernel, by decide +kernel, by decide +kernel,
          by decide +kernel, by decide +kernel, by decide +kernel, by decide +kernel,
          by decide +kernel, by decide +kernel, by decide +kernel, by decide +kernel⟩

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
private theorem p_live (i : In) : pin i "live_i" = flagB (b1 i.live_i) := natToFlag _
private theorem p_vend (i : In) : pin i "valid_end_i" = flagB (b1 i.valid_end_i) := natToFlag _
private theorem p_lbus (i : In) : pin i "local_busy_i" = flagB (b1 i.local_busy_i) := natToFlag _
private theorem p_plok (i : In) : pin i "placement_ok_i" = flagB (b1 i.placement_ok_i) := natToFlag _
private theorem p_ceng (i : In) : pin i "chain_engine_closed_i" = flagB (b1 i.chain_engine_closed_i) := natToFlag _
private theorem p_cop (i : In) : pin i "chain_operand_closed_i" = flagB (b1 i.chain_operand_closed_i) := natToFlag _
private theorem p_sf (i : In) : pin i "store_fence_closed_i" = flagB (b1 i.store_fence_closed_i) := natToFlag _
private theorem p_mcon (i : In) : pin i "mfe_conflict_i" = flagB (b1 i.mfe_conflict_i) := natToFlag _
private theorem p_dep (i : In) : pin i "dep_mfe_inflight_i" = flagB (b1 i.dep_mfe_inflight_i) := natToFlag _
private theorem p_ll (i : In) : pin i "live_lease_i" = flagB (b1 i.live_lease_i) := natToFlag _
private theorem p_cxl (i : In) : pin i "cancelling_i" = flagB (b1 i.cancelling_i) := natToFlag _
private theorem p_slot (i : In) : pin i "slot_open_or_sibling_running_i" = flagB (b1 i.slot_open_or_sibling_running_i) := natToFlag _
private theorem p_aopen (i : In) : pin i "already_open_i" = flagB (b1 i.already_open_i) := natToFlag _
private theorem p_bstart (i : In) : pin i "bank_started_i" = flagB (b1 i.bank_started_i) := natToFlag _
private theorem p_bclose (i : In) : pin i "bank_closing_i" = flagB (b1 i.bank_closing_i) := natToFlag _
private theorem p_bpub (i : In) : pin i "bank_published_i" = flagB (b1 i.bank_published_i) := natToFlag _
private theorem p_bwait (i : In) : pin i "bank_waited_i" = flagB (b1 i.bank_waited_i) := natToFlag _
private theorem p_pdur (i : In) : pin i "phase_durable_i" = flagB (b1 i.phase_durable_i) := natToFlag _
private theorem p_geng (i : In) : pin i "global_engine_closed_i" = flagB (b1 i.global_engine_closed_i) := natToFlag _
private theorem p_gdr (i : In) : pin i "global_backend_drained_i" = flagB (b1 i.global_backend_drained_i) := natToFlag _
private theorem p_amfe (i : In) : pin i "any_ctx_mfe_inflight_i" = flagB (b1 i.any_ctx_mfe_inflight_i) := natToFlag _
private theorem p_gop (i : In) : pin i "global_operands_closed_i" = flagB (b1 i.global_operands_closed_i) := natToFlag _

-- Wire lemmas matching Imported.lean w0..w29
private theorem w_w0 (i : In) : pin i "w0" = flagB (b1 i.live_i && b1 i.valid_end_i) := by
  change BitVec.ofNat 1 (pin i "live_i" &&& pin i "valid_end_i").toNat = _
  rw [bv1_of_toNat, p_live, p_vend, andB]
private theorem w_w1 (i : In) : pin i "w1" = flagB (b1 i.chain_engine_closed_i && b1 i.chain_operand_closed_i) := by
  change BitVec.ofNat 1 (pin i "chain_engine_closed_i" &&& pin i "chain_operand_closed_i").toNat = _
  rw [bv1_of_toNat, p_ceng, p_cop, andB]
private theorem w_w2 (i : In) :
    pin i "w2" = flagB (b1 i.chain_engine_closed_i && b1 i.chain_operand_closed_i && b1 i.store_fence_closed_i) := by
  change BitVec.ofNat 1 (pin i "w1" &&& pin i "store_fence_closed_i").toNat = _
  rw [bv1_of_toNat, w_w1, p_sf, andB]
private theorem w_w3 (i : In) : pin i "w3" = flagB (b1 i.bank_closing_i && b1 i.bank_published_i) := by
  change BitVec.ofNat 1 (pin i "bank_closing_i" &&& pin i "bank_published_i").toNat = _
  rw [bv1_of_toNat, p_bclose, p_bpub, andB]
private theorem w_bank_reusable (i : In) :
    pin i "bank_reusable" = flagB (b1 i.bank_closing_i && b1 i.bank_published_i && b1 i.bank_waited_i) := by
  change BitVec.ofNat 1 (pin i "w3" &&& pin i "bank_waited_i").toNat = _
  rw [bv1_of_toNat, w_w3, p_bwait, andB]
private theorem w_w5 (i : In) :
    pin i "w5" = flagB (b1 i.global_engine_closed_i && b1 i.global_backend_drained_i) := by
  change BitVec.ofNat 1 (pin i "global_engine_closed_i" &&& pin i "global_backend_drained_i").toNat = _
  rw [bv1_of_toNat, p_geng, p_gdr, andB]
private theorem w_w6 (i : In) :
    pin i "w6" = flagB (b1 i.phase_durable_i && b1 i.global_engine_closed_i) := by
  change BitVec.ofNat 1 (pin i "phase_durable_i" &&& pin i "global_engine_closed_i").toNat = _
  rw [bv1_of_toNat, p_pdur, p_geng, andB]
private theorem w_w7 (i : In) :
    pin i "w7" = flagB (b1 i.phase_durable_i && b1 i.global_engine_closed_i && b1 i.global_operands_closed_i) := by
  change BitVec.ofNat 1 (pin i "w6" &&& pin i "global_operands_closed_i").toNat = _
  rw [bv1_of_toNat, w_w6, p_gop, andB]
private theorem w_w8 (i : In) : pin i "w8" = flagB (!b1 i.local_busy_i) := by
  change BitVec.ofNat 1 (~~~ pin i "local_busy_i").toNat = _
  rw [bv1_of_toNat, p_lbus, notB]
private theorem w_w9 (i : In) : pin i "w9" = flagB (!b1 i.mfe_conflict_i) := by
  change BitVec.ofNat 1 (~~~ pin i "mfe_conflict_i").toNat = _
  rw [bv1_of_toNat, p_mcon, notB]
private theorem w_w10 (i : In) : pin i "w10" = flagB (!b1 i.dep_mfe_inflight_i) := by
  change BitVec.ofNat 1 (~~~ pin i "dep_mfe_inflight_i").toNat = _
  rw [bv1_of_toNat, p_dep, notB]
private theorem w_w11 (i : In) : pin i "w11" = flagB (!b1 i.cancelling_i) := by
  change BitVec.ofNat 1 (~~~ pin i "cancelling_i").toNat = _
  rw [bv1_of_toNat, p_cxl, notB]
private theorem w_w12 (i : In) : pin i "w12" = flagB (!b1 i.already_open_i) := by
  change BitVec.ofNat 1 (~~~ pin i "already_open_i").toNat = _
  rw [bv1_of_toNat, p_aopen, notB]
private theorem w_w13 (i : In) : pin i "w13" = flagB (!b1 i.bank_started_i) := by
  change BitVec.ofNat 1 (~~~ pin i "bank_started_i").toNat = _
  rw [bv1_of_toNat, p_bstart, notB]
private theorem w_w14 (i : In) : pin i "w14" = flagB (!b1 i.any_ctx_mfe_inflight_i) := by
  change BitVec.ofNat 1 (~~~ pin i "any_ctx_mfe_inflight_i").toNat = _
  rw [bv1_of_toNat, p_amfe, notB]
private theorem w_w15 (i : In) : pin i "w15" = flagB (!b1 i.cancelling_i) := by
  change BitVec.ofNat 1 (~~~ pin i "cancelling_i").toNat = _
  rw [bv1_of_toNat, p_cxl, notB]
private theorem w_w16 (i : In) :
    pin i "w16" = flagB (!b1 i.bank_started_i || (b1 i.bank_closing_i && b1 i.bank_published_i && b1 i.bank_waited_i)) := by
  change BitVec.ofNat 1 (pin i "w13" ||| pin i "bank_reusable").toNat = _
  rw [bv1_of_toNat, w_w13, w_bank_reusable, orB]
private theorem w_w17 (i : In) :
    pin i "w17" = flagB (b1 i.live_i && b1 i.valid_end_i && !b1 i.local_busy_i) := by
  change BitVec.ofNat 1 (pin i "w0" &&& pin i "w8").toNat = _
  rw [bv1_of_toNat, w_w0, w_w8, andB]
private theorem w_end_base_ok (i : In) :
    pin i "end_base_ok" = flagB (b1 i.live_i && b1 i.valid_end_i && !b1 i.local_busy_i && b1 i.placement_ok_i) := by
  change BitVec.ofNat 1 (pin i "w17" &&& pin i "placement_ok_i").toNat = _
  rw [bv1_of_toNat, w_w17, p_plok, andB]
private theorem w_w19 (i : In) :
    pin i "w19" = flagB (b1 i.chain_engine_closed_i && b1 i.chain_operand_closed_i &&
                         b1 i.store_fence_closed_i && !b1 i.mfe_conflict_i) := by
  change BitVec.ofNat 1 (pin i "w2" &&& pin i "w9").toNat = _
  rw [bv1_of_toNat, w_w2, w_w9, andB]
private theorem w_w20 (i : In) : pin i "w20" = flagB (b1 i.live_lease_i && !b1 i.cancelling_i) := by
  change BitVec.ofNat 1 (pin i "live_lease_i" &&& pin i "w11").toNat = _
  rw [bv1_of_toNat, p_ll, w_w11, andB]
private theorem w_w21 (i : In) :
    pin i "w21" = flagB (b1 i.live_lease_i && !b1 i.cancelling_i && b1 i.slot_open_or_sibling_running_i) := by
  change BitVec.ofNat 1 (pin i "w20" &&& pin i "slot_open_or_sibling_running_i").toNat = _
  rw [bv1_of_toNat, w_w20, p_slot, andB]
private theorem w_w22 (i : In) :
    pin i "w22" = flagB (b1 i.live_lease_i && !b1 i.cancelling_i &&
                         b1 i.slot_open_or_sibling_running_i && !b1 i.already_open_i) := by
  change BitVec.ofNat 1 (pin i "w21" &&& pin i "w12").toNat = _
  rw [bv1_of_toNat, w_w21, w_w12, andB]
private theorem w_w23 (i : In) : pin i "w23" = flagB (bankReopenSpec i) := by
  change BitVec.ofNat 1 (pin i "w22" &&& pin i "w16").toNat = _
  rw [bv1_of_toNat, w_w22, w_w16, andB]; rfl
private theorem w_w24 (i : In) :
    pin i "w24" = flagB (b1 i.global_engine_closed_i && b1 i.global_backend_drained_i && !b1 i.any_ctx_mfe_inflight_i) := by
  change BitVec.ofNat 1 (pin i "w5" &&& pin i "w14").toNat = _
  rw [bv1_of_toNat, w_w5, w_w14, andB]
private theorem w_w25 (i : In) : pin i "w25" = flagB (abortReadySpec i) := by
  change BitVec.ofNat 1 (pin i "w24" &&& pin i "global_operands_closed_i").toNat = _
  rw [bv1_of_toNat, w_w24, p_gop, andB]; rfl
private theorem w_w26 (i : In) : pin i "w26" = flagB (!b1 i.cancelling_i || abortReadySpec i) := by
  change BitVec.ofNat 1 (pin i "w15" ||| pin i "w25").toNat = _
  rw [bv1_of_toNat, w_w15, w_w25, orB]
private theorem w_end_dep_ok (i : In) :
    pin i "end_dep_ok" = flagB (b1 i.chain_engine_closed_i && b1 i.chain_operand_closed_i &&
                                b1 i.store_fence_closed_i && !b1 i.mfe_conflict_i && !b1 i.dep_mfe_inflight_i) := by
  change BitVec.ofNat 1 (pin i "w19" &&& pin i "w10").toNat = _
  rw [bv1_of_toNat, w_w19, w_w10, andB]
private theorem w_w28 (i : In) : pin i "w28" = flagB (endReadySpec i) := by
  change BitVec.ofNat 1 (pin i "end_base_ok" &&& pin i "end_dep_ok").toNat = _
  rw [bv1_of_toNat, w_end_base_ok, w_end_dep_ok, andB]
  unfold endReadySpec
  simp only [Bool.and_assoc]
private theorem w_w29 (i : In) : pin i "w29" = flagB (phaseSettleSpec i) := by
  change BitVec.ofNat 1 (pin i "w7" &&& pin i "w26").toNat = _
  rw [bv1_of_toNat, w_w7, w_w26, andB]; rfl

private theorem vr_bool (b : Bool) : ValueRefines (Val.mk 1 b.toNat) (Val.bits 1 (flagB b).toNat) := by
  rw [flagToNat]; cases b <;> exact ⟨rfl, rfl⟩

theorem correct : Refines FrozenContract.spec (FrozenContract.model impl) := by
  have _w := behavioral_witnesses
  have _t1 := end_independent_of_unrelated_work
  have _t2 := end_requires_all_obligations
  have _t3 := cancel_phase_settle_deadlock_free
  have _t4 := abort_never_narrowed_on_mfe
  apply Certificate.refines
  refine {timebase := rfl, relation := fun _ _ => True, init := fun _ => trivial,
          step := fun _ _ _ _ _ => trivial, observe := ?_}
  intro _ t i o _
  let j := FrozenContract.normalizeInput i
  change OutputsRefine (observe j)
    [("end_ready_o", Val.bits 1 (pin j "w28").toNat),
     ("bank_reopen_ok_o", Val.bits 1 (pin j "w23").toNat),
     ("phase_settle_ok_o", Val.bits 1 (pin j "w29").toNat),
     ("abort_ready_o", Val.bits 1 (pin j "w25").toNat)]
  rw [w_w28, w_w23, w_w29, w_w25]
  simp only [observe, OutputsRefine, all₂_cons, all₂_nil, true_and, and_true]
  exact ⟨vr_bool _, vr_bool _, vr_bool _, vr_bool _⟩

end CuV4EndGate
