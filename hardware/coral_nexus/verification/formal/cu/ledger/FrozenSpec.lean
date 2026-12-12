import SpecIR.Machine

/-! N1 accounting contract, independent of the RTL importer. Inputs are full-cycle samples;
    one transition denotes one rising edge. See T004_ledger_refinement.md for reset scope. -/
namespace SpecIR.Gen

structure In where
  submit_move_i : Nat := 0
  dependencies_i : Nat := 0
  cancel_context_i : Nat := 0
  release_context_i : Nat := 0
  live_owner_i : Nat := 0
  context_release_key_i : Nat := 0
  rst_n : Nat := 0
  submit_valid_i : Nat := 0
  mfe_ready_i : Nat := 0
  reserve_ready_i : Nat := 0
  order_ok_i : Nat := 0
  submit_owner_i : Nat := 0
  program_epoch_i : Nat := 0
  frame_gen_i : Nat := 0
  binding_gen_i : Nat := 0
  submit_event_i : Nat := 0
  inbound_i : Nat := 0
  backing_i : Nat := 0
  range_start_i : Nat := 0
  range_bytes_i : Nat := 0
  terminal_i : Nat := 0
  terminal_txn_i : Nat := 0
  terminal_ok_i : Nat := 0
  publish_ready_i : Nat := 0
  wait_valid_i : Nat := 0
  w6_wait_accept_i : Nat := 0
  wait_owner_i : Nat := 0
  wait_event_i : Nat := 0
  cancel_ready_i : Nat := 0
  deriving Repr, Inhabited

private def port (n : String) (w v : Nat) := (n, Val.mk w v)
private def field (n lo w : Nat) := (n >>> lo) % 2^w
private def bit (n k : Nat) : Bool := n.testBit k
private def on (n : Nat) := bit n 0
private def word (n : Nat) := field n 0 64
private def owner (n : Nat) := field n 0 512
private def slot (o : Nat) := field o 384 64
private def localId (n : Nat) := n % 32
private def index (o e : Nat) := if slot o < 2 then slot o * 32 + localId e else 0
private def evKey (o e fg seq : Nat) := ((((owner o >>> 320) * 2^64 + localId e) * 2^64 + word fg) * 2^64 + word seq) * 4
private def ids := List.range 64

inductive Life where | free | running | owed | stored deriving Repr, Inhabited, DecidableEq, BEq
structure Record where
  life : Life := .free
  who : Nat := 0
  eventKey : Nat := 0
  incarnation : Nat := 0
  occurrence : Nat := 0
  transport : Nat := 0
  prog : Nat := 0
  frame : Nat := 0
  binding : Nat := 0
  isMove : Bool := false
  writes : Bool := false
  backing : Nat := 0
  start : Nat := 0
  length : Nat := 0
  afterMask : Nat := 0
  cancelled : Bool := false
  cancelSent : Bool := false
  success : Bool := false
  waiting : Bool := false
  deliveredTo : Nat := 0
  deliveredOccurrence : Nat := 0
  deriving Repr, Inhabited
structure Ledger where
  rows : Array Record := Array.replicate 64 {}
  next : Nat := 0
  exhausted : Bool := false
  heldPub : Option Nat := none
  heldCancel : Option Nat := none
  deriving Repr, Inhabited

private def row (s : Ledger) (k : Nat) := s.rows[k]?.getD {}
private def cancelledHere (i : In) (k : Nat) (r : Record) :=
  bit i.cancel_context_i (k/32) && field i.live_owner_i (k/32*512) 512 == r.who
private def releasedHere (i : In) (k : Nat) (r : Record) :=
  bit i.release_context_i (k/32) && field i.context_release_key_i (k/32*386) 386 == r.eventKey
private def autonomous (s : Ledger) (k : Nat) (r : Record) :=
  !r.success || r.cancelled || (List.range 32).all (fun j =>
    let prior := row s (k/32*32+j)
    !bit r.afterMask j || (prior.deliveredTo == r.who && prior.deliveredOccurrence >= r.occurrence))

structure Decision where
  submit : Nat
  waiter : Nat
  refuse : Bool
  reserve : Bool
  offerDesc : Bool
  accepted : Bool
  eventKey : Nat
  terminal : Option Nat
  publisher : Option Nat
  cancelTarget : Option Nat
  waitFault : Bool
  waitOffer : Bool
  deriving Repr, Inhabited

