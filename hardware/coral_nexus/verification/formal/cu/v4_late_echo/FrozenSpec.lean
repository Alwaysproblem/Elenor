import SpecIR.Machine

/- V4-16 frozen observational specification for `cu_v4_late_echo_gate`:
   acyclic, full-arity combinational inbound CANCEL_TASK / RETIRE late-echo and
   generation-barrier classifier leaf wired directly into `tile_ctrl_endpoint.sv`.
   Guarantees:
     1. Mutual exclusion across all 5 action/drop outputs over all 2^9 input combinations.
     2. Unmatched/settled tickets (`ticket_found_i = 0`), bad-root (`root_eq_launch_i = 0`),
        or mismatched slot/generation (`slot_eq_i = 0 ∨ ctx_gen_eq_i = 0`) NEVER mutate live
        ticket state (`no_live_effect_o = 1`) and always route `CANCEL_TASK` to `reset_endpoint`
        (`cancel_stale_or_conflict_ep_o = 1`) or drop `RETIRE` (`retire_drop_o = 1`).
     3. `RETIRE` requires full identity match AND `retire_meta_ok_i = 1` (tile, arena, RETIRE_READY).
     4. Pre-START `T_AUTHORIZED` `CANCEL_TASK` latches locally (`cancel_latch_o = 1`) and never
        routes to `reset_endpoint`. -/
namespace SpecIR.Gen

structure In where
  msg_valid_i : Nat
  is_retire_i : Nat
  root_eq_launch_i : Nat
  ticket_found_i : Nat
  slot_eq_i : Nat
  ctx_gen_eq_i : Nat
  state_auth_i : Nat
  state_live_i : Nat
  retire_meta_ok_i : Nat
  deriving Repr, Inhabited

def renderIn (i : In) : List (String × Val) :=
  [("msg_valid_i", Val.mk 1 i.msg_valid_i),
   ("is_retire_i", Val.mk 1 i.is_retire_i),
   ("root_eq_launch_i", Val.mk 1 i.root_eq_launch_i),
   ("ticket_found_i", Val.mk 1 i.ticket_found_i),
   ("slot_eq_i", Val.mk 1 i.slot_eq_i),
   ("ctx_gen_eq_i", Val.mk 1 i.ctx_gen_eq_i),
   ("state_auth_i", Val.mk 1 i.state_auth_i),
   ("state_live_i", Val.mk 1 i.state_live_i),
   ("retire_meta_ok_i", Val.mk 1 i.retire_meta_ok_i)]

def suite : List (List In) := []

def b1 (n : Nat) : Bool := decide (n % 2 = 1)

def exactMatch (i : In) : Bool :=
  b1 i.root_eq_launch_i && b1 i.ticket_found_i && b1 i.slot_eq_i && b1 i.ctx_gen_eq_i

def cancelLatchSpec (i : In) : Bool :=
  b1 i.msg_valid_i && !b1 i.is_retire_i && exactMatch i && b1 i.state_auth_i

def cancelLiveEpSpec (i : In) : Bool :=
  b1 i.msg_valid_i && !b1 i.is_retire_i && exactMatch i && b1 i.state_live_i && !b1 i.state_auth_i

def cancelStaleOrConflictSpec (i : In) : Bool :=
  b1 i.msg_valid_i && !b1 i.is_retire_i &&
  (!b1 i.ticket_found_i || !b1 i.root_eq_launch_i || !(b1 i.slot_eq_i && b1 i.ctx_gen_eq_i))

def retireAllowSpec (i : In) : Bool :=
  b1 i.msg_valid_i && b1 i.is_retire_i && exactMatch i && b1 i.state_live_i && b1 i.retire_meta_ok_i

def retireDropSpec (i : In) : Bool :=
  b1 i.msg_valid_i && b1 i.is_retire_i && !retireAllowSpec i

def noLiveEffectSpec (i : In) : Bool :=
  !cancelLatchSpec i && !cancelLiveEpSpec i && !retireAllowSpec i

