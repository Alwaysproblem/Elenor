// Copyright 2026 Google LLC
// SPDX-License-Identifier: Apache-2.0
package coralnpu

import chisel3._
import chisel3.util._
import chisel3.simulator.scalatest.ChiselSim
import org.scalatest.freespec.AnyFreeSpec

/** Test-only flattening of the actual C031 bank owner. All bytes, completions and credits
  * are RTL; only fetch data and trusted window configuration are fixture inputs. */
class C040cBankBridge(n: Int) extends BlackBox(Map("CONTEXT_COUNT" -> n)) with HasBlackBoxInline {
  val io = IO(new Bundle {
    val clock = Input(Clock())
    val reset = Input(Bool())
    val req_valid = Input(UInt(n.W))
    val rsp_ready = Input(UInt(n.W))
    val allow_request = Input(UInt(n.W))
    val allow_response = Input(UInt(n.W))
    val req_bits = Input(UInt((n * (new NexusScalarRequest).getWidth).W))
    val req_ready = Output(UInt(n.W))
    val rsp_valid = Output(UInt(n.W))
    val rsp_bits = Output(UInt((n * (new NexusScalarCompletion).getWidth).W))
    val configured = Output(Bool())
    val invariant_error = Output(Bool())
    val accepted = Output(UInt((n * 64).W))
    val terminal = Output(UInt((n * 64).W))
  })
  // ChiselSim does not preserve HasBlackBoxPath ordering. Keep the real package
  // declarations before their consumers in one source unit; never rewrite the RTL.
  private val sources = Seq("rtl/memory/c029_params_pkg.sv", "rtl/memory/c031_lsu_pkg.sv",
    "rtl/memory/l1_bank.sv", "rtl/memory/lsu_mslot.sv",
    "verification/unit/w2/c040c_bank_bridge.sv")
  setInline("C040cBankBridge.sv", sources.map(path =>
    scala.util.Using.resource(scala.io.Source.fromFile("/cn/" + path, "UTF-8"))(_.mkString)
  ).mkString("\n"))
}

class C040cCoreBank(p: Parameters) extends Module with RequireAsyncReset {
  val core = Module(new Core(p, "C040cNativeCore"))
  val bank = Module(new C040cBankBridge(p.contextCount))
  val io = IO(new Bundle {
    val native = chiselTypeOf(core.io)
    val allowRequest = Input(UInt(p.contextCount.W))
    val allowResponse = Input(UInt(p.contextCount.W))
    val configured = Output(Bool())
    val invariantError = Output(Bool())
    val accepted = Output(UInt((p.contextCount * 64).W))
    val terminal = Output(UInt((p.contextCount * 64).W))
  })
  io.native <> core.io
  bank.io.clock := clock
  bank.io.reset := reset.asBool
  bank.io.allow_request := io.allowRequest
  bank.io.allow_response := io.allowResponse
  val mem = core.io.scalarMemory.get
  bank.io.req_valid := VecInit(mem.req.map(_.valid)).asUInt
  bank.io.req_bits := VecInit(mem.req.map(_.bits.asUInt)).asUInt
  bank.io.rsp_ready := VecInit(mem.rsp.map(_.ready)).asUInt
  for (c <- 0 until p.contextCount) {
    mem.req(c).ready := bank.io.req_ready(c)
    mem.rsp(c).valid := bank.io.rsp_valid(c)
    val width = (new NexusScalarCompletion).getWidth
    mem.rsp(c).bits := bank.io.rsp_bits((c+1)*width-1, c*width).asTypeOf(new NexusScalarCompletion)
  }
  io.configured := bank.io.configured
  io.invariantError := bank.io.invariant_error
  io.accepted := bank.io.accepted
  io.terminal := bank.io.terminal
}

