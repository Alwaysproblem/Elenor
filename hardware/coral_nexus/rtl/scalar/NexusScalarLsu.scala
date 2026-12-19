// Copyright 2026 Google LLC
// SPDX-License-Identifier: Apache-2.0
package coralnpu

import chisel3._
import chisel3.util._
import common._

/** External scalar LSU of the Nexus Core variant (C040c): the `Lsu` interface of the Core
  * with every scalar / floating-point load and store carried by the C031 private transport
  * (`Core.io.scalarMemory`) instead of the legacy fixed-next-cycle DBus.
  *
  * What is real here and what is not modelled:
  *   - Operands are the decode-beat values Dispatch and the register files already present to
  *     the legacy LSU (`io.req`, `io.reqOwner`, `io.busPort`, `io.busPort_flt`). Every fired
  *     lane allocates one record in a bounded per-Context table (`creditCap` entries, the
  *     sealed per-Context credit decision). The record owns the instruction until the
  *     matching completion is consumed: a Context is drained only when its table is empty.
  *   - Requests are issued in program order from the head of the owning Context's table (the
  *     C031 bank engine is ingress-ordered per Context) and the head record is held stable
  *     under `ready` backpressure. Nothing of one Context ever waits on another Context's
  *     record: issue is per Context, and the only shared points are the single RF / ROB
  *     writeback ports, where at most one completion per port class is consumed per cycle
  *     and every other offered completion stays parked in the LSU.
  *   - A completion is matched by its identity only: `ctx_slot` must be the channel it
  *     arrived on and a live slot, and `(ctx_generation, owner_op_seq, subop_id)` must be the
  *     owner a live record was allocated with. The writeback then carries that record's
  *     ORIGINAL native `OwnerTag`; a completion naming no live record is consumed, counted
  *     and (in verification builds) asserted. No PC-keyed or generation-guessed lookup.
  *   - `COMPLETED` (and `ISOLATED`, which only a top-level LSU cancel can produce) settles the
  *     record exactly once: a store through `storeComplete`, a scalar load through `rd`, a
  *     floating raw-bit load through `rd_flt`. `FAULTED` is held in the table until it is the
  *     oldest live record of its Context and then raised as the legacy single-cycle
  *     `io.fault` (owner, epc, address): the trap always names the OLDEST faulting access,
  *     and no younger access of that Context is issued after any older fault was seen, so a
  *     younger store can never reach memory behind an older trap.
  *   - FENCE.I keeps its legacy path: accepted only while the LSU is idle (the decoder and
  *     scheduler `lsuActive` fence interlock), it raises the owner's fetch flush
  *     (`io.flush`, pc + 4) and blocks requests for that beat. Plain FENCE keeps its legacy
  *     path too: Dispatch retires it through the ROB in order.
  *   - A trap flush is owner-exact: the trapped Context's queued records are dropped;
  *     issued records retain their identities until matching completions drain without
  *     writeback. A peer Context's accepted work keeps completing.
  *   - RVV / VME memory ops never enter the scalar transport: with RVV enabled the real
  *     legacy datapath (`LsuV3`) stays instantiated for them on the legacy `ibus` / `dbus` /
  *     `ebus`, and the two engines share only the writeback ports (the scalar side yields).
  *     An op the scalar transport cannot carry (RV64-only widths, a vector op without the
  *     legacy engine) is never silently dropped: it settles as an access fault of its owner.
  */
class NexusScalarLsu(p: Parameters) extends Lsu(p) {
  import NexusScalarLsuParams._

  NexusScalarOwner.requireFits(p)
  require(p.xlen == dataBits, s"C040c: the C031 transport carries $dataBits-bit data, xlen is ${p.xlen}")
  require(
    p.programCounterBits <= pcBits && p.lsuAddrBits <= addressBits,
    s"C040c: pc ${p.programCounterBits} / address ${p.lsuAddrBits} bits exceed the C031 transport"
  )
  require(log2Ceil(p.scalarRegCount) <= rdBits, "C040c: rd does not fit the C031 transport")
  require(creditCap >= 2, s"C040c: degenerate per-Context record depth $creditCap")

  private val nCtx = p.contextCount
  private val lanes = p.instructionLanes
  private val depth = creditCap
  private val ptrW = log2Ceil(depth)
  private val cntW = log2Ceil(depth + 1)

  // Record states. DONE entries are freed slots still behind an older live record.
  private val StDone = 0.U(2.W)
  private val StQueued = 1.U(2.W)
  private val StOut = 2.U(2.W)
  private val StFaultHeld = 3.U(2.W)
  private val allDone = VecInit.fill(depth)(StDone)

