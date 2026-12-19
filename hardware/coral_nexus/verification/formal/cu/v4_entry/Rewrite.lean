import Imported
import FrozenContract
open SpecIR SpecIR.Gen FrozenRefinement V2LeanImported
set_option maxRecDepth 65536
set_option maxHeartbeats 4000000
namespace CuV4Entry

private def view (i : In) : Outputs := (cycle Gen.spec impl).out [] i (fun _ => 0)

-- Factor the 16-wire netlist lookup once, not 4,096 times. `rfl` checks every
-- wire connection and port conversion against the *imported* Yosys netlist.
private def high (x : Nat) : BitVec 1 :=
  ~~~ (if BitVec.ofNat 1 x = BitVec.ofNat 1 0 then (1 : BitVec 1) else 0)
private def inv (x : Nat) : Nat := (~~~ (high (x % 2))).toNat
private def both (x y : Nat) : Nat := (high x &&& high y).toNat
private def output (x : Nat) : Val := Val.bits 1 (BitVec.ofNat 1 x).toNat

private def reduced (i : In) : Outputs :=
  let w0 := both (i.exec_session_i % 2) (i.table_complete_i % 2)
  let w1 := both w0 (i.table_struct_ok_i % 2)
  let w2 := inv i.transport_only_i
  let w3 := inv i.invalidate_i
  let w4 := inv i.unwired_cap_i
  let w5 := inv i.exec_session_i
  let enabled := both w2 w3
  let w7 := both w1 w4
  let w8 := both enabled w7
  let w9 := both w8 (i.slot_identity_match_i % 2)
  let w10 := both enabled w5
  let w11 := both w10 (i.legacy_eligible_i % 2)
  let w12 := both w9 (i.program_ready_i % 2)
  let w13 := both w12 (i.w1_ticket_ready_i % 2)
  let w14 := both w13 (i.frame_gen_match_i % 2)
  let w15 := both w14 (i.bindings_sp_ok_i % 2)
  [("slot_supported_o", output w7), ("cu_entry_o", output w15), ("legacy_entry_o", output w11)]

-- Concrete behavioral witnesses checked directly against the imported circuit
-- before symbolic reduction: any mutant violating unwired blocking, frame-gen
-- match, cancel/invalidate, or legacy-downgrade isolation fails with a direct
-- counterexample.
private theorem projection :
    (let i : In := ⟨1,0,0,0,1,1,1,1,1,1,1,1⟩; observe i = view i) ∧
    (let i : In := ⟨1,0,0,0,1,1,1,0,1,1,0,1⟩; observe i = view i) ∧
    (let i : In := ⟨1,0,1,0,1,1,1,0,1,1,1,1⟩; observe i = view i) ∧
    (let i : In := ⟨1,0,0,1,0,0,0,0,0,0,0,0⟩; observe i = view i) ∧
    ∀ i : In, view i = reduced i := by
  refine ⟨by decide +kernel, by decide +kernel, by decide +kernel, by decide +kernel, ?_⟩
  intro i
  rfl

private theorem rows : ∀ a b c d e f g h j k l m : Fin 2,
    let i : In := ⟨a.val, b.val, c.val, d.val, e.val, f.val, g.val, h.val, j.val, k.val, l.val, m.val⟩
    observe i = reduced i := by decide +kernel

private def bit (n : Nat) : Fin 2 := ⟨n % 2, Nat.mod_lt _ (by decide)⟩

theorem correct : Refines FrozenContract.spec (FrozenContract.model impl) := by
  apply Certificate.refines
  refine {timebase := rfl, relation := fun _ _ => True, init := fun _ => trivial,
          step := fun _ _ _ _ _ => trivial, observe := ?_}
  intro _ t i o _
  have actual : (FrozenContract.model impl).out t i o = view (FrozenContract.normalizeInput i) := by rfl
  rw [actual, projection.2.2.2.2]
  change OutputsRefine (observe (FrozenContract.normalizeInput i)) _
  have h := rows (bit i.exec_session_i) (bit i.transport_only_i)
    (bit i.invalidate_i) (bit i.legacy_eligible_i)
    (bit i.slot_identity_match_i) (bit i.table_complete_i)
    (bit i.table_struct_ok_i) (bit i.unwired_cap_i)
    (bit i.program_ready_i) (bit i.w1_ticket_ready_i)
    (bit i.frame_gen_match_i) (bit i.bindings_sp_ok_i)
  change observe (FrozenContract.normalizeInput i) = reduced (FrozenContract.normalizeInput i) at h
  rw [← h]
  simp [OutputsRefine, observe, ValueRefines, Val.mk]
end CuV4Entry
