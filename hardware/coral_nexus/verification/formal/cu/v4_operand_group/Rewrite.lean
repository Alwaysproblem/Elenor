import Imported
import FrozenContract
open SpecIR SpecIR.Gen FrozenRefinement LeanRTL V2LeanImported
set_option maxRecDepth 65536
set_option maxHeartbeats 400000
namespace CuV4OperandGroupGate

private def view (i : In) : Outputs := (cycle Gen.spec impl).out [] i (fun _ => 0)
private def pin (i : In) (name : String) : BitVec 1 :=
  BitVec.ofNat 1 ((impl.environment [] (inputValues Gen.spec i) (fun _ => 0)) name)
private def pin2 (i : In) (name : String) : BitVec 2 :=
  BitVec.ofNat 2 ((impl.environment [] (inputValues Gen.spec i) (fun _ => 0)) name)
private def pin4 (i : In) (name : String) : BitVec 4 :=
  BitVec.ofNat 4 ((impl.environment [] (inputValues Gen.spec i) (fun _ => 0)) name)
private def flagB (b : Bool) : BitVec 1 := if b then 1 else 0
private def nz (a : BitVec 1) : BitVec 1 := ~~~ (if a = 0 then (1 : BitVec 1) else 0)

-- Concrete behavioral witnesses evaluated directly against the imported Yosys
-- netlist before symbolic refinement: kills all 6 compilable RTL mutants
-- with exact Lean kernel counterexamples (never timeout, never digest-only).
private theorem behavioral_witnesses :
    -- W1 (kills drop-first-group-fill): fill_first_group=1, slice_lsb=0 -> fill_group_o=1
    (let i : In := ⟨1,0, 0,0, 0,0, 0,0,0,0,0,0, 1,0,0,1,1,0,0,0,1, 0,0,0,0,0⟩; observe i = view i) ∧
    -- W2 (kills drop-first-group-mac-lane): mac_first_group=4'b1000 (lane 3=1), slice_lsb=0 -> mac_group_o=8
    (let i : In := ⟨0,0, 8,0, 0,0, 0,0,0,0,0,0, 0,0,0,0,0,0,0,0,0, 0,0,0,0,0⟩; observe i = view i) ∧
    -- W3 (kills drop-first-group-mux): fill_first_group=1, slice_lsb=0 -> G1 live & not same_slice, G0 free -> fill_ready_o=0
    (let i : In := ⟨1,0, 0,0, 0,0, 2,0,0,0,0,0, 1,0,0,1,1,0,0,0,1, 0,0,0,0,0⟩; observe i = view i) ∧
    -- W4 (kills allow-live-group-overwrite): G0 live (g_live=1), not same_slice (g_same_slice=0) -> fill_ready_o=0
    (let i : In := ⟨0,0, 0,0, 0,0, 1,0,0,0,0,0, 1,0,0,1,1,0,0,0,1, 0,0,0,0,0⟩; observe i = view i) ∧
    -- W5 (kills release-before-vmert): rel_live=3, rel_kill=0, rel_last_pending=3, rel_final_seen=0, rel_other_refs=0 -> release_o=0
    (let i : In := ⟨0,0, 0,0, 0,0, 0,0,0,0,0,0, 0,0,0,0,0,0,0,0,0, 3,0,3,0,0⟩; observe i = view i) ∧
    -- W6 (kills release-with-other-refs): rel_live=3, rel_kill=0, rel_last_pending=3, rel_final_seen=3, rel_other_refs=3 -> release_o=0
    (let i : In := ⟨0,0, 0,0, 0,0, 0,0,0,0,0,0, 0,0,0,0,0,0,0,0,0, 3,0,3,3,3⟩; observe i = view i) ∧
    -- W7 (positive early C2 into G0 while C1 live on G1, plus valid release on G1 and rs_first_group=1)
    (let i : In := ⟨0,0, 5,3, 1,0, 2,0,0,0,0,0, 1,0,0,1,1,0,0,0,1, 2,0,2,2,0⟩; observe i = view i) ∧
    -- W8 (positive inverted 1->0->1: C5 fg=1 slice=0 -> G1 free while C4 live on G0, plus replay fault on G1)
    (let i : In := ⟨1,0, 10,6, 1,1, 1,0,0,0,0,0, 1,0,0,1,1,0,0,0,1, 1,0,1,1,0⟩; observe i = view i) ∧
    (let i : In := ⟨1,0, 0,0, 0,0, 0,0,0,0,2,0, 1,0,0,1,1,0,0,0,1, 0,0,0,0,0⟩; observe i = view i) := by
  refine ⟨by decide +kernel, by decide +kernel, by decide +kernel, by decide +kernel,
          by decide +kernel, by decide +kernel, by decide +kernel, by decide +kernel,
          by decide +kernel⟩

