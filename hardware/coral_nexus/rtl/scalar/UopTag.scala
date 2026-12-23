// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package coralnpu

import chisel3._
import chisel3.util._
import common.Fp32

/** Context identity `(ctx_slot, ctx_generation)` per C010 `rob_tag.yaml` / `ctx_ctrl.yaml`.
  *
  * When `p.contextCount == 1`, `p.ctxBits` is explicitly specialized to 1 bit (`max(1, log2Ceil(1))`)
  * so zero-width fields are never generated.
  */
class ContextKeyBundle(p: Parameters) extends Bundle {
  val ctx_slot       = UInt(p.ctxBits.W)
  val ctx_generation = UInt(p.ctxGenerationBits.W)
}

object ContextKeyBundle {
  def zero(p: Parameters): ContextKeyBundle = {
    val w = Wire(new ContextKeyBundle(p))
    w.ctx_slot       := 0.U(p.ctxBits.W)
    w.ctx_generation := 0.U(p.ctxGenerationBits.W)
    w
  }

  def make(p: Parameters)(slot: UInt, generation: UInt): ContextKeyBundle = {
    val w = Wire(new ContextKeyBundle(p))
    w.ctx_slot       := (if (p.contextCount == 1) 0.U(1.W) else slot(p.ctxBits - 1, 0))
    w.ctx_generation := generation(p.ctxGenerationBits - 1, 0)
    w
  }

  def matches(a: ContextKeyBundle, b: ContextKeyBundle): Bool = {
    (a.ctx_slot === b.ctx_slot) && (a.ctx_generation === b.ctx_generation)
  }
}

/** Per-instruction / per-subop return identity (`rob_tag.yaml` `owner_tag`).
  *
  * Replaces PC-keyed store/fault completions and bare register-number scalar/float writebacks.
  */
class OwnerTag(p: Parameters) extends Bundle {
  val ctx_slot       = UInt(p.ctxBits.W)
  val ctx_generation = UInt(p.ctxGenerationBits.W)
  val owner_op_seq   = UInt(p.ownerOpSeqBits.W)
  val subop_id       = UInt(p.subopIdBits.W)
}

object OwnerTag {
  def zero(p: Parameters): OwnerTag = {
    val w = Wire(new OwnerTag(p))
    w.ctx_slot       := 0.U(p.ctxBits.W)
    w.ctx_generation := 0.U(p.ctxGenerationBits.W)
    w.owner_op_seq   := 0.U(p.ownerOpSeqBits.W)
    w.subop_id       := 0.U(p.subopIdBits.W)
    w
  }

  def make(
    p: Parameters
  )(
    slot: UInt,
    generation: UInt,
    opSeq: UInt,
    subop: UInt = 0.U
  ): OwnerTag = {
    val w = Wire(new OwnerTag(p))
    w.ctx_slot       := (if (p.contextCount == 1) 0.U(1.W) else slot(p.ctxBits - 1, 0))
    w.ctx_generation := generation(p.ctxGenerationBits - 1, 0)
    w.owner_op_seq   := opSeq(p.ownerOpSeqBits - 1, 0)
    w.subop_id       := subop(p.subopIdBits - 1, 0)
    w
  }

  /** Match parent instruction identity `(ctx_slot, ctx_generation, owner_op_seq)`. */
  def matches(a: OwnerTag, b: OwnerTag): Bool = {
    (a.ctx_slot === b.ctx_slot) &&
    (a.ctx_generation === b.ctx_generation) &&
    (a.owner_op_seq === b.owner_op_seq)
  }

  /** Match full subop identity including `subop_id`. */
  def matchesExact(a: OwnerTag, b: OwnerTag): Bool = {
    matches(a, b) && (a.subop_id === b.subop_id)
  }

  /** Check whether `tag` belongs to live occupant `(slot, generation)`. */
  def sameContext(tag: OwnerTag, slot: UInt, generation: UInt): Bool = {
    (tag.ctx_slot === slot) && (tag.ctx_generation === generation)
  }
}

/** Composite RVV/VME retirement tag `(ctx_slot, rob_slot, slot_generation)` (`rob_tag.yaml`).
  *
  * Prevents cross-Context slot aliasing AND same-Context reused-slot ABA.
  */
class RobTag(p: Parameters) extends Bundle {
  val robSlotWidth = math.max(1, log2Ceil(p.retirementBufferSize))

  val ctx_slot        = UInt(p.ctxBits.W)
  val rob_slot        = UInt(robSlotWidth.W)
  val slot_generation = UInt(p.slotGenerationBits.W)
}

object RobTag {
  def zero(p: Parameters): RobTag = {
    val w = Wire(new RobTag(p))
    w.ctx_slot        := 0.U(p.ctxBits.W)
    w.rob_slot        := 0.U(w.robSlotWidth.W)
    w.slot_generation := 0.U(p.slotGenerationBits.W)
    w
  }

  def make(
    p: Parameters
  )(
    slot: UInt,
    robSlot: UInt,
    slotGen: UInt
  ): RobTag = {
    val w = Wire(new RobTag(p))
    w.ctx_slot        := (if (p.contextCount == 1) 0.U(1.W) else slot(p.ctxBits - 1, 0))
    w.rob_slot        := robSlot(w.robSlotWidth - 1, 0)
    w.slot_generation := slotGen(p.slotGenerationBits - 1, 0)
    w
  }

