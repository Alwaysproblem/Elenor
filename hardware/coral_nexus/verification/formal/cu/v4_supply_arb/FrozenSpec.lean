import SpecIR.Machine

/- V4-24a frozen observational specification for `cu_v4_supply_arb_gate`:
   acyclic, full-arity combinational supply-hint and bounded-streak update leaf
   wired inside `cu_v4_supply_arb.sv`.
   Guarantees:
     1. Moore separation: `hint_valid_o` and `hint_ctx_o` are structurally independent
        of `(both_ready_i, accept_i, accept_ctx_i)` (zero combinational loop across `u_core`).
     2. Bounded streak cap: `streak_at_max_i = 1 ∧ want_ctx = streak_ctx_i → hint_valid_o = 0`.
     3. Direction flip allowed at max: when the peer is behind (`want_ctx ≠ streak_ctx_i`),
        steering is immediately granted even if `streak_at_max_i = 1`.
     4. Fail-neutral on contradiction (`c0_behind_i = 1 ∧ c1_behind_i = 1 → hint_valid_o = 0`)
        and neutral when disabled/cleared (`enable_i = 0 ∨ clear_i = 1`).
     5. Mutually exclusive streak actions (`reset + inc + load1 ≤ 1`), zero 3-bit wrap when
        `streak_at_max_i = 1` and `accept_ctx_i = streak_ctx_i` (holds at max), and
        uncontested beats freeze the streak.
     6. Exact `ctx 0 ↔ ctx 1` symmetry across all outputs. -/
namespace SpecIR.Gen

structure In where
  enable_i : Nat
  both_ready_i : Nat
  c0_behind_i : Nat
  c1_behind_i : Nat
  streak_ctx_i : Nat
  streak_at_max_i : Nat
  accept_i : Nat
  accept_ctx_i : Nat
  clear_i : Nat
  deriving Repr, Inhabited

def renderIn (i : In) : List (String × Val) :=
  [("enable_i", Val.mk 1 i.enable_i),
   ("both_ready_i", Val.mk 1 i.both_ready_i),
   ("c0_behind_i", Val.mk 1 i.c0_behind_i),
   ("c1_behind_i", Val.mk 1 i.c1_behind_i),
   ("streak_ctx_i", Val.mk 1 i.streak_ctx_i),
   ("streak_at_max_i", Val.mk 1 i.streak_at_max_i),
   ("accept_i", Val.mk 1 i.accept_i),
   ("accept_ctx_i", Val.mk 1 i.accept_ctx_i),
   ("clear_i", Val.mk 1 i.clear_i)]

def suite : List (List In) := []

def b1 (n : Nat) : Bool := decide (n % 2 = 1)

def wantValid (i : In) : Bool :=
  b1 i.enable_i && !b1 i.clear_i && (b1 i.c0_behind_i != b1 i.c1_behind_i)

def wantCtx (i : In) : Bool :=
  b1 i.c1_behind_i

def capped (i : In) : Bool :=
  b1 i.streak_at_max_i && (wantCtx i == b1 i.streak_ctx_i)

def hintValidSpec (i : In) : Bool :=
  wantValid i && !capped i

def hintCtxSpec (i : In) : Bool :=
  hintValidSpec i && wantCtx i

def nextResetSpec (i : In) : Bool :=
  b1 i.clear_i || !b1 i.enable_i

def contestedAccept (i : In) : Bool :=
  !nextResetSpec i && b1 i.both_ready_i && b1 i.accept_i

def sameCtx (i : In) : Bool :=
  b1 i.accept_ctx_i == b1 i.streak_ctx_i

def nextLoad1Spec (i : In) : Bool :=
  contestedAccept i && !sameCtx i

def nextIncSpec (i : In) : Bool :=
  contestedAccept i && sameCtx i && !b1 i.streak_at_max_i

def nextStreakCtxSpec (i : In) : Bool :=
  if nextLoad1Spec i then b1 i.accept_ctx_i else b1 i.streak_ctx_i