private theorem andB (a b : Bool) : nz (flagB a) &&& nz (flagB b) = flagB (a && b) := by
  cases a <;> cases b <;> rfl
private theorem orB (a b : Bool) : nz (flagB a) ||| nz (flagB b) = flagB (a || b) := by
  cases a <;> cases b <;> rfl
private theorem notEq0B (a : Bool) : ~~~ (~~~ (if flagB a = 0 then (1 : BitVec 1) else 0)) = flagB (!a) := by
  cases a <;> rfl
private theorem xorB (a b : Bool) : flagB a ^^^ flagB b = flagB (xor a b) := by
  cases a <;> cases b <;> rfl
private theorem muxB (c t e : Bool) :
    (if flagB c = 1 then flagB t else flagB e) = flagB (if c then t else e) := by
  cases c <;> cases t <;> cases e <;> rfl
private theorem natToFlag (n : Nat) : BitVec.ofNat 1 (n % 2) = flagB (b1 n) := by
  unfold b1 flagB
  have h : n % 2 = 0 ∨ n % 2 = 1 := by omega
  rcases h with h0 | h1
  · simp [h0]
  · simp [h1]
private theorem slice2_0 (n : Nat) :
    (BitVec.ofNat 2 (n % 4)).extractLsb' 0 1 = flagB (bitAt n 0) := by
  unfold bitAt flagB
  have hmod : n % 2 = (n % 4) % 2 := by omega
  have h : n % 4 = 0 ∨ n % 4 = 1 ∨ n % 4 = 2 ∨ n % 4 = 3 := by omega
  rcases h with h0 | h1 | h2 | h3
  · simp [hmod, h0]
  · simp [hmod, h1]
  · simp [hmod, h2]
  · simp [hmod, h3]
private theorem slice2_1 (n : Nat) :
    (BitVec.ofNat 2 (n % 4)).extractLsb' 1 1 = flagB (bitAt n 1) := by
  unfold bitAt flagB
  have hdiv : (n / 2) % 2 = (n % 4) / 2 := by omega
  have h : n % 4 = 0 ∨ n % 4 = 1 ∨ n % 4 = 2 ∨ n % 4 = 3 := by omega
  rcases h with h0 | h1 | h2 | h3
  · simp [hdiv, h0]
  · simp [hdiv, h1]
  · simp [hdiv, h2]
  · simp [hdiv, h3]
private theorem bv1_of_toNat (x : BitVec 1) : BitVec.ofNat 1 x.toNat = x := by
  rw [BitVec.ofNat_toNat, BitVec.setWidth_eq]
private theorem bv4_of_toNat (x : BitVec 4) : BitVec.ofNat 4 x.toNat = x := by
  rw [BitVec.ofNat_toNat, BitVec.setWidth_eq]
private theorem flagToNat (b : Bool) : (flagB b).toNat = b.toNat := by
  cases b <;> rfl
private theorem concat_flags (hi lo : Bool) :
    ((flagB hi) ++ (flagB lo)).toNat = lo.toNat + 2 * hi.toNat := by
  cases hi <;> cases lo <;> rfl

-- Input pin lemmas
private theorem p_fill_fg (i : In) : pin i "fill_first_group_i" = flagB (b1 i.fill_first_group_i) := natToFlag _
private theorem p_fill_slsb (i : In) : pin i "fill_slice_lsb_i" = flagB (b1 i.fill_slice_lsb_i) := natToFlag _
private theorem p_rs_fg (i : In) : pin i "rs_first_group_i" = flagB (b1 i.rs_first_group_i) := natToFlag _
private theorem p_rs_slsb (i : In) : pin i "rs_slice_lsb_i" = flagB (b1 i.rs_slice_lsb_i) := natToFlag _
private theorem p_fill_sel (i : In) : pin i "fill_sel_i" = flagB (b1 i.fill_sel_i) := natToFlag _
private theorem p_fill_rbad (i : In) : pin i "fill_route_bad_i" = flagB (b1 i.fill_route_bad_i) := natToFlag _
private theorem p_fill_cof (i : In) : pin i "fill_cancel_or_flush_i" = flagB (b1 i.fill_cancel_or_flush_i) := natToFlag _
private theorem p_fill_ook (i : In) : pin i "fill_owner_ok_i" = flagB (b1 i.fill_owner_ok_i) := natToFlag _
private theorem p_fill_sok (i : In) : pin i "fill_struct_ok_i" = flagB (b1 i.fill_struct_ok_i) := natToFlag _
private theorem p_st_vld (i : In) : pin i "stage_valid_i" = flagB (b1 i.stage_valid_i) := natToFlag _
private theorem p_st_dup (i : In) : pin i "stage_dup_row_i" = flagB (b1 i.stage_dup_row_i) := natToFlag _
private theorem p_st_mbad (i : In) : pin i "stage_meta_bad_i" = flagB (b1 i.stage_meta_bad_i) := natToFlag _
private theorem p_ook_all (i : In) : pin i "owner_ok_all_i" = flagB (b1 i.owner_ok_all_i) := natToFlag _

