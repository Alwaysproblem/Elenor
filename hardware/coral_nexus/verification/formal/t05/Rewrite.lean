import Imported
import FrozenContract
open SpecIR SpecIR.Gen FrozenRefinement LeanRTL V2LeanImported
set_option maxRecDepth 1048576
set_option maxHeartbeats 16000000
namespace Writeback
private def pin (i : In) (w : Nat) (n : String) : BitVec w :=
  BitVec.ofNat w ((impl.environment [] (inputValues Gen.spec i) (fun _ => 0)) n)
private theorem physical (w n : Nat) : BitVec.ofNat w (n % 2^w) = BitVec.ofNat w n := by
  apply BitVec.eq_of_toNat_eq
  simp only [BitVec.toNat_ofNat, Nat.mod_mod]
private theorem control (n : Nat) : BitVec.ofNat 1 n = (if n % 2 == 1 then 1 else 0) := by
  apply BitVec.eq_of_toNat_eq
  rcases Nat.mod_two_eq_zero_or_one n with h | h <;> simp [h, BitVec.toNat_ofNat]
private theorem inp0 (i : In) : pin i 32 "io_in_0_bits_data" = BitVec.ofNat 32 i.io_in_0_bits_data := by
  change BitVec.ofNat 32 (i.io_in_0_bits_data % (2^32)) = _
  exact physical 32 i.io_in_0_bits_data
private theorem inp1 (i : In) : pin i 16 "io_in_0_bits_owner_ctx_generation" = BitVec.ofNat 16 i.io_in_0_bits_owner_ctx_generation := by
  change BitVec.ofNat 16 (i.io_in_0_bits_owner_ctx_generation % (2^16)) = _
  exact physical 16 i.io_in_0_bits_owner_ctx_generation
private theorem inp2 (i : In) : pin i 1 "io_in_0_bits_owner_ctx_slot" = BitVec.ofNat 1 i.io_in_0_bits_owner_ctx_slot := by
  change BitVec.ofNat 1 (i.io_in_0_bits_owner_ctx_slot % (2^1)) = _
  exact physical 1 i.io_in_0_bits_owner_ctx_slot
private theorem inp3 (i : In) : pin i 1 "io_in_0_valid" = (if i.io_in_0_valid % 2 == 1 then 1 else 0) := by
  change BitVec.ofNat 1 (i.io_in_0_valid % (2^1)) = _
  exact (physical 1 i.io_in_0_valid).trans (control _)
private theorem inp4 (i : In) : pin i 5 "io_in_1_bits_addr" = BitVec.ofNat 5 i.io_in_1_bits_addr := by
  change BitVec.ofNat 5 (i.io_in_1_bits_addr % (2^5)) = _
  exact physical 5 i.io_in_1_bits_addr
private theorem inp5 (i : In) : pin i 32 "io_in_1_bits_data" = BitVec.ofNat 32 i.io_in_1_bits_data := by
  change BitVec.ofNat 32 (i.io_in_1_bits_data % (2^32)) = _
  exact physical 32 i.io_in_1_bits_data
private theorem inp6 (i : In) : pin i 16 "io_in_1_bits_owner_ctx_generation" = BitVec.ofNat 16 i.io_in_1_bits_owner_ctx_generation := by
  change BitVec.ofNat 16 (i.io_in_1_bits_owner_ctx_generation % (2^16)) = _
  exact physical 16 i.io_in_1_bits_owner_ctx_generation
private theorem inp7 (i : In) : pin i 1 "io_in_1_bits_owner_ctx_slot" = BitVec.ofNat 1 i.io_in_1_bits_owner_ctx_slot := by
  change BitVec.ofNat 1 (i.io_in_1_bits_owner_ctx_slot % (2^1)) = _
  exact physical 1 i.io_in_1_bits_owner_ctx_slot
