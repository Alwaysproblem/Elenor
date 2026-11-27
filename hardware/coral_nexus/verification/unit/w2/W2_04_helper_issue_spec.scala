// Copyright 2026 Google LLC
// SPDX-License-Identifier: Apache-2.0
package coralnpu

import chisel3._
import chisel3.simulator.scalatest.ChiselSim
import org.scalatest.freespec.AnyFreeSpec

import scala.collection.mutable

/** C040b (W2-04 integration): the REAL `Core` issues the four Nexus scalar-helper carriers
  * through `io.nexus`, the native instruction-dispatch handshake of the C038
  * `scalar_helper_issue` adapter.
  *
  * Only the testbench side of the adapter is modelled here, and only its documented
  * instruction-side contract: `ready` is the adapter's accept condition for the presented
  * carrier's kind and `rsp` is its verdict, both scripted per kind. The adapter owns the
  * ABI decode, so the bench never decodes an operand domain: a carrier the adapter rejects
  * is a fire carrying RSP_FAULT. Everything else is the real Core — PerCtxFetchMux,
  * Scheduler, DispatchV2, BankedRf, CtxCsr, FaultManager and RetirementPartitionBank.
  * Nothing is injected: every accept is a lane pop on the handshake and every retirement is
  * the partition's own dequeue.
  *
  * The bench decodes each presented word independently against the GENERATED address table
  * and fails on any illegal carrier (rd != x0 or a non-write form), so the Core is held to
  * "present legal carriers only".
  */
class W2_04_HelperIssueSpec extends AnyFreeSpec with ChiselSim {
  private val csrOf: Map[String, Int] =
    NexusHelperParams.csrNames.zip(NexusHelperParams.csrAddresses).toMap
  private val kindOf: Map[String, Int] = NexusHelperParams.csrNames.zipWithIndex.toMap
  private val Mfe = csrOf("nexus.mfe.submit")
  private val WaitCsr = csrOf("nexus.event.wait")
  private val Phase = csrOf("nexus.phase.signal")
  private val RetCsr = csrOf("nexus.task.ret")
  private val RspPass = NexusHelperParams.RSP_PASS
  private val RspOk = NexusHelperParams.RSP_OK
  private val RspPark = NexusHelperParams.RSP_PARK
  private val RspRet = NexusHelperParams.RSP_RET
  private val RspFault = NexusHelperParams.RSP_FAULT

  private def iType(funct3: Int, rd: Int, rs1: Int, imm: Int, opcode: Int): BigInt =
    BigInt(((imm.toLong & 0xfffL) << 20) | (rs1.toLong << 15) | (funct3.toLong << 12) |
      (rd.toLong << 7) | opcode.toLong)
  private def addi(rd: Int, rs1: Int, imm: Int): BigInt = iType(0, rd, rs1, imm, 0x13)
  private def csrrw(rd: Int, csr: Int, rs1: Int): BigInt = iType(1, rd, rs1, csr, 0x73)
  private def csrrs(rd: Int, csr: Int, rs1: Int): BigInt = iType(2, rd, rs1, csr, 0x73)
  private def csrrwi(rd: Int, csr: Int, imm: Int): BigInt = iType(5, rd, imm, csr, 0x73)
  private def mul(rd: Int, rs1: Int, rs2: Int): BigInt =
    BigInt((1L << 25) | (rs2.toLong << 20) | (rs1.toLong << 15) | (rd.toLong << 7) | 0x33L)
  private def div(rd: Int, rs1: Int, rs2: Int): BigInt =
    BigInt((1L << 25) | (rs2.toLong << 20) | (rs1.toLong << 15) | (4L << 12) | (rd.toLong << 7) |
      0x33L)
  private val Nop = addi(0, 0, 0)
  private def line(w0: BigInt, w1: BigInt = Nop, w2: BigInt = Nop, w3: BigInt = Nop): BigInt =
    w0 | (w1 << 32) | (w2 << 64) | (w3 << 96)
  private def image(base: BigInt, words: Seq[BigInt]): Map[Int, BigInt] =
    words.grouped(4).zipWithIndex.map { case (ws, i) =>
      val padded = ws.padTo(4, Nop)
      ((base >> 4).toInt + i) -> line(padded(0), padded(1), padded(2), padded(3))
    }.toMap
  private def pcs(base: Int, words: Seq[BigInt]): Seq[BigInt] =
    words.indices.map(i => BigInt(base + 4 * i))

  // The carriers, encoded from the public RV32 fields and the generated names only.
  private val submit = csrrw(0, Mfe, 5) // CSRRW x0, nexus.mfe.submit, x5
  private val phase1 = csrrwi(0, Phase, 1) // CSRRWI x0, nexus.phase.signal, 1
  private val phase0 = csrrwi(0, Phase, 0) // CSRRWI x0, nexus.phase.signal, 0
  private val waitCarrier = csrrw(0, WaitCsr, 5) // CSRRW x0, nexus.event.wait, x5
  private val retCarrier = csrrw(0, RetCsr, 0) // CSRRW x0, nexus.task.ret, x0 (code 0)

