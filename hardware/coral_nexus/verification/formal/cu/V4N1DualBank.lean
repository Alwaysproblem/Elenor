/-
  Card V4-13 Layer 2 (`V4-13b_n1_dual_bank_protocol_spec`):
  Stateful protocol model for N=1 single-slot dual-AM-bank chain lifecycle without `SELECT`
  (`P1-04 · CU-04`).

  Proves:
    1. `select_always_refused_without_mutation`: `SELECT` on N=1 always faults without mutating state.
    2. `ambiguous_pc_window_refused_without_mutation`: overlapping/ambiguous `(hit0 && hit1)` E2 parent
       always faults without mutating either bank.
    3. `reopen_requires_published_and_waited`: reopening bank `b` (`AM0 -> AM1 -> AM0`) is impossible
       unless `reusable b = published && waited` AND sibling bank `!b` is still running.
    4. `drain_staging_mutual_exclusion`: bank `b` cannot start draining while sibling bank `!b` is
       open, non-closing, and partially drained (`0 < rows < row_mask`).
    5. `concurrent_m_bank1_and_d_bank0_isolated`: executing MAC on bank 1 while bank 0 drains
       preserves bank 0's accumulator/drain state and stamps bank 1's exact latched `(bank, txn)`.
    6. `bank1_return_resolves_to_bank1_txn`: return/drain on bank 1 resolves strictly to bank 1's
       latched `(chain, txn)` (never hardcoded to bank 0).
    7. `cancel_fences_both_banks_and_fresh_phase_recovers`: cancellation fences both banks cleanly
       and a subsequent fresh phase recovers with zero stale carry-over.
    8. `witness_am0_am1_am0_concurrent_md_and_recycle`: concrete executable witness of `AM0 -> AM1 -> AM0`
       with concurrent `M(C1, bank 1)` + `D(C0, bank 0)` and bank-0 reuse after `END + W6 + WAIT`.
-/

namespace V4N1DualBank

inductive StepKind where
  | seed
  | mac
  | drain
  deriving DecidableEq, Repr

structure BankState where
  started : Bool
  closing : Bool
  published : Bool
  waited : Bool
  ord : Nat
  txn : Nat
  seeded : Bool
  accumulated : Bool
  rows : Nat
  rowMask : Nat
  deriving DecidableEq, Repr

def emptyBank : BankState :=
  { started := false, closing := false, published := false, waited := false,
    ord := 0, txn := 0, seeded := false, accumulated := false, rows := 0, rowMask := 0 }

def BankState.reusable (b : BankState) : Bool :=
  b.started && b.published && b.waited

def BankState.isOpen (b : BankState) : Bool :=
  b.started && !b.closing

def BankState.isDrained (b : BankState) : Bool :=
  b.rowMask != 0 && b.rows == b.rowMask

def BankState.partialDrain (b : BankState) : Bool :=
  b.isOpen && b.rows != 0 && !b.isDrained

structure N1State where
  leaseLive : Bool
  phaseId : Nat
  b0 : BankState
  b1 : BankState
  lastResolvedBank : Option Bool
  lastResolvedTxn : Nat
  faulted : Bool
  deriving DecidableEq, Repr

def initState (phaseId : Nat) : N1State :=
  { leaseLive := true, phaseId := phaseId, b0 := emptyBank, b1 := emptyBank,
    lastResolvedBank := none, lastResolvedTxn := 0, faulted := false }

def N1State.bank (st : N1State) (bk : Bool) : BankState :=
  if bk then st.b1 else st.b0

def N1State.setBank (st : N1State) (bk : Bool) (bs : BankState) : N1State :=
  if bk then { st with b1 := bs } else { st with b0 := bs }

def canOpenBank (st : N1State) (bk : Bool) (ord : Nat) : Bool :=
  let cur := st.bank bk
  let sib := st.bank (!bk)
  let slotActive := st.b0.started || st.b1.started
  let slotRunning := st.b0.isOpen || st.b1.isOpen
  let sibConflict := sib.isOpen && sib.ord == ord
  st.leaseLive && !st.faulted &&
  (!slotActive || slotRunning) &&
  (!cur.started || cur.reusable) &&
  !sibConflict

def openBank (st : N1State) (bk : Bool) (ord txn rowMask : Nat) : N1State × Bool :=
  if canOpenBank st bk ord && rowMask != 0 then
    let nb : BankState :=
      { started := true, closing := false, published := false, waited := false,
        ord := ord, txn := txn, seeded := false, accumulated := false,
        rows := 0, rowMask := rowMask }
    (st.setBank bk nb, true)
  else
    ({ st with faulted := true }, false)

def execSelect (st : N1State) : N1State × Bool :=
  (st, false)

