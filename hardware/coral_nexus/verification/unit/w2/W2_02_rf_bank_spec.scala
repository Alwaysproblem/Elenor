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
import chisel3.simulator.scalatest.ChiselSim
import org.scalatest.freespec.AnyFreeSpec

class W2_02_RfBankSpec extends AnyFreeSpec with ChiselSim {
  def makeParams(ctxCount: Int, enableFloat: Boolean = true): Parameters = {
    val p = new Parameters(
      m = Seq(
        new MemoryRegion(0x00000000, 0x2000, MemoryRegionType.IMEM),
        new MemoryRegion(0x00010000, 0x0010000, MemoryRegionType.DMEM)
      )
    )
    p.contextCount       = ctxCount
    p.enableVerification = true
    p.enableFloat        = enableFloat
    p.fetchDataBits      = 128
    p.lsuDataBits        = 128
    p
  }

  def idleContext(core: Core): Unit = {
    core.io.ctx.ctxSelect.poke(0.U) // DM/debug bank ownership default (C028)
    for (c <- 0 until core.io.ctx.advanceGen.length) {
      core.io.ctx.advanceGen(c).poke(false.B)
      core.io.ctx.perCtxPark(c).poke(false.B)
      core.io.ctx.parkGen(c).poke(0.U)
      core.io.ctx.cancelValid(c).poke(false.B)
      core.io.ctx.cancelGen(c).poke(0.U)
      core.io.ctx.pendingLaunch(c).poke(false.B)
      core.io.ctx.waitBusy(c).poke(false.B)
      core.io.ctx.regionBusy(c).poke(false.B)
      // C028 lifecycle: no slot is launchable until the coordinator accepts a Task
      // with an installed program; entry pulses stay deasserted while idle.
      core.io.ctx.ctxAccepted(c).poke(false.B)
      core.io.ctx.programReady(c).poke(false.B)
      core.io.ctx.entryStart(c).valid.poke(false.B)
      core.io.ctx.entryStart(c).bits.poke(0.U)
    }
    core.io.ctx.rfObserve.poke(false.B) // dm.scalar_rs.idx owns the debug read address
    core.io.ctx.rfDebugAddr.poke(0.U)
  }

  /** C028 launch: accept the Task, program READY, one entry-start pulse. The Core's
    * own scheduler then selects the Context automatically (ctxSelect is observed,
    * never steered). */
  def launch(core: Core, ctx: Int, entry: BigInt): Unit = {
    core.io.ctx.ctxAccepted(ctx).poke(true.B)
    core.io.ctx.programReady(ctx).poke(true.B)
    core.io.ctx.entryStart(ctx).valid.poke(true.B)
    core.io.ctx.entryStart(ctx).bits.poke(entry.U)
    core.clock.step()
    core.io.ctx.entryStart(ctx).valid.poke(false.B)
  }

  def idleRf(dut: BankedRf): Unit = {
    dut.io.activeCtx.poke(0.U)
    dut.io.dmCtx.poke(0.U) // C028 DM debug bank default
    for (c <- 0 until dut.io.perCtxGen.length) {
      dut.io.perCtxGen(c).poke(0.U)
      dut.io.perCtxReset(c).poke(false.B)
      dut.io.perCtxFlush(c).poke(false.B)
    }
    for (i <- 0 until dut.io.readAddr.length) {
      dut.io.readAddr(i).valid.poke(false.B)
      dut.io.readAddr(i).addr.poke(0.U)
      dut.io.readSet(i).valid.poke(false.B)
      dut.io.readSet(i).value.poke(0.U)
    }
    for (i <- 0 until dut.io.writeAddr.length) {
      dut.io.writeAddr(i).valid.poke(false.B)
      dut.io.writeAddr(i).addr.poke(0.U)
      dut.io.busAddr(i).valid.poke(false.B)
      dut.io.busAddr(i).immen.poke(false.B)
      dut.io.busAddr(i).immed.poke(0.U)
    }
    dut.io.debugBusPort.idx.poke(0.U)
    dut.io.debugWriteValid.poke(false.B)
    for (j <- 0 until dut.io.writeData.length) {
      dut.io.writeData(j).valid.poke(false.B)
      dut.io.writeData(j).bits.addr.poke(0.U)
      dut.io.writeData(j).bits.data.poke(0.U)
      dut.io.writeData(j).bits.owner.ctx_slot.poke(0.U)
      dut.io.writeData(j).bits.owner.ctx_generation.poke(0.U)
      dut.io.writeData(j).bits.owner.owner_op_seq.poke(0.U)
      dut.io.writeData(j).bits.owner.subop_id.poke(0.U)
      dut.io.writeMask(j).valid.poke(false.B)
    }
  }