def observe (i : In) : List (String × Val) :=
  [("cancel_latch_o", Val.mk 1 (cancelLatchSpec i).toNat),
   ("cancel_live_ep_o", Val.mk 1 (cancelLiveEpSpec i).toNat),
   ("cancel_stale_or_conflict_ep_o", Val.mk 1 (cancelStaleOrConflictSpec i).toNat),
   ("retire_allow_o", Val.mk 1 (retireAllowSpec i).toNat),
   ("retire_drop_o", Val.mk 1 (retireDropSpec i).toNat),
   ("no_live_effect_o", Val.mk 1 (noLiveEffectSpec i).toNat)]

def spec : Design Unit In :=
  {name := "cu_v4_late_echo_gate", renderIn,
   machine := {init := (), step := fun _ _ => (), out := fun _ => observe}}

theorem outputs_mutually_exclusive (i : In) :
    (cancelLatchSpec i).toNat + (cancelLiveEpSpec i).toNat +
    (cancelStaleOrConflictSpec i).toNat + (retireAllowSpec i).toNat +
    (retireDropSpec i).toNat ≤ 1 := by
  simp only [cancelLatchSpec, cancelLiveEpSpec, cancelStaleOrConflictSpec,
             retireDropSpec, retireAllowSpec, exactMatch]
  cases b1 i.msg_valid_i <;> cases b1 i.is_retire_i <;>
  cases b1 i.root_eq_launch_i <;> cases b1 i.ticket_found_i <;>
  cases b1 i.slot_eq_i <;> cases b1 i.ctx_gen_eq_i <;>
  cases b1 i.state_auth_i <;> cases b1 i.state_live_i <;>
  cases b1 i.retire_meta_ok_i <;> decide

theorem late_or_mismatched_no_live_effect (i : In)
    (h : b1 i.ticket_found_i = false ∨ b1 i.root_eq_launch_i = false ∨
         b1 i.slot_eq_i = false ∨ b1 i.ctx_gen_eq_i = false) :
    cancelLatchSpec i = false ∧ cancelLiveEpSpec i = false ∧
    retireAllowSpec i = false ∧ noLiveEffectSpec i = true := by
  rcases h with h | h | h | h <;>
    simp [cancelLatchSpec, cancelLiveEpSpec, retireAllowSpec, noLiveEffectSpec, exactMatch, h]

theorem stale_cancel_routed_to_endpoint (i : In)
    (hv : b1 i.msg_valid_i = true) (hc : b1 i.is_retire_i = false)
    (h : b1 i.ticket_found_i = false ∨ b1 i.root_eq_launch_i = false ∨
         b1 i.slot_eq_i = false ∨ b1 i.ctx_gen_eq_i = false) :
    cancelStaleOrConflictSpec i = true ∧ noLiveEffectSpec i = true := by
  rcases h with h | h | h | h <;>
    simp [cancelStaleOrConflictSpec, noLiveEffectSpec, cancelLatchSpec, cancelLiveEpSpec,
          retireAllowSpec, exactMatch, hv, hc, h]

theorem retire_requires_meta_and_full_id (i : In)
    (hv : b1 i.msg_valid_i = true) (hr : b1 i.is_retire_i = true)
    (hm : b1 i.retire_meta_ok_i = false) :
    retireAllowSpec i = false ∧ retireDropSpec i = true ∧ noLiveEffectSpec i = true := by
  simp [retireAllowSpec, retireDropSpec, noLiveEffectSpec, cancelLatchSpec, cancelLiveEpSpec,
        hv, hr, hm]

theorem auth_cancel_never_routes_ep (i : In)
    (hv : b1 i.msg_valid_i = true) (hc : b1 i.is_retire_i = false)
    (he : exactMatch i = true) (ha : b1 i.state_auth_i = true) :
    cancelLatchSpec i = true ∧ cancelLiveEpSpec i = false ∧
    cancelStaleOrConflictSpec i = false := by
  unfold exactMatch at he
  have ⟨⟨⟨h1, h2⟩, h3⟩, h4⟩ :
      ((b1 i.root_eq_launch_i = true ∧ b1 i.ticket_found_i = true) ∧ b1 i.slot_eq_i = true) ∧
      b1 i.ctx_gen_eq_i = true := by
    simpa [Bool.and_eq_true] using he
  simp [cancelLatchSpec, cancelLiveEpSpec, cancelStaleOrConflictSpec, exactMatch,
        hv, hc, h1, h2, h3, h4, ha]

end SpecIR.Gen
