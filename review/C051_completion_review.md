# C051 完成度评审：有界 recurrence 与 scan

> 本文是 `attempt-001` 的初审记录。最新结论见 [attempt-002 修复复审](C051_attempt_002_rereview.md)：原 R1–R6 已关闭，当前四个内核可交接。

**卡片结论：四个交付内核通过；评审结论：请求修改验收工具。** 当前工作树相对 `e3a0aac` 尚未提交。按 [C051 卡片](../design/coral_nexus_tile/execution/G3_compute.md#c051)，两族的方程、初值、步数和状态窗口、打包、输出与 flags 对拍、精确 scan 正例及纯搬运拒收均有证据。可以保留这四个固定包的 `VERIFIED_NOT_COMMITTED`。C052/C053 不应仅凭 case 名称判定变体齐备（R1），也不应仅凭静态 FP 计数判定新包实际执行了状态更新（R2）。两项均属验收工具问题，不是本次四个内核算错。

审查对象是当前工作树及 [attempt-001 正式收据](../out/coral_nexus/C051/attempt-001/acceptance/receipt.json)；新证据在 [reviewer-duA015](../out/coral_nexus/C051/reviewer-duA015/)，未改写正式 attempt。评级：**P0** 已证实的关键交付错误；**P1** 可使必要验收项缺失仍报通过，阻塞依赖该结论的交接；**P2** 有实质影响的工具正确性或回归覆盖问题；**P3** 不影响当前固定样本的适用范围或可复核性问题。

## 完成度与验证边界

| 交付项                       | 判定                   | 本次依据                                                                                                                                                                                                                                                                                                                                                                                |
| ---------------------------- | ---------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 两族、四变体、双槽封包       | 通过                   | 对四份 binding 分别重跑 `cn package`。八个槽的 `image.elf` 和 `package.json` 均与正式产物逐字节相同；另将 C050 基线的 52 个历史槽包与当前发布包逐字节比较，无差异。[重建记录](../out/coral_nexus/C051/reviewer-duA015/rebuild-summary.log)                                                                                                                                              |
| oneTile 数值、flags 与写边界 | 通过（A 槽实跑）       | 用当前物化树对应的 C2 库重跑四例；各例 `output.bin`、`retirements.jsonl`、`report.json` 均与正式 run 逐字节相同。四例 store guard 均为 `verified`，无未闭合项、残留工作或 fault。B 槽只核了构建产物，不宣称本次运行过。[本次 RTL 收据](../out/coral_nexus/C051/reviewer-duA015/rtl/cs1_manifest.json)                                                                                   |
| 独立方程检查、逐步计数       | 四个实物通过           | 从场景中完整列出的 BF16 输入直接取数，不用项目的数值 oracle：以系统 `fmaf` 重算 FP32 状态、按 ties-to-even 收窄。共 624 字节与 RTL 一致；另用有理数验证 `scan_prefix` 的 128 个状态单元全部精确。按退休顺序以每次输出 store 为界，四例共 48 步，每步均为一次 FMA 或加法、一次收窄。产品审计本身只验总数，见 R2。[独立对拍记录](../out/coral_nexus/C051/reviewer-duA015/independent.log) |
| T-56 与负例                  | 卡片指定负例有证       | 重跑 `test_w5_recurrence.py`：**17 passed**，涵盖受控循环、非法控制流、纯 KV 搬运、缺字段及越界；针对改动的 mypy 通过。真实汇编负例另有原始收据，其复核边界见 R6。[pytest](../out/coral_nexus/C051/reviewer-duA015/pytest.log) · [mypy](../out/coral_nexus/C051/reviewer-duA015/mypy.log)                                                                                               |
| 来源与跨卡回归               | 摘要吻合；大套件未重跑 | 本次重新物化的 RTL 树、库、正式收据及归档摘要与卡片记录一致。[来源核对](../out/coral_nexus/C051/reviewer-duA015/provenance.log)。原收据：G1 8/8、contracts 1496、W7 309、W5 368；C048/C049/C050 分别 8/12/6 例及双 Context matmul 三种模式通过。这些是原运行记录，不计作本次重跑。                                                                                                      |

## 分级评审意见

### R1 · P1：case 名称没有绑定到实际运行的变体

[场景校验](../hardware/coral_nexus/verification/oracle/recurrence_scenarios.py#L810)检查四个名称唯一且齐全；另[按 family 和 variant 检查 kernel 与包目录](../hardware/coral_nexus/verification/oracle/recurrence_scenarios.py#L845)，却没有检查两组身份之间的对应。独立诊断场景保留名称 `recurrence_kv_tail`，其余内容取自 full。真实 `cn cosim` 以该 tail 名称 **PASS**，manifest 实际指向 full 包，输出 **128 B**，而正式 tail 应为 **80 B**。因此复制 case 时可以漏跑 tail 而不被识别。正式四例已逐包核对，未发生此问题。[诊断结果](../out/coral_nexus/C051/reviewer-duA015/name-result.log) · [错标 case 的实跑 manifest](../out/coral_nexus/C051/reviewer-duA015/diagnostic-name/recurrence_kv_tail/manifest.json)

**验收修正：**校验 `name` 与 `(family, variant, kernel, package_dir)` 的规范对应；增加“名称正确、内容重复 full”的负例，要求在加载 RTL 库前给出身份不匹配原因，不写成功收据。

### R2 · P1：静态 FP 总数未限定可达范围；退休总数也不是逐步证明

**静态总数的可达性。** [v13 合同](../hardware/coral_nexus/protocol/w5_package.contract.yaml#L468)要求由受控循环证明实际执行次数。[构建器](../hardware/coral_nexus/scripts/lib/rvv_kernel_build.py#L650)与[只读 Loader](../pipeline_validator/package/seal.py#L574)将整个可执行段交给同一个审计器；[计数器](../pipeline_validator/package/instruction_coverage.py#L298)遍历段内所有指令，遇到 `TASK_RET` 不停止。[helper 校验](../pipeline_validator/package/instruction_coverage.py#L159)比较 CSR 与操作数的顺序，不检查最后一个 helper 是否也是最后一条可执行指令。按 [binding 的终止语义](../hardware/coral_nexus/kernels/bindings/recurrence_kv.yaml#L140)，`TASK_RET` 后不再发射新指令。因此尾部不可达的 FP 指令也会贡献静态总数，`effective_forms` 不能单独证明这些操作执行过。这是审计代码的缺口，不是实测的 RTL 误执行。

**退休总数的粒度。** [运行时审计](../pipeline_validator/cosim/native_rvv.py#L402)只统计真实退休的指令，没有上述不可达代码问题；但它仍只比较 `总数 == T × 每步要求`，不能区分相邻两步各一次和一次为零、另一次为两次。

**现有交付物的边界。** 重新解析四个内核的 A/B 共八个 ELF：入口均等于 text 起点，唯一 `TASK_RET` 均为最后一条指令；四次 A 槽实跑的末条退休 PC 也与其吻合。[逐包核对](../out/coral_nexus/C051/reviewer-duA015/terminal-boundaries.log)。本次按输出 store 切分的 48 步均正确，不撤销正式 PASS。

**验收修正：**全段仍作指令白名单检查；动态次数只对从真实 `e_entry` 可达、到 `TASK_RET` 为止的指令累计。为当前单入口模板，也可明确拒绝终止后的可执行尾段。增加“终止后指令不能补足 FP 次数”的负例，要求构建和 Loader 均拒绝计数不足；运行时另按输出步核验状态更新与收窄，或将报告明确标作“退休总数”。

### R3 · P2：受控循环审计误拒未被前一循环修改的常量

[常量传播](../pipeline_validator/package/instruction_coverage.py#L218)在循环头和 `bne` 处清空全部寄存器事实。[只读 Loader](../pipeline_validator/package/seal.py#L585)对所有 RVV 包执行这个审计，不限于 C051。用两个互不嵌套、分别固定执行 2 次和 3 次的循环实测：两个计数器先初始化，且第一循环完全不写第二个计数器时，第二循环被判为 `UNCONTROLLED_CONTROL_FLOW`；仅将第二个初始化移到两循环之间，审计即给出 `[2, 3]`。两种文本都只有六条已覆盖指令。当前 52 个历史槽包没有受影响，不能据此排除对其他合法 RVV 模板的误拒。[对照结果](../out/coral_nexus/C051/reviewer-duA015/loop-proof.log)

**验收修正：**在可证明的循环出口保留未被循环体写过的常量；以这对等价布局作为正例，保留未知计数器和循环内改写计数器的拒绝用例。

### R4 · P2：跨族负例单测不能区分 schema 拒绝与缺库拒绝

[四组负例](../pipeline_validator/tests/test_w5_recurrence.py#L493)均不传库，只断言退出码 3 且无 manifest。[驱动](../pipeline_validator/cosim/native_rvv.py#L525)先查 schema，随后缺库也以相同方式退出。本次用**正确配对**的 wrapper 且不传库，两个断言同样成立，实际原因为 `pass --library`。因此即使 schema 检查意外消失，这个单测也不能检出。现有生产路径确实检查了 schema，正式错配探针也记录了正确原因；问题在永久回归测试，不在该次拒绝。[对照日志](../out/coral_nexus/C051/reviewer-duA015/no-library.log) · [正式错配收据](../out/coral_nexus/C051/attempt-001/probes/wrong_family_receipt.json)

**验收修正：**逐组额外断言拒绝原因明确指出实际与期望 schema；保留正确配对对照，验证其能够越过 schema 检查。

### R5 · P3：数学检查将固定测试向量的特征当作通用不变量

[数学检查](../hardware/coral_nexus/verification/oracle/recurrence_scenarios.py#L633)要求所有 full scan 零误差、所有输出均不得等于 `X`。两个域内对照均满足封印方程及前向误差界，却被拒绝：`α=0` 时正确的 recurrence 就是 `Y=X`；full scan 的前两步取 `1`、`1/256` 时，精确和 `257/256` 正确收窄到 BF16 的 `1`。这不是已发布样本或 RTL 的数值缺陷，仅限制复用该 oracle 验证其他合法数据。[数值对照](../out/coral_nexus/C051/reviewer-duA015/oracle-review.log)

**验收修正：**将“精确零误差”和“必须与搬运可区分”绑定到指定验收向量；一般输入按封印方程、ISA 位级结果和前向界判定。

### R6 · P3：真实汇编的 KV 搬运负例缺少可独立重放的归档材料

[正式负例收据](../out/coral_nexus/C051/attempt-001/negatives/negative_receipt.json#L4)记录了预期拒绝码及 `vfmacc.vv` 计数为零，但该条不含汇编源、ELF 摘要或执行命令；正式归档的 `negatives/` 只有这份 JSON。[仓库单测](../pipeline_validator/tests/test_w5_recurrence.py#L429)可复跑并确实验证拒绝，但 Loader 输入是测试构造的最小 ELF，不是对归档中同一份 clang/ld 产物的重放。区分这两种证据，不否定纯搬运被拒的结论。

**验收修正：**下次出收据时一并保留负例源或可重建入口、编译链接命令、ELF 摘要，以及构建审计和 Loader 各自的实际拒绝码。

## 交接

保留 `attempt-001` 为本次四个已核实包的证据，不把诊断用的错标 PASS 混入正式统计。对后续新包，解除交接限制须有两个负例：错标变体在启动前被拒（R1），终止后的指令不能补足任何缺失的 FP 更新（R2）；正确四例仍应通过。四次正式重放的[退休点 Perfetto 轨迹及逐包反汇编](../out/coral_nexus/C051/reviewer-duA015/derived/)已落盘；3,120 个退休点可解析，横轴是各自冷启动的 DUT 边沿，不表示四个 kernel 并行执行。