  val nexus = IO(new Bundle {
    // Core.io.scalarMemory: the C031 private transport, one channel pair per Context.
    val memory = new NexusScalarMemoryIO(p)
    // Safe slot reuse of Context c: the Core proved the Context drained.
    val perCtxReset = Input(Vec(nCtx, Bool()))
    // The trap entry of Context c retired (owner-exact flush of that Context only).
    val perCtxTrapRetired = Input(Vec(nCtx, Bool()))
    // Free records of Context c (a destination resource of its head instruction).
    val perCtxFree = Output(Vec(nCtx, UInt(cntW.W)))
    // Records of Context c not yet settled by their completion (queued, issued, held fault
    // or discarded-but-still-outstanding). Part of the Context's backend-drained proof.
    val perCtxOutstanding = Output(Vec(nCtx, UInt(cntW.W)))
    // Completions that named no live record (folded into Core.io.ctx.staleRobRejected).
    val unmatched = Output(UInt(16.W))
    // ISOLATED completions settled (only a top-level LSU cancel can produce them).
    val isolated = Output(UInt(16.W))
    // C041 proof only: scalar-transport store completion (valid + owner).
    // The architectural io.storeComplete below stays merged (scalar + legacy
    // vector stores) because the ROB retires a store only on a matching pulse.
    val scalarStoreComplete = Output(Valid(new OwnerTag(p)))
  })

  private class Record extends Bundle {
    val owner = new OwnerTag(p)
    val pc = UInt(pcBits.W)
    val address = UInt(addressBits.W)
    val data = UInt(dataBits.W)
    val rd = UInt(rdBits.W)
    val byteCount = UInt(byteCountBits.W)
    val write = Bool()
    val unsignedLoad = Bool()
    val floatReg = Bool()
  }

  private val records = Seq.tabulate(nCtx)(_ => Reg(Vec(depth, new Record)))
  private val states = RegInit(VecInit.tabulate(nCtx, depth)((_, _) => StDone))
  private val heads = RegInit(VecInit.fill(nCtx)(0.U(ptrW.W)))
  private val counts = RegInit(VecInit.fill(nCtx)(0.U(cntW.W)))
  private val faultSeen = RegInit(VecInit.fill(nCtx)(false.B))
  private val faultReported = RegInit(VecInit.fill(nCtx)(false.B))
  private val trapped = RegInit(VecInit.fill(nCtx)(false.B))
  private val unmatched = RegInit(0.U(16.W))
  private val isolated = RegInit(0.U(16.W))
  private val flushCmd = RegInit(MakeInvalid(new FlushCmd))

  // ROB trap retirement depends on this cycle's writeback. Only its registered result
  // may gate writeback/ready, otherwise the retirement feedback is a combinational loop.
  // CU cancellation is qualified by SCore's live generation. Reuse the
  // trapped-owner drain: no new request or architectural write, but every
  // accepted C031 record still needs its exact response, including now.
  private def cancelled(c: Int): Bool = io.cuCancel.map(_(c)).getOrElse(false.B)
  private val ctxTrapped = VecInit.tabulate(nCtx)(c => trapped(c) || cancelled(c))

  // ---------------------------------------------------------------------------
  // Lane classification from the decoded LsuCmd the legacy LSU would have consumed.
  private val laneOp = io.req.map(_.bits.op)
  private val laneFire = io.req.map(_.fire)
  private val laneIsVector = laneOp.map(op =>
    LsuOp.isVector(op) || (if (p.enableVme) LsuOp.isTile(op) else false.B)
  )
  private val laneIsFenceI = laneOp.map(_ === LsuOp.FENCEI)
  private val laneIsByte = laneOp.map(_.isOneOf(LsuOp.LB, LsuOp.LBU, LsuOp.SB))
  private val laneIsHalf = laneOp.map(_.isOneOf(LsuOp.LH, LsuOp.LHU, LsuOp.SH, LsuOp.FLOAT_H))
  private val laneIsFloat = laneOp.map(_.isOneOf(LsuOp.FLOAT, LsuOp.FLOAT_H))
  private val laneIsUnsigned = laneOp.map(_.isOneOf(LsuOp.LBU, LsuOp.LHU))
  private val laneIsAccess = laneOp.map(_.isOneOf(
    LsuOp.LB, LsuOp.LH, LsuOp.LW, LsuOp.LBU, LsuOp.LHU,
    LsuOp.SB, LsuOp.SH, LsuOp.SW, LsuOp.FLOAT, LsuOp.FLOAT_H
  ))
  private val laneToLegacy = laneIsVector.map(_ && p.enableRvv.B)
  private val laneUnsupported = (0 until lanes).map(i => !laneIsAccess(i) && !laneIsFenceI(i) && !laneToLegacy(i))
  private val laneByteCount = (0 until lanes).map(i =>
    Mux(laneIsByte(i), 1.U(byteCountBits.W), Mux(laneIsHalf(i), 2.U(byteCountBits.W), 4.U(byteCountBits.W)))
  )

  // ---------------------------------------------------------------------------
  // V4-10: cross-path scalar <-> vector ordering helpers (register-derived,
  // monotonically falling while pending so both scalarMemory.req and io.dbus
  // remain irrevocable). Active only when RVV/legacy datapath is instantiated.
  private def opOlder(a: UInt, b: UInt): Bool = {
    val d = b - a
    (d =/= 0.U) && !d(d.getWidth - 1)
  }

  private def intervalsOverlap(aStart: UInt, aLen: UInt, bStart: UInt, bLen: UInt): Bool = {
    val aS = Cat(0.U(1.W), aStart.pad(32))
    val bS = Cat(0.U(1.W), bStart.pad(32))
    val aE = aS + aLen.pad(33)
    val bE = bS + bLen.pad(33)
    (aLen =/= 0.U) && (bLen =/= 0.U) && (aS < bE) && (bS < aE)
  }

