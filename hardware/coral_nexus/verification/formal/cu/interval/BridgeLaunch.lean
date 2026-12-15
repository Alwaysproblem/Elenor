/- The ready reduction moved out of launch_view. Compare its original
   per-lane fold with the new reduction on all binary C1 and C2 values,
   including the invalid multi-hot case. No assumption on downstream ready.
   This theorem concerns only the fire expression, not the full bridge. -/
namespace CuBridgeLaunch

private def previous {w : Nat} (valid ready : BitVec w) : Bool :=
  (List.range w).foldl (fun fire c => fire || (valid.getLsbD c && ready.getLsbD c)) false

private def reduced {w : Nat} (valid ready : BitVec w) : Bool :=
  (valid &&& ready) != 0

theorem c1 : ∀ v r : BitVec 1, previous v r = reduced v r := by decide +kernel
theorem c2 : ∀ v r : BitVec 2, previous v r = reduced v r := by decide +kernel

-- A write-only hold cannot change the accepted read presented to ingress.
theorem loadHandshake : ∀ held write valid ready interlock inject : Bool,
    (held && !write && valid && ready) =
    (held && !write && valid && !(write && (interlock || inject)) && ready) := by decide +kernel

end CuBridgeLaunch
#print axioms CuBridgeLaunch.c1
#print axioms CuBridgeLaunch.c2
#print axioms CuBridgeLaunch.loadHandshake
