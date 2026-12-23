/-
V4-24b (`PROVED_PROTOCOL_SPEC`): Abstract multi-cycle protocol model for the
composed V4 occupancy-aware supply arbiter (`cu_v4_supply_arb` + `ContextIssueArbiter`).

Formal boundary (Plan §9.2 & `.specify/memory/constitution.md`):
  - `V4-24a_supply_arb_gate` (`PROVED`): real production RTL leaf `cu_v4_supply_arb_gate.sv`
    checked via `v2lean` + `check_leaf.py` cold replay + 6/6 compilable RTL mutants.
  - `V4-24b_supply_arb_protocol` (`PROVED_PROTOCOL_SPEC`, THIS FILE): abstract multi-cycle
    protocol model proving bounded starvation freedom (<= 8 accepted issues, <= 2 after
    uncontested peer service at cap), streak-bound invariant (no 3-bit wrap), work conservation,
    balanced 1:1 round-robin equivalence, and exact `ctx0 <-> ctx1` symmetry. This file does
    NOT claim RTL-to-spec refinement of sequential `cu_v4_supply_arb.sv` or Chisel
    `ContextIssueArbiter`.
  - `V4-24c_whole_tile_four_mac_and_triple_lmd` (`BLOCKED`): sequential wrapper, Chisel
    arbiter, and whole-Tile convergence; backed by standalone Verilator TB + 6 mutants,
    ChiselSim unit test, elaborated COI non-interference, and live N=1..4 RTL hard gates.
-/
namespace V4SupplyArb

structure State where
  rr : Bool
  streak : Nat
  streakCtx : Bool
  deriving DecidableEq, Repr

structure Beat where
  enable : Bool
  clear : Bool
  ready0 : Bool
  ready1 : Bool
  c0Behind : Bool
  c1Behind : Bool
  accepted : Bool
  deriving DecidableEq, Repr

def initState : State := { rr := false, streak := 0, streakCtx := false }

def readyCtx (b : Beat) (c : Bool) : Bool :=
  if c then b.ready1 else b.ready0

def bothReady (b : Beat) : Bool := b.ready0 && b.ready1
def anyReady (b : Beat) : Bool := b.ready0 || b.ready1

-- Exact gate equations matching frozen `v4_supply_arb/FrozenSpec.lean`.
def wantValid (b : Beat) : Bool :=
  b.enable && !b.clear && (b.c0Behind != b.c1Behind)

def wantCtx (b : Beat) : Bool := b.c1Behind

def streakAtMax (s : State) : Bool := decide (s.streak = 7)

def capped (s : State) (b : Beat) : Bool :=
  streakAtMax s && (wantCtx b == s.streakCtx)

def hintValid (s : State) (b : Beat) : Bool :=
  wantValid b && !capped s b

def hintCtx (s : State) (b : Beat) : Bool :=
  hintValid s b && wantCtx b

-- ContextIssueArbiter selection: work-conserving, applies hint ONLY when bothReady.
def rrSel (s : State) (b : Beat) : Bool :=
  if readyCtx b s.rr then s.rr else !s.rr

def grantValid (b : Beat) : Bool := anyReady b

def grantIdx (s : State) (b : Beat) : Bool :=
  if bothReady b && hintValid s b then hintCtx s b else rrSel s b

def issueAccepted (b : Beat) : Bool := grantValid b && b.accepted

def nextReset (b : Beat) : Bool := b.clear || !b.enable

def contestedAccept (b : Beat) : Bool :=
  !nextReset b && bothReady b && issueAccepted b

def nextLoad1 (s : State) (b : Beat) : Bool :=
  contestedAccept b && (grantIdx s b != s.streakCtx)

def nextInc (s : State) (b : Beat) : Bool :=
  contestedAccept b && (grantIdx s b == s.streakCtx) && !streakAtMax s