  private def scalarRowMaskOverlap(
      dbusAddr: UInt,
      dbusWmask: UInt,
      sAddr: UInt,
      sBytes: UInt
  ): Bool = {
    val sA = sAddr.pad(32)
    val vA = dbusAddr.pad(32)
    val wM = dbusWmask.pad(32)
    val sEnd33 = Cat(0.U(1.W), sA) + sBytes.pad(33)
    val baseMask = Mux(
      sBytes === 0.U,
      0.U(36.W),
      Mux(sBytes === 1.U, "h1".U(36.W), Mux(sBytes === 2.U, "h3".U(36.W), "hf".U(36.W)))
    )
    val shifted = (baseMask << sA(4, 0))(35, 0)
    val sRow = sA(31, 5)
    val vRow = vA(31, 5)
    val inSameRow = (vRow === sRow) && ((wM & shifted(31, 0)) =/= 0.U)
    val inNextRow = !sEnd33(32) && (vRow === (sRow + 1.U)) &&
      ((wM(3, 0) & shifted(35, 32)) =/= 0.U)
    inSameRow || inNextRow
  }

  private val scalarCrossBlocked = WireDefault(VecInit.fill(nCtx)(false.B))

  // ---------------------------------------------------------------------------
  // Legacy datapath: instantiated only for RVV / VME memory ops.
  private val legacy = Option.when(p.enableRvv)(Module(new LsuV3(p)))

  private def legacyReady(i: Int): Bool =
    if (legacy.isDefined) legacy.get.io.req(i).ready else true.B