  /** Independent decode of a presented word: its helper kind, or -1 when the word is not a
    * LEGAL carrier (Zicsr, CSRRW/CSRRWI, rd == x0, generated helper address).
    */
  private def peerKind(instr: BigInt): Int = {
    val opcode = (instr & 0x7f).toInt
    val funct3 = ((instr >> 12) & 0x7).toInt
    val rd = ((instr >> 7) & 0x1f).toInt
    val csr = ((instr >> 20) & 0xfff).toInt
    val kind = NexusHelperParams.csrAddresses.indexOf(csr)
    if (opcode == 0x73 && (funct3 == 1 || funct3 == 5) && rd == 0 && kind >= 0) kind else -1
  }

  private final case class Beat(cycle: Int, ctx: Int, gen: BigInt, seq: BigInt,
                                instr: BigInt, operand: BigInt, rsp: Int)
  private final case class Fire(cycle: Int, ctx: Int, pc: BigInt, instr: BigInt)
  private final case class Retire(cycle: Int, pc: BigInt, instr: BigInt, trap: Boolean)

  /** One simulation of a `Core`: the adapter peer, the W6 wait projection, the legacy
    * fixed-next-cycle instruction memory and the per-beat observation ledger.
    */
  private final class Run(val core: Core, val n: Int, lines: Map[Int, BigInt]) {
    val ownerReady = Array.fill(NexusHelperParams.count)(true)
    val verdict = Array.fill(NexusHelperParams.count)(RspOk)
    verdict(NexusHelperKind.TASK_RET.litValue.toInt) = RspRet
    var overrides: Map[BigInt, (Boolean, Int)] = Map.empty // instruction word -> (ready, rsp)
    val waitBusy = Array.fill(n)(false) // the W6 projection the Core wakes on
    var hook: Run => Unit = _ => () // runs after each beat's observation

    val presents = mutable.ArrayBuffer.empty[Beat] // every beat with issue.valid high
    val handshakes = mutable.ArrayBuffer.empty[Beat] // every valid && ready beat
    val fires = mutable.ArrayBuffer.empty[Fire] // every lane pop
    val retires = mutable.ArrayBuffer.empty[Retire] // the partition's real dequeues
    val trapRetired = Array.fill(n)(false)
    val stopSince = Array.fill(n)(-1) // first beat with taskRetStop(c) high
    val retiredSince = Array.fill(n)(-1) // first beat with taskRetRetired(c) high
    val drainedSince = Array.fill(n)(-1) // first beat with execDrained(c) high
    val retiredTotal = Array.fill(n)(0L)
    var firstStallCycle = -1 // first presented-and-not-accepted beat
    var firstStallCtx = -1
    var freezeCycle = -1
    var cycle = 0
    var illegalCarrier: Option[BigInt] = None
    var payloadUnstable: Option[String] = None
    var ownerSlotMismatch = false
    var drainedBeforeRetired = false
    private val pending = mutable.Map.empty[Int, (BigInt, BigInt, BigInt)]
    private val nops = line(Nop)
    private var response = nops

    def idle(): Unit = {
      core.io.irq.poke(false.B)
      core.io.timer_irq.poke(false.B)
      core.io.software_irq.poke(false.B)
      core.io.debug_req.poke(false.B)
      core.io.dm.debug_req.poke(false.B)
      core.io.dm.resume_req.poke(false.B)
      core.io.ctx.ctxSelect.poke(0.U)
      core.io.ctx.rfObserve.poke(false.B)
      core.io.ctx.rfDebugAddr.poke(0.U)
      core.io.csr.in.value.foreach(_.poke(0.U))
      for (c <- 0 until n) {
        core.io.ctx.advanceGen(c).poke(false.B)
        core.io.ctx.perCtxPark(c).poke(false.B)
        core.io.ctx.parkGen(c).poke(0.U)
        core.io.ctx.cancelValid(c).poke(false.B)
        core.io.ctx.cancelGen(c).poke(0.U)
        core.io.ctx.pendingLaunch(c).poke(false.B)
        core.io.ctx.regionBusy(c).poke(false.B)
        core.io.ctx.ctxAccepted(c).poke(false.B)
        core.io.ctx.programReady(c).poke(false.B)
        core.io.ctx.entryStart(c).valid.poke(false.B)
        core.io.ctx.entryStart(c).bits.poke(0.U)
      }
      core.io.ibus.ready.poke(true.B)
      core.io.ibus.fault.valid.poke(false.B)
      core.io.ibus.fault.bits.write.poke(false.B)
      core.io.ibus.fault.bits.addr.poke(0.U)
      core.io.ibus.fault.bits.epc.poke(0.U)
      core.io.dbus.ready.poke(true.B)
      core.io.dbus.rdata.poke(0.U)
      core.io.ebus.dbus.ready.poke(true.B)
      core.io.ebus.dbus.rdata.poke(0.U)
      core.io.ebus.fault.valid.poke(false.B)
      core.io.ebus.fault.bits.write.poke(false.B)
      core.io.ebus.fault.bits.addr.poke(0.U)
      core.io.ebus.fault.bits.epc.poke(0.U)
      core.io.dm.csr.valid.poke(false.B)
      core.io.dm.csr.bits.addr.poke(0.U)
      core.io.dm.csr.bits.index.poke(0.U)
      core.io.dm.csr.bits.rs1.poke(0.U)
      core.io.dm.csr.bits.op.poke(CsrOp.CSRRS)
      core.io.dm.csr_rs1.poke(0.U)
      core.io.dm.scalar_rd.valid.poke(false.B)
      core.io.dm.scalar_rd.bits.addr.poke(0.U)
      core.io.dm.scalar_rd.bits.data.poke(0.U)
      core.io.dm.scalar_rs.idx.poke(0.U)
    }