private def decideEdge (s : Ledger) (i : In) : Decision := Id.run do
  let n := index i.submit_owner_i i.submit_event_i
  let w := index i.wait_owner_i i.wait_event_i
  let sr := row s n
  let wr := row s w
  let req := on i.rst_n && on i.submit_valid_i
  let refuse := req && (slot i.submit_owner_i >= 2 || sr.life != .free || s.exhausted)
  let directionBusy := on i.submit_move_i && s.rows.any (fun r => r.life == .running && r.isMove &&
    slot r.who == slot i.submit_owner_i && r.writes == on i.inbound_i)
  let cancelledReq := bit i.cancel_context_i (n/32) && field i.live_owner_i (n/32*512) 512 == owner i.submit_owner_i
  let reserve := req && !refuse && !directionBusy && on i.order_ok_i && !cancelledReq &&
    (s.rows.filter (fun r => r.life != .free)).size < 8
  let desc := reserve && on i.reserve_ready_i
  let t := ids.find? (fun k => let r := row s k; r.life == .running && r.transport == field i.terminal_txn_i 0 32)
  let p := s.heldPub.orElse fun _ => ids.find? (fun k => let r := row s k; r.life == .owed && autonomous s k r)
  let c := s.heldCancel.orElse fun _ => ids.find? (fun k => let r := row s k;
    r.life == .running && r.isMove && r.cancelled && !r.cancelSent)
  let waitReq := on i.rst_n && on i.wait_valid_i
  let waitFault := waitReq && (slot i.wait_owner_i >= 2 || wr.life == .free || wr.who != owner i.wait_owner_i ||
    wr.waiting || wr.cancelled || cancelledHere i w wr)
  return ⟨n,w,refuse,reserve,desc,desc && on i.mfe_ready_i,
    evKey i.submit_owner_i i.submit_event_i i.frame_gen_i (sr.incarnation+1),t,p,c,waitFault,waitReq && !waitFault⟩

private def update (s : Ledger) (i : In) (d : Decision) (k : Nat) : Record := Id.run do
  let old := row s k
  if !on i.rst_n then
    -- No write to invalid range payloads on reset: preserve actual prior data, no X laundering.
    return { backing := old.backing, start := old.start, length := old.length }
  let cancel := cancelledHere i k old
  let gotWait := d.waitOffer && on i.w6_wait_accept_i && d.waiter == k
  let released := releasedHere i k old && (old.waiting || gotWait)
  let publishing := d.publisher == some k && on i.publish_ready_i
  let mut r := old
  if d.accepted && d.submit == k then
    r := { r with
      life := .running, who := owner i.submit_owner_i, eventKey := d.eventKey
      incarnation := word (old.incarnation+1)
      occurrence := word ((if old.who == owner i.submit_owner_i then old.occurrence else 0)+1)
      transport := s.next, prog := word i.program_epoch_i, frame := word i.frame_gen_i
      binding := word i.binding_gen_i, isMove := on i.submit_move_i, writes := on i.inbound_i
      backing := word i.backing_i, start := field i.range_start_i 0 32, length := field i.range_bytes_i 0 32
      afterMask := field i.dependencies_i 0 32, cancelled := false, cancelSent := false, waiting := false }
  if gotWait then r := { r with waiting := true }
  if old.life != .free && cancel then
    r := { r with cancelled := true }
    if old.life == .stored && !old.waiting then r := { r with life := .free }
  if released then
    if old.life == .stored then r := { r with life := .free, waiting := false }
    else if old.cancelled || cancel then r := { r with waiting := false }
  if on i.terminal_i && d.terminal == some k then
    r := { r with life := .owed, success := on i.terminal_ok_i && !old.cancelled && !cancel }
  if publishing then
    r := { r with
      deliveredTo := old.who, deliveredOccurrence := old.occurrence
      life := if released || ((old.cancelled || cancel) && !old.waiting) then .free else .stored }
    if released then r := { r with waiting := false }
  if d.cancelTarget == some k && old.life == .running && on i.cancel_ready_i then r := { r with cancelSent := true }
  return r

def step (s : Ledger) (i : In) : Ledger := Id.run do
  let d := decideEdge s i
  let rows := (ids.map (update s i d)).toArray
  if !on i.rst_n then return { rows }
  let last := s.next == 2^32 - 1
  let cancelLive := d.cancelTarget.any (fun k => (row s k).life == .running)
  return { rows, next := if d.accepted && !last then s.next+1 else s.next,
           exhausted := s.exhausted || (d.accepted && last),
           heldPub := if on i.publish_ready_i then none else d.publisher,
           heldCancel := if cancelLive && !on i.cancel_ready_i && !(on i.terminal_i && d.terminal == d.cancelTarget)
                         then d.cancelTarget else none }

