import FrozenSpec
open SpecIR.Gen

/- The physical C2 controller has 64 ledger slots, one read and one write
   summary per Context and two bridge observations. The caller supplies
   the pre-edge snapshots; this is not a model of an early LSU scoreboard. -/
private def field (xs : Array Nat) (port slot bits : Nat) : Nat :=
  (xs[port]! >>> (slot * bits)) % 2^bits

private def conflict (xs : Array Nat) (slot : Nat) : Bool :=
  let older := field xs 11 slot 64
  let row : In := {
    start_i := xs[4]!, length_i := xs[5]!
    old_start_i := field xs 12 slot 32, old_length_i := field xs 13 slot 32
    live_i := field xs 6 slot 1, write_i := xs[2]!
    old_write_i := field xs 7 slot 1, old_mfe_i := field xs 8 slot 1
    named_i := xs[3]! * field xs 9 slot 1, same_i := (older == xs[14]!).toNat
    known_i := field xs 10 slot 1 }
  decide (blocked row)

private def handshake (xs : Array Nat) : Nat :=
  let ok := xs[5]! > 0 && xs[4]! + xs[5]! ≤ 2^32 && !(List.range 70).any (conflict xs)
  if ok then 4 + 2 * xs[0]! + xs[1]! else 0

def main (args : List String) : IO Unit := do
  let [stim, gold] := args | throw (IO.userError "expected input and output paths")
  let out ← IO.FS.Handle.mk gold .write
  for line in (← IO.FS.readFile stim).splitOn "\n" do
    if !line.isEmpty then
      let some fields := (line.splitOn " ").mapM String.toNat? | throw (IO.userError "bad port value")
      if fields.length != 15 then throw (IO.userError "bad port count")
      out.putStrLn (toString (handshake fields.toArray))
