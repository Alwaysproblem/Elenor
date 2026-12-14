// Copyright 2026 Google LLC
// SPDX-License-Identifier: Apache-2.0
package coralnpu

import chisel3._
import chisel3.util._

/** CU carrier decode, issue bundles and early in-flight range observation.
  * The multi variant additionally accepts the r3 CSRRWI-only selector.
  *
  * The six `nexus.cu.*` CSRs reach the Core only through the GENERATED
  * `CuExecCarrierParams` (allocator output pinned by the checked-in known-vector corpus);
  * no address is stated here. Forms follow `protocol/cu_carriers.yaml` exactly:
  * the two index carriers (`nexus.cu.action.submit`, `nexus.cu.chain.end`) are legal ONLY
  * as CSRRWI with rd == x0, the four parameter carriers ONLY as CSRRW with rd == x0.
  * Every other access to one of the six addresses is an illegal carrier: the Core raises
  * the existing illegal-instruction fault and never presents it (CU_CARRIER_FORM).
  *
  * A legal carrier is presented through the SAME native issue discipline as the C040b
  * helpers: lane 0 of the selected Context, popped exactly on
  * `issue.valid && issue.ready` with an accepting verdict, riding the real ROB
  * bookkeeping. The rs1 operand is the architectural value (register data for CSRRW,
  * zero-extended uimm5 for CSRRWI) taken from the decode-beat RF view, exactly as
  * `io.nexus.issue.bits.rs1Operand`. The legacy four-helper path (`io.nexus`) and its
  * `ownerReady` probes are untouched.
  */
object CuExecCarrierDecode {
  val CSRRW_FUNCT3 = 0x1
  val CSRRWI_FUNCT3 = 0x5

  /** Pure decode of one 32-bit word against the generated CU carrier table. */
  def apply(inst: UInt, multi: Boolean = false): CuExecCarrierDecoded = {
    val d = Wire(new CuExecCarrierDecoded(multi))
    val addresses = CuExecCarrierParams.csrAddresses ++ Option.when(multi)(CuExecSelectorParams.csrAddress)
    val immediate = CuExecCarrierParams.csrrwiOnly ++ Option.when(multi)(true)
    val isZicsr = inst(6, 0) === "b1110011".U
    val funct3 = inst(14, 12)
    val csr = inst(31, 20)
    d.kindOH := VecInit(addresses.map(a => a.U(12.W) === csr))
    d.isCu := isZicsr && d.kindOH.reduce(_ || _)
    // The per-address only-form rule of cu_carriers.yaml: index carriers take the
    // immediate form, parameter carriers the register form; rd is exactly x0.
    val formOk = VecInit(
      addresses.indices.map(k =>
        d.kindOH(k) && (if (immediate(k)) funct3 === CSRRWI_FUNCT3.U
                        else funct3 === CSRRW_FUNCT3.U)
      )
    ).reduce(_ || _)
    d.rdIsX0 := inst(11, 7) === 0.U
    d.legal := d.isCu && formOk && d.rdIsX0
    d.kind := PriorityEncoder(d.kindOH)
    d
  }
}

/** One instruction word decoded against the generated CU carrier table. */
class CuExecCarrierDecoded(multi: Boolean = false) extends Bundle {
  val kindOH = Vec(CuExecCarrierParams.count + (if (multi) 1 else 0), Bool())
  val kind = UInt(3.W)
  val isCu = Bool()
  val rdIsX0 = Bool()
  val legal = Bool()
}

/** The three v2 parent forms. In the compressed encoding bit 18 is vm and
  * bit 0 is the low bit of vd (zero for VTZERO, one for VTFMM.ALT).
  * Config, tile LSU, discard and ordinary RVV instructions cannot consume a row.
  */
object CuMatrixParent {
  def apply(head: DecodedInstruction): Bool = {
    val r = head.rvv.get
    val d = r.bits
    // Compression maps both OP-V and OP-VE to RVVALU. The ALT form needs
    // the original extension opcode as well as the function and vm bits.
    val alt = head.inst(6, 0) === "b1110111".U && d.isVtfmm() && d.bits(18) && d.bits(0)
    r.valid && ((d.isVtzero() && !d.bits(0)) || alt || d.isVtmvVT())
  }

  def illegal(head: DecodedInstruction, pending: Bool): Bool =
    // The coarse tile decoder also recognizes funct6 on OP-V config words;
    // vset/mset are never tile parents, even if their immediate aliases it.
    Mux(pending, !apply(head), head.accessesTile() && !head.rvv.get.bits.isVset())
}

/** A dispatched parent owns the issue boundary until its exact E2 handshake.
  * The frontend can accept on the dispatch edge itself; do not insert a bubble
  * in that case. A delayed handshake must not consume another slot/generation.
  */