-- An unpacked [0:63] port is serialized in declaration order (row 0 at MSB),
-- unlike packed range_live_o[63:0], whose bit 0 denotes row 0.
private def packRange (s : Ledger) (w : Nat) (f : Record → Nat) :=
  s.rows.foldl (fun a r => (a <<< w) + f r) 0
private def mask (s : Ledger) (f : Record → Bool) :=
  ids.foldl (fun v k => if f (row s k) then v ||| (1 <<< k) else v) 0

def observe (s : Ledger) (i : In) : List (String × Val) := Id.run do
  let d := decideEdge s i
  let p := d.publisher.map (row s) |>.getD {}
  let c := d.cancelTarget.map (row s) |>.getD {}
  let occ := mask s (fun r => r.life != .free)
  let b := fun n (v : Bool) => port n 1 v.toNat
  return [b "reserve_request_o" d.reserve, b "submit_fault_o" d.refuse, b "desc_valid_o" d.offerDesc,
    b "accept_o" d.accepted, port "txn_o" 32 s.next, port "alloc_key_o" 386 d.eventKey,
    b "stale_terminal_o" (on i.rst_n && on i.terminal_i && d.terminal.isNone),
    b "publish_valid_o" (on i.rst_n && d.publisher.isSome), port "publish_key_o" 386 p.eventKey,
    port "publish_owner_o" 512 p.who, port "publish_program_epoch_o" 64 p.prog,
    port "publish_frame_gen_o" 64 p.frame, port "publish_binding_gen_o" 64 p.binding,
    b "publish_ok_o" p.success, b "wait_fault_o" d.waitFault, b "wait_can_issue_o" d.waitOffer,
    port "wait_key_o" 386 (row s d.waiter).eventKey,
    b "cancel_valid_o" (on i.rst_n && d.cancelTarget.isSome && c.life == .running), port "cancel_txn_o" 32 c.transport,
    port "occupied_o" 2 ((decide (field occ 0 32 ≠ 0)).toNat + 2*(decide (field occ 32 32 ≠ 0)).toNat),
    port "range_live_o" 64 (mask s (fun r => r.life == .running && r.isMove)),
    port "range_write_o" 64 (mask s Record.writes), port "range_backing_o" 4096 (packRange s 64 Record.backing),
    port "range_start_o" 2048 (packRange s 32 Record.start), port "range_bytes_o" 2048 (packRange s 32 Record.length)]

def renderIn (i : In) : List (String × Val) := [
  port "submit_move_i" 1 i.submit_move_i, port "dependencies_i" 32 i.dependencies_i,
  port "cancel_context_i" 2 i.cancel_context_i, port "release_context_i" 2 i.release_context_i,
  port "live_owner_i" 1024 i.live_owner_i, port "context_release_key_i" 772 i.context_release_key_i,
  port "rst_n" 1 i.rst_n, port "submit_valid_i" 1 i.submit_valid_i, port "mfe_ready_i" 1 i.mfe_ready_i,
  port "reserve_ready_i" 1 i.reserve_ready_i, port "order_ok_i" 1 i.order_ok_i,
  port "submit_owner_i" 512 i.submit_owner_i, port "program_epoch_i" 64 i.program_epoch_i,
  port "frame_gen_i" 64 i.frame_gen_i, port "binding_gen_i" 64 i.binding_gen_i,
  port "submit_event_i" 5 i.submit_event_i, port "inbound_i" 1 i.inbound_i, port "backing_i" 64 i.backing_i,
  port "range_start_i" 32 i.range_start_i, port "range_bytes_i" 32 i.range_bytes_i,
  port "terminal_i" 1 i.terminal_i, port "terminal_txn_i" 32 i.terminal_txn_i,
  port "terminal_ok_i" 1 i.terminal_ok_i, port "publish_ready_i" 1 i.publish_ready_i,
  port "wait_valid_i" 1 i.wait_valid_i, port "w6_wait_accept_i" 1 i.w6_wait_accept_i,
  port "wait_owner_i" 512 i.wait_owner_i, port "wait_event_i" 5 i.wait_event_i, port "cancel_ready_i" 1 i.cancel_ready_i]

def spec : Design Ledger In := {name := "cu_move_ledger", renderIn, machine := {init := {}, step, out := observe}}
end SpecIR.Gen
