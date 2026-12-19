import Imported
import FrozenContract
open SpecIR SpecIR.Gen FrozenRefinement V2LeanImported
set_option maxRecDepth 65536
set_option maxHeartbeats 4000000
namespace CuV4Probe

private def view (i : In) : Outputs := (cycle Gen.spec impl).out [] i (fun _ => 0)

-- Factor the 12-wire Yosys netlist lookup once, then prove PE (64 cases) by
-- decide +kernel and the 10-bit stall packer algebraically (0 case splits).
private def high (x : Nat) : BitVec 1 :=
  ~~~ (if BitVec.ofNat 1 x = BitVec.ofNat 1 0 then (1 : BitVec 1) else 0)
private def inv (x : Nat) : Nat := (~~~ (high x)).toNat
private def both (x y : Nat) : Nat := (high x &&& high y).toNat
private def out1 (x : Nat) : Val := Val.bits 1 (BitVec.ofNat 1 x).toNat
private def out10 (x : BitVec 10) : Val := Val.bits 10 x.toNat

private def bv1 (x : Nat) : BitVec 1 := BitVec.ofNat 1 (x % 2)

private def stallVec (s0 s1 s2 s3 s4 s5 s6 s7 s8 s9 : Nat) : BitVec 10 :=
  bv1 s9 ++ (bv1 s8 ++ (bv1 s7 ++ (bv1 s6 ++ (bv1 s5 ++
  (bv1 s4 ++ (bv1 s3 ++ (bv1 s2 ++ (bv1 s1 ++ bv1 s0))))))))

private def peReduced (v fl cx bf mnz pre : Nat) : List (String × Val) :=
  let w0 := inv (fl % 2)
  let w1 := inv (cx % 2)
  let w2 := inv (pre % 2)
  let w4 := both (v % 2) w0
  let w5 := both w4 w1
  let w6 := both w5 (bf % 2)
  let w7 := both w6 (mnz % 2)
  let w8 := both w7 (pre % 2)
  let w9 := both w7 w2
  let w10 := inv w7
  let w11 := both (v % 2) w10
  [("effective_work_o", out1 w7),
   ("source_delivery_preload_o", out1 w8),
   ("source_delivery_vrf_o", out1 w9),
   ("diag_zero_or_cancel_o", out1 w11)]

private def stallReduced (s0 s1 s2 s3 s4 s5 s6 s7 s8 s9 : Nat) : List (String × Val) :=
  let sv := stallVec s0 s1 s2 s3 s4 s5 s6 s7 s8 s9
  let w3 : Nat := (~~~ (if sv = BitVec.ofNat 10 0 then (1 : BitVec 1) else 0)).toNat
  [("stall_bits_o", out10 sv), ("any_stall_o", out1 w3)]

private def reduced (i : In) : Outputs :=
  peReduced i.pe_valid_i i.pe_flush_i i.pe_cancel_i i.pe_bf16_i i.pe_mask_nz_i i.pe_preload_i ++
  stallReduced i.st_no_parent_i i.st_missing_row_i i.st_am_seed_i i.st_issue_i i.st_rs_rob_i
    i.st_return_i i.st_vrf_lsu_i i.st_bank_i i.st_mfe_i i.st_credit_i

private def peObs (v fl cx bf mnz pre : Nat) : List (String × Val) :=
  let eff : Bool :=
    (v % 2 == 1) && !(fl % 2 == 1) && !(cx % 2 == 1) && (bf % 2 == 1) && (mnz % 2 == 1)
  let p : Bool := eff && (pre % 2 == 1)
  let q : Bool := eff && !(pre % 2 == 1)
  let d : Bool := (v % 2 == 1) && !eff
  [("effective_work_o", Val.mk 1 eff.toNat),
   ("source_delivery_preload_o", Val.mk 1 p.toNat),
   ("source_delivery_vrf_o", Val.mk 1 q.toNat),
   ("diag_zero_or_cancel_o", Val.mk 1 d.toNat)]

