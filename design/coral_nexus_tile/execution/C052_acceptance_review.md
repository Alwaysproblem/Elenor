# C052 验收评审：内核通过，资源表与变体映射需修正

**判定：部分通过，暂不签发 C053/C054 正式交接。** [C052 卡片](G3_compute.md#c052)要求同时证明资源、源节点映射和族闭合。31 个当前内核的实跑与 62 个槽包的可复现性通过；但 6 个内核的逐核 Frame 预留值与生产准入口径不符，且 full/tail 映射错标时集合检查仍会通过。两者都是 C052 的交付内容，不是后续优化。保留原有 kernel PASS，不把它推广为整卡 PASS。本评审不更改实现、正式收据或 G3 的排期。

基线：`e3a0aac` 加当前工作树；C051 与 C052 尚未单独提交。[正式 attempt-001 收据](../../../out/coral_nexus/C052/attempt-001/acceptance/receipt.json)与[独立复核目录](../../../out/coral_nexus/C052/reviewer-1DTULX/)分开。评级：**P1** 阻塞本卡相应交接；**P2** 影响验证工具或其使用范围；**P3** 证据表述问题。

## 通过的验收项

| 项目                 | 本次核验结果                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| -------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 全集封包与重载       | 定向运行 `test_w5_library_closure.py`，**12 passed**，包含真实 `cn package` 全集构建、Loader 重载、重封印、容量与映射负例、同 ID/version 不同 hash 的拒收。新构建的 62 份 ELF、`package.json`、`compiled_program.json` 分别与正式发布逐字节相同；两份全库报告也能原样重建。可复现不等于报告值正确，见 R1。[pytest](../../../out/coral_nexus/C052/reviewer-1DTULX/pytest.log) · [交叉核对](../../../out/coral_nexus/C052/reviewer-1DTULX/crosscheck.log) |
| 当前映像与可执行证据 | 按包哈希、ELF 哈希、slot 和 RTL 库哈希关联运行记录，并校验运行封印、报告及退休流摘要。**15 个计算族 × full/tail，另加 1 个 scalar 基础内核**全部有记录：30 次计算核运行共 4,040 个实际输出字节与各自期望摘要相同；scalar A/B 各有 36 条退休记录、输出命中 golden。总计 **31 个内核、32 次运行**，不宣称 62 个槽均上过 RTL。                                                                                                                             |
| 独立 RTL 抽跑        | 直接使用本次重建的包，分别运行 VME `qk_transpose/A`、RVV `scan_prefix_tail/A`、scalar `scalar_ctl_v1/B`，均 PASS；三份报告和退休流与正式 run 逐字节相同，两个计算核的输出文件也一致。[重放结果](../../../out/coral_nexus/C052/reviewer-1DTULX/replay.log) · [退休轨迹及反汇编](../../../out/coral_nexus/C052/reviewer-1DTULX/derived/)                                                                                                                  |
| 容量与来源           | 独立读 ELF 可执行段与 A/B 编译布局：最大 text **1,412 B/槽**，最坏双槽 **2,824 / 8,192 B ITCM**；最大 Frame scratch **2,048 B**、最大编译预留 **5,120 B/Context**。按卡片的保守单 bank 算法，全库峰值仍为 **10,240 / 63,488 B**；这不是每个内核的预留值。新鲜物化树与正式库构建清单匹配，集合、v13 封印、收据与归档摘要已核对。[来源记录](../../../out/coral_nexus/C052/reviewer-1DTULX/freshness.log)                                                  |
| 验证边界             | 正式 [W5 日志](../../../out/coral_nexus/C052/attempt-001/unit/pytest.log)为 **386 passed**，原始 [G1 报告](../../../out/coral_nexus/C052/attempt-001/g1_final/g1_gate_report.json)为 **8/8**。本次重跑的是 C052 定向测试、代表性 RTL 用例及[相关 mypy 检查](../../../out/coral_nexus/C052/reviewer-1DTULX/mypy.log)，未重跑整个 W5/G1。gather/scatter 属于 C055/C056，不作为 C052 缺族。                                                                |

## 分级意见

### R1 · P1：6 个内核低报实际 Frame 预留，每个 Context 少 1,024 B

[资源重测](../../../hardware/coral_nexus/scripts/lib/library_closure.py#L374)取最后一个 buffer 的逻辑结束地址，再按最小 stripe round 向上取整。这个值是容纳现有 buffer 的最小空间，不一定等于编译合同预留。生产 [TASK_COMMIT](../../../pipeline_validator/cosim/admission.py#L489)实际发送的是 `layout.reserved_bytes`。

| 受影响内核                                                 | 逻辑结束地址（B） | 映射中预留（B/Context） | 编译预留（B/Context） |
| ---------------------------------------------------------- | ----------------: | ----------------------: | --------------------: |
| softmax、softmax_tail、softmax_online、softmax_online_tail |             2,944 |                   3,072 |                 4,096 |
| scan_prefix、scan_prefix_tail                              |             2,592 |                   3,072 |                 4,096 |

A/B 均如此，共 **12 个槽项**。例见 [softmax 的权威映射](../../../hardware/coral_nexus/kernels/bindings/cs1_reference.yaml#L940)及[逐槽实测差异](../../../out/coral_nexus/C052/reviewer-1DTULX/crosscheck.log)。按两个 Context 计，这些内核的保守容量需求应是 8,192 B，不是 6,144 B。全库峰值由其他内核决定，仍未超限；未观察到 RTL 越界或数值错误。

**修正与验收：**分列逻辑活跃范围和编译预留。预留从每个槽的 sealed `tile_program.layout.reserved_bytes` 读取，与 `per_bank_bytes`、资源合同和发布的 freeze 口径逐项核对。保留当前“预留大于最小对齐空间”的正例，并要求旧的 3,072 B 映射被拒绝；不要缩小编译合同来适配报告。

### R2 · P1：full/tail 证明依赖同一份声明，标签互换仍报全族闭合

[集合预检](../../../hardware/coral_nexus/scripts/lib/vme_kernel_build.py#L123)检查每个族有 full/tail 且注册 ID 集齐，但没有将变体标签与该 ID 的实际变体绑定；[生成映射](../../../hardware/coral_nexus/scripts/lib/library_closure.py#L614)直接沿用集合行的 `variant`。在隔离的集合副本中，只对调 scan 两行及其映射的变体标签，不改 binding 或 ELF。真实 `cn package` **退出 0**，输出 `K-RVV-SCAN → tail`、`K-RVV-SCAN-TAIL → full`；两个真实包的输入形状却分别为 `[16,8]`、`[16,5]`。[诊断结果](../../../out/coral_nexus/C052/reviewer-1DTULX/static-review.log)。正式集合的两个标签是正确的；缺陷在于验收器不能识别反例。

**修正与验收：**用独立的注册身份或已校验的逐 kernel 变体合同建立 `(family, variant, kernel_id)` 一一对应，再比对集合行、源映射和 A/B 实物。永久负例应检查上述互换被明确拒绝，且不发布集合。

### R3 · P2：传给 CLI 的集合不一定是子构建实际采用的源码清单

[集合构建](../../../hardware/coral_nexus/scripts/lib/package_build.py#L191)只把 `binding_path` 传给子构建；[RVV 子构建](../../../hardware/coral_nexus/scripts/lib/rvv_kernel_build.py#L70)重新到仓库默认集合查源码。隔离副本中将 `scan_prefix` 的 `source` 改成不存在的文件，仅改这一项，`cn package --binding <副本>` 仍退出 0，使用默认源码成功产出包。[退出结果](../../../out/coral_nexus/C052/reviewer-1DTULX/source-path/exit.log)。这与“传入集合是唯一路径入口”的语义不符，不表示本次正式包来自错误源码。

**修正与验收：**子构建消费预检已解析的同一行；如果只支持仓库固定入口，就在入口明确拒绝其他集合，而非混用两份清单。缺失 `source` 的正当失败应在编译前发生。

### R4 · P2：全库审计仅凭不写 SP/RA，不能独立证明零 stack/spill

[ELF 资源扫描](../../../hardware/coral_nexus/scripts/lib/library_closure.py#L313)统计 `jal/jalr` 和写入 SP/RA 的指令，然后将 `stack_bytes`、`spill_bytes` 固定报零；以内存基址读取 SP 不要求写 SP。因而这项扫描对新模板的证明弱于报告名称所示。[既有 scalar 审计](../../../hardware/coral_nexus/scripts/lib/scalar_kernel_build.py#L977)已经区分寄存器读写。没有证据表明当前内核实际使用了未声明的栈；本次已解码反汇编中也未发现显式 SP/RA 操作数。

**修正与验收：**对支持的指令形式复用有操作数语义的检查，或引用受控模板已有的独立上界证明；无法证明时报告 `STACK_BOUND_UNPROVEN`，不要从“无函数调用”直接推导“无 spill”。

### R5 · P3：正式收据的 G1 计数与超容负例表述需对齐原始证据

[汇总收据](../../../out/coral_nexus/C052/attempt-001/acceptance/receipt.json#L229)写 `checks: 0, pass: true`；原始 G1 报告有 8 项且全部为真。另据[容量负例](../../../out/coral_nexus/C052/attempt-001/negatives/negative_receipt.json#L16)，4,400 B 的是可重定位目标文件的 `.text`，超 4,096 B 后在链接前被拒，`elf`、`elf_sha256` 均为空；不能写成已生成超限的**链接后可执行映像**。提前拒收本身是正确的。

**修正与验收：**新 attempt 的汇总从原始 G1 检查列表计算通过数，同时记录超容负例实际拒绝的阶段、目标文件和摘要；保留旧收据，不覆盖历史。

## 交接条件

C053 可以沿用这批已经过数值对拍的固定包开展不依赖争议字段的工作，但 C053/C054 不应把当前 `cs1_reference.yaml` 作为**已验收的逐核资源与变体权威表**。R1、R2 修正后，以新 attempt 重建与重载全集、核对 62 槽的实际预留、证明错标拒收，再更新交接结论。只要证明 ELF 与控制面仍与本次实跑一致，既有 RTL 证据不因改正报告而自动失效；发生内容变化的包按受影响范围重跑。