  legacy.foreach { leg =>
    leg.io.cuCancel.foreach(_ := io.cuCancel.get)
    io.cuLsuQuiet.foreach(_ := leg.io.cuLsuQuiet.get)
    io.cuLsuOperandReady.foreach(_ := leg.io.cuLsuOperandReady.get)
    for (i <- 0 until lanes) {
      leg.io.req(i).valid := io.req(i).valid && laneToLegacy(i)
      leg.io.req(i).bits := io.req(i).bits
    }
    leg.io.reqOwner := io.reqOwner
    leg.io.busPort := io.busPort
    if (p.enableFloat) {
      leg.io.busPort_flt.get := io.busPort_flt.get
    }
    leg.io.ibus <> io.ibus
    leg.io.dbusOwner.foreach(o => io.dbusOwner.foreach(_ := o))
    leg.io.ebus <> io.ebus
    leg.io.lsu2rvv.get <> io.lsu2rvv.get
    leg.io.rvv2lsu.get <> io.rvv2lsu.get
    leg.io.rvvState.get := io.rvvState.get
    if (p.enableVme) {
      leg.io.vme2lsu.get <> io.vme2lsu.get
      leg.io.lsu2vme.get <> io.lsu2vme.get
    }
    leg.io.pipelineFlush := io.pipelineFlush
    leg.io.flush.ready := io.flush.ready

    // Track every unsettled vector/tile op per Context from dispatch acceptance
    // until LsuV3 completion so younger overlapping scalar ops never overtake
    // queued/in-flight vector ops, and gate leg.io.dbus against older unsettled
    // scalar records with exact byte-lane overlap.
    val vecDepth = 8
    class VecEntry extends Bundle {
      val valid = Bool()
      val inSlot = Bool()
      val write = Bool()
      val resolved = Bool()
      val start = UInt(32.W)
      val len = UInt(32.W)
      val owner = new OwnerTag(p)
    }
    val vecTable = Seq.tabulate(nCtx)(_ => RegInit(VecInit.fill(vecDepth)(0.U.asTypeOf(new VecEntry))))
    val slotOwner = leg.io.dbusOwner.get

    val vecAdds = (0 until lanes).map { i =>
      val cls = CuExecEarlyObligations.classify(p, io.req(i).bits, io.busPort.addr(i), io.rvvState.get)
      val vstartVal = Mux(io.req(i).bits.vstartCleared.get, 0.U, io.rvvState.get.bits.vstart)
      val vlRaw = io.rvvState.get.bits.vl
      val vlTile = Mux(vlRaw < p.vmeTe.U, vlRaw, p.vmeTe.U)
      val isTileNoop = if (p.enableVme) {
        LsuOp.isTile(io.req(i).bits.op) && (vstartVal >= vlTile)
      } else {
        false.B
      }
      val take = laneFire(i) && laneToLegacy(i) && !isTileNoop && !(cls.resolved && cls.len === 0.U)
      (take, io.req(i).bits.store, io.reqOwner(i), cls)
    }

    val vecAllocOh = Seq.tabulate(nCtx, lanes)((_, _) => WireDefault(0.U(vecDepth.W)))
    val vecOverflow = WireDefault(VecInit.fill(nCtx)(false.B))
    for (c <- 0 until nCtx) {
      var used = 0.U(vecDepth.W)
      for (i <- 0 until lanes) {
        val (take, _, owner, _) = vecAdds(i)
        val isAdd = take && owner.ctx_slot === c.U && !ctxTrapped(c)
        val freeOh = VecInit(vecTable(c).map(!_.valid)).asUInt & (~used).asUInt
        val pick = Mux(isAdd && freeOh =/= 0.U, PriorityEncoderOH(freeOh), 0.U)
        vecAllocOh(c)(i) := pick
        used = used | pick
        when(isAdd && freeOh === 0.U) {
          vecOverflow(c) := true.B
        }
      }
      if (p.enableVerification) {
        assert(!vecOverflow(c), s"V4_10_ASSERT vecTable overflow for ctx $c")
      }
      val quietC = leg.io.cuLsuQuiet.map(_(c)).getOrElse(!leg.io.active)
      val cleared = nexus.perCtxReset(c) || nexus.perCtxTrapRetired(c) || cancelled(c)
      for (j <- 0 until vecDepth) {
        val e = vecTable(c)(j)
        val atSlot = leg.io.active && OwnerTag.matchesExact(slotOwner, e.owner)
        val stDone = leg.io.storeComplete.valid && OwnerTag.matchesExact(leg.io.storeComplete.bits, e.owner)
        val slotLeft = e.inSlot && !atSlot
        val passedInSlot = leg.io.active && (slotOwner.ctx_slot === c.U) &&
          (slotOwner.ctx_generation === e.owner.ctx_generation) &&
          opOlder(e.owner.owner_op_seq, slotOwner.owner_op_seq)
        val freed = stDone || slotLeft || passedInSlot || quietC
        val claimed = VecInit(vecAllocOh(c).map(_(j))).asUInt.orR
        when(claimed) {
          e.valid := true.B
          e.inSlot := false.B
          for (i <- 0 until lanes) {
            when(vecAllocOh(c)(i)(j)) {
              val a = vecAdds(i)
              e.write := a._2
              e.owner := a._3
              e.resolved := a._4.resolved
              e.start := a._4.start
              e.len := a._4.len
            }
          }
        }.otherwise {
          val keep = e.valid && !freed && !cleared
          e.valid := keep
          e.inSlot := keep && (e.inSlot || atSlot)
        }
      }

      val hState = states(c)(heads(c))
      val hRec = records(c)(heads(c))
      val hEnd33 = Cat(0.U(1.W), hRec.address.pad(32)) + hRec.byteCount.pad(33)
      scalarCrossBlocked(c) := (hState === StQueued) && vecTable(c).map { e =>
        val sameGen = e.owner.ctx_generation === hRec.owner.ctx_generation
        val older = opOlder(e.owner.owner_op_seq, hRec.owner.owner_op_seq)
        val rw = e.write || hRec.write
        val ov = !e.resolved || hEnd33(32) || intervalsOverlap(e.start, e.len, hRec.address, hRec.byteCount)
        e.valid && sameGen && older && rw && ov
      }.reduce(_ || _)
    }

    val vecCrossBlocked = leg.io.dbus.valid && (0 until nCtx).map { c =>
      (slotOwner.ctx_slot === c.U) && (0 until depth).map { j =>
        val r = records(c)(j)
        val liveRec = states(c)(j) =/= StDone
        val sameGen = r.owner.ctx_generation === slotOwner.ctx_generation
        val older = opOlder(r.owner.owner_op_seq, slotOwner.owner_op_seq)
        val rw = r.write || leg.io.dbus.write
        val ov = scalarRowMaskOverlap(leg.io.dbus.addr, leg.io.dbus.wmask, r.address, r.byteCount)
        liveRec && sameGen && older && rw && ov
      }.reduce(_ || _)
    }.reduce(_ || _)

    io.dbus.valid := leg.io.dbus.valid && !vecCrossBlocked
    io.dbus.write := leg.io.dbus.write
    io.dbus.pc := leg.io.dbus.pc
    io.dbus.addr := leg.io.dbus.addr
    io.dbus.adrx := leg.io.dbus.adrx
    io.dbus.size := leg.io.dbus.size
    io.dbus.wdata := leg.io.dbus.wdata
    io.dbus.wmask := leg.io.dbus.wmask
    leg.io.dbus.ready := io.dbus.ready && !vecCrossBlocked
    leg.io.dbus.rdata := io.dbus.rdata
  }
  if (legacy.isEmpty) {
    // No legacy engine: the legacy buses stay present (the Core keeps its port list) and idle.
    io.ibus.valid := false.B
    io.ibus.addr := 0.U
    io.dbus.valid := false.B
    io.dbus.write := false.B
    io.dbus.pc := 0.U
    io.dbus.addr := 0.U
    io.dbus.adrx := 0.U
    io.dbus.size := 0.U
    io.dbus.wdata := 0.U
    io.dbus.wmask := 0.U
    io.ebus.dbus.valid := false.B
    io.ebus.dbus.write := false.B
    io.ebus.dbus.pc := 0.U
    io.ebus.dbus.addr := 0.U
    io.ebus.dbus.adrx := 0.U
    io.ebus.dbus.size := 0.U
    io.ebus.dbus.wdata := 0.U
    io.ebus.dbus.wmask := 0.U
    io.dbusOwner.foreach(_ := OwnerTag.zero(p))
    io.ebus.internal := false.B
  }

