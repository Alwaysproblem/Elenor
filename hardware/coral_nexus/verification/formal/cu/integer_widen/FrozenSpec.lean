import SpecIR.Machine

namespace SpecIR.Gen

-- The authority is the raw layout of one selected lane, not FP conversion.
-- No assumption about its sign, exponent, payload, or signalling bit.
structure In where
  half_i : Nat
  deriving Repr, Inhabited

def renderIn (i : In) : List (String × Val) := [("half_i", Val.mk 16 i.half_i)]
def suite : List (List In) := []

def observe (i : In) : List (String × Val) :=
  [("extended_o", Val.mk 32 i.half_i), ("wide_o", Val.mk 32 (i.half_i * 65536))]

def spec : Design Unit In := {name := "integer_widen", renderIn, machine :=
  {init := (), step := fun _ _ => (), out := fun _ => observe}}
end SpecIR.Gen
