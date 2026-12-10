import Imported
import FrozenContract
open SpecIR SpecIR.Gen FrozenRefinement V2LeanImported
set_option maxRecDepth 65536
set_option maxHeartbeats 4000000
private def stimulus : In := { (default : In) with
  io_in_1_valid := 1, io_in_1_bits_data := 73,
  io_in_1_bits_owner_ctx_slot := 1, io_in_0_bits_owner_ctx_slot := 0 }
private def c := FrozenContract.model impl
private def observed := c.out (c.initial (fun _ => 0)) stimulus (fun _ => 0)
private def required := FrozenContract.spec.machine.out () stimulus
-- MLU wins, and its data is forwarded. Only the Context owner is wrong.
theorem wrong_owner_control :
    required.lookup "io_out_bits_owner_ctx_slot" = some (.bits 1 1) ∧
    observed.lookup "io_out_bits_owner_ctx_slot" = some (.bits 1 0) ∧
    required.lookup "io_out_bits_data" = some (.bits 32 73) ∧
    observed.lookup "io_out_bits_data" = some (.bits 32 73) := by decide +kernel
#print axioms wrong_owner_control
