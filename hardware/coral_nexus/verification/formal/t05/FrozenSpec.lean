import SpecIR.Machine
namespace SpecIR.Gen
structure In where
  io_in_0_valid : Nat
  io_in_1_valid : Nat
  io_in_2_valid : Nat
  io_in_3_valid : Nat
  io_in_4_valid : Nat
  io_in_5_valid : Nat
  io_in_0_bits_data : Nat
  io_in_0_bits_owner_ctx_slot : Nat
  io_in_0_bits_owner_ctx_generation : Nat
  io_in_1_bits_addr : Nat
  io_in_1_bits_data : Nat
  io_in_1_bits_owner_ctx_slot : Nat
  io_in_1_bits_owner_ctx_generation : Nat
  io_in_1_bits_owner_owner_op_seq : Nat
  io_in_2_bits_addr : Nat
  io_in_2_bits_data : Nat
  io_in_2_bits_owner_ctx_slot : Nat
  io_in_2_bits_owner_ctx_generation : Nat
  io_in_2_bits_owner_owner_op_seq : Nat
  io_in_3_bits_addr : Nat
  io_in_3_bits_data : Nat
  io_in_3_bits_owner_ctx_slot : Nat
  io_in_3_bits_owner_ctx_generation : Nat
  io_in_3_bits_owner_owner_op_seq : Nat
  io_in_4_bits_addr : Nat
  io_in_4_bits_data : Nat
  io_in_4_bits_owner_ctx_slot : Nat
  io_in_4_bits_owner_ctx_generation : Nat
  io_in_4_bits_owner_owner_op_seq : Nat
  io_in_5_bits_addr : Nat
  io_in_5_bits_data : Nat
  io_in_5_bits_owner_ctx_slot : Nat
  io_in_5_bits_owner_ctx_generation : Nat
  deriving Repr, Inhabited
def renderIn (i : In) : List (String × Val) :=
  [("io_in_0_valid", Val.mk 1 i.io_in_0_valid),
    ("io_in_1_valid", Val.mk 1 i.io_in_1_valid),
    ("io_in_2_valid", Val.mk 1 i.io_in_2_valid),
    ("io_in_3_valid", Val.mk 1 i.io_in_3_valid),
    ("io_in_4_valid", Val.mk 1 i.io_in_4_valid),
    ("io_in_5_valid", Val.mk 1 i.io_in_5_valid),
    ("io_in_0_bits_data", Val.mk 32 i.io_in_0_bits_data),
    ("io_in_0_bits_owner_ctx_slot", Val.mk 1 i.io_in_0_bits_owner_ctx_slot),
    ("io_in_0_bits_owner_ctx_generation", Val.mk 16 i.io_in_0_bits_owner_ctx_generation),
    ("io_in_1_bits_addr", Val.mk 5 i.io_in_1_bits_addr),
    ("io_in_1_bits_data", Val.mk 32 i.io_in_1_bits_data),
    ("io_in_1_bits_owner_ctx_slot", Val.mk 1 i.io_in_1_bits_owner_ctx_slot),
    ("io_in_1_bits_owner_ctx_generation", Val.mk 16 i.io_in_1_bits_owner_ctx_generation),
    ("io_in_1_bits_owner_owner_op_seq", Val.mk 32 i.io_in_1_bits_owner_owner_op_seq),
    ("io_in_2_bits_addr", Val.mk 5 i.io_in_2_bits_addr),
    ("io_in_2_bits_data", Val.mk 32 i.io_in_2_bits_data),
    ("io_in_2_bits_owner_ctx_slot", Val.mk 1 i.io_in_2_bits_owner_ctx_slot),
    ("io_in_2_bits_owner_ctx_generation", Val.mk 16 i.io_in_2_bits_owner_ctx_generation),
    ("io_in_2_bits_owner_owner_op_seq", Val.mk 32 i.io_in_2_bits_owner_owner_op_seq),
    ("io_in_3_bits_addr", Val.mk 5 i.io_in_3_bits_addr),
    ("io_in_3_bits_data", Val.mk 32 i.io_in_3_bits_data),
    ("io_in_3_bits_owner_ctx_slot", Val.mk 1 i.io_in_3_bits_owner_ctx_slot),
    ("io_in_3_bits_owner_ctx_generation", Val.mk 16 i.io_in_3_bits_owner_ctx_generation),
    ("io_in_3_bits_owner_owner_op_seq", Val.mk 32 i.io_in_3_bits_owner_owner_op_seq),
    ("io_in_4_bits_addr", Val.mk 5 i.io_in_4_bits_addr),
    ("io_in_4_bits_data", Val.mk 32 i.io_in_4_bits_data),
    ("io_in_4_bits_owner_ctx_slot", Val.mk 1 i.io_in_4_bits_owner_ctx_slot),
    ("io_in_4_bits_owner_ctx_generation", Val.mk 16 i.io_in_4_bits_owner_ctx_generation),
    ("io_in_4_bits_owner_owner_op_seq", Val.mk 32 i.io_in_4_bits_owner_owner_op_seq),
    ("io_in_5_bits_addr", Val.mk 5 i.io_in_5_bits_addr),
    ("io_in_5_bits_data", Val.mk 32 i.io_in_5_bits_data),
    ("io_in_5_bits_owner_ctx_slot", Val.mk 1 i.io_in_5_bits_owner_ctx_slot),
    ("io_in_5_bits_owner_ctx_generation", Val.mk 16 i.io_in_5_bits_owner_ctx_generation)]