class CuParentFlight(p: Parameters) extends Module {
  val io = IO(new Bundle {
    val dispatch = Input(Valid(UInt(p.nativeRobTagBits.W)))
    val e2 = Input(Vec(p.instructionLanes, Valid(UInt(p.nativeRobTagBits.W))))
    val clear = Input(Vec(p.contextCount, Bool()))
    val hold = Output(Vec(p.contextCount, Bool()))
  })
  val waiting = RegInit(VecInit.fill(p.contextCount)(false.B))
  val tags = Reg(Vec(p.contextCount, UInt(p.nativeRobTagBits.W)))
  val slot = NativeRobIdentity.unpack(p)(io.dispatch.bits).ctx_slot
  for (c <- 0 until p.contextCount) {
    val sent = io.dispatch.valid && slot === c.U
    val expected = Mux(waiting(c), tags(c), io.dispatch.bits)
    val accepted = io.e2.map(e => e.valid && e.bits === expected).reduce(_ || _)
    when(sent) { tags(c) := io.dispatch.bits }
    waiting(c) := !io.clear(c) && (waiting(c) || sent) && !accepted
    if (p.enableVerification) {
      assert(!(waiting(c) && sent), "T007: a second parent dispatched before E2")
    }
  }
  io.hold := waiting
}

/** A legal CU carrier presented by the decoder (lane 0 only), pre-operand. */
class NexusCuCarrier(p: Parameters) extends Bundle {
  val inst = UInt(p.instructionBits.W)
  val kind = UInt(3.W)
  val uimm = UInt(5.W) // index carriers: the sealed table index / chain selector
}

/** The issue payload handed to the CU issue path at the top. `rs1Operand` is the
  * architectural operand (register data for CSRRW params, zero-extended uimm5 for
  * CSRRWI index carriers); `owner` is the lane-0 native owner of the fire cycle.
  */
class NexusCuIssue(p: Parameters) extends Bundle {
  val instr = UInt(p.instructionBits.W)
  val pc = UInt(p.programCounterBits.W) // same dispatch lane as instr, including held requests
  val kind = UInt(3.W)
  val uimm = UInt(5.W)
  val rs1Operand = UInt(p.xlen.W)
  val owner = new OwnerTag(p)
}

/** Native instruction-dispatch handshake between the Core and the CU issue path of the
  * tile top (T004). `issue.valid` presents a LEGAL CU carrier; it pops exactly when
  * `issue.valid && issue.ready` and `rsp` is accepting (the `NexusHelperVerdict`
  * accepting set: OK / PARK / RET). A fire carrying FAULT, PASS or an unused encoding is
  * consumed-with-fault through the existing illegal-instruction path and never presented
  * again. Without credit the unit holds `issue.ready` low: the lane presents the SAME
  * payload stably (real backpressure, never a re-formed request and never a dropped one).
  */
class NexusCuExecIO(p: Parameters) extends Bundle {
  val issue = Decoupled(new NexusCuIssue(p))
  val rsp = Input(UInt(NexusHelperRsp().getWidth.W))
}

/** One (Context, direction) summary group of the early in-flight memory obligations.
  * `idx = 2*ctx + write` (read group first, write group second).
  *
  * Semantics (agreed with the tile top):
  *  - `live` — at least one irrevocably accepted, not-yet-settled scalar/vector
  *    load/store obligation of this Context and direction exists. It is a TABLE fact
  *    tracked from dispatch acceptance; it is NEVER derived from DBus idleness or a
  *    single busy flag, so a silent pipeline cannot hide an old obligation.
  *  - `known` — every live obligation of the group has a proven byte range and the
  *    outputs are its conservative bounding envelope (`start` the lowest byte address,
  *    `len` the byte count covering the highest end). `known === 0` means at least one
  *    obligation could not be reliably decoded (e.g. strided or indexed vector
  *    addressing, or an address outside the representable 32-bit window): the consumer
  *    MUST treat the whole relevant window as potentially touched (conservative block).
  *  - `start`/`len` are CORE-FLAT CPU byte addresses (the Core's 32-bit data address
  *    space), not Frame-relative: the Core has no view of the W4 window table. The
  *    consumer translates with the trusted Frame window base and checks for overflow
  *    before comparing; a resolved range provably disjoint from the Frame window cannot
  *    conflict with any Frame traffic.
  *  - When `live` is low the group carries no obligation; `start`/`len` are zero and
  *    must not gate anything.
  */
class CuEarlyRangeGroup extends Bundle {
  val live = Bool()
  val known = Bool()
  val start = UInt(32.W)
  val len = UInt(32.W)
}