def observe (i : In) : List (String × Val) :=
  [("hint_valid_o", Val.mk 1 (hintValidSpec i).toNat),
   ("hint_ctx_o", Val.mk 1 (hintCtxSpec i).toNat),
   ("next_streak_reset_o", Val.mk 1 (nextResetSpec i).toNat),
   ("next_streak_inc_o", Val.mk 1 (nextIncSpec i).toNat),
   ("next_streak_load1_o", Val.mk 1 (nextLoad1Spec i).toNat),
   ("next_streak_ctx_o", Val.mk 1 (nextStreakCtxSpec i).toNat)]

def spec : Design Unit In :=
  {name := "cu_v4_supply_arb_gate", renderIn,
   machine := {init := (), step := fun _ _ => (), out := fun _ => observe}}

theorem hint_independent_of_arb_obs (i j : In)
    (he : b1 i.enable_i = b1 j.enable_i)
    (hc : b1 i.clear_i = b1 j.clear_i)
    (h0 : b1 i.c0_behind_i = b1 j.c0_behind_i)
    (h1 : b1 i.c1_behind_i = b1 j.c1_behind_i)
    (hs : b1 i.streak_ctx_i = b1 j.streak_ctx_i)
    (hm : b1 i.streak_at_max_i = b1 j.streak_at_max_i) :
    hintValidSpec i = hintValidSpec j ∧ hintCtxSpec i = hintCtxSpec j := by
  simp [hintValidSpec, hintCtxSpec, wantValid, wantCtx, capped, he, hc, h0, h1, hs, hm]

theorem streak_cap_enforced (i : In)
    (hm : b1 i.streak_at_max_i = true)
    (hs : wantCtx i = b1 i.streak_ctx_i) :
    hintValidSpec i = false ∧ hintCtxSpec i = false := by
  simp [hintValidSpec, hintCtxSpec, capped, hm, hs]

theorem direction_flip_allowed_at_max (i : In)
    (he : b1 i.enable_i = true) (hc : b1 i.clear_i = false)
    (hdiff : b1 i.c0_behind_i ≠ b1 i.c1_behind_i)
    (hflip : wantCtx i ≠ b1 i.streak_ctx_i) :
    hintValidSpec i = true ∧ hintCtxSpec i = wantCtx i := by
  simp only [hintValidSpec, hintCtxSpec, wantValid, wantCtx, capped] at *
  cases hb0 : b1 i.c0_behind_i <;> cases hb1 : b1 i.c1_behind_i <;>
  cases hsc : b1 i.streak_ctx_i <;> cases hsm : b1 i.streak_at_max_i <;>
  simp_all

theorem contradiction_fails_neutral (i : In)
    (h0 : b1 i.c0_behind_i = true) (h1 : b1 i.c1_behind_i = true) :
    hintValidSpec i = false ∧ hintCtxSpec i = false := by
  simp [hintValidSpec, hintCtxSpec, wantValid, h0, h1]

theorem disabled_or_clear_neutral (i : In)
    (h : b1 i.enable_i = false ∨ b1 i.clear_i = true) :
    hintValidSpec i = false ∧ hintCtxSpec i = false ∧ nextResetSpec i = true ∧
    nextIncSpec i = false ∧ nextLoad1Spec i = false := by
  rcases h with h | h <;>
    simp [hintValidSpec, hintCtxSpec, wantValid, nextResetSpec, contestedAccept,
          nextIncSpec, nextLoad1Spec, h]

theorem streak_actions_mutually_exclusive (i : In) :
    (nextResetSpec i).toNat + (nextIncSpec i).toNat + (nextLoad1Spec i).toNat ≤ 1 := by
  simp only [nextResetSpec, nextIncSpec, nextLoad1Spec, contestedAccept, sameCtx]
  cases b1 i.enable_i <;> cases b1 i.clear_i <;> cases b1 i.both_ready_i <;>
  cases b1 i.accept_i <;> cases b1 i.accept_ctx_i <;> cases b1 i.streak_ctx_i <;>
  cases b1 i.streak_at_max_i <;> decide

