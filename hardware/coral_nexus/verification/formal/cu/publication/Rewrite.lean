import Imported
import FrozenContract
open SpecIR SpecIR.Gen FrozenRefinement LeanRTL V2LeanImported
set_option maxRecDepth 65536
set_option maxHeartbeats 1000000
namespace CuPublication

private def pin (i : In) (w : Nat) (name : String) : BitVec w :=
  BitVec.ofNat w ((impl.environment [] (inputValues Gen.spec i) (fun _ => 0)) name)
private def bit (p : Prop) [Decidable p] : BitVec 1 := if p then 1 else 0
private def nz (a : BitVec 1) : BitVec 1 := ~~~ (bit (a = 0))

-- Coverage holds for all 32 event bits, not just a sample of masks.
private theorem covered (a b : BitVec 32) : a &&& ~~~ b = 0 ↔ a &&& b = a := by
  constructor <;> intro h <;> ext j hj <;>
    have k := congrArg (fun v : BitVec 32 => v[j]) h <;>
    simp at k ⊢ <;> cases ha : a[j] <;> cases hb : b[j] <;> simp_all

private theorem gen (i : In) : pin i 1 "w0" = bit (i.issue_gen_i % 65536 = i.owner_gen_i % 65536) := by
  change BitVec.ofNat 1 (bit (pin i 16 "issue_gen_i" = pin i 16 "owner_gen_i")).toNat = _
  rw [BitVec.ofNat_toNat]
  have same : pin i 16 "issue_gen_i" = pin i 16 "owner_gen_i" ↔
      i.issue_gen_i % 65536 = i.owner_gen_i % 65536 := by
    rw [← BitVec.toNat_inj]
    change (i.issue_gen_i % 65536) % 65536 = (i.owner_gen_i % 65536) % 65536 ↔ _
    simp
  simp only [bit, same, BitVec.setWidth_eq]

private theorem live (i : In) : pin i 1 "live" = nz (BitVec.ofNat 1 (i.current_i % 2)) &&& nz (pin i 1 "w0") := by
  change BitVec.ofNat 1 (nz _ &&& nz _).toNat = _
  rw [BitVec.ofNat_toNat]
  rfl

private def phase (v : BitVec 2) : BitVec 1 :=
  nz ((v >>> 1).setWidth 1) ||| nz (bit ((v >>> 0).setWidth 1 = 0))
private theorem phase_cases : ∀ p : Fin 4,
    phase (BitVec.ofNat 2 p.val) = bit (p.val ≠ 1) := by decide +kernel
private theorem order (i : In) : pin i 1 "w3" = bit (i.phases_i % 4 ≠ 1) := by
  let v := pin i 2 "phases_i"
  have low : pin i 1 "w2" = bit ((v >>> 0).setWidth 1 = 0) := by
    change BitVec.ofNat 1 (~~~ ~~~ bit ((v >>> 0).setWidth 1 = 0)).toNat = _
    simp
  change BitVec.ofNat 1 (nz ((v >>> 1).setWidth 1) ||| nz (pin i 1 "w2")).toNat = _
  rw [BitVec.ofNat_toNat, low, BitVec.setWidth_eq]
  exact phase_cases ⟨i.phases_i % 4, Nat.mod_lt _ (by decide)⟩

private theorem missing (i : In) : pin i 1 "w6" = ~~~ bit
    (BitVec.ofNat 32 i.output_mask_i &&& BitVec.ofNat 32 i.consumed_i = BitVec.ofNat 32 i.output_mask_i) := by
  have inv : pin i 32 "w4" = ~~~ pin i 32 "consumed_i" := by
    change BitVec.ofNat 32 (~~~ pin i 32 "consumed_i").toNat = _; exact BitVec.ofNat_toNat _ _
  have diff : pin i 32 "w5" = pin i 32 "output_mask_i" &&& pin i 32 "w4" := by
    change BitVec.ofNat 32 (pin i 32 "output_mask_i" &&& pin i 32 "w4").toNat = _
    exact BitVec.ofNat_toNat _ _
  change BitVec.ofNat 1 (~~~ bit (pin i 32 "w5" = 0)).toNat = _
  rw [BitVec.ofNat_toNat, diff, inv]
  have trunc (n : Nat) : BitVec.ofNat 32 (n % 2^32) = BitVec.ofNat 32 n := by
    apply BitVec.eq_of_toNat_eq; exact Nat.mod_mod _ _
  have mask : pin i 32 "output_mask_i" = BitVec.ofNat 32 i.output_mask_i := trunc _
  have done : pin i 32 "consumed_i" = BitVec.ofNat 32 i.consumed_i := trunc _
  simp only [bit, mask, done, covered, BitVec.setWidth_eq]

private def combine (ok orderFault missingEvent : BitVec 1) : BitVec 1 :=
  nz ok &&& nz (bit (nz orderFault ||| nz missingEvent = 0))
private theorem result (i : In) : pin i 1 "w9" = combine (pin i 1 "live") (pin i 1 "w3") (pin i 1 "w6") := by
  have hw7 : pin i 1 "w7" = nz (pin i 1 "w3") ||| nz (pin i 1 "w6") := by
    change BitVec.ofNat 1 (nz _ ||| nz _).toNat = _; exact BitVec.ofNat_toNat _ _
  have hw8 : pin i 1 "w8" = bit (pin i 1 "w7" = 0) := by
    change BitVec.ofNat 1 (~~~ ~~~ bit (pin i 1 "w7" = 0)).toNat = _
    simp
  change BitVec.ofNat 1 (nz (pin i 1 "live") &&& nz (pin i 1 "w8")).toNat = _
  rw [BitVec.ofNat_toNat, hw8, hw7]; rfl

private theorem verdict (c p : Nat) (gen settled : Prop) [Decidable gen] [Decidable settled] :
    (decide (c%2 = 1 ∧ gen ∧ p%4 = 1 ∧ settled)).toNat % 2 =
      (combine (nz (BitVec.ofNat 1 (c%2)) &&& nz (bit gen)) (bit (p%4 ≠ 1)) (~~~ bit settled)).toNat := by
  have hc : c%2 = 0 ∨ c%2 = 1 := by omega
  rcases hc with hc|hc <;> by_cases hg : gen <;> by_cases hp : p%4 = 1 <;> by_cases hs : settled <;>
    simp +decide [hc, hg, hp, hs, combine, nz, bit]

theorem correct : Refines FrozenContract.spec (FrozenContract.model impl) := by
  apply Certificate.refines
  refine {timebase := rfl, relation := fun _ _ => True, init := fun _ => trivial,
          step := fun _ _ _ _ _ => trivial, observe := ?_}
  intro _ t i o _
  let j := FrozenContract.normalizeInput i
  change OutputsRefine (observe j) [("publish_o",Val.bits 1 (pin j 1 "w9").toNat)]
  simp only [result,live,gen,order,missing,j,FrozenContract.normalizeInput,Nat.mod_mod,
    observe,eligible,OutputsRefine,all₂_cons,all₂_nil,ValueRefines,Val.mk,true_and,and_true]
  exact verdict i.current_i i.phases_i _ _
end CuPublication
