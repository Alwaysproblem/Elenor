import Std

namespace R5Entry

-- Inputs to the table stream are already authenticated against the ordered pair of
-- Loader commitments. No digest verification is assumed of the word RAM. A CAM
-- lookup supplies a full identity only if it is valid, resident and READY.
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

def sameIdentity (s : State) (cam : Option Key) : Prop := cam.isSome ∧ s.counted = cam

def complete (s : State) : Prop := 0 < s.expected ∧ s.words = s.expected

def eligible (s : State) (cam : Option Key) : Prop :=
  sameIdentity s cam ∧ complete s ∧ s.revoked = false ∧ s.fault = false

-- One accepted word for one physical slot. The header/count formula and row
-- legality are separate checks; neither a declared length nor ready alone commits.
def fire (s : State) (index count : Nat) (validPrefix : Bool) : State :=
  if s.counted.isSome && !s.revoked && !s.fault && (s.words == 0 || s.words < s.expected) then
    if validPrefix && index == s.words && 32 ≤ count && count ≤ 1191 &&
        (index == 0 || count == s.expected) then
      { s with words := s.words + 1, expected := count }
    else { s with fault := true }
  else s

def observeCam (s : State) (live : Bool) : State :=
  { s with seen := s.seen || live, revoked := s.revoked || (s.seen && !live) }

-- The CU branch is independent of mover readiness; W1 is a matching committed
-- ticket, not a candidate or pending grant. Setup is the checked Frame, matching
-- generation, descriptor set and stack bound. Kill includes invalidate and reset.
def enter (s : State) (cam : Option Key) (exec w1 setup kill : Bool) : Prop :=
  exec = true ∧ kill = false ∧ w1 = true ∧ setup = true ∧ eligible s cam

theorem guards {s : State} {cam : Option Key} {exec w1 setup kill : Bool}
    (h : enter s cam exec w1 setup kill) :
    s.counted = cam ∧ cam.isSome ∧ s.words = s.expected ∧ 0 < s.words ∧
    w1 = true ∧ setup = true ∧ kill = false := by
  rcases h with ⟨_, hk, hw, hs, ⟨hc, he⟩, ⟨hp, hn⟩, _, _⟩
  exact ⟨he, hc, hn, by omega, hw, hs, hk⟩

theorem prefix_waits (s : State) (index count : Nat) (cam : Option Key)
    (h : s.words + 1 < count) (first : s.words = 0 ∨ count = s.expected) :
    ¬ eligible (fire s index count true) cam := by
  intro auth
  have done := auth.2.1
  unfold complete fire at done
  split at done
  · split at done <;> simp only at done <;> omega
  · omega

theorem revoked_forever (s : State) (live : Bool) (h : s.revoked = true) :
    (observeCam s live).revoked = true := by simp [observeCam, h]

theorem lost_ready (s : State) (cam : Option Key) (h : s.seen = true) :
    ¬ eligible (observeCam s false) cam := by simp [eligible, observeCam, h]

end R5Entry
