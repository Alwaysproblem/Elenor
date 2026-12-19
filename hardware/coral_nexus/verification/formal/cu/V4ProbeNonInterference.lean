/-!
V4-08c: Protocol / Bounded-Capture Specification Model (`PROVED_PROTOCOL_SPEC`).

HONESTY SCOPE NOTE:
This file proves properties of the §6 read-only observation protocol and
32-bit saturating bounded-capture state machine (matching `cn_v4_probe.inc`).
It is a protocol/bounded-capture specification model ONLY — it is NOT a
whole-Tile sequential RTL equivalence proof (which is classified `BLOCKED`).
RTL leaf equivalence is proved separately in `v4_probe/` (`V4-08a_probe_pack_leaf`)
and elaborated netlist zero-fanout is verified in `check_v4_probe_coi.py`
(`V4-08b_rtl_probe_coi`).
-/

namespace V4ProbeNonInterference

def maxEdge32 : Nat := 4294967295  -- 2^32 - 1 (at_max_accepted)
def ceilEdge32 : Nat := 4294967296 -- 2^32

structure StreamBounds where
  maxEdges : Nat
  maxRecords : Nat
  maxRowBytes : Nat
  maxTotalBytes : Nat
  deriving Repr, DecidableEq

structure StreamState where
  bounds : StreamBounds
  count : Nat
  remainingBytes : Nat
  overflow : Bool
  ioError : Bool
  deriving Repr, DecidableEq

structure Trailer where
  complete : Bool
  overflow : Bool
  records : Nat
  firstEdge : Nat
  lastEdge : Nat
  deriving Repr, DecidableEq

def StreamState.init (b : StreamBounds) : StreamState :=
  { bounds := b, count := 0, remainingBytes := b.maxTotalBytes, overflow := false, ioError := false }

def edgeOpen (s : StreamState) (edge rows : Nat) : Bool :=
  !s.ioError && !s.overflow &&
  decide (edge ≤ maxEdge32) && decide (edge < s.bounds.maxEdges) &&
  decide (s.count ≤ s.bounds.maxRecords) && decide (rows ≤ s.bounds.maxRecords - s.count)

def writeRow (s : StreamState) (edge rowBytes : Nat) (ioOk : Bool) : StreamState :=
  if s.ioError || s.overflow then s
  else if !edgeOpen s edge 1 || rowBytes > s.bounds.maxRowBytes || rowBytes > s.remainingBytes then
    { s with overflow := true }
  else if !ioOk then
    { s with ioError := true }
  else
    { s with count := s.count + 1, remainingBytes := s.remainingBytes - rowBytes }

def finishStream (s : StreamState) (lastEdge : Nat) : Trailer :=
  let edgeOverflow : Bool := decide (lastEdge > maxEdge32) || decide (lastEdge ≥ s.bounds.maxEdges)
  let ov : Bool := s.overflow || edgeOverflow
  let comp : Bool := !ov && !s.ioError
  { complete := comp
    overflow := ov || s.ioError
    records := s.count
    firstEdge := if lastEdge > 0 then 1 else 0
    lastEdge := lastEdge }

-- Five independent §6 streams paired with an arbitrary DUT transition system.
structure ProbeBank where
  enabled : Bool
  streams : Fin 5 → StreamState

structure CombinedState (Dut : Type) where
  dut : Dut
  probes : ProbeBank

structure TickInput (Inp : Type) where
  dutInp : Inp
  edge : Nat
  rowBytes : Fin 5 → Option Nat
  ioOk : Fin 5 → Bool

def stepStream (s : StreamState) (edge : Nat) (row : Option Nat) (ioOk : Bool) : StreamState :=
  match row with
  | none => s
  | some nb => writeRow s edge nb ioOk

def stepCombined {Dut Inp : Type} (dutStep : Dut → Inp → Dut)
    (st : CombinedState Dut) (ti : TickInput Inp) : CombinedState Dut :=
  { dut := dutStep st.dut ti.dutInp
    probes :=
      if !st.probes.enabled then st.probes
      else
        { enabled := true
          streams := fun i => stepStream (st.probes.streams i) ti.edge (ti.rowBytes i) (ti.ioOk i) } }

def runTrace {Dut Inp : Type} (dutStep : Dut → Inp → Dut)
    (st : CombinedState Dut) : List (TickInput Inp) → CombinedState Dut
  | [] => st
  | ti :: rest => runTrace dutStep (stepCombined dutStep st ti) rest