private theorem inp8 (i : In) : pin i 32 "io_in_1_bits_owner_owner_op_seq" = BitVec.ofNat 32 i.io_in_1_bits_owner_owner_op_seq := by
  change BitVec.ofNat 32 (i.io_in_1_bits_owner_owner_op_seq % (2^32)) = _
  exact physical 32 i.io_in_1_bits_owner_owner_op_seq
private theorem inp10 (i : In) : pin i 1 "io_in_1_valid" = (if i.io_in_1_valid % 2 == 1 then 1 else 0) := by
  change BitVec.ofNat 1 (i.io_in_1_valid % (2^1)) = _
  exact (physical 1 i.io_in_1_valid).trans (control _)
private theorem inp11 (i : In) : pin i 5 "io_in_2_bits_addr" = BitVec.ofNat 5 i.io_in_2_bits_addr := by
  change BitVec.ofNat 5 (i.io_in_2_bits_addr % (2^5)) = _
  exact physical 5 i.io_in_2_bits_addr
private theorem inp12 (i : In) : pin i 32 "io_in_2_bits_data" = BitVec.ofNat 32 i.io_in_2_bits_data := by
  change BitVec.ofNat 32 (i.io_in_2_bits_data % (2^32)) = _
  exact physical 32 i.io_in_2_bits_data
private theorem inp13 (i : In) : pin i 16 "io_in_2_bits_owner_ctx_generation" = BitVec.ofNat 16 i.io_in_2_bits_owner_ctx_generation := by
  change BitVec.ofNat 16 (i.io_in_2_bits_owner_ctx_generation % (2^16)) = _
  exact physical 16 i.io_in_2_bits_owner_ctx_generation
private theorem inp14 (i : In) : pin i 1 "io_in_2_bits_owner_ctx_slot" = BitVec.ofNat 1 i.io_in_2_bits_owner_ctx_slot := by
  change BitVec.ofNat 1 (i.io_in_2_bits_owner_ctx_slot % (2^1)) = _
  exact physical 1 i.io_in_2_bits_owner_ctx_slot
private theorem inp15 (i : In) : pin i 32 "io_in_2_bits_owner_owner_op_seq" = BitVec.ofNat 32 i.io_in_2_bits_owner_owner_op_seq := by
  change BitVec.ofNat 32 (i.io_in_2_bits_owner_owner_op_seq % (2^32)) = _
  exact physical 32 i.io_in_2_bits_owner_owner_op_seq
private theorem inp17 (i : In) : pin i 1 "io_in_2_valid" = (if i.io_in_2_valid % 2 == 1 then 1 else 0) := by
  change BitVec.ofNat 1 (i.io_in_2_valid % (2^1)) = _
  exact (physical 1 i.io_in_2_valid).trans (control _)
private theorem inp18 (i : In) : pin i 5 "io_in_3_bits_addr" = BitVec.ofNat 5 i.io_in_3_bits_addr := by
  change BitVec.ofNat 5 (i.io_in_3_bits_addr % (2^5)) = _
  exact physical 5 i.io_in_3_bits_addr
private theorem inp19 (i : In) : pin i 32 "io_in_3_bits_data" = BitVec.ofNat 32 i.io_in_3_bits_data := by
  change BitVec.ofNat 32 (i.io_in_3_bits_data % (2^32)) = _
  exact physical 32 i.io_in_3_bits_data
private theorem inp20 (i : In) : pin i 16 "io_in_3_bits_owner_ctx_generation" = BitVec.ofNat 16 i.io_in_3_bits_owner_ctx_generation := by
  change BitVec.ofNat 16 (i.io_in_3_bits_owner_ctx_generation % (2^16)) = _
  exact physical 16 i.io_in_3_bits_owner_ctx_generation
private theorem inp21 (i : In) : pin i 1 "io_in_3_bits_owner_ctx_slot" = BitVec.ofNat 1 i.io_in_3_bits_owner_ctx_slot := by
  change BitVec.ofNat 1 (i.io_in_3_bits_owner_ctx_slot % (2^1)) = _
  exact physical 1 i.io_in_3_bits_owner_ctx_slot
