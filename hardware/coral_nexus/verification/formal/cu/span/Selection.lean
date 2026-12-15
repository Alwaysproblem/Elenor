import FrozenProof

/- Corollary of the independently imported production span gate, which is used
   once per MOVE endpoint. Loader obligation: an affine unsigned relative
   address from the completed halfword must not wrap anywhere in that domain.
   The live range on either side can reject the entire command; this does not
   model the CSR sequencing, grant, or termination FSMs. -/
namespace CuSpan
open SpecIR SpecIR.Gen FrozenRefinement

def denies (i : In) : Prop :=
  let m := FrozenContract.model V2LeanImported.impl
  ∀ (initial : Oracle) (choices : Nat → Oracle),
    All₂ OutputsRefine [[("inside_o", Val.bits 1 0)]]
      (m.traceFrom (m.initial initial) choices 0 [i])

private theorem denied {b s x n limit : Nat}
    (hb : b < 2^32) (hs : s < 2^32) (hx : x < 2^32) (hn : n < 2^32)
    (hl : limit < 2^33) (bad : ¬ permitted b s x n limit) :
    denies ⟨b, s, x, n, limit⟩ := by
  intro initial choices
  let i : In := ⟨b, s, x, n, limit⟩
  have h := frozen_refinement.2 initial choices [i]
  change All₂ OutputsRefine [observe (FrozenContract.normalizeInput i)] _ at h
  have hz : observe (FrozenContract.normalizeInput i) = [("inside_o", Val.bits 1 0)] := by
    simp [i, FrozenContract.normalizeInput, observe, Nat.mod_eq_of_lt hb, Nat.mod_eq_of_lt hs,
          Nat.mod_eq_of_lt hx, Nat.mod_eq_of_lt hn, Nat.mod_eq_of_lt hl, bad, Val.mk]
  rw [hz] at h
  exact h

theorem outsideDomain {b s start stride count i n limit : Nat}
    (hb : b < 2^32) (hs : s < 2^32) (hn : n < 2^32) (hl : limit < 2^33)
    (bound : start + stride * (2^16 - 1) < 2^32)
    (firstBad : b + s < start + stride * count + n)
    (outside : count ≤ i) (input : i < 2^16) :
    denies ⟨b, s, start + stride * i, n, limit⟩ := by
  have lo := Nat.mul_le_mul_left stride outside
  have hi := Nat.mul_le_mul_left stride (show i ≤ 2^16 - 1 by omega)
  apply denied hb hs (by omega) hn hl
  unfold permitted
  omega

theorem zeroOrWrap {b s x n limit : Nat}
    (hb : b < 2^32) (hs : s < 2^32) (hx : x < 2^32) (hn : n < 2^32)
    (hl : limit < 2^33) (bad : n = 0 ∨ 2^32 < x + n) :
    denies ⟨b, s, x, n, limit⟩ := by
  apply denied hb hs hx hn hl
  unfold permitted
  omega
end CuSpan

#print axioms CuSpan.outsideDomain
#print axioms CuSpan.zeroOrWrap
