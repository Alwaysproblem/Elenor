import Imported
import FrozenContract
open SpecIR SpecIR.Gen FrozenRefinement V2LeanImported
set_option maxRecDepth 65536
set_option maxHeartbeats 16000000
namespace CuPhase

private def view (i : In) : Outputs := (cycle Gen.spec impl).out [] i (fun _ => 0)

-- Every four-instance availability pattern and every legal demand (1 or 2).
private theorem rows : ∀ free : Fin 16, ∀ two : Fin 2,
    let i : In := ⟨free.val,two.val⟩
    observe i = view i := by decide +kernel

theorem correct : Refines FrozenContract.spec (FrozenContract.model impl) := by
  apply Certificate.refines
  refine {timebase := rfl, relation := fun _ _ => True, init := fun _ => trivial,
          step := fun _ _ _ _ _ => trivial, observe := ?_}
  intro _ t i o _
  have actual : (FrozenContract.model impl).out t i o = view (FrozenContract.normalizeInput i) := by rfl
  rw [actual]
  change OutputsRefine (observe (FrozenContract.normalizeInput i)) _
  have h := rows ⟨i.free_i % 16, Nat.mod_lt _ (by decide)⟩ ⟨i.two_i % 2, Nat.mod_lt _ (by decide)⟩
  change observe (FrozenContract.normalizeInput i) = view (FrozenContract.normalizeInput i) at h
  rw [← h]
  simp [OutputsRefine, observe, ValueRefines, Val.mk]
end CuPhase