private theorem inp22 (i : In) : pin i 32 "io_in_3_bits_owner_owner_op_seq" = BitVec.ofNat 32 i.io_in_3_bits_owner_owner_op_seq := by
  change BitVec.ofNat 32 (i.io_in_3_bits_owner_owner_op_seq % (2^32)) = _
  exact physical 32 i.io_in_3_bits_owner_owner_op_seq
private theorem inp24 (i : In) : pin i 1 "io_in_3_valid" = (if i.io_in_3_valid % 2 == 1 then 1 else 0) := by
  change BitVec.ofNat 1 (i.io_in_3_valid % (2^1)) = _
  exact (physical 1 i.io_in_3_valid).trans (control _)
private theorem inp25 (i : In) : pin i 5 "io_in_4_bits_addr" = BitVec.ofNat 5 i.io_in_4_bits_addr := by
  change BitVec.ofNat 5 (i.io_in_4_bits_addr % (2^5)) = _
  exact physical 5 i.io_in_4_bits_addr
private theorem inp26 (i : In) : pin i 32 "io_in_4_bits_data" = BitVec.ofNat 32 i.io_in_4_bits_data := by
  change BitVec.ofNat 32 (i.io_in_4_bits_data % (2^32)) = _
  exact physical 32 i.io_in_4_bits_data
private theorem inp27 (i : In) : pin i 16 "io_in_4_bits_owner_ctx_generation" = BitVec.ofNat 16 i.io_in_4_bits_owner_ctx_generation := by
  change BitVec.ofNat 16 (i.io_in_4_bits_owner_ctx_generation % (2^16)) = _
  exact physical 16 i.io_in_4_bits_owner_ctx_generation
private theorem inp28 (i : In) : pin i 1 "io_in_4_bits_owner_ctx_slot" = BitVec.ofNat 1 i.io_in_4_bits_owner_ctx_slot := by
  change BitVec.ofNat 1 (i.io_in_4_bits_owner_ctx_slot % (2^1)) = _
  exact physical 1 i.io_in_4_bits_owner_ctx_slot
private theorem inp29 (i : In) : pin i 32 "io_in_4_bits_owner_owner_op_seq" = BitVec.ofNat 32 i.io_in_4_bits_owner_owner_op_seq := by
  change BitVec.ofNat 32 (i.io_in_4_bits_owner_owner_op_seq % (2^32)) = _
  exact physical 32 i.io_in_4_bits_owner_owner_op_seq
private theorem inp31 (i : In) : pin i 1 "io_in_4_valid" = (if i.io_in_4_valid % 2 == 1 then 1 else 0) := by
  change BitVec.ofNat 1 (i.io_in_4_valid % (2^1)) = _
  exact (physical 1 i.io_in_4_valid).trans (control _)
private theorem inp32 (i : In) : pin i 5 "io_in_5_bits_addr" = BitVec.ofNat 5 i.io_in_5_bits_addr := by
  change BitVec.ofNat 5 (i.io_in_5_bits_addr % (2^5)) = _
  exact physical 5 i.io_in_5_bits_addr
private theorem inp33 (i : In) : pin i 32 "io_in_5_bits_data" = BitVec.ofNat 32 i.io_in_5_bits_data := by
  change BitVec.ofNat 32 (i.io_in_5_bits_data % (2^32)) = _
  exact physical 32 i.io_in_5_bits_data
private theorem inp34 (i : In) : pin i 16 "io_in_5_bits_owner_ctx_generation" = BitVec.ofNat 16 i.io_in_5_bits_owner_ctx_generation := by
  change BitVec.ofNat 16 (i.io_in_5_bits_owner_ctx_generation % (2^16)) = _
  exact physical 16 i.io_in_5_bits_owner_ctx_generation
private theorem inp35 (i : In) : pin i 1 "io_in_5_bits_owner_ctx_slot" = BitVec.ofNat 1 i.io_in_5_bits_owner_ctx_slot := by
  change BitVec.ofNat 1 (i.io_in_5_bits_owner_ctx_slot % (2^1)) = _
  exact physical 1 i.io_in_5_bits_owner_ctx_slot
