import SpecIR.Machine

/- V4-15 frozen observational specification for `cu_v4_last_use_gate`:
   acyclic, full-arity combinational MATRIX_LAST_USE trigger & monotonic lockout gate.
   Fires `trigger_lock_o` at most once per Task lifetime when all 8 gating conditions
   hold; monotonically holds `lock_next_o` and `block_matrix_phase_o` once triggered
   or already locked. -/
namespace SpecIR.Gen

structure In where
  last_use_enable_i : Nat
  already_locked_i : Nat
  phase_released_i : Nat
  phase_ordinal_match_i : Nat
  wait_mask_complete_i : Nat
  select_pending_i : Nat
  writebacks_closed_i : Nat
  granted_pairs_nz_i : Nat
  deriving Repr, Inhabited

def renderIn (i : In) : List (String × Val) :=
  [("last_use_enable_i", Val.mk 1 i.last_use_enable_i),
   ("already_locked_i", Val.mk 1 i.already_locked_i),
   ("phase_released_i", Val.mk 1 i.phase_released_i),
   ("phase_ordinal_match_i", Val.mk 1 i.phase_ordinal_match_i),
   ("wait_mask_complete_i", Val.mk 1 i.wait_mask_complete_i),
   ("select_pending_i", Val.mk 1 i.select_pending_i),
   ("writebacks_closed_i", Val.mk 1 i.writebacks_closed_i),
   ("granted_pairs_nz_i", Val.mk 1 i.granted_pairs_nz_i)]

def suite : List (List In) := []

def b1 (n : Nat) : Bool := decide (n % 2 = 1)

def triggerSpec (i : In) : Bool :=
  b1 i.last_use_enable_i && !b1 i.already_locked_i &&
  b1 i.phase_released_i && b1 i.phase_ordinal_match_i &&
  b1 i.wait_mask_complete_i && !b1 i.select_pending_i &&
  b1 i.writebacks_closed_i && b1 i.granted_pairs_nz_i

def lockNextSpec (i : In) : Bool :=
  b1 i.already_locked_i || triggerSpec i

def blockMatrixSpec (i : In) : Bool :=
  b1 i.already_locked_i || triggerSpec i

def observe (i : In) : List (String × Val) :=
  [("trigger_lock_o", Val.mk 1 (triggerSpec i).toNat),
   ("lock_next_o", Val.mk 1 (lockNextSpec i).toNat),
   ("block_matrix_phase_o", Val.mk 1 (blockMatrixSpec i).toNat)]

def spec : Design Unit In :=
  {name := "cu_v4_last_use_gate", renderIn,
   machine := {init := (), step := fun _ _ => (), out := fun _ => observe}}

theorem trigger_requires_all_guards (i : In) (h : triggerSpec i = true) :
    b1 i.last_use_enable_i = true ∧ b1 i.already_locked_i = false ∧
    b1 i.phase_released_i = true ∧ b1 i.phase_ordinal_match_i = true ∧
    b1 i.wait_mask_complete_i = true ∧ b1 i.select_pending_i = false ∧
    b1 i.writebacks_closed_i = true ∧ b1 i.granted_pairs_nz_i = true := by
  unfold triggerSpec at h
  simp_all

theorem lock_monotonic (i : In) (h : b1 i.already_locked_i = true) :
    triggerSpec i = false ∧ lockNextSpec i = true ∧ blockMatrixSpec i = true := by
  simp [triggerSpec, lockNextSpec, blockMatrixSpec, h]

theorem trigger_blocks_same_cycle (i : In) (h : triggerSpec i = true) :
    lockNextSpec i = true ∧ blockMatrixSpec i = true := by
  simp [lockNextSpec, blockMatrixSpec, h]

end SpecIR.Gen
