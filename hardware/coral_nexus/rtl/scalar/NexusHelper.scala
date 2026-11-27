// Copyright 2026 Google LLC
// SPDX-License-Identifier: Apache-2.0
package coralnpu

import chisel3._
import chisel3.util._

/** Scalar control helpers of the sealed `cn_scalar_helper_abi/v1`, in sealed ABI order
  * (W2-04 integration / C040b).
  *
  * The index is the `NexusHelperIO.ownerReady` probe index and the index into
  * `NexusHelperParams.csrAddresses`. The CSR addresses are the GENERATED C017 allocator
  * output rendered into `NexusHelperParams`; no number is stated here.
  */
object NexusHelperKind extends ChiselEnum {
  val MFE_SUBMIT = Value
  val WAIT = Value
  val SIGNAL_PHASE = Value
  val TASK_RET = Value
}

/** Instruction-side verdict of the C038 `scalar_helper_issue` adapter (`c038_scalar_pkg`
  * `RSP_*`, copied by the generator): sampled by the Core in the cycle a presented carrier
  * fires, and meaningful only there.
  */
object NexusHelperRsp extends ChiselEnum {
  val PASS = Value(NexusHelperParams.RSP_PASS.U(3.W))
  val OK = Value(NexusHelperParams.RSP_OK.U(3.W))
  val PARK = Value(NexusHelperParams.RSP_PARK.U(3.W))
  val RET = Value(NexusHelperParams.RSP_RET.U(3.W))
  val FAULT = Value(NexusHelperParams.RSP_FAULT.U(3.W))
}

object NexusHelperVerdict {
  /** The adapter consumed the carrier and the instruction lane pops: OK, PARK or RET.
    * PASS ("not a helper access"), FAULT and every unused encoding never pop a lane.
    */
  def accepting(rsp: UInt): Bool =
    rsp === NexusHelperRsp.OK.asUInt || rsp === NexusHelperRsp.PARK.asUInt ||
      rsp === NexusHelperRsp.RET.asUInt
}

/** One instruction word decoded against the generated helper CSR table. */
class NexusHelperDecoded extends Bundle {
  val kindOH = Vec(NexusHelperParams.count, Bool())
  val kind = UInt(NexusHelperKind().getWidth.W)
  val isHelper = Bool()
  val isWriteForm = Bool()
  val isImm = Bool()
  val rdIsX0 = Bool()
  val legal = Bool()
}

object NexusHelperDecode {
  /** Pure decode of one 32-bit word. `legal` is exactly the ABI carrier rule: a Zicsr
    * access to one of the four generated helper addresses in the architectural write form
    * (CSRRW or CSRRWI) with rd == x0. Every other access to a helper address is an illegal
    * carrier: the Core raises the existing illegal-instruction fault and never presents it.
    */
  def apply(inst: UInt): NexusHelperDecoded = {
    val d = Wire(new NexusHelperDecoded)
    val isZicsr = inst(6, 0) === "b1110011".U
    val funct3 = inst(14, 12)
    val csr = inst(31, 20)
    d.kindOH := VecInit(NexusHelperParams.csrAddresses.map(address => address.U(12.W) === csr))
    d.isHelper := isZicsr && d.kindOH.reduce(_ || _)
    d.isWriteForm := funct3 === "b001".U || funct3 === "b101".U
    d.isImm := funct3 === "b101".U
    d.rdIsX0 := inst(11, 7) === 0.U
    d.legal := d.isHelper && d.isWriteForm && d.rdIsX0
    d.kind := PriorityEncoder(d.kindOH)
    d
  }
}

/** A legal helper carrier presented by the decoder (lane 0 only). */
class NexusHelperCarrier(p: Parameters) extends Bundle {
  val inst = UInt(p.instructionBits.W) // the Zicsr instruction word (instr_i)
  val kind = UInt(NexusHelperKind().getWidth.W)
  val isImm = Bool() // CSRRWI x0,csr,imm: the operand is the zero-extended uimm5
  val uimm = UInt(5.W)
}

/** One instruction on the adapter's instruction side: `instr_i`, `rs1_operand_i` and the
  * native owner (`owner_i.ctx.{ctx_slot,ctx_generation}` and `op_seq_i`). `rs1Operand` is
  * the architectural operand: the rs1 register value for CSRRW, the zero-extended uimm5 for
  * CSRRWI. The tile id and task key of `owner_t` come from the slot's launch binding in the
  * top, never from the Core.
  */
class NexusHelperIssue(p: Parameters) extends Bundle {
  val instr = UInt(p.instructionBits.W)
  val rs1Operand = UInt(p.xlen.W)
  val owner = new OwnerTag(p)
}

/** Native instruction-dispatch handshake between the Core and the C038
  * `rtl/scalar/scalar_helper_issue` adapter, plus the Context-local terminal projections the
  * retire chain consumes (C040b).
  *
  * Instruction side (`issue` / `rsp`): a LEGAL helper carrier is presented with
  * `issue.valid`; it pops exactly when `issue.valid && issue.ready` and `rsp` is accepting
  * (OK / PARK / RET). With `ready` low nothing is accepted and nothing is allocated. A fire
  * carrying FAULT, PASS or an unused encoding is consumed-with-fault: the instruction traps
  * through the existing illegal-instruction path and is never presented again.
  *
  * `ownerReady(k)` is the adapter's side-effect-free accept condition for a legal carrier of
  * kind k — the very signal the top wires into the adapter's owner-ready input:
  * `mfe_desc_ready_i`, `wait_ready_i | wait_reject_i`, `phase_ready_i` and, for task_ret,
  * the Control endpoint's `ret_cmd_ready_i` (its STOP intake). It only gates issue
  * eligibility, so a Context stalled on a busy owner cannot block its peer; the lane itself
  * pops on the real `issue.ready` only.
  *
  * Terminal projections per Context slot. The Control endpoint owns the queued STOP; the
  * Core retains nothing but its owner, to follow its native retirement:
  *   - `taskRetStop`  — a TASK_RET carrier fired with RSP_RET. It is a STOP intent: younger
  *     issue of that Context is forbidden and its younger frontend payload is drained, while
  *     the owner (ctx slot, generation, owner_op_seq) stays visible until a trap, a cancel or
  *     slot reuse clears it.
  *   - `taskRetRetired` — that owner's own RetirementPartitionBank entry retired natively.
  *   - `execDrained`   — `taskRetRetired` AND the real backend-drained projection (ROB
  *     partition empty, RF/FPR obligations settled, fetch credits returned, no pending
  *     launch, W6 wait and W3 region projections idle). It is the `exec_drained_i` evidence
  *     of the retire chain and is never tied high.
  */
class NexusHelperIO(p: Parameters) extends Bundle {
  val issue = Decoupled(new NexusHelperIssue(p))
  val rsp = Input(UInt(NexusHelperRsp().getWidth.W))
  val ownerReady = Input(Vec(NexusHelperParams.count, Bool()))

  val taskRetStop = Output(Vec(p.contextCount, Valid(new OwnerTag(p))))
  val taskRetRetired = Output(Vec(p.contextCount, Bool()))
  val execDrained = Output(Vec(p.contextCount, Bool()))
}
