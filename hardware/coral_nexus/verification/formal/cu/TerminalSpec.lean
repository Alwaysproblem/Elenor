import R5Spec

/- T035 logical accounting. Full keys belong to accepted actions, not to
   the code that samples a completion bus. A return selected by the physical
   (source, tag) index must still resolve to this immutable record. Task
   credits are kept separately, one per Context. Reset requires link and
   MFE quiescence and is not a cancellation step in this machine. -/
namespace CU.Terminal

inductive Kind where | move | phase | chain deriving DecidableEq

structure Key where
  owner : BitVec 512
  kind : Kind
  slot : Fin 32
  incarnation : CU.R5.Word
  frame : CU.R5.Word
  deriving DecidableEq

structure Record where
  key : Key
  tag : BitVec 32
  killed : Bool := false
  stored : Option Bool := none
  deriving DecidableEq

inductive Event where
  | reserve (key : Key) (tag : BitVec 32)
  | cancel (owner : BitVec 512)
  | apply (key : Key) (tag : BitVec 32) (success : Bool)
  | consume (key : Key)
  | stall

-- A rising edge can be linearized as matched events. A direct WAIT may
-- consume a just-applied token; the budget never counts it as free early.
-- A consume here is a confirmed WAIT release or cancellation disposal,
-- never the initial indication of a fault or timeout.
def change (e : Event) (r : Record) : Option Record :=
  match e with
  | .cancel o => if r.key.owner = o then some { r with killed := true } else some r
  | .apply k t ok =>
    if r.key = k ∧ r.tag = t ∧ r.stored = none then
      some { r with stored := some (ok && !r.killed) }
    else some r
  | .consume k => if r.key = k ∧ r.stored.isSome then none else some r
  | _ => some r

def step (n : Nat) (s : List Record) (e : Event) : List Record :=
  match e with
  | .reserve k t =>
    if s.length < 2*n + 6 ∧ ∀ r ∈ s, r.key ≠ k ∧ r.tag ≠ t then
      { key := k, tag := t } :: s
    else s
  | _ => s.filterMap (change e)

def reserved (s : List Record) := s.countP (fun r => r.stored.isNone)
def occupied (s : List Record) := s.countP (fun r => r.stored.isSome)

inductive Reach (n : Nat) : List Record → Prop where
  | reset : Reach n []
  | next {s} (e : Event) : Reach n s → Reach n (step n s e)

-- Count the final transport ID as one assignment, then close admission.
def nextTag (v : BitVec 32) : Option (BitVec 32) :=
  if v.toNat + 1 < 2^32 then some (v + 1) else none

def Obligations : Prop :=
  (∀ n s, Reach n s → reserved s + occupied s = s.length ∧
    ∀ taskClaims, taskClaims ≤ 2 → reserved s + occupied s + taskClaims ≤ 2*n + 8) ∧
  (∀ n s, Reach n s → s.Pairwise (fun a b => a.key ≠ b.key ∧ a.tag ≠ b.tag)) ∧
  (∀ (r : Record) k t ok, r.key ≠ k ∨ r.tag ≠ t ∨ r.stored ≠ none →
    change (.apply k t ok) r = some r) ∧
  (∀ r k, change (.consume k) r = none → r.key = k ∧ r.stored.isSome) ∧
  (∀ (r : Record) o, r.key.owner ≠ o → change (.cancel o) r = some r) ∧
  (∀ (r : Record), r.stored = none → ∀ ok, change (.apply r.key r.tag ok) {r with killed := true} =
    some {r with killed := true, stored := some false}) ∧
  (∀ r, change .stall r = some r) ∧
  (∀ t u, nextTag t = some u → t.toNat < u.toNat) ∧
  nextTag (BitVec.ofNat 32 (2^32-1)) = none
end CU.Terminal