theorem streak_max_holds_no_wrap (i : In)
    (he : b1 i.enable_i = true) (hc : b1 i.clear_i = false)
    (hm : b1 i.streak_at_max_i = true) (hs : b1 i.accept_ctx_i = b1 i.streak_ctx_i) :
    nextIncSpec i = false ∧ nextLoad1Spec i = false ∧ nextResetSpec i = false := by
  simp [nextIncSpec, nextLoad1Spec, nextResetSpec, contestedAccept, sameCtx, he, hc, hm, hs]

theorem uncontested_freezes_streak (i : In)
    (he : b1 i.enable_i = true) (hc : b1 i.clear_i = false)
    (hu : b1 i.accept_i = false ∨ b1 i.both_ready_i = false) :
    nextResetSpec i = false ∧ nextIncSpec i = false ∧ nextLoad1Spec i = false ∧
    nextStreakCtxSpec i = b1 i.streak_ctx_i := by
  rcases hu with hu | hu <;>
    simp [nextResetSpec, nextIncSpec, nextLoad1Spec, nextStreakCtxSpec, contestedAccept, he, hc, hu]

def flipBit (n : Nat) : Nat := if n % 2 = 1 then 0 else 1

def swapIn (i : In) : In :=
  { enable_i := i.enable_i
    both_ready_i := i.both_ready_i
    c0_behind_i := i.c1_behind_i
    c1_behind_i := i.c0_behind_i
    streak_ctx_i := flipBit i.streak_ctx_i
    streak_at_max_i := i.streak_at_max_i
    accept_i := i.accept_i
    accept_ctx_i := flipBit i.accept_ctx_i
    clear_i := i.clear_i }

private theorem b1_flip (n : Nat) : b1 (flipBit n) = !b1 n := by
  unfold b1 flipBit
  by_cases h : n % 2 = 1
  · simp [h]
  · simp [h]

private theorem ctx_symmetry_bool (en cl br c0 c1 sc sm ac ax : Bool) :
    (en && !cl && (c1 != c0) && !(sm && (c0 == !sc))) =
      (en && !cl && (c0 != c1) && !(sm && (c1 == sc))) ∧
    ((en && !cl && (c0 != c1) && !(sm && (c1 == sc))) = true →
      (en && !cl && (c1 != c0) && !(sm && (c0 == !sc)) && c0) =
        !(en && !cl && (c0 != c1) && !(sm && (c1 == sc)) && c1)) ∧
    True ∧
    (!(cl || !en) && br && ac && ((!ax) == !sc) && !sm) =
      (!(cl || !en) && br && ac && (ax == sc) && !sm) ∧
    (!(cl || !en) && br && ac && !((!ax) == !sc)) =
      (!(cl || !en) && br && ac && !(ax == sc)) ∧
    (if (!(cl || !en) && br && ac && !((!ax) == !sc)) then !ax else !sc) =
      !(if (!(cl || !en) && br && ac && !(ax == sc)) then ax else sc) := by
  cases en <;> cases cl <;> cases br <;> cases c0 <;> cases c1 <;>
  cases sc <;> cases sm <;> cases ac <;> cases ax <;> decide

theorem ctx_symmetry (i : In) :
    hintValidSpec (swapIn i) = hintValidSpec i ∧
    (hintValidSpec i = true → hintCtxSpec (swapIn i) = !hintCtxSpec i) ∧
    nextResetSpec (swapIn i) = nextResetSpec i ∧
    nextIncSpec (swapIn i) = nextIncSpec i ∧
    nextLoad1Spec (swapIn i) = nextLoad1Spec i ∧
    nextStreakCtxSpec (swapIn i) = !nextStreakCtxSpec i := by
  simp only [swapIn, hintValidSpec, hintCtxSpec, wantValid, wantCtx, capped,
             nextResetSpec, contestedAccept, sameCtx, nextLoad1Spec, nextIncSpec,
             nextStreakCtxSpec, b1_flip]
  exact ctx_symmetry_bool (b1 i.enable_i) (b1 i.clear_i) (b1 i.both_ready_i)
    (b1 i.c0_behind_i) (b1 i.c1_behind_i) (b1 i.streak_ctx_i)
    (b1 i.streak_at_max_i) (b1 i.accept_i) (b1 i.accept_ctx_i)

end SpecIR.Gen
