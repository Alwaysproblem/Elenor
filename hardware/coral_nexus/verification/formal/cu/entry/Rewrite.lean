import Imported
import FrozenContract
open SpecIR SpecIR.Gen FrozenRefinement V2LeanImported
set_option maxRecDepth 65536
set_option maxHeartbeats 16000000
namespace CuEntry

private def physical (n : Nat) : Fin 2 := ⟨n % 2, Nat.mod_lt _ (by decide)⟩
private def view (i : In) : Outputs := (cycle Gen.spec impl).out [] i (fun _ => 0)

-- Kernel evaluation of every possible input row of the imported combinational circuit.
private theorem rows : ∀ a b c d e f g h : Fin 2,
    let i : In := ⟨a.val,b.val,c.val,d.val,e.val,f.val,g.val,h.val⟩
    observe i = view i := by decide +kernel

theorem correct : Refines FrozenContract.spec (FrozenContract.model impl) := by
  apply Certificate.refines
  refine {timebase := rfl, relation := fun _ _ => True, init := fun _ => trivial,
          step := fun _ _ _ _ _ => trivial, observe := ?_}
  intro _ t i o _
  have actual : (FrozenContract.model impl).out t i o = view (FrozenContract.normalizeInput i) := by rfl
  rw [actual]
  change OutputsRefine (observe (FrozenContract.normalizeInput i)) _
  have h := rows (physical i.exec_session_i) (physical i.transport_only_i) (physical i.invalidate_i)
    (physical i.legacy_eligible_i) (physical i.slot_identity_match_i) (physical i.slot_tables_live_i)
    (physical i.program_ready_i) (physical i.task_setup_ready_i)
  change observe (FrozenContract.normalizeInput i) = view (FrozenContract.normalizeInput i) at h
  rw [← h]
  simp [OutputsRefine, observe, ValueRefines, Val.mk]
end CuEntry
