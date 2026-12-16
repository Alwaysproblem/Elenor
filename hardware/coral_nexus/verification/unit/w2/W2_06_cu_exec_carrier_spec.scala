// Copyright 2026 Google LLC
// SPDX-License-Identifier: Apache-2.0
package coralnpu

import chisel3._
import chisel3.util.Valid
import coralnpu.rvv.RvvConfigState
import chisel3.simulator.scalatest.ChiselSim
import org.scalatest.freespec.AnyFreeSpec

import scala.util.Random

/** T004 (W2, `cu_exec_n1` variant): the six nexus.cu.* carriers and the early in-flight
  * obligation observation.
  *
  * Three narrow properties, all against the REAL modules (no behavioural model):
  *
  *  1. Decode truth table — the only-form rule of `protocol/cu_carriers.yaml` over the
  *     GENERATED address table: CSRRWI rd=x0 is legal exactly for the two index carriers,
  *     CSRRW rd=x0 exactly for the four parameter carriers, and every other access to one
  *     of the six addresses is an illegal carrier. Legacy helper addresses and arbitrary
  *     other CSRs are not CU carriers.
  *  2. Extent equivalence — for every contiguous addressing class the tracker's byte
  *     envelope arithmetic is compared against the REAL `LsuUOp` reserve-station entry
  *     built from the same inputs; drift between the two derivations is a failure, not a
  *     guess. Strided/indexed addressing must report unresolved (conservative unknown).
  *  3. Tracker state machine — obligations appear at LSU dispatch acceptance, never
  *     disappear without a real settlement (completion, storeComplete, retirement) or a
  *     tracked lifecycle clear (trap/cancel for reads and vector ops, drain-proven
  *     advance for everything), and the group summary is exactly the live table.
  */
class W2_06_CuExecCarrierSpec extends AnyFreeSpec with ChiselSim {

  private def makeP(): Parameters = {
    val p = new Parameters(m = Seq(new MemoryRegion(0x0, 0x400000, MemoryRegionType.DMEM)))
    p.contextCount = 2
    p.externalScalarLsu = true
    p.enableVerification = true
    p.enableRvv = true
    p.enableVme = true
    p.enableFloat = true
    p.enableVectorBf16 = true
    p
  }

  private def iType(funct3: Int, rd: Int, rs1: Int, imm: Int, opcode: Int): BigInt =
    BigInt(((imm.toLong & 0xfffL) << 20) | (rs1.toLong << 15) | (funct3.toLong << 12) |
      (rd.toLong << 7) | opcode.toLong)
  private def csrrw(rd: Int, csr: Int, rs1: Int): BigInt = iType(1, rd, rs1, csr, 0x73)
  private def csrrs(rd: Int, csr: Int, rs1: Int): BigInt = iType(2, rd, rs1, csr, 0x73)
  private def csrrwi(rd: Int, csr: Int, imm: Int): BigInt = iType(5, rd, imm, csr, 0x73)
  private def csrrsi(rd: Int, csr: Int, imm: Int): BigInt = iType(6, rd, imm, csr, 0x73)
  private val addi0 = iType(0, 0, 0, 0, 0x13)

  private class CuDecodeBench extends Module {
    val io = IO(new Bundle {
      val inst = Input(UInt(32.W))
      val d = Output(new CuExecCarrierDecoded)
      val multi = Output(new CuExecCarrierDecoded(multi = true))
    })
    io.d := CuExecCarrierDecode(io.inst)
    io.multi := CuExecCarrierDecode(io.inst, multi = true)
  }

  "CuExecCarrierDecode holds the only-form rule of cu_carriers.yaml" in {
    simulate(new CuDecodeBench) { dut =>
      def check(inst: BigInt): (Boolean, Boolean, Int) = {
        dut.io.inst.poke(inst)
        (dut.io.d.legal.peek().litToBoolean, dut.io.d.isCu.peek().litToBoolean,
          dut.io.d.kind.peek().litValue.toInt)
      }
      for (k <- CuExecCarrierParams.csrNames.indices) {
        val csr = CuExecCarrierParams.csrAddresses(k)
        val immOnly = CuExecCarrierParams.csrrwiOnly(k)
        val (legalWi, isCu, kind) = check(csrrwi(0, csr, 3))
        assert(isCu, s"kind $k must decode as a CU carrier")
        assert(kind == k, s"decoded kind $kind != $k")
        assert(legalWi == immOnly, s"csrrwi x0 legality for kind $k")
        val (legalW, _, _) = check(csrrw(0, csr, 7))
        assert(legalW == !immOnly, s"csrrw x0 legality for kind $k")
        // rd != x0, read forms, set-immediate: all illegal carriers.
        assert(!check(csrrwi(1, csr, 3))._1, s"csrrwi x1 must be illegal for kind $k")
        assert(!check(csrrw(1, csr, 7))._1, s"csrrw x1 must be illegal for kind $k")
        assert(!check(csrrs(0, csr, 0))._1, s"csrrs must be illegal for kind $k")
        assert(!check(csrrsi(0, csr, 1))._1, s"csrrsi must be illegal for kind $k")
      }
      // The legacy helper window and arbitrary CSRs are not CU carriers.
      for (csr <- Seq(0x7d0, 0x7d1, 0x7d2, 0x7d3, 0x7c8, 0x7ff, 0x001)) {
        val (legal, isCu, _) = check(csrrw(0, csr, 1))
        assert(!isCu && !legal, s"csr ${csr.toHexString} must not be a CU carrier")
      }
      val (legalAlu, isCuAlu, _) = check(addi0)
      assert(!legalAlu && !isCuAlu)
    }
  }

  "T007 selector is a multi-only, write-immediate, rd=x0 carrier" in {
    simulate(new CuDecodeBench) { dut =>
      val address = CuExecSelectorParams.csrAddress
      for (f <- 0 until 8; rd <- Seq(0, 1, 31); row <- Seq(0, 1, 31)) {
        dut.io.inst.poke(iType(f, rd, row, address, 0x73))
        dut.io.d.isCu.expect(false.B)
        dut.io.multi.isCu.expect(true.B)
        dut.io.multi.kind.expect(CuExecCarrierParams.count.U)
        dut.io.multi.legal.expect((f == 5 && rd == 0).B)
      }
      dut.io.inst.poke(iType(5, 0, 1, address, 0x13))
      dut.io.multi.isCu.expect(false.B)
    }
  }