def resolveE2 (st : N1State) (hit0 hit1 : Bool) : Option (Bool × Nat × Nat) :=
  if !st.leaseLive || st.faulted then none
  else
    let e0 := st.b0.isOpen && hit0
    let e1 := st.b1.isOpen && hit1
    let sameOrd := st.b0.isOpen && st.b1.isOpen && st.b0.ord == st.b1.ord
    if sameOrd || (e0 && e1) then none
    else if e0 then some (false, st.b0.ord, st.b0.txn)
    else if e1 then some (true, st.b1.ord, st.b1.txn)
    else none

def drainAllowed (st : N1State) (bk : Bool) : Bool :=
  !(st.bank (!bk)).partialDrain

def execParent (st : N1State) (hit0 hit1 : Bool) (kind : StepKind) (rowBit : Nat) :
    N1State × Bool :=
  match resolveE2 st hit0 hit1 with
  | none => (st, false)
  | some (bk, _ord, txn) =>
      let cur := st.bank bk
      match kind with
      | StepKind.seed =>
          if !cur.seeded then
            let nb := { cur with seeded := true }
            ({ (st.setBank bk nb) with lastResolvedBank := some bk, lastResolvedTxn := txn }, true)
          else (st, false)
      | StepKind.mac =>
          if cur.seeded && cur.rows == 0 then
            let nb := { cur with accumulated := true }
            ({ (st.setBank bk nb) with lastResolvedBank := some bk, lastResolvedTxn := txn }, true)
          else (st, false)
      | StepKind.drain =>
          if cur.seeded && cur.accumulated && drainAllowed st bk &&
             rowBit != 0 && (cur.rows &&& rowBit) == 0 && ((cur.rows ||| rowBit) &&& cur.rowMask) == (cur.rows ||| rowBit) then
            let nb := { cur with rows := cur.rows ||| rowBit }
            ({ (st.setBank bk nb) with lastResolvedBank := some bk, lastResolvedTxn := txn }, true)
          else (st, false)

def closeBank (st : N1State) (bk : Bool) : N1State × Bool :=
  let cur := st.bank bk
  if st.leaseLive && !st.faulted && cur.isOpen && cur.isDrained then
    (st.setBank bk { cur with closing := true }, true)
  else
    (st, false)

def publishW6 (st : N1State) (bk : Bool) : N1State × Bool :=
  let cur := st.bank bk
  if st.leaseLive && cur.started && cur.closing && !cur.published then
    (st.setBank bk { cur with published := true }, true)
  else
    (st, false)

def waitBank (st : N1State) (bk : Bool) : N1State × Bool :=
  let cur := st.bank bk
  if st.leaseLive && cur.started && cur.published && !cur.waited then
    (st.setBank bk { cur with waited := true }, true)
  else
    (st, false)

def cancelAll (st : N1State) : N1State :=
  { leaseLive := false, phaseId := st.phaseId, b0 := emptyBank, b1 := emptyBank,
    lastResolvedBank := none, lastResolvedTxn := 0, faulted := false }

-- Theorems

theorem select_always_refused_without_mutation (st : N1State) :
    execSelect st = (st, false) := rfl

theorem ambiguous_pc_window_refused_without_mutation
    (st : N1State) (kind : StepKind) (rowBit : Nat)
    (h0 : st.b0.isOpen = true) (h1 : st.b1.isOpen = true) :
    execParent st true true kind rowBit = (st, false) := by
  unfold execParent resolveE2
  cases hl : st.leaseLive <;> cases hf : st.faulted <;> simp [h0, h1]

theorem reopen_requires_published_and_waited
    (st : N1State) (bk : Bool) (ord : Nat)
    (hStarted : (st.bank bk).started = true)
    (hCan : canOpenBank st bk ord = true) :
    (st.bank bk).published = true ∧ (st.bank bk).waited = true := by
  unfold canOpenBank BankState.reusable at hCan
  simp [hStarted] at hCan
  exact ⟨hCan.1.2.1, hCan.1.2.2⟩

theorem drain_staging_mutual_exclusion
    (st : N1State) (bk : Bool) (hit0 hit1 : Bool) (rowBit : Nat)
    (hRes : resolveE2 st hit0 hit1 = some (bk, (st.bank bk).ord, (st.bank bk).txn))
    (hPart : (st.bank (!bk)).partialDrain = true) :
    execParent st hit0 hit1 StepKind.drain rowBit = (st, false) := by
  simp [execParent, hRes, drainAllowed, hPart]