  def matches(a: RobTag, b: RobTag): Bool = {
    (a.ctx_slot === b.ctx_slot) &&
    (a.rob_slot === b.rob_slot) &&
    (a.slot_generation === b.slot_generation)
  }
}

/** Opaque native return identity. Low bits are ctx_slot; all remaining parent
  * identity fields survive the native queues. Parent instructions have subop_id=0.
  * The transport word is private to this simulation target, not a frozen wire ABI.
  */
class NativeRobIdentity(p: Parameters) extends Bundle {
  val ctx_generation = UInt(p.ctxGenerationBits.W)
  val owner_op_seq = UInt(p.ownerOpSeqBits.W)
  val slot_generation = UInt(p.slotGenerationBits.W)
  val rob_slot = UInt(math.max(1, log2Ceil(p.retirementBufferSize)).W)
  val ctx_slot = UInt(p.ctxBits.W)
  require(p.ctxGenerationBits + p.ownerOpSeqBits + p.slotGenerationBits +
    math.max(1, log2Ceil(p.retirementBufferSize)) + p.ctxBits <= p.nativeRobTagBits)

  def owner: OwnerTag = {
    val result = Wire(new OwnerTag(p))
    result.ctx_slot := ctx_slot
    result.ctx_generation := ctx_generation
    result.owner_op_seq := owner_op_seq
    result.subop_id := 0.U
    result
  }
  def robTag: RobTag = {
    val result = Wire(new RobTag(p))
    result.ctx_slot := ctx_slot
    result.rob_slot := rob_slot
    result.slot_generation := slot_generation
    result
  }
}

object NativeRobIdentity {
  def pack(p: Parameters)(owner: OwnerTag, tag: RobTag): UInt = {
    val key = Cat(owner.ctx_generation, owner.owner_op_seq, tag.slot_generation,
      tag.rob_slot, owner.ctx_slot)
    require(key.getWidth <= p.nativeRobTagBits)
    key.pad(p.nativeRobTagBits)
  }
  def unpack(p: Parameters)(bits: UInt): NativeRobIdentity = {
    val key = Wire(new NativeRobIdentity(p))
    val slotEnd = p.ctxBits + math.max(1, log2Ceil(p.retirementBufferSize))
    val slotGenEnd = slotEnd + p.slotGenerationBits
    val opSeqEnd = slotGenEnd + p.ownerOpSeqBits
    key.ctx_slot := bits(p.ctxBits - 1, 0)
    key.rob_slot := bits(slotEnd - 1, p.ctxBits)
    key.slot_generation := bits(slotGenEnd - 1, slotEnd)
    key.owner_op_seq := bits(opSeqEnd - 1, slotGenEnd)
    key.ctx_generation := bits(opSeqEnd + p.ctxGenerationBits - 1, opSeqEnd)
    key
  }
}

/** Retired flags-delta published at an entry's own retirement beat (W2-02/W2-04, CFG-04). */
class RetiredFlagsDeltaIO(p: Parameters) extends Bundle {
  val valid         = Bool()
  val owner         = new OwnerTag(p)
  val fflags        = UInt(5.W)
  val vxsat         = Bool()
  val replaceFflags = Bool()
  val replaceVxsat  = Bool()
  val commitsFrm    = Bool()
  val frmValue      = UInt(3.W)
}

/** HW fflags/vxsat delta (FloatCore/RVV); parks at its ROB slot until retirement.
  *
  * Identity is the PAIR `(rob_tag, owner)`: `slot_generation` alone cannot reject a delta
  * from a previous task, because a Context-slot reset (perCtxReset) clears `slotGen` back
  * to 0, so an old `{slot 0, gen 0}` tag would alias the new occupant of the same physical
  * slot. `owner.ctx_generation` is monotonic across task reuse (incremented by `advanceGen`,
  * never reset), so requiring BOTH matches closes the ABA and stale-generation windows
  * without changing the frozen `rob_tag.yaml` RobTag encoding (W2-04 / CTX-08/09, INV-15).
  */
class ParkedFlagsDeltaIO(p: Parameters) extends Bundle {
  val valid         = Bool()
  val owner         = new OwnerTag(p)
  val rob_tag       = new RobTag(p)
  val fflags        = UInt(5.W)
  val vxsat         = Bool()
  val replaceFflags = Bool()
  val replaceVxsat  = Bool()
}

/** Software fflags/fcsr/frm CSR write observed one beat after dispatch; parks at its slot. */
class ParkedCsrDeltaIO(p: Parameters) extends Bundle {
  val valid         = Bool()
  val owner         = new OwnerTag(p)
  val fflags        = UInt(5.W)
  val vxsat         = Bool()
  val replaceFflags = Bool()
  val replaceVxsat  = Bool()
  val commitsFrm    = Bool()
  val frmValue      = UInt(3.W)
}

/** Per-op architectural config payload (vset/mset) captured at the op's own
  * execution and committed ONLY at its ROB retirement (W2-04 / C027). Masks include
  * the pinned ISA's implicit effects: vset* clears MTYPE; msetmtype/i also clears
  * VL and updates VTYPE; msettn writes VL; msettm/tk writes MTYPE. The payload is
  * the op's IMMUTABLE computed state, never shared engine state sampled at retire.
  */