private theorem inp37 (i : In) : pin i 1 "io_in_5_valid" = (if i.io_in_5_valid % 2 == 1 then 1 else 0) := by
  change BitVec.ofNat 1 (i.io_in_5_valid % (2^1)) = _
  exact (physical 1 i.io_in_5_valid).trans (control _)
private theorem wire0 (i : In) : pin i 1 "w0" = (~~~ (pin i 1 "io_in_0_valid")) := by
  change BitVec.ofNat 1 ((~~~ (pin i 1 "io_in_0_valid")) : BitVec 1).toNat = _
  exact BitVec.ofNat_toNat 1 _
private theorem wire1 (i : In) : pin i 1 "_grant_T" = ((pin i 1 "io_in_0_valid") ||| (pin i 1 "io_in_1_valid")) := by
  change BitVec.ofNat 1 (((pin i 1 "io_in_0_valid") ||| (pin i 1 "io_in_1_valid")) : BitVec 1).toNat = _
  exact BitVec.ofNat_toNat 1 _
private theorem wire2 (i : In) : pin i 1 "_grant_T_1" = ((pin i 1 "_grant_T") ||| (pin i 1 "io_in_2_valid")) := by
  change BitVec.ofNat 1 (((pin i 1 "_grant_T") ||| (pin i 1 "io_in_2_valid")) : BitVec 1).toNat = _
  exact BitVec.ofNat_toNat 1 _
private theorem wire3 (i : In) : pin i 1 "_grant_T_2" = ((pin i 1 "_grant_T_1") ||| (pin i 1 "io_in_3_valid")) := by
  change BitVec.ofNat 1 (((pin i 1 "_grant_T_1") ||| (pin i 1 "io_in_3_valid")) : BitVec 1).toNat = _
  exact BitVec.ofNat_toNat 1 _
private theorem wire4 (i : In) : pin i 1 "_io_out_valid_T" = ((pin i 1 "_grant_T_2") ||| (pin i 1 "io_in_4_valid")) := by
  change BitVec.ofNat 1 (((pin i 1 "_grant_T_2") ||| (pin i 1 "io_in_4_valid")) : BitVec 1).toNat = _
  exact BitVec.ofNat_toNat 1 _
private theorem wire5 (i : In) : pin i 1 "w5" = ((pin i 1 "_io_out_valid_T") ||| (pin i 1 "io_in_5_valid")) := by
  change BitVec.ofNat 1 (((pin i 1 "_io_out_valid_T") ||| (pin i 1 "io_in_5_valid")) : BitVec 1).toNat = _
  exact BitVec.ofNat_toNat 1 _
private theorem wire6 (i : In) : pin i 32 "w6" = (if (pin i 1 "io_in_4_valid") = 1 then (pin i 32 "io_in_4_bits_owner_owner_op_seq") else (BitVec.ofNat 32 0)) := by
  change BitVec.ofNat 32 ((if (pin i 1 "io_in_4_valid") = 1 then (pin i 32 "io_in_4_bits_owner_owner_op_seq") else (BitVec.ofNat 32 0)) : BitVec 32).toNat = _
  exact BitVec.ofNat_toNat 32 _
private theorem wire7 (i : In) : pin i 5 "w7" = (if (pin i 1 "io_in_4_valid") = 1 then (pin i 5 "io_in_4_bits_addr") else (pin i 5 "io_in_5_bits_addr")) := by
  change BitVec.ofNat 5 ((if (pin i 1 "io_in_4_valid") = 1 then (pin i 5 "io_in_4_bits_addr") else (pin i 5 "io_in_5_bits_addr")) : BitVec 5).toNat = _
  exact BitVec.ofNat_toNat 5 _