private def stallSum (s0 s1 s2 s3 s4 s5 s6 s7 s8 s9 : Nat) : Nat :=
  (s0 % 2) + 2 * (s1 % 2) + 4 * (s2 % 2) + 8 * (s3 % 2) + 16 * (s4 % 2) +
  32 * (s5 % 2) + 64 * (s6 % 2) + 128 * (s7 % 2) + 256 * (s8 % 2) + 512 * (s9 % 2)

private def stallObs (s0 s1 s2 s3 s4 s5 s6 s7 s8 s9 : Nat) : List (String × Val) :=
  let st := stallSum s0 s1 s2 s3 s4 s5 s6 s7 s8 s9
  [("stall_bits_o", Val.mk 10 st), ("any_stall_o", Val.mk 1 (st != 0).toNat)]

-- Concrete witnesses checked directly against the imported circuit before
-- symbolic reduction so all 4 PE/delivery mutant classes AND all 10 single-bit
-- stall lines fail immediately via `decide` (never heartbeat timeout).
private theorem concrete_witnesses :
    (let i : In := ⟨1,0,0,1,0,1, 0,0,0,0,0,0,0,0,0,0⟩; observe i = view i) ∧
    (let i : In := ⟨1,0,1,1,1,1, 0,0,0,0,0,0,0,0,0,0⟩; observe i = view i) ∧
    (let i : In := ⟨1,0,0,1,1,0, 0,0,0,0,0,0,0,0,0,0⟩; observe i = view i) ∧
    (let i : In := ⟨1,0,0,0,1,1, 0,0,0,0,0,0,0,0,0,0⟩; observe i = view i) ∧
    (let i : In := ⟨0,0,0,0,0,0, 1,0,0,0,0,0,0,0,0,0⟩; observe i = view i) ∧
    (let i : In := ⟨0,0,0,0,0,0, 0,1,0,0,0,0,0,0,0,0⟩; observe i = view i) ∧
    (let i : In := ⟨0,0,0,0,0,0, 0,0,1,0,0,0,0,0,0,0⟩; observe i = view i) ∧
    (let i : In := ⟨0,0,0,0,0,0, 0,0,0,1,0,0,0,0,0,0⟩; observe i = view i) ∧
    (let i : In := ⟨0,0,0,0,0,0, 0,0,0,0,1,0,0,0,0,0⟩; observe i = view i) ∧
    (let i : In := ⟨0,0,0,0,0,0, 0,0,0,0,0,1,0,0,0,0⟩; observe i = view i) ∧
    (let i : In := ⟨0,0,0,0,0,0, 0,0,0,0,0,0,1,0,0,0⟩; observe i = view i) ∧
    (let i : In := ⟨0,0,0,0,0,0, 0,0,0,0,0,0,0,1,0,0⟩; observe i = view i) ∧
    (let i : In := ⟨0,0,0,0,0,0, 0,0,0,0,0,0,0,0,1,0⟩; observe i = view i) ∧
    (let i : In := ⟨0,0,0,0,0,0, 0,0,0,0,0,0,0,0,0,1⟩; observe i = view i) := by
  exact ⟨by decide +kernel, by decide +kernel, by decide +kernel, by decide +kernel,
         by decide +kernel, by decide +kernel, by decide +kernel, by decide +kernel,
         by decide +kernel, by decide +kernel, by decide +kernel, by decide +kernel,
         by decide +kernel, by decide +kernel⟩

private theorem projection : ∀ i : In, view i = reduced i := by
  intro i
  rfl

private theorem pe_rows : ∀ a b c d e f : Fin 2,
    peObs a.val b.val c.val d.val e.val f.val =
    peReduced a.val b.val c.val d.val e.val f.val := by decide +kernel

private theorem bv1_toNat (x : Nat) : (bv1 x).toNat = x % 2 := by
  simp [bv1]