class ParkedConfigIO(p: Parameters) extends Bundle {
  val valid     = Bool()
  val owner     = new OwnerTag(p)
  val rob_tag   = new RobTag(p)
  val wrVl      = Bool()
  val wrVtype   = Bool()
  val wrMtype   = Bool()
  val vl        = UInt(log2Ceil(p.rvvVlen + 1).W)
  val vtype     = UInt(p.xlen.W)
  val mtype     = UInt(p.xlen.W)
}

/** Retire-point config commit record published at the entry's own retirement beat. */
class RetiredConfigIO(p: Parameters) extends Bundle {
  val valid     = Bool()
  val rob_tag   = new RobTag(p)
  val wrVl      = Bool()
  val wrVtype   = Bool()
  val wrMtype   = Bool()
  val vl        = UInt(log2Ceil(p.rvvVlen + 1).W)
  val vtype     = UInt(p.xlen.W)
  val mtype     = UInt(p.xlen.W)
}

/** Owned scalar/float/vector/VME writeback bundles carrying `OwnerTag` / `RobTag` (`W2-02`). */
class OwnedRegfileWriteDataIO(p: Parameters) extends Bundle {
  val addr  = UInt(p.scalarRegCountWidth.W)
  val data  = UInt(p.xlen.W)
  val owner = new OwnerTag(p)
}

class OwnedFloatWriteDataIO(p: Parameters) extends Bundle {
  val addr  = UInt(p.floatRegCountWidth.W)
  val data  = UInt(32.W)
  val owner = new OwnerTag(p)
}

class OwnedFRegfileWrite(p: Parameters) extends Bundle {
  val valid = Input(Bool())
  val addr  = Input(UInt(p.floatRegCountWidth.W))
  val data  = Input(new Fp32)
  val owner = Input(new OwnerTag(p))
}

class OwnedVectorWriteDataIO(p: Parameters) extends Bundle {
  val w_valid        = Bool()
  val addr           = UInt(p.rvvRegCountWidth.W)
  val data           = Option.when(p.enableVerification)(UInt(p.lsuDataBits.W))
  val uop_pc         = Option.when(p.enableVerification)(UInt(p.programCounterBits.W))
  val last_uop_valid = Bool()
  val rob_tag        = new RobTag(p)
}

class OwnedTileWriteDataIO(p: Parameters) extends Bundle {
  val rob_tag  = new RobTag(p)
  val is_store = Bool()
  val mask     = UInt(p.vmeMaxTileWrites.W)
  val idx      = UInt(p.vmeRegCountWidth.W)
  val data = Option.when(p.enableVerification)(
    Vec(p.vmeMaxTileWrites, Vec(p.vmeNumSubtiles, UInt(p.vmeSubtileBits.W)))
  )
  val pc = Option.when(p.enableVerification)(UInt(p.programCounterBits.W))
}

class OwnedMtypeWriteDataIO(p: Parameters) extends Bundle {
  val rob_tag = new RobTag(p)
  val data    = Option.when(p.enableVerification)(UInt(p.xlen.W))
}
/** Unique per-Context issue-stall reasons (C028 / W2-03, `perctx_issue.yaml`).
  *
  * PMU names follow the sealed `perctx_issue.yaml` stall_reasons (validator set plus
  * `added_by_cs1: [WAIT_REGION, WAIT_CSR, WAIT_FETCH]`). Exactly one reason is
  * recorded per stalled Context per cycle under the fixed priority
  * WAIT_EVENT > WAIT_REGION > WAIT_FETCH > WAIT_CSR > WAIT_OPERAND > WAIT_DEST >
  * WAIT_ENGINE_QUEUE. A Context that issues this cycle, or that is parked, cancelled,
  * architecturally halted, frozen by a Tile fault, or not yet launchable, records NONE.
  *
  * Declared here (base library) because `CoreContextIO` observes it; the Scheduler
  * module in the scalar library consumes it. WAIT_EVENT and WAIT_REGION derive from
  * the W6/W3 read-only projections (`waitBusy` / `regionBusy`); the region projection
  * is the frozen C012 contract field — C028 never instantiates a VME.
  */
object IssueStallReason extends ChiselEnum {
  val NONE, WAIT_EVENT, WAIT_REGION, WAIT_FETCH, WAIT_CSR, WAIT_OPERAND, WAIT_DEST,
      WAIT_ENGINE_QUEUE = Value
}

/** Per-Context cycle counters for each unique stall reason. A counter clears ONLY on
  * its own Context's `advanceGen` safe-reuse pulse (INV-15); a peer Context's reuse
  * never wipes these counts.
  */
class SchedulerStallCounters extends Bundle {
  val event       = UInt(16.W)
  val region      = UInt(16.W)
  val fetch       = UInt(16.W)
  val csr         = UInt(16.W)
  val operand     = UInt(16.W)
  val dest        = UInt(16.W)
  val engineQueue = UInt(16.W)
}

/** Flat fields are inherited at each bridge so the external pins are UInt,
  * not per-element Vec ports. Lane zero is the least significant slice.
  */