private theorem wire8 (i : In) : pin i 32 "w8" = (if (pin i 1 "io_in_4_valid") = 1 then (pin i 32 "io_in_4_bits_data") else (pin i 32 "io_in_5_bits_data")) := by
  change BitVec.ofNat 32 ((if (pin i 1 "io_in_4_valid") = 1 then (pin i 32 "io_in_4_bits_data") else (pin i 32 "io_in_5_bits_data")) : BitVec 32).toNat = _
  exact BitVec.ofNat_toNat 32 _
private theorem wire9 (i : In) : pin i 1 "w9" = (if (pin i 1 "io_in_4_valid") = 1 then (pin i 1 "io_in_4_bits_owner_ctx_slot") else (pin i 1 "io_in_5_bits_owner_ctx_slot")) := by
  change BitVec.ofNat 1 ((if (pin i 1 "io_in_4_valid") = 1 then (pin i 1 "io_in_4_bits_owner_ctx_slot") else (pin i 1 "io_in_5_bits_owner_ctx_slot")) : BitVec 1).toNat = _
  exact BitVec.ofNat_toNat 1 _
private theorem wire10 (i : In) : pin i 16 "w10" = (if (pin i 1 "io_in_4_valid") = 1 then (pin i 16 "io_in_4_bits_owner_ctx_generation") else (pin i 16 "io_in_5_bits_owner_ctx_generation")) := by
  change BitVec.ofNat 16 ((if (pin i 1 "io_in_4_valid") = 1 then (pin i 16 "io_in_4_bits_owner_ctx_generation") else (pin i 16 "io_in_5_bits_owner_ctx_generation")) : BitVec 16).toNat = _
  exact BitVec.ofNat_toNat 16 _
private theorem wire11 (i : In) : pin i 1 "w11" = (~~~ (pin i 1 "_grant_T")) := by
  change BitVec.ofNat 1 ((~~~ (pin i 1 "_grant_T")) : BitVec 1).toNat = _
  exact BitVec.ofNat_toNat 1 _
private theorem wire12 (i : In) : pin i 1 "w12" = (~~~ (pin i 1 "_grant_T_1")) := by
  change BitVec.ofNat 1 ((~~~ (pin i 1 "_grant_T_1")) : BitVec 1).toNat = _
  exact BitVec.ofNat_toNat 1 _
private theorem wire13 (i : In) : pin i 1 "w13" = (~~~ (pin i 1 "_grant_T_2")) := by
  change BitVec.ofNat 1 ((~~~ (pin i 1 "_grant_T_2")) : BitVec 1).toNat = _
  exact BitVec.ofNat_toNat 1 _
private theorem wire14 (i : In) : pin i 1 "w14" = (~~~ (pin i 1 "_io_out_valid_T")) := by
  change BitVec.ofNat 1 ((~~~ (pin i 1 "_io_out_valid_T")) : BitVec 1).toNat = _
  exact BitVec.ofNat_toNat 1 _
private theorem wire15 (i : In) : pin i 32 "w15" = (if (pin i 1 "io_in_3_valid") = 1 then (pin i 32 "io_in_3_bits_owner_owner_op_seq") else (pin i 32 "w6")) := by
  change BitVec.ofNat 32 ((if (pin i 1 "io_in_3_valid") = 1 then (pin i 32 "io_in_3_bits_owner_owner_op_seq") else (pin i 32 "w6")) : BitVec 32).toNat = _
  exact BitVec.ofNat_toNat 32 _
private theorem wire16 (i : In) : pin i 5 "w16" = (if (pin i 1 "io_in_3_valid") = 1 then (pin i 5 "io_in_3_bits_addr") else (pin i 5 "w7")) := by
  change BitVec.ofNat 5 ((if (pin i 1 "io_in_3_valid") = 1 then (pin i 5 "io_in_3_bits_addr") else (pin i 5 "w7")) : BitVec 5).toNat = _
  exact BitVec.ofNat_toNat 5 _