  // Lane 0 is the Scheduler's `lsuReqReady` probe: it must stay independent of the selected
  // Context and of the lane's own op, so it is the AND of both engines' acceptance. Lanes
  // above 0 may key on their op class.
  io.req(0).ready := legacyReady(0) && !flushCmd.valid
  for (i <- 1 until lanes) {
    io.req(i).ready := Mux(laneToLegacy(i), legacyReady(i), !flushCmd.valid)
  }

  // ---------------------------------------------------------------------------
  // FENCE.I: the legacy fetch flush of the owner Context (accepted only while idle).
  private val fenceFire = laneFire(0) && laneIsFenceI(0)
  private val legacyFlushValid = legacy.map(_.io.flush.valid).getOrElse(false.B)
  flushCmd := Mux(
    fenceFire,
    MakeValid(true.B, FlushCmd(io.req(0).bits)),
    Mux(io.flush.fire || io.pipelineFlush, MakeInvalid(new FlushCmd), flushCmd)
  )
  io.flush.valid := flushCmd.valid || legacyFlushValid
  io.flush.pcNext := Mux(
    legacyFlushValid,
    legacy.map(_.io.flush.pcNext).getOrElse(0.U),
    flushCmd.bits.pcNext
  )

  // ---------------------------------------------------------------------------
  // Allocation: one record per fired scalar / float lane, in the owner's table.
  private val allocSel = Seq.tabulate(nCtx, lanes) { (c, i) =>
    laneFire(i) && !laneToLegacy(i) && !laneIsFenceI(i) &&
    io.reqOwner(i).ctx_slot === c.U && !ctxTrapped(c)
  }
  private val allocBefore = allocSel.map(_.scan(0.U(cntW.W))((acc, sel) => acc + sel.asUInt))
  private val allocCount = allocSel.map(sel => PopCount(sel))

  private def wrapAdd(base: UInt, offset: UInt): UInt = {
    val sum = base.pad(ptrW + 1) + offset.pad(ptrW + 1)
    Mux(sum >= depth.U, sum - depth.U, sum)(ptrW - 1, 0)
  }

  private def entryIndex(c: Int, lane: Int): UInt = {
    val pos = heads(c).pad(cntW + 2) + counts(c).pad(cntW + 2) + allocBefore(c)(lane).pad(cntW + 2)
    Mux(pos >= depth.U, pos - depth.U, pos)(ptrW - 1, 0)
  }

  private def laneRecord(i: Int): Record = {
    val r = Wire(new Record)
    val store = io.req(i).bits.store
    r.owner := io.reqOwner(i)
    r.pc := io.req(i).bits.pc.pad(pcBits)
    r.address := io.busPort.addr(i).pad(addressBits)
    r.data := (if (p.enableFloat) {
                 Mux(laneIsFloat(i), io.busPort_flt.get.data(i), io.busPort.data(i))
               } else {
                 io.busPort.data(i)
               }).pad(dataBits)
    r.rd := Mux(store, 0.U(rdBits.W), io.req(i).bits.addr.pad(rdBits))
    r.byteCount := laneByteCount(i)
    r.write := store
    // Floating loads are raw bits: never sign extended.
    r.unsignedLoad := Mux(laneIsFloat(i), true.B, laneIsUnsigned(i))
    r.floatReg := laneIsFloat(i)
    r
  }

  for (c <- 0 until nCtx; i <- 0 until lanes) {
    when(allocSel(c)(i)) {
      records(c)(entryIndex(c, i)) := laneRecord(i)
      // An op the scalar transport cannot carry settles as a fault of its own owner.
      states(c)(entryIndex(c, i)) := Mux(laneUnsupported(i), StFaultHeld, StQueued)
    }
  }

  // ---------------------------------------------------------------------------
  // Issue: in program order from the head of each Context's own table.
  private val headState = (0 until nCtx).map(c => states(c)(heads(c)))
  private val headRec = (0 until nCtx).map(c => records(c)(heads(c)))
  private val issue = (0 until nCtx).map(c =>
    headState(c) === StQueued && !faultSeen(c) && !ctxTrapped(c) && !flushCmd.valid &&
      !scalarCrossBlocked(c)
  )

  for (c <- 0 until nCtx) {
    val req = nexus.memory.req(c)
    req.valid := issue(c)
    req.bits.owner := NexusScalarOwner.fromOwnerTag(p)(headRec(c).owner)
    req.bits.pc := headRec(c).pc
    req.bits.address := headRec(c).address
    req.bits.data := headRec(c).data
    req.bits.rd := headRec(c).rd
    req.bits.byte_count := headRec(c).byteCount
    req.bits.write := headRec(c).write
    req.bits.unsigned_load := headRec(c).unsignedLoad
    req.bits.float_reg := headRec(c).floatReg
    req.bits.fence := false.B
    when(req.fire) {
      states(c)(heads(c)) := StOut
    }
  }

