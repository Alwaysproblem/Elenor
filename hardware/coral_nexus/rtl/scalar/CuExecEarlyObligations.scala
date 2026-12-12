// Copyright 2026 Google LLC
// SPDX-License-Identifier: Apache-2.0
package coralnpu

import chisel3._
import chisel3.util._
import coralnpu.rvv.RvvConfigState

/** T004 early in-flight memory-obligation tracker (W2; `cu_exec_n1` emission only).
  *
  * Tracks, per (Context, read|write) group, every scalar/vector load and store of the
  * Core from its EARLIEST IRREVOCABLE ACCEPTANCE — the dispatch handshake into the LSU,
  * which the instruction can no longer avoid except through a tracked trap/cancel/advance
  * — until its REAL settlement:
  *   - a scalar load settles when its C031 completion is consumed (the data was really
  *     delivered; a faulted/isolated completion consumed no Frame bytes),
  *   - a scalar store settles on the C048 scalar-only `storeComplete` owner match (the
  *     architectural merged storeComplete stays untouched) or its consumed completion,
  *   - a vector/tile op settles on its own native retirement (the ROB partition
  *     dequeue), which the RVV backend reaches only after its last data handshake.
  *
  * Address knowledge at acceptance: the RF bus port already presents the resolved base
  * (rs1 + immediate) in the dispatch beat, and every contiguous addressing class of the
  * LSU — normal scalar, unit-stride and segmented vector, whole-register, mask and tile —
  * has a provably contiguous byte extent, computed here with the SAME formulas the
  * `LsuUOp` reserve-station entry uses (`W2_06_cu_exec_carrier_spec` proves the
  * equivalence property; drift is a spec failure, not a silent guess). Strided and indexed
  * vector addressing can never be bounded by a contiguous envelope: those obligations are
  * recorded UNKNOWN and the group reports `known === 0` (conservative block). Absence is
  * NEVER inferred from DBus idleness or a busy flag: an obligation exists exactly while
  * its table entry exists.
  *
  * The outputs are core-flat 32-bit CPU byte addresses (see `CuEarlyRangeGroup`); the
  * Frame translation belongs to the consumer, which owns the trusted window table.
  *
  * Capacity: depth entries per group. The proven in-flight bound per (Context, direction)
  * is the sealed scalar credit cap (16, both directions combined) plus the shared vector
  * reserve station, super-slot and data handshake slots — below the default depth 32.
  * Exceeding it is an invariant violation: the assertion fires (fail loud, never a
  * silently dropped obligation).
  */
class CuExecEarlyObligations(p: Parameters, depth: Int = 32) extends Module {
  import CuExecEarlyObligations._

  require(depth >= 1, "CU early obligation table depth must be positive")

  private val nCtx = p.contextCount
  private val nLanes = p.instructionLanes

  val io = IO(new Bundle {
    /** LSU dispatch acceptance per lane (dispatch.io.lsu(i).fire with its payload).
      * `addr` is the RF bus port address of the same lane and beat: rs1 + immediate,
      * already resolved for every memory class. */
    val lane = Vec(nLanes, Input(new LaneProbe(p)))
    /** The RVV config state snapshot the LSU itself consumes (vtype/vl/vstart). */
    val rvvState = Input(Valid(new RvvConfigState(p)))
    /** C031 completion consumed on channel c (io.scalarMemory rsp valid && ready). */
    val scalarRspFire = Vec(nCtx, Input(Bool()))
    val scalarRspBits = Vec(nCtx, Input(new NexusScalarCompletion()))
    /** C048 scalar-only store completion (valid + owner). */
    val storeComplete = Input(Valid(new OwnerTag(p)))
    /** Native per-Context retirement lanes (the ROB partition dequeue view). */
    val retire = Vec(nCtx, Vec(p.retirementLanes, Input(Valid(new OwnerTag(p)))))
    /** In CU_MULTI cancelled is the physical isolation receipt, not the cancel
      * request. Other targets keep the original live-cancel semantics. */
    val trapRetired = Vec(nCtx, Input(Bool()))
    val cancelled = Vec(nCtx, Input(Bool()))
    val safeAdvance = Vec(nCtx, Input(Bool()))
    val groups = Output(Vec(nCtx * 2, new CuEarlyRangeGroup))
  })

  private class Entry extends Bundle {
    val valid = Bool()
    val vec = Bool() // vector/tile class: settles by retirement, not by transport
    val resolved = Bool()
    val start = UInt(32.W)
    val len = UInt(32.W)
    val owner = new OwnerTag(p)
  }

  private val table = Seq.tabulate(nCtx, 2) { case (_, _) =>
    RegInit(VecInit.fill(depth)(0.U.asTypeOf(new Entry)))
  }

  // ---------------------------------------------------------------------------
  // Acceptance classification (see object below; pure function of the lane payload).
  // ---------------------------------------------------------------------------
  private val adds = io.lane.map(probe => {
    val cls = classify(p, probe.cmd, probe.addr, io.rvvState)
    (probe.fire && cls.isMem, probe.cmd.store, probe.owner, cls)
  })