  private class CuDispatchBench(p: Parameters) extends Module {
    val io = IO(new Bundle {
      val words = Input(Vec(p.instructionLanes, UInt(32.W)))
      val pending = Input(Bool())
      val ready = Input(Bool())
      val ordered = Input(Bool())
      val release = Input(Bool())
      val configValid = Input(Bool())
      val rvvSpace = Input(UInt(4.W))
      val lsuTrial = Input(Bool())
      val lsuSpace = Input(UInt(3.W))
      val trap = Input(Bool())
      val vill = Input(Bool())
      val vstart = Input(Bool())
      val scoreboard = Input(UInt(p.scalarRegCount.W))
      val pop = Output(UInt(p.instructionLanes.W))
      val cu = Output(Bool())
      val helper = Output(Bool())
      val mem = Output(Bool())
      val lsuLanes = Output(UInt(p.instructionLanes.W))
      val rvv = Output(Bool())
      val rvvLanes = Output(UInt(p.instructionLanes.W))
      val rvvFault = Output(Bool())
      val csr = Output(Bool())
      val fault = Output(Bool())
      val intervene = Output(Bool())
    })
    val dispatch = Module(new DispatchV2(p, cuExecN1 = true))
    val d = dispatch.io
    d.cuPending.get := io.pending
    d.cuCarrier.get.ready := io.ready
    d.cuCarrier.get.rsp := NexusHelperRsp.OK.asUInt
    d.nexusHelper.ready := true.B
    d.nexusHelper.rsp := NexusHelperRsp.PARK.asUInt
    d.halted := false.B
    d.lsuActive := false.B
    d.lsuTrial.get := io.lsuTrial
    d.lsuQueueCapacity := io.lsuSpace
    d.scoreboard.regd := 0.U
    d.scoreboard.comb := io.scoreboard
    d.fscoreboard.get := 0.U
    d.branchTaken := false.B
    d.interlock := false.B
    d.single_step := false.B
    d.debug_mode := false.B
    d.float.get.ready := true.B
    d.csrFrm.get := 0.U
    d.rvvIdle.get := false.B
    d.rvvQueueCapacity.get := io.rvvSpace
    d.rvvState.get.valid := io.configValid
    d.rvvState.get.bits := 0.U.asTypeOf(new RvvConfigState(p))
    d.rvvState.get.bits.vl := 8.U
    d.rvvState.get.bits.vill := io.vill
    d.rvvState.get.bits.vstart := io.vstart.asUInt
    d.mstatusMs.get := 3.U
    d.retirement_buffer_nSpace := p.instructionLanes.U
    d.retirement_buffer_empty := false.B
    d.retirement_buffer_trap_pending := io.trap
    d.csrFlagsPending := io.ordered
    d.csrConfigPending := io.ordered
    d.csrFrmPending := false.B
    d.rvvOrderedPending := io.ordered
    d.cfgRelease.get := io.release
    for (i <- 0 until p.instructionLanes) {
      d.inst(i).valid := true.B
      d.inst(i).bits.inst := io.words(i)
      d.inst(i).bits.addr := (0x1000 + 4 * i).U
      d.inst(i).bits.brchFwd := false.B
      d.jalrTarget(i).data := 0.U
      d.lsu(i).ready := true.B
      d.mlu(i).ready := true.B
      d.dvu(i).ready := true.B
      d.rvv.get(i).ready := io.ready
    }
    io.pop := VecInit(d.inst.map(_.fire)).asUInt
    io.cu := d.cuCarrier.get.req.valid
    io.helper := d.nexusHelper.req.valid
    io.lsuLanes := VecInit(d.lsu.map(_.valid)).asUInt
    io.mem := io.lsuLanes.orR
    io.rvvLanes := VecInit(d.rvv.get.map(_.valid)).asUInt
    io.rvv := io.rvvLanes.orR
    io.rvvFault := d.rvvFault.get(0)
    io.csr := d.csr.valid
    io.intervene := d.cuIntervene.get
    io.fault := d.undefFault(0) || d.csrFault(0)
  }

  private def clearOrdering(dut: CuDispatchBench): Unit = {
    dut.io.ordered.poke(false.B)
    dut.io.release.poke(false.B)
    dut.io.configValid.poke(true.B)
    dut.io.rvvSpace.poke(8.U)
    dut.io.lsuTrial.poke(false.B)
    dut.io.lsuSpace.poke(dut.io.words.length.U)
    dut.io.trap.poke(false.B)
    dut.io.vill.poke(false.B)
    dut.io.vstart.poke(false.B)
    dut.io.scoreboard.poke(0.U)
  }

