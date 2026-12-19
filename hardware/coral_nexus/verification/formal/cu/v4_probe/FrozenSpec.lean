import SpecIR.Machine
namespace SpecIR.Gen

structure In where
  pe_valid_i : Nat
  pe_flush_i : Nat
  pe_cancel_i : Nat
  pe_bf16_i : Nat
  pe_mask_nz_i : Nat
  pe_preload_i : Nat
  st_no_parent_i : Nat
  st_missing_row_i : Nat
  st_am_seed_i : Nat
  st_issue_i : Nat
  st_rs_rob_i : Nat
  st_return_i : Nat
  st_vrf_lsu_i : Nat
  st_bank_i : Nat
  st_mfe_i : Nat
  st_credit_i : Nat
  deriving Repr, Inhabited

def renderIn (i : In) : List (String × Val) :=
  [("pe_valid_i", Val.mk 1 i.pe_valid_i),
   ("pe_flush_i", Val.mk 1 i.pe_flush_i),
   ("pe_cancel_i", Val.mk 1 i.pe_cancel_i),
   ("pe_bf16_i", Val.mk 1 i.pe_bf16_i),
   ("pe_mask_nz_i", Val.mk 1 i.pe_mask_nz_i),
   ("pe_preload_i", Val.mk 1 i.pe_preload_i),
   ("st_no_parent_i", Val.mk 1 i.st_no_parent_i),
   ("st_missing_row_i", Val.mk 1 i.st_missing_row_i),
   ("st_am_seed_i", Val.mk 1 i.st_am_seed_i),
   ("st_issue_i", Val.mk 1 i.st_issue_i),
   ("st_rs_rob_i", Val.mk 1 i.st_rs_rob_i),
   ("st_return_i", Val.mk 1 i.st_return_i),
   ("st_vrf_lsu_i", Val.mk 1 i.st_vrf_lsu_i),
   ("st_bank_i", Val.mk 1 i.st_bank_i),
   ("st_mfe_i", Val.mk 1 i.st_mfe_i),
   ("st_credit_i", Val.mk 1 i.st_credit_i)]

def suite : List (List In) := []
private def on (n : Nat) := n % 2 == 1
private def bval (n : Nat) : Nat := n % 2

-- V4-08 §6 read-only probe pack specification (cu_v4_control_and_probe.yaml):
--   effective_work_o = valid && !flush && !cancel && bf16 && mask_nz
--   source_delivery_preload_o = effective_work && preload
--   source_delivery_vrf_o = effective_work && !preload (never forges preload)
--   diag_zero_or_cancel_o = valid && !effective_work (separates zero-mask/cancelled accepts)
--   stall_bits_o[9:0] = exact canonical 10-bit packing [credit..no_parent]
--   any_stall_o = (stall_bits_o != 0)
def observe (i : In) : List (String × Val) :=
  let eff : Bool :=
    on i.pe_valid_i && !on i.pe_flush_i && !on i.pe_cancel_i &&
    on i.pe_bf16_i && on i.pe_mask_nz_i
  let pre : Bool := eff && on i.pe_preload_i
  let vrf : Bool := eff && !on i.pe_preload_i
  let diag : Bool := on i.pe_valid_i && !eff
  let stalls : Nat :=
    bval i.st_no_parent_i +
    2 * bval i.st_missing_row_i +
    4 * bval i.st_am_seed_i +
    8 * bval i.st_issue_i +
    16 * bval i.st_rs_rob_i +
    32 * bval i.st_return_i +
    64 * bval i.st_vrf_lsu_i +
    128 * bval i.st_bank_i +
    256 * bval i.st_mfe_i +
    512 * bval i.st_credit_i
  let anyStall : Bool := stalls != 0
  [("effective_work_o", Val.mk 1 eff.toNat),
   ("source_delivery_preload_o", Val.mk 1 pre.toNat),
   ("source_delivery_vrf_o", Val.mk 1 vrf.toNat),
   ("diag_zero_or_cancel_o", Val.mk 1 diag.toNat),
   ("stall_bits_o", Val.mk 10 stalls),
   ("any_stall_o", Val.mk 1 anyStall.toNat)]

def spec : Design Unit In :=
  {name := "cu_v4_probe_pack", renderIn, machine := {init := (), step := fun _ _ => (), out := fun _ => observe}}
end SpecIR.Gen