    /** One beat. The owner-ready probes and the W6 projection are poked FIRST: both gate
      * issue eligibility combinationally, so the carrier presented in this beat is only
      * known once they are in place.
      */
    def step(): Unit = {
      for (k <- ownerReady.indices) core.io.nexus.ownerReady(k).poke(ownerReady(k).B)
      for (c <- 0 until n) core.io.ctx.waitBusy(c).poke(waitBusy(c).B)

      val valid = core.io.nexus.issue.valid.peek().litToBoolean
      val issueCtx = core.io.ctx.issueCtx.peek().litValue.toInt
      var accept = false
      var rsp = RspFault
      var beat: Option[Beat] = None
      if (valid) {
        val instr = core.io.nexus.issue.bits.instr.peek().litValue
        val operand = core.io.nexus.issue.bits.rs1Operand.peek().litValue
        val slot = core.io.nexus.issue.bits.owner.ctx_slot.peek().litValue
        val gen = core.io.nexus.issue.bits.owner.ctx_generation.peek().litValue
        val seq = core.io.nexus.issue.bits.owner.owner_op_seq.peek().litValue
        val kind = peerKind(instr)
        if (kind < 0) illegalCarrier = Some(instr)
        if (slot != BigInt(issueCtx)) ownerSlotMismatch = true
        val scripted = overrides.get(instr)
          .orElse(if (kind >= 0) Some((ownerReady(kind), verdict(kind))) else None)
          .getOrElse((true, RspFault))
        accept = scripted._1
        rsp = scripted._2
        // A carrier that did not fire must come back bit-identical: never re-formed,
        // never dropped and replaced while the adapter stalls it.
        pending.get(issueCtx) match {
          case Some((pInstr, pOperand, pSeq)) =>
            if (pInstr != instr || pOperand != operand || pSeq != seq)
              payloadUnstable = Some(s"ctx $issueCtx re-formed its stalled carrier: " +
                s"($pInstr, $pOperand, $pSeq) -> ($instr, $operand, $seq)")
          case None => pending(issueCtx) = (instr, operand, seq)
        }
        val b = Beat(cycle, issueCtx, gen, seq, instr, operand, rsp)
        presents += b
        beat = Some(b)
        if (!accept && firstStallCycle < 0) {
          firstStallCycle = cycle
          firstStallCtx = issueCtx
        }
      }
      core.io.nexus.issue.ready.poke(accept.B)
      core.io.nexus.rsp.poke(rsp.U(3.W))

      // Legacy instruction memory: the data of the request accepted in the previous beat.
      core.io.ibus.rdata.poke(response.U(128.W))
      val iValid = core.io.ibus.valid.peek().litToBoolean
      val iAddr = core.io.ibus.addr.peek().litValue

      val dispatch = core.io.debug.get.dispatch
      for (i <- 0 until dispatch.length; d = dispatch(i); if d.instFire.peek().litToBoolean) {
        fires += Fire(cycle, issueCtx, d.instAddr.peek().litValue, d.instInst.peek().litValue)
      }
      if (valid && accept) {
        handshakes += beat.get
        pending.remove(issueCtx)
      }
      val rb = core.io.debug.get.rb
      for (k <- 0 until rb.inst.length; r = rb.inst(k); if r.valid.peek().litToBoolean) {
        retires += Retire(cycle, r.bits.pc.peek().litValue, r.bits.inst.peek().litValue,
          r.bits.trap.peek().litToBoolean)
      }
      for (c <- 0 until n) {
        if (core.io.ctx.perCtxTrapRetired(c).peek().litToBoolean) trapRetired(c) = true
        if (core.io.nexus.taskRetStop(c).valid.peek().litToBoolean && stopSince(c) < 0)
          stopSince(c) = cycle
        val retired = core.io.nexus.taskRetRetired(c).peek().litToBoolean
        if (retired && retiredSince(c) < 0) retiredSince(c) = cycle
        if (core.io.nexus.execDrained(c).peek().litToBoolean) {
          if (drainedSince(c) < 0) drainedSince(c) = cycle
          if (!retired) drainedBeforeRetired = true
        }
        retiredTotal(c) += core.io.ctx.perCtxNRetired(c).peek().litValue.toLong
      }
      if (freezeCycle < 0 && core.io.ctx.tileIssueFreeze.peek().litToBoolean) freezeCycle = cycle
      hook(this)

      response = if (iValid) lines.getOrElse((iAddr >> 4).toInt, nops) else response
      core.clock.step()
      cycle += 1
    }

