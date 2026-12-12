import SpecIR.Machine
namespace SpecIR.Gen

structure In where
  mfe_busy_i : Nat
  lsu_busy_i : Nat
  vec_busy_i : Nat
  engine_busy_i : Nat
  operand_busy_i : Nat
  ledger_busy_i : Nat
  w6_busy_i : Nat
  endpoint_busy_i : Nat
  backend_busy_i : Nat
  cancel_i : Nat
  stop_i : Nat
  visible_i : Nat
  deriving Repr, Inhabited

def renderIn (i : In) : List (String × Val) :=
  [("mfe_busy_i", Val.mk 1 i.mfe_busy_i),
   ("lsu_busy_i", Val.mk 1 i.lsu_busy_i),
   ("vec_busy_i", Val.mk 1 i.vec_busy_i),
   ("engine_busy_i", Val.mk 1 i.engine_busy_i),
   ("operand_busy_i", Val.mk 1 i.operand_busy_i),
   ("ledger_busy_i", Val.mk 1 i.ledger_busy_i),
   ("w6_busy_i", Val.mk 1 i.w6_busy_i),
   ("endpoint_busy_i", Val.mk 1 i.endpoint_busy_i),
   ("backend_busy_i", Val.mk 1 i.backend_busy_i),
   ("cancel_i", Val.mk 1 i.cancel_i),
   ("stop_i", Val.mk 1 i.stop_i),
   ("visible_i", Val.mk 1 i.visible_i)]

def suite : List (List In) := []

-- Independent projections of the committed owner tables, never a Tile-global idle bit.
-- Reuse is checked on the next generation request, after the old record was cleared.
def observe (i : In) : List (String × Val) :=
  let memory := [i.vec_busy_i, i.mfe_busy_i, i.lsu_busy_i]
  let late := memory.all (· == 0)
  let pending := [i.ledger_busy_i, i.w6_busy_i, i.backend_busy_i, i.operand_busy_i, i.engine_busy_i]
  let closed := late && pending.all (· == 0)
  let retired := i.stop_i = 1 ∧ i.visible_i = 1
  [("late_closed_o", Val.mk 1 (if late then 1 else 0)),
   ("drained_o", Val.mk 1 (if closed then 1 else 0)),
   ("finish_o", Val.mk 1 (if closed ∧ (retired ∨ i.cancel_i = 1) then 1 else 0)),
   ("reuse_o", Val.mk 1 (if closed ∧ i.endpoint_busy_i = 0 then 1 else 0))]

def spec : Design Unit In := {name := "cu_owner_gate", renderIn, machine :=
  {init := (), step := fun _ _ => (), out := fun _ => observe}}
end SpecIR.Gen
