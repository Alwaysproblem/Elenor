import SpecIR.Machine

/- V4-11 frozen observational specification for `cu_v4_source_lock_gate`:
   unified external/local source-lock authorization, ordinary-VLE bypass,
   response verification, last-reader release, and age-gated store-block leaf. -/
namespace SpecIR.Gen

structure In where
  ctx_current_i : Nat
  req_fire_i : Nat
  in_preload_pc_i : Nat
  side_kind_i : Nat
  lock_valid_i : Nat
  lock_kind_i : Nat
  lock_done_now_i : Nat
  deps_met_i : Nat
  deps_latched_i : Nat
  lock_active_i : Nat
  rem_nz_i : Nat
  overlap_conflict_i : Nat
  ext_valid_i : Nat
  ext_waited_i : Nat
  ext_unclaimed_i : Nat
  ext_ver_match_i : Nat
  ext_unclaimed_active_phase_i : Nat
  local_row_cov_i : Nat
  geom_win_ok_i : Nat
  store_older_i : Nat
  fill_fire_i : Nat
  rem_is_one_i : Nat
  deriving Repr, Inhabited

def renderIn (i : In) : List (String × Val) :=
  [("ctx_current_i", Val.mk 1 i.ctx_current_i),
   ("req_fire_i", Val.mk 1 i.req_fire_i),
   ("in_preload_pc_i", Val.mk 1 i.in_preload_pc_i),
   ("side_kind_i", Val.mk 1 i.side_kind_i),
   ("lock_valid_i", Val.mk 1 i.lock_valid_i),
   ("lock_kind_i", Val.mk 1 i.lock_kind_i),
   ("lock_done_now_i", Val.mk 1 i.lock_done_now_i),
   ("deps_met_i", Val.mk 1 i.deps_met_i),
   ("deps_latched_i", Val.mk 1 i.deps_latched_i),
   ("lock_active_i", Val.mk 1 i.lock_active_i),
   ("rem_nz_i", Val.mk 1 i.rem_nz_i),
   ("overlap_conflict_i", Val.mk 1 i.overlap_conflict_i),
   ("ext_valid_i", Val.mk 1 i.ext_valid_i),
   ("ext_waited_i", Val.mk 1 i.ext_waited_i),
   ("ext_unclaimed_i", Val.mk 1 i.ext_unclaimed_i),
   ("ext_ver_match_i", Val.mk 1 i.ext_ver_match_i),
   ("ext_unclaimed_active_phase_i", Val.mk 1 i.ext_unclaimed_active_phase_i),
   ("local_row_cov_i", Val.mk 1 i.local_row_cov_i),
   ("geom_win_ok_i", Val.mk 1 i.geom_win_ok_i),
   ("store_older_i", Val.mk 1 i.store_older_i),
   ("fill_fire_i", Val.mk 1 i.fill_fire_i),
   ("rem_is_one_i", Val.mk 1 i.rem_is_one_i)]

def suite : List (List In) := []

def b1 (n : Nat) : Bool := decide (n % 2 = 1)

def kindMatch (i : In) : Bool :=
  b1 i.lock_valid_i && (b1 i.side_kind_i == b1 i.lock_kind_i)

def extCanCont (i : In) : Bool :=
  b1 i.lock_active_i && b1 i.rem_nz_i && b1 i.ext_valid_i &&
  b1 i.ext_ver_match_i && b1 i.deps_latched_i

def extCanInit (i : In) : Bool :=
  !b1 i.lock_active_i && !b1 i.lock_done_now_i && !b1 i.overlap_conflict_i &&
  b1 i.ext_valid_i && b1 i.ext_waited_i && b1 i.ext_unclaimed_i && b1 i.deps_met_i

def locCanCont (i : In) : Bool :=
  b1 i.lock_active_i && b1 i.rem_nz_i && b1 i.deps_latched_i

def locCanInit (i : In) : Bool :=
  !b1 i.lock_active_i && !b1 i.lock_done_now_i && !b1 i.overlap_conflict_i && b1 i.deps_met_i

def reqOk (i : In) : Bool :=
  kindMatch i && b1 i.geom_win_ok_i &&
  ((!b1 i.lock_kind_i && (extCanCont i || extCanInit i)) ||
   (b1 i.lock_kind_i && (locCanCont i || locCanInit i)))

def bypassSpec (i : In) : Bool :=
  b1 i.req_fire_i && b1 i.ctx_current_i && !b1 i.in_preload_pc_i

def reqAuthSpec (i : In) : Bool :=
  b1 i.req_fire_i && b1 i.ctx_current_i && b1 i.in_preload_pc_i && reqOk i

def reqFaultSpec (i : In) : Bool :=
  b1 i.req_fire_i && b1 i.ctx_current_i && b1 i.in_preload_pc_i && !reqOk i

def rspAuthSpec (i : In) : Bool :=
  b1 i.ctx_current_i && kindMatch i && b1 i.lock_active_i &&
  b1 i.rem_nz_i && b1 i.deps_latched_i &&
  (if !b1 i.lock_kind_i then (b1 i.ext_valid_i && b1 i.ext_ver_match_i)
   else b1 i.local_row_cov_i)

def releaseSpec (i : In) : Bool :=
  b1 i.fill_fire_i && b1 i.lock_active_i && b1 i.rem_is_one_i

def storeBlockSpec (i : In) : Bool :=
  b1 i.ctx_current_i &&
  (if b1 i.lock_active_i then (!b1 i.lock_kind_i || !b1 i.store_older_i)
   else (!b1 i.lock_kind_i && !b1 i.lock_done_now_i && b1 i.ext_unclaimed_active_phase_i))

def observe (i : In) : List (String × Val) :=
  [("bypass_o", Val.mk 1 (bypassSpec i).toNat),
   ("req_auth_o", Val.mk 1 (reqAuthSpec i).toNat),
   ("req_fault_o", Val.mk 1 (reqFaultSpec i).toNat),
   ("rsp_auth_o", Val.mk 1 (rspAuthSpec i).toNat),
   ("release_o", Val.mk 1 (releaseSpec i).toNat),
   ("store_block_o", Val.mk 1 (storeBlockSpec i).toNat)]

def spec : Design Unit In :=
  {name := "cu_v4_source_lock_gate", renderIn,
   machine := {init := (), step := fun _ _ => (), out := fun _ => observe}}

end SpecIR.Gen