  // ---------------------------------------------------------------------------
  // Completion matching: identity only, range-checked before any narrowing.
  private val rsp = (0 until nCtx).map(c => nexus.memory.rsp(c))
  private val rspNative = Wire(Vec(nCtx, new OwnerTag(p)))
  private val rspLegal = Wire(Vec(nCtx, Bool()))
  private val hitOh = Wire(Vec(nCtx, Vec(depth, Bool())))
  private val anyHit = Wire(Vec(nCtx, Bool()))
  private val hitIdx = Wire(Vec(nCtx, UInt(ptrW.W)))
  private val rspFaulted = rsp.map(_.bits.final_state === FINAL_FAULTED.U(finalStateBits.W))
  private val rspIsolated = rsp.map(_.bits.final_state === FINAL_ISOLATED.U(finalStateBits.W))
  for (c <- 0 until nCtx) {
    val (native, legal) = NexusScalarOwner.toOwnerTag(p)(rsp(c).bits.owner, c.U)
    rspNative(c) := native
    rspLegal(c) := legal
    for (j <- 0 until depth) {
      hitOh(c)(j) := legal && states(c)(j) === StOut &&
        OwnerTag.matchesExact(native, records(c)(j).owner)
    }
    anyHit(c) := hitOh(c).asUInt.orR
    hitIdx(c) := PriorityEncoder(hitOh(c))
  }
  private val hitRec = (0 until nCtx).map(c => records(c)(hitIdx(c)))

  // Port classes of the offered, matched, non-faulted completions of live Contexts. A
  // FAULTED completion needs no writeback port; an unmatched one is simply drained.
  private def offered(c: Int, body: => Bool): Bool =
    rsp(c).valid && anyHit(c) && !rspFaulted(c) && !ctxTrapped(c) && body
  private val clsStore = (0 until nCtx).map(c => offered(c, hitRec(c).write))
  private val clsILoad = (0 until nCtx).map(c => offered(c, !hitRec(c).write && !hitRec(c).floatReg))
  private val clsFLoad = (0 until nCtx).map(c => offered(c, !hitRec(c).write && hitRec(c).floatReg))

  private val legacyRdValid = legacy.map(_.io.rd.valid).getOrElse(false.B)
  private val legacyFltValid = legacy.map(_.io.rd_flt.valid).getOrElse(false.B)
  private val legacyFaultValid = legacy.map(_.io.fault.valid).getOrElse(false.B)
  // C048: arbitration must not depend on pipelineFlush (io.fault is flush-suppressed, and
  // pipelineFlush comes from rob_io.trapRetired, whose retirement decision reads this
  // module's writeback port). The raw fault has no such combinational path.
  private val legacyRawFaultValid = legacy.flatMap(_.io.faultRaw).map(_.valid).getOrElse(false.B)

  // Table order of each Context. DONE entries from the head are free slots behind an older
  // live record; the first entry that is neither DONE nor absent is the oldest live record.
  private val freeRun = Wire(Vec(nCtx, UInt(cntW.W)))
  private val oldestIdx = Wire(Vec(nCtx, UInt(ptrW.W)))
  private val faultReady = Wire(Vec(nCtx, Bool()))
  private val live = Wire(Vec(nCtx, UInt(cntW.W)))
  for (c <- 0 until nCtx) {
    val notDone = Wire(Vec(depth, Bool()))
    for (k <- 0 until depth) {
      notDone(k) := !(k.U < counts(c) && states(c)(wrapAdd(heads(c), k.U)) === StDone)
    }
    freeRun(c) := PriorityEncoder(notDone :+ true.B)
    oldestIdx(c) := wrapAdd(heads(c), freeRun(c))
    faultReady(c) := freeRun(c) < counts(c) && !ctxTrapped(c) &&
      states(c)(oldestIdx(c)) === StFaultHeld
    live(c) := PopCount(states(c).map(_ =/= StDone))
  }
  private val oldestRec = (0 until nCtx).map(c => records(c)(oldestIdx(c)))

  /** Fixed channel-index priority: `blocked` is an occupancy of the same port by the legacy
    * engine or by a fault beat; a lower channel of the same class takes the port first.
    */
  private def byPriority(cls: Seq[Bool], blocked: Bool): Seq[Bool] = {
    val lower = cls.scan(false.B)(_ || _).init
    cls.zip(lower).map { case (own, lowerBusy) => own && !lowerBusy && !blocked }
  }

  private val faultGrant = byPriority(faultReady, legacyRawFaultValid)
  // C048: the legacy engine only produces vector/tile store notifications; scalar and
  // float stores come from C031. The untagged legacy storeComplete must not share the
  // C031 storeComplete port (the ROB retires vector stores via rd_rob2rt.last_uop), and
  // blocking the scalar grant on it would close a loop through pipelineFlush.
  private val fireFault = (0 until nCtx).map(c => faultGrant(c) && !faultReported(c))
  private val faultCycle = fireFault.reduce(_ || _) || legacyRawFaultValid
  private val grantStore = byPriority(clsStore, false.B)
  private val grantILoad = byPriority(clsILoad, legacyRdValid || faultCycle)
  private val grantFLoad = byPriority(clsFLoad, legacyFltValid || faultCycle)
  private val grantFault = (0 until nCtx).map(c => rsp(c).valid && anyHit(c) && rspFaulted(c))

