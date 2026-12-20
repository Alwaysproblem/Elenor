import SpecIR.Machine

/- V4-13 frozen observational specification for `cu_v4_n1_select_gate`:
   acyclic, full-arity N=1 selector-less dual-AM-bank parent chain selection leaf.
   Proves unconditional SELECT refusal, live-lease + PC gating, closing-bank exclusion,
   same-ordinal conflict refusal, strict uniqueness (`elig0 ^ elig1`), and zero-leakage
   on invalid matches. -/
namespace SpecIR.Gen

structure In where
  live_lease_i : Nat
  pc_valid_i : Nat
  select_attempt_i : Nat
  open0_i : Nat
  open1_i : Nat
  closing0_i : Nat
  closing1_i : Nat
  ord0_i : Nat
  ord1_i : Nat
  txn0_i : Nat
  txn1_i : Nat
  hit0_i : Nat
  hit1_i : Nat
  deriving Repr, Inhabited

def renderIn (i : In) : List (String × Val) :=
  [("live_lease_i", Val.mk 1 i.live_lease_i),
   ("pc_valid_i", Val.mk 1 i.pc_valid_i),
   ("select_attempt_i", Val.mk 1 i.select_attempt_i),
   ("open0_i", Val.mk 1 i.open0_i),
   ("open1_i", Val.mk 1 i.open1_i),
   ("closing0_i", Val.mk 1 i.closing0_i),
   ("closing1_i", Val.mk 1 i.closing1_i),
   ("ord0_i", Val.mk 6 i.ord0_i),
   ("ord1_i", Val.mk 6 i.ord1_i),
   ("txn0_i", Val.mk 32 i.txn0_i),
   ("txn1_i", Val.mk 32 i.txn1_i),
   ("hit0_i", Val.mk 1 i.hit0_i),
   ("hit1_i", Val.mk 1 i.hit1_i)]

def suite : List (List In) := []

def b1 (n : Nat) : Bool := decide (n % 2 = 1)
def u6 (n : Nat) : Nat := n % 64
def u32 (n : Nat) : Nat := n % (2 ^ 32)

def selectFaultSpec (i : In) : Bool := b1 i.select_attempt_i

def elig0Spec (i : In) : Bool :=
  b1 i.live_lease_i && b1 i.pc_valid_i && !b1 i.select_attempt_i &&
  b1 i.open0_i && !b1 i.closing0_i && b1 i.hit0_i

def elig1Spec (i : In) : Bool :=
  b1 i.live_lease_i && b1 i.pc_valid_i && !b1 i.select_attempt_i &&
  b1 i.open1_i && !b1 i.closing1_i && b1 i.hit1_i

def sameOrdSpec (i : In) : Bool :=
  b1 i.open0_i && b1 i.open1_i && decide (u6 i.ord0_i = u6 i.ord1_i)

def ambiguousSpec (i : In) : Bool :=
  !b1 i.select_attempt_i && ((elig0Spec i && elig1Spec i) || sameOrdSpec i)

def u0Spec (i : In) : Bool := elig0Spec i && !elig1Spec i && !sameOrdSpec i
def u1Spec (i : In) : Bool := elig1Spec i && !elig0Spec i && !sameOrdSpec i

def matchValidSpec (i : In) : Bool := u0Spec i || u1Spec i
def bankSpec (i : In) : Bool := u1Spec i
def chainSpec (i : In) : Nat := if u1Spec i then u6 i.ord1_i else if u0Spec i then u6 i.ord0_i else 0
def txnSpec (i : In) : Nat := if u1Spec i then u32 i.txn1_i else if u0Spec i then u32 i.txn0_i else 0
def unmatchedSpec (i : In) : Bool :=
  !matchValidSpec i && !ambiguousSpec i && !b1 i.select_attempt_i

def observe (i : In) : List (String × Val) :=
  [("match_valid_o", Val.mk 1 (matchValidSpec i).toNat),
   ("bank_o", Val.mk 1 (bankSpec i).toNat),
   ("chain_o", Val.mk 6 (chainSpec i)),
   ("txn_o", Val.mk 32 (txnSpec i)),
   ("ambiguous_o", Val.mk 1 (ambiguousSpec i).toNat),
   ("unmatched_o", Val.mk 1 (unmatchedSpec i).toNat),
   ("select_fault_o", Val.mk 1 (selectFaultSpec i).toNat)]

def spec : Design Unit In :=
  {name := "cu_v4_n1_select_gate", renderIn,
   machine := {init := (), step := fun _ _ => (), out := fun _ => observe}}

-- C2 mandatory specification theorems (also verified against imported RTL in Rewrite.lean):
theorem select_attempt_always_faults_and_blocks (i : In) (h : b1 i.select_attempt_i = true) :
    selectFaultSpec i = true ∧ matchValidSpec i = false := by
  simp [selectFaultSpec, matchValidSpec, u0Spec, u1Spec, elig0Spec, elig1Spec, h]

theorem match_valid_requires_unique_eligible (i : In) (h : matchValidSpec i = true) :
    b1 i.live_lease_i = true ∧ b1 i.pc_valid_i = true ∧ b1 i.select_attempt_i = false ∧
    sameOrdSpec i = false ∧ (elig0Spec i ≠ elig1Spec i) := by
  unfold matchValidSpec u0Spec u1Spec at h
  unfold elig0Spec elig1Spec at h ⊢
  cases hl : b1 i.live_lease_i <;> cases hp : b1 i.pc_valid_i <;>
  cases hs : b1 i.select_attempt_i <;> cases ho0 : b1 i.open0_i <;>
  cases ho1 : b1 i.open1_i <;> cases hc0 : b1 i.closing0_i <;>
  cases hc1 : b1 i.closing1_i <;> cases hh0 : b1 i.hit0_i <;>
  cases hh1 : b1 i.hit1_i <;> cases hso : sameOrdSpec i <;>
  simp_all

theorem zero_leakage_when_unmatched (i : In) (h : matchValidSpec i = false) :
    bankSpec i = false ∧ chainSpec i = 0 ∧ txnSpec i = 0 := by
  unfold matchValidSpec at h
  unfold bankSpec chainSpec txnSpec
  cases hu0 : u0Spec i <;> cases hu1 : u1Spec i <;> simp_all

theorem closing_bank_excluded (i : In) :
    (b1 i.closing0_i = true → elig0Spec i = false) ∧
    (b1 i.closing1_i = true → elig1Spec i = false) := by
  constructor <;> intro h <;> simp [elig0Spec, elig1Spec, h]

theorem unique_bank_projects_exact_chain_and_txn (i : In) :
    (u0Spec i = true → matchValidSpec i = true ∧ bankSpec i = false ∧
      chainSpec i = u6 i.ord0_i ∧ txnSpec i = u32 i.txn0_i) ∧
    (u1Spec i = true → matchValidSpec i = true ∧ bankSpec i = true ∧
      chainSpec i = u6 i.ord1_i ∧ txnSpec i = u32 i.txn1_i) := by
  have hdisj : ¬(u0Spec i = true ∧ u1Spec i = true) := by
    unfold u0Spec u1Spec
    cases elig0Spec i <;> cases elig1Spec i <;> cases sameOrdSpec i <;> simp
  constructor
  · intro h0
    have h1 : u1Spec i = false := by
      cases hu1 : u1Spec i
      · rfl
      · exact False.elim (hdisj ⟨h0, hu1⟩)
    simp [matchValidSpec, bankSpec, chainSpec, txnSpec, h0, h1]
  · intro h1
    simp [matchValidSpec, bankSpec, chainSpec, txnSpec, h1]

end SpecIR.Gen