private theorem wire17 (i : In) : pin i 32 "w17" = (if (pin i 1 "io_in_3_valid") = 1 then (pin i 32 "io_in_3_bits_data") else (pin i 32 "w8")) := by
  change BitVec.ofNat 32 ((if (pin i 1 "io_in_3_valid") = 1 then (pin i 32 "io_in_3_bits_data") else (pin i 32 "w8")) : BitVec 32).toNat = _
  exact BitVec.ofNat_toNat 32 _
private theorem wire18 (i : In) : pin i 1 "w18" = (if (pin i 1 "io_in_3_valid") = 1 then (pin i 1 "io_in_3_bits_owner_ctx_slot") else (pin i 1 "w9")) := by
  change BitVec.ofNat 1 ((if (pin i 1 "io_in_3_valid") = 1 then (pin i 1 "io_in_3_bits_owner_ctx_slot") else (pin i 1 "w9")) : BitVec 1).toNat = _
  exact BitVec.ofNat_toNat 1 _
private theorem wire19 (i : In) : pin i 16 "w19" = (if (pin i 1 "io_in_3_valid") = 1 then (pin i 16 "io_in_3_bits_owner_ctx_generation") else (pin i 16 "w10")) := by
  change BitVec.ofNat 16 ((if (pin i 1 "io_in_3_valid") = 1 then (pin i 16 "io_in_3_bits_owner_ctx_generation") else (pin i 16 "w10")) : BitVec 16).toNat = _
  exact BitVec.ofNat_toNat 16 _
private theorem wire20 (i : In) : pin i 32 "w20" = (if (pin i 1 "io_in_2_valid") = 1 then (pin i 32 "io_in_2_bits_owner_owner_op_seq") else (pin i 32 "w15")) := by
  change BitVec.ofNat 32 ((if (pin i 1 "io_in_2_valid") = 1 then (pin i 32 "io_in_2_bits_owner_owner_op_seq") else (pin i 32 "w15")) : BitVec 32).toNat = _
  exact BitVec.ofNat_toNat 32 _
private theorem wire21 (i : In) : pin i 5 "w21" = (if (pin i 1 "io_in_2_valid") = 1 then (pin i 5 "io_in_2_bits_addr") else (pin i 5 "w16")) := by
  change BitVec.ofNat 5 ((if (pin i 1 "io_in_2_valid") = 1 then (pin i 5 "io_in_2_bits_addr") else (pin i 5 "w16")) : BitVec 5).toNat = _
  exact BitVec.ofNat_toNat 5 _
private theorem wire22 (i : In) : pin i 32 "w22" = (if (pin i 1 "io_in_2_valid") = 1 then (pin i 32 "io_in_2_bits_data") else (pin i 32 "w17")) := by
  change BitVec.ofNat 32 ((if (pin i 1 "io_in_2_valid") = 1 then (pin i 32 "io_in_2_bits_data") else (pin i 32 "w17")) : BitVec 32).toNat = _
  exact BitVec.ofNat_toNat 32 _
private theorem wire23 (i : In) : pin i 1 "w23" = (if (pin i 1 "io_in_2_valid") = 1 then (pin i 1 "io_in_2_bits_owner_ctx_slot") else (pin i 1 "w18")) := by
  change BitVec.ofNat 1 ((if (pin i 1 "io_in_2_valid") = 1 then (pin i 1 "io_in_2_bits_owner_ctx_slot") else (pin i 1 "w18")) : BitVec 1).toNat = _
  exact BitVec.ofNat_toNat 1 _
private theorem wire24 (i : In) : pin i 16 "w24" = (if (pin i 1 "io_in_2_valid") = 1 then (pin i 16 "io_in_2_bits_owner_ctx_generation") else (pin i 16 "w19")) := by
  change BitVec.ofNat 16 ((if (pin i 1 "io_in_2_valid") = 1 then (pin i 16 "io_in_2_bits_owner_ctx_generation") else (pin i 16 "w19")) : BitVec 16).toNat = _
  exact BitVec.ofNat_toNat 16 _
