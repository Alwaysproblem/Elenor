/- Logical one-slot protocol for successful, non-cancelled transfers. The
   bridge acceptance here is W4 launch, not a valid Core command, a bank
   request, a repeated response or the final DBus ready. -/
namespace CuBridge

structure Beat where
  ctx : Fin 2
  generation : BitVec 16
  seq : BitVec 32
  subop : BitVec 8
  addr : BitVec 32
  store : Bool
  deriving DecidableEq

inductive Stage where
  | idle
  | offered (b : Beat)
  | issued (b : Beat)
  | returned (b : Beat)
  deriving DecidableEq

def outstanding : Stage → Nat
  | .issued _ => 1
  | _ => 0

-- A pause never spawns an obligation. There is no in-flight replacement.
inductive Step : Stage → Stage → Nat → Nat → Prop where
  | hold (s) : Step s s 0 0
  | latch (b) : Step .idle (.offered b) 0 0
  | accept (b) : Step (.offered b) (.issued b) 1 0
  | reply (b) : Step (.issued b) (.returned b) 0 1
  | consume (b) : Step (.returned b) .idle 0 0

inductive Prefix : Stage → Nat → Nat → Prop where
  | reset : Prefix .idle 0 0
  | next : Prefix s a b → Step s t i j → Prefix t (a + i) (b + j)

end CuBridge