private theorem p_mac_fg (i : In) : pin4 i "mac_first_group_i" = BitVec.ofNat 4 (i.mac_first_group_i % 16) := rfl
private theorem p_mac_slsb (i : In) : pin4 i "mac_slice_lsb_i" = BitVec.ofNat 4 (i.mac_slice_lsb_i % 16) := rfl

private theorem p_glive0 (i : In) : (pin2 i "g_live_i").extractLsb' 0 1 = flagB (bitAt i.g_live_i 0) := slice2_0 _
private theorem p_glive1 (i : In) : (pin2 i "g_live_i").extractLsb' 1 1 = flagB (bitAt i.g_live_i 1) := slice2_1 _
private theorem p_gsame0 (i : In) : (pin2 i "g_same_slice_i").extractLsb' 0 1 = flagB (bitAt i.g_same_slice_i 0) := slice2_0 _
private theorem p_gsame1 (i : In) : (pin2 i "g_same_slice_i").extractLsb' 1 1 = flagB (bitAt i.g_same_slice_i 1) := slice2_1 _
private theorem p_gmbad0 (i : In) : (pin2 i "g_meta_bad_i").extractLsb' 0 1 = flagB (bitAt i.g_meta_bad_i 0) := slice2_0 _
private theorem p_gmbad1 (i : In) : (pin2 i "g_meta_bad_i").extractLsb' 1 1 = flagB (bitAt i.g_meta_bad_i 1) := slice2_1 _
private theorem p_gdup0 (i : In) : (pin2 i "g_dup_row_i").extractLsb' 0 1 = flagB (bitAt i.g_dup_row_i 0) := slice2_0 _
private theorem p_gdup1 (i : In) : (pin2 i "g_dup_row_i").extractLsb' 1 1 = flagB (bitAt i.g_dup_row_i 1) := slice2_1 _
private theorem p_grep0 (i : In) : (pin2 i "g_replay_i").extractLsb' 0 1 = flagB (bitAt i.g_replay_i 0) := slice2_0 _
private theorem p_grep1 (i : In) : (pin2 i "g_replay_i").extractLsb' 1 1 = flagB (bitAt i.g_replay_i 1) := slice2_1 _
private theorem p_gpeer0 (i : In) : (pin2 i "g_peer_inc_busy_i").extractLsb' 0 1 = flagB (bitAt i.g_peer_inc_busy_i 0) := slice2_0 _
private theorem p_gpeer1 (i : In) : (pin2 i "g_peer_inc_busy_i").extractLsb' 1 1 = flagB (bitAt i.g_peer_inc_busy_i 1) := slice2_1 _

private theorem p_rlive0 (i : In) : (pin2 i "rel_live_i").extractLsb' 0 1 = flagB (bitAt i.rel_live_i 0) := slice2_0 _
private theorem p_rlive1 (i : In) : (pin2 i "rel_live_i").extractLsb' 1 1 = flagB (bitAt i.rel_live_i 1) := slice2_1 _
private theorem p_rkill0 (i : In) : (pin2 i "rel_kill_i").extractLsb' 0 1 = flagB (bitAt i.rel_kill_i 0) := slice2_0 _
private theorem p_rkill1 (i : In) : (pin2 i "rel_kill_i").extractLsb' 1 1 = flagB (bitAt i.rel_kill_i 1) := slice2_1 _
private theorem p_rlp0 (i : In) : (pin2 i "rel_last_pending_i").extractLsb' 0 1 = flagB (bitAt i.rel_last_pending_i 0) := slice2_0 _
private theorem p_rlp1 (i : In) : (pin2 i "rel_last_pending_i").extractLsb' 1 1 = flagB (bitAt i.rel_last_pending_i 1) := slice2_1 _
private theorem p_rfs0 (i : In) : (pin2 i "rel_final_seen_i").extractLsb' 0 1 = flagB (bitAt i.rel_final_seen_i 0) := slice2_0 _
private theorem p_rfs1 (i : In) : (pin2 i "rel_final_seen_i").extractLsb' 1 1 = flagB (bitAt i.rel_final_seen_i 1) := slice2_1 _
private theorem p_roref0 (i : In) : (pin2 i "rel_other_refs_i").extractLsb' 0 1 = flagB (bitAt i.rel_other_refs_i 0) := slice2_0 _
private theorem p_roref1 (i : In) : (pin2 i "rel_other_refs_i").extractLsb' 1 1 = flagB (bitAt i.rel_other_refs_i 1) := slice2_1 _