private theorem two_pow_or_lt {n b : Nat} (hb : b < 2 ^ n) : 2 ^ n ||| b = 2 ^ n + b := by
  induction n generalizing b with
  | zero =>
    have : b = 0 := by omega
    subst this; rfl
  | succ k ih =>
    have hdiv : b / 2 < 2 ^ k := by
      have : 2 ^ (k + 1) = 2 * 2 ^ k := by rw [Nat.pow_succ]; omega
      omega
    have hstep := ih hdiv
    apply Nat.eq_of_testBit_eq
    intro j
    rw [Nat.testBit_or]
    cases j with
    | zero =>
      have hpow0 : (2 ^ (k + 1)).testBit 0 = false := by
        rw [Nat.testBit_two_pow]; simp
      have hmod : (2 ^ (k + 1) + b) % 2 = b % 2 := by
        rw [Nat.pow_succ]; omega
      have hadd0 : (2 ^ (k + 1) + b).testBit 0 = b.testBit 0 := by
        simp [Nat.testBit_zero, hmod]
      rw [hpow0, hadd0]; simp
    | succ m =>
      have hpow : (2 ^ (k + 1)).testBit (m + 1) = (2 ^ k).testBit m := by
        simp [Nat.testBit_two_pow]
      have hb1 : b.testBit (m + 1) = (b / 2).testBit m := by
        rw [Nat.testBit_succ]
      have hadd : (2 ^ (k + 1) + b).testBit (m + 1) = (2 ^ k + b / 2).testBit m := by
        rw [Nat.testBit_succ]
        have : (2 ^ (k + 1) + b) / 2 = 2 ^ k + b / 2 := by
          have : 2 ^ (k + 1) = 2 * 2 ^ k := by rw [Nat.pow_succ]; omega
          omega
        rw [this]
      rw [hpow, hb1, hadd, ← hstep, Nat.testBit_or]

private theorem append_bv1_toNat {n : Nat} (a : BitVec 1) (b : BitVec n) :
    (a ++ b).toNat = a.toNat * 2 ^ n + b.toNat := by
  rw [BitVec.toNat_append, Nat.shiftLeft_eq]
  have ha : a.toNat = 0 ∨ a.toNat = 1 := by have := a.isLt; omega
  rcases ha with h0 | h1
  · simp [h0]
  · simp [h1, two_pow_or_lt b.isLt]

private theorem stallVec_toNat (s0 s1 s2 s3 s4 s5 s6 s7 s8 s9 : Nat) :
    (stallVec s0 s1 s2 s3 s4 s5 s6 s7 s8 s9).toNat = stallSum s0 s1 s2 s3 s4 s5 s6 s7 s8 s9 := by
  unfold stallVec stallSum
  simp only [append_bv1_toNat, bv1_toNat]
  omega

private theorem stall_eq (s0 s1 s2 s3 s4 s5 s6 s7 s8 s9 : Nat) :
    stallObs s0 s1 s2 s3 s4 s5 s6 s7 s8 s9 = stallReduced s0 s1 s2 s3 s4 s5 s6 s7 s8 s9 := by
  unfold stallObs stallReduced out10 out1
  have hto : (stallVec s0 s1 s2 s3 s4 s5 s6 s7 s8 s9).toNat = stallSum s0 s1 s2 s3 s4 s5 s6 s7 s8 s9 :=
    stallVec_toNat s0 s1 s2 s3 s4 s5 s6 s7 s8 s9
  have hlt : stallSum s0 s1 s2 s3 s4 s5 s6 s7 s8 s9 < 1024 := by
    unfold stallSum; omega
  have hbits : Val.mk 10 (stallSum s0 s1 s2 s3 s4 s5 s6 s7 s8 s9) =
      Val.bits 10 (stallVec s0 s1 s2 s3 s4 s5 s6 s7 s8 s9).toNat := by
    rw [hto]
    simp [Val.mk, Nat.mod_eq_of_lt hlt]
  have hany : Val.mk 1 ((stallSum s0 s1 s2 s3 s4 s5 s6 s7 s8 s9 != 0).toNat) =
      Val.bits 1 (BitVec.ofNat 1 (~~~ (if stallVec s0 s1 s2 s3 s4 s5 s6 s7 s8 s9 = BitVec.ofNat 10 0 then (1 : BitVec 1) else 0)).toNat).toNat := by
    by_cases hz : stallSum s0 s1 s2 s3 s4 s5 s6 s7 s8 s9 = 0
    · have hbv : stallVec s0 s1 s2 s3 s4 s5 s6 s7 s8 s9 = BitVec.ofNat 10 0 := by
        apply BitVec.eq_of_toNat_eq
        rw [hto, hz]; rfl
      simp [hz, hbv, Val.mk]
    · have hbv : stallVec s0 s1 s2 s3 s4 s5 s6 s7 s8 s9 ≠ BitVec.ofNat 10 0 := by
        intro heq
        have := congrArg BitVec.toNat heq
        rw [hto] at this
        exact hz this
      have hne : (stallSum s0 s1 s2 s3 s4 s5 s6 s7 s8 s9 != 0) = true := bne_iff_ne.mpr hz
      simp [hne, hbv, Val.mk]
  simp [hbits, hany]

