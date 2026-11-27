// Copyright 2026 Google LLC
// SPDX-License-Identifier: Apache-2.0
package coralnpu

import chisel3._
import chisel3.util._
import chisel3.simulator.scalatest.ChiselSim
import org.scalatest.freespec.AnyFreeSpec

/** Narrow adapter test. The memory response is explicit stimulus; this is not a bank/Core
  * execution proof. W2_05_ScalarLsuSpec owns the real Core + bank + ROB integration. */
class C040cFloatingLoadProbe extends Module {
  private val p = new Parameters
  p.enableFloat = true
  p.enableRvv = false
  p.enableVme = false
  p.enableVerification = true
  p.contextCount = 1
  private val lsu = Module(new NexusScalarLsu(p))
  val io = IO(new Bundle {
    val dispatch = Input(Bool())
    val half = Input(Bool())
    val seq = Input(UInt(p.ownerOpSeqBits.W))
    val respond = Input(Bool())
    val data = Input(UInt(32.W))
    val request = Output(Bool())
    val byteCount = Output(UInt(3.W))
    val writeback = Output(Bool())
    val result = Output(UInt(32.W))
    val ownerSeq = Output(UInt(p.ownerOpSeqBits.W))
    val outstanding = Output(UInt(log2Ceil(NexusScalarLsuParams.creditCap + 1).W))
  })
  for (lane <- 0 until p.instructionLanes) {
    lsu.io.req(lane).valid := false.B
    lsu.io.req(lane).bits := 0.U.asTypeOf(lsu.io.req(lane).bits)
    lsu.io.reqOwner(lane) := OwnerTag.make(p)(0.U, 1.U, io.seq)
  }
  lsu.io.req(0).valid := io.dispatch
  lsu.io.req(0).bits.op := Mux(io.half, LsuOp.FLOAT_H, LsuOp.FLOAT)
  lsu.io.req(0).bits.addr := 5.U
  lsu.io.req(0).bits.pc := 256.U
  lsu.io.busPort := 0.U.asTypeOf(lsu.io.busPort)
  lsu.io.busPort_flt.get := 0.U.asTypeOf(lsu.io.busPort_flt.get)
  lsu.io.ibus.ready := false.B
  lsu.io.ibus.rdata := 0.U
  lsu.io.ibus.fault := 0.U.asTypeOf(lsu.io.ibus.fault)
  lsu.io.dbus.ready := false.B
  lsu.io.dbus.rdata := 0.U
  lsu.io.ebus.dbus.ready := false.B
  lsu.io.ebus.dbus.rdata := 0.U
  lsu.io.ebus.fault := 0.U.asTypeOf(lsu.io.ebus.fault)
  lsu.io.flush.ready := true.B
  lsu.io.pipelineFlush := false.B
  lsu.nexus.perCtxReset(0) := false.B
  lsu.nexus.perCtxTrapRetired(0) := false.B
  val memory = lsu.nexus.memory
  memory.req(0).ready := true.B
  memory.rsp(0).valid := io.respond
  memory.rsp(0).bits := 0.U.asTypeOf(new NexusScalarCompletion)
  memory.rsp(0).bits.owner := NexusScalarOwner.fromOwnerTag(p)(OwnerTag.make(p)(0.U, 1.U, io.seq))
  memory.rsp(0).bits.pc := 256.U
  memory.rsp(0).bits.rd := 5.U
  memory.rsp(0).bits.float_reg := true.B
  memory.rsp(0).bits.data := io.data
  io.request := memory.req(0).valid
  io.byteCount := memory.req(0).bits.byte_count
  io.writeback := lsu.io.rd_flt.valid
  io.result := lsu.io.rd_flt.bits.data
  io.ownerSeq := lsu.io.rdFltOwner.owner_op_seq
  io.outstanding := lsu.nexus.perCtxOutstanding(0)
}

class W2_05_ScalarFloatLsuSpec extends AnyFreeSpec with ChiselSim {
  "Native floating load width preserves half NaN boxing and full word bits" in {
    simulate(new C040cFloatingLoadProbe) { dut =>
      dut.io.dispatch.poke(false.B); dut.io.respond.poke(false.B)
      dut.io.half.poke(false.B); dut.io.seq.poke(0.U); dut.io.data.poke(0.U)
      dut.reset.poke(true.B); dut.clock.step(); dut.reset.poke(false.B)
      val cases = Seq((true, BigInt(0x3f80), BigInt("ffff3f80", 16)),
        (true, BigInt(0x8000), BigInt("ffff8000", 16)),
        (false, BigInt("3f800000", 16), BigInt("3f800000", 16)))
      for (((half, data, expected), seq) <- cases.zipWithIndex) {
        dut.io.half.poke(half.B); dut.io.seq.poke(seq.U)
        dut.io.dispatch.poke(true.B); dut.clock.step(); dut.io.dispatch.poke(false.B)
        dut.io.request.expect(true.B)
        dut.io.byteCount.expect((if (half) 2 else 4).U)
        dut.clock.step()
        dut.io.respond.poke(true.B); dut.io.data.poke(data.U)
        dut.io.writeback.expect(true.B); dut.io.result.expect(expected.U)
        dut.io.ownerSeq.expect(seq.U)
        dut.clock.step(); dut.io.respond.poke(false.B)
        dut.clock.step(2); dut.io.outstanding.expect(0.U)
      }
      println("C040C_FLOAT_PASS cases=3")
    }
  }
}