  "T007 Dispatch enforces one parent, rejects intervention before park or issue" in {
    val p = makeP()
    p.cuMulti = Some(new CuMultiLayout(p))
    simulate(new CuDispatchBench(p)) { dut =>
      clearOrdering(dut)
      val select = csrrwi(0, CuExecSelectorParams.csrAddress, 31)
      val end = csrrwi(0, CuExecCarrierParams.csrAddresses(CuExecCarrierParams.KIND_CHAIN_END), 0)
      val waitWord = csrrwi(0, NexusHelperParams.csrAddresses(NexusHelperKind.WAIT.litValue.toInt), 0)
      val seed = BigInt("43e06057", 16)
      val mac = BigInt("f20010f7", 16)
      val drain = BigInt("43f06057", 16)
      val mset = BigInt("84007057", 16)
      def head(inst: BigInt, pending: Boolean): Unit = {
        dut.io.pending.poke(pending.B)
        dut.io.ready.poke(true.B)
        dut.io.words.foreach(_.poke(addi0))
        dut.io.words(0).poke(inst)
      }
      head(select, false)
      dut.io.words(1).poke(seed)
      dut.io.cu.expect(true.B)
      dut.io.pop.expect(1.U)
      dut.io.rvv.expect(false.B)
      dut.io.ready.poke(false.B)
      dut.io.pop.expect(0.U)
      dut.io.fault.expect(false.B)
      for (word <- Seq(seed, mac, drain)) {
        head(word, true)
        dut.io.rvv.expect(true.B)
        dut.io.pop.expect(1.U)
        dut.io.fault.expect(false.B)
        dut.io.ready.poke(false.B)
        dut.io.pop.expect(0.U)
        dut.io.intervene.expect(false.B)
      }
      for (word <- Seq(waitWord, select, end, addi0, mset, BigInt("0020a023", 16),
                       mac ^ 0x20, mac ^ 0x80)) {
        head(word, true)
        dut.io.fault.expect(true.B)
        dut.io.intervene.expect(true.B)
        dut.io.pop.expect(0.U)
        dut.io.cu.expect(false.B)
        dut.io.helper.expect(false.B)
        dut.io.mem.expect(false.B)
        dut.io.rvv.expect(false.B)
      }
      head(mset, false)
      dut.io.intervene.expect(false.B)
      dut.io.rvv.expect(true.B)
      head(seed, false)
      dut.io.intervene.expect(true.B)
      dut.io.pop.expect(0.U)
      for (word <- Seq(seed, select)) {
        head(addi0, false)
        dut.io.words(1).poke(word)
        dut.io.pop.expect(1.U)
        dut.io.intervene.expect(false.B)
        dut.io.rvv.expect(false.B)
        dut.io.cu.expect(false.B)
      }
    }
  }

  "T043-H Dispatch releases only arithmetic lanes of an otherwise ready prefix" in {
    val p = makeP()
    p.cuMulti = Some(new CuMultiLayout(p))
    simulate(new CuDispatchBench(p)) { dut =>
      def opV(f6: Int, f3: Int, vd: Int, vs1: Int = 3): BigInt =
        iType(f3, vd, vs1, (f6 << 6) | (1 << 5) | 2, 0x57)
      val arithmetic = Seq(
        opV(0x06, 1, 8),     // vfmax.vv
        opV(0x25, 3, 9, 16), // vsll.vi
        opV(0x00, 0, 10),    // vadd.vv
        opV(0x21, 0, 11)     // vsadd.vv
      )
      def packet(): Unit = {
        clearOrdering(dut)
        dut.io.pending.poke(false.B)
        dut.io.ready.poke(true.B)
        dut.io.ordered.poke(true.B)
        dut.io.release.poke(true.B)
        arithmetic.zipWithIndex.foreach { case (word, lane) => dut.io.words(lane).poke(word) }
      }
      def expectPrefix(count: Int): Unit = {
        val mask = (1 << count) - 1
        dut.io.pop.expect(mask.U)
        dut.io.rvvLanes.expect(mask.U)
        dut.io.mem.expect(false.B)
      }
      packet()
      dut.io.release.poke(false.B)
      expectPrefix(0)
      dut.io.ordered.poke(false.B)
      expectPrefix(p.instructionLanes)
      packet()
      dut.io.configValid.poke(false.B)
      expectPrefix(0)
      dut.io.ordered.poke(false.B)
      expectPrefix(p.instructionLanes) // working-state validity gates only the exception
      dut.io.ordered.poke(true.B)
      dut.io.configValid.poke(true.B)
      expectPrefix(p.instructionLanes)
      dut.io.words(0).poke(addi0)
      dut.io.configValid.poke(false.B)
      dut.io.pop.expect(1.U) // scalar head stays open; arithmetic suffix must wait
      dut.io.rvvLanes.expect(0.U)
      packet()
      expectPrefix(p.instructionLanes)
      dut.io.ready.poke(false.B)
      dut.io.rvvLanes.expect(1.U)
      dut.io.pop.expect(0.U)
      dut.io.ready.poke(true.B)
      for (space <- 0 to p.instructionLanes) {
        dut.io.rvvSpace.poke(space.U)
        expectPrefix(space)
      }

      // Even when an earlier lane consumed the exception, neither the RVV
      // nor the scalar LSU side of a younger memory request may be offered.
      val load = iType(6, 4, 1, 1 << 5, 0x07)
      val store = iType(6, 4, 1, 1 << 5, 0x27)
      val vset = iType(7, 0, 1, 0, 0x57)
      val mset = BigInt("84007057", 16)
      val toX = opV(0x10, 2, 4, 0)
      for (word <- Seq(load, store, vset, mset, toX); lane <- arithmetic.indices) {
        packet()
        dut.io.words(lane).poke(word)
        expectPrefix(lane)
        dut.io.ordered.poke(false.B)
        dut.io.release.poke(false.B)
        dut.io.pop.expect(((1 << p.instructionLanes) - 1).U)
        dut.io.mem.expect((word == load || word == store).B)
      }
      packet()
      dut.io.words(0).poke(opV(0x10, 1, 4, 0)) // vfmv.f.s
      expectPrefix(0)
      dut.io.ordered.poke(false.B)
      expectPrefix(1)
      for (word <- Seq("43e06057", "f20010f7", "43f06057")) {
        packet()
        dut.io.pending.poke(true.B) // a legal, armed tile parent
        dut.io.words(0).poke(BigInt(word, 16))
        dut.io.intervene.expect(false.B)
        expectPrefix(0)
        dut.io.ordered.poke(false.B)
        expectPrefix(1)
      }
      for (csr <- Seq(0xc20, 0x001)) {
        packet()
        dut.io.words(0).poke(csrrs(4, csr, 0))
        expectPrefix(0)
        dut.io.csr.expect(false.B)
        dut.io.ordered.poke(false.B)
        dut.io.csr.expect(true.B)
        dut.io.pop.expect(1.U)
      }
      packet()
      dut.io.trap.poke(true.B)
      expectPrefix(0)
      packet()
      dut.io.vill.poke(true.B)
      expectPrefix(0)
      packet()
      dut.io.words(0).poke(opV(0, 2, 8)) // vredsum.vs requires vstart=0
      expectPrefix(p.instructionLanes)
      dut.io.vstart.poke(true.B)
      expectPrefix(0)
      dut.io.rvvFault.expect(true.B)
      packet()
      dut.io.words(0).poke(opV(0, 4, 8)) // vadd.vx reads x3
      expectPrefix(p.instructionLanes)
      dut.io.scoreboard.poke((1 << 3).U)
      expectPrefix(0)
      // The compressor accepts these encodings, but only the backend's
      // recognized arithmetic forms may take the retiring-vset exception.
      for (word <- Seq(
        opV(0x10, 0, 8),               // vadc with vm=1
        opV(0x10, 0, 0).clearBit(25),  // vadc with vd=v0
        opV(0x01, 0, 8),               // reserved OPIVV
        opV(0x12, 2, 8, 0),            // reserved VXUNARY0 selector
        opV(0x12, 1, 8, 31)            // reserved VFUNARY0 selector
      )) {
        packet()
        dut.io.words(0).poke(word)
        expectPrefix(0)
        dut.io.ordered.poke(false.B)
        dut.io.release.poke(false.B)
        expectPrefix(p.instructionLanes) // unchanged coarse baseline decode
      }
      packet()
      dut.io.words(2).poke(opV(0x10, 0, 10))
      expectPrefix(2)
      for (word <- Seq(
        opV(0x10, 0, 8).clearBit(25), // vadc.vvm
        opV(0x12, 2, 8, 6),           // vzext.vf2
        opV(0x12, 1, 8, 29),          // vfncvtbf16.f.f.w
        opV(0x12, 1, 8, 29).clearBit(25)
      )) {
        packet()
        dut.io.words(0).poke(word)
        expectPrefix(p.instructionLanes)
      }
      packet()
      dut.io.pending.poke(true.B)
      dut.io.intervene.expect(true.B)
      expectPrefix(0)
    }
  }

