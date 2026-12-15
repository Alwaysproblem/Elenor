import SpecIR.Machine

/- Free credit is decided before issuing the next action, counting durable but unconsumed records. A full pool stalls even on a simultaneous store or release. The two Task credits are separate. -/
namespace SpecIR.Gen

structure In where
  claims_i : Nat
  limit_i : Nat
  deriving Repr, Inhabited

def renderIn (i : In) : List (String × Val) :=
  [("claims_i", Val.mk 7 i.claims_i),
   ("limit_i", Val.mk 7 i.limit_i)]

def suite : List (List In) := []

def observe (i : In) : List (String × Val) :=
  [("available_o", Val.mk 1 (decide (i.claims_i < i.limit_i)).toNat)]

def spec : Design Unit In := {name := "cu_terminal_credit", renderIn, machine :=
  {init := (), step := fun _ _ => (), out := fun _ => observe}}
end SpecIR.Gen