  // ---------------------------------------------------------------------------
  // Settlement: per-entry free decisions from the real completion facts.
  // ---------------------------------------------------------------------------
  private def entryFreed(ctx: Int, dir: Int, e: Entry): Bool = {
    val (rspTag, rspLegal) =
      NexusScalarOwner.toOwnerTag(p)(io.scalarRspBits(ctx).owner, ctx.U)
    val rsp = io.scalarRspFire(ctx) && rspLegal && OwnerTag.matchesExact(rspTag, e.owner)
    val st = io.storeComplete.valid && OwnerTag.matchesExact(io.storeComplete.bits, e.owner)
    val ret = e.vec && io.retire(ctx).map(r =>
      r.valid && OwnerTag.matchesExact(r.bits, e.owner)
    ).reduce(_ || _)
    // A scalar store's completion and the C048 storeComplete are both real settlements
    // of the same owner; freeing is idempotent (the second event finds no entry).
    if (dir == 1) rsp || st || ret else rsp || ret
  }

  // A live cancel alone cannot void a scalar store. CU_MULTI supplies a stronger
  // receipt: every accepted C031 transaction settled and no queued request can
  // issue. Only then may a never-issued store lose its early range as well.
  private def entryCleared(ctx: Int, dir: Int, e: Entry): Bool = {
    val lifecycle = io.trapRetired(ctx) || io.cancelled(ctx)
    val voidNow = if (dir == 0) lifecycle else lifecycle && e.vec
    val isolated = if (p.cuMulti.nonEmpty) io.cancelled(ctx) else false.B
    voidNow || isolated || io.safeAdvance(ctx)
  }

  // ---------------------------------------------------------------------------
  // Allocation: per group, lanes in order claim free entries with a combinational
  // priority chain. Never throttles dispatch; exhaustion is an asserted invariant.
  // ---------------------------------------------------------------------------
  private val allocOh =
    Seq.tabulate(nCtx, 2, nLanes)((_, _, _) => WireDefault(0.U(depth.W)))
  private val overflow = WireDefault(VecInit.fill(nCtx * 2)(false.B))
  for (ctx <- 0 until nCtx; dir <- 0 until 2) {
    var used = 0.U(depth.W)
    for (i <- 0 until nLanes) {
      val (fire, isStore, owner, _) = adds(i)
      val isAdd = fire && isStore === dir.U && owner.ctx_slot === ctx.U
      val freeOh = VecInit(table(ctx)(dir).map(!_.valid)).asUInt & (~used).asUInt
      val pick = Mux(isAdd && freeOh =/= 0.U, PriorityEncoderOH(freeOh), 0.U)
      allocOh(ctx)(dir)(i) := pick
      used = used | pick
      when(isAdd && freeOh === 0.U) {
        overflow(2 * ctx + dir) := true.B
      }
    }
  }

  for (ctx <- 0 until nCtx; dir <- 0 until 2; j <- 0 until depth) {
    val e = table(ctx)(dir)(j)
    val freed = entryFreed(ctx, dir, e)
    val cleared = entryCleared(ctx, dir, e)
    val claimLanes = VecInit(allocOh(ctx)(dir).map(_(j)))
    val claimed = claimLanes.asUInt.orR
    // A late response to the old contents of an empty row cannot erase a new claim.
    e.valid := (e.valid && !freed && !cleared) || claimed
    for (i <- 0 until nLanes) {
      when(allocOh(ctx)(dir)(i)(j)) {
        val a = adds(i)
        e.vec := a._4.isVector
        e.resolved := a._4.resolved
        e.start := a._4.start
        e.len := a._4.len
        e.owner := a._3
      }
    }
  }

  for (ctx <- 0 until nCtx; dir <- 0 until 2) {
    assert(!(overflow(2 * ctx + dir)),
      s"CU early obligation table overflow (ctx $ctx, dir $dir): in-flight exceeded the proven bound")
  }

  // ---------------------------------------------------------------------------
  // Group summaries: live from the table alone; known only when every live obligation
  // has a proven range; start/len the conservative bounding envelope of those ranges.
  // ---------------------------------------------------------------------------
  for (ctx <- 0 until nCtx; dir <- 0 until 2) {
    val g = io.groups(2 * ctx + dir)
    val es = table(ctx)(dir)
    g.live := VecInit(es.map(_.valid)).asUInt.orR
    val unknown = VecInit(es.map(e => e.valid && !e.resolved)).asUInt.orR
    g.known := !unknown
    val minStart = es.map(e => Mux(e.valid && e.resolved, e.start, "hFFFFFFFF".U))
      .reduce((a, b) => Mux(a < b, a, b))
    val maxEnd = es.map(e => Mux(e.valid && e.resolved, e.start + e.len, 0.U))
      .reduce((a, b) => Mux(a > b, a, b))
    g.start := minStart
    g.len := maxEnd - minStart
  }
}

object CuExecEarlyObligations {

  /** One dispatch-lane observation of the LSU acceptance. */
  class LaneProbe(p: Parameters) extends Bundle {
    val fire = Bool()
    val cmd = new LsuCmd(p)
    val owner = new OwnerTag(p)
    val addr = UInt(p.lsuAddrBits.W)
  }

