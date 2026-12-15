import Imported
import FrozenContract
open SpecIR SpecIR.Gen FrozenRefinement V2LeanImported
set_option maxRecDepth 65536
set_option maxHeartbeats 48000000
namespace CuBridgeAck

private def view (i : In) : Outputs := (cycle Gen.spec impl).out [] i (fun _ => 0)

private theorem rows : ∀ a b c d e f g h : Fin 2,
    let i : In := ⟨a.val, b.val, c.val, d.val, e.val, f.val, g.val, h.val⟩
    observe i = view i := by decide +kernel

theorem correct : Refines FrozenContract.spec (FrozenContract.model impl) := by
  apply Certificate.refines
  refine {timebase := rfl, relation := fun _ _ => True, init := fun _ => trivial,
          step := fun _ _ _ _ _ => trivial, observe := ?_}
  intro _ t i o _
  have actual : (FrozenContract.model impl).out t i o = view (FrozenContract.normalizeInput i) := by rfl
  rw [actual]
  change OutputsRefine (observe (FrozenContract.normalizeInput i)) _
  have eq := rows
    ⟨i.responding % 2, Nat.mod_lt _ (by decide)⟩
    ⟨i.valid % 2, Nat.mod_lt _ (by decide)⟩
    ⟨i.same_slot % 2, Nat.mod_lt _ (by decide)⟩
    ⟨i.same_generation % 2, Nat.mod_lt _ (by decide)⟩
    ⟨i.same_sequence % 2, Nat.mod_lt _ (by decide)⟩
    ⟨i.same_subop % 2, Nat.mod_lt _ (by decide)⟩
    ⟨i.same_address % 2, Nat.mod_lt _ (by decide)⟩
    ⟨i.same_direction % 2, Nat.mod_lt _ (by decide)⟩
  change observe (FrozenContract.normalizeInput i) = view (FrozenContract.normalizeInput i) at eq
  rw [← eq]
  simp [OutputsRefine, observe, ValueRefines, Val.mk]
end CuBridgeAck