  for (c <- 0 until nCtx) {
    // A trapped Context drains: every late completion of its discarded records is consumed.
    nexus.memory.rsp(c).ready := Mux(
      ctxTrapped(c),
      true.B,
      grantStore(c) || grantILoad(c) || grantFLoad(c) || grantFault(c) || (rsp(c).valid && !anyHit(c))
    )
  }

  private val takeStore = (0 until nCtx).map(c => rsp(c).fire && grantStore(c))
  private val takeILoad = (0 until nCtx).map(c => rsp(c).fire && grantILoad(c))
  private val takeFLoad = (0 until nCtx).map(c => rsp(c).fire && grantFLoad(c))

  private def legacyBits[T <: Data](select: LsuV3 => T, fallback: T): T =
    legacy.map(select).getOrElse(fallback)

  // ---------------------------------------------------------------------------
  // Legacy-interface outputs. The scalar engine yields every port to the legacy engine.
  io.rd.valid := legacyRdValid || takeILoad.reduce(_ || _)
  io.rd.bits.addr := Mux(
    legacyRdValid,
    legacyBits(_.io.rd.bits.addr, 0.U(p.scalarRegCountWidth.W)),
    MuxUpTo1H(0.U(p.scalarRegCountWidth.W), takeILoad.zip(hitRec.map(_.rd.pad(p.scalarRegCountWidth))))
  )
  io.rd.bits.data := Mux(
    legacyRdValid,
    legacyBits(_.io.rd.bits.data, 0.U(p.xlen.W)),
    MuxUpTo1H(0.U(p.xlen.W), takeILoad.zip(rsp.map(_.bits.data.pad(p.xlen))))
  )
  io.rdOwner := Mux(
    legacyRdValid,
    legacyBits(_.io.rdOwner, OwnerTag.zero(p)),
    MuxUpTo1H(OwnerTag.zero(p), takeILoad.zip(hitRec.map(_.owner)))
  )

  io.rd_flt.valid := legacyFltValid || takeFLoad.reduce(_ || _)
  io.rd_flt.bits.addr := Mux(
    legacyFltValid,
    legacyBits(_.io.rd_flt.bits.addr, 0.U(p.floatRegCountWidth.W)),
    MuxUpTo1H(
      0.U(p.floatRegCountWidth.W),
      takeFLoad.zip(hitRec.map(_.rd.pad(p.floatRegCountWidth)))
    )
  )
  io.rd_flt.bits.data := Mux(
    legacyFltValid,
    legacyBits(_.io.rd_flt.bits.data, 0.U(32.W)),
    MuxUpTo1H(0.U(32.W), takeFLoad.zip((0 until nCtx).map(c =>
      Mux(hitRec(c).byteCount === 2.U, Cat("hffff".U(16.W), rsp(c).bits.data(15, 0)), rsp(c).bits.data)
    )))
  )
  io.rdFltOwner := Mux(
    legacyFltValid,
    legacyBits(_.io.rdFltOwner, OwnerTag.zero(p)),
    MuxUpTo1H(OwnerTag.zero(p), takeFLoad.zip(hitRec.map(_.owner)))
  )

  // C031 scalar stores only. The same-cycle merged form is unsafe: grantStore
  // (byPriority(clsStore, false.B)) can consume a C031 response and mark the
  // record StDone while an owner mux selects the legacy owner, so the scalar
  // ROB never sees that completion (and the proof would report it taken). The
  // vector ROB does not consume this stream: it retires stores through
  // writeDataVector.last_uop/RobTag (RetirementBuffer tileDe2RtMatch).
  io.storeComplete.valid := takeStore.reduce(_ || _)
  io.storeComplete.bits := MuxUpTo1H(OwnerTag.zero(p), takeStore.zip(hitRec.map(_.owner)))
  // Proof-only scalar stream (no legacy merge); same owner as the C031 take.
  nexus.scalarStoreComplete.valid := takeStore.reduce(_ || _)
  nexus.scalarStoreComplete.bits := MuxUpTo1H(OwnerTag.zero(p), takeStore.zip(hitRec.map(_.owner)))

  // The legacy single-cycle fault of the oldest held fault. SCore masks the LSU RF write in
  // this beat, so no load is ever consumed in the same beat (grantILoad / grantFLoad above).
  private val scalarFault = Wire(Valid(new LsuFaultInfo(p)))
  scalarFault.valid := fireFault.reduce(_ || _)
  scalarFault.bits.write := MuxUpTo1H(false.B, fireFault.zip(oldestRec.map(_.write)))
  scalarFault.bits.addr := MuxUpTo1H(
    0.U(p.programCounterBits.W),
    fireFault.zip(oldestRec.map(_.address.pad(p.programCounterBits)))
  )
  scalarFault.bits.epc := MuxUpTo1H(
    0.U(p.programCounterBits.W),
    fireFault.zip(oldestRec.map(_.pc.pad(p.programCounterBits)))
  )
  scalarFault.bits.owner := MuxUpTo1H(OwnerTag.zero(p), fireFault.zip(oldestRec.map(_.owner)))
  if (p.enableRvv) {
    scalarFault.bits.vstart.get := MakeInvalid(UInt(log2Ceil(p.rvvVlen).W))
    io.faultRaw.get := legacy.get.io.faultRaw.get
    io.fault := Mux(legacyFaultValid, legacy.get.io.fault, scalarFault)
  } else {
    io.fault := scalarFault
  }