  // C041 banked_register owner unit (consumed by banked_owner_unit.py). The REAL production
  // Mlu accepts two tagged same-x5 MUL requests from different owners; at the writeback beat
  // (sampled before the advancing edge) rd.valid, rd index, data and the FULL returned
  // OwnerTag must equal the accepted request. Exactly one observation line is printed
  // before any assertion; the owner check is the only BANKED_WRITEBACK_OWNER_MISMATCH.
  private val OwnerObsPrefix  = "BANKED_OWNER_UNIT_OBS"
  private val OwnerObsSchema  = "banked_owner_unit_obs/v1"
  private val OwnerMismatchId = "BANKED_WRITEBACK_OWNER_MISMATCH"
  private val OwnerObserveId  = "BANKED_WRITEBACK_OBSERVATION"
  private val OwnerDataId     = "BANKED_WRITEBACK_DATA_MISMATCH"

  case class OwnerVal(slot: BigInt, gen: BigInt, seq: BigInt, sub: BigInt) {
    def json: String =
      s"""{"ctx_slot":$slot,"ctx_generation":$gen,"owner_op_seq":$seq,"subop_id":$sub}"""
    def text: String = s"slot$slot/gen$gen/seq$seq/sub$sub"
  }
  case class MluOwnerCase(label: String, lane: Int, rd: Int, rs1: BigInt, rs2: BigInt, owner: OwnerVal) {
    def expectedData: BigInt = (rs1 * rs2) & BigInt(0xffffffffL)
  }
  case class MluOwnerObs(
    c: MluOwnerCase,
    accepted: Option[(Int, OwnerVal)],
    writeback: Option[(Int, BigInt, BigInt, OwnerVal)],
    extraWritebacks: Int
  ) {
    def json: String = {
      val acc = accepted.map(a => s""""accepted_beat":${a._1},"accepted_owner":${a._2.json}""")
        .getOrElse(""""accepted_beat":null,"accepted_owner":null""")
      val wb = writeback.map(w =>
        s""""wb_beat":${w._1},"wb_rd":${w._2},"wb_data":${w._3},"wb_owner":${w._4.json}"""
      ).getOrElse(""""wb_beat":null,"wb_rd":null,"wb_data":null,"wb_owner":null""")
      s"""{"label":"${c.label}","lane":${c.lane},"op":"MUL","rd":${c.rd},"rs1":${c.rs1},""" +
        s""""rs2":${c.rs2},"expected_data":${c.expectedData},"request_owner":${c.owner.json},""" +
        s"""$acc,$wb,"extra_writebacks":$extraWritebacks}"""
    }
  }

