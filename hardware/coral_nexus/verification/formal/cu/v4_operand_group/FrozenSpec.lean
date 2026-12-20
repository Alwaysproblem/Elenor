import SpecIR.Machine

/- V4-12 frozen observational specification for `cu_v4_operand_group_gate`:
   acyclic, full-arity independent first_group rotation, internal group-selection
   mux, fill fault/backpressure, and last-consumer + final-VMERT + zero-other-refs
   release leaf. -/
namespace SpecIR.Gen

structure In where
  fill_first_group_i : Nat
  fill_slice_lsb_i : Nat
  mac_first_group_i : Nat
  mac_slice_lsb_i : Nat
  rs_first_group_i : Nat
  rs_slice_lsb_i : Nat
  g_live_i : Nat
  g_same_slice_i : Nat
  g_meta_bad_i : Nat
  g_dup_row_i : Nat
  g_replay_i : Nat
  g_peer_inc_busy_i : Nat
  fill_sel_i : Nat
  fill_route_bad_i : Nat
  fill_cancel_or_flush_i : Nat
  fill_owner_ok_i : Nat
  fill_struct_ok_i : Nat
  stage_valid_i : Nat
  stage_dup_row_i : Nat
  stage_meta_bad_i : Nat
  owner_ok_all_i : Nat
  rel_live_i : Nat
  rel_kill_i : Nat
  rel_last_pending_i : Nat
  rel_final_seen_i : Nat
  rel_other_refs_i : Nat
  deriving Repr, Inhabited

def renderIn (i : In) : List (String × Val) :=
  [("fill_first_group_i", Val.mk 1 i.fill_first_group_i),
   ("fill_slice_lsb_i", Val.mk 1 i.fill_slice_lsb_i),
   ("mac_first_group_i", Val.mk 4 i.mac_first_group_i),
   ("mac_slice_lsb_i", Val.mk 4 i.mac_slice_lsb_i),
   ("rs_first_group_i", Val.mk 1 i.rs_first_group_i),
   ("rs_slice_lsb_i", Val.mk 1 i.rs_slice_lsb_i),
   ("g_live_i", Val.mk 2 i.g_live_i),
   ("g_same_slice_i", Val.mk 2 i.g_same_slice_i),
   ("g_meta_bad_i", Val.mk 2 i.g_meta_bad_i),
   ("g_dup_row_i", Val.mk 2 i.g_dup_row_i),
   ("g_replay_i", Val.mk 2 i.g_replay_i),
   ("g_peer_inc_busy_i", Val.mk 2 i.g_peer_inc_busy_i),
   ("fill_sel_i", Val.mk 1 i.fill_sel_i),
   ("fill_route_bad_i", Val.mk 1 i.fill_route_bad_i),
   ("fill_cancel_or_flush_i", Val.mk 1 i.fill_cancel_or_flush_i),
   ("fill_owner_ok_i", Val.mk 1 i.fill_owner_ok_i),
   ("fill_struct_ok_i", Val.mk 1 i.fill_struct_ok_i),
   ("stage_valid_i", Val.mk 1 i.stage_valid_i),
   ("stage_dup_row_i", Val.mk 1 i.stage_dup_row_i),
   ("stage_meta_bad_i", Val.mk 1 i.stage_meta_bad_i),
   ("owner_ok_all_i", Val.mk 1 i.owner_ok_all_i),
   ("rel_live_i", Val.mk 2 i.rel_live_i),
   ("rel_kill_i", Val.mk 2 i.rel_kill_i),
   ("rel_last_pending_i", Val.mk 2 i.rel_last_pending_i),
   ("rel_final_seen_i", Val.mk 2 i.rel_final_seen_i),
   ("rel_other_refs_i", Val.mk 2 i.rel_other_refs_i)]

def suite : List (List In) := []

def b1 (n : Nat) : Bool := decide (n % 2 = 1)
def bitAt (n k : Nat) : Bool := decide ((n / (2 ^ k)) % 2 = 1)

def fillGroupSpec (i : In) : Bool :=
  xor (b1 i.fill_first_group_i) (b1 i.fill_slice_lsb_i)

def macGroupSpec (i : In) : Nat :=
  ((BitVec.ofNat 4 i.mac_first_group_i) ^^^ (BitVec.ofNat 4 i.mac_slice_lsb_i)).toNat

def rsGroupSpec (i : In) : Bool :=
  xor (b1 i.rs_first_group_i) (b1 i.rs_slice_lsb_i)

def sel2 (g : Bool) (v : Nat) : Bool :=
  if g then bitAt v 1 else bitAt v 0

def fillBadSpec (i : In) : Bool :=
  let fg := fillGroupSpec i
  b1 i.fill_route_bad_i ||
  (b1 i.fill_sel_i && !b1 i.fill_cancel_or_flush_i &&
   (!b1 i.fill_owner_ok_i || !b1 i.fill_struct_ok_i ||
    sel2 fg i.g_replay_i || sel2 fg i.g_meta_bad_i || sel2 fg i.g_dup_row_i ||
    b1 i.stage_dup_row_i || b1 i.stage_meta_bad_i))

def fillReadySpec (i : In) : Bool :=
  let fg := fillGroupSpec i
  b1 i.fill_sel_i && !fillBadSpec i && !b1 i.stage_valid_i &&
  b1 i.fill_owner_ok_i && b1 i.owner_ok_all_i &&
  (if sel2 fg i.g_live_i then sel2 fg i.g_same_slice_i else !sel2 fg i.g_peer_inc_busy_i)

def relBit (i : In) (k : Nat) : Bool :=
  bitAt i.rel_live_i k && !bitAt i.rel_kill_i k && bitAt i.rel_last_pending_i k &&
  bitAt i.rel_final_seen_i k && !bitAt i.rel_other_refs_i k

def releaseSpec (i : In) : Nat :=
  (relBit i 0).toNat + 2 * (relBit i 1).toNat

def observe (i : In) : List (String × Val) :=
  [("fill_group_o", Val.mk 1 (fillGroupSpec i).toNat),
   ("mac_group_o", Val.mk 4 (macGroupSpec i)),
   ("rs_group_o", Val.mk 1 (rsGroupSpec i).toNat),
   ("fill_bad_o", Val.mk 1 (fillBadSpec i).toNat),
   ("fill_ready_o", Val.mk 1 (fillReadySpec i).toNat),
   ("release_o", Val.mk 2 (releaseSpec i))]

def spec : Design Unit In :=
  {name := "cu_v4_operand_group_gate", renderIn,
   machine := {init := (), step := fun _ _ => (), out := fun _ => observe}}

end SpecIR.Gen