  "T043-J Dispatch consumes LSU credit only for memory commands and never skips a blocked lane" in {
    val p = makeP()
    p.cuMulti = Some(new CuMultiLayout(p))
    simulate(new CuDispatchBench(p)) { dut =>
      clearOrdering(dut)
      dut.io.pending.poke(false.B)
      dut.io.ready.poke(true.B)
      val width = p.instructionLanes
      // Both sides of each vector load must stop at the first unfunded
      // request, even with downstream ready held high.
      for (loads <- 0 until (1 << width)) {
        for (i <- 0 until width) {
          val word = if ((loads & (1 << i)) != 0) iType(6, 8 + i, 1, 1 << 5, 0x07)
                     else iType(0, 8 + i, 1, 1, 0x13)
          dut.io.words(i).poke(word)
        }
        for (enabled <- Seq(false, true); slots <- 0 to width) {
          dut.io.lsuTrial.poke(enabled.B)
          dut.io.lsuSpace.poke(slots.U)
          var remaining = slots
          val count = (0 until width).takeWhile { i =>
            val load = (loads & (1 << i)) != 0
            val issue = remaining > 0 || (enabled && !load)
            if (issue && load) remaining -= 1
            issue
          }.size
          val mask = (1 << count) - 1
          dut.io.pop.expect(mask.U)
          dut.io.lsuLanes.expect((mask & loads).U)
          dut.io.rvvLanes.expect((mask & loads).U)
        }
      }

      // Unlike ordinary fences, fence.i also sends an LSU command.
      dut.io.lsuTrial.poke(true.B)
      for (cmd <- Seq(iType(1, 0, 0, 0, 0x0f), iType(2, 8, 1, 0, 0x03),
                       iType(2, 0, 1, 2, 0x23), iType(6, 4, 1, 1 << 5, 0x27))) {
        dut.io.words.foreach(_.poke(addi0))
        dut.io.words(0).poke(cmd)
        dut.io.lsuSpace.poke(0.U)
        dut.io.pop.expect(0.U)
        dut.io.mem.expect(false.B)
        dut.io.rvv.expect(false.B)
        dut.io.lsuSpace.poke(1.U)
        dut.io.lsuLanes.expect(1.U)
      }
      dut.io.lsuSpace.poke(0.U)
      dut.io.words(0).poke(csrrwi(0, CuExecSelectorParams.csrAddress, 0))
      dut.io.ready.poke(false.B)
      dut.io.cu.expect(true.B)
      dut.io.pop.expect(0.U)
      dut.io.ready.poke(true.B)
      dut.io.pop.expect(1.U)
      dut.io.pending.poke(true.B)
      dut.io.words(0).poke(BigInt("f20010f7", 16))
      dut.io.pop.expect(1.U)
      dut.io.ordered.poke(true.B)
      dut.io.pop.expect(0.U)
      dut.io.ordered.poke(false.B)
      dut.io.trap.poke(true.B)
      dut.io.pop.expect(0.U)
      dut.io.trap.poke(false.B)
      dut.io.rvvSpace.poke(0.U)
      dut.io.pop.expect(0.U)
      dut.io.pending.poke(false.B)
      dut.io.rvvSpace.poke(8.U)
      dut.io.words(0).poke(iType(0, 8, 1, 1, 0x13))
      dut.io.scoreboard.poke((1 << 1).U)
      dut.io.pop.expect(0.U)
    }
  }

  "T007 exact E2 release and per-Context redirect" in {
    val p = makeP()
    simulate(new CuParentFlight(p)) { dut =>
      val a = BigInt("1060a0005841240", 16)
      val b = a | 1
      dut.io.clear.foreach(_.poke(false.B))
      dut.io.e2.foreach { e => e.valid.poke(false.B); e.bits.poke(0.U) }
      dut.io.dispatch.valid.poke(true.B)
      dut.io.dispatch.bits.poke(a)
      dut.clock.step()
      dut.io.hold(0).expect(true.B)
      dut.io.hold(1).expect(false.B)
      dut.io.dispatch.bits.poke(b)
      dut.io.e2(3).valid.poke(true.B)
      dut.io.e2(3).bits.poke(b)
      dut.clock.step()
      dut.io.hold(0).expect(true.B)
      dut.io.hold(1).expect(false.B)
      dut.io.dispatch.valid.poke(false.B)
      for (bit <- Seq(1, 6, 14, 48)) {
        dut.io.e2(3).bits.poke(a ^ (BigInt(1) << bit))
        dut.clock.step()
        dut.io.hold(0).expect(true.B)
      }
      dut.io.dispatch.valid.poke(true.B)
      dut.io.e2(3).bits.poke(a)
      dut.clock.step()
      dut.io.hold(0).expect(false.B)
      dut.io.hold(1).expect(true.B)
      dut.io.e2(3).valid.poke(false.B)
      dut.io.dispatch.bits.poke(a)
      dut.io.clear(1).poke(true.B)
      dut.clock.step()
      dut.io.hold(0).expect(true.B)
      dut.io.hold(1).expect(false.B)
    }
  }