    def reset(): Unit = {
      core.reset.poke(true.B)
      idle()
      step()
      core.reset.poke(false.B)
      step()
    }

    /** Accept the Task, program READY and one entry-start pulse. Issue selection stays the
      * Core's own round-robin.
      */
    def launch(ctx: Int, entry: BigInt): Unit = {
      core.io.ctx.ctxAccepted(ctx).poke(true.B)
      core.io.ctx.programReady(ctx).poke(true.B)
      core.io.ctx.entryStart(ctx).valid.poke(true.B)
      core.io.ctx.entryStart(ctx).bits.poke(entry.U)
      step()
      core.io.ctx.entryStart(ctx).valid.poke(false.B)
    }

    def firesOf(ctx: Int): Seq[Fire] = fires.filter(_.ctx == ctx).toSeq
    def handshakesOf(ctx: Int): Seq[Beat] = handshakes.filter(_.ctx == ctx).toSeq

    def firstStall: Beat = {
      require(firstStallCycle >= 0, "no helper carrier was ever stalled")
      presents.find(_.cycle == firstStallCycle).get
    }

    def drained(c: Int): Boolean = core.io.nexus.execDrained(c).peek().litToBoolean

    /** Architectural GPR of a Context bank through the debug-selected observation port. */
    def rf(ctx: Int, reg: Int): BigInt = {
      core.io.ctx.ctxSelect.poke(ctx.U)
      core.io.dm.scalar_rs.idx.poke(reg.U)
      val value = core.io.dm.scalar_rs.data.peek().litValue
      core.io.ctx.ctxSelect.poke(0.U)
      value
    }

    /** Machine CSR of a Context bank through the debug-module read path. */
    def csrRead(ctx: Int, index: Int): BigInt = {
      core.io.ctx.ctxSelect.poke(ctx.U)
      core.io.dm.csr.bits.addr.poke(0.U)
      core.io.dm.csr.bits.index.poke(index.U)
      core.io.dm.csr.bits.rs1.poke(0.U)
      core.io.dm.csr.bits.op.poke(CsrOp.CSRRS)
      core.io.dm.csr.valid.poke(true.B)
      step()
      core.io.dm.csr.valid.poke(false.B)
      core.io.ctx.ctxSelect.poke(0.U)
      require(core.io.dm.csr_rd.valid.peek().litToBoolean, s"CSR $index read returned no data")
      core.io.dm.csr_rd.bits.peek().litValue
    }

    def expectOwner(port: OwnerTag, ctx: Int, gen: Int, seq: Int): Unit = {
      port.ctx_slot.expect(ctx.U)
      port.ctx_generation.expect(gen.U)
      port.owner_op_seq.expect(seq.U)
      port.subop_id.expect(0.U)
    }

    def expectNoRejects(): Unit = {
      core.io.ctx.staleRfRejected.expect(0.U)
      core.io.ctx.staleRobRejected.expect(0.U)
      core.io.ctx.staleCsrRejected.expect(0.U)
      core.io.ctx.tileIssueFreeze.expect(false.B)
    }

    /** False when the Core presented an illegal carrier, re-formed a stalled one or
      * exported the owner of another Context; `problems` says which. */
    def clean: Boolean = illegalCarrier.isEmpty && payloadUnstable.isEmpty && !ownerSlotMismatch
    def problems: String =
      s"illegal=$illegalCarrier unstable=$payloadUnstable ownerSlotMismatch=$ownerSlotMismatch"

    def pass(tag: String): Unit =
      println(s"C040B_HELPER_PASS $tag contexts=$n handshakes=${handshakes.length} " +
        s"fires=${fires.length} retires=${retires.length}")
  }

  private def parameters(n: Int): Parameters = {
    val p = new Parameters(m = Seq(
      new MemoryRegion(0x00000000, 0x2000, MemoryRegionType.IMEM),
      new MemoryRegion(0x00010000, 0x10000, MemoryRegionType.DMEM)
    ))
    p.contextCount = n
    p.enableVerification = true
    p.enableFloat = false
    p.enableRvv = false
    p.fetchDataBits = 128
    p.lsuDataBits = 128
    p
  }

  private val submitIdx = kindOf("nexus.mfe.submit")
  private val waitIdx = kindOf("nexus.event.wait")
  private val retIdx = kindOf("nexus.task.ret")

  // Every program ends on nexus.task.ret in the last word of its line: a STOP holds its
  // Context from the next beat on, so nothing younger (not even a trailing nop line) can
  // issue and the ledgers below are exact.
  private val ctx0Issue = Seq(addi(5, 0, 1), submit, phase1, addi(6, 0, 7),
    addi(8, 0, 3), submit, addi(9, 0, 2), retCarrier)
  private val ctx1Issue = Seq(addi(5, 0, 2), mul(6, 5, 5), phase0, addi(7, 0, 9),
    addi(8, 0, 4), mul(9, 8, 8), addi(10, 0, 6), retCarrier)
  private val ctx0Park = Seq(addi(5, 0, 1), waitCarrier, addi(6, 0, 7), addi(7, 0, 9),
    div(9, 6, 7), retCarrier, addi(5, 0, 99), addi(6, 0, 88))
  private val ctx1Park = Seq(addi(5, 0, 11), mul(6, 5, 5), addi(7, 0, 13), retCarrier,
    addi(8, 0, 77))
  private val ctx0Again = Seq(addi(5, 0, 5), retCarrier, addi(6, 0, 66))