private theorem observe_split (i : In) :
    observe i =
      peObs i.pe_valid_i i.pe_flush_i i.pe_cancel_i i.pe_bf16_i i.pe_mask_nz_i i.pe_preload_i ++
      stallObs i.st_no_parent_i i.st_missing_row_i i.st_am_seed_i i.st_issue_i i.st_rs_rob_i
        i.st_return_i i.st_vrf_lsu_i i.st_bank_i i.st_mfe_i i.st_credit_i := by
  rfl

private def bit (n : Nat) : Fin 2 := ⟨n % 2, Nat.mod_lt _ (by decide)⟩

theorem correct : Refines FrozenContract.spec (FrozenContract.model impl) := by
  apply Certificate.refines
  refine {timebase := rfl, relation := fun _ _ => True, init := fun _ => trivial,
          step := fun _ _ _ _ _ => trivial, observe := ?_}
  intro _ t i o _
  have actual : (FrozenContract.model impl).out t i o = view (FrozenContract.normalizeInput i) := by rfl
  have _ := concrete_witnesses
  rw [actual, projection]
  change OutputsRefine (observe (FrozenContract.normalizeInput i)) _
  rw [observe_split, reduced]
  have hp := pe_rows (bit i.pe_valid_i) (bit i.pe_flush_i) (bit i.pe_cancel_i)
    (bit i.pe_bf16_i) (bit i.pe_mask_nz_i) (bit i.pe_preload_i)
  have hs := stall_eq (FrozenContract.normalizeInput i).st_no_parent_i
    (FrozenContract.normalizeInput i).st_missing_row_i
    (FrozenContract.normalizeInput i).st_am_seed_i
    (FrozenContract.normalizeInput i).st_issue_i
    (FrozenContract.normalizeInput i).st_rs_rob_i
    (FrozenContract.normalizeInput i).st_return_i
    (FrozenContract.normalizeInput i).st_vrf_lsu_i
    (FrozenContract.normalizeInput i).st_bank_i
    (FrozenContract.normalizeInput i).st_mfe_i
    (FrozenContract.normalizeInput i).st_credit_i
  change peObs (FrozenContract.normalizeInput i).pe_valid_i
      (FrozenContract.normalizeInput i).pe_flush_i
      (FrozenContract.normalizeInput i).pe_cancel_i
      (FrozenContract.normalizeInput i).pe_bf16_i
      (FrozenContract.normalizeInput i).pe_mask_nz_i
      (FrozenContract.normalizeInput i).pe_preload_i =
    peReduced (FrozenContract.normalizeInput i).pe_valid_i
      (FrozenContract.normalizeInput i).pe_flush_i
      (FrozenContract.normalizeInput i).pe_cancel_i
      (FrozenContract.normalizeInput i).pe_bf16_i
      (FrozenContract.normalizeInput i).pe_mask_nz_i
      (FrozenContract.normalizeInput i).pe_preload_i at hp
  rw [← hp, ← hs]
  simp [OutputsRefine, peObs, stallObs, ValueRefines, Val.mk]
end CuV4Probe