  // ---------------------------------------------------------------------------
  // State updates.
  for (c <- 0 until nCtx) {
    val consume = rsp(c).fire

    // A consumed completion settles its record exactly once.
    when(consume && anyHit(c)) {
      when(rspFaulted(c) && !ctxTrapped(c)) {
        states(c)(hitIdx(c)) := StFaultHeld
        faultSeen(c) := true.B
      }.otherwise {
        states(c)(hitIdx(c)) := StDone
      }
    }

    // A held fault leaves the table when it is the Context's oldest live record; only the
    // first one of a Context is ever raised (younger ones belong to the same trap).
    when(faultGrant(c)) {
      states(c)(oldestIdx(c)) := StDone
      when(fireFault(c)) {
        faultReported(c) := true.B
      }
    }

    when(nexus.perCtxReset(c)) {
      heads(c) := 0.U
      counts(c) := 0.U
      states(c) := allDone
      faultSeen(c) := false.B
      faultReported(c) := false.B
      trapped(c) := false.B
    }.elsewhen(nexus.perCtxTrapRetired(c) || cancelled(c)) {
      when(cancelled(c)) {
        faultSeen(c) := false.B
        faultReported(c) := false.B
      }
      // Preserve each outstanding owner, including its generation, until its own response.
      // A simultaneous matching response has already settled through the branch above.
      for (j <- 0 until depth) {
        when(states(c)(j) =/= StOut) {
          states(c)(j) := StDone
        }
      }
      trapped(c) := true.B
    }.otherwise {
      heads(c) := wrapAdd(heads(c), freeRun(c))
      counts(c) := counts(c) + allocCount(c) - freeRun(c)
    }

    nexus.perCtxFree(c) := depth.U(cntW.W) - counts(c)
    nexus.perCtxOutstanding(c) := live(c)
  }
  unmatched := unmatched + PopCount((0 until nCtx).map(c => rsp(c).fire && !anyHit(c)))
  isolated := isolated + PopCount((0 until nCtx).map(c =>
    rsp(c).fire && anyHit(c) && rspIsolated(c)
  ))
  nexus.unmatched := unmatched
  nexus.isolated := isolated

  io.queueCapacity := legacy.map(_.io.queueCapacity).getOrElse(7.U(3.W))
  io.active := flushCmd.valid || legacy.map(_.io.active).getOrElse(false.B) ||
    live.map(_ =/= 0.U).reduce(_ || _) || faultSeen.reduce(_ || _) || faultReported.reduce(_ || _)

  // ---------------------------------------------------------------------------
  if (p.enableVerification) {
    for (c <- 0 until nCtx) {
      assert(PopCount(hitOh(c)) <= 1.U, "C040C_ASSERT two live records share one owner")
      assert(
        counts(c) + allocCount(c) <= depth.U(cntW.W),
        "C040C_ASSERT per-Context record table overflow"
      )
      assert(
        !(nexus.memory.req(c).fire) || headRec(c).owner.ctx_slot === c.U,
        "C040C_ASSERT a request left on a channel that is not its owner's"
      )
      assert(
        !(rsp(c).fire && !anyHit(c)),
        "C040C_ASSERT a completion named no live record"
      )
      assert(
        !(rsp(c).fire && anyHit(c) && !ctxTrapped(c)) ||
          (rsp(c).bits.pc === hitRec(c).pc && rsp(c).bits.write === hitRec(c).write &&
            rsp(c).bits.rd === hitRec(c).rd && rsp(c).bits.float_reg === hitRec(c).floatReg),
        "C040C_ASSERT a completion echoed fields of another request"
      )
      assert(
        !(rsp(c).fire && anyHit(c) && !ctxTrapped(c) && rspIsolated(c) && rsp(c).bits.write),
        "C040C_ASSERT a store settled ISOLATED without a top-level cancel"
      )
    }
    for (i <- 0 until lanes) {
      assert(!(laneFire(i) && laneUnsupported(i)), "C040C_ASSERT an op the scalar transport cannot carry")
      if (i > 0) {
        assert(!(laneFire(i) && laneIsFenceI(i)), "C040C_ASSERT FENCE.I issued outside lane 0")
      }
    }
    assert(
      !(io.fault.valid && (takeILoad.reduce(_ || _) || takeFLoad.reduce(_ || _))),
      "C040C_ASSERT a fault beat coincided with a load writeback"
    )
    assert(PopCount(takeILoad) <= 1.U, "C040C_ASSERT two scalar loads took the writeback port")
    assert(PopCount(takeFLoad) <= 1.U, "C040C_ASSERT two float loads took the writeback port")
    assert(PopCount(takeStore) <= 1.U, "C040C_ASSERT two stores took the store-complete port")
    assert(PopCount(fireFault) <= 1.U, "C040C_ASSERT two faults fired in one beat")
  }
}