private theorem wire25 (i : In) : pin i 32 "w25" = (if (pin i 1 "io_in_1_valid") = 1 then (pin i 32 "io_in_1_bits_owner_owner_op_seq") else (pin i 32 "w20")) := by
  change BitVec.ofNat 32 ((if (pin i 1 "io_in_1_valid") = 1 then (pin i 32 "io_in_1_bits_owner_owner_op_seq") else (pin i 32 "w20")) : BitVec 32).toNat = _
  exact BitVec.ofNat_toNat 32 _
private theorem wire26 (i : In) : pin i 5 "w26" = (if (pin i 1 "io_in_1_valid") = 1 then (pin i 5 "io_in_1_bits_addr") else (pin i 5 "w21")) := by
  change BitVec.ofNat 5 ((if (pin i 1 "io_in_1_valid") = 1 then (pin i 5 "io_in_1_bits_addr") else (pin i 5 "w21")) : BitVec 5).toNat = _
  exact BitVec.ofNat_toNat 5 _
private theorem wire27 (i : In) : pin i 32 "w27" = (if (pin i 1 "io_in_1_valid") = 1 then (pin i 32 "io_in_1_bits_data") else (pin i 32 "w22")) := by
  change BitVec.ofNat 32 ((if (pin i 1 "io_in_1_valid") = 1 then (pin i 32 "io_in_1_bits_data") else (pin i 32 "w22")) : BitVec 32).toNat = _
  exact BitVec.ofNat_toNat 32 _
private theorem wire28 (i : In) : pin i 1 "w28" = (if (pin i 1 "io_in_1_valid") = 1 then (pin i 1 "io_in_1_bits_owner_ctx_slot") else (pin i 1 "w23")) := by
  change BitVec.ofNat 1 ((if (pin i 1 "io_in_1_valid") = 1 then (pin i 1 "io_in_1_bits_owner_ctx_slot") else (pin i 1 "w23")) : BitVec 1).toNat = _
  exact BitVec.ofNat_toNat 1 _
private theorem wire29 (i : In) : pin i 16 "w29" = (if (pin i 1 "io_in_1_valid") = 1 then (pin i 16 "io_in_1_bits_owner_ctx_generation") else (pin i 16 "w24")) := by
  change BitVec.ofNat 16 ((if (pin i 1 "io_in_1_valid") = 1 then (pin i 16 "io_in_1_bits_owner_ctx_generation") else (pin i 16 "w24")) : BitVec 16).toNat = _
  exact BitVec.ofNat_toNat 16 _
private theorem wire30 (i : In) : pin i 32 "w30" = (if (pin i 1 "io_in_0_valid") = 1 then (BitVec.ofNat 32 0) else (pin i 32 "w25")) := by
  change BitVec.ofNat 32 ((if (pin i 1 "io_in_0_valid") = 1 then (BitVec.ofNat 32 0) else (pin i 32 "w25")) : BitVec 32).toNat = _
  exact BitVec.ofNat_toNat 32 _
private theorem wire31 (i : In) : pin i 5 "w31" = (if (pin i 1 "io_in_0_valid") = 1 then (BitVec.ofNat 5 10) else (pin i 5 "w26")) := by
  change BitVec.ofNat 5 ((if (pin i 1 "io_in_0_valid") = 1 then (BitVec.ofNat 5 10) else (pin i 5 "w26")) : BitVec 5).toNat = _
  exact BitVec.ofNat_toNat 5 _
private theorem wire32 (i : In) : pin i 32 "w32" = (if (pin i 1 "io_in_0_valid") = 1 then (pin i 32 "io_in_0_bits_data") else (pin i 32 "w27")) := by
  change BitVec.ofNat 32 ((if (pin i 1 "io_in_0_valid") = 1 then (pin i 32 "io_in_0_bits_data") else (pin i 32 "w27")) : BitVec 32).toNat = _
  exact BitVec.ofNat_toNat 32 _
