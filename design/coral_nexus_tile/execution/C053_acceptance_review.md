# C053 独立验收评审：数值通过，区域终态与证据门未闭合

**判定：部分通过，C053 整卡 `BLOCKED`，不建议 C054 将 `attempt-001` 签为 G3 功能门输入。** 在新库上，原 oneTile 在途取消场景不再死锁；这证明程序能够排空返回，不等于证明区域按合同取消。正式 40 次运行确有其物，但 `cn verify` 的 318 个绿项没有涵盖下面所有必要条件。

**基线与范围。** 审查 `aa73d64` 加当前未提交的 C053 改动。按 [C053 卡片](G3_compute.md#c053)和 [MAT-15/16/17](../../../Coral_NPU_to_Nexus_Tile_Requirements_v0.1.md#L636)验收 CS1 oneTile，不引入四 Tile、gather 或多 VME 要求。原始 [attempt-001 收据](../../../out/coral_nexus/C053/attempt-001/acceptance/receipt.json)未改写。评级：**P1** 为阻塞相关验收结论的问题；**P2** 为需补的覆盖或审计证据；**P3** 为不改变本次功能结果的诊断错误。

## 哪些结果可以保留

| 验收面             | 独立核验结果                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| ------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| 来源与实物         | 重新物化当前 RTL，树摘要 `10b6d00d…` 与构建记录一致；库 `fb47f9c0…`、正式收据及归档的 SHA-256 与交付记录相符。C053 的 62 份 ELF、62 份 `package.json`、62 份编译控制面逐文件与 C052 `attempt-002` 相同。[来源](../../../out/coral_nexus/C053/reviewer-O2oIJn/provenance.log)                                                                                                                                                                           |
| 正例与数值         | 正式矩阵列出 11 个场景、40 个子运行；276 个逐文件摘要核对通过，31 个不同内核均能关联到实际包。36 个正向子运行的 C1/C2/C3 均为 PASS。独立抽跑恶意 full/tail，HBM `(0,1)` / `(1,1)` 均分别为 `0x7b80` / `0xfb80`，VME/RVV 任务账本分别为 `0x14` / `0x05`，没有以 Spike 的 Inf 放宽判定。[归档核对](../../../out/coral_nexus/C053/reviewer-O2oIJn/evidence-audit.log) · [数值与终态观测](../../../out/coral_nexus/C053/reviewer-O2oIJn/terminal-time.log) |
| 双 Context         | 新库重跑 ctx1、ctx0 和 dual。两份私有输出各 512 B，各自与独跑逐字节相等，彼此不同。双跑退休窗 ctx0 为 DUT 边沿 1690–3219、ctx1 为 1710–4740；证明 Context 重叠，不把它称为 VME lease 释放或同时执行的证据。[独跑/双跑比对](../../../out/coral_nexus/C053/reviewer-O2oIJn/dual-results.log)                                                                                                                                                             |
| 取消与协议故障进展 | 独立重跑 `w3_vme_cancel` 与 `w3_vme_missing_mset_fault`，分别在 1813、1716 Group cycles 返回 rc=1，而非超时；两例各观测到一条 `RESET` Task 完成，七阶段复位闭合、残留为空。计入上述数值与双 Context，本次共重跑 **4 个场景 / 7 个子运行**；退休流和已有输出文件均与原运行相同。[重放](../../../out/coral_nexus/C053/reviewer-O2oIJn/replays.log) · [2,355 个实测退休点及反汇编](../../../out/coral_nexus/C053/reviewer-O2oIJn/derived/)                |
| 用例与工具         | 本次定向 `test_w3_c053_e2e.py` **9 passed**，[相关 mypy](../../../out/coral_nexus/C053/reviewer-O2oIJn/mypy.log)通过；[5 个 Loader 负例](../../../out/coral_nexus/C053/reviewer-O2oIJn/loader-negatives.json)重跑命中原拒绝结果。原收据的 9/9 变异、G1/W2/W3/W4/W5/W7 为历史运行，不冒充本次全量重跑。另做了下述两个生产命令反例。                                                                                                                     |

## 阻塞项

### R1 · P1：负例 C2/C3 的真实拒绝没有进入最终裁决

[G3 checker](../../../hardware/coral_nexus/verification/checkers/g3_region_terminal.py#L391)对正例要求 C1–C3 通过，但对负例只要求 C1 和归档格式。正式及复验结果如下：

| 场景                    | DUT/驱动结果                        | C1   | C2      | C3       |
| ----------------------- | ----------------------------------- | ---- | ------- | -------- |
| VME 在途取消            | `CANCELLED`；线上 Task 终态 `RESET` | PASS | BLOCKED | PASS     |
| VME 缺 mset             | `FAULT`；线上 Task 终态 `RESET`     | PASS | BLOCKED | PASS     |
| VME / scalar 安装坏摘要 | `FAULT`，安装前拒绝                 | PASS | BLOCKED | **FAIL** |

四个 C2 均报 `FINAL_FREE_BACKING_UNJOINED`，即未能把 backing 的 final-free 与内存服务日志关联；两个 C3 分别报 `held+bound 0 != reserved 3072` 和 `0 != reserved 2048`。这是[原始 checker 结果](../../../out/coral_nexus/C053/reviewer-O2oIJn/verify-summary.log)，不是据此断言 RTL 真实泄漏。预期安装故障可以是用例成功的理由，但不能同时豁免资源守恒失败。

**关闭条件：**为故障及回滚路径补真实账本关联；安装前没有执行的子项按阶段给出可核验的不适用条件，不能一律只看 C1。预期 fault + 正确排空才可 case-PASS；再破坏一次回收，必须被拒绝。

### R2 · P1：T-62 的区域释放与失败终态没有独立的 DUT 观测

[事件转换器](../../../hardware/coral_nexus/verification/checkers/g3_region_terminal.py#L208)一见 `REGION_END` 退休就生成 `output_committed=True`、`state_free`、`region_done` 交给 oracle。它们描述的是**期望顺序**，不是三条独立握手。双 Context 又以 `first_tile_touch..END` 的退休区间代替 lease 持有期；而 [RTL 合同](../../../hardware/coral_nexus/rtl/vme/vme_region_lease.sv#L25)明确区分 `state_free` 与 W6 成功/失败终态 ACK。负例仅检查 END 未退休、没有 `DONE` 等，[没有对同一 region 的失败 ACK 做恰一次核对](../../../pipeline_validator/cosim/native_vme_w3.py#L732)。`RESET` 是 Task 终态，不是 region 失败事件。

**关闭条件：**被动记录真实 grant、owner/generation/region、已接受操作的完成或隔离、输出可见、`state_free`、W6 成功/失败存储 ACK 和下一次 grant。独立核验成功偏序及“取消只能有一次失败、零次成功”；抑制或提前一条 ACK 应使检查失败，不能从退休指令补出该事件。

### R3 · P1：缺 mset 的首故报到了另一个 Context；取消分支也接受未解释的 invariant fault

- **缺 mset：**唯一 Task 提交给 ctx0；退休流中的 trap 为 ctx0/gen0、`op_seq=26`、PC `0x68`；真实 `FAULT_REPORT` 却为 **ctx1/gen0、op_seq=0、ENGINE_INTERNAL_FAULT**。[复跑时间线](../../../out/coral_nexus/C053/reviewer-O2oIJn/terminal-time.log)。[top 的 core-freeze 分支](../../../hardware/coral_nexus/rtl/top/coral_tile_scalar_top.sv#L1413)用当拍 `core_issue_ctx` 归因，而非 trap 指令的 owner；[驱动](../../../pipeline_validator/cosim/native_vme_w3.py#L787)只要求出现 fault、非零退休和复位成功，未核对预期 F8 缺恢复前导及其身份。Group fail-stop 的范围不改变首故归因要求。
- **在途取消：**wire 上依次是 `CANCEL_TASK`（cycle 1608）、`FAULT_REPORT`（1662，`UNSUPPORTED_ABI`、source 7/engine 6）、`TASK_COMPLETION=RESET`（1799）。[top 将 source 7 标为 native engine invariant](../../../hardware/coral_nexus/rtl/top/coral_tile_scalar_top.sv#L1459)，[engine 的归并码](../../../hardware/coral_nexus/rtl/top/vme_native_engine.sv#L666)不能区分所有内部原因。不能仅凭这个通用码断言具体故障源；也不能把复位成功当成预期取消原因正确的证明。

**关闭条件：**首故保留实际出错 owner、代际和协议原因。missing-mset 要核对 F8 与 faulting context；正常取消须区分预期 fail-stop 与额外 invariant fault，拒绝错误来源、错误 owner 或重复终态。重放上述两例，保留原失败证据。

### R4 · P1：C053 manifest 漏了整段或复用了另一用例，生产 `cn verify` 仍可通过

本次用原始证据做了两个隔离的反例，未编辑正式 run：

1. 保留 `cn_w3_cs1_manifest/v1`、原 evidence 和 C4，只删 `g3_runs`。`cn verify` **退出 0，278 项通过，且根本没有 G3 summary**。原因是[按可选键而不是 schema 分派](../../../hardware/coral_nexus/verification/checkers/c4_numeric.py#L163)。原始输入重验为 318 项通过。[对照](../../../out/coral_nexus/C053/reviewer-O2oIJn/verify-summary.log)
2. 让矩阵中 `relu_tail` 的目录指向真实 `add` 的完整原始 run，其他不变。用生产 aggregator 重新汇总，再 `cn verify`，仍 **退出 0、40/40**。[实际结果](../../../out/coral_nexus/C053/reviewer-O2oIJn/wrong-case-summary.log)。[聚合器](../../../hardware/coral_nexus/scripts/w3_aggregate_manifests.py#L259)从期望行取 family/subcase，没有核对这行与原始运行身份。这个反例不意味着正式目录确实错放。

**关闭条件：**按 schema 强制必需段及完整预期集合；保留旧 schema 兼容，不让 C053 降级。用 run manifest 的场景、子例、库、slot、包摘要以及输出证据与矩阵作一对一核对，禁止同一 run 重复顶替。上述两例都必须非零、指明缺项或错配。

### R5 · P1：部分 C4 `dut_output` 字段是聚合器给出的答案，不是 DUT 输出

[聚合器](../../../hardware/coral_nexus/scripts/w3_aggregate_manifests.py#L85)读取真实 HBM 单元，但把单元 `fflags` 写成常量 `5/1/4`；又以终态 BF16 的判别结果反推 FP32 accumulator bits。[区域部分](../../../hardware/coral_nexus/scripts/w3_aggregate_manifests.py#L147)对四项直接生成 `passed: true`，尾块与双 Context 均用 `reference`、每次只建一个 Context。这不等于独立观测了每单元 flags、中间 FP32 或真实尾块策略；验证驱动所见的任务级双 ledger 与已核对的 HBM 输出仍有效。

**关闭条件：**把实测输出、oracle 预期和间接推断分栏。能从真实 `VME_RESULT`、退休 delta 或事件记录读取的按身份读取；没有观测就不生成 DUT 字段。需要尾块策略和双 owner 的检查应消费实际封印表与真实记录。仅改变实测 delta 或可靠终态而不改 HBM 时，相应子项必须失败。

## 其他分级意见

- **R6 · P2｜证据与当前输入未完全绑定。** 正式 manifest 所钉矩阵 SHA 为 `0e15ad0a…`，当前文件为 `a40ebab6…`；恶意数值场景正式 run 所钉为 `0b93f7a5…`，当前为 `1262f7f5…`。矩阵中的场景/子例集合一致，新场景实跑字节也一致，但不能仅凭这两点断言旧输入只有格式变化。[逐场景比对](../../../out/coral_nexus/C053/reviewer-O2oIJn/windows.log)。[checker](../../../hardware/coral_nexus/verification/checkers/g3_region_terminal.py#L303)读取矩阵时未比对声明摘要。**关闭条件：**归档确切输入，强制核验矩阵和 run 的场景摘要；新 attempt 显式绑定现版本，摘要漂移单独拒绝。
- **R7 · P2｜偏差编号错配。** [生成报告](../../../hardware/coral_nexus/scripts/w3_run_negatives_and_mutations.py#L429)把 KD-02/03/04 写成双 ledger、sticky jamming、NaN/次正规数；[正式注册表](../../../hardware/coral_nexus/verification/oracle/known_oracle_deviation.md#L18)分别是 mask-before-classification、逐指令退休 flags/vxsat delta、Nexus 私有 CSR。现有数值用例可以保留，不能以它们宣称另外三条 KD 均有当前场景证据。**关闭条件：**按注册表逐项映射场景、实测或历史证据；未覆盖的明确列出，不重定义编号。
- **R8 · P2｜定向回归未区分所有已要求的取消边界。** [V9/V10/V11](../../../hardware/coral_nexus/rtl/memory/tb/tb_vec_dbus_bridge.sv#L667)分别覆盖发 bank 前取消、首个 compound 后关 **issue gate**、sticky cancel 下的握手与 peer 读写。V10 的关 gate 不是在同一位置注入 `CANCEL_TASK`。新 Scala 用例覆盖的是两个 Context 的 ROB 尾分支差异。**关闭条件：**在实际 vector cancel 接线下，对首 compound 已发、cancel 与完成同拍补定向验证；检查已接受访问的终态数、实际字节及 peer 进展。此项是覆盖边界，不据此断言已发生数据损坏。
  标量路径另有一个须区分的边界：[top](../../../hardware/coral_nexus/rtl/top/coral_tile_scalar_top.sv#L1650)对 bridge 保持取消电平，但给 LSU 的只是上升沿快照；[LSU ingress](../../../hardware/coral_nexus/rtl/memory/lsu_mslot.sv#L669)在下一拍可重新握手，合法新记录进入 `S_REG` 并[清除 cancelled 标志](../../../hardware/coral_nexus/rtl/memory/lsu_mslot.sv#L1373)。应定向保持同代标量 store 的 valid 跨取消沿、在 bank 尚未接受时释放背压，核对是无副作用隔离，还是有证据的已接受写排水；同时验证 peer 的字节。现有 oneTile 运行并未证明该竞争时序实际发生，不将其写成已实测的取消后误写。
- **R9 · P2｜负例的配对范围不足。** [静态负例生成器](../../../hardware/coral_nexus/scripts/w3_run_negatives_and_mutations.py#L50)对同一个 `matmul_kblock` 做五种变更；这证明五项拒收，不是每个适用合法模板都有缺声明/缺恢复的对应负例。**关闭条件：**矩阵登记正例到负例、变体、预期拒绝层和原因；区分静态拒收、安装前故障、已进入区域的协议故障。RVV 无 VME 声明的行说明不适用，不凑数。
- **R10 · P3｜`trigger_edge` 不是 DUT 边沿。** [驱动](../../../pipeline_validator/cosim/native_vme_w3.py#L666)填的是 trace record `seq`。本次字段为 248，匹配同 PC/指令的首个退休边沿是 **1576**，CANCEL_TASK 握手边沿是 **1577**。[原始核对](../../../out/coral_nexus/C053/reviewer-O2oIJn/direct-observations.log)。**关闭条件：**分别记录 Group cycle、record seq 与 DUT edge ordinal，避免把 248 用作延迟测量起点。

## 交接与重验

保留 36 个正例、两个恶意数值 HBM 见证和成功排空的事实。先修 R1–R5，特别是首故归因、可靠区域终态探针、G3 清单必需性；再在新 attempt 上重跑同库正负对照。若 RTL 或 probe 接口改变，重建库并重验 oneTile；若仅修 checker，可先用原始封窗复判，但缺的观测不可由 Python 补造。完成前 C054 可准备工具，不得消费此次汇总宣称 G3 通过。