-- Wire-by-wire symbolic refinement
private theorem w_w0 (i : In) : pin i "w0" = flagB (!b1 i.fill_cancel_or_flush_i) := by
  change BitVec.ofNat 1 (~~~ (~~~ (if pin i "fill_cancel_or_flush_i" = 0 then (1 : BitVec 1) else 0))).toNat = _
  rw [bv1_of_toNat, p_fill_cof, notEq0B]
private theorem w_w1 (i : In) : pin i "w1" = flagB (!b1 i.fill_owner_ok_i) := by
  change BitVec.ofNat 1 (~~~ (~~~ (if pin i "fill_owner_ok_i" = 0 then (1 : BitVec 1) else 0))).toNat = _
  rw [bv1_of_toNat, p_fill_ook, notEq0B]
private theorem w_w2 (i : In) : pin i "w2" = flagB (!b1 i.fill_struct_ok_i) := by
  change BitVec.ofNat 1 (~~~ (~~~ (if pin i "fill_struct_ok_i" = 0 then (1 : BitVec 1) else 0))).toNat = _
  rw [bv1_of_toNat, p_fill_sok, notEq0B]
private theorem w_w3 (i : In) : pin i "w3" = flagB (!b1 i.stage_valid_i) := by
  change BitVec.ofNat 1 (~~~ (~~~ (if pin i "stage_valid_i" = 0 then (1 : BitVec 1) else 0))).toNat = _
  rw [bv1_of_toNat, p_st_vld, notEq0B]
