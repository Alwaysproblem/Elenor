import SpecIR.Machine
namespace SpecIR.Gen

-- C2 simulation profile, not the local RobTag. Each field is an independent
-- input at the boundary between the parked delta and its native observation.
structure In where
  ctx_i : Nat
  slot_i : Nat
  reuse_i : Nat
  seq_i : Nat
  gen_i : Nat
  deriving Repr, Inhabited

def renderIn (i : In) : List (String × Val) :=
  [("ctx_i", Val.mk 1 i.ctx_i), ("slot_i", Val.mk 4 i.slot_i), ("reuse_i", Val.mk 8 i.reuse_i),
   ("seq_i", Val.mk 32 i.seq_i), ("gen_i", Val.mk 16 i.gen_i)]

def suite : List (List In) := []

-- Independent low-to-high field specification from the native return contract.
def expected (i : In) : BitVec 64 :=
  let lo := BitVec.ofNat 1 i.ctx_i
  let slot := BitVec.ofNat 4 i.slot_i ++ lo
  let rob := BitVec.ofNat 8 i.reuse_i ++ slot
  let parent := BitVec.ofNat 32 i.seq_i ++ rob
  (BitVec.ofNat 16 i.gen_i ++ parent).zeroExtend 64

def observe (i : In) : List (String × Val) := [("tag_o", Val.mk 64 (expected i).toNat)]

def spec : Design Unit In := {name := "flag_export", renderIn, machine :=
  {init := (), step := fun _ _ => (), out := fun _ => observe}}
end SpecIR.Gen
