import Std

namespace V4Entry

-- V4-07 sequential table-stream, revocation, active_o/exec_ref non-leak, and entry model.
-- Complements the bit-exact LeanHardware import proof of cu_v4_entry_gate.sv.
-- Stateful cu_exec_tables.sv temporal import via v2lean is BLOCKED in LeanHardware;
-- this model captures its V4 streaming (36..1501 words), structural validation, unwired-cap
-- blocking, active_o gating, and CAM revocation contract.

structure Key where
  pid : BitVec 64
  version : BitVec 64
  packageHash : BitVec 256
  epoch : BitVec 64
  slotAddress : BitVec 64
  deriving DecidableEq

structure State where
  counted : Option Key := none
  words : Nat := 0
  expected : Nat := 0
  seen : Bool := false
  revoked : Bool := false
  fault : Bool := false
  structOk : Bool := false
  unwired : Bool := false

def sameIdentity (s : State) (cam : Option Key) : Prop :=
  cam.isSome ∧ s.counted = cam

def tableComplete (s : State) : Prop :=
  36 ≤ s.expected ∧ s.expected ≤ 1501 ∧ s.words = s.expected

def slotComplete (s : State) (cam : Option Key) : Prop :=
  sameIdentity s cam ∧ tableComplete s ∧ s.revoked = false ∧ s.fault = false

def slotSupported (s : State) (cam : Option Key) (exec : Bool) : Prop :=
  exec = true ∧ slotComplete s cam ∧ s.structOk = true ∧ s.unwired = false

-- Matches cu_exec_tables.sv g_v4_active_cam: active_o[cam] = supported_o[s],
-- preventing launch_ctl exec_ref deadlock when a completed table is invalid or unwired.
def activeCam (s : State) (cam : Option Key) (exec : Bool) : Prop :=
  slotSupported s cam exec

-- One accepted word for one physical slot under CN_CU_V4_EXEC (36..1501 words).
def fire (s : State) (index count : Nat) (validPrefix structAfter unwiredAfter : Bool) : State :=
  if s.counted.isSome && !s.revoked && !s.fault && (s.words == 0 || s.words < s.expected) then
    if validPrefix && index == s.words && 36 ≤ count && count ≤ 1501 &&
        (index == 0 || count == s.expected) then
      let nextWords := s.words + 1
      let done := nextWords == count
      { s with
        words := nextWords
        expected := count
        structOk := if done then structAfter else false
        unwired := if done then unwiredAfter else false }
    else
      { s with fault := true, structOk := false }
  else
    s

def observeCam (s : State) (live : Bool) : State :=
  { s with seen := s.seen || live, revoked := s.revoked || (s.seen && !live) }

def enter (s : State) (cam : Option Key)
    (exec transport kill progReady w1 frameGen bindingsSp : Bool) : Prop :=
  transport = false ∧ kill = false ∧ progReady = true ∧ w1 = true ∧
  frameGen = true ∧ bindingsSp = true ∧ slotSupported s cam exec

def legacyEnter (exec transport kill legacyEligible : Bool) : Prop :=
  transport = false ∧ kill = false ∧ exec = false ∧ legacyEligible = true

theorem guards {s : State} {cam : Option Key}
    {exec transport kill progReady w1 frameGen bindingsSp : Bool}
    (h : enter s cam exec transport kill progReady w1 frameGen bindingsSp) :
    exec = true ∧ transport = false ∧ kill = false ∧ progReady = true ∧
    w1 = true ∧ frameGen = true ∧ bindingsSp = true ∧
    s.counted = cam ∧ cam.isSome ∧
    36 ≤ s.expected ∧ s.expected ≤ 1501 ∧ s.words = s.expected ∧
    s.revoked = false ∧ s.fault = false ∧ s.structOk = true ∧ s.unwired = false := by
  rcases h with ⟨ht, hk, hp, hw, hg, hb, he, ⟨⟨hc, hid⟩, ⟨hlo, hhi, hcnt⟩, hrev, hflt⟩, hst, hunw⟩
  exact ⟨he, ht, hk, hp, hw, hg, hb, hid, hc, hlo, hhi, hcnt, hrev, hflt, hst, hunw⟩