  "Legal helper carriers stall with a stable payload retire once per handshake and leave arithmetic and CSRs unchanged" in {
    val n = 2
    simulate(new Core(parameters(n), "C040bHelperIssue")) { core =>
      val run = new Run(core, n, image(0x000, ctx0Issue) ++ image(0x400, ctx1Issue))
      run.reset()
      // The MFE owner is busy for the first submit: the peer stays not ready until the
      // OTHER Context has issued a real instruction stream through the stall.
      run.ownerReady(submitIdx) = false
      var released = -1
      run.hook = { r =>
        if (released < 0 && r.firstStallCycle >= 0 && r.firesOf(1).length >= 4 &&
            r.cycle - r.firstStallCycle >= 8) {
          r.ownerReady(submitIdx) = true
          released = r.cycle + 1
        }
      }
      run.launch(0, BigInt(0x000))
      run.launch(1, BigInt(0x400))
      while (!(run.drained(0) && run.drained(1)) && run.cycle < 2000) run.step()
      for (_ <- 0 until 12) run.step()
      assert(run.cycle < 2000, s"streams never drained: stop=${run.stopSince.toList}, " +
        s"retired=${run.retiredSince.toList}, drained=${run.drainedSince.toList}")
      run.expectNoRejects()
      assert(run.clean, run.problems)

      // The handshake ledger: kind, owner (slot, generation, owner_op_seq) and the actual
      // operand (rs1 value for CSRRW, zero-extended uimm5 for CSRRWI), in program order.
      val stall = run.firstStall
      assert(run.firstStallCtx == 0 && stall.instr == submit && stall.rsp == RspOk,
        s"the stalled carrier: $stall")
      assert(released > run.firstStallCycle, "the MFE owner was never released")
      val hs0 = run.handshakesOf(0)
      val hs1 = run.handshakesOf(1)
      assert(hs0.map(h => (h.seq, h.instr, h.operand, h.rsp)) ==
        Seq((BigInt(1), submit, BigInt(1), RspOk), (BigInt(2), phase1, BigInt(1), RspOk),
          (BigInt(5), submit, BigInt(1), RspOk), (BigInt(7), retCarrier, BigInt(0), RspRet)),
        s"ctx0 handshakes: ${hs0.toList}")
      assert(hs1.map(h => (h.seq, h.instr, h.operand, h.rsp)) ==
        Seq((BigInt(2), phase0, BigInt(0), RspOk), (BigInt(7), retCarrier, BigInt(0), RspRet)),
        s"ctx1 handshakes: ${hs1.toList}")
      assert(hs0.forall(_.gen == BigInt(0)) && hs1.forall(_.gen == BigInt(0)))

      // Stall: the carrier was presented while the adapter was not ready, nothing of its
      // Context popped, the peer issued real work through the stall, and the SAME payload
      // came back exactly once more — in the beat the adapter accepted it.
      val accept = hs0.head
      assert(accept.cycle > run.firstStallCycle + 1, "stalled carrier re-presented on the next beat")
      assert(run.firesOf(0).forall(f => f.cycle <= run.firstStallCycle || f.cycle >= accept.cycle),
        "Context 0 issued while its helper carrier was stalled")
      assert(run.firesOf(1).exists(f => f.cycle > run.firstStallCycle && f.cycle < accept.cycle),
        "peer Context did not progress through the helper stall")
      val again = run.presents.filter(p => p.ctx == 0 && p.instr == submit && p.cycle <= accept.cycle)
      assert(again.map(_.cycle) == Seq(run.firstStallCycle, accept.cycle),
        s"a stalled carrier must be presented exactly twice: ${again.map(_.cycle).toList}")
      assert(again.head.instr == again(1).instr && again.head.operand == again(1).operand &&
        again.head.seq == again(1).seq && again.head.gen == again(1).gen,
        "payload changed across the stall")
      assert(run.firesOf(0).filter(_.pc == BigInt(0x004)).map(_.cycle) == Seq(accept.cycle),
        "the carrier lane did not pop in its handshake beat")

      // Exactly-once accounting through the native ROB, and nothing else changed.
      assert(run.firesOf(0).map(_.pc) == pcs(0x000, ctx0Issue), s"ctx0 fires: ${run.firesOf(0).toList}")
      assert(run.firesOf(1).map(_.pc) == pcs(0x400, ctx1Issue), s"ctx1 fires: ${run.firesOf(1).toList}")
      assert(run.retires.forall(!_.trap), s"unexpected trap: ${run.retires.filter(_.trap).toList}")
      core.io.ctx.perCtxNextOpSeq(0).expect(ctx0Issue.length.U)
      core.io.ctx.perCtxNextOpSeq(1).expect(ctx1Issue.length.U)
      assert(run.retiredTotal(0) == ctx0Issue.length && run.retiredTotal(1) == ctx1Issue.length,
        s"retired ${run.retiredTotal.toList}")
      assert(Seq(5 -> 1, 6 -> 7, 8 -> 3, 9 -> 2).forall { case (reg, v) => run.rf(0, reg) == BigInt(v) },
        "Context 0 arithmetic changed")
      assert(Seq(5 -> 2, 6 -> 4, 7 -> 9, 8 -> 4, 9 -> 16, 10 -> 6)
        .forall { case (reg, v) => run.rf(1, reg) == BigInt(v) }, "Context 1 arithmetic changed")
      core.io.nexus.taskRetStop.foreach(_.valid.expect(true.B))
      run.expectOwner(core.io.nexus.taskRetStop(0).bits, 0, 0, 7)
      run.expectOwner(core.io.nexus.taskRetStop(1).bits, 1, 0, 7)
      core.io.nexus.taskRetRetired.foreach(_.expect(true.B))
      core.io.nexus.execDrained.foreach(_.expect(true.B))
      assert(!run.drainedBeforeRetired)
      core.io.ctx.tileQuiescent.expect(true.B)
      run.pass("issue")
    }
  }

