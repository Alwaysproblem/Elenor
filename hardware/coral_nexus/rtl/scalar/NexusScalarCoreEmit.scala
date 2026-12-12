// Copyright 2026 Google LLC
// SPDX-License-Identifier: Apache-2.0
package coralnpu

/** Deterministic emission of the external-LSU Core variant (C040c).
  *
  * The variant is selected explicitly (`p.externalScalarLsu = true`); nothing here inspects
  * or changes the legacy `EmitCore`. The Context count comes from the frozen C019 target
  * named by `--target` (`cs1_c1` or `cs1_c2`) through the generated consumers
  * (`C028TargetParams`, `NexusScalarLsuParams`), never from a typed number, and the target
  * set is cross-checked between the two consumers before anything is built.
  *
  * Usage (the Bazel genrules `nexus_scalar_core_c{1,2}_emit_verilog` run exactly this):
  * {{{
  *   EmitNexusScalarCore --target-dir=<dir> --target=cs1_c2 \
  *     [--enableFloat=True] [--enableZfbfmin=True] [--enableVerification=True] \
  *     [--enableRvv=False] [--enableVme=False] [--fetchDataBits=256] [--lsuDataBits=256]
  * }}}
  * Outputs: `<dir>/<module>.sv` and `<dir>/V<module>_parameters.h` with module
  * `NexusScalarCoreC1` / `NexusScalarCoreC2`. The parameter header must read
  * `KP_externalScalarLsu true`, the target's `KP_contextCount`, `KP_enableVerification true`
  * (the sealed full RetirementBuffer) and the generated owner widths (16 / 32 / 8).
  *
  * With RVV enabled the real legacy LSU datapath stays in the design for vector / tile
  * memory ops on the legacy `dbus` / `ebus`; without it those ports are inert.
  */
object EmitNexusScalarCore extends App {
  case class Config(
    target: String = "",
    enableFloat: Boolean = true,
    enableZfbfmin: Boolean = true,
    enableVerification: Boolean = true,
    enableRvv: Boolean = false,
    enableVme: Boolean = false,
    enableVectorBf16: Boolean = false,
    // T004 CU exec N1: the six nexus.cu.* carriers decode and the early in-flight
    // obligation observation exist ONLY in this variant (constructor-threaded, never a
    // Parameters field, so the C1/C2/native parameter headers stay byte-identical).
    enableCuExecN1: Boolean = false,
    enableCuMulti: Boolean = false,
    fetchDataBits: Int = 256,
    lsuDataBits: Int = 256
  )

  def parse(args: Array[String]): (Config, Array[String]) = {
    var cfg = Config()
    val rest = collection.mutable.ArrayBuffer.empty[String]
    def value(arg: String): String = arg.split("=", 2)(1)
    for (arg <- args) {
      if (arg.startsWith("--target=")) {
        cfg = cfg.copy(target = value(arg))
      } else if (arg.startsWith("--enableFloat=")) {
        cfg = cfg.copy(enableFloat = value(arg).toBoolean)
      } else if (arg.startsWith("--enableZfbfmin=")) {
        cfg = cfg.copy(enableZfbfmin = value(arg).toBoolean)
      } else if (arg.startsWith("--enableVerification=")) {
        cfg = cfg.copy(enableVerification = value(arg).toBoolean)
      } else if (arg.startsWith("--enableRvv=")) {
        cfg = cfg.copy(enableRvv = value(arg).toBoolean)
      } else if (arg.startsWith("--enableVme=")) {
        cfg = cfg.copy(enableVme = value(arg).toBoolean)
      } else if (arg.startsWith("--enableVectorBf16=")) {
        cfg = cfg.copy(enableVectorBf16 = value(arg).toBoolean)
      } else if (arg.startsWith("--enableCuExecN1=")) {
        cfg = cfg.copy(enableCuExecN1 = value(arg).toBoolean)
      } else if (arg.startsWith("--enableCuMulti=")) {
        cfg = cfg.copy(enableCuMulti = value(arg).toBoolean)
      } else if (arg.startsWith("--fetchDataBits=")) {
        cfg = cfg.copy(fetchDataBits = value(arg).toInt)
      } else if (arg.startsWith("--lsuDataBits=")) {
        cfg = cfg.copy(lsuDataBits = value(arg).toInt)
      } else {
        rest += arg
      }
    }
    (cfg, rest.toArray)
  }