class W2_05_ScalarLsuSpec extends AnyFreeSpec with ChiselSim {
  // Handwritten bank RTL declares 1ns/1ps; give emitted modules the same default
  // rather than suppressing Verilator's mixed-timescale diagnostics.
  implicit override def commonSettingsModifications: svsim.CommonSettingsModifications =
    original => original.copy(
      defaultTimescale = Some(svsim.CommonCompilationSettings.Timescale.FromString("1ns/1ps"))
    )

  private def i(f3: Int, rd: Int, rs: Int, imm: Int, op: Int): BigInt =
    BigInt(((imm.toLong & 4095) << 20) | (rs << 15) | (f3 << 12) | (rd << 7) | op)
  private def addi(rd: Int, rs: Int, imm: Int): BigInt = i(0, rd, rs, imm, 0x13)
  private val stop = i(1, 0, 0, NexusHelperParams.csrAddresses(
    NexusHelperParams.csrNames.indexOf("nexus.task.ret")), 0x73)
  private val nop = addi(0, 0, 0)
  private val store = BigInt(0x0050a023) // sw x5,0(x1)
  private val load = BigInt(0x0000a303) // lw x6,0(x1)
  private def jal(offset: Int): BigInt = {
    val u = offset.toLong
    BigInt((((u >> 20) & 1) << 31) | (((u >> 1) & 1023) << 21) |
      (((u >> 11) & 1) << 20) | (((u >> 12) & 255) << 12) | 0x6f)
  }
  private def parameters(n: Int): Parameters = {
    val p = new Parameters(m = Seq(new MemoryRegion(0, 0x2000, MemoryRegionType.IMEM),
      new MemoryRegion(0x10000, 0x10000, MemoryRegionType.DMEM)))
    p.contextCount = n
    p.enableVerification = true
    p.enableRvv = false
    p.enableVme = false
    p.enableFloat = false
    p.externalScalarLsu = true
    p.fetchDataBits = 128
    p.lsuDataBits = 128
    p
  }

