import Imported
import FrozenContract
open SpecIR SpecIR.Gen FrozenRefinement V2LeanImported
set_option maxRecDepth 65536
set_option maxHeartbeats 64000000
namespace CuOwner

private def view (i : In) : Outputs := (cycle Gen.spec impl).out [] i (fun _ => 0)

-- Factor the environment lookups once, not once per row. `rfl` checks
-- every connection and port conversion against the *imported* netlist.
private def high (x : Nat) : BitVec 1 :=
  ~~~ (if BitVec.ofNat 1 x = BitVec.ofNat 1 0 then (1 : BitVec 1) else 0)
private def idle (x : Nat) := (~~~ (high (x % 2))).toNat
private def both (x y : Nat) := (high x &&& high y).toNat
private def output (x : Nat) := Val.bits 1 (BitVec.ofNat 1 x).toNat

private def reduced (i : In) : Outputs :=
  let late := both (both (idle i.mfe_busy_i) (idle i.lsu_busy_i)) (idle i.vec_busy_i)
  let engines := both (both late (idle i.engine_busy_i)) (idle i.operand_busy_i)
  let retired := both (i.stop_i % 2) (i.visible_i % 2)
  let done := (high (i.cancel_i % 2) ||| high retired).toNat
  let ready := both (both engines (idle i.ledger_busy_i)) (idle i.w6_busy_i)
  let drained := both ready (idle i.backend_busy_i)
  [("late_closed_o", output late), ("drained_o", output drained),
   ("finish_o", output (both drained done)), ("reuse_o", output (both drained (idle i.endpoint_busy_i)))]

-- Check the retained endpoint witness before reducing arbitrary inputs:
-- a gate that forgets this input fails with a concrete counterexample.
private theorem projection :
    (let i : In := ⟨0,0,0,0,0,0,0,1,0,0,1,1⟩; observe i = view i) ∧
    ∀ i : In, view i = reduced i := by
  constructor
  decide +kernel
  intro i
  rfl

private theorem rows : ∀ a b c d e f g h j k m n : Fin 2,
    let i : In := ⟨a.val, b.val, c.val, d.val, e.val, f.val, g.val, h.val, j.val, k.val, m.val, n.val⟩
    observe i = reduced i := by decide +kernel

private def bit (n : Nat) : Fin 2 := ⟨n % 2, Nat.mod_lt _ (by decide)⟩

theorem correct : Refines FrozenContract.spec (FrozenContract.model impl) := by
  apply Certificate.refines
  refine {timebase := rfl, relation := fun _ _ => True, init := fun _ => trivial,
          step := fun _ _ _ _ _ => trivial, observe := ?_}
  intro _ t i o _
  have actual : (FrozenContract.model impl).out t i o = view (FrozenContract.normalizeInput i) := by rfl
  rw [actual, projection.2]
  change OutputsRefine (observe (FrozenContract.normalizeInput i)) _
  have h := rows (bit i.mfe_busy_i) (bit i.lsu_busy_i) (bit i.vec_busy_i) (bit i.engine_busy_i)
    (bit i.operand_busy_i) (bit i.ledger_busy_i) (bit i.w6_busy_i) (bit i.endpoint_busy_i)
    (bit i.backend_busy_i) (bit i.cancel_i) (bit i.stop_i) (bit i.visible_i)
  change observe (FrozenContract.normalizeInput i) = reduced (FrozenContract.normalizeInput i) at h
  rw [← h]
  simp [OutputsRefine, observe, ValueRefines, Val.mk]
end CuOwner