  /** The classified acceptance of one lane: memory or not, vector or not, and the
    * contiguous byte range in CPU-flat coordinates when provable.
    */
  class LaneClass extends Bundle {
    val isMem = Bool()
    val isVector = Bool()
    val resolved = Bool()
    val start = UInt(32.W)
    val len = UInt(32.W)
  }

  private def elemShift(w: UInt): UInt = MuxLookup(w, 0.U(2.W))(
    Seq(
      "b000".U -> 0.U, "b001".U -> 1.U, "b010".U -> 2.U,
      "b101".U -> 1.U, "b110".U -> 2.U
    )
  )

  /** Mirror of the `LsuUOp` extent math for the contiguous classes only. The width
    * handling is deliberately NOT truncated to the RTL cell-counter width: the envelope
    * must be a superset of the bytes the beats touch, so full-width products are used.
    * Ranges that leave the representable 32-bit CPU window are reported unresolved
    * (never wrapped): the consumer cannot be handed a range that wrapped around.
    */
  def classify(p: Parameters, cmd: LsuCmd, addr: UInt, rvv: Valid[RvvConfigState]): LaneClass = {
    val c = Wire(new LaneClass)
    val scalar1B = cmd.op.isOneOf(LsuOp.LB, LsuOp.LBU, LsuOp.SB)
    val scalar2B = cmd.op.isOneOf(LsuOp.LH, LsuOp.LHU, LsuOp.SH, LsuOp.FLOAT_H)
    val scalar4B = cmd.op.isOneOf(LsuOp.LW, LsuOp.SW, LsuOp.FLOAT)
    val isScalar = scalar1B || scalar2B || scalar4B
    val scalarBytes = Mux(scalar1B, 1.U, Mux(scalar2B, 2.U, Mux(scalar4B, 4.U, 0.U)))

    if (!p.enableRvv) {
      c.isMem := isScalar
      c.isVector := false.B
      c.resolved := isScalar
      c.start := addr
      c.len := scalarBytes
    } else {
      val isTile = if (p.enableVme) LsuOp.isTile(cmd.op) else false.B
      val isVector = LsuOp.isVector(cmd.op) || isTile
      val isIndexed = LsuOp.isIndexedVector(cmd.op)
      val isStrided = cmd.op.isOneOf(LsuOp.VLOAD_STRIDED, LsuOp.VSTORE_STRIDED)
      val isMask = cmd.isMaskOperation()
      val isWholeReg = cmd.isWholeRegister()
      val vstart = Mux(cmd.vstartCleared.get, 0.U, rvv.bits.vstart)
      val vlRaw = rvv.bits.vl
      val rawSegMult = cmd.nfields.get +& 1.U

      val tileEew = MuxLookup(cmd.nfields.get, "b000".U)(
        Seq("b000".U -> "b000".U, "b001".U -> "b101".U, "b010".U -> "b110".U)
      )
      val shiftEew = elemShift(cmd.elemWidth.get)
      val shiftTile = elemShift(tileEew)
      val vlMask = (vlRaw >> 3) + vlRaw(2, 0).orR
      val wholeBytes = MuxLookup(cmd.nfields.get, p.rvvVlenb.U)(
        Seq(
          0.U -> p.rvvVlenb.U,
          1.U -> (p.rvvVlenb * 2).U,
          3.U -> (p.rvvVlenb * 4).U,
          7.U -> (p.rvvVlenb * 8).U
        )
      )
      val vlTile = Mux(vlRaw < p.vmeTe.U, vlRaw, p.vmeTe.U)
      val normalStart = (vstart * rawSegMult) << shiftEew
      val normalEnd = (vlRaw * rawSegMult) << shiftEew
      val maskStart = vstart << shiftEew
      val tileStart = vstart << shiftTile
      val tileEnd = vlTile << shiftTile

      val startOff = MuxCase(
        0.U,
        Seq(
          isMask -> maskStart,
          isWholeReg -> (vstart << shiftEew),
          isTile -> tileStart,
          LsuOp.isNonindexedVector(cmd.op) -> normalStart
        )
      )
      val endOff = MuxCase(
        0.U,
        Seq(
          isMask -> vlMask,
          isWholeReg -> wholeBytes,
          isTile -> tileEnd,
          LsuOp.isNonindexedVector(cmd.op) -> normalEnd
        )
      )

      val contiguous = !(isIndexed || isStrided)
      val start33 = Cat(0.U(1.W), addr) + Mux(isVector, startOff, 0.U).pad(32)
      val end33 = Cat(0.U(1.W), addr) + Mux(isVector, endOff, scalarBytes).pad(32)
      val inWindow = !start33(32) && !end33(32)
      c.isMem := isScalar || isVector
      c.isVector := isVector
      c.resolved := inWindow && (isScalar || (isVector && rvv.valid && contiguous && end33 >= start33))
      c.start := Mux(inWindow, start33(31, 0), 0.U)
      c.len := Mux(inWindow, end33(31, 0) - start33(31, 0), 0.U)
    }
    c
  }
}
