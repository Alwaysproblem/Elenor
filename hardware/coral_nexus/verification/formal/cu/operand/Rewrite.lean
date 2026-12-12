import Imported
import FrozenContract
open SpecIR SpecIR.Gen FrozenRefinement V2LeanImported
set_option maxRecDepth 65536
set_option maxHeartbeats 64000000
namespace CuOperand

private def view (i : In) : Outputs := (cycle Gen.spec impl).out [] i (fun _ => 0)

private theorem rows : ∀ a b c d e f g h j : Fin 2,
    let i : In := ⟨a.val, b.val, c.val, d.val, e.val, f.val, g.val, h.val, j.val⟩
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
  have h := rows (bit i.live_i) (bit i.match_i) (bit i.valid_a0_i) (bit i.valid_a1_i)
    (bit i.valid_b0_i) (bit i.valid_b1_i) (bit i.last_pending_i) (bit i.kill_i) (bit i.commit_match_i)
  change observe (FrozenContract.normalizeInput i) = view (FrozenContract.normalizeInput i) at h
  rw [← h]
  simp [OutputsRefine, observe, ValueRefines, Val.mk]
end CuOperand