private theorem wire33 (i : In) : pin i 1 "w33" = (if (pin i 1 "io_in_0_valid") = 1 then (pin i 1 "io_in_0_bits_owner_ctx_slot") else (pin i 1 "w28")) := by
  change BitVec.ofNat 1 ((if (pin i 1 "io_in_0_valid") = 1 then (pin i 1 "io_in_0_bits_owner_ctx_slot") else (pin i 1 "w28")) : BitVec 1).toNat = _
  exact BitVec.ofNat_toNat 1 _
private theorem wire34 (i : In) : pin i 16 "w34" = (if (pin i 1 "io_in_0_valid") = 1 then (pin i 16 "io_in_0_bits_owner_ctx_generation") else (pin i 16 "w29")) := by
  change BitVec.ofNat 16 ((if (pin i 1 "io_in_0_valid") = 1 then (pin i 16 "io_in_0_bits_owner_ctx_generation") else (pin i 16 "w29")) : BitVec 16).toNat = _
  exact BitVec.ofNat_toNat 16 _
private def view (i : In) : Outputs :=
  [("io_in_1_ready", Val.bits 1 (pin i 1 "w0").toNat),
    ("io_in_2_ready", Val.bits 1 (pin i 1 "w11").toNat),
    ("io_in_3_ready", Val.bits 1 (pin i 1 "w12").toNat),
    ("io_in_4_ready", Val.bits 1 (pin i 1 "w13").toNat),
    ("io_in_5_ready", Val.bits 1 (pin i 1 "w14").toNat),
    ("io_out_valid", Val.bits 1 (pin i 1 "w5").toNat),
    ("io_out_bits_addr", Val.bits 5 (pin i 5 "w31").toNat),
    ("io_out_bits_data", Val.bits 32 (pin i 32 "w32").toNat),
    ("io_out_bits_owner_ctx_slot", Val.bits 1 (pin i 1 "w33").toNat),
    ("io_out_bits_owner_ctx_generation", Val.bits 16 (pin i 16 "w34").toNat),
    ("io_out_bits_owner_owner_op_seq", Val.bits 32 (pin i 32 "w30").toNat)]
private theorem actual (t : LeanRTL.Symbolic.Values) (i : In) (o : Oracle) :
    (FrozenContract.model impl).out t i o = view (FrozenContract.normalizeInput i) := by rfl
private theorem correspondence (i : In) : OutputsRefine (observe i) (view i) := by
  simp only [view, wire34, wire33, wire32, wire31, wire30, wire29, wire28, wire27, wire26, wire25, wire24, wire23, wire22, wire21, wire20, wire19, wire18, wire17, wire16, wire15, wire14, wire13, wire12, wire11, wire10, wire9, wire8, wire7, wire6, wire5, wire4, wire3, wire2, wire1, wire0, inp37, inp35, inp34, inp33, inp32, inp31, inp29, inp28, inp27, inp26, inp25, inp24, inp22, inp21, inp20, inp19, inp18, inp17, inp15, inp14, inp13, inp12, inp11, inp10, inp8, inp7, inp6, inp5, inp4, inp3, inp2, inp1, inp0]
  simp only [observe, OutputsRefine, all₂_cons, all₂_nil, ValueRefines, Val.mk]
  generalize (i.io_in_0_valid % 2 == 1) = b0
  generalize (i.io_in_1_valid % 2 == 1) = b1
  generalize (i.io_in_2_valid % 2 == 1) = b2
  generalize (i.io_in_3_valid % 2 == 1) = b3
  generalize (i.io_in_4_valid % 2 == 1) = b4
  generalize (i.io_in_5_valid % 2 == 1) = b5
  cases b0 <;> cases b1 <;> cases b2 <;> cases b3 <;> cases b4 <;> cases b5 <;> simp +decide [BitVec.toNat_ofNat]
theorem correct : Refines FrozenContract.spec (FrozenContract.model impl) := by
  apply Certificate.refines
  refine {timebase := rfl, relation := fun _ _ => True, init := fun _ => trivial,
          step := fun _ _ _ _ _ => trivial, observe := ?_}
  intro s t i o _
  rw [actual]
  exact correspondence _
end Writeback