-- Theorem 1: Non-interference — normal vs passive (or overflowing/failed probe)
-- yields identical DUT state at every step of every input trace.
theorem probe_non_interference {Dut Inp : Type} (dutStep : Dut → Inp → Dut)
    (d : Dut) (pNormal pPassive : ProbeBank) (trace : List (TickInput Inp)) :
    (runTrace dutStep ⟨d, pNormal⟩ trace).dut = (runTrace dutStep ⟨d, pPassive⟩ trace).dut := by
  induction trace generalizing d pNormal pPassive with
  | nil => rfl
  | cons ti rest ih =>
    simp only [runTrace, stepCombined]
    exact ih (dutStep d ti.dutInp) _ _

-- Theorem 2: Per-stream isolation — mutating or overflowing stream i never
-- perturbs stream j ≠ i across any tick.
theorem stream_isolation {Dut Inp : Type} (dutStep : Dut → Inp → Dut)
    (d : Dut) (p1 p2 : ProbeBank) (j : Fin 5) (ti : TickInput Inp)
    (he : p1.enabled = p2.enabled) (hj : p1.streams j = p2.streams j) :
    (stepCombined dutStep ⟨d, p1⟩ ti).probes.streams j =
    (stepCombined dutStep ⟨d, p2⟩ ti).probes.streams j := by
  simp only [stepCombined, he]
  cases h : p2.enabled <;> simp [hj]

-- Theorem 3: Exact 32-bit saturating edge ceiling (2^32 - 1 accepted iff max_edges >= 2^32;
-- 2^32 always rejected; 2^32 - 1 rejected when max_edges = 2^32 - 1).
theorem edge_ceiling_32bit_accept (s : StreamState)
    (hio : s.ioError = false) (hov : s.overflow = false)
    (hcap : s.bounds.maxEdges ≥ ceilEdge32) (hrec : s.count + 1 ≤ s.bounds.maxRecords) :
    edgeOpen s maxEdge32 1 = true := by
  unfold edgeOpen maxEdge32 ceilEdge32 at *
  simp [hio, hov]
  omega

theorem edge_ceiling_32bit_reject_ceil (s : StreamState) (rows : Nat) :
    edgeOpen s ceilEdge32 rows = false := by
  unfold edgeOpen maxEdge32 ceilEdge32
  simp

theorem edge_ceiling_32bit_reject_exact_bound (s : StreamState) (rows : Nat)
    (hcap : s.bounds.maxEdges = maxEdge32) :
    edgeOpen s maxEdge32 rows = false := by
  unfold edgeOpen maxEdge32 at *
  simp [hcap]

-- Theorem 4: Zero silent truncation — once overflow or ioError occurs,
-- finishStream ALWAYS emits complete = false and overflow = true.
theorem overflow_never_complete (s : StreamState) (lastEdge : Nat)
    (hfail : s.overflow = true ∨ s.ioError = true) :
    (finishStream s lastEdge).complete = false ∧ (finishStream s lastEdge).overflow = true := by
  unfold finishStream
  rcases hfail with hov | hio
  · simp [hov]
  · simp [hio]

theorem writeRow_overflow_latches (s : StreamState) (edge rowBytes : Nat) (ioOk : Bool)
    (hfail : rowBytes > s.bounds.maxRowBytes ∨ rowBytes > s.remainingBytes)
    (hio : s.ioError = false) :
    (writeRow s edge rowBytes ioOk).overflow = true := by
  unfold writeRow
  by_cases hov : s.overflow = true
  · simp [hio, hov]
  · have hcond : (!edgeOpen s edge 1 || decide (rowBytes > s.bounds.maxRowBytes) ||
                  decide (rowBytes > s.remainingBytes)) = true := by
      rcases hfail with h1 | h2
      · simp [h1]
      · simp [h2]
    simp [hio, hov, hcond]

-- Theorem 5: Legal-zero stream completes cleanly when bounds hold.
theorem legal_zero_complete (b : StreamBounds) (lastEdge : Nat)
    (hle32 : lastEdge ≤ maxEdge32) (hlt : lastEdge < b.maxEdges) :
    let tr := finishStream (StreamState.init b) lastEdge
    tr.complete = true ∧ tr.overflow = false ∧ tr.records = 0 := by
  unfold finishStream StreamState.init maxEdge32 at *
  have h1 : ¬ (lastEdge > 4294967295) := by omega
  have h2 : ¬ (lastEdge ≥ b.maxEdges) := by omega
  simp [h1, h2]

end V4ProbeNonInterference