class CuMultiPorts(p: Parameters) extends Bundle {
  val cuRoute       = p.cuMulti.map(m => Input(UInt((p.contextCount * m.slots).W)))
  // Each E2 route selects one AM bank and a cu_move_ledger transaction.
  // W6 returns the same 32-bit transaction on a single broadcast channel.
  val cuBank         = p.cuMulti.map(_ => Input(UInt(p.contextCount.W)))
  val cuTxn          = p.cuMulti.map(_ => Input(UInt((p.contextCount * 32).W)))
  // The MAC selection is captured at E2. A VLE fill is independent of
  // that selection: it can target a future block before its AM seed.
  val cuStream       = p.cuMulti.map(_ => Input(UInt(p.contextCount.W)))
  val cuGroup        = p.cuMulti.map(_ => Input(UInt(p.contextCount.W)))
  val cuBlock        = p.cuMulti.map(_ => Input(UInt((p.contextCount * 6).W)))
  val cuPhase        = p.cuMulti.map(_ => Input(UInt((p.contextCount * 64).W)))
  val cuFillRoute    = p.cuMulti.map(m => Input(UInt(m.slots.W)))
  val cuFillReady    = p.cuMulti.map(_ => Output(UInt(1.W)))
  val cuFillCtx      = p.cuMulti.map(_ => Input(UInt(p.ctxBits.W)))
  val cuFillGen      = p.cuMulti.map(_ => Input(UInt(p.ctxGenerationBits.W)))
  val cuFillPhase    = p.cuMulti.map(_ => Input(UInt(64.W)))
  val cuFillTxn      = p.cuMulti.map(_ => Input(UInt(32.W)))
  val cuFillSeq      = p.cuMulti.map(_ => Input(UInt(p.ownerOpSeqBits.W)))
  val cuFillBlock    = p.cuMulti.map(_ => Input(UInt(6.W)))
  val cuFillGroup    = p.cuMulti.map(_ => Input(UInt(1.W)))
  val cuFillSide     = p.cuMulti.map(_ => Input(UInt(1.W)))
  val cuFillRow      = p.cuMulti.map(_ => Input(UInt(5.W)))
  val cuFillData     = p.cuMulti.map(_ => Input(UInt(256.W)))
  val cuHoldSeq      = p.cuMulti.map(_ => Input(UInt(p.ownerOpSeqBits.W)))
  val cuHoldCycles   = p.cuMulti.map(_ => Input(UInt(32.W)))
  val cuOperandBusy  = p.cuMulti.map(m => Output(UInt(m.slots.W)))
  val cuReleaseValid = p.cuMulti.map(_ => Input(Bool()))
  val cuReleaseTxn   = p.cuMulti.map(_ => Input(UInt(32.W)))
  val cuCancel      = p.cuMulti.map(_ => Input(UInt(p.contextCount.W)))
  val cuBusy        = p.cuMulti.map(m => Output(UInt(m.slots.W)))
  val cuVectorQuiet = p.cuMulti.map(_ => Output(UInt(p.contextCount.W)))
  val cuCommitValid = p.cuMulti.map(m => Output(UInt(m.slots.W)))
  val cuCommitTag   = p.cuMulti.map(m => Output(UInt((m.slots * p.nativeRobTagBits).W)))
  val cuFlagValid   = p.cuMulti.map(m => Output(UInt(m.flags.W)))
  val cuFlagTag     = p.cuMulti.map(m => Output(UInt((m.flags * p.nativeRobTagBits).W)))
  val cuFlagBits    = p.cuMulti.map(m => Output(UInt((m.flags * 5).W)))
  val cuFault       = p.cuMulti.map(_ => Output(Bool()))
  val cuInstances   = p.cuMulti.map(m => Output(UInt(log2Ceil(m.slots + 1).W)))
  val cuV4SupplyFilled = p.cuMulti.map(_ => Output(UInt(32.W)))
  val cuE2Pc        = Option.when(p.cuLaneObs)(Output(UInt((p.instructionLanes * p.programCounterBits).W)))
  val cuDrainRow    = Option.when(p.cuLaneObs)(Output(UInt((p.instructionLanes * p.xlen).W)))
  val cuR5Supply    = Option.when(p.cuLaneObs)(Input(UInt(1778.W)))
  val cuR5Reply     = Option.when(p.cuLaneObs)(Output(UInt(9.W)))
  val cuV4FirstGroup = Option.when(p.cuLaneObs)(Input(UInt(20.W)))
  val cuV4StoreChainBusy = Option.when(p.cuLaneObs)(Output(UInt(20.W)))
  val cuV4N1Exec       = Option.when(p.cuLaneObs && p.cuMulti.isEmpty)(Input(Bool()))
  val cuV4N1Valid      = Option.when(p.cuLaneObs && p.cuMulti.isEmpty)(Input(UInt(4.W)))
  val cuV4N1Bank       = Option.when(p.cuLaneObs && p.cuMulti.isEmpty)(Input(UInt(4.W)))
  val cuV4N1Txn        = Option.when(p.cuLaneObs && p.cuMulti.isEmpty)(Input(UInt(128.W)))
  val cuV4N1RelValid   = Option.when(p.cuLaneObs && p.cuMulti.isEmpty)(Input(Bool()))
  val cuV4N1RelTxn     = Option.when(p.cuLaneObs && p.cuMulti.isEmpty)(Input(UInt(32.W)))
  val cuV4N1HoldSeq    = Option.when(p.cuLaneObs && p.cuMulti.isEmpty)(Input(UInt(p.ownerOpSeqBits.W)))
  val cuV4N1HoldCycles = Option.when(p.cuLaneObs && p.cuMulti.isEmpty)(Input(UInt(32.W)))
  val cuV4N1Fault      = Option.when(p.cuLaneObs && p.cuMulti.isEmpty)(Output(Bool()))