  /** The frozen C019 target as Core parameters: one source for the Context count, checked
    * against both generated consumers.
    */
  def parameters(cfg: Config): (Parameters, String) = {
    require(cfg.target.nonEmpty, "--target=<cs1_c1|cs1_c2> is required")
    val names = NexusScalarLsuParams.targetNames
    val index = names.indexOf(cfg.target)
    require(index >= 0, s"--target=${cfg.target} is not a frozen C019 target of $names")
    val count = NexusScalarLsuParams.contextCounts(index)
    // The two generated consumers must agree on the sealed target: C028's consumer carries
    // the same (cs1_c1, cs1_c2) order, Context counts and constraints fingerprints.
    require(
      C028TargetParams.contextCounts == NexusScalarLsuParams.contextCounts &&
        C028TargetParams.targetFingerprints == NexusScalarLsuParams.targetFingerprints,
      "C040c: the generated C019 consumers disagree; regenerate both before emitting"
    )
    require(count >= 1 && count <= 8, s"C040c: unsupported Context count $count")
    require(!cfg.enableVme || cfg.enableRvv, "--enableVme requires --enableRvv")
    require(!cfg.enableVectorBf16 || cfg.enableRvv, "--enableVectorBf16 requires --enableRvv")
    // T004 CU exec N1 rides the external-LSU Core and needs the RVV datapath (the
    // CU kernels' vector loads/stores and, with VME, tile ops are part of the tracked
    // obligation surface).
    require(!cfg.enableCuExecN1 || cfg.enableRvv, "--enableCuExecN1 requires --enableRvv")
    require(!cfg.enableCuMulti || (cfg.enableCuExecN1 && cfg.enableVme && count == 2),
      "--enableCuMulti requires cs1_c2, --enableCuExecN1 and --enableVme")
    val p = new Parameters(m = Seq(new MemoryRegion(0x0, 0x400000, MemoryRegionType.DMEM)))
    p.contextCount = count
    p.externalScalarLsu = true
    p.enableFloat = cfg.enableFloat
    p.enableZfbfmin = cfg.enableZfbfmin
    p.enableVerification = cfg.enableVerification
    p.enableRvv = cfg.enableRvv
    p.enableVme = cfg.enableVme
    // C048 native VME kernels use BF16 (vfncvtbf16.f.f.w and VTFMM); the upstream
    // vector-BF16 parameter must be on for RvvDecode to classify them as legal.
    p.enableVectorBf16 = cfg.enableVectorBf16 || cfg.enableVme
    p.fetchDataBits = cfg.fetchDataBits
    p.lsuDataBits = cfg.lsuDataBits
    p.cuMulti = Option.when(cfg.enableCuMulti)(new CuMultiLayout(p))
    (p, s"NexusScalarCoreC$count")
  }

  val (cfg, chiselArgs) = parse(args)
  val (p, moduleName) = parameters(cfg)

  val defines = collection.mutable.ArrayBuffer.empty[String]
  if (p.enableRvv) {
    defines += s"+define+VLEN_${p.rvvVlen}"
    defines += "+define+TB_SUPPORT"
    if (p.enableFloat) {
      defines += "+define+ZVE32F_ON"
    }
  }
  if (p.enableVme) {
    defines += "+define+ZVT_ON"
  }
  if (p.fpuPipeRegs != 4) {
    defines += s"+define+FPU_PIPEREGS=${p.fpuPipeRegs}"
    defines += s"+define+FALU_PIPEREGS=${p.fpuPipeRegs}"
  }

  val options = common.ChiselEmitterOptions(
    moduleName = Some(moduleName),
    defines = defines.toSeq,
    extraFilesGen = Some(name => Map(s"V${name}_parameters.h" -> EmitParametersHeader(p))),
    emitZip = false
  )
  common.ChiselEmitter.emit(new Core(p, moduleName, cfg.enableCuExecN1), chiselArgs, options)
}
