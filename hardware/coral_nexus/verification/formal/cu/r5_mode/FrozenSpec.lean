import SpecIR.Machine
namespace SpecIR.Gen

structure In where
  tail_i : Nat
  mac_i : Nat
  ref_fp_i : Nat
  ref_tk1_i : Nat
  ref_tk2_i : Nat
  tail_fp_i : Nat
  tail_tk1_i : Nat
  deriving Repr, Inhabited

def renderIn (i : In) : List (String × Val) :=
  [("tail_i", Val.mk 1 i.tail_i),
   ("mac_i", Val.mk 1 i.mac_i),
   ("ref_fp_i", Val.mk 1 i.ref_fp_i),
   ("ref_tk1_i", Val.mk 1 i.ref_tk1_i),
   ("ref_tk2_i", Val.mk 1 i.ref_tk2_i),
   ("tail_fp_i", Val.mk 1 i.tail_fp_i),
   ("tail_tk1_i", Val.mk 1 i.tail_tk1_i)]

def suite : List (List In) := []
private def on (n : Nat) := n % 2 == 1

-- Each mode predicate means exact equality of the full observed mtype/vtype pair
-- with one enabled sealed row. Never grant reference TK1 to a TM12 chain.
def observe (i : In) : List (String × Val) :=
  let answer : Bool × Bool :=
    if on i.tail_i then
      (if on i.mac_i then on i.tail_tk1_i else on i.tail_fp_i, false)
    else if on i.mac_i then (on i.ref_tk1_i || on i.ref_tk2_i, on i.ref_tk2_i)
    else (on i.ref_fp_i, false)
  [("allow_o", Val.mk 1 answer.1.toNat), ("two_o", Val.mk 1 answer.2.toNat)]

def spec : Design Unit In := {name := "cu_r5_mode_gate", renderIn, machine := {init := (), step := fun _ _ => (), out := fun _ => observe}}
end SpecIR.Gen