  // ---------------------------------------------------------------------------
  // Extent equivalence against the real reserve-station entry.
  // ---------------------------------------------------------------------------
  private class CuClassifyBench(p: Parameters) extends Module {
    val io = IO(new Bundle {
      val cmdIn = Input(new LsuCmd(p))
      val addr = Input(UInt(p.lsuAddrBits.W))
      val cfg = Input(new RvvConfigState(p))
      val mine = Output(new CuExecEarlyObligations.LaneClass)
      val refStart = Output(UInt(16.W))
      val refEnd = Output(UInt(16.W))
      val refIsVec = Output(Bool())
    })
    val rvvValid = Wire(Valid(new RvvConfigState(p)))
    rvvValid.valid := true.B
    rvvValid.bits := io.cfg
    io.mine := CuExecEarlyObligations.classify(p, io.cmdIn, io.addr, rvvValid)
    val sbus = Wire(new RegfileBusPortIO(p))
    for (i <- 0 until p.instructionLanes) {
      sbus.addr(i) := io.addr
      sbus.data(i) := 0.U
    }
    val uop = LsuUOp(p, 0, io.cmdIn, OwnerTag.zero(p), sbus, None, Some(rvvValid))
    io.refStart := uop.startCell.get.pad(16)
    io.refEnd := uop.endCell.get.pad(16)
    io.refIsVec := LsuOp.isVector(io.cmdIn.op) || LsuOp.isTile(io.cmdIn.op)
  }

  "classify mirrors the LsuUOp extent for every contiguous class" in {
    val p = makeP()
    simulate(new CuClassifyBench(p)) { dut =>
      val rnd = new Random(20261211)
      val sews = Seq(0, 1, 2, 5, 6)
      val ops = Seq(
        LsuOp.VLOAD_UNIT, LsuOp.VSTORE_UNIT, LsuOp.VLOAD_STRIDED, LsuOp.VSTORE_STRIDED,
        LsuOp.VLOAD_UINDEXED, LsuOp.VSTORE_UINDEXED, LsuOp.VTLOAD, LsuOp.VTSTORE,
        LsuOp.LW, LsuOp.SW, LsuOp.LH, LsuOp.LHU, LsuOp.SB, LsuOp.FLOAT)
      val nCells = 8 * p.rvvVlenb
      for (_ <- 0 until 400) {
        val op = ops(rnd.nextInt(ops.length))
        val elemWidth = sews(rnd.nextInt(sews.length))
        val nfields = rnd.nextInt(8)
        val umop = rnd.nextInt(32)
        val vl = rnd.nextInt(p.rvvVlen + 1)
        val vstart = rnd.nextInt(math.max(1, math.min(vl, p.rvvVlen)))
        val sew = sews(rnd.nextInt(sews.length))
        val shift = sews.indexOf(elemWidth) match {
          case 0 => 0; case 1 | 4 => 1; case _ => 2
        }
        // Keep the normal-class extent inside the cell counter so the reference entry is
        // not width-truncated (illegal configs are the frontend's job, not this spec).
        val segBytes = (vl * (nfields + 1)) << shift
        if (segBytes > nCells) { /* skip: outside the legal envelope */ }
        else {
          dut.io.cmdIn.op.poke(op)
          dut.io.cmdIn.store.poke(op.litValue % 2 == 1)
          dut.io.cmdIn.addr.poke(0.U)
          dut.io.cmdIn.pc.poke(0.U)
          dut.io.cmdIn.elemWidth.get.poke(elemWidth)
          dut.io.cmdIn.nfields.get.poke(nfields)
          dut.io.cmdIn.bit24To20.get.poke(umop)
          dut.io.cmdIn.vm.get.poke(rnd.nextBoolean())
          dut.io.cmdIn.vstartCleared.get.poke(rnd.nextBoolean())
          dut.io.addr.poke(0x400)
          dut.io.cfg.vl.poke(vl)
          dut.io.cfg.vstart.poke(vstart)
          dut.io.cfg.sew.poke(sew)
          dut.io.cfg.lmul.poke(rnd.nextInt(4) - 1 & 0x7)
          dut.io.cfg.lmul_orig.poke(0)
          dut.io.cfg.vill.poke(false.B)
          if (p.enableVme) {
            dut.io.cfg.altfmt.get.poke(false.B)
            dut.io.cfg.mtype.get.poke(0.U)
            dut.io.cfg.mtwiden.get.poke(0.U)
            dut.io.cfg.tm.get.poke(0.U)
            dut.io.cfg.tk.get.poke(0.U)
          }
          val mine = dut.io.mine
          val isVec = dut.io.refIsVec.peek().litToBoolean
          val strided = op == LsuOp.VLOAD_STRIDED || op == LsuOp.VSTORE_STRIDED
          val indexed = op == LsuOp.VLOAD_UINDEXED || op == LsuOp.VSTORE_UINDEXED
          val isMem = mine.isMem.peek().litToBoolean
          assert(isMem, s"$op must be a memory class")
          val resolved = mine.resolved.peek().litToBoolean
          val refStart = dut.io.refStart.peek().litValue.toInt
          val refEnd = dut.io.refEnd.peek().litValue.toInt
          if (isVec && (strided || indexed || refEnd < refStart)) {
            assert(!resolved, s"$op cannot provide a non-wrapping contiguous extent [$refStart,$refEnd)")
          } else {
            assert(resolved, s"$op must resolve a contiguous envelope")
            if (isVec) {
              val mineStartOff = mine.start.peek().litValue.toInt - 0x400
              val mineLen = mine.len.peek().litValue.toInt
              assert(mineStartOff == refStart,
                s"$op start $mineStartOff != LsuUOp $refStart (vl=$vl nf=$nfields ew=$elemWidth)")
              assert(mineStartOff + mineLen == refEnd,
                s"$op end ${mineStartOff + mineLen} != LsuUOp $refEnd")
            } else {
              val len = mine.len.peek().litValue.toInt
              val expected = if (op == LsuOp.SB) 1 else if (op == LsuOp.LH || op == LsuOp.LHU) 2 else 4
              assert(len == expected, s"$op scalar width $len != $expected")
              assert(mine.start.peek().litValue.toInt == 0x400)
            }
          }
        }
      }
    }
  }