  def connectCu(child: CuMultiPorts): Unit = {
    if (p.cuLaneObs) {
      cuE2Pc.get := child.cuE2Pc.get
      cuDrainRow.get := child.cuDrainRow.get
      child.cuR5Supply.get := cuR5Supply.get
      cuR5Reply.get := child.cuR5Reply.get
      child.cuV4FirstGroup.get := cuV4FirstGroup.get
      cuV4StoreChainBusy.get := child.cuV4StoreChainBusy.get
      if (p.cuMulti.isEmpty) {
        child.cuV4N1Exec.get := cuV4N1Exec.get
        child.cuV4N1Valid.get := cuV4N1Valid.get
        child.cuV4N1Bank.get := cuV4N1Bank.get
        child.cuV4N1Txn.get := cuV4N1Txn.get
        child.cuV4N1RelValid.get := cuV4N1RelValid.get
        child.cuV4N1RelTxn.get := cuV4N1RelTxn.get
        child.cuV4N1HoldSeq.get := cuV4N1HoldSeq.get
        child.cuV4N1HoldCycles.get := cuV4N1HoldCycles.get
        cuV4N1Fault.get := child.cuV4N1Fault.get
      }
    }
    connectCuMulti(child)
  }

  private def connectCuMulti(child: CuMultiPorts): Unit = p.cuMulti.foreach { _ =>
    child.cuRoute.get := cuRoute.get
    child.cuBank.get := cuBank.get
    child.cuTxn.get := cuTxn.get
    child.cuStream.get := cuStream.get
    child.cuGroup.get := cuGroup.get
    child.cuBlock.get := cuBlock.get
    child.cuPhase.get := cuPhase.get
    child.cuFillRoute.get := cuFillRoute.get
    cuFillReady.get := child.cuFillReady.get
    child.cuFillCtx.get := cuFillCtx.get
    child.cuFillGen.get := cuFillGen.get
    child.cuFillPhase.get := cuFillPhase.get
    child.cuFillTxn.get := cuFillTxn.get
    child.cuFillSeq.get := cuFillSeq.get
    child.cuFillBlock.get := cuFillBlock.get
    child.cuFillGroup.get := cuFillGroup.get
    child.cuFillSide.get := cuFillSide.get
    child.cuFillRow.get := cuFillRow.get
    child.cuFillData.get := cuFillData.get
    child.cuHoldSeq.get := cuHoldSeq.get
    child.cuHoldCycles.get := cuHoldCycles.get
    cuOperandBusy.get := child.cuOperandBusy.get
    child.cuReleaseValid.get := cuReleaseValid.get
    child.cuReleaseTxn.get := cuReleaseTxn.get
    child.cuCancel.get := cuCancel.get
    cuBusy.get := child.cuBusy.get
    cuVectorQuiet.get := child.cuVectorQuiet.get
    cuCommitValid.get := child.cuCommitValid.get
    cuCommitTag.get := child.cuCommitTag.get
    cuFlagValid.get := child.cuFlagValid.get
    cuFlagTag.get := child.cuFlagTag.get
    cuFlagBits.get := child.cuFlagBits.get
    cuFault.get := child.cuFault.get
    cuInstances.get := child.cuInstances.get
    cuV4SupplyFilled.get := child.cuV4SupplyFilled.get
  }
}

