# Coral Nexus 单 Tile CU：T002 R5 矩阵输入来源与原始需求符合性评审

**结论：原始需求没有规定 Matmul 的 A/B 必须来自 L2。当前 `cu_frame` 正式路径确实有这项限制。** R5 已能证明纯矩阵结果和部分融合结果可以发布，但还不能把同一 Task 在本地算出的值作为下一条矩阵链的合法输入。即使不再要求 RVV 硬件扩容，现有证据仍不足以签收整份 CU 需求。

- 评审日期：2026-12-18。基线：`coral-nexus-multi-vme`，`0715fa751e00e9b3fa1f10475a975257e76cc6a0`。范围：一个物理 Tile、两个 Context；N 指矩阵执行单元（VME）数量，不是 Tile 数。
- 需求依据：[SpecKit 入口](../design/coral_nexus_compute_utilization/spec.md#L1-L11)指定的[单 Tile 有效算力需求正文](../design/coral_nexus_tile/Coral_Nexus_Tile_Compute_Utilization_Requirements.md)，以及它保留的[原 Tile 矩阵约束](../Coral_NPU_to_Nexus_Tile_Requirements_v0.1.md#L591-L645)。[路线 A 登记](../hardware/coral_nexus/verification/matrix/cu_prereg_abc_facts_v1.yaml#L19-L25)引用同一需求版本。
- 范围裁决：[路线 A 的四项交付](../design/coral_nexus_compute_utilization/tasks.md#L171-L178)是 A/B/C 功能与测量事实，不是 R5 全能力验收。RVV 硬件优化和 D 变体已停止，原版 RVV 验证与 profile 继续。本文不要求重启 D，不修改冻结合同、任务状态或历史收据。
- 方法：静态核对源码、协议、检查器和现存收据，按库摘要匹配功能行、按实例实做工作量重分组。未重新构建 RTL、采集 cosim、执行 pytest 或重放 LeanHardware。`out/` 链接指向本地证据；历史卡仅证明其各自封存的配置和运行。P1 表示影响能力声明或验收的缺口，P2 表示有实测依据、仍需权衡的优化项。

## 1. L2 是外部数据边界，不是所有矩阵操作数的必经点

[CU-01/02](../design/coral_nexus_tile/Coral_Nexus_Tile_Compute_Utilization_Requirements.md#L18-L24)允许 UCE 在授权的 L1 Frame 内编排局部数据，组合受支持的标量、RVV、VME、访存和同步操作。[CU-05](../design/coral_nexus_tile/Coral_Nexus_Tile_Compute_Utilization_Requirements.md#L46-L50)规定由谁提交 L2 与 L1 之间的搬运，明确将其与寄存器访问 L1 区分。原 [MAT-10](../Coral_NPU_to_Nexus_Tile_Requirements_v0.1.md#L631)要求跨区域结果显式写回 L1、下一区域重新 seed，不能读取未声明的矩阵状态残留；它没有要求绕行 L2。

### 1.1 合同、程序证明和硬件分别限制了什么

[T002 R5 签批](../hardware/coral_nexus/verification/contracts/cu_t002_signoff.v5.json#L12-L34)只覆盖接口容量、操作语义及兼容性。R5 是修订号，对应 `cn_cu_setup_policy/v3` 和 `cn_cu_exec/v3`，不是执行或性能授权。[策略的 source 字段](../hardware/coral_nexus/protocol/cu_program_policy_v3.yaml#L207-L252)选择 `vrf`（向量寄存器文件）或 `preload`（由 L1 读响应写入操作数组）。它回答“MAC 从哪里取数”，没有为任意本地生产者授予输入资格。

| 层级           | 实际规则                                                                                          | 源码                                                                                                                                                               |
| -------------- | ------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| 正式封包与加载 | 逐槽从链接后的 ELF 重建进展证明。构建器和 Loader 都会执行来源检查，不是改 YAML 就能放行           | [W5](../hardware/coral_nexus/scripts/lib/cu_kernel_build.py#L292-L314)、[Loader 复算](../pipeline_validator/package/cu_frame.py#L423-L444)                         |
| 来源标记       | 入站 `l2_to_frame` MOVE 匹配 WAIT 后才向 Frame 安装 `Value("input")`，记录 binding、偏移和版本    | [入站完成](../pipeline_validator/package/cu_progress.py#L1256-L1261)、[来源坐标](../pipeline_validator/package/cu_values.py#L119-L126)                             |
| `vrf`          | 要求 BF16、有效 lane 数及 `input` 标签；按首个 A/B 来源检查其后各 K 行连续递增                    | [读操作数](../pipeline_validator/package/cu_progress.py#L839-L853)、[MAC 路径](../pipeline_validator/package/cu_progress.py#L1541-L1568)                           |
| 本地生成值     | RVV 算术、普通收窄和普通写回产生 `data`；矩阵 drain 写出 `C`。从 Frame 重读不会把它们变成 `input` | [load/store](../pipeline_validator/package/cu_progress.py#L929-L1013)、[算术与收窄](../pipeline_validator/package/cu_progress.py#L1590-L1629)                      |
| `preload` 软件 | 每个读请求按 PC、行、步长和代次定位消费者，必须找到覆盖实际字节的存活入站 MOVE                    | [SliceProof](../pipeline_validator/package/cu_operand.py#L311-L353)、[标签检查](../pipeline_validator/package/cu_progress.py#L939-L951)                            |
| `preload` RTL  | 真实读请求必须唯一命中 MOVE 锁、已消费对应完成事件且行和代次匹配；否则预装请求报错                | [输入锁分配](../hardware/coral_nexus/rtl/memory/cu_operand_ingress.sv#L482-L489)、[读请求归属](../hardware/coral_nexus/rtl/memory/cu_operand_ingress.sv#L605-L640) |

限制的由来可以追到 `694676e`（T003 已要求 loaded input）。`ed9fcb6`（T026）改进了**输出**值证明；`9350405`（T027）加强 VRF 输入的 L2 来源与 K 次序检查；`f0865c9`（T029）加入显式预装来源与分片证明。[R5 方案第六章](../design/coral_nexus_compute_utilization/W7_Perf_v2_and_T002_R5_Proposal.md#L219-L229)把 RVV 预处理后送 VME、Matmul → RVV → Matmul、FP32 寄存器直连列为另验项。

现有证明以完成的 MOVE 作为输入已初始化、范围合法和读者可追踪的依据。这能保护已有程序，但把“已证明可消费”缩窄成了“从外部搬入”。**这属于当前实现和验收范围的选择，不是 VME 数学运算的物理要求。**

### 1.2 两个容易误解的结论

1. **纯 Matmul 的“直接输出”只省去恒等后处理，不绕过 Frame。** [纯矩阵程序](../hardware/coral_nexus/kernels/library/cu/cu_matmul_pure_v3.S#L7-L22)用 `CU_CLOSE` 把累加结果逐行从 AM 读到 VRF，按 RNE（最近偶数舍入）收窄成 BF16，写入 Frame 偏移 2048 的 Y。END 和链 WAIT 之后，[索引 4 的出站 MOVE](../hardware/coral_nexus/kernels/bindings/cu_matmul_pure_v3.yaml#L65-L74)才由 MFE 把 512 B 搬到 L2。见[读出宏](../hardware/coral_nexus/kernels/library/cu/cu_multi.inc#L51-L68)、[收尾宏](../hardware/coral_nexus/kernels/library/cu/cu_fuse.inc#L133-L138)。
2. **同一 CU Task 不能把中间 Y 写出 L2 再读回作为通用绕路。** 尽管策略层可描述 `rw`，当前正式包要求[外部输入只读、输出只写、BF16 且不别名](../pipeline_validator/package/cu_frame.py#L122-L132)，[每条 MOVE 方向和双端范围](../pipeline_validator/package/cu_frame.py#L282-L324)必须与已编译的描述符相符。Frame 内 C/Y 原地覆盖不等于把外部 Y 改成可读输入。W7 中 [A 非融合对照](../hardware/coral_nexus/verification/contracts/cu_perf_observation_contract_v2.yaml#L172-L182)靠不同 Task 交接真实 C，不能算同 Task 融合。

| Kernel 组合                            | 当前正式路径的能力边界                                                             |
| -------------------------------------- | ---------------------------------------------------------------------------------- |
| 纯 Matmul                              | 支持，`Y = narrow_rne(chain_acc)`，不必执行恒等算术                                |
| Matmul → RVV ReLU                      | 支持原地或异址；先在 Frame 形成 C16，链 END 和 WAIT 后再读 C16，只把最终 Y 搬到 L2 |
| 独立 RVV 仿射                          | 支持，`2X+1` 与 `2X+2` 已用相同输入区分结果                                        |
| 多条 Matmul 链共享 A                   | 支持一次搬入、多个只读消费者，不需要每链或每片都重搬 A                             |
| RVV → Matmul                           | 本地算出的 A/B 不是 `input`，即使写回 Frame 再读也不满足来源约束                   |
| Matmul → Matmul、Matmul → RVV → Matmul | 不支持把前一链的本地结果直接作为后一链操作数；还受最终输出认领规则限制             |
| 任意组合或 FP32 累加器直连             | 未获通用授权。不得跳过中间舍入、改变 flags 或把未结清的 AM 当作普通寄存器          |

**修订目标：** 分离“值由谁生产”和“通过哪条路径消费”。允许通过证明的本地值参与后续运算，不是删除 `CU_MATRIX_INPUT` 或把所有 `data` 改标成 `input`。

## 2. CU-01 至 CU-08 逐项裁决

| 需求  | 裁决             | 实现边界与优先级                                                                                  |
| ----- | ---------------- | ------------------------------------------------------------------------------------------------- |
| CU-01 | 部分满足         | 受检偏移、scratch、有限复用已有证据；数据驱动的执行次序和 Frame 自由度仍有限。P1-01               |
| CU-02 | 部分满足         | 有正式 ELF、自定义输入和多种最终值，矩阵输入来源、多链组合及部分扩宽指令仍受限。P1-02             |
| CU-03 | 核心功能定向满足 | 配额、整组授予、独立路由和返回已有证据；链级无关工作仍可能互挡。P1-05、P2-01                      |
| CU-04 | 部分满足         | 多实例路径有同实例 MAC 与旧 AM 读出共同拍；N=1 路径和多实例同时兑现不能由容量声明代签。P1-04      |
| CU-05 | 定向满足         | UCE 可先进入再发双向 MOVE，权限、代次及停顿恢复有正反例；旧 mover 另行保留                        |
| CU-06 | 部分满足         | 旧版独立三块流水和 R5 长 K 分片分别成立，不能合并为 R5 三块流水已通过。P1-03、P1-05               |
| CU-07 | 原目标挂起       | 原版 RVV 有效工作与融合重叠可核对；软件优化不等于硬件扩容。本轮不以 D 作为阻塞项                  |
| CU-08 | 部分满足         | A/B/C 测量、对照和退化样本可复算；逐链停顿归因、全实例峰值、利用率与正式阈值未闭合。P1，见第 5 节 |

## 3. 需要修缮的设计问题与复验条件

### P1-01：Frame 授权范围与运行时编排能力不等价

[访问范围检查](../pipeline_validator/package/cu_progress.py#L189-L201)要求每次访问落在一个命名 region 内，[同一 PC](../pipeline_validator/package/cu_progress.py#L919-L926)不能跨 region。[输入转 scratch](../pipeline_validator/package/cu_lifetime.py#L31-L54)会清除旧定义，只接受能证明顺序的向量读写。现有[动态选择](../pipeline_validator/package/cu_selection.py#L18-L30)只接受一个选择来源和[一次选择驱动的入站 MOVE](../pipeline_validator/package/cu_selection.py#L78-L115)，选择的是输入字节，不是不同的工作顺序。控制流还受[有界倒计数循环](../pipeline_validator/package/cu_progress.py#L646-L675)约束。

另有容量限制：[封包器](../hardware/coral_nexus/scripts/lib/scalar_kernel_build.py#L489-L523)与 [Loader](../pipeline_validator/package/cu_frame.py#L423-L426)按 `context_count × reserved_bytes ≤ user_spm_per_bank` 拒绝超限。以 [N=3 的 C2 目标](../hardware/coral_nexus/configs/cu_c2_n3.yaml#L56-L58)为例，`63,488 / 2 = 31,744 B` 是单 Context 的保守 Frame 上界，不是整 Tile 的物理 L1 容量。该限制已写入[接口合同](../hardware/coral_nexus/protocol/cu_program_policy_v3.yaml#L115-L118)，不能只删一处判断。

**复验条件：** 用同一 ELF 和不同输入，让两个预先给定、独立的工作块以不同次序执行，核对真实访问、结果和事件。保留旧读未结清、跨代、未初始化、越界和未授权访问反例。若要提高可申请容量，先证明实际条带布局、每 bank 占用和双 Context 准入不会超额。

### P1-02：输出值证明没有覆盖矩阵输入和一般多链组合

[OutputProof](../pipeline_validator/package/cu_values.py#L54-L64)拒绝一个输出段混合不同矩阵链来源，并且[发布时](../pipeline_validator/package/cu_values.py#L249-L253)要求完成链集合与声明引用的链集合一致。`chain_acc` 是按链和 occurrence 标识的叶节点，不是带 A/B 子表达式的矩阵运算节点。单纯允许读取本地值，仍不能表达只供下一条矩阵链消费、不直接交付的第一条链。

另一个限制是[整数扩宽指令序列](../pipeline_validator/package/cu_progress.py#L57-L66)必须匹配[完整的 C→ReLU 条带](../pipeline_validator/package/cu_progress.py#L283-L315)。这是特定优化路径的限制，不代表所有 RVV 程序都只能做 ReLU。[用户输入入口](../pipeline_validator/cosim/cu_launch.py#L211-L281)确实不依赖固定算式名或 oracle；[无 oracle 时](../hardware/coral_nexus/verification/checkers/cu_regrade.py#L962-L975)只能得到执行事实，不能获得数值 PASS。

**建议与复验条件：** 先支持本地已结清的 BF16 值，明确生产指令或链次、owner、有效区间、行列布局、精度、舍入、最后读者和覆盖顺序，再分别处理 VRF 与 PRELOAD。对 `Matmul(RVV(X), B)`、`(A @ B) @ C`、`(A @ B) + (C @ D)` 和 Matmul → RVV → Matmul 给出合法示例；显式声明中间转换及布局，逐位对拍结果与分账 flags。错行、错链、旧代、跳过舍入、早读和未消费完覆盖必须被拒。每种算式不得新增后端分支或专用 RTL。FP32 直连另议。

### P1-03：按 K 片轮换不等于按独立输出块轮换

[R5 规则](../hardware/coral_nexus/protocol/cu_program_policy_v3.yaml#L393-L400)固定 `operand_group = slice_index % 2`。[静态检查](../pipeline_validator/package/cu_operand.py#L348-L377)以逻辑槽和组号标识占用；[实际 RTL](../hardware/coral_nexus/rtl/vme/cu_operand_store.sv#L344-L383)不允许另一条链覆盖仍存活的组。对同一实例、三条独立链、每条 `K=32` 且 `slice_k=32` 的构造：

| 独立输出 | 链内片号 | R5 当前组号 | 可实现交替的组号示例 |
| -------- | -------: | ----------- | -------------------- |
| C0       |        0 | G0          | G0                   |
| C1       |        0 | G0          | G1                   |
| C2       |        0 | G0          | G0                   |

C1 占用 G0 时，C2 无法选空闲的 G1。旧版 [cu_pipeline3](../hardware/coral_nexus/kernels/bindings/cu_pipeline3.yaml#L138-L147)能显式指定 `0 → 1 → 0`。这是对该单片构造的静态结论，不是断言所有 R5 调度都无法重叠。

[T031 收据](../out/coral_nexus/T031/slices-teMaT1/receipt.json)证明的是另一件事：[两条链共享一次 A 搬入](../hardware/coral_nexus/kernels/bindings/cu_dense_k256_pair_n3_v3.yaml#L42-L136)，各 8 片、128 个 TK2、65,536 个有效 MAC，各有 10 个相邻片装入与计算共同拍。串行对照为 0；完整冷窗反而从 26,498 增至 27,085 拍。其[检查器](../hardware/coral_nexus/verification/checkers/cu_pipeline_check.py#L1226-L1246)要求相邻片 L/M，不要求三个不同输出的 L/M/D。

**复验条件：** 解耦输出块、片号和组选择，保留单链 K 顺序、旧组末次消费及对应返回结清。用 R5 单独证明同一 owner、同一实例、同一 DUT 拍实际写入 C2 操作数（L）、计算 C1（M）、从旧 AM 交付 C0（D）。推迟末读、末消费、读出和回包，检查安全轮回；两个相邻拍只有两两交集时必须不通过。

### P1-04：N=1 的双 AM 声明和实际可编排能力不一致

[N=1 的目标](../hardware/coral_nexus/configs/cu_c2_n1.yaml#L22-L32)声明两份 AM 和两组输入；[R5 接口](../hardware/coral_nexus/protocol/cu_program_policy_v3.yaml#L465-L471)按 `(parent_pc, step, phase)` 唯一授权。但 [N=1 封包器](../hardware/coral_nexus/scripts/lib/cu_kernel_build.py#L66-L76)仅按 `step` 去重，同类步骤重复即拒绝；[策略校验器](../pipeline_validator/package/cu_policy_contract.py#L883-L887)则只拒绝同阶段、同类步骤的重叠窗口。

[N=1 构建](../hardware/coral_nexus/env/overlay/coralnpu/nexus/BUILD.bazel#L454-L466)不定义 `CN_CU_MULTI`。[发射端](../hardware/coral_nexus/rtl/top/cu_tile_issue.sv#L149-L161)只按逻辑槽索引链，[父指令](../hardware/coral_nexus/rtl/top/cu_tile_issue.sv#L474-L479)只取第一个链槽，[复评器](../hardware/coral_nexus/verification/checkers/cu_n1_check.py#L309-L321)也拒绝两条同时存活的链。不能凭 `banks: 2` 宣称该路径已交付同实例双链重叠。

**复验条件：** 明确旧 N=1 兼容基线与新 N=1 CU 目标的区别。CU-03 的配额例外不自动豁免 CU-04/06。新目标若主张支持，须让两个不重叠授权窗口中的同类步骤经 W5、Loader、实际 RTL 和复评器一致接受，证明同实例双 AM 计算与 drain 同拍、重用安全；歧义窗口仍应拒绝。

### P1-05：END 仍可能等待同 Context 的无关搬运

[在途账本](../hardware/coral_nexus/rtl/top/cu_move_ledger.sv#L73-L76)只将 `FLIGHT` 中的 MOVE 计入 `range_live_o`。但[发射端](../hardware/coral_nexus/rtl/top/cu_tile_issue.sv#L321-L326)按 Context 汇总所有在途 MOVE，`transfer_closed[c]` 要求引擎关闭、后端排空且没有任何在途 MOVE；[END 受理](../hardware/coral_nexus/rtl/top/cu_tile_issue.sv#L409-L410)直接依赖它。即使同一 Context 已发出的下一块预取与旧链范围不相交，该条件也未区分。这里不是说要等另一个 Context 的全部搬运，也不是已测得具体性能损失。

**复验条件：** 保持其余输入、指令及服务相同，分别延迟旧链相关写、不相交的下一块预取、另一个 Context 的搬运。相关义务必须挡住 END 或回收；无关工作不应延长旧链租约。按真实 bank、链、owner 和代次核对 END、W6 实存、匹配 WAIT、AM 复用和 Task 退休，不能无条件删除排空门。

### P2-01：Task 预算持有时间超过实际 VME 占用时间

[W1 准入](../pipeline_validator/cosim/admission.py#L847-L884)按 Task 预留容量，[W3](../hardware/coral_nexus/rtl/vme/vme_phase_group.sv#L39-L89)按阶段分配、释放物理实例。N=3 时两份 Task 各需两台，先后获授是正确行为；问题在于第一份转到纯 RVV 后处理后，第二份仍在等 W1 信用。

| [T034 R5 全宽对照](../out/coral_nexus/T034/quota-izi2oN/receipt.json)中的等待窗口 | DUT 拍数 |
| --------------------------------------------------------------------------------- | -------: |
| 第二个 Task 等待容量                                                              |   18,736 |
| 其中实际持有实例租约                                                              |    3,552 |
| 其中有任一 VME 做有效 MAC                                                         |      112 |
| 其中三台 VME 全空闲                                                               |   15,184 |

约 81% 的等待时间三台都空闲。有效 MAC 拍包含在持有窗口内，不可再相加。这是保守准入的代价，不是配额越界或死锁。[已有对照](../design/coral_nexus_compute_utilization/quickstart.md#L227-L235)区分整组释放、W1 信用归还、回滚与再次准入。

**复验条件：** 若评估分阶段归还，须保留已准入 Task 的双 AM 容量承诺、整组授予、终态信用和无环等待。分别报告等待、占用、有效 MAC 与最终 Y 交付时间，不能只看空闲拍下降。

## 4. AT 验收矩阵：通过的是哪些见证

按[原文第七章](../design/coral_nexus_tile/Coral_Nexus_Tile_Compute_Utilization_Requirements.md#L81-L97)逐项核对。“定向通过”只指给定程序、版本和刺激，不代表其他版本自动通过。共同拍指真实 DUT 上升沿，不是 Group 周期、退休窗或 busy。

| 用例   | 证据                                                                                                                                                                                              | 严格裁决                                                                                                                                                                                         |
| ------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| AT-01  | [T036](../out/coral_nexus/T036/overlap-yrNJjw/receipt.json) N=3 同 Task 双实例共同 MAC 75 拍；[T034](../out/coral_nexus/T034/quota-izi2oN/receipt.json) R5 全宽两次各 80 拍                       | 定向通过；N=2 单 Task 上限仍为一台，N=1 为兼容对照                                                                                                                                               |
| AT-02  | N=3 的 2+1、N=4 的 2+2 均有满池授予，跨 Task 计算交集分别为 6、52 拍                                                                                                                              | [池竞争定向通过](../design/coral_nexus_compute_utilization/guides/T009.md#L49-L58)；不等于三台或四台同拍计算，后两者该基线均为 0                                                                 |
| AT-02a | 超额、嵌套申请、跨 owner 等待、WAIT 早于 producer 或 END 均有拒绝对照，合法等待能恢复                                                                                                             | [定向通过](../design/coral_nexus_compute_utilization/quickstart.md#L230-L237)；仲裁器整机无界活性未证明                                                                                          |
| AT-02b | N=2 满池两台各有 12、10 个 M/D 共同拍，分别保持两个物理读出口，解除后检查回收                                                                                                                     | [旧路径通过](../hardware/coral_nexus/verification/checkers/cu_gate_functional_v2.py#L509-L571)；两台各自命中不等于同拍同时命中，不能代签全部 R5 实例                                             |
| AT-03  | [T028](../out/coral_nexus/T028/us1-JEqlgN/receipt.json) 原地、异址 ReLU 的 512 B 结果相同且异于纯矩阵；两个仿射程序结果可区分                                                                     | 指定见证通过，中间 C 不外写；不等于一般融合已支持                                                                                                                                                |
| AT-04  | [T024](../out/coral_nexus/T024/entry-3LvUC5/receipt.json) 验入口，T028 对三种程序各延迟输入和输出；[T032](../out/coral_nexus/T032/range-K8m5BI/receipt.json) 的 12 种扰动均为 FAULT，目标搬运 0 B | 定向通过；缺可信策略不能进入，超时不算受控拒绝                                                                                                                                                   |
| AT-05  | [T005](../out/coral_nexus/T005/one-JRj4TZ/receipt.json) 双缓冲基线实际入站写、出站读与另一块有效 PE 计算分别同拍 14、4 次，有旧读、旧写延迟反例                                                   | [双向见证通过](../hardware/coral_nexus/verification/checkers/cu_execution_check.py#L343-L360)；[T033](../out/coral_nexus/T033/lifetime-LiZVuQ/receipt.json) 另证原址向量复用，不代签所有标量访问 |
| AT-05a | T036 的 `pipeline3` 在 4507 拍见第一级 MFE 写与旧读响应，5765–5772 拍另见同实例 L/M/D                                                                                                             | [旧版三块见证通过](../design/coral_nexus_compute_utilization/guides/T009.md#L60-L64)；R5 的相邻 K 片 L/M 不替代三块交集                                                                          |
| AT-06  | [原版 RVV 收据](../out/coral_nexus/T013/at06-r2-iYUbGF/receipt.json)覆盖纯向量、尾掩码和融合；保持 drain 时两个 Context 各有 22、27 个同 owner 的 RVV/VME 共同拍                                  | [功能观测通过](../hardware/coral_nexus/verification/checkers/rvv_at06_check.py#L1026-L1054)；双路访存同时在途另有组件台架，不等于整机双请求，增强目标挂起                                        |
| AT-07  | [T035](../out/coral_nexus/T035/terminal-jopQii/receipt.json) 八个中断窗口合计 55 次受理、55 次持久化，保留 Group fail-stop                                                                        | 部分满足；[同号复用与迟到回波](../hardware/coral_nexus/verification/scenarios/w6/u4d_cancel_reuse.yaml#L1-L15)是连续台架刺激，不能用两个冷启动代替整机连续换代                                   |
| AT-08  | A/B/C、旧包、单双 AM 调度对照、冷热与退化数据齐备                                                                                                                                                 | 功能前置项通过；正式利用率、逐链归因和性能门未完成                                                                                                                                               |

**形式证明边界：** [T036 记录](../design/coral_nexus_compute_utilization/guides/T009.md#L73-L79)的阶段、路由、AM、操作数、读出、owner 六个组合目标和[路线 A 的五个固定目标](../design/coral_nexus_compute_utilization/guides/T013.md#L359)分别按原收据计。完整发射器、操作数存储及读出时序导入仍有 `BLOCKED` 项。有限背压、仿真和变异能提供行为证据，不能替代整 Tile 无界时序证明。

## 5. 路线 A 的 11/11 AT PASS 为什么不能代签 R5

### 5.1 按真实执行库拆分

[功能复评器](../hardware/coral_nexus/verification/checkers/cu_gate_functional_v2.py#L1-L7)明确只判功能前置项。[路线 A 复评器](../hardware/coral_nexus/verification/checkers/cu_abc_facts_grade.py#L615-L625)仅在 `name == "quota_r5"` 时选择 `cu_exec_r5_n3`，其余功能行按目标名选库。将[最新收据](../out/coral_nexus/T013/abc-recheck-v2/receipt.json)的 `functional.rows[*].build_sha256` 与 `builds` 逐项匹配，结果如下。

| 执行库          | 功能行数 | 代表场景                                          |
| --------------- | -------: | ------------------------------------------------- |
| `cs1_c2`        |        4 | 旧自动 mover 与短尾                               |
| `cu_c2_n1`      |        4 | affine、fuse、inplace、pingpong                   |
| `cu_c2_n2`      |        5 | pair、am_rotation、rvv_pure、rvv_fused、u4b       |
| `cu_c2_n3`      |        7 | dual_chain、asymmetric、pipeline3、quota、其余 U4 |
| `cu_c2_n4`      |        3 | quad 与两个方向取消                               |
| `cu_exec_r5_n3` |        1 | quota_r5                                          |

**24 个功能行只有 1 个使用 R5 执行库。** 同一物化树可以生成不同版本的库，不能把同源等同于同能力。R5 另有 T024–T036 专项证据，例如 T024 的 N=4 单链入口，不能据此把旧版 `quad` 的 2+2 归给 R5。

[主要负载的选库逻辑](../hardware/coral_nexus/verification/checkers/cu_workload_plan.py#L44-L48)仅为 CU 短尾切换到 R5。长 K 的[同 Task 双链](../hardware/coral_nexus/kernels/bindings/cu_dense_k256_pair_n3.yaml#L46)、[三块融合](../hardware/coral_nexus/kernels/bindings/cu_fused3_full_n3.yaml#L46)、[竞争对照](../hardware/coral_nexus/kernels/bindings/cu_matmul_pure_n3.yaml#L46)使用 v2。四格消融中的双开程序也[选用旧版 `cu_pipeline3`](../hardware/coral_nexus/verification/checkers/cu_ablation_check.py#L69-L76)。因此不能将本批性能结果解释为 R5 长 K 预装或 R5 通用融合性能。

### 5.2 按实际完成工作的实例数拆分

路线 A 共 37 行，冷、热各三对，合计 222 对 normal/passive。排除旧 A 无物理并发观测的 36 对和无矩阵工作的 12 对纯 RVV，余 174 对。按每对 `physical.by_instance` 中有效工作量大于零的实例数分组，不按目标名或持有数分组。并发字段为 `vme_edges.multi_vme_concurrent_edges`，固定单授予消融另用 `multi_instance_mac_edges`。

| 实际做过有效 MAC 的 VME 数 | 性能样本对数 | 存在多实例同拍有效 MAC 的样本对数 |
| -------------------------: | -----------: | --------------------------------: |
|                          1 |          132 |                                 0 |
|                          2 |           30 |                                 0 |
|                          3 |           12 |                                 0 |

**真正用了两台或三台的 42 对性能样本，全部未观察到多实例同拍有效 MAC。** 这是这些程序的运行结果，不是硬件缺少并行能力的证明，更不能单凭此结果认定唯一瓶颈在调度器。AT-01 的定向正例说明两类证据可以同时成立。

| 长 K 双 Context 稳态，固定 524,288 个有效 MAC | 热态中位 DUT 拍 | MAC/拍 |
| --------------------------------------------- | --------------: | -----: |
| N=1，`B_dual_grouped`                         |         145,577 | 3.6014 |
| N=2，`pool_control_dual_grouped`              |          88,946 | 5.8945 |
| N=3，`C_dual_grouped`                         |          88,946 | 5.8945 |

该稳态窗口内，第三台 VME 没有带来额外收益。其他对照也必须保留：三块融合减少了 3,072 B 中间 L2 流量；双 Context 竞争整方案热窗从旧 A 的 3,878 拍变为 C 的 10,016 拍。固定 N=3 的双缓冲全开格有 8 个三交集拍，但相对串行冷窗多 21 拍、热窗少 563 拍。局部重叠不是端到端收益的充分条件。见[架构性能报告](../design/coral_nexus_compute_utilization/Architecture_Performance_Analysis_ABC_v1.md#L180-L245)。

### 5.3 还不能宣称什么

- [v2.0.0 复评](../out/coral_nexus/T013/abc-recheck-v2/receipt.json)保留 82 项对照中的 45 项退化。历史批次为 `archived_recomputable_only`，`independent_sampling_proven=false`。可从原始流复算，不追认启动前独立抽样。
- [P/Q 两次峰值校准](../design/coral_nexus_compute_utilization/Architecture_Performance_Analysis_ABC_v1.md#L266-L281)各有 21/24 项达到节奏，N=3 的 VME2 各缺 legacy、TK1、TK2 三项。`peak_authorized=false`、`utilization_evaluated=false`。不得以理论值补齐实测缺口。
- [当前登记](../hardware/coral_nexus/verification/matrix/cu_prereg_abc_facts_v1.yaml#L1-L17)为 `facts_only`、`thresholds=null`、`E3=NOT_EVALUATED`。[正式 W7 合同](../hardware/coral_nexus/verification/contracts/cu_perf_observation_contract_v2.yaml#L240-L317)要求窗口分母包含所有配置实例，区分有效工作、端口等待和重叠停顿。不能将原版 RVV 的软件收益、队列深度或多个并行等待计数之和当作硬件算力提升。

## 6. 后续修缮顺序与交接要求

1. **先修正数据来源和组合表达。** 按 P1-01、P1-02 区分外部 binding、Frame 视图和本地值版本。明确哪些组合只需增加软件证明，哪些涉及 PRELOAD 的 RTL 生产者与回收协议。不能先删保护再补证明。
2. **再统一逐实例流水。** 按 P1-03、P1-04 处理跨输出块组选择和 N=1 的合同差异；按 P1-05 缩小无关等待。保留同链 K 次序、双 AM、完整 owner、代次、旧访问和 W6 结算条件。
3. **用同一版本复验。** 建立 R5 各适用目标的 AT-01 至 AT-07 覆盖表，逐行列程序、策略版本、实际库、两槽 ELF、输入、oracle、反例及证据路径。补充连续取消后同号复用。旧路径单列回归；不能借旧版的三交集、2+2 或其他执行库的通过结论补格。
4. **最后评估资源与调度。** 按 P2-01 分开核算预算、租约、就绪、实际 MAC 和最终 Y 可见时间。用固定工作量的对照定位供数、发射、返回和排空造成的空洞。继续 profile，保留所有退化项；本轮不重启 RVV 硬件优化，不登记正式性能阈值。

涉及已封印字段、数值合同、执行表或硬件语义变化，先提交版本化设计和拒绝条件供评审。涉及 RTL 时按 LeanHardware 工作流验证真实生产目标，固定证明、有限时序验证与未证明项分列。**本文是评审与修缮依据，不是修改冻结合同、执行候选批次或关闭未签任务的授权。**