  // ---------------------------------------------------------------------------
  // Tracker state machine against the real module.
  // ---------------------------------------------------------------------------
  private def pokeOwner(tag: OwnerTag, ctx: Int, gen: Int, seq: Int): Unit = {
    tag.ctx_slot.poke(ctx)
    tag.ctx_generation.poke(gen)
    tag.owner_op_seq.poke(seq)
    tag.subop_id.poke(0)
  }

  "T010 owner cancellation preserves accepted scalar, DBus and RVV responses, not queued work" in {
    val p = makeP()
    p.cuMulti = Some(new CuMultiLayout(p))
    simulate(new NexusScalarLsu(p)) { dut =>
      val lsu = dut.io
      val mem = dut.nexus.memory
      lsu.pipelineFlush.poke(false.B)
      lsu.flush.ready.poke(true.B)
      lsu.ibus.ready.poke(false.B)
      lsu.ibus.fault.valid.poke(false.B)
      lsu.dbus.ready.poke(false.B)
      lsu.ebus.dbus.ready.poke(false.B)
      lsu.ebus.fault.valid.poke(false.B)
      lsu.rvvState.get.valid.poke(false.B)
      lsu.rvv2lsu.get.foreach(_.valid.poke(false.B))
      lsu.vme2lsu.get.valid.poke(false.B)
      lsu.lsu2rvv.get.foreach(_.ready.poke(true.B))
      lsu.lsu2vme.get.ready.poke(true.B)
      lsu.req.foreach(_.valid.poke(false.B))
      for (c <- 0 until p.contextCount) {
        dut.nexus.perCtxReset(c).poke(false.B)
        dut.nexus.perCtxTrapRetired(c).poke(false.B)
        lsu.cuCancel.get(c).poke(false.B)
        mem.req(c).ready.poke(false.B)
        mem.rsp(c).valid.poke(false.B)
      }
      // Same PC, op_seq and rd: the peer must win a shared writeback
      // even when the canceled channel has higher arbitration priority.
      def request(ctx: Int, store: Boolean, vector: Boolean = false, gen: Int = 3): Unit = {
        val lane = lsu.req(0)
        lane.valid.poke(true.B)
        val op = if (vector) {
          if (store) LsuOp.VSTORE_UNIT else LsuOp.VLOAD_UNIT
        } else if (store) LsuOp.SW else LsuOp.LW
        lane.bits.op.poke(op)
        lane.bits.store.poke(store.B)
        lane.bits.pc.poke(64.U)
        lane.bits.addr.poke(7.U)
        lane.bits.elemWidth.get.poke(6.U)
        lane.bits.nfields.get.poke(0.U)
        lane.bits.bit24To20.get.poke(0.U)
        lane.bits.vm.get.poke(true.B)
        lane.bits.vstartCleared.get.poke(true.B)
        pokeOwner(lsu.reqOwner(0), ctx, gen, if (store) 12 else 11)
        lsu.busPort.addr(0).poke((128 + ctx * 4).U)
        lsu.busPort.data(0).poke(42.U)
        lane.ready.expect(true.B)
        dut.clock.step()
        lane.valid.poke(false.B)
      }
      request(0, store = false)
      request(0, store = true)
      request(1, store = false)
      for (c <- 0 until p.contextCount) {
        mem.req(c).valid.expect(true.B)
        mem.req(c).bits.owner.owner_op_seq.expect(11.U)
        mem.req(c).ready.poke(true.B)
        val rsp = mem.rsp(c).bits
        rsp.owner.ctx_slot.poke(c.U)
        rsp.owner.ctx_generation.poke(3.U)
        rsp.owner.owner_op_seq.poke(11.U)
        rsp.owner.subop_id.poke(0.U)
        rsp.pc.poke(64.U)
        rsp.data.poke((34 + c).U)
        rsp.rd.poke(7.U)
        rsp.write.poke(false.B)
        rsp.float_reg.poke(false.B)
        rsp.final_state.poke(NexusScalarLsuParams.FINAL_COMPLETED.U)
        rsp.error.poke(0.U)
      }
      dut.clock.step()
      dut.nexus.perCtxOutstanding(0).expect(2.U)
      lsu.cuCancel.get(0).poke(true.B)
      dut.clock.step(2)
      dut.nexus.perCtxOutstanding(0).expect(1.U)
      dut.nexus.perCtxOutstanding(1).expect(1.U)
      for (rsp <- mem.rsp) rsp.valid.poke(true.B)
      mem.rsp.foreach(_.ready.expect(true.B))
      lsu.rd.valid.expect(true.B)
      lsu.rdOwner.ctx_slot.expect(1.U)
      lsu.rd.bits.data.expect(35.U)
      dut.clock.step()
      mem.rsp.foreach(_.valid.poke(false.B))
      dut.nexus.perCtxOutstanding.foreach(_.expect(0.U))
      dut.nexus.unmatched.expect(0.U)
      mem.req(0).valid.expect(false.B)
      lsu.storeComplete.valid.expect(false.B)
      lsu.rd.valid.expect(false.B)
      lsu.fault.valid.expect(false.B)

      // With no RS operand a canceled VSE may never touch the bus. A VLE
      // queued behind it by the other Context must still get through.
      def reuse(ctx: Int): Unit = {
        dut.nexus.perCtxOutstanding(ctx).expect(0.U)
        lsu.cuLsuQuiet.get(ctx).expect(true.B)
        dut.nexus.perCtxReset(ctx).poke(true.B)
        dut.clock.step()
        dut.nexus.perCtxReset(ctx).poke(false.B)
        lsu.cuCancel.get(ctx).poke(false.B)
      }
      def until(signal: Bool): Unit = {
        var remaining = p.rvvVlenb
        while (!signal.peek().litToBoolean && remaining > 0) {
          dut.clock.step()
          remaining -= 1
        }
        signal.expect(true.B)
      }
      reuse(0)
      val cfg = lsu.rvvState.get
      cfg.valid.poke(true.B)
      cfg.bits.sew.poke(2.U)
      cfg.bits.vl.poke(1.U)
      cfg.bits.vstart.poke(0.U)
      cfg.bits.lmul.poke(0.U)
      cfg.bits.lmul_orig.poke(0.U)
      cfg.bits.vill.poke(false.B)
      lsu.dbus.rdata.poke(123.U)
      request(1, store = true, vector = true)
      request(0, store = false, vector = true, gen = 4)
      until(lsu.rvv2lsu.get(0).ready)
      lsu.cuLsuOperandReady.get.expect(2.U)
      lsu.cuLsuQuiet.get.foreach(_.expect(false.B))
      lsu.dbus.valid.expect(false.B)
      lsu.cuCancel.get(1).poke(true.B)
      lsu.cuLsuOperandReady.get.expect(0.U)
      until(lsu.dbus.valid)
      lsu.cuLsuQuiet.get(1).expect(true.B)
      lsu.dbus.write.expect(false.B)
      lsu.dbusOwner.get.ctx_slot.expect(0.U)
      dut.clock.step()
      lsu.cuCancel.get(0).poke(true.B)
      dut.clock.step(2)
      lsu.dbus.valid.expect(true.B)
      lsu.dbusOwner.get.ctx_generation.expect(4.U)
      lsu.dbus.ready.poke(true.B)
      dut.clock.step()
      lsu.cuLsuQuiet.get(0).expect(false.B) // response still due
      until(lsu.cuLsuQuiet.get(0))
      lsu.lsu2rvv.get(0).valid.expect(false.B)

      // The response was already presented when this generation was
      // canceled. Backpressure must preserve both data and parent identity.
      reuse(0)
      val wb = lsu.lsu2rvv.get(0)
      wb.ready.poke(false.B)
      request(0, store = false, vector = true, gen = 5)
      until(wb.valid)
      val value = wb.bits.data.peek().litValue
      assert((value & 0xffffffffL) == 123)
      dut.clock.step()
      lsu.cuCancel.get(0).poke(true.B)
      dut.clock.step(2)
      lsu.cuLsuQuiet.get(0).expect(false.B)
      wb.valid.expect(true.B)
      wb.bits.txnParentValid.expect(true.B)
      wb.bits.txnOwner.ctxGeneration.expect(5.U)
      wb.bits.txnOwner.ownerOpSeq.expect(11.U)
      wb.bits.data.expect(value.U)
      wb.ready.poke(true.B)
      dut.clock.step()
      until(lsu.cuLsuQuiet.get(0))
      wb.valid.expect(false.B)
    }
  }