def step (s : State) (b : Beat) : State :=
  let g := grantIdx s b
  let acc := issueAccepted b
  let rr' := if acc then !g else s.rr
  let (st', ctx') :=
    if nextReset b then (0, false)
    else if nextLoad1 s b then (1, g)
    else if nextInc s b then (s.streak + 1, s.streakCtx)
    else (s.streak, s.streakCtx)
  { rr := rr', streak := st', streakCtx := ctx' }

-- 1. Streak bound invariant (ZERO 3-bit wrap past 7 under any transition).
theorem streak_bound_invariant (s : State) (b : Beat) (h : s.streak ≤ 7) :
    (step s b).streak ≤ 7 := by
  unfold step
  by_cases hr : nextReset b = true
  · simp [hr]
  · simp only [hr, Bool.false_eq_true, ↓reduceIte]
    by_cases hl : nextLoad1 s b = true
    · simp [hl]
    · simp only [hl, Bool.false_eq_true, ↓reduceIte]
      by_cases hi : nextInc s b = true
      · simp only [hi, ↓reduceIte]
        have hne : s.streak ≠ 7 := by
          unfold nextInc streakAtMax at hi
          simp [Bool.and_eq_true] at hi
          exact hi.2
        omega
      · simp [hi, h]

-- 2. Work conservation: whenever either Context is ready, the granted Context IS ready.
theorem work_conserving (s : State) (b : Beat) (h : anyReady b = true) :
    grantValid b = true ∧ readyCtx b (grantIdx s b) = true := by
  refine ⟨h, ?_⟩
  unfold grantIdx rrSel bothReady readyCtx anyReady at *
  cases hr0 : b.ready0 <;> cases hr1 : b.ready1 <;> cases hrr : s.rr <;>
  cases hv : hintValid s b <;> cases hc : hintCtx s b <;> simp_all

-- 3. Balanced exact 1:1 round-robin equivalence when neither Context is behind.
theorem balanced_exact_rr (s : State) (b : Beat)
    (h0 : b.c0Behind = false) (h1 : b.c1Behind = false)
    (hbr : bothReady b = true) (hacc : b.accepted = true) :
    grantIdx s b = s.rr ∧ (step s b).rr = !s.rr := by
  have hhv : hintValid s b = false := by
    simp [hintValid, wantValid, h0, h1]
  have hr0 : b.ready0 = true := by
    unfold bothReady at hbr; simp [Bool.and_eq_true] at hbr; exact hbr.1
  have hr1 : b.ready1 = true := by
    unfold bothReady at hbr; simp [Bool.and_eq_true] at hbr; exact hbr.2
  have hg : grantIdx s b = s.rr := by
    unfold grantIdx rrSel readyCtx
    cases s.rr <;> simp [hhv, hr0, hr1]
  refine ⟨hg, ?_⟩
  unfold step issueAccepted grantValid anyReady
  simp [hg, hr0, hacc]

-- Helper: if target `c` is ready and beat is accepted, yet `c` did NOT win (`grantIdx = !c`),
-- then BOTH contexts were ready, `rr'` becomes `c`, `streakCtx'` becomes `!c`, and `streak'`
-- strictly advances (or stays at 7 if already capped with `streakCtx = !c`).
private theorem peer_win_progress (s : State) (b : Beat) (c : Bool)
    (hs : s.streak ≤ 7)
    (hen : b.enable = true) (hclr : b.clear = false)
    (hrc : readyCtx b c = true) (hacc : b.accepted = true)
    (hlose : grantIdx s b = !c) :
    let s' := step s b
    s'.rr = c ∧ s'.streakCtx = !c ∧ s'.streak ≤ 7 ∧
    (if s.streakCtx = !c then s'.streak = min 7 (s.streak + 1) else s'.streak = 1) := by
  have hbr : bothReady b = true := by
    have hany : anyReady b = true := by
      unfold readyCtx anyReady at *; cases c <;> simp_all
    have hwinr : readyCtx b (!c) = true := by
      have hw := (work_conserving s b hany).2
      rw [hlose] at hw; exact hw
    unfold bothReady readyCtx at *
    cases c <;> simp_all
  have hia : issueAccepted b = true := by
    unfold issueAccepted grantValid anyReady bothReady at *
    cases hr0 : b.ready0 <;> cases hr1 : b.ready1 <;> simp_all
  have hnr : nextReset b = false := by simp [nextReset, hen, hclr]
  have hca : contestedAccept b = true := by simp [contestedAccept, hnr, hbr, hia]
  have hrr' : (step s b).rr = c := by
    unfold step; simp [hia, hlose]
  have hle' : (step s b).streak ≤ 7 := streak_bound_invariant s b hs
  by_cases hsc : s.streakCtx = !c
  · have hnl : nextLoad1 s b = false := by simp [nextLoad1, hca, hlose, hsc]
    by_cases h7 : s.streak = 7
    · have hni : nextInc s b = false := by simp [nextInc, hca, hlose, hsc, streakAtMax, h7]
      refine ⟨hrr', ?_, hle', ?_⟩
      · unfold step; simp [hnr, hnl, hni, hsc]
      · unfold step; simp [hnr, hnl, hni, hsc, h7]
    · have hni : nextInc s b = true := by simp [nextInc, hca, hlose, hsc, streakAtMax, h7]
      refine ⟨hrr', ?_, hle', ?_⟩
      · unfold step; simp [hnr, hnl, hni, hsc]
      · unfold step; simp [hnr, hnl, hni, hsc]; omega
  · have hnl : nextLoad1 s b = true := by
      unfold nextLoad1; rw [hca, hlose]; cases c <;> cases hsx : s.streakCtx <;> simp_all
    refine ⟨hrr', ?_, hle', ?_⟩
    · unfold step; simp [hnr, hnl, hlose]
    · unfold step; simp [hnr, hnl, hsc]

-- Helper: when `s.streak = 7 ∧ s.streakCtx = !c ∧ s.rr = c`, peer `!c` CANNOT win a beat
-- where `c` is ready!
private theorem capped_forces_peer_win (s : State) (b : Beat) (c : Bool)
    (h7 : s.streak = 7) (hsc : s.streakCtx = !c) (hrr : s.rr = c)
    (hrc : readyCtx b c = true) :
    grantIdx s b = c := by
  have hrr_sel : rrSel s b = c := by
    unfold rrSel; simp [hrr, hrc]
  unfold grantIdx
  by_cases hcond : (bothReady b && hintValid s b) = true
  · simp only [hcond, ↓reduceIte]
    have hhv : hintValid s b = true := (Bool.and_eq_true _ _ ▸ hcond).2
    have hnc : capped s b = false := by
      have hhv' := hhv
      unfold hintValid at hhv'
      simp [Bool.and_eq_true] at hhv'
      exact hhv'.2
    unfold capped streakAtMax at hnc
    rw [h7, hsc] at hnc
    have hwc : wantCtx b = c := by
      cases hw : wantCtx b <;> cases c <;> simp_all
    unfold hintCtx
    rw [hhv, hwc]
    simp
  · simp [hcond, hrr_sel]

-- 4. Post-uncontested bounded recovery (`<= 2` contested accepted beats when peer is capped at 7
--    even if an uncontested beat by `c` just flipped `rr` to `!c`!).
theorem post_uncontested_bounded_2 (s : State) (b1 b2 : Beat) (c : Bool)
    (h7 : s.streak = 7) (hsc : s.streakCtx = !c) (hrr : s.rr = !c)
    (hen1 : b1.enable = true) (hclr1 : b1.clear = false)
    (hrc1 : readyCtx b1 c = true) (hacc1 : b1.accepted = true)
    (hrc2 : readyCtx b2 c = true) :
    grantIdx s b1 = c ∨ grantIdx (step s b1) b2 = c := by
  by_cases hg1 : grantIdx s b1 = c
  · exact Or.inl hg1
  · right
    have hlose : grantIdx s b1 = !c := by
      cases hg : grantIdx s b1 <;> cases c <;> simp_all
    have hp := peer_win_progress s b1 c (by omega) hen1 hclr1 hrc1 hacc1 hlose
    rcases hp with ⟨hrr', hsc', _, hst'⟩
    simp [hsc, h7] at hst'
    exact capped_forces_peer_win (step s b1) b2 c hst' hsc' hrr' hrc2

-- 5. Bounded starvation freedom (`<= 8` accepted issues from ANY reachable state `s.streak <= 7`,
--    over ANY 8-beat sequence with `enable = true ∧ clear = false`, arbitrary peer readiness /
--    interleaved uncontested beats, and arbitrary `c0Behind`/`c1Behind` direction flips!).
def winsInWindow : State → List Beat → Bool → Prop
  | _, [], _ => False
  | s, b :: bs, c => grantIdx s b = c ∨ winsInWindow (step s b) bs c

private theorem bounded_from_armed (k : Nat) (s : State) (bs : List Beat) (c : Bool)
    (hlen : bs.length = k)
    (hs : s.streak ≤ 7) (hrr : s.rr = c) (hsc : s.streakCtx = !c)
    (hk : 8 - s.streak ≤ k)
    (hall : ∀ b ∈ bs, b.enable = true ∧ b.clear = false ∧ readyCtx b c = true ∧ b.accepted = true) :
    winsInWindow s bs c := by
  induction k generalizing s bs with
  | zero => omega
  | succ k ih =>
    cases bs with
    | nil => simp at hlen
    | cons b rest =>
      have hb := hall b (by simp)
      rcases hb with ⟨hen, hclr, hrc, hacc⟩
      by_cases hwin : grantIdx s b = c
      · exact Or.inl hwin
      · right
        have hlt7 : s.streak < 7 := by
          by_cases h7 : s.streak = 7
          · exact False.elim (hwin (capped_forces_peer_win s b c h7 hsc hrr hrc))
          · omega
        have hlose : grantIdx s b = !c := by
          cases hg : grantIdx s b <;> cases c <;> simp_all
        have hp := peer_win_progress s b c hs hen hclr hrc hacc hlose
        rcases hp with ⟨hrr', hsc', hs', hst'⟩
        have hst_eq : (step s b).streak = s.streak + 1 := by
          simp [hsc] at hst'; omega
        apply ih (step s b) rest (by simpa using hlen) hs' hrr' hsc' (by omega)
        intro x hx
        exact hall x (by simp [hx])

theorem bounded_starvation_freedom_8 (s : State) (bs : List Beat) (c : Bool)
    (hs : s.streak ≤ 7) (hlen : bs.length = 8)
    (hall : ∀ b ∈ bs, b.enable = true ∧ b.clear = false ∧ readyCtx b c = true ∧ b.accepted = true) :
    winsInWindow s bs c := by
  cases bs with
  | nil => simp at hlen
  | cons b rest =>
    have hb := hall b (by simp)
    rcases hb with ⟨hen, hclr, hrc, hacc⟩
    by_cases hwin : grantIdx s b = c
    · exact Or.inl hwin
    · right
      have hlose : grantIdx s b = !c := by
        cases hg : grantIdx s b <;> cases c <;> simp_all
      have hp := peer_win_progress s b c hs hen hclr hrc hacc hlose
      rcases hp with ⟨hrr', hsc', hs', hst'⟩
      have hge1 : 1 ≤ (step s b).streak := by
        by_cases hEq : s.streakCtx = !c
        · simp [hEq] at hst'; omega
        · simp [hEq] at hst'; omega
      exact bounded_from_armed 7 (step s b) rest c (by simpa using hlen) hs' hrr' hsc' (by omega)
        (fun x hx => hall x (by simp [hx]))

-- 6. Exact `ctx0 <-> ctx1` protocol symmetry (including from reset `(0, false)` on contested beats).
def swapState (s : State) : State :=
  { rr := !s.rr, streak := s.streak, streakCtx := !s.streakCtx }

def swapBeat (b : Beat) : Beat :=
  { enable := b.enable
    clear := b.clear
    ready0 := b.ready1
    ready1 := b.ready0
    c0Behind := b.c1Behind
    c1Behind := b.c0Behind
    accepted := b.accepted }

theorem protocol_symmetry_grant (s : State) (b : Beat) :
    grantIdx (swapState s) (swapBeat b) = !grantIdx s b := by
  rcases s with ⟨rr, streak, streakCtx⟩
  rcases b with ⟨en, clr, r0, r1, c0, c1, acc⟩
  simp only [grantIdx, rrSel, readyCtx, bothReady, hintCtx, hintValid, wantValid, wantCtx,
             capped, streakAtMax, swapState, swapBeat]
  by_cases h7 : streak = 7 <;>
  cases rr <;> cases streakCtx <;> cases en <;> cases clr <;>
  cases r0 <;> cases r1 <;> cases c0 <;> cases c1 <;> simp [h7]

theorem protocol_symmetry_step (s : State) (b : Beat) (hnr : nextReset b = false) :
    step (swapState s) (swapBeat b) = swapState (step s b) := by
  have hg := protocol_symmetry_grant s b
  have hnr' : nextReset (swapBeat b) = false := by
    unfold nextReset swapBeat at *; exact hnr
  have hbr : bothReady (swapBeat b) = bothReady b := by
    unfold bothReady swapBeat; cases b.ready0 <;> cases b.ready1 <;> rfl
  have hia : issueAccepted (swapBeat b) = issueAccepted b := by
    unfold issueAccepted grantValid anyReady swapBeat
    cases b.ready0 <;> cases b.ready1 <;> cases b.accepted <;> rfl
  have hca : contestedAccept (swapBeat b) = contestedAccept b := by
    unfold contestedAccept; rw [hnr, hnr', hbr, hia]
  have hnl : nextLoad1 (swapState s) (swapBeat b) = nextLoad1 s b := by
    unfold nextLoad1; rw [hca, hg]; unfold swapState; simp
  have hni : nextInc (swapState s) (swapBeat b) = nextInc s b := by
    unfold nextInc streakAtMax; rw [hca, hg]; unfold swapState
    cases grantIdx s b <;> cases s.streakCtx <;> simp
  unfold step
  rw [hnr, hnr', hnl, hni, hg, hia]
  unfold swapState
  by_cases h1 : nextLoad1 s b = true
  · simp [h1]; cases issueAccepted b <;> simp
  · by_cases h2 : nextInc s b = true
    · simp [h1, h2]; cases issueAccepted b <;> simp
    · simp [h1, h2]; cases issueAccepted b <;> simp

-- Reset symmetry: from `initState = (rr=0, streak=0, streakCtx=0)`, a contested win by
-- `ctx 0` and a contested win by `ctx 1` produce symmetric `(streak=1, streakCtx=c, rr=!c)`.
theorem reset_first_win_symmetry (b0 b1 : Beat)
    (hen0 : b0.enable = true) (hclr0 : b0.clear = false)
    (hbr0 : bothReady b0 = true) (hacc0 : b0.accepted = true)
    (hg0 : grantIdx initState b0 = false)
    (hen1 : b1.enable = true) (hclr1 : b1.clear = false)
    (hbr1 : bothReady b1 = true) (hacc1 : b1.accepted = true)
    (hg1 : grantIdx initState b1 = true) :
    step initState b1 = swapState (step initState b0) := by
  have hia0 : issueAccepted b0 = true := by
    unfold issueAccepted grantValid anyReady bothReady at *
    cases hr0 : b0.ready0 <;> cases hr1 : b0.ready1 <;> simp_all
  have hia1 : issueAccepted b1 = true := by
    unfold issueAccepted grantValid anyReady bothReady at *
    cases hr0 : b1.ready0 <;> cases hr1 : b1.ready1 <;> simp_all
  have hnr0 : nextReset b0 = false := by simp [nextReset, hen0, hclr0]
  have hnr1 : nextReset b1 = false := by simp [nextReset, hen1, hclr1]
  have hca0 : contestedAccept b0 = true := by simp [contestedAccept, hnr0, hbr0, hia0]
  have hca1 : contestedAccept b1 = true := by simp [contestedAccept, hnr1, hbr1, hia1]
  have hnl0 : nextLoad1 initState b0 = false := by
    unfold nextLoad1; rw [hca0, hg0]; simp [initState]
  have hni0 : nextInc initState b0 = true := by
    unfold nextInc streakAtMax; rw [hca0, hg0]; simp [initState]
  have hnl1 : nextLoad1 initState b1 = true := by
    unfold nextLoad1; rw [hca1, hg1]; simp [initState]
  unfold step swapState
  rw [hnr0, hnr1, hnl0, hni0, hnl1, hg0, hg1, hia0, hia1]
  simp [initState]

end V4SupplyArb