  private val faults: Seq[(String, BigInt, Option[Int], Int)] = Seq(
    ("wrong rd carrier", csrrw(6, Mfe, 5), None, 0),
    ("read modify write carrier", csrrs(0, Mfe, 5), None, 0),
    ("adapter fault verdict", csrrw(0, Mfe, 5), Some(RspFault), 1),
    ("adapter pass verdict", csrrw(0, Mfe, 5), Some(RspPass), 1)
  )

  for ((tag, carrier, scripted, presentations) <- faults) {
    s"An illegal helper access traps without a helper side effect $tag" in {
      val n = 2
      simulate(new Core(parameters(n), "C040bFault" + tag.filter(_.isLetter))) { core =>
        val program = Seq(addi(5, 0, 1), carrier, addi(7, 0, 3), retCarrier)
        val run = new Run(core, n, image(0x000, program))
        run.reset()
        scripted.foreach(v => run.overrides = run.overrides + (carrier -> ((true, v))))
        run.launch(0, BigInt(0x000))
        while (run.freezeCycle < 0 && run.cycle < 300) run.step()
        assert(run.freezeCycle >= 0, "an illegal helper access did not raise the fault path")
        while (!run.retires.exists(_.trap) && run.cycle < 400) run.step()
        for (_ <- 0 until 6) run.step()

        // The existing illegal-instruction path: the instruction before it retired, then
        // exactly one trap entry at the carrier, the architectural trap CSRs of ITS
        // Context, and the Tile frozen until Group reset.
        assert(run.retires.map(r => (r.pc, r.trap)) == Seq((BigInt(0x000), false), (BigInt(0x004), true)) &&
          run.retires(1).instr == carrier, s"retire records: ${run.retires.toList}")
        assert(run.trapRetired(0) && !run.trapRetired(1))
        assert(run.csrRead(0, 0x341) == BigInt(0x004), "mepc is not the carrier")
        assert(run.csrRead(0, 0x342) == BigInt(2), "mcause is not illegal instruction")
        assert(run.csrRead(0, 0x343) == carrier, "mtval is not the carrier encoding")
        assert(run.csrRead(1, 0x341) == BigInt(0) && run.csrRead(1, 0x342) == BigInt(0),
          "the peer's trap CSRs changed")

        // No helper side effect: an illegal carrier is never presented, a rejected one is
        // consumed exactly once, and neither pops a lane, retires or writes the RF.
        assert(run.presents.length == presentations && run.handshakes.length == presentations,
          s"presented ${run.presents.length}, handshakes ${run.handshakes.length}")
        scripted.foreach(v => assert(run.handshakes.forall(_.rsp == v), "verdict was not echoed"))
        assert(run.fires.map(_.pc) == Seq(BigInt(0x000)), s"fires: ${run.fires.toList}")
        core.io.ctx.perCtxNextOpSeq(0).expect(1.U)
        assert(run.rf(0, 5) == BigInt(1) && run.rf(0, 6) == BigInt(0) && run.rf(0, 7) == BigInt(0),
          "an illegal helper access wrote the register file")
        core.io.nexus.taskRetStop.foreach(_.valid.expect(false.B))
        core.io.nexus.taskRetRetired.foreach(_.expect(false.B))
        core.io.nexus.execDrained.foreach(_.expect(false.B))
        assert(!run.drainedBeforeRetired)
        core.io.ctx.staleRfRejected.expect(0.U)
        core.io.ctx.staleRobRejected.expect(0.U)
        core.io.ctx.staleCsrRejected.expect(0.U)
        assert(run.clean, run.problems)
        run.pass(tag.replaceAll(" ", "-"))
      }
    }
  }