  "the early obligation table tracks acceptance to real settlement only" in {
    val p = makeP()
    simulate(new CuExecEarlyObligations(p, depth = 8)) { dut =>
      def quiet(): Unit = {
        for (i <- 0 until p.instructionLanes) dut.io.lane(i).fire.poke(false.B)
        dut.io.scalarRspFire(0).poke(false.B)
        dut.io.scalarRspFire(1).poke(false.B)
        dut.io.storeComplete.valid.poke(false.B)
        for (c <- 0 until p.contextCount; l <- 0 until p.retirementLanes) {
          dut.io.retire(c)(l).valid.poke(false.B)
        }
        for (c <- 0 until p.contextCount) {
          dut.io.trapRetired(c).poke(false.B)
          dut.io.cancelled(c).poke(false.B)
          dut.io.safeAdvance(c).poke(false.B)
        }
      }
      def pokeCmd(store: Boolean, op: LsuOp.Type): Unit = {
        dut.io.lane(0).cmd.store.poke(store)
        dut.io.lane(0).cmd.op.poke(op)
        dut.io.lane(0).cmd.addr.poke(0.U)
        dut.io.lane(0).cmd.pc.poke(0.U)
        dut.io.lane(0).cmd.elemWidth.get.poke(2)
        dut.io.lane(0).cmd.nfields.get.poke(0)
        dut.io.lane(0).cmd.bit24To20.get.poke(0)
        dut.io.lane(0).cmd.vm.get.poke(true.B)
        dut.io.lane(0).cmd.vstartCleared.get.poke(true.B)
      }
      def pokeRvvState(): Unit = {
        dut.io.rvvState.valid.poke(true.B)
        dut.io.rvvState.bits.vl.poke(4)
        dut.io.rvvState.bits.vstart.poke(0)
        dut.io.rvvState.bits.sew.poke(2)
        dut.io.rvvState.bits.lmul.poke(0)
        dut.io.rvvState.bits.lmul_orig.poke(0)
        dut.io.rvvState.bits.vill.poke(false.B)
        if (p.enableVme) {
          dut.io.rvvState.bits.altfmt.get.poke(false.B)
          dut.io.rvvState.bits.mtype.get.poke(0.U)
          dut.io.rvvState.bits.mtwiden.get.poke(0.U)
          dut.io.rvvState.bits.tm.get.poke(0.U)
          dut.io.rvvState.bits.tk.get.poke(0.U)
        }
      }
      quiet()
      pokeRvvState()
      dut.clock.step()
      // Nothing is live out of reset and the summary is not faked from idle buses.
      assert(!dut.io.groups(0).live.peek().litToBoolean)
      assert(!dut.io.groups(1).live.peek().litToBoolean)

      // (a) scalar load of ctx0: read group carries the exact range.
      pokeCmd(store = false, op = LsuOp.LW)
      dut.io.lane(0).addr.poke(0x100)
      pokeOwner(dut.io.lane(0).owner, 0, 1, 10)
      dut.io.lane(0).fire.poke(true.B)
      dut.clock.step()
      quiet()
      dut.clock.step()
      assert(dut.io.groups(0).live.peek().litToBoolean)
      assert(dut.io.groups(0).known.peek().litToBoolean)
      assert(dut.io.groups(0).start.peek().litValue.toInt == 0x100)
      assert(dut.io.groups(0).len.peek().litValue.toInt == 4)
      assert(!dut.io.groups(1).live.peek().litToBoolean)

      // (b) the obligation survives idle cycles (no busy-flag fiction) ...
      dut.clock.step(5)
      assert(dut.io.groups(0).live.peek().litToBoolean)
      // ... and settles only on the owner-matched completion.
      dut.io.scalarRspBits(0).owner.ctx_slot.poke(0)
      dut.io.scalarRspBits(0).owner.ctx_generation.poke(1)
      dut.io.scalarRspBits(0).owner.owner_op_seq.poke(10)
      dut.io.scalarRspBits(0).owner.subop_id.poke(0)
      dut.io.scalarRspBits(0).write.poke(false.B)
      dut.io.scalarRspFire(0).poke(true.B)
      dut.clock.step()
      quiet()
      dut.clock.step()
      assert(!dut.io.groups(0).live.peek().litToBoolean)

      // (c) an unrelated owner's completion settles nothing.
      pokeCmd(store = false, op = LsuOp.LW)
      dut.io.lane(0).addr.poke(0x200)
      pokeOwner(dut.io.lane(0).owner, 0, 1, 11)
      dut.io.lane(0).fire.poke(true.B)
      dut.clock.step()
      quiet()
      dut.io.scalarRspBits(0).owner.owner_op_seq.poke(99)
      dut.io.scalarRspFire(0).poke(true.B)
      dut.clock.step()
      quiet()
      dut.clock.step()
      assert(dut.io.groups(0).live.peek().litToBoolean, "a foreign completion must not settle")

      // (d) a strided vector read joins the same group as conservative unknown.
      pokeCmd(store = false, op = LsuOp.VLOAD_STRIDED)
      dut.io.lane(0).addr.poke(0x300)
      pokeOwner(dut.io.lane(0).owner, 0, 1, 12)
      dut.io.lane(0).fire.poke(true.B)
      dut.clock.step()
      quiet()
      dut.clock.step()
      assert(dut.io.groups(0).live.peek().litToBoolean)
      assert(!dut.io.groups(0).known.peek().litToBoolean,
        "a strided obligation must force the whole group unknown")
      // vector settlement is the native retirement of its owner.
      dut.io.retire(0)(3).valid.poke(true.B)
      pokeOwner(dut.io.retire(0)(3).bits, 0, 1, 12)
      dut.clock.step()
      quiet()
      dut.clock.step()
      // the scalar read of (c) is still live: only the vector entry retired
      assert(dut.io.groups(0).live.peek().litToBoolean)
      assert(dut.io.groups(0).known.peek().litToBoolean)
      dut.io.scalarRspBits(0).owner.owner_op_seq.poke(11)
      dut.io.scalarRspFire(0).poke(true.B)
      dut.clock.step()
      quiet()
      dut.clock.step()
      assert(!dut.io.groups(0).live.peek().litToBoolean)

      // (e) a scalar store of ctx1 lands in the ctx1 write group and settles on the
      // C048 storeComplete owner match.
      pokeCmd(store = true, op = LsuOp.SW)
      dut.io.lane(0).addr.poke(0x80)
      pokeOwner(dut.io.lane(0).owner, 1, 2, 7)
      dut.io.lane(0).fire.poke(true.B)
      dut.clock.step()
      quiet()
      dut.clock.step()
      assert(dut.io.groups(3).live.peek().litToBoolean)
      assert(dut.io.groups(3).start.peek().litValue.toInt == 0x80)
      dut.io.storeComplete.bits.ctx_slot.poke(1)
      dut.io.storeComplete.bits.ctx_generation.poke(2)
      dut.io.storeComplete.bits.owner_op_seq.poke(7)
      dut.io.storeComplete.bits.subop_id.poke(0)
      dut.io.storeComplete.valid.poke(true.B)
      dut.clock.step()
      quiet()
      dut.clock.step()
      assert(!dut.io.groups(3).live.peek().litToBoolean)

      // (f) a trap voids reads and vector obligations but keeps accepted scalar writes
      // until their real settlement; safeAdvance (drain-proven) clears the rest.
      pokeCmd(store = true, op = LsuOp.SW)
      dut.io.lane(0).addr.poke(0x90)
      pokeOwner(dut.io.lane(0).owner, 0, 1, 20)
      dut.io.lane(0).fire.poke(true.B)
      dut.clock.step()
      quiet()
      dut.clock.step()
      assert(dut.io.groups(1).live.peek().litToBoolean)
      dut.io.trapRetired(0).poke(true.B)
      dut.clock.step()
      quiet()
      dut.clock.step()
      assert(dut.io.groups(1).live.peek().litToBoolean,
        "an accepted store outlives a trap until its bytes land")
      dut.io.storeComplete.bits.ctx_slot.poke(0)
      dut.io.storeComplete.bits.ctx_generation.poke(1)
      dut.io.storeComplete.bits.owner_op_seq.poke(20)
      dut.io.storeComplete.bits.subop_id.poke(0)
      dut.io.storeComplete.valid.poke(true.B)
      dut.clock.step()
      quiet()
      dut.clock.step()
      assert(!dut.io.groups(1).live.peek().litToBoolean)

      // (g) two disjoint reads summarize as their bounding envelope, never as absent.
      pokeCmd(store = false, op = LsuOp.LW)
      dut.io.lane(0).addr.poke(0x10)
      pokeOwner(dut.io.lane(0).owner, 0, 1, 30)
      dut.io.lane(0).fire.poke(true.B)
      dut.clock.step()
      quiet()
      dut.io.lane(0).addr.poke(0x50)
      pokeOwner(dut.io.lane(0).owner, 0, 1, 31)
      dut.io.lane(0).fire.poke(true.B)
      dut.clock.step()
      quiet()
      dut.clock.step()
      assert(dut.io.groups(0).live.peek().litToBoolean)
      assert(dut.io.groups(0).known.peek().litToBoolean)
      assert(dut.io.groups(0).start.peek().litValue.toInt == 0x10)
      assert(dut.io.groups(0).len.peek().litValue.toInt == 0x54 - 0x10)
    }
  }
}
