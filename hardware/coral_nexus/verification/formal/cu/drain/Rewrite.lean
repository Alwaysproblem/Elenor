import Imported
import FrozenContract
open SpecIR SpecIR.Gen FrozenRefinement V2LeanImported
set_option maxRecDepth 65536
set_option maxHeartbeats 32000000
namespace CuDrain

private def view (i : In) : Outputs := (cycle Gen.spec impl).out [] i (fun _ => 0)

private theorem rows : ∀ v m r c s f a : Fin 2,
    let i : In := ⟨v.val, m.val, r.val, c.val, s.val, f.val, a.val⟩
    observe i = view i := by decide +kernel

private def bit (n : Nat) : Fin 2 := ⟨n % 2, Nat.mod_lt _ (by decide)⟩

theorem correct : Refines FrozenContract.spec (FrozenContract.model impl) := by
  apply Certificate.refines
  refine {timebase := rfl, relation := fun _ _ => True, init := fun _ => trivial,
          step := fun _ _ _ _ _ => trivial, observe := ?_}
  intro _ t i o _
  have actual : (FrozenContract.model impl).out t i o = view (FrozenContract.normalizeInput i) := by rfl
  rw [actual]
  change OutputsRefine (observe (FrozenContract.normalizeInput i)) _
  have h := rows (bit i.valid_i) (bit i.match_i) (bit i.ready_i) (bit i.cancel_i)
    (bit i.selected_i) (bit i.first_i) (bit i.remaining_i)
  change observe (FrozenContract.normalizeInput i) = view (FrozenContract.normalizeInput i) at h
  rw [← h]
  simp [OutputsRefine, observe, ValueRefines, Val.mk]
end CuDrain