  "Real Mlu returns each accepted same-x5 MUL request OwnerTag at writeback (banked_register owner unit)" in {
    simulate(new Mlu(makeParams(2))) { dut =>
      def pokeOwner(o: OwnerTag, v: OwnerVal): Unit = {
        o.ctx_slot.poke(v.slot.U)
        o.ctx_generation.poke(v.gen.U)
        o.owner_op_seq.poke(v.seq.U)
        o.subop_id.poke(v.sub.U)
      }
      def peekOwner(o: OwnerTag): OwnerVal = OwnerVal(
        o.ctx_slot.peek().litValue,
        o.ctx_generation.peek().litValue,
        o.owner_op_seq.peek().litValue,
        o.subop_id.peek().litValue
      )
      def idle(): Unit = {
        for (i <- 0 until dut.io.req.length) {
          dut.io.req(i).valid.poke(false.B)
          dut.io.req(i).bits.addr.poke(0.U)
          dut.io.req(i).bits.op.poke(MluOp.MUL)
          pokeOwner(dut.io.reqOwner(i), OwnerVal(0, 0, 0, 0))
          dut.io.rs1(i).valid.poke(false.B)
          dut.io.rs1(i).data.poke(0.U)
          dut.io.rs2(i).valid.poke(false.B)
          dut.io.rs2(i).data.poke(0.U)
        }
        dut.io.rd.ready.poke(true.B)
      }
      dut.reset.poke(true.B)
      idle()
      dut.clock.step()
      dut.reset.poke(false.B)
      dut.clock.step()

      // Matched ctx0 control (zero tag) first, then the Context 1 owner with a nonzero tag;
      // both write x5 with the same MUL opcode and distinguishable operands/results.
      val cases = Seq(
        MluOwnerCase("ctx0_control", 0, 5, BigInt(6), BigInt(7), OwnerVal(0, 0, 0, 0)),
        MluOwnerCase("ctx1_owner", 1, 5, BigInt(0x1234), BigInt(0x5678), OwnerVal(1, 0x2a5, 0x1f3, 2))
      )
      var beat = 0
      val observed = cases.map { c =>
        idle()
        dut.io.req(c.lane).valid.poke(true.B)
        dut.io.req(c.lane).bits.addr.poke(c.rd.U)
        dut.io.req(c.lane).bits.op.poke(MluOp.MUL)
        pokeOwner(dut.io.reqOwner(c.lane), c.owner)
        dut.io.rs1(c.lane).valid.poke(true.B)
        dut.io.rs1(c.lane).data.poke(c.rs1.U)
        dut.io.rs2(c.lane).valid.poke(true.B)
        dut.io.rs2(c.lane).data.poke(c.rs2.U)
        var accepted: Option[(Int, OwnerVal)] = None
        var writeback: Option[(Int, BigInt, BigInt, OwnerVal)] = None
        var extra = 0
        var guard = 0
        while (writeback.isEmpty && guard < 12) {
          // Pre-edge samples: the request handshake and the writeback port.
          if (dut.io.rd.valid.peek().litToBoolean) {
            if (accepted.isEmpty) extra += 1 // a writeback before this request was accepted
            else
              writeback = Some(
                (beat, dut.io.rd.bits.addr.peek().litValue, dut.io.rd.bits.data.peek().litValue,
                  peekOwner(dut.io.rdOwner))
              )
          }
          val fire = accepted.isEmpty && dut.io.req(c.lane).ready.peek().litToBoolean
          if (fire) accepted = Some((beat, peekOwner(dut.io.reqOwner(c.lane))))
          dut.clock.step()
          beat += 1
          guard += 1
          if (fire) dut.io.req(c.lane).valid.poke(false.B)
        }
        idle()
        for (_ <- 0 until 3) {
          if (dut.io.rd.valid.peek().litToBoolean) extra += 1
          dut.clock.step()
          beat += 1
        }
        MluOwnerObs(c, accepted, writeback, extra)
      }
      println(
        s"""$OwnerObsPrefix {"schema":"$OwnerObsSchema","spec":"W2_02_RfBankSpec",""" +
          s""""ops":[${observed.map(_.json).mkString(",")}]}"""
      )
      for (o <- observed) {
        assert(o.accepted.nonEmpty, s"$OwnerObserveId: ${o.c.label} request was never accepted")
        assert(
          o.accepted.get._2 == o.c.owner,
          s"$OwnerObserveId: ${o.c.label} accepted owner ${o.accepted.get._2.text} != driven ${o.c.owner.text}"
        )
        assert(o.writeback.nonEmpty, s"$OwnerObserveId: ${o.c.label} produced no rd.valid writeback")
        assert(o.extraWritebacks == 0, s"$OwnerObserveId: ${o.c.label} extra writebacks ${o.extraWritebacks}")
        val (_, rd, data, _) = o.writeback.get
        assert(
          rd == o.c.rd && data == o.c.expectedData,
          s"$OwnerDataId: ${o.c.label} rd=$rd data=$data expected rd=${o.c.rd} data=${o.c.expectedData}"
        )
      }
      for (o <- observed) {
        val expected = o.accepted.get._2
        val (_, rd, data, owner) = o.writeback.get
        if (owner != expected) {
          fail(
            s"$OwnerMismatchId: op=${o.c.label} lane=${o.c.lane} opcode=MUL rd=$rd data=$data " +
              s"expected_owner=${expected.text} observed_owner=${owner.text}; " +
              "Mlu writeback owner differs from the accepted request owner"
          )
        }
      }
    }
  }