  for (n <- NexusScalarLsuParams.contextCounts) {
    s"C$n real Core same-PC same-rd ownership and credit reuse" in {
      simulate(new C040cCoreBank(parameters(n))) { dut =>
        val core = dut.io.native
        val all = (1 << n) - 1
        val words = scala.collection.mutable.Map.empty[Int, BigInt]
        def put(base: Int, program: Seq[BigInt]): Unit =
          program.zipWithIndex.foreach { case (w, k) => words(base + 4*k) = w }
        // Distinct real instruction prefixes converge onto identical store/load PCs.
        // 20 stores exceed the sealed record bound16 and prove credit reuse.
        for (c <- 0 until n) put(c*0x100, Seq(addi(5, 0, 11*(c+1)), BigInt(0x000100b7),
          jal(0x200 - (c*0x100+8))))
        val body = Seq.fill(20)(store) ++ Seq(load, addi(7, 6, 7), nop, stop)
        put(0x200, body)
        def fetch(addr: BigInt): BigInt = (0 until 4).map(k =>
          words.getOrElse(addr.toInt + 4*k, nop) << (32*k)).reduce(_ | _)
        var response = fetch(0)
        var cycle = 0
        var resetting = true
        val retired = Array.fill[Long](n)(0)
        var lastProgress = 0
        var lastAccepted = BigInt(-1)
        var lastTerminal = BigInt(-1)
        var lastRetired = -1L
        val sawSharedLoad = Array.fill(n)(false)
        var held: Option[Seq[BigInt]] = None
        core.irq.poke(false.B); core.timer_irq.poke(false.B); core.software_irq.poke(false.B)
        core.debug_req.poke(false.B)
        core.dm.debug_req.poke(false.B); core.dm.resume_req.poke(false.B)
        core.ctx.ctxSelect.poke(0.U); core.ctx.rfObserve.poke(false.B); core.ctx.rfDebugAddr.poke(0.U)
        core.csr.in.value.foreach(_.poke(0.U))
        core.dm.csr.valid.poke(false.B); core.dm.csr.bits.addr.poke(0.U)
        core.dm.csr.bits.index.poke(0.U); core.dm.csr.bits.rs1.poke(0.U)
        core.dm.csr.bits.op.poke(CsrOp.CSRRS); core.dm.csr_rs1.poke(0.U)
        core.dm.scalar_rd.valid.poke(false.B); core.dm.scalar_rd.bits.addr.poke(0.U)
        core.dm.scalar_rd.bits.data.poke(0.U); core.dm.scalar_rs.idx.poke(0.U)
        core.ibus.ready.poke(true.B); core.ibus.fault.valid.poke(false.B)
        core.ibus.fault.bits.write.poke(false.B); core.ibus.fault.bits.addr.poke(0.U)
        core.ibus.fault.bits.epc.poke(0.U)
        core.dbus.ready.poke(false.B); core.dbus.rdata.poke(0.U)
        core.ebus.dbus.ready.poke(false.B); core.ebus.dbus.rdata.poke(0.U)
        core.ebus.fault.valid.poke(false.B); core.ebus.fault.bits.write.poke(false.B)
        core.ebus.fault.bits.addr.poke(0.U); core.ebus.fault.bits.epc.poke(0.U)
        core.nexus.issue.ready.poke(true.B); core.nexus.rsp.poke(NexusHelperParams.RSP_RET.U)
        core.nexus.ownerReady.foreach(_.poke(true.B))
        for (c <- 0 until n) {
          core.ctx.advanceGen(c).poke(false.B); core.ctx.perCtxPark(c).poke(false.B)
          core.ctx.parkGen(c).poke(0.U); core.ctx.cancelValid(c).poke(false.B)
          core.ctx.cancelGen(c).poke(0.U); core.ctx.pendingLaunch(c).poke(false.B)
          core.ctx.waitBusy(c).poke(false.B); core.ctx.regionBusy(c).poke(false.B)
          core.ctx.ctxAccepted(c).poke(false.B); core.ctx.programReady(c).poke(false.B)
          core.ctx.entryStart(c).valid.poke(false.B); core.ctx.entryStart(c).bits.poke(0.U)
          core.scalarMemory.get.req(c).ready.poke(false.B)
          core.scalarMemory.get.rsp(c).valid.poke(false.B)
          val r = core.scalarMemory.get.rsp(c).bits
          r.owner.ctx_slot.poke(0.U); r.owner.ctx_generation.poke(0.U)
          r.owner.owner_op_seq.poke(0.U); r.owner.subop_id.poke(0.U)
          r.pc.poke(0.U); r.data.poke(0.U); r.rd.poke(0.U)
          r.write.poke(false.B); r.float_reg.poke(false.B)
          r.final_state.poke(0.U); r.error.poke(0.U)
        }
        dut.io.allowRequest.poke((all & ~1).U)
        dut.io.allowResponse.poke(all.U)
        def step(): Unit = {
          core.ibus.rdata.poke(response.U)
          val next = if (core.ibus.valid.peek().litToBoolean) fetch(core.ibus.addr.peek().litValue)
            else response
          if (!resetting) {
            dut.io.invariantError.expect(false.B)
            core.dbus.valid.expect(false.B); core.ebus.dbus.valid.expect(false.B)
            core.ctx.tileIssueFreeze.expect(false.B)
            core.ctx.staleRobRejected.expect(0.U); core.ctx.staleRfRejected.expect(0.U)
            for (c <- 0 until n) retired(c) += core.ctx.perCtxNRetired(c).peek().litValue.toLong
            // This fixture has only local bank accesses and an always-ready instruction
            // source. A dead adapter must fail promptly, not spend 2400 host/RTL round trips
            // after a native assertion has already stopped the model.
            val accepted = dut.io.accepted.peek().litValue
            val terminal = dut.io.terminal.peek().litValue
            val retiredCount = retired.sum
            if (accepted != lastAccepted || terminal != lastTerminal || retiredCount != lastRetired) {
              lastAccepted = accepted
              lastTerminal = terminal
              lastRetired = retiredCount
              lastProgress = cycle
            }
            assert(cycle - lastProgress < 64, "C040C_ASSERT local bank/native retirement stopped progressing")
            val req = core.scalarMemory.get.req(0)
            if (req.valid.peek().litToBoolean && (dut.io.allowRequest.peek().litValue & 1) == 0) {
              val r = req.bits
              val bits = Seq(r.owner.ctx_slot, r.owner.ctx_generation, r.owner.owner_op_seq,
                r.owner.subop_id, r.pc, r.address, r.data, r.rd, r.byte_count).map(_.peek().litValue) ++
                Seq(r.write, r.unsigned_load, r.float_reg, r.fence).map(_.peek().litValue)
              held.foreach(old => assert(old == bits, "C040C_ASSERT stalled request changed"))
              held = Some(bits)
            }
            for (c <- 0 until n) {
              val r = core.scalarMemory.get.req(c)
              // The public observer's ready input is deliberately disconnected; actual
              // acceptance and completion are checked with the bank counters below.
              if (r.valid.peek().litToBoolean) {
                r.bits.owner.ctx_slot.expect(c.U)
                r.bits.owner.ctx_generation.expect(0.U)
                if (r.bits.pc.peek().litValue == 0x250 && r.bits.rd.peek().litValue == 6)
                  sawSharedLoad(c) = true
              }
            }
          }
          dut.clock.step(); response = next; cycle += 1
        }
        dut.reset.poke(true.B); step(); dut.reset.poke(false.B); resetting = false
        while (!dut.io.configured.peek().litToBoolean && cycle < 20) step()
        dut.io.configured.expect(true.B)
        for (c <- 0 until n) {
          core.ctx.ctxAccepted(c).poke(true.B); core.ctx.programReady(c).poke(true.B)
          core.ctx.entryStart(c).valid.poke(true.B); core.ctx.entryStart(c).bits.poke((c*0x100).U)
          step(); core.ctx.entryStart(c).valid.poke(false.B)
        }
        // The peer must retire fully while Context0's first store has not even entered LSU.
        while ((if (n == 2) !core.nexus.execDrained(1).peek().litToBoolean else held.isEmpty) && cycle < 1200)
          step()
        assert(cycle < 1200 && held.nonEmpty, "C040C_ASSERT held Context blocked peer")
        assert((dut.io.accepted.peek().litValue & ((BigInt(1)<<64)-1)) == 0)
        assert(!core.nexus.execDrained(0).peek().litToBoolean)
        dut.io.allowRequest.poke(all.U)
        while (!(0 until n).forall(c => core.nexus.execDrained(c).peek().litToBoolean) && cycle < 2400)
          step()
        assert(cycle < 2400, "C040C_ASSERT owner completion / credit reuse never drained")
        for (_ <- 0 until 8) step()
        for (c <- 0 until n) {
          val mask = (BigInt(1)<<64)-1
          assert(((dut.io.accepted.peek().litValue >> (64*c)) & mask) == 21)
          assert(((dut.io.terminal.peek().litValue >> (64*c)) & mask) == 21)
          assert(retired(c) == 3 + body.length, s"C040C_ASSERT ctx$c native retired=${retired(c)}")
          core.ctx.ctxSelect.poke(c.U)
          core.dm.scalar_rs.idx.poke(6.U); core.dm.scalar_rs.data.expect((11*(c+1)).U)
          core.dm.scalar_rs.idx.poke(7.U); core.dm.scalar_rs.data.expect((11*(c+1)+7).U)
          assert(sawSharedLoad(c), s"Context $c did not issue the shared-PC load to rd6")
        }
        println(s"C040C_BANK_PASS contexts=$n requests=${21*n} retired=${retired.sum}")
      }
    }
  }
}
