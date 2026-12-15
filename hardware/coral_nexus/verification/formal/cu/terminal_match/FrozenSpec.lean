import SpecIR.Machine

/- Owner comparison covers the entire TaskKey and context; event release covers context, local slot, Frame generation, sequence and scope. The return key is the producer class plus the full transport tag, not an address. -/
namespace SpecIR.Gen

structure In where
  owner_i : Nat
  actor_i : Nat
  key_i : Nat
  release_i : Nat
  binding_i : Nat
  return_i : Nat
  deriving Repr, Inhabited

def renderIn (i : In) : List (String × Val) :=
  [("owner_i", Val.mk 512 i.owner_i),
   ("actor_i", Val.mk 512 i.actor_i),
   ("key_i", Val.mk 386 i.key_i),
   ("release_i", Val.mk 386 i.release_i),
   ("binding_i", Val.mk 33 i.binding_i),
   ("return_i", Val.mk 33 i.return_i)]

def suite : List (List In) := []

def observe (i : In) : List (String × Val) :=
  [("owner_match_o", Val.mk 1 (decide (i.owner_i = i.actor_i)).toNat),
   ("release_match_o", Val.mk 1 (decide (i.key_i = i.release_i)).toNat),
   ("terminal_match_o", Val.mk 1 (decide (i.binding_i = i.return_i)).toNat)]

def spec : Design Unit In := {name := "cu_terminal_match", renderIn, machine :=
  {init := (), step := fun _ _ => (), out := fun _ => observe}}
end SpecIR.Gen
