import Imported
import FrozenContract
open SpecIR SpecIR.Gen FrozenRefinement V2LeanImported
set_option maxRecDepth 65536
set_option maxHeartbeats 32000000
namespace FlagExport

-- The generation comparison used by vme_native_engine selects bits 60:45.
-- The lower 45 bits are free to alias after a cancellation or Context reset.
theorem generation (i : In) : (expected i).extractLsb' 45 16 = BitVec.ofNat 16 i.gen_i := by
  unfold expected
  rw [BitVec.extractLsb'_setWidth_of_le (by decide)]
  exact BitVec.extractLsb'_append_eq_left

private theorem render (w x : Nat) :
    BitVec.ofNat w (x % (2 ^ w)) = BitVec.ofNat w x := by
  apply BitVec.eq_of_toNat_eq
  simp

private theorem pad (x : BitVec 61) : (0#3 ++ x).toNat = (x.zeroExtend 64).toNat % 2^64 := by
  rw [BitVec.toNat_append, BitVec.toNat_mod_cancel, BitVec.toNat_setWidth,
    BitVec.toNat_mod_cancel_of_lt (by decide)]
  simp

private theorem full (s : (FrozenContract.model impl).State) (x : In) (o : Oracle) :
    (FrozenContract.model impl).out s x o = observe (FrozenContract.normalizeInput x) := by
  let i := FrozenContract.normalizeInput x
  let tag := (0#3 ++ (BitVec.ofNat 16 (i.gen_i % 2^16) ++
      (BitVec.ofNat 32 (i.seq_i % 2^32) ++ (BitVec.ofNat 8 (i.reuse_i % 2^8) ++
        (BitVec.ofNat 4 (i.slot_i % 2^4) ++ BitVec.ofNat 1 (i.ctx_i % 2^1))))))
  have projected : (FrozenContract.model impl).out s x o = [("tag_o", Val.bits 64 tag.toNat)] := by rfl
  rw [projected]
  change _ = observe i
  simp only [tag, render, observe, expected, Val.mk]
  rw [pad]

theorem stale (s : (FrozenContract.model impl).State) (i : In) (o : Oracle) (live : BitVec 16)
    (h : BitVec.ofNat 16 i.gen_i ≠ live) :
    ∃ tag : BitVec 64, (FrozenContract.model impl).out s i o = [("tag_o", Val.mk 64 tag.toNat)] ∧
      tag.extractLsb' 45 16 ≠ live := by
  refine ⟨expected (FrozenContract.normalizeInput i), full s i o, ?_⟩
  rw [generation]
  change BitVec.ofNat 16 (i.gen_i % 2^16) ≠ live
  rwa [render]

theorem correct : Refines FrozenContract.spec (FrozenContract.model impl) := by
  apply Certificate.refines
  refine {timebase := rfl, relation := fun _ _ => True, init := fun _ => trivial,
          step := fun _ _ _ _ _ => trivial, observe := ?_}
  intro _ t i o _
  rw [full]
  change OutputsRefine (observe (FrozenContract.normalizeInput i)) _
  simp [OutputsRefine, observe, ValueRefines, Val.mk]
end FlagExport
