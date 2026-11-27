// Copyright 2026 Google LLC
// SPDX-License-Identifier: Apache-2.0
package coralnpu

import chisel3._
import chisel3.util._

/** `c031_lsu_pkg::owner_t`: the C026 scalar identity on the C031 private transport (C040c).
  *
  * Field names and widths mirror the SystemVerilog package member for member — `ctx_slot` is
  * the widened transport word, generation 16, sequence 32, subop 8 — so an emitted Core port
  * maps onto `owner_t` without re-packing. It is the private transport of
  * `rtl/memory/lsu_mslot.sv`, not a wire/silicon ABI; every width comes from the generated
  * `NexusScalarLsuParams` consumer.
  */
class NexusScalarOwner extends Bundle {
  val ctx_slot       = UInt(NexusScalarLsuParams.ctxSlotBits.W)
  val ctx_generation = UInt(NexusScalarLsuParams.ctxGenerationBits.W)
  val owner_op_seq   = UInt(NexusScalarLsuParams.ownerOpSeqBits.W)
  val subop_id       = UInt(NexusScalarLsuParams.subopIdBits.W)
}

/** `c031_lsu_pkg::request_t`: one scalar memory instruction (byte_count 1, 2 or 4). */
class NexusScalarRequest extends Bundle {
  val owner        = new NexusScalarOwner
  val pc           = UInt(NexusScalarLsuParams.pcBits.W)
  val address      = UInt(NexusScalarLsuParams.addressBits.W)
  val data         = UInt(NexusScalarLsuParams.dataBits.W)
  val rd           = UInt(NexusScalarLsuParams.rdBits.W)
  val byte_count   = UInt(NexusScalarLsuParams.byteCountBits.W)
  val write        = Bool()
  val unsigned_load = Bool()
  val float_reg    = Bool()
  val fence        = Bool()
}

/** `c031_lsu_pkg::completion_t`: exactly one per accepted request. `data` of a load is the
  * LSU's own extension of the bytes it read; `final_state` / `error` are the package
  * encodings (`NexusScalarLsuParams.FINAL_*`, `ERR_*`).
  */
class NexusScalarCompletion extends Bundle {
  val owner      = new NexusScalarOwner
  val pc         = UInt(NexusScalarLsuParams.pcBits.W)
  val data       = UInt(NexusScalarLsuParams.dataBits.W)
  val rd         = UInt(NexusScalarLsuParams.rdBits.W)
  val write      = Bool()
  val float_reg  = Bool()
  val final_state = UInt(NexusScalarLsuParams.finalStateBits.W)
  val error      = UInt(NexusScalarLsuParams.errorBits.W)
}

/** `Core.io.scalarMemory` of the external-LSU Core variant (C040c).
  *
  * One request channel and one independent completion channel per Context slot: request
  * `c` is owned by Context `c` and its `owner.ctx_slot` must equal `c`; a completion on
  * channel `c` is consumed exactly when `ready` is high, and the LSU holds it stable until
  * then. The Core is the only consumer: no timer, no fixed-latency assumption.
  */
class NexusScalarMemoryIO(p: Parameters) extends Bundle {
  val req = Vec(p.contextCount, Decoupled(new NexusScalarRequest))
  val rsp = Vec(p.contextCount, Flipped(Decoupled(new NexusScalarCompletion)))
}

object NexusScalarOwner {
  /** Elaboration-time proof that a native `OwnerTag` never loses a bit on the transport. */
  def requireFits(p: Parameters): Unit = {
    require(
      p.ctxBits <= NexusScalarLsuParams.ctxSlotBits,
      s"C040c: ctx_slot ${p.ctxBits} bits exceed the C031 transport word"
    )
    require(
      p.ctxGenerationBits <= NexusScalarLsuParams.ctxGenerationBits,
      s"C040c: ctx_generation ${p.ctxGenerationBits} bits exceed the C031 transport"
    )
    require(
      p.ownerOpSeqBits <= NexusScalarLsuParams.ownerOpSeqBits,
      s"C040c: owner_op_seq ${p.ownerOpSeqBits} bits exceed the C031 transport"
    )
    require(
      p.subopIdBits <= NexusScalarLsuParams.subopIdBits,
      s"C040c: subop_id ${p.subopIdBits} bits exceed the C031 transport"
    )
  }

  /** Native identity onto the transport: zero extension only (never a truncation). */
  def fromOwnerTag(p: Parameters)(owner: OwnerTag): NexusScalarOwner = {
    val w = Wire(new NexusScalarOwner)
    w.ctx_slot := owner.ctx_slot.pad(NexusScalarLsuParams.ctxSlotBits)
    w.ctx_generation := owner.ctx_generation.pad(NexusScalarLsuParams.ctxGenerationBits)
    w.owner_op_seq := owner.owner_op_seq.pad(NexusScalarLsuParams.ownerOpSeqBits)
    w.subop_id := owner.subop_id.pad(NexusScalarLsuParams.subopIdBits)
    w
  }

  /** Transport identity back to the native `OwnerTag` of channel `channel`.
    *
    * The result is narrowed ONLY when the whole word is in range: `ctx_slot` must be a live
    * Context slot AND the channel the completion arrived on, and generation / sequence /
    * subop must be representable in their native widths (every bit above the native width
    * zero). `legal` is that range proof; the returned tag is zero when it does not hold, so
    * an out-of-range identity can never alias a live record. No generation is guessed and no
    * lookup key is derived from the PC.
    */
  def toOwnerTag(p: Parameters)(owner: NexusScalarOwner, channel: UInt): (OwnerTag, Bool) = {
    val w = Wire(new OwnerTag(p))
    val slot = owner.ctx_slot
    val slotLegal = slot < p.contextCount.U(NexusScalarLsuParams.ctxSlotBits.W) &&
      slot === channel.pad(NexusScalarLsuParams.ctxSlotBits)
    val genLegal = if (p.ctxGenerationBits >= NexusScalarLsuParams.ctxGenerationBits) true.B
    else owner.ctx_generation(NexusScalarLsuParams.ctxGenerationBits - 1, p.ctxGenerationBits) === 0.U
    val seqLegal = if (p.ownerOpSeqBits >= NexusScalarLsuParams.ownerOpSeqBits) true.B
    else owner.owner_op_seq(NexusScalarLsuParams.ownerOpSeqBits - 1, p.ownerOpSeqBits) === 0.U
    val subopLegal = if (p.subopIdBits >= NexusScalarLsuParams.subopIdBits) true.B
    else owner.subop_id(NexusScalarLsuParams.subopIdBits - 1, p.subopIdBits) === 0.U
    val legal = slotLegal && genLegal && seqLegal && subopLegal
    w.ctx_slot := Mux(slotLegal, slot(p.ctxBits - 1, 0), 0.U)
    w.ctx_generation := Mux(genLegal, owner.ctx_generation(p.ctxGenerationBits - 1, 0), 0.U)
    w.owner_op_seq := Mux(seqLegal, owner.owner_op_seq(p.ownerOpSeqBits - 1, 0), 0.U)
    w.subop_id := Mux(subopLegal, owner.subop_id(p.subopIdBits - 1, 0), 0.U)
    (w, legal)
  }
}