  "An accepted WAIT parks younger issue until the matching W6 wake while the peer Context completes" in {
    val n = 2
    simulate(new Core(parameters(n), "C040bHelperPark")) { core =>
      val run = new Run(core, n, image(0x000, ctx0Park) ++ image(0x400, ctx1Park) ++
        image(0x800, ctx0Again))
      run.reset()
      run.verdict(waitIdx) = RspPark
      run.verdict(retIdx) = RspRet
      // W6 projection: absent for a gap after the park (the Core must hold on its own),
      // then armed, then released. The gap only ends once the OTHER Context finished.
      var w6 = 0
      var count = 0
      var parkCycle = -1
      var gapEnd = -1
      var wakeCycle = -1
      var peerDrainedCycle = -1
      run.hook = { r =>
        r.waitBusy(0) = w6 == 2
        if (w6 == 0 && r.handshakesOf(0).exists(_.instr == waitCarrier)) {
          w6 = 1
          parkCycle = r.cycle
        } else if (w6 == 1) {
          if (peerDrainedCycle < 0 && r.drainedSince(1) >= 0) peerDrainedCycle = r.cycle
          if (count >= 12 && r.drainedSince(1) >= 0) {
            w6 = 2
            gapEnd = r.cycle
            count = 0
          } else {
            assert(count < 1500, "the peer Context never drained through the park")
            count += 1
          }
        } else if (w6 == 2) {
          count += 1
          if (count >= 6) {
            w6 = 3
            wakeCycle = r.cycle + 1
          }
        }
      }
      run.launch(0, BigInt(0x000))
      run.launch(1, BigInt(0x400))
      while (!(run.drained(0) && run.drained(1)) && run.cycle < 2000) run.step()
      for (_ <- 0 until 20) run.step()
      assert(run.cycle < 2000, s"parked stream never drained: stop=${run.stopSince.toList}, " +
        s"retired=${run.retiredSince.toList}, drained=${run.drainedSince.toList}")
      run.expectNoRejects()
      assert(run.clean, run.problems)
      assert(parkCycle >= 0 && gapEnd > parkCycle && wakeCycle > gapEnd, "the WAIT never parked")

      // WAIT: one accepting RSP_PARK handshake; the instruction itself retired and nothing
      // younger of its Context issued up to and including the matching wake beat.
      val hs0 = run.handshakesOf(0)
      assert(hs0.map(h => (h.seq, h.instr, h.rsp)) ==
        Seq((BigInt(1), waitCarrier, RspPark), (BigInt(5), retCarrier, RspRet)),
        s"ctx0 handshakes: ${hs0.toList}")
      assert(run.retires.exists(r => !r.trap && r.instr == waitCarrier && r.pc == BigInt(0x004)),
        "the parked WAIT did not retire")
      assert(run.firesOf(0).filter(f => f.cycle > parkCycle && f.cycle <= wakeCycle).isEmpty,
        "a younger instruction issued through the WAIT park")
      assert(peerDrainedCycle > parkCycle && peerDrainedCycle <= gapEnd,
        "the peer Context did not complete while the WAIT was parked without a W6 projection")
      val resumed = run.firesOf(0).filter(_.cycle > parkCycle)
      assert(resumed.nonEmpty && resumed.head.pc == BigInt(0x008) &&
        resumed.head.cycle > wakeCycle && resumed.head.cycle <= wakeCycle + 40,
        s"issue did not resume after the matching wake: ${resumed.take(1).toList}")
      assert(run.firesOf(0).map(_.pc) == pcs(0x000, ctx0Park.take(6)),
        s"ctx0 fires: ${run.firesOf(0).toList}")

      // TASK_RET: a STOP intent. Its own entry retired natively only after the older DIV,
      // and the drain evidence followed that retirement — never the other way round.
      val stop = hs0(1).cycle
      assert(run.stopSince(0) == stop + 1, "the STOP was not visible the beat after RSP_RET")
      assert(run.retiredSince(0) > run.stopSince(0) + 2,
        s"the STOP's own entry did not wait behind older work: stop ${run.stopSince(0)}, " +
          s"retired ${run.retiredSince(0)}")
      assert(!run.drainedBeforeRetired && run.drainedSince(0) >= run.retiredSince(0))
      val own = run.retires.filter(r => !r.trap && r.instr == retCarrier)
      assert(own.map(_.pc) == Seq(BigInt(0x40c), BigInt(0x014)),
        s"task_ret retire records: ${own.toList}")
      assert(own(1).cycle < run.retiredSince(0), "retired was raised before the real dequeue beat")
      core.io.ctx.perCtxNextOpSeq(0).expect(6.U)
      core.io.ctx.perCtxNextOpSeq(1).expect(4.U)
      assert(run.retiredTotal(0) == 6L && run.retiredTotal(1) == 4L,
        s"retired ${run.retiredTotal.toList}")
      assert(run.firesOf(1).map(_.pc) == pcs(0x400, ctx1Park.take(4)),
        s"ctx1 fires: ${run.firesOf(1).toList}")
      assert(run.handshakesOf(1).map(h => (h.seq, h.instr, h.rsp)) ==
        Seq((BigInt(3), retCarrier, RspRet)), s"ctx1 handshakes: ${run.handshakesOf(1).toList}")
      assert(Seq(5 -> 1, 6 -> 7, 7 -> 9, 9 -> 0).forall { case (reg, v) => run.rf(0, reg) == BigInt(v) },
        "a younger instruction of the stopped Context executed")
      assert(Seq(5 -> 11, 6 -> 121, 7 -> 13, 8 -> 0).forall { case (reg, v) => run.rf(1, reg) == BigInt(v) },
        "a younger instruction of the peer's stopped Context executed")
      core.io.nexus.taskRetStop.foreach(_.valid.expect(true.B))
      run.expectOwner(core.io.nexus.taskRetStop(0).bits, 0, 0, 5)
      run.expectOwner(core.io.nexus.taskRetStop(1).bits, 1, 0, 3)
      core.io.nexus.taskRetRetired.foreach(_.expect(true.B))
      core.io.nexus.execDrained.foreach(_.expect(true.B))
      core.io.ctx.perCtxRobEmpty.foreach(_.expect(true.B))
      core.io.ctx.tileQuiescent.expect(true.B)

      // Safe slot reuse clears the STOP, and the next Task's STOP carries its generation.
      core.io.ctx.advanceGen(0).poke(true.B)
      run.step()
      core.io.ctx.advanceGen(0).poke(false.B)
      core.io.ctx.perCtxGeneration(0).expect(1.U)
      core.io.nexus.taskRetStop(0).valid.expect(false.B)
      core.io.nexus.taskRetRetired(0).expect(false.B)
      core.io.nexus.execDrained(0).expect(false.B)
      assert(run.rf(0, 5) == BigInt(0), "slot reuse did not clear the bank")
      val before = run.handshakes.length
      run.launch(0, BigInt(0x800))
      while (!run.drained(0) && run.cycle < 2600) run.step()
      for (_ <- 0 until 8) run.step()
      assert(run.drained(0), "the relaunched Task never drained")
      val again = run.handshakes.drop(before)
      assert(again.map(h => (h.ctx, h.gen, h.seq, h.instr, h.rsp)) ==
        Seq((0, BigInt(1), BigInt(1), retCarrier, RspRet)),
        s"relaunch handshakes: ${again.toList}")
      core.io.nexus.taskRetStop(0).valid.expect(true.B)
      run.expectOwner(core.io.nexus.taskRetStop(0).bits, 0, 1, 1)
      core.io.nexus.taskRetRetired(0).expect(true.B)
      core.io.nexus.execDrained(0).expect(true.B)
      core.io.ctx.perCtxNextOpSeq(0).expect(2.U)
      assert(run.rf(0, 5) == BigInt(5) && run.rf(0, 6) == BigInt(0))
      core.io.ctx.tileQuiescent.expect(true.B)
      run.pass("park")
    }
  }