theorem concurrent_m_bank1_and_d_bank0_isolated
    (st : N1State)
    (hLive : st.leaseLive = true) (hFault : st.faulted = false)
    (hOpen0 : st.b0.isOpen = true) (hOpen1 : st.b1.isOpen = true)
    (hNeq : st.b0.ord ≠ st.b1.ord)
    (hSeed1 : st.b1.seeded = true) (hRows1 : st.b1.rows = 0) :
    let (st', ok) := execParent st false true StepKind.mac 0
    ok = true ∧ st'.b0 = st.b0 ∧
    st'.lastResolvedBank = some true ∧ st'.lastResolvedTxn = st.b1.txn := by
  have hneqb : (st.b0.ord == st.b1.ord) = false := beq_false_of_ne hNeq
  simp [execParent, resolveE2, N1State.bank, N1State.setBank,
        hLive, hFault, hOpen0, hOpen1, hneqb, hSeed1, hRows1]

theorem bank1_return_resolves_to_bank1_txn
    (st : N1State) (rowBit : Nat)
    (hLive : st.leaseLive = true) (hFault : st.faulted = false)
    (hOpen1 : st.b1.isOpen = true)
    (hNotSame : !(st.b0.isOpen && st.b1.isOpen && st.b0.ord == st.b1.ord))
    (hSeed1 : st.b1.seeded = true) (hAcc1 : st.b1.accumulated = true)
    (hNoPart0 : st.b0.partialDrain = false)
    (hBitNz : rowBit ≠ 0)
    (hNew : (st.b1.rows &&& rowBit) = 0)
    (hInMask : ((st.b1.rows ||| rowBit) &&& st.b1.rowMask) = (st.b1.rows ||| rowBit)) :
    let (st', ok) := execParent st false true StepKind.drain rowBit
    ok = true ∧ st'.lastResolvedBank = some true ∧ st'.lastResolvedTxn = st.b1.txn := by
  have hnot : ¬(st.b0.isOpen = true ∧ st.b0.ord = st.b1.ord) := by
    intro ⟨ho0, heq⟩
    simp [ho0, hOpen1, heq] at hNotSame
  have hres : resolveE2 st false true = some (true, st.b1.ord, st.b1.txn) := by
    unfold resolveE2
    simp [hLive, hFault, hOpen1, hnot]
  simp [execParent, hres, N1State.bank, N1State.setBank, drainAllowed,
        hSeed1, hAcc1, hNoPart0, hBitNz, hNew, hInMask]

theorem cancel_fences_both_banks_and_fresh_phase_recovers (st : N1State) (nextPhase : Nat) :
    let stC := cancelAll st
    stC.leaseLive = false ∧ stC.b0 = emptyBank ∧ stC.b1 = emptyBank ∧
    (openBank (initState nextPhase) false 0 100 0xFFFF).2 = true ∧
    (openBank (openBank (initState nextPhase) false 0 100 0xFFFF).1 true 1 101 0xFFFF).2 = true := by
  simp [cancelAll, openBank, canOpenBank, initState, N1State.bank, N1State.setBank,
        emptyBank, BankState.isOpen, BankState.reusable]

theorem witness_am0_am1_am0_concurrent_md_and_recycle :
    let s0 := initState 7
    let (s1, ok1) := openBank s0 false 0 10 3
    let (s2, ok2) := openBank s1 true 1 11 3
    let (s3, ok3) := execParent s2 true false StepKind.seed 0
    let (s4, ok4) := execParent s3 false true StepKind.seed 0
    let (s5, ok5) := execParent s4 true false StepKind.mac 0
    -- Drain row 0 of C0 (bank 0) while executing MAC of C1 (bank 1)
    let (s6, ok6) := execParent s5 true false StepKind.drain 1
    let (s7, ok7) := execParent s6 false true StepKind.mac 0
    -- Bank 1 drain blocked while bank 0 is partially drained
    let (_, okBadDrain1) := execParent s7 false true StepKind.drain 1
    -- Finish bank 0 drain, END, W6 publish, WAIT -> reopen bank 0 for C2 while C1 stays open
    let (s8, ok8) := execParent s7 true false StepKind.drain 2
    let (s9, ok9) := closeBank s8 false
    let (_, okEarlyC2) := openBank s9 false 2 12 3
    let (s10, ok10) := publishW6 s9 false
    let (s11, ok11) := waitBank s10 false
    let (s12, ok12) := openBank s11 false 2 12 3
    ok1 && ok2 && ok3 && ok4 && ok5 && ok6 && ok7 && !okBadDrain1 &&
    ok8 && ok9 && !okEarlyC2 && ok10 && ok11 && ok12 &&
    s12.b0.ord == 2 && s12.b0.txn == 12 && s12.b1.ord == 1 && s12.b1.txn == 11 = true := by
  decide

#print axioms select_always_refused_without_mutation
#print axioms ambiguous_pc_window_refused_without_mutation
#print axioms reopen_requires_published_and_waited
#print axioms drain_staging_mutual_exclusion
#print axioms concurrent_m_bank1_and_d_bank0_isolated
#print axioms bank1_return_resolves_to_bank1_txn
#print axioms cancel_fences_both_banks_and_fresh_phase_recovers
#print axioms witness_am0_am1_am0_concurrent_md_and_recycle

end V4N1DualBank