/** Per-Context control/observability interface exposed by `SCore` and `Core` (C026 / W2-02). */
class CoreContextIO(p: Parameters) extends CuMultiPorts(p) {
  val cuSelectPc  = p.cuMulti.map(_ => Output(UInt(p.programCounterBits.W)))
  val cuPending   = p.cuMulti.map(_ => Input(UInt(p.contextCount.W)))
  val cuIntervene = p.cuMulti.map(_ => Output(UInt(p.contextCount.W)))
  val cuScalarIsolate = p.cuMulti.map(_ => Output(UInt(p.contextCount.W)))
  val cuLsuQuiet = p.cuMulti.map(_ => Output(UInt(p.contextCount.W)))
  val cuV4SupplyHint = p.cuMulti.map(_ => Input(UInt(2.W)))
  val cuV4ArbObs     = p.cuMulti.map(_ => Output(UInt(3.W)))
  val ctxSelect = Input(UInt(p.ctxBits.W)) // DM/debug bank ownership ONLY (C027):
  // routes DM CSR/GPR/FPR debug accesses and debug-mode entry to the selected bank.
  // It NEVER steers instruction issue — `issueCtx` observes the RR selection.
  val issueCtx  = Output(UInt(p.ctxBits.W)) // RR-selected issue Context (C028)
  val advanceGen        = Input(Vec(p.contextCount, Bool()))
  val perCtxGeneration  = Output(Vec(p.contextCount, UInt(p.ctxGenerationBits.W)))
  val perCtxNextOpSeq   = Output(Vec(p.contextCount, UInt(p.ownerOpSeqBits.W)))
  val perCtxRobSpace    = Output(Vec(p.contextCount, UInt(log2Ceil(p.retirementBufferSize + 1).W)))
  val perCtxRobEmpty    = Output(Vec(p.contextCount, Bool()))
  val perCtxNRetired    = Output(Vec(p.contextCount, UInt(log2Ceil(p.retirementLanes + 1).W)))
  val perCtxTrapRetired = Output(Vec(p.contextCount, Bool()))
  val staleRfRejected   = Output(UInt(16.W))
  val staleRobRejected  = Output(UInt(16.W))
  val staleCsrRejected  = Output(UInt(16.W))
  // W2-04 lifecycle extension (C027/C040; field names fixed by parent contract — SCore
  // wiring is layered by patch 0404, do not renumber or rename):
  val perCtxPark           = Input(Vec(p.contextCount, Bool()))
  val parkGen              = Input(Vec(p.contextCount, UInt(p.ctxGenerationBits.W)))
  val cancelValid          = Input(Vec(p.contextCount, Bool()))
  val cancelGen            = Input(Vec(p.contextCount, UInt(p.ctxGenerationBits.W)))
  val pendingLaunch        = Input(Vec(p.contextCount, Bool()))
  val waitBusy             = Input(Vec(p.contextCount, Bool()))
  val regionBusy           = Input(Vec(p.contextCount, Bool()))
  val perCtxParked         = Output(Vec(p.contextCount, Bool()))
  val perCtxCancelled      = Output(Vec(p.contextCount, Bool()))
  val perCtxBackendDrained = Output(Vec(p.contextCount, Bool()))
  val tileIssueFreeze      = Output(Bool())
  val tileQuiescent        = Output(Bool())
  val staleControlRejected = Output(UInt(16.W))
  // C028 / W2-03 frontend lifecycle: the first fetch of a slot unlocks ONLY on an
  // accepted Task with an installed program; the entry pulse carries the entry PC
  // (replaces the legacy boot-PC-through-CSR path). Never inferred from reset.
  val ctxAccepted  = Input(Vec(p.contextCount, Bool()))
  val programReady = Input(Vec(p.contextCount, Bool()))
  val entryStart   = Input(Vec(p.contextCount, Valid(UInt(p.fetchAddrBits.W))))
  // C028 frontend observability: live fetch epoch per Context and the summed stale
  // frontend rejects (old epoch/generation packets; INV-15).
  val perCtxFetchEpoch  = Output(Vec(p.contextCount, UInt(p.ownerOpSeqBits.W)))
  val fetchStaleRejected = Output(UInt(32.W))
  // C028 scheduler accounting: unique per-Context stall reason (IssueStallReason
  // encoding) and per-reason cycle counters.
  val perCtxWaitReason = Output(Vec(p.contextCount, UInt(IssueStallReason().getWidth.W)))
  val perCtxStallCycles = Output(Vec(p.contextCount, new SchedulerStallCounters))
  // Architectural per-Context GPR observation (banked RF read; C040 top and W2-03
  // core-level acceptance). `rfDebugAddr` selects the register in every bank.
  val rfDebugAddr = Input(UInt(p.scalarRegCountWidth.W))
  val rfObserve   = Input(Bool()) // true: rfDebugAddr owns the RF debug read port
  val perCtxRfData = Output(Vec(p.contextCount, UInt(p.xlen.W)))
  // C040e / W2-06: launch entry register write. A pulse on launchA0Valid(c) writes the
  // shared launchA0Data word into GPR x10 of Context c's bank through the ordinary
  // writeback arbitration, generation-tagged with the live generation. The integrator
  // pulses it strictly before entryStart, so no instruction of the launching task can
  // yet exist and the write can never contend with an architectural writeback.
  // Gated to the external-LSU variant: legacy no-debug/default Core variants
  // keep their exact IO shape and need no launch injection.
  val launchA0Valid = Option.when(p.externalScalarLsu)(Input(Vec(p.contextCount, Bool())))
  val launchA0Data  = Option.when(p.externalScalarLsu)(Input(UInt(p.xlen.W)))
  // C044 (W3-03): W2 dispatch gate E1 pre-queue request/allow & redirect and RvvFrontEnd
  // E2 accepted-beat consume lines (gated on p.enableVme; scalar-only Core IO unchanged).
  val vmeE1ReqValid     = Option.when(p.enableVme)(Output(Vec(p.contextCount, Bool())))
  val vmeE1HeadOpSeq    = Option.when(p.enableVme)(Output(Vec(p.contextCount, UInt(p.ownerOpSeqBits.W))))
  val vmeE1Allow        = Option.when(p.enableVme)(Input(Vec(p.contextCount, Bool())))
  val vmeE1RegionParked = Option.when(p.enableVme)(Input(Vec(p.contextCount, Bool())))
  val vmeE1Redirect     = Option.when(p.enableVme)(Output(Vec(p.contextCount, Bool())))
  val vmeE2AcceptValid  = Option.when(p.enableVme)(Output(Vec(p.instructionLanes, Bool())))
  val vmeE2AcceptCtx    = Option.when(p.enableVme)(Output(Vec(p.instructionLanes, UInt(p.ctxBits.W))))
  val vmeE2AcceptIsTile = Option.when(p.enableVme)(Output(Vec(p.instructionLanes, Bool())))
  // C048: owner-qualified E2 identity / settlement / flag-ledger / Zvt observation.
  val vmeE2AcceptRobTag = Option.when(p.enableVme)(Output(Vec(p.instructionLanes, UInt(p.nativeRobTagBits.W))))
  val modePolicyReject  = Option.when(p.enableVme)(Input(Vec(p.instructionLanes, Bool())))
  val vmeSettleValid    = Option.when(p.enableVme)(Output(Vec(p.instructionLanes, Bool())))
  val vmeSettlePc       = Option.when(p.enableVme)(Output(Vec(p.instructionLanes, UInt(p.programCounterBits.W))))
  val vmeSettleOpClass  = Option.when(p.enableVme)(Output(Vec(p.instructionLanes, UInt(4.W))))
  val vmeSettleTileIdx  = Option.when(p.enableVme)(Output(Vec(p.instructionLanes, UInt(4.W))))
  val vmeSettleSeedKind = Option.when(p.enableVme)(Output(Vec(p.instructionLanes, UInt(2.W))))
  val vmeSettleFrm      = Option.when(p.enableVme)(Output(Vec(p.instructionLanes, UInt(3.W))))
  val vmeSettleClampViol = Option.when(p.enableVme)(Output(Vec(p.instructionLanes, Bool())))
  val vmeSettleMsetIsTn = Option.when(p.enableVme)(Output(Vec(p.instructionLanes, Bool())))
  val vmeSettlePrevVlNz = Option.when(p.enableVme)(Output(Vec(p.instructionLanes, Bool())))
  val vmeSettleFire     = Option.when(p.enableVme)(Output(Vec(p.instructionLanes, Bool())))
  val vmeSettleStateVl  = Option.when(p.enableVme)(Output(Vec(p.instructionLanes, UInt(log2Ceil(p.rvvVlen + 1).W))))
  val vmeSettleStateVtype = Option.when(p.enableVme)(Output(Vec(p.instructionLanes, UInt(p.xlen.W))))
  val vmeSettleStateMtype = Option.when(p.enableVme)(Output(Vec(p.instructionLanes, UInt(p.xlen.W))))
  val vmeSettleCtx      = Option.when(p.enableVme)(Output(Vec(p.instructionLanes, UInt(p.ctxBits.W))))
  val vmeSettleRobTag   = Option.when(p.enableVme)(Output(Vec(p.instructionLanes, UInt(p.nativeRobTagBits.W))))
  val vmeSettleCtxGen   = Option.when(p.enableVme)(Output(Vec(p.instructionLanes, UInt(p.ctxGenerationBits.W))))
  val vmeE2AcceptOpClass = Option.when(p.enableVme)(Output(Vec(p.instructionLanes, UInt(4.W))))
  val e1ModeSnapshotVl    = Option.when(p.enableVme)(Output(Vec(p.contextCount, UInt(log2Ceil(p.rvvVlen + 1).W))))
  val e1ModeSnapshotVtype = Option.when(p.enableVme)(Output(Vec(p.contextCount, UInt(p.xlen.W))))
  val e1ModeSnapshotMtype = Option.when(p.enableVme)(Output(Vec(p.contextCount, UInt(p.xlen.W))))
  val cnCtxFflags       = Option.when(p.enableVme)(Output(Vec(p.contextCount, UInt(5.W))))
  val cnCtxVxsat        = Option.when(p.enableVme)(Output(Vec(p.contextCount, Bool())))
  val cnCtxZvtFflags    = Option.when(p.enableVme)(Output(Vec(p.contextCount, UInt(5.W))))
  val zvtComputeDone    = Option.when(p.enableVme)(Output(Bool()))
  val zvtStateCommitted = Option.when(p.enableVme)(Output(Bool()))
  val zvtBusy           = Option.when(p.enableVme)(Output(Bool()))
  val zvtModeFault      = Option.when(p.enableVme)(Output(Bool()))
  val zvtModeFaultOwner = Option.when(p.enableVme)(Output(UInt(p.ctxBits.W)))
  val zvtModeFaultTag   = Option.when(p.enableVme)(Output(UInt(p.nativeRobTagBits.W)))
  val vmeLsuOwnerErr    = Option.when(p.enableVme)(Output(Bool()))
  // C048: the real tagged Zvt commit handshake (one commit per cycle).
  val vmeRtValid   = Option.when(p.enableVme)(Output(Bool()))
  val vmeRtRobTag  = Option.when(p.enableVme)(Output(UInt(p.nativeRobTagBits.W)))
  val vmeRtIsStore = Option.when(p.enableVme)(Output(Bool()))
  val vmeRtMask    = Option.when(p.enableVme)(Output(UInt(p.vmeMaxTileWrites.W)))
  val vmeRtIdx     = Option.when(p.enableVme)(Output(UInt(p.vmeRegCountWidth.W)))
  // Owner-qualified per-op (RVV) and per-block (Zvt) flag deltas at the producing point.
  val cnFlagsValid       = Option.when(p.enableRvv)(Output(Vec(p.nativeFlagLanes, Bool())))
  val cnFlagsTag         = Option.when(p.enableRvv)(Output(Vec(p.nativeFlagLanes, UInt(p.nativeRobTagBits.W))))
  val cnFlagsFflags      = Option.when(p.enableRvv)(Output(Vec(p.nativeFlagLanes, UInt(5.W))))
  val cnFlagsVxsat       = Option.when(p.enableRvv)(Output(Vec(p.nativeFlagLanes, Bool())))
  val cnFlagsOwner       = Option.when(p.enableRvv)(Output(Vec(p.nativeFlagLanes, new OwnerTag(p))))
  val cnZvtFlagsValid    = Option.when(p.enableVme)(Output(Vec(p.nativeMatrixFlagLanes, Bool())))
  val cnZvtFlagsTag      = Option.when(p.enableVme)(Output(Vec(p.nativeMatrixFlagLanes, UInt(p.nativeRobTagBits.W))))
  val cnZvtFlagsFflags   = Option.when(p.enableVme)(Output(Vec(p.nativeMatrixFlagLanes, UInt(5.W))))
  val cnZvtFlagsOwner    = Option.when(p.enableVme)(Output(Vec(p.nativeMatrixFlagLanes, new OwnerTag(p))))
  // C048 declaration carrier: one pulse per Context (Csrrwi rd=x0 to 0x7ca..0x7ce).
  val declValid       = Option.when(p.enableVme)(Output(Vec(p.contextCount, Bool())))
  val declKind        = Option.when(p.enableVme)(Output(Vec(p.contextCount, UInt(3.W))))
  val declChainId     = Option.when(p.enableVme)(Output(Vec(p.contextCount, UInt(8.W))))
  val declPc          = Option.when(p.enableVme)(Output(Vec(p.contextCount, UInt(p.programCounterBits.W))))
  val declOwner       = Option.when(p.enableVme)(Output(Vec(p.contextCount, new OwnerTag(p))))
}