  "A single Context Core issues and stops through the same helper handshake" in {
    val n = 1
    simulate(new Core(parameters(n), "C040bHelperC1")) { core =>
      val program = Seq(addi(5, 0, 4), submit, retCarrier, addi(6, 0, 9))
      val run = new Run(core, n, image(0x000, program))
      run.reset()
      run.ownerReady(submitIdx) = false
      var released = -1
      run.hook = { r =>
        if (released < 0 && r.firstStallCycle >= 0 && r.cycle - r.firstStallCycle >= 6) {
          r.ownerReady(submitIdx) = true
          released = r.cycle + 1
        }
      }
      run.launch(0, BigInt(0x000))
      while (!run.drained(0) && run.cycle < 800) run.step()
      for (_ <- 0 until 12) run.step()
      assert(run.drained(0), s"single Context never drained: stop=${run.stopSince.toList}, " +
        s"retired=${run.retiredSince.toList}")
      run.expectNoRejects()
      assert(run.clean, run.problems)
      assert(run.handshakes.map(h => (h.ctx, h.gen, h.seq, h.instr, h.operand, h.rsp)) ==
        Seq((0, BigInt(0), BigInt(1), submit, BigInt(4), RspOk),
          (0, BigInt(0), BigInt(2), retCarrier, BigInt(0), RspRet)),
        s"handshakes: ${run.handshakes.toList}")
      assert(run.firstStallCtx == 0 && released > run.firstStallCycle)
      assert(run.firesOf(0).map(_.pc) == pcs(0x000, program.take(3)),
        s"fires: ${run.firesOf(0).toList}")
      core.io.ctx.perCtxNextOpSeq(0).expect(3.U)
      assert(run.retiredTotal(0) == 3L && !run.drainedBeforeRetired)
      assert(run.rf(0, 5) == BigInt(4) && run.rf(0, 6) == BigInt(0))
      core.io.nexus.taskRetStop(0).valid.expect(true.B)
      run.expectOwner(core.io.nexus.taskRetStop(0).bits, 0, 0, 2)
      core.io.nexus.taskRetRetired(0).expect(true.B)
      core.io.nexus.execDrained(0).expect(true.B)
      core.io.ctx.tileQuiescent.expect(true.B)
      run.pass("c1")
    }
  }
}
