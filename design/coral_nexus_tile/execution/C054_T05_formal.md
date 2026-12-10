# C054 / T-05：native C2 在途归属的形式验证

目标不是重复证明 `attempt-003` 的事件，而是验证所有合法执行的安全性质。生产目标是 `cs1_c2` / `libcn_cosim_vme_c2.so`：一 Tile、两 Context、单 VME、full retirement buffer。对应需求 T-05、RET-01/02/03/06，见 [W2 计划](../implementation/W2_Context_UCE_Plan.md)。本项不改变 RTL 或既有 CN-G3 的通过判据。

## 总目标与前提

从复位完成开始，monitor 在正常发射的 `valid && ready` 边沿记录 `io.ctx.issueCtx`（`activeCtx = scheduler.io.selIdx`），将该操作绑定到接受时的 `(ctx_slot, ctx_generation, owner_op_seq)`。拆分子操作再带 `subop_id`，在 ROB 槽复用处还要比对 `slot_generation`。`io.ctx.ctxSelect` 是 DM/debug 选槽，不控制正常发射；debug 写回按该槽及其 generation 构造 `dmWriteOwner`（序号 0），不得把它当作普通指令的发射或完成身份。对应 C053 `attempt-002` 物化源码 `SCore.scala:92–93,1067,1334`、`UopTag.scala:349–354`。

输入允许任意合法的 A/B 交错、执行延迟与背压。对未被合法取消、异常回滚或复位且未正式退休的操作，检查其在途跟踪不因切换消失；如果它写回或退休，输出必须属于接受时的身份及寄存器分区，不能用响应时的活动 Context 替代。跟踪存活必须观察状态或证明状态对应，只检查终态输出不能排除静默丢失。本目标不无条件要求最终退休，不假设下游永不背压。

## 必要子目标：共享标量写回口

验证完整生产模块 `Arbiter6_OwnedRegfileWriteDataIO` 的所有物理输入与输出，而非抽取一个手写 mux 模拟 RTL。各输入独立，可同时有效：最小编号的有效输入获选；各有 ready 的通道仅在所有更高优先级通道无效时 ready；`out_valid` 表示至少一个输入有效。地址、数据、slot、generation、op_seq 全部来自同一获选生产者。输入 0 为 launch A0（地址 10、序号 0）；输入 5 为 debug（序号 0）。空闲周期无写回；连无效时物理总线也按最低优先级默认项比较。该模块无寄存器或复位端口，证明不要求先复位，不限制任意输入位取值。

子目标仅证明仲裁器不混用数据与归属，不证明上游产生的 owner 正确，也不证明 ROB、RVV、VME 或 LSU 能保留在途项。总目标只有在所有相关路径的实际导入、状态对应及组合证明均通过后才能标 `PROVED`。使用官方固定命题、冷重放及公理审计；不能用空输出、替换 RTL、降低位宽或框架示例代替。

## 形式结果与复现

**端到端 T-05：`BLOCKED`。共享标量写回仲裁器：`PROVED`。** [可执行的在途安全规格](../../../hardware/coral_nexus/verification/formal/t05/Ownership.lean)区分切换、写回、退休与授权释放；其中的定理约束的是独立规格，不是 DUT 的状态对应。

- **已证明的子目标。** 从 C053 `attempt-002` 编译的 native C2 `NexusScalarCoreC2.sv`（SHA-256 `865c5249…`）逐字节取出上述完整模块（`54daa156…`）。C053 库、物化树和当前重新物化的树摘要已核对。[SpecIR](../../../hardware/coral_nexus/verification/formal/t05/FrozenSpec.lean) 固定后，用官方 `v2lean` symbolic 路径导入；检查全部 33 个输入、11 个输出，覆盖任意长的有限输入序列，而非对单次波形枚举。官方[冷重放结果](../../../out/coral_nexus/C054/formal-T05-m1CBMu/release/cold-check/result.json)及在另一空目录的[独立重放](../../../out/coral_nexus/C054/formal-T05-m1CBMu/independent-replay/result.json)均为 `ok=true`。最终定理仅依赖 `propext`、`Classical.choice`、`Quot.sound`，无未批准公理。工具链：Lean 4.29.0、Yosys 0.50、LeanHardware `eeb562f`。
- **负对照。** 仅在副本中让获选通道 1 错用通道 0 的 slot；规格、固定命题、位宽不变。重新导入后[精化检查拒绝](../../../out/coral_nexus/C054/formal-T05-m1CBMu/negative-check/result.json)。另用 Lean 内核验证具体反例：应写 slot 1，实际写 slot 0，数据均为 73。[反例源码](../../../hardware/coral_nexus/verification/formal/t05/WrongOwner.lean)只适用于故意改错的副本。
- **未证明的部分。** 保留 native 编译宏及层次，整 Tile 的 `system` 导入被 Slang 拒绝，包括 `UsedBeforeDeclared`、`AmbiguousWildcardImport` 等[具体诊断](../../../out/coral_nexus/C054/formal-T05-m1CBMu/frontend-diagnostic.txt)；官方 symbolic 前端也未读过 Tile 的参数数组。真实 `RetirementPartitionBank` 及其三个依赖模块可由 Slang elaboration，但 LeanRTL `system` 导入不支持其中的 unpacked 变量；换 native Yosys 后，在官方 `expand_slices` 的 120 秒限时内[未完成降级](../../../out/coral_nexus/C054/formal-T05-m1CBMu/bank-native/report.json)。没有将子模块换成理想模型、删掉初始化或取消路径来取得 PASS。要关闭总目标，仍需可审计的时序导入，以及从发射、占槽、写回到退休的 owner／存活状态对应。导入失败不是生产 RTL 的功能反例。

从仓库根在 `elenor-validator` 中执行（`yosys`、`lean`、`lake`、`bwrap` 需在 PATH，LeanHardware 基础库已构建）：

```bash
D=hardware/coral_nexus/verification/formal/t05
bash "$D/verify_writeback.sh" out/coral_nexus/C053/attempt-002/build \
  "$(mktemp -d)" LeanHardware
```

仅作独立冷重放时，可解开[证书包](../../../out/coral_nexus/C054/formal-T05-m1CBMu/C054-writeback-certificate.tar.gz)，执行 `python replay/replay.py /absolute/new/destination`。该目录必须尚不存在；证书包不包含四 Tile、整 Tile 或任意初始时序状态的证明。
