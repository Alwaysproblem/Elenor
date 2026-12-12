import FrozenSpec
open SpecIR.Gen

private def pin (s : Ledger) (i : In) (n : String) : Option Nat :=
  ((observe s i).lookup n).bind SpecIR.Val.nat?
private def idle : In := { rst_n := 1 }
private def req (o event addr : Nat) : In := { idle with
  submit_valid_i := 1, submit_move_i := 1, submit_owner_i := o, submit_event_i := event
  order_ok_i := 1, mfe_ready_i := 1, reserve_ready_i := 1, range_start_i := addr, range_bytes_i := 8 }
private def a := req 17 5 16
private def b := req ((1 <<< 384) + 17) 7 32
private def ab := step (step {} a) b
private def cancelA : In := { idle with cancel_context_i := 1, live_owner_i := 17 }
private def termA : In := { idle with terminal_i := 1, terminal_txn_i := 0, terminal_ok_i := 1 }
private def termB : In := { termA with terminal_txn_i := 1 }
private def foreign : In := { idle with wait_valid_i := 1, wait_owner_i := 17 + (1 <<< 64), wait_event_i := 5 }

#guard pin {} a "accept_o" == some 1
#guard pin ab idle "occupied_o" == some 3
#guard pin ab idle "range_live_o" == some ((1 <<< 5) + (1 <<< 39))
#guard pin ab foreign "wait_fault_o" == some 1
#guard pin (step ab termB) idle "publish_owner_o" == some b.submit_owner_i
#guard pin (step ab {termA with cancel_context_i := 1, live_owner_i := 17}) idle "publish_ok_o" == some 0
private def held := step (step ab termA) idle
#guard pin (step held cancelA) idle "publish_ok_o" == some 1
#guard pin (step held cancelA) idle "publish_owner_o" == some 17
#guard pin (step (step held cancelA) {idle with publish_ready_i := 1}) idle "occupied_o" == some 2
#guard pin (step ab {}) idle "occupied_o" == some 0
#guard pin (step ab {}) idle "txn_o" == some 0
#guard pin (step ab {}) idle "range_start_o" == pin ab idle "range_start_o"