  "BankedRf isolates same-register GPR and scoreboard across Contexts and accepts background writebacks by OwnerTag (STA-02 STA-03 STA-06)" in {
    simulate(new BankedRf(makeParams(2))) { dut =>
      dut.reset.poke(true.B)
      idleRf(dut)
      dut.clock.step()
      dut.reset.poke(false.B)
      dut.clock.step()

      // Context 0 marks x5 pending (e.g. long-latency MLU/LSU).
      dut.io.activeCtx.poke(0.U)
      dut.io.writeAddr(0).valid.poke(true.B)
      dut.io.writeAddr(0).addr.poke(5.U)
      dut.clock.step()
      idleRf(dut)

      // Switch to Context 1: Context 1's scoreboard MUST NOT show x5 busy!
      dut.io.activeCtx.poke(1.U)
      dut.io.scoreboard.regd.expect(0.U)
      dut.io.perCtxScoreboardRegd(0).expect((BigInt(1) << 5).U)
      dut.io.perCtxScoreboardRegd(1).expect(0.U)

      // Context 1 marks and writes its own x5 = 0x22222222 while Context 0's x5 is still pending.
      dut.io.writeAddr(0).valid.poke(true.B)
      dut.io.writeAddr(0).addr.poke(5.U)
      dut.clock.step()
      idleRf(dut)
      dut.io.activeCtx.poke(1.U)
      dut.io.writeData(0).valid.poke(true.B)
      dut.io.writeData(0).bits.addr.poke(5.U)
      dut.io.writeData(0).bits.data.poke("h22222222".U)
      dut.io.writeData(0).bits.owner.ctx_slot.poke(1.U)
      dut.io.writeData(0).bits.owner.ctx_generation.poke(0.U)
      dut.io.writeData(0).bits.owner.owner_op_seq.poke(1.U)
      dut.clock.step()
      idleRf(dut)

      // While Context 1 remains selected, Context 0's long-latency writeback arrives on port 4 (MLU/DVU) with x5 = 0x11111111!
      dut.io.activeCtx.poke(1.U)
      dut.io.writeData(4).valid.poke(true.B)
      dut.io.writeData(4).bits.addr.poke(5.U)
      dut.io.writeData(4).bits.data.poke("h11111111".U)
      dut.io.writeData(4).bits.owner.ctx_slot.poke(0.U)
      dut.io.writeData(4).bits.owner.ctx_generation.poke(0.U)
      dut.io.writeData(4).bits.owner.owner_op_seq.poke(0.U)
      dut.clock.step()
      idleRf(dut)

      // Both scoreboards must now be clear, and each Context holds its distinct x5 value!
      dut.io.perCtxScoreboardRegd(0).expect(0.U)
      dut.io.perCtxScoreboardRegd(1).expect(0.U)

      dut.io.activeCtx.poke(0.U)
      dut.io.debugBusPort.idx.poke(5.U)
      dut.io.debugBusPort.data.expect("h11111111".U)

      dut.io.activeCtx.poke(1.U)
      dut.io.debugBusPort.idx.poke(5.U)
      dut.io.debugBusPort.data.expect("h22222222".U)

      // Advance Context 0 generation to 1 and inject stale gen=0 writeback -> rejected & counted!
      dut.io.perCtxGen(0).poke(1.U)
      dut.io.writeData(5).valid.poke(true.B)
      dut.io.writeData(5).bits.addr.poke(5.U)
      dut.io.writeData(5).bits.data.poke("hdeadbeef".U)
      dut.io.writeData(5).bits.owner.ctx_slot.poke(0.U)
      dut.io.writeData(5).bits.owner.ctx_generation.poke(0.U)
      dut.clock.step()
      idleRf(dut)
      dut.io.perCtxGen(0).poke(1.U)
      dut.io.staleWriteRejected.expect(1.U)
      dut.io.activeCtx.poke(0.U)
      dut.io.debugBusPort.idx.poke(5.U)
      dut.io.debugBusPort.data.expect("h11111111".U)
    }
  }