/** Live parent-instruction identities indexed by (Context, physical ROB slot).
  * FloatCore returns an OwnerTag and uses the associative lookup; native units
  * return the complete opaque key and validate it by direct slot lookup.
  */
class FlagsParkMap(p: Parameters) extends Module {
  val slotW = math.max(1, log2Ceil(p.retirementBufferSize))
  val nEntries = p.contextCount * p.retirementBufferSize
  private val indexW = math.max(1, log2Ceil(nEntries))
  val io = IO(new Bundle {
    val alloc = Vec(p.instructionLanes, Flipped(Valid(new Bundle {
      val owner = new OwnerTag(p)
      val rob_tag = new RobTag(p)
    })))
    val liveMask = Input(Vec(p.contextCount, UInt(p.retirementBufferSize.W)))
    val generation = Input(Vec(p.contextCount, UInt(p.ctxGenerationBits.W)))
    val pendingData = Input(Vec(p.contextCount, UInt(p.retirementBufferSize.W)))
    val trap = Input(Vec(p.contextCount, Bool()))
    val settled = Input(Vec(p.instructionLanes + 2, Valid(UInt(p.nativeRobTagBits.W))))
    val expectedKeys = Output(Vec(nEntries, UInt(p.nativeRobTagBits.W)))
    val live = Output(Vec(nEntries, Bool()))
    val returnable = Output(Vec(nEntries, Bool()))
    val float = new Bundle {
      val req = Input(new OwnerTag(p))
      val resp = Output(Valid(new RobTag(p)))
    }
  })
  val keys = RegInit(VecInit.fill(nEntries)(0.U(p.nativeRobTagBits.W)))
  val allocated = RegInit(VecInit.fill(nEntries)(false.B))
  val flushed = RegInit(VecInit.fill(nEntries)(false.B))
  for (i <- 0 until p.instructionLanes) {
    val slot = io.alloc(i).bits.rob_tag.rob_slot
    val ctx = io.alloc(i).bits.owner.ctx_slot
    val idx = ((ctx << slotW) | slot)(indexW - 1, 0)
    when(io.alloc(i).valid) {
      assert(ctx < p.contextCount.U)
      assert(io.alloc(i).bits.owner.ctx_slot === io.alloc(i).bits.rob_tag.ctx_slot)
      keys(idx) := NativeRobIdentity.pack(p)(io.alloc(i).bits.owner, io.alloc(i).bits.rob_tag)
      allocated(idx) := true.B
    }
  }
  val identities = keys.map(key => NativeRobIdentity.unpack(p)(key))
  for (i <- 0 until nEntries) {
    val ctx = i / p.retirementBufferSize
    val slot = i % p.retirementBufferSize
    val generationMatches = identities(i).ctx_generation === io.generation(ctx)
    io.live(i) := allocated(i) && io.liveMask(ctx)(slot) && generationMatches
    io.returnable(i) := allocated(i) && generationMatches && (io.liveMask(ctx)(slot) || flushed(i))
    val allocating = io.alloc.map(a => a.valid && a.bits.owner.ctx_slot === ctx.U &&
      a.bits.rob_tag.rob_slot === slot.U).reduce(_ || _)
    val settled = io.settled.map(s => s.valid && s.bits === keys(i)).reduce(_ || _)
    when(allocating || !generationMatches || settled) {
      flushed(i) := false.B
    }.elsewhen(io.trap(ctx) && io.liveMask(ctx)(slot) && io.pendingData(ctx)(slot)) {
      // Keep only the unfinished writebacks of the flushed partition eligible
      // for RF settlement; the RF's flushed scoreboard masks architectural writes.
      flushed(i) := true.B
    }
  }
  io.expectedKeys := keys
  val hits = VecInit((0 until nEntries).map { i =>
    io.live(i) && OwnerTag.matches(io.float.req, identities(i).owner)
  })
  assert(PopCount(hits) <= 1.U)
  io.float.resp.valid := hits.asUInt.orR
  io.float.resp.bits := Mux1H(hits, identities.map(_.robTag))
}