def suite : List (List In) := []
def observe (i : In) : List (String × Val) :=
  [("io_in_1_ready", Val.mk 1 ((!(i.io_in_0_valid % 2 == 1)).toNat)),
    ("io_in_2_ready", Val.mk 1 ((!(i.io_in_0_valid % 2 == 1 || i.io_in_1_valid % 2 == 1)).toNat)),
    ("io_in_3_ready", Val.mk 1 ((!(i.io_in_0_valid % 2 == 1 || i.io_in_1_valid % 2 == 1 || i.io_in_2_valid % 2 == 1)).toNat)),
    ("io_in_4_ready", Val.mk 1 ((!(i.io_in_0_valid % 2 == 1 || i.io_in_1_valid % 2 == 1 || i.io_in_2_valid % 2 == 1 || i.io_in_3_valid % 2 == 1)).toNat)),
    ("io_in_5_ready", Val.mk 1 ((!(i.io_in_0_valid % 2 == 1 || i.io_in_1_valid % 2 == 1 || i.io_in_2_valid % 2 == 1 || i.io_in_3_valid % 2 == 1 || i.io_in_4_valid % 2 == 1)).toNat)),
    ("io_out_valid", Val.mk 1 ((i.io_in_0_valid % 2 == 1 || i.io_in_1_valid % 2 == 1 || i.io_in_2_valid % 2 == 1 || i.io_in_3_valid % 2 == 1 || i.io_in_4_valid % 2 == 1 || i.io_in_5_valid % 2 == 1).toNat)),
    ("io_out_bits_addr", Val.mk 5 (if i.io_in_0_valid % 2 == 1 then 10 else if i.io_in_1_valid % 2 == 1 then i.io_in_1_bits_addr else if i.io_in_2_valid % 2 == 1 then i.io_in_2_bits_addr else if i.io_in_3_valid % 2 == 1 then i.io_in_3_bits_addr else if i.io_in_4_valid % 2 == 1 then i.io_in_4_bits_addr else i.io_in_5_bits_addr)),
    ("io_out_bits_data", Val.mk 32 (if i.io_in_0_valid % 2 == 1 then i.io_in_0_bits_data else if i.io_in_1_valid % 2 == 1 then i.io_in_1_bits_data else if i.io_in_2_valid % 2 == 1 then i.io_in_2_bits_data else if i.io_in_3_valid % 2 == 1 then i.io_in_3_bits_data else if i.io_in_4_valid % 2 == 1 then i.io_in_4_bits_data else i.io_in_5_bits_data)),
    ("io_out_bits_owner_ctx_slot", Val.mk 1 (if i.io_in_0_valid % 2 == 1 then i.io_in_0_bits_owner_ctx_slot else if i.io_in_1_valid % 2 == 1 then i.io_in_1_bits_owner_ctx_slot else if i.io_in_2_valid % 2 == 1 then i.io_in_2_bits_owner_ctx_slot else if i.io_in_3_valid % 2 == 1 then i.io_in_3_bits_owner_ctx_slot else if i.io_in_4_valid % 2 == 1 then i.io_in_4_bits_owner_ctx_slot else i.io_in_5_bits_owner_ctx_slot)),
    ("io_out_bits_owner_ctx_generation", Val.mk 16 (if i.io_in_0_valid % 2 == 1 then i.io_in_0_bits_owner_ctx_generation else if i.io_in_1_valid % 2 == 1 then i.io_in_1_bits_owner_ctx_generation else if i.io_in_2_valid % 2 == 1 then i.io_in_2_bits_owner_ctx_generation else if i.io_in_3_valid % 2 == 1 then i.io_in_3_bits_owner_ctx_generation else if i.io_in_4_valid % 2 == 1 then i.io_in_4_bits_owner_ctx_generation else i.io_in_5_bits_owner_ctx_generation)),
    ("io_out_bits_owner_owner_op_seq", Val.mk 32 (if i.io_in_0_valid % 2 == 1 then 0 else if i.io_in_1_valid % 2 == 1 then i.io_in_1_bits_owner_owner_op_seq else if i.io_in_2_valid % 2 == 1 then i.io_in_2_bits_owner_owner_op_seq else if i.io_in_3_valid % 2 == 1 then i.io_in_3_bits_owner_owner_op_seq else if i.io_in_4_valid % 2 == 1 then i.io_in_4_bits_owner_owner_op_seq else 0))]
def spec : Design Unit In := {name := "Arbiter6_OwnedRegfileWriteDataIO", renderIn, machine := {init := (), step := fun _ _ => (), out := fun _ => observe}}
end SpecIR.Gen