  "BankedFRegfile isolates FPR banks and rejects stale-generation float writebacks" in {
    simulate(new BankedFRegfile(makeParams(2), 3, 2)) { dut =>
      dut.reset.poke(true.B)
      dut.io.activeCtx.poke(0.U)
      dut.io.floatReadCtx.poke(0.U)
      dut.io.dmCtx.poke(0.U) // C028 DM debug bank default
      for (c <- 0 until 2) {
        dut.io.perCtxGen(c).poke(0.U)
        dut.io.perCtxReset(c).poke(false.B)
        dut.io.perCtxFlush(c).poke(false.B)
      }
      for (r <- 0 until 3) {
        dut.io.read_ports(r).valid.poke(false.B)
        dut.io.read_ports(r).addr.poke(0.U)
      }
      for (w <- 0 until 2) {
        dut.io.write_ports(w).valid.poke(false.B)
        dut.io.write_ports(w).addr.poke(0.U)
        dut.io.write_ports(w).data.sign.poke(false.B)
        dut.io.write_ports(w).data.exponent.poke(0.U)
        dut.io.write_ports(w).data.mantissa.poke(0.U)
        dut.io.write_ports(w).owner.ctx_slot.poke(0.U)
        dut.io.write_ports(w).owner.ctx_generation.poke(0.U)
        dut.io.write_ports(w).owner.owner_op_seq.poke(0.U)
        dut.io.write_ports(w).owner.subop_id.poke(0.U)
      }
      dut.io.dm_write_valid.poke(false.B)
      dut.io.scoreboard_set.poke(0.U)
      dut.io.busPortAddr.poke(0.U)
      dut.clock.step()
      dut.reset.poke(false.B)
      dut.clock.step()

      // Mark f3 in Context 0 and Context 1, then write distinct FP32 bit patterns.
      dut.io.activeCtx.poke(0.U)
      dut.io.scoreboard_set.poke((BigInt(1) << 3).U)
      dut.clock.step()
      dut.io.activeCtx.poke(1.U)
      dut.io.scoreboard_set.poke((BigInt(1) << 3).U)
      dut.clock.step()
      dut.io.scoreboard_set.poke(0.U)

      dut.io.write_ports(0).valid.poke(true.B)
      dut.io.write_ports(0).addr.poke(3.U)
      dut.io.write_ports(0).data.sign.poke(false.B)
      dut.io.write_ports(0).data.exponent.poke(127.U) // 1.0f = 0x3f800000
      dut.io.write_ports(0).data.mantissa.poke(0.U)
      dut.io.write_ports(0).owner.ctx_slot.poke(0.U)
      dut.io.write_ports(0).owner.ctx_generation.poke(0.U)

      dut.io.write_ports(1).valid.poke(true.B)
      dut.io.write_ports(1).addr.poke(3.U)
      dut.io.write_ports(1).data.sign.poke(false.B)
      dut.io.write_ports(1).data.exponent.poke(128.U) // 2.0f = 0x40000000
      dut.io.write_ports(1).data.mantissa.poke(0.U)
      dut.io.write_ports(1).owner.ctx_slot.poke(1.U)
      dut.io.write_ports(1).owner.ctx_generation.poke(0.U)
      dut.clock.step()
      dut.io.write_ports(0).valid.poke(false.B)
      dut.io.write_ports(1).valid.poke(false.B)

      dut.io.perCtxScoreboard(0).expect(0.U)
      dut.io.perCtxScoreboard(1).expect(0.U)

      dut.io.activeCtx.poke(0.U)
      dut.io.busPortAddr.poke(3.U)
      dut.io.busPort.data(0).expect("h3f800000".U)

      dut.io.activeCtx.poke(1.U)
      dut.io.busPortAddr.poke(3.U)
      dut.io.busPort.data(0).expect("h40000000".U)
    }
  }