theorem active_requires_supported {s : State} {cam : Option Key} {exec : Bool}
    (h : activeCam s cam exec) : slotSupported s cam exec := h

theorem prefix_waits (s : State) (index count : Nat) (cam : Option Key)
    (structAfter unwiredAfter : Bool) (exec : Bool)
    (h : s.words + 1 < count) (first : s.words = 0 ∨ count = s.expected) :
    ¬ slotSupported (fire s index count true structAfter unwiredAfter) cam exec := by
  intro sup
  have done := sup.2.1.2.1
  unfold tableComplete fire at done
  split at done
  · split at done <;> simp only at done <;> omega
  · omega

theorem unwired_blocks_entry_and_active {s : State} {cam : Option Key}
    {exec transport kill progReady w1 frameGen bindingsSp : Bool}
    (h : s.unwired = true) :
    ¬ enter s cam exec transport kill progReady w1 frameGen bindingsSp ∧
    ¬ activeCam s cam exec := by
  constructor
  · intro he
    have := he.2.2.2.2.2.2.2.2.2
    rw [h] at this
    contradiction
  · intro ha
    have := ha.2.2.2
    rw [h] at this
    contradiction

theorem bad_struct_blocks_entry_and_active {s : State} {cam : Option Key}
    {exec transport kill progReady w1 frameGen bindingsSp : Bool}
    (h : s.structOk = false) :
    ¬ enter s cam exec transport kill progReady w1 frameGen bindingsSp ∧
    ¬ activeCam s cam exec := by
  constructor
  · intro he
    have := he.2.2.2.2.2.2.2.2.1
    rw [h] at this
    contradiction
  · intro ha
    have := ha.2.2.1
    rw [h] at this
    contradiction

theorem cancel_blocks_entry {s : State} {cam : Option Key}
    {exec transport progReady w1 frameGen bindingsSp : Bool} :
    ¬ enter s cam exec transport true progReady w1 frameGen bindingsSp := by
  intro h
  have := h.2.1
  contradiction

theorem wrong_gen_blocks_entry {s : State} {cam : Option Key}
    {exec transport kill progReady w1 bindingsSp : Bool} :
    ¬ enter s cam exec transport kill progReady w1 false bindingsSp := by
  intro h
  have := h.2.2.2.2.1
  contradiction

theorem no_silent_legacy_downgrade {s : State} {cam : Option Key}
    {exec transport kill progReady w1 frameGen bindingsSp legacyEligible : Bool}
    (h : enter s cam exec transport kill progReady w1 frameGen bindingsSp) :
    ¬ legacyEnter exec transport kill legacyEligible := by
  intro hleg
  have he := h.2.2.2.2.2.2.1
  have hne := hleg.2.2.1
  rw [he] at hne
  contradiction

theorem revoked_forever (s : State) (live : Bool) (h : s.revoked = true) :
    (observeCam s live).revoked = true := by
  simp [observeCam, h]

theorem lost_ready (s : State) (cam : Option Key) (exec : Bool) (h : s.seen = true) :
    ¬ slotSupported (observeCam s false) cam exec ∧
    ¬ activeCam (observeCam s false) cam exec := by
  constructor <;> simp [slotSupported, activeCam, slotComplete, observeCam, h]

#print axioms guards
#print axioms prefix_waits
#print axioms unwired_blocks_entry_and_active
#print axioms bad_struct_blocks_entry_and_active
#print axioms cancel_blocks_entry
#print axioms wrong_gen_blocks_entry
#print axioms no_silent_legacy_downgrade
#print axioms revoked_forever
#print axioms lost_ready

end V4Entry