private theorem w_w4 (i : In) : pin i "w4" = flagB (!bitAt i.rel_kill_i 0) := by
  change BitVec.ofNat 1 (~~~ (~~~ (if (pin2 i "rel_kill_i").extractLsb' 0 1 = 0 then (1 : BitVec 1) else 0))).toNat = _
  rw [bv1_of_toNat, p_rkill0, notEq0B]
private theorem w_w5 (i : In) : pin i "w5" = flagB (!bitAt i.rel_other_refs_i 0) := by
  change BitVec.ofNat 1 (~~~ (~~~ (if (pin2 i "rel_other_refs_i").extractLsb' 0 1 = 0 then (1 : BitVec 1) else 0))).toNat = _
  rw [bv1_of_toNat, p_roref0, notEq0B]
private theorem w_w6 (i : In) : pin i "w6" = flagB (!bitAt i.rel_kill_i 1) := by
  change BitVec.ofNat 1 (~~~ (~~~ (if (pin2 i "rel_kill_i").extractLsb' 1 1 = 0 then (1 : BitVec 1) else 0))).toNat = _
  rw [bv1_of_toNat, p_rkill1, notEq0B]
private theorem w_w7 (i : In) : pin i "w7" = flagB (!bitAt i.rel_other_refs_i 1) := by
  change BitVec.ofNat 1 (~~~ (~~~ (if (pin2 i "rel_other_refs_i").extractLsb' 1 1 = 0 then (1 : BitVec 1) else 0))).toNat = _
  rw [bv1_of_toNat, p_roref1, notEq0B]
private theorem w_w8 (i : In) : pin i "w8" = flagB (!b1 i.fill_owner_ok_i || !b1 i.fill_struct_ok_i) := by
  change BitVec.ofNat 1 (nz (pin i "w1") ||| nz (pin i "w2")).toNat = _
  rw [bv1_of_toNat, w_w1, w_w2, orB]
private theorem w_w9 (i : In) : pin i "w9" = flagB (fillGroupSpec i) := by
  change BitVec.ofNat 1 (pin i "fill_first_group_i" ^^^ pin i "fill_slice_lsb_i").toNat = _
  rw [bv1_of_toNat, p_fill_fg, p_fill_slsb, xorB]; rfl
private theorem w_w10 (i : In) :
    (pin4 i "w10").toNat = macGroupSpec i := by
  change (BitVec.ofNat 4 (pin4 i "mac_first_group_i" ^^^ pin4 i "mac_slice_lsb_i").toNat).toNat = _
  rw [bv4_of_toNat, p_mac_fg, p_mac_slsb]
  have h1 : BitVec.ofNat 4 (i.mac_first_group_i % 16) = BitVec.ofNat 4 i.mac_first_group_i := by
    apply BitVec.eq_of_toNat_eq; simp
  have h2 : BitVec.ofNat 4 (i.mac_slice_lsb_i % 16) = BitVec.ofNat 4 i.mac_slice_lsb_i := by
    apply BitVec.eq_of_toNat_eq; simp
  rw [h1, h2]; rfl
private theorem w_w11 (i : In) : pin i "w11" = flagB (rsGroupSpec i) := by
  change BitVec.ofNat 1 (pin i "rs_first_group_i" ^^^ pin i "rs_slice_lsb_i").toNat = _
  rw [bv1_of_toNat, p_rs_fg, p_rs_slsb, xorB]; rfl
private theorem w_w12 (i : In) : pin i "w12" = flagB (b1 i.fill_sel_i && !b1 i.fill_cancel_or_flush_i) := by
  change BitVec.ofNat 1 (nz (pin i "fill_sel_i") &&& nz (pin i "w0")).toNat = _
  rw [bv1_of_toNat, p_fill_sel, w_w0, andB]

private theorem w_w13 (i : In) : pin i "w13" = flagB (bitAt i.rel_live_i 0 && !bitAt i.rel_kill_i 0) := by
  change BitVec.ofNat 1 (nz ((pin2 i "rel_live_i").extractLsb' 0 1) &&& nz (pin i "w4")).toNat = _
  rw [bv1_of_toNat, p_rlive0, w_w4, andB]
private theorem w_w14 (i : In) :
    pin i "w14" = flagB (bitAt i.rel_live_i 0 && !bitAt i.rel_kill_i 0 && bitAt i.rel_last_pending_i 0) := by
  change BitVec.ofNat 1 (nz (pin i "w13") &&& nz ((pin2 i "rel_last_pending_i").extractLsb' 0 1)).toNat = _
  rw [bv1_of_toNat, w_w13, p_rlp0, andB]
private theorem w_w15 (i : In) :
    pin i "w15" = flagB (bitAt i.rel_live_i 0 && !bitAt i.rel_kill_i 0 &&
                         bitAt i.rel_last_pending_i 0 && bitAt i.rel_final_seen_i 0) := by
  change BitVec.ofNat 1 (nz (pin i "w14") &&& nz ((pin2 i "rel_final_seen_i").extractLsb' 0 1)).toNat = _
  rw [bv1_of_toNat, w_w14, p_rfs0, andB]
private theorem w_w16 (i : In) : pin i "w16" = flagB (relBit i 0) := by
  change BitVec.ofNat 1 (nz (pin i "w15") &&& nz (pin i "w5")).toNat = _
  rw [bv1_of_toNat, w_w15, w_w5, andB]; rfl

private theorem w_w17 (i : In) : pin i "w17" = flagB (bitAt i.rel_live_i 1 && !bitAt i.rel_kill_i 1) := by
  change BitVec.ofNat 1 (nz ((pin2 i "rel_live_i").extractLsb' 1 1) &&& nz (pin i "w6")).toNat = _
  rw [bv1_of_toNat, p_rlive1, w_w6, andB]
private theorem w_w18 (i : In) :
    pin i "w18" = flagB (bitAt i.rel_live_i 1 && !bitAt i.rel_kill_i 1 && bitAt i.rel_last_pending_i 1) := by
  change BitVec.ofNat 1 (nz (pin i "w17") &&& nz ((pin2 i "rel_last_pending_i").extractLsb' 1 1)).toNat = _
  rw [bv1_of_toNat, w_w17, p_rlp1, andB]
private theorem w_w19 (i : In) :
    pin i "w19" = flagB (bitAt i.rel_live_i 1 && !bitAt i.rel_kill_i 1 &&
                         bitAt i.rel_last_pending_i 1 && bitAt i.rel_final_seen_i 1) := by
  change BitVec.ofNat 1 (nz (pin i "w18") &&& nz ((pin2 i "rel_final_seen_i").extractLsb' 1 1)).toNat = _
  rw [bv1_of_toNat, w_w18, p_rfs1, andB]
private theorem w_w20 (i : In) : pin i "w20" = flagB (relBit i 1) := by
  change BitVec.ofNat 1 (nz (pin i "w19") &&& nz (pin i "w7")).toNat = _
  rw [bv1_of_toNat, w_w19, w_w7, andB]; rfl

private theorem w_sel_live (i : In) : pin i "sel_live" = flagB (sel2 (fillGroupSpec i) i.g_live_i) := by
  change BitVec.ofNat 1 (if pin i "w9" = 1 then (pin2 i "g_live_i").extractLsb' 1 1 else (pin2 i "g_live_i").extractLsb' 0 1).toNat = _
  rw [bv1_of_toNat, w_w9, p_glive1, p_glive0, muxB]; rfl
private theorem w_sel_same (i : In) : pin i "sel_same_slice" = flagB (sel2 (fillGroupSpec i) i.g_same_slice_i) := by
  change BitVec.ofNat 1 (if pin i "w9" = 1 then (pin2 i "g_same_slice_i").extractLsb' 1 1 else (pin2 i "g_same_slice_i").extractLsb' 0 1).toNat = _
  rw [bv1_of_toNat, w_w9, p_gsame1, p_gsame0, muxB]; rfl
private theorem w_sel_mbad (i : In) : pin i "sel_meta_bad" = flagB (sel2 (fillGroupSpec i) i.g_meta_bad_i) := by
  change BitVec.ofNat 1 (if pin i "w9" = 1 then (pin2 i "g_meta_bad_i").extractLsb' 1 1 else (pin2 i "g_meta_bad_i").extractLsb' 0 1).toNat = _
  rw [bv1_of_toNat, w_w9, p_gmbad1, p_gmbad0, muxB]; rfl
private theorem w_sel_dup (i : In) : pin i "sel_dup_row" = flagB (sel2 (fillGroupSpec i) i.g_dup_row_i) := by
  change BitVec.ofNat 1 (if pin i "w9" = 1 then (pin2 i "g_dup_row_i").extractLsb' 1 1 else (pin2 i "g_dup_row_i").extractLsb' 0 1).toNat = _
  rw [bv1_of_toNat, w_w9, p_gdup1, p_gdup0, muxB]; rfl
private theorem w_sel_rep (i : In) : pin i "sel_replay" = flagB (sel2 (fillGroupSpec i) i.g_replay_i) := by
  change BitVec.ofNat 1 (if pin i "w9" = 1 then (pin2 i "g_replay_i").extractLsb' 1 1 else (pin2 i "g_replay_i").extractLsb' 0 1).toNat = _
  rw [bv1_of_toNat, w_w9, p_grep1, p_grep0, muxB]; rfl
private theorem w_sel_peer (i : In) : pin i "sel_peer_inc_bsy" = flagB (sel2 (fillGroupSpec i) i.g_peer_inc_busy_i) := by
  change BitVec.ofNat 1 (if pin i "w9" = 1 then (pin2 i "g_peer_inc_busy_i").extractLsb' 1 1 else (pin2 i "g_peer_inc_busy_i").extractLsb' 0 1).toNat = _
  rw [bv1_of_toNat, w_w9, p_gpeer1, p_gpeer0, muxB]; rfl

private theorem w_w27 (i : In) : pin i "w27" = flagB (!sel2 (fillGroupSpec i) i.g_peer_inc_busy_i) := by
  change BitVec.ofNat 1 (~~~ (~~~ (if pin i "sel_peer_inc_bsy" = 0 then (1 : BitVec 1) else 0))).toNat = _
  rw [bv1_of_toNat, w_sel_peer, notEq0B]
private theorem w_w28 (i : In) :
    pin i "w28" = flagB ((!b1 i.fill_owner_ok_i || !b1 i.fill_struct_ok_i) || sel2 (fillGroupSpec i) i.g_replay_i) := by
  change BitVec.ofNat 1 (nz (pin i "w8") ||| nz (pin i "sel_replay")).toNat = _
  rw [bv1_of_toNat, w_w8, w_sel_rep, orB]
private theorem w_w29 (i : In) :
    pin i "w29" = flagB (((!b1 i.fill_owner_ok_i || !b1 i.fill_struct_ok_i) ||
                          sel2 (fillGroupSpec i) i.g_replay_i) || sel2 (fillGroupSpec i) i.g_meta_bad_i) := by
  change BitVec.ofNat 1 (nz (pin i "w28") ||| nz (pin i "sel_meta_bad")).toNat = _
  rw [bv1_of_toNat, w_w28, w_sel_mbad, orB]
private theorem w_w30 (i : In) :
    pin i "w30" = flagB ((((!b1 i.fill_owner_ok_i || !b1 i.fill_struct_ok_i) ||
                           sel2 (fillGroupSpec i) i.g_replay_i) || sel2 (fillGroupSpec i) i.g_meta_bad_i) ||
                         sel2 (fillGroupSpec i) i.g_dup_row_i) := by
  change BitVec.ofNat 1 (nz (pin i "w29") ||| nz (pin i "sel_dup_row")).toNat = _
  rw [bv1_of_toNat, w_w29, w_sel_dup, orB]
private theorem w_w31 (i : In) :
    pin i "w31" = flagB (((((!b1 i.fill_owner_ok_i || !b1 i.fill_struct_ok_i) ||
                            sel2 (fillGroupSpec i) i.g_replay_i) || sel2 (fillGroupSpec i) i.g_meta_bad_i) ||
                          sel2 (fillGroupSpec i) i.g_dup_row_i) || b1 i.stage_dup_row_i) := by
  change BitVec.ofNat 1 (nz (pin i "w30") ||| nz (pin i "stage_dup_row_i")).toNat = _
  rw [bv1_of_toNat, w_w30, p_st_dup, orB]
private theorem w_w32 (i : In) :
    pin i "w32" = flagB ((((((!b1 i.fill_owner_ok_i || !b1 i.fill_struct_ok_i) ||
                             sel2 (fillGroupSpec i) i.g_replay_i) || sel2 (fillGroupSpec i) i.g_meta_bad_i) ||
                           sel2 (fillGroupSpec i) i.g_dup_row_i) || b1 i.stage_dup_row_i) || b1 i.stage_meta_bad_i) := by
  change BitVec.ofNat 1 (nz (pin i "w31") ||| nz (pin i "stage_meta_bad_i")).toNat = _
  rw [bv1_of_toNat, w_w31, p_st_mbad, orB]
private theorem w_w33 (i : In) :
    pin i "w33" = flagB (if sel2 (fillGroupSpec i) i.g_live_i
                         then sel2 (fillGroupSpec i) i.g_same_slice_i
                         else !sel2 (fillGroupSpec i) i.g_peer_inc_busy_i) := by
  change BitVec.ofNat 1 (if pin i "sel_live" = 1 then pin i "sel_same_slice" else pin i "w27").toNat = _
  rw [bv1_of_toNat, w_sel_live, w_sel_same, w_w27, muxB]
private theorem w_w34 (i : In) :
    pin i "w34" = flagB ((b1 i.fill_sel_i && !b1 i.fill_cancel_or_flush_i) &&
                         ((((((!b1 i.fill_owner_ok_i || !b1 i.fill_struct_ok_i) ||
                              sel2 (fillGroupSpec i) i.g_replay_i) || sel2 (fillGroupSpec i) i.g_meta_bad_i) ||
                            sel2 (fillGroupSpec i) i.g_dup_row_i) || b1 i.stage_dup_row_i) || b1 i.stage_meta_bad_i)) := by
  change BitVec.ofNat 1 (nz (pin i "w12") &&& nz (pin i "w32")).toNat = _
  rw [bv1_of_toNat, w_w12, w_w32, andB]
private theorem w_w35 (i : In) : pin i "w35" = flagB (fillBadSpec i) := by
  change BitVec.ofNat 1 (nz (pin i "fill_route_bad_i") ||| nz (pin i "w34")).toNat = _
  rw [bv1_of_toNat, p_fill_rbad, w_w34, orB]; rfl
private theorem w_w36 (i : In) : pin i "w36" = flagB (!fillBadSpec i) := by
  change BitVec.ofNat 1 (~~~ (~~~ (if pin i "w35" = 0 then (1 : BitVec 1) else 0))).toNat = _
  rw [bv1_of_toNat, w_w35, notEq0B]
private theorem w_w37 (i : In) : pin i "w37" = flagB (b1 i.fill_sel_i && !fillBadSpec i) := by
  change BitVec.ofNat 1 (nz (pin i "fill_sel_i") &&& nz (pin i "w36")).toNat = _
  rw [bv1_of_toNat, p_fill_sel, w_w36, andB]
private theorem w_w38 (i : In) :
    pin i "w38" = flagB ((b1 i.fill_sel_i && !fillBadSpec i) && !b1 i.stage_valid_i) := by
  change BitVec.ofNat 1 (nz (pin i "w37") &&& nz (pin i "w3")).toNat = _
  rw [bv1_of_toNat, w_w37, w_w3, andB]
private theorem w_w39 (i : In) :
    pin i "w39" = flagB (((b1 i.fill_sel_i && !fillBadSpec i) && !b1 i.stage_valid_i) && b1 i.fill_owner_ok_i) := by
  change BitVec.ofNat 1 (nz (pin i "w38") &&& nz (pin i "fill_owner_ok_i")).toNat = _
  rw [bv1_of_toNat, w_w38, p_fill_ook, andB]
private theorem w_w40 (i : In) :
    pin i "w40" = flagB ((((b1 i.fill_sel_i && !fillBadSpec i) && !b1 i.stage_valid_i) && b1 i.fill_owner_ok_i) && b1 i.owner_ok_all_i) := by
  change BitVec.ofNat 1 (nz (pin i "w39") &&& nz (pin i "owner_ok_all_i")).toNat = _
  rw [bv1_of_toNat, w_w39, p_ook_all, andB]
private theorem w_w41 (i : In) : pin i "w41" = flagB (fillReadySpec i) := by
  change BitVec.ofNat 1 (nz (pin i "w40") &&& nz (pin i "w33")).toNat = _
  rw [bv1_of_toNat, w_w40, w_w33, andB]; rfl

private theorem val_eq_bool (b : Bool) : Val.mk 1 b.toNat = Val.bits 1 (flagB b).toNat := by
  rw [flagToNat]; cases b <;> rfl
private theorem val_eq_mac (i : In) : Val.mk 4 (macGroupSpec i) = Val.bits 4 (macGroupSpec i) := by
  unfold Val.mk macGroupSpec
  have hlt : ((BitVec.ofNat 4 i.mac_first_group_i) ^^^ (BitVec.ofNat 4 i.mac_slice_lsb_i)).toNat < 2 ^ 4 :=
    BitVec.isLt _
  rw [Nat.mod_eq_of_lt hlt]
private theorem val_eq_rel (i : In) : Val.mk 2 (releaseSpec i) = Val.bits 2 (releaseSpec i) := by
  unfold Val.mk releaseSpec
  cases relBit i 0 <;> cases relBit i 1 <;> rfl

private theorem vr_bool (b : Bool) : ValueRefines (Val.mk 1 b.toNat) (Val.bits 1 (flagB b).toNat) := by
  rw [val_eq_bool]; exact ⟨rfl, rfl⟩
private theorem vr_mac (i : In) : ValueRefines (Val.mk 4 (macGroupSpec i)) (Val.bits 4 (macGroupSpec i)) := by
  rw [val_eq_mac]; exact ⟨rfl, rfl⟩
private theorem vr_rel (i : In) : ValueRefines (Val.mk 2 (releaseSpec i)) (Val.bits 2 (releaseSpec i)) := by
  rw [val_eq_rel]; exact ⟨rfl, rfl⟩

-- Architectural safety corollaries on the proven spec
theorem live_group_never_overwritten_by_other_chain (i : In)
    (hlive : sel2 (fillGroupSpec i) i.g_live_i = true)
    (hdiff : sel2 (fillGroupSpec i) i.g_same_slice_i = false) :
    fillReadySpec i = false := by
  simp [fillReadySpec, hlive, hdiff]

theorem release_requires_vmert_and_no_other_refs (i : In) (k : Nat)
    (h : bitAt i.rel_final_seen_i k = false ∨ bitAt i.rel_other_refs_i k = true) :
    relBit i k = false := by
  rcases h with h1 | h2
  · simp [relBit, h1]
  · simp [relBit, h2]

theorem correct : Refines FrozenContract.spec (FrozenContract.model impl) := by
  have _w := behavioral_witnesses
  apply Certificate.refines
  refine {timebase := rfl, relation := fun _ _ => True, init := fun _ => trivial,
          step := fun _ _ _ _ _ => trivial, observe := ?_}
  intro _ t i o _
  let j := FrozenContract.normalizeInput i
  change OutputsRefine (observe j)
    [("fill_group_o", Val.bits 1 (pin j "w9").toNat),
     ("mac_group_o", Val.bits 4 (pin4 j "w10").toNat),
     ("rs_group_o", Val.bits 1 (pin j "w11").toNat),
     ("fill_bad_o", Val.bits 1 (pin j "w35").toNat),
     ("fill_ready_o", Val.bits 1 (pin j "w41").toNat),
     ("release_o", Val.bits 2 ((pin j "w20") ++ (pin j "w16")).toNat)]
  rw [w_w9, w_w10, w_w11, w_w35, w_w41, w_w20, w_w16, concat_flags]
  simp only [observe, OutputsRefine, all₂_cons, all₂_nil, true_and, and_true]
  exact ⟨vr_bool _, vr_mac j, vr_bool _, vr_bool _, vr_bool _, vr_rel j⟩

end CuV4OperandGroupGate