  "Patched Core integration smoke: real Alu, Mlu, Lsu, and Csr propagate OwnerTag across Contexts (c2 and c1 specialization)" in {
    // 1. Degenerate c1 configuration (contextCount == 1 -> explicit 1-bit ctx_slot specialization)
    simulate(new Core(makeParams(1, enableFloat = false), "CoreC1Smoke")) { core1 =>
      core1.reset.poke(true.B)
      core1.io.irq.poke(false.B)
      core1.io.timer_irq.poke(false.B)
      core1.io.software_irq.poke(false.B)
      core1.io.debug_req.poke(false.B)
      idleContext(core1)
      for (i <- 0 until core1.io.csr.in.value.length) {
        core1.io.csr.in.value(i).poke(0.U)
      }
      core1.io.ibus.ready.poke(false.B)
      core1.io.ibus.rdata.poke(0.U)
      core1.io.ibus.fault.valid.poke(false.B)
      core1.io.ibus.fault.bits.write.poke(false.B)
      core1.io.ibus.fault.bits.addr.poke(0.U)
      core1.io.ibus.fault.bits.epc.poke(0.U)
      core1.io.dbus.ready.poke(true.B)
      core1.io.dbus.rdata.poke(0.U)
      core1.io.ebus.dbus.ready.poke(true.B)
      core1.io.ebus.dbus.rdata.poke(0.U)
      core1.io.ebus.fault.valid.poke(false.B)
      core1.io.ebus.fault.bits.write.poke(false.B)
      core1.io.ebus.fault.bits.addr.poke(0.U)
      core1.io.ebus.fault.bits.epc.poke(0.U)
      core1.io.dm.debug_req.poke(false.B)
      core1.io.dm.resume_req.poke(false.B)
      core1.io.dm.csr.valid.poke(false.B)
      core1.io.dm.csr.bits.addr.poke(0.U)
      core1.io.dm.csr.bits.index.poke(0.U)
      core1.io.dm.csr.bits.rs1.poke(0.U)
      core1.io.dm.csr.bits.op.poke(CsrOp.CSRRW)
      core1.io.dm.csr_rs1.poke(0.U)
      core1.io.dm.scalar_rd.valid.poke(false.B)
      core1.io.dm.scalar_rd.bits.addr.poke(0.U)
      core1.io.dm.scalar_rd.bits.data.poke(0.U)
      core1.io.dm.scalar_rs.idx.poke(0.U)
      core1.clock.step()
      core1.reset.poke(false.B)
      core1.clock.step()
      core1.io.ctx.perCtxRobEmpty(0).expect(true.B)
    }

    // 2. Full c2 Core end-to-end execution of real ALU + MLU + LSU store across Context 0 and Context 1
    simulate(new Core(makeParams(2, enableFloat = false), "CoreC2Smoke")) { core =>
      core.reset.poke(true.B)
      core.io.irq.poke(false.B)
      core.io.timer_irq.poke(false.B)
      core.io.software_irq.poke(false.B)
      core.io.debug_req.poke(false.B)
      idleContext(core)
      for (i <- 0 until core.io.csr.in.value.length) {
        core.io.csr.in.value(i).poke(0.U)
      }
      core.io.ibus.ready.poke(false.B)
      core.io.ibus.rdata.poke(0.U)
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
      core.io.dm.debug_req.poke(false.B)
      core.io.dm.resume_req.poke(false.B)
      core.io.dm.csr.valid.poke(false.B)
      core.io.dm.csr.bits.addr.poke(0.U)
      core.io.dm.csr.bits.index.poke(0.U)
      core.io.dm.csr.bits.rs1.poke(0.U)
      core.io.dm.csr.bits.op.poke(CsrOp.CSRRW)
      core.io.dm.csr_rs1.poke(0.U)
      core.io.dm.scalar_rd.valid.poke(false.B)
      core.io.dm.scalar_rd.bits.addr.poke(0.U)
      core.io.dm.scalar_rd.bits.data.poke(0.U)
      core.io.dm.scalar_rs.idx.poke(5.U)
      core.clock.step()
      core.reset.poke(false.B)
      core.clock.step()

      // C028: launch both Tasks through the lifecycle boundary. Issue selection is
      // the Core's own RR (`issueCtx` observes it); instruction memory is keyed by
      // the LINE ADDRESS each context entered at — no manual context switching.
      //   Context 0 @0x000: lui x1,0x10; addi x5,x0,42; mul x6,x5,x5; sw x6,0(x1)
      //   Context 1 @0x040: lui x1,0x10; addi x5,x0,99; mul x6,x5,x5; sw x6,4(x1)
      val entry0     = BigInt(0x000)
      val entry1     = BigInt(0x040)
      launch(core, 0, entry0)
      launch(core, 1, entry1)

      val fetchLineCtx0 = BigInt("0060a0230252833302a00293000100b7", 16)
      val fetchLineCtx1 = BigInt("0060a2230252833306300293000100b7", 16)
      val nopLine       = BigInt("00000013000000130000001300000013", 16)
      // Terminate each program in its own region. NOP padding alone lets
      // Context 0 fall through to 0x040 and overwrite its own x5 with 99.
      val stopLine      = BigInt("00000013000000130000001310500073", 16) // wfi; nop; nop; nop
      def lineAt(addr: BigInt): BigInt = addr match {
        case a if a == entry0 => fetchLineCtx0
        case a if a == entry1 => fetchLineCtx1
        case a if a == entry0 + 16 || a == entry1 + 16 => stopLine
        case _                => nopLine
      }

      var prevLine  = nopLine
      val retired = Array(0L, 0L)
      val dbusStores = scala.collection.mutable.ArrayBuffer.empty[(BigInt, BigInt)]

      for (_ <- 0 until 120) {
        // 1-cycle delayed IMEM response for the previous beat's accepted request,
        // selected by the line ADDRESS (the fetch request itself carries no tag on
        // the legacy bus; each context entered at its own region).
        core.io.ibus.rdata.poke(prevLine.U(128.W))
        core.io.ibus.ready.poke(true.B)
        val reqValid = core.io.ibus.valid.peek().litToBoolean
        val reqAddr  = core.io.ibus.addr.peek().litValue

        if (core.io.dbus.valid.peek().litToBoolean && core.io.dbus.write.peek().litToBoolean) {
          // Reconstruct the stored 32-bit word from wmask/wdata byte lanes.
          val wmask = core.io.dbus.wmask.peek().litValue
          val wdata = core.io.dbus.wdata.peek().litValue
          val lane0 = wmask.lowestSetBit
          assert(lane0 >= 0 && wmask == (BigInt(15) << lane0), s"invalid SW mask $wmask")
          val word  = (0 until 4).foldLeft(BigInt(0)) { (acc, k) =>
            acc | (((wdata >> (8 * (lane0 + k))) & BigInt(0xff)) << (8 * k))
          }
          val rowBase = (core.io.dbus.addr.peek().litValue >> 4) << 4 // 16-byte DTCM bus
          dbusStores += ((rowBase + lane0, word))
        }
        for (ctx <- retired.indices) {
          retired(ctx) += core.io.ctx.perCtxNRetired(ctx).peek().litValue.toLong
        }

        core.clock.step()
        prevLine = if (reqValid) lineAt(reqAddr) else prevLine
      }

      core.io.ctx.perCtxParked.foreach(_.expect(true.B))
      core.io.ctx.tileQuiescent.expect(true.B)
      assert(retired.toSeq == Seq(5L, 5L), s"expected four instructions and WFI per Context: ${retired.toList}")
      val expectedStores = Seq(BigInt(0x10000) -> BigInt(1764), BigInt(0x10004) -> BigInt(9801))
      assert(dbusStores.toSeq.sortBy(_._1) == expectedStores, s"unexpected store addresses/data: $dbusStores")

      // Context 0 x5 == 42, x6 == 1764; Context 1 x5 == 99, x6 == 9801. The DM
      // debug reads select the bank through `ctxSelect` (debug ownership); issue
      // selection played no part.
      core.io.ctx.ctxSelect.poke(0.U)
      core.io.dm.scalar_rs.idx.poke(5.U)
      core.io.dm.scalar_rs.data.expect(42.U)
      core.io.dm.scalar_rs.idx.poke(6.U)
      core.io.dm.scalar_rs.data.expect(1764.U)

      core.io.ctx.ctxSelect.poke(1.U)
      core.io.dm.scalar_rs.idx.poke(5.U)
      core.io.dm.scalar_rs.data.expect(99.U)
      core.io.dm.scalar_rs.idx.poke(6.U)
      core.io.dm.scalar_rs.data.expect(9801.U)
    }
  }
}
