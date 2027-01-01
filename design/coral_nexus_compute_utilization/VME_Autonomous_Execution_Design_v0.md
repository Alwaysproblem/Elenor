# Coral Nexus 多 VME 自主执行设计与 Group 集成

**v0 · 2027-01-01 · 工程参数冻结稿**　[需求与 A01…A40 验收矩阵](VME_Autonomous_Execution_Requirements_v0.md) · [取证树 0092f33d](https://github.com/Alwaysproblem/Elenor/tree/0092f33dde2f15ed6d0ec2fe96837fe219f3ea1d)

**评审结论。** 采纳[访谈](../../review/VME_Autonomous_Execution_Interview_v0.md)的静态分块、按指令分时、两级自动共享和私有输出。保留 Cluster 与每台 VME 的 Local Scheduler。UCE 下发的是有界矩阵指令和独立搬运，不指定物理实例。PE 仅在矩阵指令结束时换链，长链保持原 VME 和 AM。末条指令自动窄化、排布并写私有 Frame。MFE 拼到 L2，父级决定能否发布。

《架构论证》的《Nexus 多 Context 调度与两级数据复用设计》v0.1 补充了上层编程模型。**先验证单 Tile 自主执行，再验证四 Tile 固定映射。** Group 用有界 Ready Action 管依赖和资源，Tile 用顺序 Context 管独立进度。两层均保留显式管理的 SPM。物理分发只服务当下就绪的合法目标，额外的 Operand Cache 独立评估。第 2.4 节说明任务放置，第 3.3 节给出分发规则，第 6.6–6.7 节分别核算端口和错峰。

**关键前提。** 一条指令一旦开始就不能让出 PE，因此必须能独立取完本条所需输入。共享对象必须能跨首个请求者的退出而存活。只凭正确的汇编、相同的地址或私有 Frame 都无法确保这两件事。下文的整条输入就绪、共享租约、父级覆盖检查是本稿提出的实现约束。对照 [访谈引用的原稿](https://github.com/Alwaysproblem/Elenor/blob/682838dfbccf3905cabfbc7452dada5af83755bc/design/coral_nexus_compute_utilization/VME_Autonomous_Execution_Design_v0.md) 时以当时行号为准。

**本次选型。** 主档 C8/N4 将 8 份 UCE 执行状态交给一个前端轮转，在 4 台 VME 的 8 个 AM 槽中保留至多 8 条链。每实例用 256 bit/沿装入 Operand、128 bit/沿读出 AM。Tile 共享 4×256 bit 读和 1×256 bit 写的矩阵 Frame 通路。以 K=32 的四路独立 GEMM 定宽，不预支组播收益。第 6 节给出带宽下界、可复核的 bank 安排和 PPA 取舍。C8 是新目标，原有 C2 provider 继续按其版本工作。

**实施入口。** 首版采用 `cn_c8_n4_v0`。第 6.0 节冻结工程参数、默认策略和预算，第 6.5 节给出更换配置需要的证据。先核对该表，再按第 7 节分阶段接入。此处的冻结只约束下一版实现，现有 C2 配置和已签收协议不变。

## 1. 定位与边界

### 1.1 为什么同时改控制和数据通路

现有 V4 有真实的多实例、双缓冲与同拍能力，主要待答问题是这些能力能持续多久、需要多少前端指令和多少 SRAM 服务。以同一 K=32 块分别核算前端、存储与计算的成本。

| 位置     | 观测或推导                                                                                                                                                                                                                                                                        | 可以下的结论                                                                                              |
| -------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------- |
| UCE 前端 | [公共宏](../../hardware/coral_nexus/kernels/library/cu/cu_n4_common.inc#L48-L55) 和 [循环](../../hardware/coral_nexus/kernels/library/cu/cu_n4_common.inc#L87-L104) 在 RV32、关闭压缩指令的展开下，模式设置约 7 条，SELECT、VTMV、向量配置、转换、Store 共 5 条，更新与分支 4 条  | 完整 16 行约 256 条动态指令，仅限该循环，不含序言、END、WAIT、MOVE。实际 ELF 和 issue trace 决定计数      |
| PRELOAD  | [V4 暂存](../../hardware/coral_nexus/rtl/vme/cu_operand_store.sv#L953-L977) 收 32 B，按字取出。[写 RAM](../../hardware/coral_nexus/rtl/vme/cu_operand_store.sv#L1292-L1302) 每次 4 B，[接收门](../../hardware/coral_nexus/rtl/vme/cu_v4_operand_group_gate.sv#L50-L56) 要求暂存空 | 满行 1 拍接收 + 8 拍写入。每实例 A+B 共 64 行，孤立连续服务需 576 拍。仅为这一级的服务量，不覆盖 VRF 路径 |
| AM       | [独立字端口](../../hardware/coral_nexus/patches/w3/0701-cu-am-datapath.patch#L444-L452) 从已完成的 MT 读取 32 bit。[读出器](../../hardware/coral_nexus/rtl/vme/cu_am_readout.sv#L64-L129) 按请求行、行内列计数，四个 FP32 拼成一个返回片段                                        | 16×16 FP32 至少 256 次读握手，64 个 128 bit 返回。16×32 B 滚动暂存不能容纳一整份 1 KiB FP32 输出          |
| PE       | [峰值预登记](../../hardware/coral_nexus/verification/matrix/cu_v4_profile_prereg.yaml#L954-L976) 为全宽 TK2 定义 128 MAC/实例/沿，TK1 另计                                                                                                                                        | 8,192 MAC 在满宽 TK2 的理想计算下界为 64 沿。不能将其代入所有尾块或声称整机达到峰值                       |

两个 256 分别计前端指令和物理握手，允许重叠。576 与 64 也不能直接相加或相除预测加速。单请求时关键路径受依赖约束，稳态吞吐受各级服务间隔和共享资源总需求约束。第 6 节给出可复核的带宽模型。

### 1.2 三种执行边界

- **基线**保留 [V4 policy](../../hardware/coral_nexus/protocol/cu_program_policy_v4.yaml)、[控制与观察合同](../../hardware/coral_nexus/protocol/cu_v4_control_and_probe.yaml)、[双槽执行表](../../hardware/coral_nexus/protocol/cu_exec_v4.json) 及所有现有消费关系。旧 SELECT 仅授权其紧邻的矩阵父指令。N=1 走独立 PC 窗口，N≥2 保留显式选择。
- **自主执行候选**引入版本化的矩阵指令与内含的写回请求。C2 对照的第一种物理映射继续使用整组独占的实例池及现有 W1 限额。先把每个 Task 的最大并发需求一次性兑现，允许已授予实例内不同 bank 做流水。按需选择完整软件回退程序。
- **C8/N4 主档**要求支持一个物理实例的两个 AM 分属不同 owner，按矩阵指令边界仲裁 PE。必须同时重做实例所有权、W1 预算、W3 路由、W4 授权与 W6 终态证明。不能仅将现有 one-hot 掩码改成多位。跨 Context 数据复用另有权限判断，与 PE 分时互不蕴含。

系统集成沿用 [主规格第 13 节](../ELENOR_Architecture_Design_v1.md#L1373-L1517) 的 Frame、生命周期和 descriptor patch 分工。Group 集成以 [4–16 Tile 探索范围](../proposal/Coral_Nexus_Architecture_Roadmap_v0.md#system-scaling)的 4 Tile 起步，验证组内共享。跨 Group 路由、跨写者归约和多 Tile RTL 另行评审。旧版提供部分资源管理机制，新协议仍需独立接线。

### 1.3 C8 可复用的边界

| 来源                                                                                                                                                                                                                                                             | 采用                                                                              | 需要修正                                                                                                                                                                    |
| ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| [Tile 配置](../../pipeline_validator/config.py#L498-L523)、[八路 BOA 用例](../../pipeline_validator/tests/test_runtime.py#L1359-L1413) 与 [主规格租约](../ELENOR_Architecture_Design_v1.md#L1749-L1764)                                                          | 沿用每 Tile 的 `context_count`、固定 pin、停车后精确唤醒、父任务限额 R 和安全回收 | 模型验证了八个 launch 各接受一次。另需证明八路同时驻留和真实 VME 工作。Device outstanding 与 Group 活跃数独立                                                               |
| [通用 schema](../../hardware/coral_nexus/configs/target.schema.json#L13-L18)、[Chisel 入口](../../hardware/coral_nexus/rtl/scalar/NexusScalarCoreEmit.scala#L81-L105)、[CU 目标生成](../../hardware/coral_nexus/scripts/lib/cu_targets.py#L686-L698)             | 保留单一目标来源、生成参数互校和能力摘要                                          | 通用范围可到 8，旧多 VME 只接受 C2。`task_limit=2` 是 N4 每 Task 实例对上限，另有 [W1 活跃数上限](../../hardware/coral_nexus/protocol/cu_v4_control_and_probe.yaml#L84-L91) |
| [旧 AM 动态租用提案](../proposal/BOA_Gemmini_Integration_Design.md#L133-L144) 与 [C2 phase 池](../../hardware/coral_nexus/rtl/vme/vme_phase_group.sv#L5-L23)                                                                                                     | 借用槽位动态分配、整笔授予和无副作用拒绝，保留长链亲和性                          | C8 每个 Context 最多一链，保留每台 VME 本地两份 AM。禁止跨机搬运部分和。AM 重开仍由第 5 节的 WAIT 与引用条件控制                                                            |
| [双槽与映像](../../hardware/coral_nexus/configs/cs1_c2.yaml#L6-L18)、[Frame CPU 基址](../../hardware/coral_nexus/rtl/top/launch_ctl.sv#L316-L322) 和 [非缓存窗口](../../hardware/coral_nexus/rtl/top/launch_ctl.sv#L1066-L1079)                                  | 沿用 `a0 + offset` 的 Frame 访问、8 KiB ITCM 与 32 KiB DTCM 链接容量约束          | 这里的 DTCM 带宽指该窗口背后的 W4 L1 SPM 矩阵服务。独立的上游 TCM、RVV VLEN、L2 外链与 SRAM 容量均不随之翻倍                                                                |
| [忙实例检查](../../hardware/coral_nexus/patches/w3/0601-cu-zvt-pool.patch#L578-L585)、[实例取消](../../hardware/coral_nexus/patches/w3/0601-cu-zvt-pool.patch#L649-L660)、[双 AM 检查](../../hardware/coral_nexus/patches/w3/0701-cu-am-datapath.patch#L98-L105) | 复用完整父指令匹配、逐次提交和错误检查                                            | 旧路径在忙实例换 owner 或另一 AM 属不同 owner 时拒绝。新模式的 seed、部分和、RS、写回、flags、取消和释放都须按 AM 与指令代次区分。只放宽拒绝条件会使另一位的工作被误取消    |

**旧数据的约束。** [单 Tile 基线](../../review/Coral_Nexus_Tile_Redesign_Baseline.md#L23-L38)中 Ex3 双 Context 运行有 2,817 拍仅一台执行有效 MAC，8 拍两台同拍，三、四台同拍均为零。四机专项能出现四台同拍，其中一个采样合计 288 个有效 lane。用[完整测量底表](../../review/Coral_Nexus_Tile_Measurements.md#L47-L54)确定对照窗口，保留退化。C8、新指令和广播的成绩须在新运行各自验证。

## 2. 职责与所有权

### 2.1 控制关系

**控制面。** 编译器给出封装好的程序、访问视图、形状和依赖。W1 准入后，UCE 按 Context 程序向 MFE、RVV 和 VME 发令。每个 Cluster 只做链映射和跨实例仲裁。每台 VME 的 Local Scheduler 独立推进 Load、MAC 和 Drain。内部微操作不计为 UCE 退休指令。

**数据面。** 入站 MOVE2D 把 L2 原始输入搬到私有 Frame 或 Tile 共享对象。W4 对 VME 的本地行请求做鉴权、合并和定向返回，G0/G1 为实例私有。AM 读出经 RNE 和布局打包写私有 Frame。出站 MOVE2D 将各块放到 L2 完整矩阵中的指定位置。

| 组件                      | 唯一维护的状态                                     | 输入与输出                                           | 不允许的操作                               |
| ------------------------- | -------------------------------------------------- | ---------------------------------------------------- | ------------------------------------------ |
| 编译器与 Loader           | 逻辑依赖、读写集合、数值图、静态资源上界和验证结果 | 程序、目标、实际绑定 → 映像授权与各 owner 的独立实例 | 用运行时重编译修正不合法依赖               |
| Group 动作表与对象表      | GC 槽代次、有限动作、依赖、L2 分配与读引用         | 发布与登记 → 预取、投递、分发、释放                  | 按槽号推断共享权、用满表阻止已受理事务返回 |
| W1 与 Task 入口           | 准入 ticket、基础及矩阵终态预算、槽代次            | 准入、取消、最后使用、退休 → 有效预算                | 仅据 AM 空闲归还 Task 配额                 |
| UCE Context Scheduler     | 每 Context 的 PC、顺序、已接受前缀、WAIT           | ready 前缀 → 一次性命令                              | 反压重试时重复提交                         |
| Cluster Scheduler         | 唯一物理映射、等待年龄、可用实例和返回预留         | 合法逻辑请求 → 授予、挂起、拒绝、路由                | 代替软件声明依赖，或部分持有再索取余量     |
| 每 VME 的 Local Scheduler | 已映射链的状态、K 游标、组有效位、AM 冒险          | 已授权工作 → L/M/D 三条独立握手                      | 自改 owner、抢占活 AM、越过未提交段        |
| 共享读服务与 W4           | 物理事务、订阅者、版本、bank 顺序、可见性          | 本地请求 → 定向返回或有条件扇出                      | 绕过源锁、按地址反推 owner                 |
| Tile 数据区管理与 MFE     | 共享对象代次、读者承诺、物理填充、逐行游标和订阅者 | 独立 MOVE2D → 一次填充、分别通知，或私有矩形写回     | 借用首申请者的已失效权限、替读者提前释放   |
| 父级提交与发布服务        | 只读输入租约、实际 L2 分配、输出分块计划、失败标志 | 已验证子视图、分块回执 → 唯一父结果                  | 把每块完成直接当成整张矩阵可读             |
| W6 与完成路由             | 可靠终态、WAIT 引用、错误、代际与归还              | 已结清事件 → 精确唤醒及确认                          | 从观察探针构造功能事件                     |

控制面保留一份映射真值。Local 持有可校验的引用和代次，不能维护与 Cluster 竞争更新的空闲表。实际 DUT 信号以 [cu_tile_issue](../../hardware/coral_nexus/rtl/top/cu_tile_issue.sv)、[执行集成](../../hardware/coral_nexus/rtl/top/cu_exec_integration.svh) 和 [phase 授予](../../hardware/coral_nexus/rtl/vme/vme_phase_group.sv) 为接入点。

### 2.2 身份和计账粒度

以下是逻辑关联键。执行侧可通过带代次的受保护表引用恢复完整身份。内部索引与计数位宽按第 6.0 节，已有跨模块字段保留原宽。

```text
gc        = (group_id, gc_slot, gc_generation, binding_id, launch_generation)
task_key  = (submission_id, logical_task_id, attempt_generation, gc)
owner     = (task_key, tile_id, ctx_slot, ctx_generation)
execution = (owner, slot, program_epoch, frame_generation, phase_generation)
chain     = (execution, logical_chain, incarnation)
segment   = (chain, segment_seq, k_begin, k_count)
operand   = (chain, block, side, slice_index, group_generation, k_row, byte_mask)
drain     = (chain, am_generation, output_view, logical_row, fragment)
event     = (owner, event_slot, incarnation, producer_seq)
parent    = (submission_id, generation, output_allocation, allocation_generation)
l2_key    = (group_id, shared_domain, domain_epoch, allocation_id,
             allocation_generation, content_version, source_row_set, byte_view)
object    = (l2_key, tile_id, cohort_id, cohort_epoch, local_row_set, dtype, layout)
resident  = (object, l1_allocation, l1_epoch)
waiter    = (execution, move_seq, event, view, use_plan)
piece     = (parent, output_index, block_index, attempt_generation)
```

物理路由在受理时捕获。返回使用当时的映射和事务标签。所有索引仅在旧引用归零后才能重用，单调编号耗尽要拒绝或进入已证明静默的换代流程。相同低位、相同地址、同一个逻辑链号均不足以匹配迟到响应。

`gc` 是调度与租约归属，`parent` 是整张矩阵的发布记录。一张矩阵可跨多个 GC，一个 GC 可先后执行不同任务。逻辑 Task 编号在一次提交内唯一，重试另加代次。不同 GC 只有在同一共享域、源分配和版本上独立获权，才可解析到同一 `l2_key`。该键不含目的 Tile 或槽号。影响返回字节的布局、变换、掩码都进入规范视图，私有指针值和局部 view 序号不能直接比较。

### 2.3 八路驻留、双槽程序与身份

对应 R21…R24。令 C 为物理 UCE Context 数、A 为已占驻留预算数、N 为 VME 数。主档 `C=8, N=4, 0 ≤ A ≤ C`。八路各自保留 PC、取指代次、整数和启用的浮点/向量架构状态、计分板、ROB、异常与等待状态。共享执行单元、译码与取指服务，空闲分区按有效位关停。一个 owner 阻塞不得覆盖另一位的现场，也不能靠把其现场换出到 L2 才容纳第八位。

**映像与执行实例解耦。** W5 保留 A/B 两个安装槽。只读文本、已验证的静态表按 `(slot, program_id, version, program_epoch, digest)` 固定。每个驻留槽锁住该引用，另存绑定、私有可写区、栈、Frame、事件进度、CSR 与 flags。多个 Context 可从同一入口 PC 出发。共用只读代码不产生共享输入权。只有重装所影响的整组引用及取指返回清零后才能原子换版。需要三个及以上不同映像的程序先分批，禁止在持有旧映像时等待尚未安装的生产者。不得假设八个独立二进制同时常驻。

**身份。** C8 物理 ctx 索引至少 3 bit、有效集合 8 bit、计数 0…8 至少 4 bit，程序槽索引仍是独立域。外部输入先校验范围和完整代次再查内部表。按 [现有私有参数](../../hardware/coral_nexus/patches/w2/0201-core-ctx-ports.patch#L173-L186) 及 [返回键](../../hardware/coral_nexus/rtl/scalar/UopTag.scala#L148-L191)，16 深 ROB 的示例键由 `16+32+8+4+1=61` 增至 `16+32+8+4+3=63` 位。须重生 pack/unpack、队列、探针与跨语言检查。此计算仅覆盖该私有键。W1/W6 全宽身份继续独立保存，任何缩窄必须证明活跃窗口内单射及换代静默。

新目标沿用 4 条 issue lane 与 64 bit 原生 ROB 容器，63 bit 有效身份之外的保留位写零并检查，subop 另带 8 bit。单次前缀至多一条 MATRIX。现有[路由桥](../../hardware/coral_nexus/patches/w2/0601-cu-route-bridge.patch#L50-L53)硬限 C2，需用独立的 C8 接线。3 bit 只用于本地寻址，不能覆盖[原 LSU 的 32 bit 槽字段](../../hardware/coral_nexus/rtl/scalar/NexusScalarLsuParams.scala#L9-L15)。

**准入。** R 租约按 `(gc.binding_id, gc.launch_generation, tile_id)` 跨 Grid 累计，`1 ≤ R ≤ C`。跨 GC 的整张矩阵 parent 不合并各 GC 的租约。固定 pin 忙时等待原槽。固定同号模式每个 GC 在每台 Tile 的有效上限为 min(R,1)。一个 Context 的 memory profile 在驻留期间固定，只有兼容当前物理分区的 Task 可补位。逐 bank 核对保留区、已有占用、碎片及对齐。例如 [Ex3](../../hardware/coral_nexus/kernels/library/cu/cu_n4_matmul_kloop.S#L1-L9) 的预留大小为 25,600 B。用相同大小构造八个私有 Frame，64 B 条带、16 bank、整轮对齐时，每份每 bank 1,600 B，八份共 12,800 B/bank，即全 Tile 200 KiB。模式 0 每 bank 用户上限 63,488 B。这里只核对容量，未授予原 Ex3 在新目标的执行权，也未证明存在所需的连续空区。

**容量纠偏。** [旧规格](../../hardware/coral_nexus/protocol/cu_program_policy_v4.yaml#L113-L115)和[实际校验](../../pipeline_validator/package/cu_policy_contract.py#L1203-L1206)按 `context_count × frame_bytes ≤ 63,488` 保守限制。若只把数量代为 8，每份仅 7,936 B，前述 Ex3 以及单链完整 K=256 的 16 KiB 独立输入都过不了这条检查。新 profile 必须用经过验证的逐 bank 区间替代此项，逐项累加私有 Frame（含栈）、数据区临时对象、唯一共享对象、旧代隔离区和保留空间。每个 bank 同时满足容量与空间不相交，共享对象只物理计一次，每个读者单独计权限与引用。做不到时降低并发、切短指令或拒绝该映射。旧 profile 的检查原样保留。

### 2.4 Group 固定映射与跨 Context 共享

对应 R37–R40。Group 有 8 个调度槽 `GC[0..7]`，与 VME 内部 G0/G1 缓冲组分开。每个 GC 只向目标 Tile 集合中的同号 Context 投递，可选全部或部分 Tile。每个 Tile 各自检查合法性和预算，允许先到的 Tile 启动，无须凑齐一整行任务。一个 GC 在一个 Tile 同时至多驱动一条链，在四个 Tile 可同时驱动四条。要让**同一 Tile** 同时推进四条链，固定模式至少需要四个 GC。

**可复用实现及差异。** 现有 [Group 选择](../../pipeline_validator/runtime/group_port.py#L215-L219)和 [Tile 选槽](../../pipeline_validator/tile.py#L1653-L1666)彼此独立。[group_affinity](../../pipeline_validator/device.py#L30-L39)只请求 Group 槽。固定模式由编译器为相应投递同时约束 Group affinity 和 Tile pin，安装时校验相等、范围与目标 Tile 集合，发射时核对实际绑定和代次。缺少对应能力不能静默改投。旧模式遵循[每 Tile 独立准入与 R 租约](../ELENOR_Architecture_Design_v1.md#L1744-L1766)。

**四 Tile 算例。** 对逻辑 A[64,32] × B[32,64]，编译器先形成 16 个 Cij，i、j 是从 0 开始的 16 行块和 16 列块。每个 Task 只负责一个 16×16 输出，输入按第 4.5 节提供。以下每格都是独立任务。GC 的下标只约束 Tile Context，不约束 VME 编号。

| Group → 各目标 Tile | Tile 0 | Tile 1 | Tile 2 | Tile 3 |
| ------------------- | ------ | ------ | ------ | ------ |
| GC[0] → Ctx 0       | C00    | C02    | C20    | C22    |
| GC[1] → Ctx 1       | C01    | C03    | C21    | C23    |
| GC[2] → Ctx 2       | C10    | C12    | C30    | C32    |
| GC[3] → Ctx 3       | C11    | C13    | C31    | C33    |

Tile 0 的 C00/C01 在不同 GC 中共享 A0，C00/C10 共享 B0。Tile 0 和 Tile 1 又能从 L2 取得同版 A0。若读权局限在各自 GC 内，第一处共享就会失败。每个 GC 的读者独立授权，不能复制第一个 GC 的权限。每个输出块仅一个写者，四个 GC 的回执指向同一父矩阵。长 K=4096 的对照将每块延长到 128 个 K=32 步，保持原有 16 个逻辑任务，跨步保留原 AM。每条指令可覆盖的步数取决于输入和分段计划。

以下是前两行在 Tile 0 上的逻辑投递示例。假设输入已发布，A 已打包。两个任务的读授权分别验证，未调用显式组播。伪代码只说明编译结果的关系，不定义新的 IR 指令。

```text
a0 = readonly(A_pack, version=va, k=[0,32), cols=[0,16))
b0 = readonly(B, version=vb, k=[0,32), cols=[0,16))
b1 = readonly(B, version=vb, k=[0,32), cols=[16,32))
grant_read(a0, members=[task00,task01])
grant_read(b0, members=[task00,task10])
grant_read(b1, members=[task01,task11])
dispatch(task00, gc=0, tile=0, pin=0, inputs=[a0,b0], output=frame00)
dispatch(task01, gc=1, tile=0, pin=1, inputs=[a0,b1], output=frame01)
```

两个任务各自按第 4.4 节的指令与 MOVE2D 规则执行。取数先后只改变合并机会。输出各有私有 Frame，交付时分别使用父矩阵的行距与各自列偏移。

**补位。** 单 Tile 满驻留直测可以单父 R=8。固定 GC 与 Tile 槽的集成见证用八个不同 GC，每个 R=1、同号 pin、每台两个程序映像可共享。若通过八个独立 root 建模，需同时检查 [Device outstanding](../../pipeline_validator/device.py#L771-L788)、[CPU 入口](../../pipeline_validator/simulator.py#L260-L265)及 Group 活跃预算，主档固定 `device_context_count=8`。第九项在入口阻塞不计作已驻留。

Tile 0 槽 5 已安全退休而 Tile 3 同代任务未回包时，Tile 0 的本地租约可还，同代 GC[5] 按计划可续派，GC[5] 不能换代。待该 GC 的行动序列关闭、所有目标任务退休且在途响应与退还结清，才可将其槽交给新 GC。其他 GC 无需等待。父矩阵和可独立保留的已发布对象不占用退役 GC 的硬件槽。现有 [Group 回收入口](../../pipeline_validator/runtime/group_port.py#L387-L416)按 sequencer 完成处理，新义务必须参与完成判定。

## 3. 微架构

### 3.1 Cluster 与 Local 的分工

对应 R03…R06、R17。保留 [V4 供给仲裁](../../hardware/coral_nexus/rtl/vme/cu_v4_supply_arb.sv) 作为基线。它从两路 PRELOAD 已授予实例的填充水平生成提示，当前并不承担跨 owner 的 AM 分时。

**Group 与 Tile 的调度边界。** [Group 模型](../../pipeline_validator/group_scheduler.py#L151-L166)先处理控制、从旧项发射至多一个动作，再登记至多一个动作。[配置起点](../../pipeline_validator/config.py#L458-L473)为 8 个活跃 Context、16 个动作位、4 项扫描窗口。预取、发布、投递、出站和释放按真实依赖和资源资格推进。返回、取消与已承诺的释放不得排在等待新额度的动作之后。扫描范围有限时要验证最老就绪者最终进入窗口。动作表不替 Tile 展开所有 TK，依赖仍由程序约束。对照顺序发射及全 Ready Action 时允许有界循环动作，记录活跃状态位、编译展开量、扫描延迟与发射空泡，不能靠人为完全展开长 K 令某一方案获胜。

G 主档将 16 个动作位固定分成 4 组，每 tick 轮到下一组，组内从上次获选者之后轮转。仅当本组无可发动作时允许不发射，组间指针仍前进。组内指针只随真实发射前进，新登记项下一 tick 起有资格。持续合格、每次轮到都有可用下游时，每 4 tick 检查一次，一个组内至多 4 次发射机会即获服务。该界不适用于[旧模型的可变队列](../../pipeline_validator/group_scheduler.py#L228-L246)。取消与释放有独立入口，不能等待下一次动作扫描。

1. 每个 Context 为已授权的新工作提供独立候选位。继续、结束、返回、取消由独立的可推进通路处理，不能和等待资源的新链共用唯一阻塞队头。程序次序由依赖检查保护，不能绕过同 Context 尚未执行的前序指令。
2. 构造合法集合。查 owner、目标能力、输入生产者、Frame 可用范围、必要 AM、终态、目的写入预留及相容端口。暂时缺资源则停车并登记精确唤醒条件，非法请求在副作用前报错。
3. 续段直接匹配已绑定的 VME/AM。新链从物理可达且获准的候选选择，先服务已到公平上限的请求，其余按空闲 PE 优先、最老合格请求优先、轮转解平局排序。无复用时仍能选择。响应、排空及写回独立获得最低服务机会。
4. 授予、占用、绑定与预留在同一次提交更新。若任一预留失败，保持原状态。选择后如 `valid && !ready`，保持身份和载荷，直至握手或完成受控撤销。
5. 每台 Local 分别评估 L、M、D，使用已登记的 ready 状态。只有一个可发槽时用 FSM 即可。独占对照在两个槽均可发时可按年龄限制连续服务。C8 主档按下述矩阵指令轮转。MAC 的本地发射不经过全 Tile 比较树。

```text
L_fire = fill_valid && destination_live && row_writable && operand_port_ready
M_fire = pe_owner_match && authorized && next_tk_ready && am_writable && result_credit && pe_ready
D_fire = final_committed && am_readable && drain_reserved && output_stage_ready
```

L、M、D 可在同一沿对不同无冲突对象成立。L 记真实写入，M 记真实 PE 有效工作，D 记 AM 字或向量被取走。与各自控制指令的接受、运算提交和写入可见分开。RS 或 ROB 只暴露单队首时，先保留顺序，不能凭两个 bank 推断有两个独立候选。

**公平边界。** 旧版仍遵守 [既有 V4 评审项 R09](../../hardware/coral_nexus/verification/matrix/cu_v4_review_amendments.yaml#L42-L52) 的特定双 PRELOAD 条件下最多 8 次服务机会。新仲裁器记录每个连续合格请求错失的实际授予机会，Cluster、W4 和 MFE 在连续错过 8 次相容授予后进入保护集合。保护项按进入先后服务，同龄按 RR。因端口停顿不计错失，成功或主动撤销时清零，不能因另一路获授重置。若最多有 Q 个竞争者，已受保护者前方至多 Q−1 个更早或同龄请求，禁止后到者插队。前提为目标端口持续产生机会且每次完成一个有限服务单元。时钟周期上界需另加最长占用及外部背压，不沿用旧版数字。

**C8 调度的三个层次。**

1. UCE 保留 [单 owner 连续前缀](../../hardware/coral_nexus/rtl/scalar/Scheduler.scala#L24-L57)，一次有效接受可含多个连续有效 lane。先按 2×4 形成摘要，再按全局旋转起点从后缀和回卷前缀选最近就绪头。分组结果必须逐拍等价于平坦 RR。仅在非空前缀真正被接收后推进。停住的 head 用依赖或信用变化唤醒，保持未接受后缀。关闭 [只对 0/1 生效的供给提示](../../hardware/coral_nexus/rtl/scalar/Context.scala#L465-L488)。持续合格者至多错过 7 次有效接受。该界不涵盖未就绪、无下游服务或 Cluster 等待。
2. Cluster 从每个 Context 各看一个新链候选，先找具有空 AM、可用输入服务和排空保证的实例。先铺满不同空闲 PE，再放置第二位 owner。同等条件以最老合格请求和轮转打破平局。一次只需完成一笔新绑定，续段、返回与释放另行推进。映射索引驻留在 Cluster，硬件不对所有 K 步重复做全局分配。
3. Local 对两条链分别记当前指令、待执行指令、K 游标、组代次与已提交计数。首个 TK 发射前锁定 PE 的指令身份，连续到本指令全部 TK 提交、写入 AM 且旧写归属已定。内部片结束、缺 G 或 SRAM 停顿不触发换人。末次提交后释放 PE 的占用，AM 仍按链持有。双方持续可发时交替，未就绪者让行。Load、MAC、Drain 各自仲裁，允许旧链排空与另一链 MAC 重叠。

**队列与公平。** 每条活链保留当前指令状态和一个后继指令位置。接收后继只锁存已验证快照和已兑现的源引用，不要求当场取得 G，不得越序修改 AM。队满仅阻止相关提交。两位持续合格者至多让过对端一条新指令，若申请落在指令中途还须计剩余时间。仲裁计数不保证墙钟上限。异常或取消先排空或隔离旧写，不能作为正常的指令内抢占。

举例先映射 ctx0…3 到 E0…3 的 AM0，再映射 ctx4…7 到空闲 AM1。这个顺序只用于验收。ctx5 在 E1 尚未开始下一条且缺数据时，ctx1 能继续。ctx5 取消、旧应答被隔离、W1 确认安全退休后，单 Tile 直测的第九个 Task 才可补位。固定映射另须满足第 2.4 节的 GC 条件，其他七个 owner 不随之复位。

### 3.2 本地 Load、AGU 和双输入组

对应 R05、R07、R08。复用 [W4 输入检查](../../hardware/coral_nexus/rtl/memory/cu_operand_ingress.sv#L916-L977) 的语义。现有 [向量桥](../../hardware/coral_nexus/rtl/memory/vec_dbus_bridge.sv#L4-L23) 对 Core 暴露 32 B 对齐、单 outstanding 的返回时序。自主 Load 使用带 owner 和 tag 的新 W4 客户端，不能假设向量桥已经支持并发多事务。

```text
Load AGU -> per-reader W4 authorization / order -> merge or resident lookup
miss     -> W4 bank arbiter -> Frame banks -> tagged response
response or valid hit -> per-destination staging -> private G0 / G1 -> PE
PE -> AM0 / AM1 -> drain -> narrow RNE -> pack / transpose
   -> masked store queue -> W4 order / arbiter -> Frame banks
```

每条逻辑链分别声明两个源。A 的一条 K 行存 M 个 BF16，B 的一条 K 行存 N 个 BF16。全宽时每侧 32 B，每个 TK2 取两侧各两行，共 128 B。Load AGU 从授权的基址、行号、字节步长与 mask 形成请求。跨 bank 服务行时按地址切分，在同一逻辑行的有效字节覆盖完整前不唤醒 PE。

- 旧版单 owner 双缓冲时，输入组选择为 `g = (first_group + slice_index) mod 2`。`first_group` 独立声明，使用同一输出链内的绝对 slice 序号，不能每段回到 G0。组身份含 block、链代次、slice 和组代次。
- 接收槽和 RAM 写入分开。每实例 4 个返回槽中支持两行交接，暂存不另加深度，允许写完一行时接下一行。按写宽对行内字节分片，尾行按掩码推进。只有实际 RAM 写和完整覆盖才能设置 row-ready。任意半行重复、错代或缺片都不能充当完整行。
- 允许在当前组的 TK 已就绪时开始计算，同时填充下一组。预取不能借用当前链完成所需的最后一个返回槽。覆盖旧组需要最后消费、对应最终步 VMERT 和旧引用全部结清。
- C8 只为已绑定的链预取。旧 AM 排空期间，若该链已经完成全部输入消费并安全释放输入组，计算中的同伴可借用该组预取自己的下一个 slice。未来独立链必须等到首指令整笔获授，不允许投机获取第三个 AM。

**双 owner 的输入组。** 每实例仍只有 G0/G1 共两组。新目标把逻辑 ping/pong 序号和物理组分开。双 owner 同时需要输入时每个 Context 保证一组，按每个 slice 的标签进行映射。前一 slice 最后消费完成、引用清零后才可重填同一物理组。另一链可在此期间计算。单 owner 可借用空闲组预取，但新 owner 等待时停止发起新的借用，现有借用有界排空后再授予。若已借出的组只含尚未执行的后继，须先证明可有限排空，必要时停止预取，不能用借组阻止对端完成本条。不能让两条链各占一组并等待凑齐第二组才启动。物理组回包须核对 owner、链、slice 和组代次。旧版固定组号的程序沿用旧规则。

**装入宽度。** 将 [旧 32 bit 分写](../../hardware/coral_nexus/rtl/vme/cu_operand_store.sv#L953-L974) 替换为新模式的一次 32 B 带 mask 写入，支持同沿送出旧行、接收新行。按 A/B 和 G0/G1 分区，填充与给 PE 供数冲突时按真实子块回压。K=32 的 64 行需要 64 个满宽写数据拍。16 B/沿需 128 拍，即使 Frame 很宽也无法跟上理想计算。

### 3.3 两级复用与 Tile 数据区

对应 R09…R11、R30、R31。编译器声明对象、读者、精确范围、版本及使用计划，程序各自请求。硬件独立决定合并时机。**MFE 命中**省 L2 传输，**W4 组播**省 L1 读，**行驻留命中**服务错过首次返回的读者。LRU 只在可淘汰行中选牺牲者，不定义权限、组播或共享对象寿命。没有主动向未来 Context 推数据的指令，也不要求把 L1/L2 改为 Cache。

**两级 SPM。** L2 保证上层数据和重取来源，L1 保证本地供数、临时对象、私有写回与 DMA 落点。所有者显式确定保留期，容量按同层同时存活的物理对象计一次，逐消费者另计端点和信用。全 Cache 会引入未命中重取、脏数据写回及独占输出保护，暂不作为默认。随机访问在某层受限时再单独改变该层。L1 自身命中仍可能要读其数据阵列。

#### 3.3.1 对象、权限与搬入

| 区域                  | 允许访问                                                      | 持有和回收                                                    |
| --------------------- | ------------------------------------------------------------- | ------------------------------------------------------------- |
| 私有 Frame            | 本 Task 的栈、执行数据、输出 Y 和私有输入。只按 view 许可读写 | W1 按 owner 和 Frame 代次结算                                 |
| Tile 数据区的临时对象 | 独立对象，单 owner 指针，可按本 Task 用途读写                 | 对象管理器维护区间和代次，无跨 Task 可写别名                  |
| Tile 共享原始输入     | 仅获权者可读。MFE 在填充态是唯一写入者                        | Tile 保管，从父级取得版本租约。首个读者退出不释放其他人的权利 |

采用同一 W4 SPM 上分配的逻辑区域。保留 [Frame 窗口](../../hardware/coral_nexus/rtl/top/launch_ctl.sv#L1063-L1079)。新增受保护的共享视图映射，指针语义是 `(view, offset)`，由安装表解析到具体分配和代次。标量 LSU 查宽度、方向、整段有效字节。RVV 对齐拆拍后查每个有效字节，跨行全部预检，保留[向量窗口校验](../../hardware/coral_nexus/rtl/memory/lsu_mslot.sv#L1851-L1896)。VME 对 A/B 逐行查有效掩码及版本。MFE 另查填充权和两端范围。未获权、失效、写只读输入或读到相邻子块都拒绝。不能直接热改[活跃地址窗口](../../hardware/coral_nexus/rtl/memory/lsu_mslot.sv#L1701-L1736)，用稳定映射加对象代次或等全部引用静默。无需每个元素重新做 tiling。

[当前 binding 编号](../../pipeline_validator/cosim/admission.py#L1553-L1586)在每次 launch 内生成。两个 `binding_id=1` 可以对应完全不同的 A。[外部访问](../../pipeline_validator/cosim/native_services.py#L401-L435)还要求有效 ticket、活 handle 和区间。新版本由父级从真实分配生成第 2.2 节的 object，行集合包含两端规范化几何，登记允许的 Task 集合。成员按本人的真实绑定鉴权后才能加入。同组可按具体 A、B 子块分别授权，不开放整张矩阵。首版只合并完全相同的不可变输入，部分重叠用不同合法视图独立搬运。

[现有跨 root 导入](../../pipeline_validator/tile_group.py#L2204-L2223)有同一 backing 上的独立 claim，要求完整维度、类型和字节相符。新增小块视图需从完整导出向下推导合法行集合。生产者先独占预留，全部有效字节可见后发布不可变版本，禁用可写别名。GC 授权、本地等待者和每个目标 Tile 的已承诺填充各有独立记录。全体消费者不必同时驻留。

| 对象状态     | 同一版本合法请求                                                                   | 转移、反压与失败                                                                     |
| ------------ | ---------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------ |
| 不驻留       | 先保留本人终态、读计划及所需空间。原子查找并分配唯一填充记录，只有获胜者发物理搬运 | 同拍竞争者复查并加入。表满停车并精确唤醒，禁止为同一目标另开副本                     |
| 填充中       | 独立请求挂入等待表，沿用物理事务                                                   | 每行收齐、L1 写可见且无错误才转就绪。末行与加入同拍必须线性化为加入或命中之一        |
| 就绪         | 先登记读义务，再返回本人成功事件，不重搬。各自完成 WAIT 才可读                     | 无活跃承诺可选留。新请求和回收同拍只允许一方先成功，另一方按新状态重试               |
| 回收或故障中 | 禁止新命中，已有失败通知逐一传递                                                   | 所有在途写、返回、读义务及隔离完成后换代。物理填充失败不给任何成员成功，不暴露半成品 |

每个 Context 仍限一读一写 MOVE。现有 [MFE 描述和四个在途记录](../../hardware/coral_nexus/rtl/memory/c032_mfe_pkg.sv#L30-L43)、[本地口一次仅一笔](../../hardware/coral_nexus/rtl/memory/mfe_top.sv#L43-L56)不能当作八位等待者的能力。主档每 owner 一读一写两个逻辑位，4 个物理记录独立仲裁。每个物理记录一次只发一个片段，四者可并发，需新增带记录号与代次的本地应答路由。原单 outstanding 本地口只作对照。将物理搬运归属绑定到受限的共享事务租约，父级只准其访问指定 L2 版本与 L1 目的，保留到最后应答。原发起者的私有 ticket 不得被其他读者借用。若只延迟首请求者退休来维持票据，取消会拖住补位，不能满足独立生命周期要求。

#### 3.3.2 L1 行请求与分发

合并和驻留查找位于物理 bank 发射之前，先为每个逻辑读取分别通过 W4 权限、别名及顺序检查，再合并。所有命中仍登记逻辑读义务。若合并后有较老的冲突写尚未结清，保持等待或重新判定版本，不可直接交付。

**同 owner 的键。** 以 [source lock](../../hardware/coral_nexus/protocol/cu_v4_control_and_probe.yaml#L10-L31) 为基础，比较 owner、program_epoch、Frame 代、view、生产者类型与版本、规范化物理范围、有效字节、dtype 及布局。每个消费者另存完整 operand 身份。初版仅合并完全相同的已授权行。部分重叠、语义不明或格式不符时分开发送。

**跨 owner 的键。** 首版要求共享 object、L1 分配及代次、相同行位置与字节掩码、相同类型和布局。owner 不参与相等键，但对每个独立请求先验证 owner 和读权。两次独立 MOVE 写入不同私有 Frame，即使 L2 来源相同也不能合并。主档每个 bank 组留一个 32 B 共享行副本，仅为已登记且仍有后续读取的共享行保留。槽空才登记，冲突时旁路。最后使用、回收或失效先封锁新命中，现有引用交接后清空。每组每沿在读取副本和向 bank 发读之间选一，仍占目的信用。无自动替换、无全块预取。全关与另设只读 Cache 独立对照。G 中的私有行不能默认由另一台直接读取。

**关键改动。** 当前 [输入路由](../../hardware/coral_nexus/rtl/memory/cu_operand_ingress.sv#L1748-L1825) 以及本地 `fill.route` 都要求单目标。在私有入口前复制返回，向每个目的地生成独立合法的 one-hot fill，附其本地标签。保持旧 one-hot 检查。公共返回与各支路之间加弹性缓冲，避免拼成所有目标 ready 的组合与门。

```text
arbitrate(window):
    eligible = authorized_ready_with_credit(window)
    leader = fair_pick(eligible)
    if none(leader): return
    targets = reserve_matching_subset(leader, eligible, fanout_limit)
    if cache_hit_and_locked(leader.key, targets):
        commit_cached_delivery(targets)
    else if can_stage_read(leader.key, targets):
        hold_request_and_credits_until_handshake_or_cancel(leader.key, targets)
    else:
        release_uncommitted_credits(targets)
        retry_fairly()

on_read_handshake(t):
    freeze_targets(t)

on_response(t):
    for s in t.frozen_targets:
        if canceled(s): settle_cancel_after_isolation(s)
        else: enqueue_reserved_copy(s, t.payload)
    retire_transport_after_all_copies_owned_or_isolated(t)
```

先对齐每个请求的合法性、顺序与可接收容量。选择同键代表后仅吸收发射前已有信用的目标，**在物理读发射时冻结整个受众集合**。部分重叠或不同掩码按独立请求读取。每 VME 每沿给出一个已选请求，最多向 4 台各交付一份，不能把同机两位 owner 都计入同一扇出。每个入选目标有完整传输容量或可证明的分拍接收保证。先发者不等未来请求，错过者可从合法近端副本命中或重读。保底单播有独立可达的服务机会。

伪代码将选择和提交视为原子步骤。尚未给下游展示 valid 就无法分配时可回退。已展示的 valid 遭反压时锁住键、目标和信用直到握手或确认撤销，禁止在等待期间更换接收者。已受理者的交付不能丢弃。可选 Cache 回填没有空间时允许跳过回填。

每条记录按逻辑消费项维护待交付、已交付和已隔离集合。用本拍新增成功交付的集合计算 `popcount`，同一笔不能同时记交付和取消。传输层可在各副本均已转交有保障的队列后释放公共载荷。源锁只在对应消费者完成真实交接或确认撤销后减少。已交付后取消由本地引用结算，不能再扣公共计数。所有已选择路径的读者都结清才释放该版本，未走分支的消费者必须从计划中剔除。

**反压算例。** 两个目的 E0、E1 已预留槽。第一个沿 E0 接收，E1 背压，待交付集合仅剩 E1。第二个沿 E0 又 ready 也不得再次写入。第三个沿 E1 被取消，先确认该支路没有可迟到的有效写再撤销其义务。若 E1 从开始就无可预留空间，E0 独立启动。若 E0 与 E1 都是同一被取消 Task 的成员，按完整 owner 一并停止。

**驻留失效。** 匹配写入、物理版本终止、换代、复位先阻止新命中，旧引用独立结清。个人撤权只移除本人资格，不能误杀仍有效的共同副本。副本被替换可回到原 L1 重读，L1 对象被回收则须从合法 L2 版本重新搬入。

#### 3.3.3 读者何时真正退出

1. 编译器列出每个视图未来的真实消费者及最后使用点，包括普通 load 和 RVV。接受共享搬入或 READY 命中时，在发成功前保留该成员的读计划。将来可能补位但尚未承诺的成员不计数。对已承诺但尚未发起的读要保留保护，未走的分支在确认后注销。
2. 每个使用令牌走 `planned → in_flight → handed_off / isolated`，原子转换，无计数空窗。分片读到最后有效字节都被不可丢失的独立副本接收后才算交接。标量和 RVV 以真实读返回被接收为准，VME 保守取整行写入 G。可用按使用者的计数加未完成片段表实现，单个 Context 位不能区分该人的多次读取。
3. 回收前封住新的加入，检查填充/回包静默、所有计划及在途引用为零、无待确认撤销，失效所有可再命中的行副本。G 内已有独立数据可继续算。G 自身另等最后消费、匹配 VMERT 和零引用，AM 还须满足第 5.2 节。三种寿命互不替代。
4. 同组第九项在旧对象有效时可加入，重用槽号仍需重新授权。错过保留期必须重搬。最后一项未来可能重搬的工作结束或取消之前，父级不得释放 L2 源或允许原地改写。源版本不再合法时拒绝绑定，禁止从同址新内容补读。

#### 3.3.4 分发与订阅的区别

| 决策位置                      | 可合并的对象                                           | 已发出后才到达                                                                |
| ----------------------------- | ------------------------------------------------------ | ----------------------------------------------------------------------------- |
| Group 读 L2，向不同 Tile 分发 | 同一 l2_key 的已授权目标，各 Tile 已预留本地填充容量   | 不追加到已冻结的多拍传输，独立发起后续读。未交付目标仍持有来源保证            |
| 同一 Tile 的 MFE 入站         | 同一 object 和本地分配代次，不同 requester 独立 WAIT   | 可订阅在填充的完整对象。早到的数据已在目标 L1，无需重放。等所有字节可见再通知 |
| W4 从 L1 读行                 | 同一 resident 的相同字节范围、掩码及格式，受众已有信用 | 不追加到已发读。有效副本可用就取用，否则按合法视图重读                        |

同一 Tile 针对同一共享对象在 Group 层只占一个目的。Group 分发先查独立读权，再在局部窗口按最老请求优先、同龄轮转选最多 4 个不同 Tile，每 Tile 最多一份。信用不足、扇出受限或赶不上时每个未选请求保留独立资格。撤销一个 Tile 时逐分拍吸收其旧返回，其余目标仍获完整版本。若将来支持在途物理追加，必须能重放已发出的每个片段。

**跨层释放。** `input_released` 必须携带层级、消费者、对象版本与范围。L2 读返回在 L1 有不可丢失的独立副本后可解除该次交付的引用。若稍后仍需重取，保留独立的上层来源租约。每层先封闭新引用再回收，禁止可替换 Cache 成为唯一有效来源。快 Context 无须为凑组等待，只有空间确需复用且慢读者尚未取稳时才阻塞覆盖。

### 3.4 K Sequencer、AM 与结果路径

对应 R04、R05、R12…R15。每条活链保留已提交 K、下一可发 TK、已接受未提交的父操作、最后提交标记、结果掩码及数值配置。允许多个微操作在途时，发射游标与有序提交游标分别维护，返回按标签核销。只有当前段的有效区间已完整提交且没有悬挂的部分和写，才能声明段完成。这里一段对应一条矩阵指令。内部片边界只推进装入游标，指令提交边界才允许换链。跨段保留 FP32 部分和和所有 flags。

**AM 单向读出。** 最终 K 提交、所有相关累加写可见、读写子块无冲突、目标队列已有预留时才可读。完整块的主档读宽为 4 个 FP32/沿。每个片段进入流水时携带链、AM 代次、源坐标、有效掩码、目的布局和 flags 归属。在背压期间保持片段，直到后级接受。写侧按地址合成 32 B 服务行和 byte-enable，跨行分开，尾行可以部分写。禁止将无关 owner 的写合为一次无法精确结算的事务。

**128 bit 的物理组织。** [MT 映射](../../hardware/coral_nexus/patches/w3/0701-cu-am-datapath.patch#L432-L452) 和 [双 AM 使能补丁](../../hardware/coral_nexus/patches/w3/1203-cu-v4-n1-dual-bank.patch#L337-L363) 给出 `mt={0,am,r[3],c[1]}`、`sub={r[2:1],c[3:2]}`、`word={r[0],c[0]}`。一次选择完整的偶对齐 **2×2**，四字依次是左上、右上、左下、右下。两份 AM 共用一棵选片树。旧 [VTMV 组字](../../hardware/coral_nexus/rtl/vme/cu_am_readout.sv#L95-L128) 在树末选择一字并保留原返回次序，新路径一次取整片。同一读口按模式互斥或仲裁，PE 部分和读改写带宽保持独立。写同 subtile 时整片等待，禁止用读取旧值消除冲突。

每沿最多产生 8 B BF16。普通布局遍历同一对行的八个子块，分别累积到两个 32 B 行槽。转置按列对遍历并交换片内坐标。每 VME 给两份 AM 各保留 16×32 B 输出容量，每份按偶奇行分为两组 8×32 B 寄存器，各 1R1W，支持一对行同时带掩码更新及已完成行送出。同槽同拍冲突先停写入流水，跨界写按片段分别记 ACK。主档不另加行暂存。无冲突时 8 拍形成一对完整行。四台同时结束可能在同一沿形成八个待写行，单写路至少需 8 拍排清这批行，按实例轮转，不能让八行共用一个无缓冲 ready。

有效矩形从子块边界起算，数据拍数为 `ceil(M/2) × ceil(N/2)`。12×11 读 36 片共 144 个物理位置，仅 132 个有效，写 264 B。无效位置在进入算术单元前即被屏蔽。256 bit 对照同时选择两个相邻 MT 的 2×4 区域，需两路均无冲突、八路窄化和相应出队能力。读口不插入 PE 反馈环。

**输出算术合同。** 以 [W3 数值规格](../../hardware/coral_nexus/protocol/w3_numeric_profile_v1.yaml#L195-L206) 和 [独立 oracle](../../hardware/coral_nexus/verification/oracle/cu_v4_oracle.py#L479-L543) 为对照。记 `M` 为按已授权 TK 分组执行的 BF16 矩阵乘与 FP32 累加，`N` 为 RNE 窄化，`W` 为保位扩宽。乘积与累加遵循既定 ROD 规则。两次 TK1 不能替代一个 TK2。内部硬件可以用同一条流水传递数值，但必须分别产生各步规定的舍入和 flags。

| 路径          | 逻辑次序                                                                            | 首版硬件边界                                                                 |
| ------------- | ----------------------------------------------------------------------------------- | ---------------------------------------------------------------------------- |
| 直接输出      | `Y = N(M(A,B))`                                                                     | 主档在 AM 出口硬件 RNE，直接写 BF16 私有 Frame。v4 对照逐行经 VRF 和软件窄化 |
| Ex4 ReLU      | `C = N(M(A,B))`，`Y = N(fmax(W(C),+0.0))`                                           | VME 写 BF16 C，RVV 读 C 做 ReLU。中间写读全部计费                            |
| Bias 或 Scale | 先 `C = N(M)`，再按图执行扩宽、逐列加法或乘法、窄化                                 | RVV 或原软件，不给 VME 增加参数读路径                                        |
| Ex5 两阶段    | `C = N(M(A,B))`，`T = N(fadd_RNE(W(C),W(D)))`，`TK = transpose(T)`，下一阶段使用 TK | RVV 生成 T，原程序转置 T，VME 写回端只接 C                                   |

[现行 v4](../../hardware/coral_nexus/protocol/cu_program_policy_v4.yaml#L264-L269)限制 chain_acc 的直接消费者。[NAR-01](../../hardware/coral_nexus/protocol/w3_numeric_profile_v1.yaml#L450-L458)规定独立 RNE 边界和 NaN 结果 0x7FC0。新流水用硬件替代原 RVV 窄化，必须分别核对矩阵计算与窄化的 flags、异常屏蔽和每个 owner 的可观察结果。转换的物理位置变了，数值合同不变。

MAC 反馈路径不插入激活。两段部分和 −5、+8 的最终 ReLU 是 3，逐段截断得到 8。把 Bias 作为 AM 初值也会改变浮点加法顺序，初版不做该改写。FP32 直通后处理应另立数值合同与 oracle。

### 3.5 输出布局与转置

`dst_stride` 按字节定义。下式给出单块逻辑坐标 `(m,n)` 和元素大小 `e` 对应的地址。

```text
normal:     addr = base + m * dst_stride + n * e
transpose:  addr = base + n * dst_stride + m * e
```

二维目标独立检查行数、列数、正步长和最终写入范围。VME 的 base 始终属于本 Task 私有输出。全局块起点为 `(m0,n0)` 时，若父矩阵明确要求转置，L2 拼接使用 `n0 * dst_stride + m0 * e`，交换块形状及坐标。普通行序按第 4.5 节拼接。

**K-major 由消费侧定义。** 对 Y[M,N]，下一次把 Y 当左矩阵 A 时，新 K=N，要求 `A_view[n,m]=Y[m,n]`，用转置路径。把 Y 当右矩阵 B 时，新 K=M，`B_view[m,n]=Y[m,n]`，普通行序即可。若还需同时保留外部行序 Y，单次写回不能生成两个独立视图，编译器须显式物化另一份或拆步并计费。

| 候选           | 优势                                                   | 代价与否决条件                                                                             |
| -------------- | ------------------------------------------------------ | ------------------------------------------------------------------------------------------ |
| 交换 AM 读坐标 | 现有字读 mux 能表达行列选择，易做单字原型              | 宽读需并行列访问、掩码与冲突判断。若侵入 MAC 访问关键路径则放弃                            |
| 窄化后分块重排 | 解耦 AM 物理布局，合并连续目标写，只接 VME 窄化的 BF16 | 完整 16×16 BF16 暂存为 512 B，乒乓为 1 KiB，另计端口与元数据。局部转置需证明所有边界和拼接 |
| 跨步写入       | 面积对照，简单地址生成                                 | 稀疏 byte-enable、多次访问同服务行和 bank 冲突可能吞掉收益                                 |

主档沿用 AM 的 2×2 读口，交换遍历和片内坐标，用两行打包。若时序不满足，比较窄化后分块重排。对新设计可试 `bank = (m+n) mod 16` 的斜向映射，使同一行或同一列的连续元素命中不同 bank。它不能证明与 PE 的多读多写并发无冲突，必须检查全套访问矩阵、旋转网络和时序。这里的 bank 是 AM 内部物理分片，区别于两份逻辑 AM 和 W4 的 L1 bank。

**Ex5 的关键限制。** [原汇编](../../hardware/coral_nexus/kernels/library/cu/cu_n4_matmul_add_matmul.S#L13-L26) 在矩阵结果之后还要读取 D、执行 Add 并舍入。仅有 AM 转置 Store 无法直接消除这段程序的标量转置。首版保留原 Add 与转置，独立 Layout 及 RVV 接口留待后续。必须用下一阶段真实读取的 512 个 BF16 元素证明 TK 排列。

## 4. 接口与软件合同

### 4.1 提交接口与状态所有者

下面采用逻辑字段，队列深度按第 6.0 节。此处不分配 opcode、CSR、位号或 wire ID。所有可变长度、上界字段必须能在执行前独立检查。拟议请求接口的接受点均为 `valid && ready`，等待状态中请求方保持身份、范围和载荷不变。

编译器按 SSA 值、别名及实际写入范围证明不可变版本。对象及子视图、成员清单、依赖和释放计划属于必需语义。可选的 `reuse_group`、`expected_fanout`、`streaming` 只影响候选排序与回填策略，不能凭提示共享、超额授权或跳过真实依赖。可插拔后端声明能力、接受逻辑请求、兑现资源预留、分别报告可见性和完成。RVV 只需自己的状态和 flags，不能被强制申请 AM。

| 接口                   | 请求的必要信息                                                                                      | 接收承诺和完成条件                                                                                            |
| ---------------------- | --------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------- |
| `MATRIX`               | execution、逻辑链、序号、first/last、形状与完整 K、绝对 K 起点和长度、片/TK 计划、A/B 视图与版本    | 首条原子绑定、seed 一次。后继匹配原 AM 与连续 K。每条独立接受且有序提交，首条绑定链事件，仅末条可触发正常成功 |
| `MATRIX.last` 内含字段 | 私有输出视图、基址与步长、有效形状、布局、数值合同、事件引用                                        | 与末条同时验证并接受，触发一次内部 Drain/Store。仅在全部写可见并结清必要义务后 END                            |
| `MOVE2D`               | owner、方向、源和目的视图、相对起点、两边行距、每行字节数、行数、可选共享对象或父结果引用、逻辑事件 | 入站可共享，出站限自身子矩形。每人每个描述符完成一次，物理行应答不增加逻辑终态                                |
| `BLOCK_RESULT`         | piece、终态、实际覆盖、出站完成和隔离证据                                                           | 父级去重收集，成功块只能证明本块。整图判定见第 5.4 节                                                         |
| `READ / FILL`          | 源权限、物理服务行、有效字节、订阅者键、回包 tag                                                    | 请求、响应、每条支路交付和 RAM 写入独立结算                                                                   |
| `STORE / VISIBLE`      | 链、目标范围、片段、有效字节、载荷、事务号                                                          | 每个已受理片段收到精确的可见或错误应答，禁止推测成功                                                          |
| `WAIT / CANCEL`        | 完整事件键或待取消 owner、代次、原因                                                                | WAIT 仅消费一次有效终态。取消禁止新提交并单独追踪已发义务直至可回收                                           |

一条 `MATRIX` 表示一条架构矩阵指令，可引用预验证的静态表和有界迭代索引。开链、seed、最终排空和 END 属于硬件内部动作。单次短链同时置 first/last。首条即从静态计划绑定本链事件与归还键，预留最终目标与结算资源，尾条必须与该计划一致。新模式不要求额外 OPEN、STORE 或逐行发令。描述符准备、循环、MOVE、WAIT 另计。旧版仍遵守 [SELECT](../../hardware/coral_nexus/protocol/cu_operation_v2.yaml#L32-L41) 和原 `CHAIN_END` 规则。

### 4.2 Descriptor ownership 与 patch_mask

沿用 [主规格 patch 责任边界](../ELENOR_Architecture_Design_v1.md#L1501-L1516)。以下 `patch_mask` 表示允许修改的**逻辑字段集合**，未列字段默认只读。本稿冻结字段级写权限。二进制位号由独立协议版本分配。

| 字段集合                                                                 | 唯一写方                                      | 可变时点与约束                                                                    |
| ------------------------------------------------------------------------ | --------------------------------------------- | --------------------------------------------------------------------------------- |
| 精确 shape、块坐标、布局、TK、数值图、共享成员与子块、读计划、矩形写集合 | 编译器                                        | 构建时固定，运行态 `patch_mask = ∅`                                               |
| 目标 capability、版本、独立 commitment、槽位地址和程序身份               | Loader                                        | 安装时绑定并校验，双槽一起发布。已安装快照不可改                                  |
| Task 身份、Context、binding 基址、Frame 代、驻留 epoch                   | Runtime 与 W1 按字段分工                      | Runtime 绑定实际存储，W1 授予 ticket 与驻留身份。不得写入矩阵数值控制位           |
| 指令表索引、当前循环序号、经证明的片偏移                                 | UCE                                           | 仅可按已安装的仿射计划推进并快照。不得重选 tiling、输出坐标、K 分组或共享成员     |
| VME/AM 映射、内部 group、回包标签、物理仲裁状态                          | Cluster 与 Local 按字段分工                   | 映射只由 Cluster 生成，组进度只由 Local 推进。均不在软件掩码中                    |
| L2 传输游标、真实完成应答、故障与结算状态                                | MFE、W4、W6 各自负责                          | 不允许软件 patch 完成状态或通过观察数据反向控制执行                               |
| 共享对象分配与版本、物理租约、父输出代次与成功位                         | 父服务及 Tile 管理器按职责持有                | 绑定时核实真实 handle，执行中仅按已验证状态转移。程序 `patch_mask = ∅`            |
| GC 槽约束、Tile mask、只读域、可选局部性提示                             | 编译器声明策略，Loader 绑定实际对象并核验 pin | 权限、版本、输出分工和固定映射的运行态 `patch_mask = ∅`。禁用提示须保持结果及进展 |

对非空的 R×C 视图检查 `last_exclusive = base + (R-1)*stride + C*e`。首版要求正步长、`stride >= C*e`、BF16 对齐，扩展精度计算乘加并逐项检溢出。再核对实际有效区间、可访问字节、栈、生产者版本和目标写入唯一性。A 为 K×M、B 为 K×N，转置后输出为 N×M。稀疏 mask 的证明不得仅靠外包围区间。无法证明无害别名则拒绝该映射或在编译时显式物化临时缓冲。

### 4.3 编译器与 Loader

1. 先精确匹配已编译形状，确定 M/N 输出块、完整 K、合法 TK、数据布局与静态读写集合。32×32×32 分成 2×2 个输出块，四份 Task 可使用同一程序、不同参数和各自进度。编译器选并发上限、组、地址条带和预取起点。硬件在合法集合中按实际就绪顺序安排。不能通过改变乘加次序规避 bank 冲突。
2. 在 [资源映射](../../pipeline_validator/compiler/resources.py) 和 [Frame 校验](../../pipeline_validator/package/cu_frame.py) 一侧分别计算目标预算、Frame 活区间、stack 和别名。为私有输出、共享填充、许可表、打包、转置暂存、终态与应答队列计费。不要把预留空间当成已交付数据。
3. 由 [操作数投影](../../pipeline_validator/package/cu_operand.py)、[生命周期](../../pipeline_validator/package/cu_lifetime.py)、[数值图](../../pipeline_validator/package/cu_values.py) 和 [进展审计](../../pipeline_validator/package/cu_progress.py) 的新版本校验器联查程序 CFG、值/事件图、未来生产者、持有资源与释放路径。循环可用仿射区间及计数证明，拒绝不受限循环和区间溢出。
4. 维持 `compile_program → CompiledProgram → load_program → LoadedProgram → Simulator.run` 边界。W5 安装时独立重建两槽的访问窗口、目标能力、绑定、程序代次与表。遵守 [入口门控](../../hardware/coral_nexus/rtl/top/cu_v4_entry_gate.sv#L20-L26) 的同槽、同身份约束。若 B 槽有误，A 槽也不得部分生效。
5. v4 的 policy 7,888 B、执行表 12,008 B/槽和文本 4,096 B/槽是 [三个独立上限](../../hardware/coral_nexus/protocol/cu_program_policy_v4.yaml#L55-L68)。新增字段须给出新的最坏尺寸、构建验证、ABI 能力发现与版本化拒绝向量。不能借用空余字节绕过冻结。回退在编译选型时完成，对已装载的未知语义硬拒绝。

**新目标的能力与补丁边界。** 目标生成器提供 C、N、每实例 AM/输入组数、每 Context 链上限、程序槽数、支持的服务形态、最大在途量及终态容量。静态承诺进入新版本能力摘要，编译器只能选已声明的形态。还要公布矩形上限、可用布局、共享对象容量和每指令 K 上限。运行时仅在编译方案内选择合法入口、实际绑定及驻留槽。物理 bank 选择、路由、终态上限和通路宽度的 `patch_mask = ∅`。仅用于调优的延时、仲裁损失和活跃掩码另记测量配置。改变布局、授权、承诺预算或指令语义必须重做目标校验。

新映像实例化时对每个 owner 独立校验 program 引用、Frame、栈、当前 phase 和所有未来的释放路径。对 [动作表地址](../../hardware/coral_nexus/protocol/cu_operation_v2.yaml#L20-L23) 与 [事件槽](../../hardware/coral_nexus/protocol/cu_carriers.yaml#L80-L84) 保留逻辑编号边界。旧 32/32 的局部编号不能直接寻址全 Tile 的 40 个终态。静态表索引与 owner 私有动态有效位分离，用 `(owner, local_event, generation)` 映射到已预留的终态。发生并发超预算时编译器应分期，Loader 对仍然超额的声明拒绝安装。

新目标沿用每槽 32 个静态动作编号和 32 个局部事件编号的编译上限。循环按模板复用编号，实例用 owner 与代次区分。单个编号重用前须结清旧义务。上限不代表可同时占 32 个物理终态。两槽各 4,096 B 文本，合计 8 KiB ITCM。32 KiB DTCM 是链接窗口大小，不是 W4 的总物理容量，不能把两者相加。新表单独核算，实际序列化长度及校验向量在新 ABI 评审中验证。

**尾块与未登记形状。** [现有尾部补丁](../../hardware/coral_nexus/patches/w3/1102-cu-tail-am.patch#L29-L49)带有 TM、TK 和 VL 限制。已登记形状必须有目标合法的 TK 计划和坐标掩码，或编译时选择等价的通用实现。仅在原计划规定时用 TK1 处理尾 K。无效输入在浮点分类前屏蔽，不能依靠补零消除 sNaN 或越界读。未知 K=190 在只有 128/256 的目标上提前拒绝，提供已编译的 190 后重新提交。Framework 可另行组织 JIT。

### 4.4 软件实例

**固定分段策略。** 完整 K 为 1…65,535。当前指令长度取正数且不超过 256。编译器对混跑、共享双窗和无法证明整段保活的程序使用 32 上限。已知只占用至多四个并发矩阵 Context、每条链能取得独立 PE 且指令覆盖的所有输入在首个 TK 前已有保障时，按上限 256 合并。两种计划都按已确定的 TK 序列贪心取不超过上限的最长前缀，内部片同法取至多 32。不能拆 TK2，不能任意改用 TK1。若最小合法 TK 仍无供数保证，编译时另排搬运或拒绝。运行中不根据瞬时空闲改写指令。长指令遇后来者仍须执行到本条结束。

计数器按实际数量存储。M/N 各 5 bit，K_total 与段序号各 16 bit，K_cmd 9 bit，K_slice 6 bit。K 起点与长度以至少 17 bit 求和再校验，禁止先回绕再比较。仅在已验证的合法形状内使用。每片按 TK 边界切分，混合 TK 计划遇跨片边界可少装一项，不能假设所有计划恰为 `ceil(K_cmd/32)` 片。片数上界按最坏 `ceil(256/31)=9` 预留 4 bit。

下例是行为伪代码，不分配汇编编码。输入为 K-major BF16，两侧各 256 行，每行 32 B，全部在 L1 并已完成各自的入站 WAIT。使用全宽合法 TK2。两种程序都是主档必验项。

```text
# Plan A: K_cmd_max = 256, all eight slices protected
submit MATRIX(chain=7, seq=0, first=1, last=1, k_total=256,
              k_begin=0, k_count=256, tk=2, A=A, B=B, out=Y, event=y)

# Plan B: eight commands, no intermediate drain
for s in 0..7:
    submit MATRIX(chain=7, seq=s, first=(s==0), last=(s==7), k_total=256,
                  k_begin=32*s, k_count=32, tk=2, A=A, B=B,
                  final_fields=if_last(out=Y,event=y))

# Common success path, Y is the private top-right 16x16 block
await y
z = submit MOVE2D(src=Y, dst=Y_l2+32, src_stride=32, dst_stride=64,
                  row_bytes=32, rows=16, direction=out, piece=top_right)
await z
report BLOCK_RESULT(piece=top_right, success=true)
```

A、B 引用整段首址。第 s 条短指令偏移 `s×32×32 B`，禁止再叠加一次绝对 K 偏移。两种计划均为 65,536 MAC、128 个 TK2、一次 seed 和一次结果窄化。A 的 8 片内部无换人，B 可在 7 处换人。B 的下一条无需等待本条执行结束，若命令位满只停车本 Context。被接受的命令与未来源引用必须在取消时一起结清。

若 L1 只有两片可用，使用计划 B。UCE 对片 s 的 A、B 依次发入站 MOVE2D 并各自 WAIT，遵守每 Context 同时一个读 MOVE。命令引用当前片视图，片内从 0 开始，绝对 K 只用于检查链连续性。循环可在计算 s 时装入 s+1，重装 s+2 前等待共享管理器释放被复用的 L1 位置。指令的隐式输入释放由硬件记录，不能等待整链 END 才允许换片。每个成功路径都需补齐预留、phase 结束和退休，失败转第 5.4 节。

### 4.5 二维搬运与父级拼接

**输入布局。** 搬运只复制行内连续字节。若 L2 提供完整行序的 A_pack[K,M] 与 B[K,N]，每块从列 m0、n0 取数，两侧 L2 行距为 2M、2N，L1 可压紧为 32 B。若只有普通 A[M,K]，两行 `a b c`、`d e f` 无法通过只调行距变成 `a d`、`b e`、`c f`。要求上游提供已打包视图，或由编译器显式安排合法转换。32×32 BF16 的 A 整体额外物化需 2 KiB 目的空间，单次读写各 2 KiB，冷态测量单列或按真实复用次数摊销。若要求对任意行序输入用一条命令完成转置，另需行列重排或读侧 gather，超出本次 MOVE2D。

对每个非空矩形，分别形成以下有效区间。基址、行数和两个行距均在提交前完成宽整数检溢出和实际权限校验，含末行。两端行距均不小于 row_bytes，BF16 对齐。禁止未证明的别名。行内按服务字和条带拆分，传输范围不得扩展到未授权的邻块。

**MOVE2D 边界。** 主档接收 1…256 行、行长 2…32 B 的偶数载荷。非矩阵大行由编译器合法切矩形。行数及行长分别用 9、6 bit 容纳满值。相对起点和两端行距独立取无符号 32 bit，均按 2 B 对齐，行距范围为 `[row_bytes, 0xfffffffe]`。两侧分别以 64 bit 计算末端开区间，须不超过绑定长度和 2³² B，叠加真实地址后再核对地址域和物理别名。单命令至多 8,192 B 有效载荷。

两端按 32 B 服务边界的并集切分，64 B 的传输容器不能覆盖未授权字节。32 B 行每端至多跨一次，最多 3 段。两端行首对 32 取余依次为 2 和 4、两行距均为 32 时，每行切成 28、2、2 B，共可出现 768 段。按行游标和片内偏移推进，若聚合计数需 10 bit。每条在途记录保留两端应答，不能把单端已完成当作整条完成。

```text
src[r] = [src0 + r * src_stride, src0 + r * src_stride + row_bytes)
dst[r] = [dst0 + r * dst_stride, dst0 + r * dst_stride + row_bytes)
Y_l2_start = Y_l2_base + m0 * Y_l2_stride + n0 * 2
```

| 普通行序 32×32 BF16 | 块原点  | 首行偏移 B | 第二行偏移 B | 末行区间 B  |
| ------------------- | ------- | ---------: | -----------: | ----------- |
| 左上                | (0,0)   |          0 |           64 | [960,992)   |
| 右上                | (0,16)  |         32 |           96 | [992,1024)  |
| 左下                | (16,0)  |       1024 |         1088 | [1984,2016) |
| 右下                | (16,16) |       1056 |         1120 | [2016,2048) |

每个私有源 16 行、每行 32 B、源行距 32 B、目标行距 64 B。由 64 条逐行指令降到 4 条矩形指令，仍有 64 个逻辑行和 2 KiB 有效输出。一个物理记录保存两端游标、剩余行、未确认片段、失败和隔离状态。每个片段有行号和范围，禁止乱序应答重复增加已覆盖字节。末行发出后仍等全部真实 ACK，成功或失败只给一个逻辑终态。入站同理，完成须在 W4 可见之后。

**覆盖证明。** [旧发布检查](../../pipeline_validator/package/cu_values.py#L1577-L1594)要求每个可写 binding 的连续区间无缝完整。新包由父级登记预期矩形集合，每个 Task 仅获授权写自己的行区间。编译时按父坐标验证，装载时用实际物理映射重做别名和范围检查。对每一行按起点排序，从行首开始逐段检查下一起点等于当前终点，尾端等于有效行末。padding 不可写。相邻分块的包围盒可以重叠，真实字节不相交。右块从第 15 列开始会每行重叠 2 B，并在最右侧漏 2 B，必须在任何写入前拒绝。运行中核对回执行集合和已批准的计划，成功条件见第 5.4 节。

**父记录放置。** Group 发布服务持有 32 个父记录，P0 由相同容量的父模型提供。先分配父记录及目标空间，再接收该图的第一块。编译期按输出坐标生成无洞、无重叠的块序，范围为 1…65,536 块。每个父项有独立的父代次、16 bit 块索引、17 bit 期望总数与已完成前缀长度，以及 64 个 2 bit 状态位，分别表示未派、在途、成功、失败。仅状态阵列为 `32×64×2/8=512 B`。合法末窗由总数和窗口起点推导。目标范围、代次、身份及故障另计。

块数上限只规定计数能力。65,536 个 16×16 BF16 满块需 32 MiB，超过本档 L2 容量，必须在准入前拒绝。A39 用缩小的合法块或父服务单测验证计数上界，另验满块容量拒绝。64 块为同时追踪量，不能按一窗大小估计全图占用。

每窗以连续 64 个 piece 为上限，可乱序收齐，每个子任务成功交接回执后独立退槽。窗内全部预期块成功并结清后，原子推进前缀、清空状态并按需开启下一窗。窗口外的请求不占用子槽。后窗不得作为前窗的必需生产者，编译器和 Loader 联查这一点。旧窗重复回执经全键和尝试代次检查后丢弃，不得按低 6 位索引落到新窗。全图只在第 5.4 节条件满足时发布。此方案用跨窗等待换取固定状态开销，65 块时必须等待前 64 块，不能靠父记录换代绕开。

## 5. 数据流、时序和进展

### 5.1 一条链的状态机

主状态按下列条件推进。输入预取、结果返回、未完成写和取消是独立账目，不能压缩成单个 busy 位。

| 状态     | 进入和退出条件                                                                          | 仍持有的关键资源                             |
| -------- | --------------------------------------------------------------------------------------- | -------------------------------------------- |
| 待授予   | 授权通过后等待可满足的整组请求，取消可直接撤销未受理项                                  | 候选槽、已经由 W1 承诺的预算，无部分物理授予 |
| 已绑定   | 原子获得绑定和返回预留，执行一次 seed                                                   | AM、链引用、输出和终态保证                   |
| 累加中   | 按合法 TK 计划发射。仅指令提交后可以切换，下一段必须连续。最终 commit 后转排空          | 原 AM、在途标签、未完成输入引用              |
| 排空中   | AM 读与窄化及布局打包各自握手，最后片段离开仍需核对存储可见性                           | AM、片段队列、目标覆盖账                     |
| 等待结算 | 本链计算、输入、输出、冲突访问与必要 MFE 依赖结清，执行 END，持久化 W6，并消费对应 WAIT | 绑定和本链尚未释放的义务                     |
| 已关闭   | 旧访问、终态与 WAIT 满足释放谓词，AM 才能重开。phase 和 Task 另行结清                   | 后续仅保留确有必要的上层引用                 |
| 取消排空 | 任意未完成状态都可转入。禁止新工作，已受理部分逐项结清或确认隔离，完成错误与取消协议    | 按原身份保持在途账目，不能提前重用           |

**C8 的三路交叠见证。** 同一台 VME 绑定甲、乙两条链，甲一条 K=32，乙两条 K=32 且第二条已获接受。下表按可重叠的相对窗口描述，不规定固定拍数。窗口 2 只借用已释放的输入组，甲的 AM 及输出义务仍由甲持有。

| 窗口 | Load                   | MAC             | Drain/Store      | 资源条件                                                             |
| ---- | ---------------------- | --------------- | ---------------- | -------------------------------------------------------------------- |
| 0    | 甲第 0 片 → G0         | 空              | 空               | 甲已获 AM0，输入版本就绪                                             |
| 1    | 乙第 0 片 → G1         | 甲 → AM0        | 空               | 乙已获 AM1，输入处于另一组                                           |
| 2    | 乙第 1 片 → G0         | 乙第 0 片 → AM1 | 甲从 AM0 输出    | 甲的 G0 最后消费与旧引用已清。观察同沿真实 RAM 写、有效 MAC 和 AM 读 |
| 3    | 后继任务仅在获授后填充 | 乙第 1 片 → AM1 | 甲完成写回并结算 | 乙不改绑。甲若有欠账，AM0 继续关闭新授予                             |

### 5.2 五个容易混淆的释放点

1. **输入源释放**。外部源先完成入站 MOVE、W4 写可见、W6 成功与匹配 WAIT。本地源先证明真实写覆盖及所需前驱结算。每一生产版本在已承诺读者全部交接或确认撤销后才可复用地址。潜在组成员不占 L1 引用。共享对象的物理就绪与各成员自己的 W6、WAIT 分开检查。提前 phase 不能因后续 phase 尚未读取而一直不能结束。长期源锁留给独立的版本表持有。
2. **链 END**。只等待本链精确计算区间、读出和写回、目标冲突与因果 MFE 依赖。无关预取、兄弟链、对端 Task、等待本次 END 才能提交的出站 MOVE 都不属于必等集合。参照 [END 判定](../../hardware/coral_nexus/rtl/top/cu_v4_end_gate.sv#L1-L21)。
3. **AM 重开与 phase 释放**。同 bank 新开需要先前引用结清、旧 END、持久 W6 和匹配 WAIT。phase 释放另查同 phase 相关操作和旧访问。任何局部空闲位均不能单独触发归还。
4. **最后一次矩阵使用**。只在声明的最后 phase、全部相关 WAIT 成功、无悬挂选择/操作数/AM/返回且后续矩阵入口已经关闭时，向 W1 发送带 ticket 的功能回执。重复回执幂等，错误代次零归还。Ex5 第一阶段不能归还全 Task 配额。[既有回执规则](../../hardware/coral_nexus/protocol/cu_v4_control_and_probe.yaml#L58-L91) 仅适用于其声明的 C2 范围。
5. **对外完成与退休**。Frame 可见只授权合规的本地读或出站 MOVE。一个子块在全部 L2 写确认、W6、WAIT 及本 Task 义务结清后向父级交付回执，父级收妥后可独立退休。整张矩阵仍需第 5.4 节的发布判定。

### 5.3 资源守恒与死锁反例

**基线预算。** 对 C2 的每个活跃 Task，p 为尚未归还的实例对配额。现有 `sum(p) <= N`、`sum(4 + 2*p) <= 2*N + 8`、`active_tasks <= 2`。最后使用只归还 p 个实例对和 2p 个矩阵终态信用，4 个基础信用保留至退休。禁止将这套公式直接套到每 AM 独立持有或 8 Context 的扩展。

**C8 的预算。** 新目标保留 [基础终态的含义](../../pipeline_validator/cosim/cu_budget.py#L99-L106)，改为逐 Context、逐链计费。设 `A` 为已承诺且尚未释放基础配额的 Context 数（包括已占预算的准入保留），`L` 为未归还的单链名额数，`X` 为额外独立终态需求。

```text
0 <= A <= 8
0 <= L <= min(A, 2*N)
live_AM[e] <= 2, live_chain[c] <= 1
T_required = 4*A + L + X
T_free + T_reserved + T_occupied = T_capacity
```

每个 Context 一读 MOVE、一写 MOVE、一个 phase、一个 Task，另给需要矩阵的 Task 预留一份链终态。主档 `X=0`，段和 Store 使用内部进度与应答槽，最终只有一次链终态。八路全矩阵时需 40 份，固定分成 8 组各 5 份的可靠记录，满计数至少 6 bit。32 份基础与 8 份链分别跟踪，映射到本地记录时处理同沿返回冲突。预留可转占用，WAIT 后同一 Task 可复用，不能再加算一次。对新独立可见的分段事件、故障或取消通知，若不能互斥复用原记录，必须增配 X 或拒绝该并发形态。传输标签、故障保留和返回 FIFO 也需独立可兑现。

W1 对矩阵任务保留一个逻辑名额，Cluster 到首条矩阵指令获授才选具体 AM。单一链关闭并满足第 5.2 节后可以释放物理槽，不能在同一名额下有两个未结清的链。最后使用回执按新版本只归还本 owner 尚持有的链名额，基础四项仍到退休或确认隔离才还，禁止套用 v4 的 `2*p`。常规结束和取消争用同一个 ticket 结算位。MFE 及 W4 的端口、请求缓冲和旧代应答另行记账。每个 owner 有独立的后继指令位置。即使全部 AM 已分配，释放也不需要新链、新程序槽或同伴主动配合。

**主档映射。** 在分时模型中分开记录驻留 AM、输入组、可执行 PE、返回槽、写队列及终态。每项资源按物理可达域校验 `free + reserved + occupied = capacity`，保留和占用互斥。对新链，同时找到兼容映射与完成所需资源，任一失败均不落部分 grant。每条已接受且活跃的链至少保留一个可提交后继或结束请求的位置。短任务不能挤占已承诺的释放路径。C8 禁止同一 Context 持链等待嵌套短任务。编译器须把无依赖短任务提前或推迟。若一条链依赖另一 Context 的工作，准入前要证明该工作已有可达资源和完成路径，否则拒绝这个计划。

**新增账本。** 对 C8，当前状态之外固定 8 个后继命令位。按每个 Context 一个在途读 MOVE，最多 8 个逻辑等待者可指向一个物理填充。MOVE 完成后读计划继续存在，不能借用已回收的事件槽保存读权限。八个链终态不能兼作行 ACK、组播支路、共享对象或父记录。父级使用独立表，不占 X，准入分别验证每项的峰值和释放路径。

**无环供数策略。** 编译器按共享组规定 K 窗口获取顺序，在准入时为合法的前进单元原子预留所需 A+B 空间或确认已有同版对象。物理 MOVE 仍可依次发出。不能先占最后一块 A 再等无法分配的 B。跨组依赖检查全局顺序。获得 PE 前，以逻辑元素与版本逐项检查输入覆盖。已交接者持有该指令独占的有效 G 副本，未交接者仍有受保护且已就绪的 L1 版本。交接时原子转移责任，二者并集须覆盖本条全部有效输入。旧 L1 可在交接后回收，启动时按 G 标签核对已交接的数据，不重查已释放的 L1 代次。每条指令还需一组可推进的 G 和必要返回位置，G 在本片实际消费完并结清后可依次重填。快方等空间时不持 PE 或占用慢方最后一笔请求/回包机会。预取只用剩余资源。若静态方案不能证明前进，先减小窗口、减少并发或改为私有输入，再重新验收。

| 反例                 | 如何形成闭环                                                                      | 应采取的措施                                                                                                                                 |
| -------------------- | --------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------- |
| 长链占满             | 每条长链持 AM，等待另一个无 AM 可用的短任务，短任务完成后长链才结束               | C8 拒绝同一 Context 的嵌套请求，跨 Context 依赖在持有前验证可达性。只留一个全局空 AM 不足以证明可达                                          |
| 八路都等第九个生产者 | 八个已驻留消费者均已停车，它们等待的生产者需要新的驻留槽、父租约或程序映像        | 编译器与 W1 核对跨 Task 依赖，优先使生产者可运行或预留其完整资源。若生产者尚无可达路径，禁止最后一笔会封闭等待环的准入。仅靠 RR 无法解除此环 |
| 队首挡住释放         | 新链排队等待 AM，唯一能释放该 AM 的续段或 END 被堵在其后                          | 独立提交槽和返回通路，允许不同 Context 间绕行，编译期拒绝同程序不可达的释放序列                                                              |
| 读合并等待未来       | 当前读等另一 Context 加入，后者正等当前任务发布                                   | 不为凑组等待，独立单播有保底服务                                                                                                             |
| 预取占满返回         | 预取占满终态或写入槽，AM 排空没有空间，预取又等 AM                                | 对已接受链保留归还路径，预取只借用非保留容量。对源、响应和写端独立仲裁                                                                       |
| 长指令困住慢链       | 快链持 PE 等第 3 片覆盖第 1 片，慢链要先使用同一 PE 消耗旧 G，才有位置取完第 1 片 | 指令内输入必须全部可用。两片滚动用短指令并在边界让行。不允许依据下一片大概率会到就开算                                                       |
| 反向占位             | 两链各占最后一份 A 或 B，等待另一份输入才消费                                     | 以合法进度单元整笔预约，统一窗口次序，慢方保留 G 和 W4/MFE 服务                                                                              |
| 父级占满子槽         | 前八块已写 L2 却各持 Context 等整图发布，第九块无法启动                           | 父级保存可独立退休的回执，终态和表项计入准入，已交付者不等整图                                                                               |
| 一次授予两处等锁     | 已预留源锁等待目的写，另一链持目的写等待同一源的旧读者                            | 将源版本、目标重叠区、WAIT、可达 PC 和资源预留纳入同一等待图，拒绝环或按一致顺序整体取得                                                     |
| L2 唯一副本占满      | GC[0] 必须等 GC[1] 读完唯一副本才可回收，GC[1] 却需要该空间才能准入               | 准入前同时兑现读者及完成资源，或先有保证地写出并在新位置重取。禁止无后备覆盖，缺条件时拒绝该计划                                             |

**可证明边界。** 在无外部服务假设下检查不丢失、不重放、不越权、载荷稳定与有限容量。另在输入最终可用、已受理事务最终得到有效应答、终态消费者最终接收、公平授予及有限程序的假设下验证活性。不要把“所有内部等待最终解除”写成前提。按每个可达非终止状态建立等待边，排除无可服务出口的闭合集合与公平调度下的无限循环。先在缩小配置中穷举，使用错误变体确认能发现上述环，再分别证明局部不变量和跨模块组合假设。给出覆盖上限及未证明部分。

### 5.4 取消、错误与复位

保持 [既有搬运账本的时序语义](guides/T004_ledger_refinement.md#L7-L23)。取消先与完整 owner 比较，冻结新提交并清理尚未发射的候选。已启动的复合访问继续完成必要片段或收到下游明确隔离确认。每项仅结算一次。已有物理终态不得被事后改写。[MFE 同拍结算与写 ACK](../../hardware/coral_nexus/rtl/memory/mfe_top.sv#L64-L83)允许物理写记为 COMPLETED。新版本单 Task 主动取消若在本人逻辑成功提交前或同拍生效，本人只收到一次取消，不得成功唤醒。已锁存的成功不倒改，后到取消不得再次结算。物理 ACK 先独立吸收。已锁存逻辑终态保持不变，未结算时同拍优先级固定为已确认故障、有效取消、成功。故障与取消都封锁发布，必要隔离未完成时先锁存原因，待结清后仅报一次。

已写入的部分 Frame 字节不做无依据的回滚承诺。失败时封锁相关结果发布，等待写入静默、失效或重新初始化后才允许复用。局部取消不得篡改未取消订阅者的载荷。若触发已有 Group fail-stop，按 Group 协议扩展取消范围。复位必须有跨 epoch 的链路静默或隔离证据，仅清零 tag 计数器不能隔离旧回包。

**开链后提前取消。** 若末条尚未提交，取消结算器直接使用首条已绑定的链事件，阻止继续接单，逐项隔离已接受但未执行的后继和在途写。以持久失败及取消确认替代成功路径的 END 与 WAIT，原归还键只消费一次。不得等待未来末条或被取消程序继续发指令。

**订阅取消。** 只终止指定成员的后续发射并注销其未开始的读计划。已发的支路要逐笔确认交接或隔离。还有其他成员就继续物理填充，独立发终态。最后一人取消时关闭加入，停止新的物理行，已接受的写等 ACK，旧读回包吸收，再失效未完整对象。严重错误按[原有故障范围](contracts/execution.md#L11)处理，禁止承诺硬故障下仅局部取消。

**整图发布。** 父记录持有目标分配与代次、静态应交付块集合、已完成前缀与当前窗块状态和粘滞失败标记。成功回执仅在对应子任务确定成功、写覆盖与 ACK 齐全、无可推翻它的未结义务后锁存。重复的相同回执幂等，冲突或伪造回执报错，旧代不得增加成功数。全部期望块成功且父级未取消时，原子地将唯一版本转为可见。跨 Context 的后继只能在此后从 L2 重新获得合法输入。

任一块单独取消或失败即关闭成功发布。不要据此取消其他任务的共享读权。未接收的工作可停止派发，已接受工作应安全结清，剩余等待须得到明确的撤销或错误通知。父级在所有旧写和引用静默后只交付一次失败，不补算、不撤销已落地字节。原地址复用前建立新代，完整重试。若父级要在任一子项失败时也继续派发其他块，须另证资源可达性。

**事件的可见范围。** 私有 Frame 的本地可见仅允许同 Task 后续访问。目的层 `store_done` 说明该范围完成搬运，父记录验全后才可发整张 `output_ready`。每个 Task 的 done、failed、cancelled 互斥。独立已发布对象可超出生产者寿命。架构稿提出的 Frame 就地转只读留作后续。采用前须撤销所有写别名、排清旧访问、转交容量和版本责任，且不得复用仍被引用的槽。

## 6. 配置与性能模型

### 6.0 工程冻结表

**`cn_c8_n4_v0` 是首版实现基线。** P0 采用下列单 Tile 参数并使用父服务模型。G 复制四份同样的 Tile 并接上一个 Group。E 独立命名，给出与本表的差异。第 6.1–6.7 节的扫描点、反例、估计和旧版参数不能覆盖本表。以下 YAML 仅定义文档内的工程合同，不是现有 provider 可加载的目标文件。

```yaml
profile: cn_c8_n4_v0
tile:
  contexts: 8
  uce: 1
  issue_lanes: 4
  matrix_accept_per_edge: 1
  rvv: 1
  vlen_bits: 128
  vmes: 4
  program_slots: 2
  actions_per_program: 32
  logical_events_per_program: 32
  text_bytes_per_slot: 4096
  itcm_bytes: 8192
  dtcm_link_bytes: 32768
  rob_per_ctx: 16
  scalar_lsu_per_ctx: 16
  fetch_inflight_per_ctx: 2
  chains_per_ctx: 1
  commands_per_chain: 2
  terminal_per_ctx: 5
  extra_terminals: 0
  scheduler: strict_ready_rr
  cluster_grants_per_edge: 1
  protect_after_misses: 8
  local_reuse_generation_bits: 32
vme:
  m_max: 16
  n_max: 16
  k_total_max: 65535
  k_cmd_max: 256
  k_slice_max: 32
  k_mixed_default: 32
  slices_per_cmd_max: 9
  am_slots: 2
  fp32_bytes_per_am: 1024
  input_groups: 2
  bytes_per_group: 2048
  operand_fill_bytes_per_edge: 32
  am_read_bits_per_edge: 128
  rne_lanes: 4
  transpose: swap_2x2_coordinates
  bf16_rows_per_am: 16
  output_row_bytes: 32
w4:
  mode: 0
  banks: 16
  bytes_per_bank: 65536
  reserved_bytes_per_bank: 2048
  bank_ports: 1RW
  stripe_bytes: 64
  service_bytes: 32
  read_groups: 4
  reads_per_group_per_edge: 1
  writes_per_tile_per_edge: 1
  bank_ii_edges: 1
  sync_read_edges: 1
  fast_credit_edges: 3
  fast_write_ack_edges: 2
  candidates_per_vme: 1
  return_slots_per_vme: 4
  demand_reserved_per_vme: 1
  write_ack_slots_per_tile: 4
  drain_ack_reserved: 1
  ingress_ack_reserved: 1
  multicast_max: 4
  retained_rows_per_group: 1
  retained_policy: keep_until_last_use
  operand_cache_bytes: 0
  mfe_dedicated_port: false
move:
  read_slots_per_ctx: 1
  write_slots_per_ctx: 1
  physical_records_per_tile: 4
  reserved_per_direction: 1
  outstanding_fragments_per_record: 1
  rows_max: 256
  row_bytes_max: 32
  alignment_bytes: 2
  relative_offset_bits: 32
  stride_bits: 32
  address_check_bits: 64
sharing:
  windows_per_ctx: 2
  objects_per_tile: 32
  plans_per_ctx: 4
  readers_per_object: 8
  uses_per_plan_max: 65535
  input_versions_per_group: 128
  parents_per_group: 32
  pieces_per_window: 64
  pieces_per_parent_max: 65536
group:
  tiles: 4
  gc_slots: 8
  placement: same_index
  r_per_gc_per_tile: 1
  multicast_max: 4
  l2_mode: 0
  l2_banks: 16
  l2_bytes_per_bank: 524288
  l2_reserved_bytes_per_bank: 4096
  l2_bank_bytes_per_tick: 64
  l2_access_ticks: 4
  issue_per_tick: 1
  register_per_tick: 1
  action_capacity: 16
  context_action_quota: 8
  scan_width: 4
  inflight_capacity: 32
  prefetch_capacity: 8
  store_capacity: 8
  dispatch_capacity: 16
model:
  context_count: 8
  device_context_count: 8
  fidelity: full_memory
  device_pending_capacity: 32
  device_completion_capacity: 4096
  device_issue_width: 1
  group_policy: s1
  epoch_policy: mixed
  group_active_context_capacity: 8
  group_context_pending_capacity: 32
  group_event_capacity: 4096
comparison:
  target_mhz: 1000
  wns_min_ns: 0
  tns_ns: 0
  repeats_per_temperature: 3
  min_deliveries_per_tail_sample_set: 1000
  throughput_ratio_min: 1.00
  throughput_per_area_ratio_min: 1.05
  energy_per_task_ratio_max: 0.95
  p99_ratio_max: 1.05
```

**归属与检查。** 目标维护者负责此表，运行时 `patch_mask = ∅`。Tile、W4、MOVE、共享表按每 Tile 计，VME 按每实例计，Group 及带 `per_group` 的项按单 Group 计。容量均为同时可用的总数，含预留及处理中记录。字节用 B，位宽用 bit，沿指对应模块上升沿。model 为模型入口设置，comparison 为选型约束，不映射为 RTL 容量。比率用候选除以对照。实现时目标生成器、编译目标、模型与 Loader 各自导出所用字段，按路径、类型、单位和值比对，拒绝重复、缺失、额外或错误字段。不得从同一份未校验的包回读四次充当一致性证据。报告带源码、配置和构建摘要。变更冻结值须换配置标识并复验受影响的 A 项。

#### 6.0.1 从工作集确定硬件容量

| 项目     | 主档派生量和不变量                                                                                                             | 满载处理                                                                                                                                    |
| -------- | ------------------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------- |
| 链与命令 | `8×1 = 4×2 = 8` 份 AM 名额。8 个新链候选，8×2 个指令位含当前。命令位与输入组独立                                               | 后继占满时仅停本人矩阵提交。取消、已承诺的返回、出站和终态不再申请命令位                                                                    |
| 终态     | `8×(1 读 MOVE + 1 写 MOVE + 1 phase + 1 Task + 1 链) = 40`，X=0                                                                | 未退的记录不复用。ACK、订阅、父回执与内部片不另占 W6 终态                                                                                   |
| W4       | 每 bank 可用 63,488 B，共 992 KiB。16 个返回槽共 512 B。每实例 4 项中至少 1 项不借给预取。全 Tile 4 个写 ACK 位                | 有效负载与 tag 在发射前同时预留。返回位含第 3.2 节暂存。写 ACK 位仲裁时至少保留 1 项供结果排空、1 项供 MFE 入站，其余 2 项共享              |
| 输入     | 每个 Context 有当前和下一窗口，每窗两侧。最坏 `8×2×2=32` 个不同对象，32 个计划分配为每 Context 4 个。每对象最多 8 个活跃 owner | 一个计划绑定一个 owner、一侧、一个窗口和一份版本。可合并同一计划内的多次使用。16 bit 记录剩余次数，分片另追。第 5 个计划或第 3 个窗口先分期 |
| MOVE     | 8 个读槽和 8 个写槽，读槽兼作订阅等待位。4 个物理记录中入站、出站各保留 1 个，余下 2 个共享                                    | 同对象成员共用物理填充。独立请求只在获得完整目的、版本及完成信用后启动。每记录至多 1 个未结片段，不能推断每拍完成一行                       |
| Group    | L2 每 bank 可用 520,192 B，共 8,128 KiB。128 个输入版本位对应 4×32 个不同活跃视图。32 个父记录对应 4×8 个独立输出              | 按唯一版本和父输出分别计费。不能用这两个乘积保证容纳所有未释放历史对象。新计划若仍需额外保活，须先回收、分期或拒绝                          |

一个 K=256 的连续受保护视图每侧是一条计划和一个对象，内部 8 片不占 8 个表项。两个独立窗口都按 K=256 准备时，八链私有输入共 256 KiB。以 K=32 双窗滚动时共 32 KiB。先逐 bank 检查 Frame、栈、共享区和隔离区，再看总量。读计划按逻辑行使用次数扣减，重复使用同一行也分别计数，最后一个片段交接或隔离后才减一次。每次使用至少分配一个可追溯的在途标识，不为 65,535 次使用静态展开表格。

32 个对象位是全 Tile 共享池。分配时联查两侧、计划及剩余写回资源，按第 5.3 节排除等待环。无承诺、无在途、可安全失效的旧对象先回收。不得让持有 A 的请求在等 B 时阻挡承诺给另一链的最后一项。表中容量只覆盖列出的并发形态。承诺旧版本需跨窗存活时按其真实寿命计数，不能用尚未释放的位置接收新工作。

#### 6.0.2 控制与集成参数

- P0 满驻留直测设单父 R=8，另测 R=1、4。G 设置 `group_affinity=i` 和目标 Tile `pin=i`，R=1。软件保留选择可用 GC 子集的权利。动态映射仅在 Reuse/D1 试验中启用。
- [模型入口](../../pipeline_validator/config.py#L443-L523)显式设置 `context_count=8`、`device_context_count=8`、`fidelity=full_memory`。Device 的 pending、completion、issue 分别为 32、4096、1。Group 用 `s1/mixed`，active、pending、event 分别为 8、32、4096，动作与在途配额按上表。模型上限不直接决定硬件寄存器数量。每个 GC 配额 8，合计仍受 16 项限制。
- L2 使用[现有容量和建模延迟](../../pipeline_validator/hardware_config.yaml#L16-L73)，每 bank 每 tick 读写合计至多接受 64 B，访问延迟 4 tick，允许流水重叠。L1 使用本表的仲裁和信用。原模型中 Tile L1 的 512 GB/s 参数不能直接代替这里的 128 B/沿读和 32 B/沿写。Group tick 与 DUT 沿分列。
- 指令位、G、AM、终态及父表分开寻址。Context 索引 3 bit，VME 2 bit，AM、G、程序槽各 1 bit。对象和父记录索引各 5 bit，每实例读返回索引 2 bit，完整计数均按 `ceil(log2(capacity+1))` 取位。新建的内部表复用代次取 32 bit，保留已有更宽身份。每条链的绝对片序号另取 16 bit，避免把 4 bit 指令内片计数当作全链身份。每次复用均核验全键，回绕前停止新分配并排清可能重名的旧引用，无法保证时拒绝新代。不得截短原有协议字段。
- 实现开始前逐项验证本表的资源守恒及第 4 节的范围检查。物理工艺、宏库、布局、实际延迟与功耗须以实现报告交付。新 opcode、wire 字段编号与序列化格式按独立版本流程评审。本表不向旧包写入这些值。

#### 6.0.3 参数自检

从仓库根用 Python 3.11 和 PyYAML 运行下段，检查主档的单位、派生容量及最坏分片。此检查不覆盖实际生成参数与 RTL 行为。第 8 节的 A37–A40 另验满表进展、超限拒绝和物理证据。

````python
from pathlib import Path

import yaml

doc = Path("design/coral_nexus_compute_utilization/VME_Autonomous_Execution_Design_v0.md")
profile = yaml.safe_load(doc.read_text(encoding="utf-8").split("```yaml\n", 1)[1].split("\n```", 1)[0])
assert profile["profile"] == "cn_c8_n4_v0"
tile, vme, w4, move, sharing, group = (
    profile[key] for key in ("tile", "vme", "w4", "move", "sharing", "group")
)
c, n = tile["contexts"], tile["vmes"]
assert c * tile["chains_per_ctx"] == n * vme["am_slots"] == 8
assert c * tile["terminal_per_ctx"] + tile["extra_terminals"] == 40
assert c * sharing["plans_per_ctx"] == sharing["objects_per_tile"] == 32
assert group["tiles"] * c == sharing["parents_per_group"] == 32
assert w4["read_groups"] * w4["reads_per_group_per_edge"] * w4["service_bytes"] == 128
assert n * vme["rne_lanes"] * 2 == w4["writes_per_tile_per_edge"] * w4["service_bytes"] == 32
assert vme["fp32_bytes_per_am"] * 8 == 64 * vme["am_read_bits_per_edge"]

# A legal TK2 can force an early cut after 31 elements.
k, width = vme["k_cmd_max"], vme["k_slice_max"]
assert (k + width - 2) // (width - 1) == vme["slices_per_cmd_max"] == 9
line = w4["service_bytes"]
row = move["row_bytes_max"]
assert row == line == 32
cuts = {0, row, line - 2, line - 4}
assert (len(cuts) - 1) * move["rows_max"] == 768
````

### 6.1 计算、供数与排空

以下固定 16×16 满块、偶数 K、全宽 TK2、128 MAC/实例/沿，一次完整 K 才输出一份 BF16。K 为整条链长度。以沿数建模，频率和 SRAM 持续服务率尚待测量。

```text
MACs             = 256 * K
T_compute_ideal  = 256 * K / 128 = 2 * K
input_B          = 2 * (16*K + 16*K) = 64 * K
AM_read_B        = 16 * 16 * 4 = 1024
output_B         = 16 * 16 * 2 = 512
input_B_per_edge = 32
AM_B_per_edge    = 512 / K
lanes_per_VME    = 128 / K
```

| 完整 K | 单实例计算下界（沿） | 单实例平均 AM 读 B/沿 | 单实例平均 BF16 写 B/沿 | 四实例后处理元素/沿 |
| -----: | -------------------: | --------------------: | ----------------------: | ------------------: |
|     32 |                   64 |                    16 |                       8 |                  16 |
|     64 |                  128 |                     8 |                       4 |                   8 |
|    128 |                  256 |                     4 |                       2 |                   4 |
|    256 |                  512 |                     2 |                       1 |                   2 |

这里每个 Lane 假设流水充满后每沿处理一个元素。K=32 时，每台 VME 若要跟上理想计算，私有 Operand 写入合计需 256 bit/沿，AM 读需 128 bit/沿，BF16 平均写需 64 bit/沿。K=128 的平均输出压力只有前者的四分之一。共享 4 或 8 Lane 和每实例 4 Lane 都应作为对照。同步结束时还需核算峰值排队、暂存和写回阻塞，不得只看平均值。

### 6.2 共享带宽账

**两链样例。** `A0×B0` 与 `A0×B1`，每个源块为 1 KiB。独立读需要 4 KiB，复用 A0 需要 3 KiB。两台实例独立消费时端点逻辑输入仍为 4 KiB。原 Ex2 已在 VRF 共用 A0，其 Frame 有效读就是 3 KiB。以原 Ex2 作为对照时不得再扣 1 KiB。

**四实例二维样例。** E00、E01、E10、E11 分算 `A_i×B_j`，对应四个 owner。A0、A1 各服务一个输出块行，B0、B1 各服务一个块列。每个完整 K=32 的输入子块 1 KiB。仅 A 轴共享时，两个 A 加四个私有 B 共读 6 KiB。两轴都获权且全部命中才降到 4 KiB。四份输出共 2 KiB。以下先只算 VME 热窗。

| 每 64 沿一批 K=32 输出             |   无共享 | 仅共享 A | 两轴均共享 |
| ---------------------------------- | -------: | -------: | ---------: |
| L1 输入源读                        |    8 KiB |    6 KiB |      4 KiB |
| 源读平均需求                       | 128 B/沿 |  96 B/沿 |    64 B/沿 |
| 端点逻辑消费                       |    8 KiB |    8 KiB |      8 KiB |
| 含 BF16 写回的共用端口需求         | 160 B/沿 | 128 B/沿 |    96 B/沿 |
| 假定共用总吞吐 64 B/沿时的搬运下界 |   160 沿 |   128 沿 |      96 沿 |

**后果。** 即使输入完全共享，若目标只有单一 512 bit/沿读写总预算，K=32 时最好的这组模型仍受限于 96 沿，计算利用率上界为 64/96，约 66.7%。还没计入 MFE 落地、RVV、参数读取、冲突及仲裁损失。若为独立读写端口，分别按服务率取最大值。512 bit 仅作为共用端口对照，当前 [W4 参数](../../hardware/coral_nexus/rtl/memory/c029_params_pkg.sv#L5-L17) 的 `DATA_BYTES=32` 不能直接换算为整个 Tile 的持续带宽。

**两级复用分账。** 固定四块、8 次逻辑入站、A 已预排、一次冷填充窗口、无填充字节、无重试。下表为有效 KiB。物理 burst、片段和 ACK 另记。每行最终 Y 写 L1、出站读 L1、写 L2 各 2 KiB。

| 路径                         | L2 源读 | MFE 写 L1 | VME 从 W4 读 | 四台 G 收到 | W4 全客户端读 / 写 | 共用 4R+1W 时批间隔下界 |
| ---------------------------- | ------: | --------: | -----------: | ----------: | ------------------ | ----------------------: |
| 私有输入                     |       8 |         8 |            8 |           8 | 10 / 10            |                  320 沿 |
| 共享入站，行全部错过且无副本 |       4 |         4 |            8 |           8 | 10 / 6             |                  192 沿 |
| 共享入站，同窗全部合并       |       4 |         4 |            4 |           8 | 6 / 6              |                  192 沿 |

按 `max(64, ceil(read_B/128), ceil(write_B/32))` 计算，仅适用于所有客户端受同一组 4R+1W 限制的稳态对照。例如最后一行读 48 沿、写 192 沿，行组播能省读却不能改善此写瓶颈。若 MFE 使用独立通路，必须根据各端口和共用 bank 重算，不能沿用 192 沿。这些值不含 L2 外部时延、控制和仲裁。不得据此宣布吞吐收益。

**非矩阵对照。** 两个 RVV 任务各读相同 1 KiB 只读参数一次，可共享入站至 1 KiB，但按两次独立本地读取计 2 KiB。首版不承诺 RVV 参与 VME 行组播。对完全私有流不预扣流量。对 Ex4 双块，中间 C 为 1 KiB，仍需 1 KiB 写和 1 KiB 读，另计最终 Y 和出站。对跨 Task 交接的一个 16×16 BF16 块，至少增加一次 512 B L2 写和一次 512 B 重读，尚未计两端本地操作。

### 6.3 工程主档、对照配置与物理设计

| 参数            | 对照点                                                             | 决策依据                                                                      |
| --------------- | ------------------------------------------------------------------ | ----------------------------------------------------------------------------- |
| 私有 Operand 写 | 每实例 4、8、16、32 B/沿，主档 32 B/沿                             | 端口字节、行接收间隔、布线、写使能、频率。多槽只能掩盖交接气泡                |
| AM 读           | 每实例 4、8、16、32 B/沿，主档 16 B/沿                             | 读 mux、同子块冲突、结果队列、MAC 反馈路径的 slack                            |
| 驻留和分发      | 关闭、只合并、只驻留、同时启用                                     | 相同调度与错峰到达下的真实读节省、命中、重读、复制字节、扇出和等待            |
| 窄化            | 原 RVV 对照、共享 4/8 Lane、每实例 4 Lane                          | 完整 K 分布、突发输出、排队、flags 和可门控比例                               |
| 形态            | C2 原版 N=1…4 对照。新版本以 C8/N4 为目标，C2/N4、C4/N4 为资源对照 | 对固定 C8 再限制活跃数为 1、2、4、8，测覆盖等待的收益。硬件规模比较需单独构建 |

每实例两组 A/B 最多 4 KiB，两个 FP32 AM 合计 2 KiB，既有滚动暂存 512 B。四实例共 26 KiB 的逻辑载荷，不含元数据、纠错、端口复制、额外排队与布局缓冲。保留寄存器 MT 或换为 SRAM 的物理成本可能相差很大。不要按逻辑字节直接预测面积。

时序检查分别覆盖源 Tag 比较到请求选择、组播复制与 ready 扇入、AM 读 mux、舍入与异常合并、W4 写合并以及高扇出取消。优先寄存请求摘要，分段比较，使用每目的弹性缓冲和本地时钟使能。增加流水级时同时增加在途计账和取消覆盖。以相同工艺、PVT、频率约束、SRAM 模型和活动窗口比较面积、WNS/TNS、动态功耗、漏电、每有效 MAC 能量和 J/任务。工程主档固定单口 1RW、4 路 RNE/实例及第 6.0 节的队列深度。存储宏、物理切片和布局按同一逻辑端口进行实现，未通过时记录阻塞路径。

### 6.4 DTCM 窗口到 W4 的实现和服务上限

对应 R25…R27。保留 [16 个 64 KiB bank、32 B 数据拍](../../hardware/coral_nexus/rtl/memory/c029_params_pkg.sv#L5-L24) 及 [LSU 条带映射](../../hardware/coral_nexus/rtl/memory/lsu_mslot.sv#L28-L36)。[旧 LSU](../../hardware/coral_nexus/rtl/memory/lsu_mslot.sv#L895-L945) 每 Context 的标量、MFE 和向量争用一个端口，且 [向量宽度检查](../../hardware/coral_nexus/rtl/memory/lsu_mslot.sv#L242-L251) 固定 32 B。[旧 bank](../../hardware/coral_nexus/rtl/memory/l1_bank.sv#L12-L43) 以整笔取得并持有到 fin，且 [仅允许 C1/C2](../../hardware/coral_nexus/rtl/memory/l1_bank.sv#L228-L236)。C2 两路同向 64 B/沿只是一种无冲突数据拍包络。

**为什么不能只加口。** 对单个对齐 32 B 事务，按 [接收条件](../../hardware/coral_nexus/rtl/memory/l1_bank.sv#L395-L404)、[读写发起](../../hardware/coral_nexus/rtl/memory/l1_bank.sv#L459-L471)、[同步读](../../hardware/coral_nexus/rtl/memory/l1_bank.sv#L729-L743)、[fin 判定](../../hardware/coral_nexus/rtl/memory/l1_bank.sv#L761-L771) 和 [释放](../../hardware/coral_nexus/rtl/memory/l1_bank.sv#L817-L882) 推导，最早读为 t 接受、t+1 读、t+2 收到、t+3 fin，t+4 才能重授。写为 t 接受、t+1 送数、t+2 fin。即便无限请求口，每沿 4 读 1 写也需要 `4×4 + 1×3 = 19` 个 bank 占用周期，超过 16 个 bank 的供应。该反例只针对旧单拍事务，不适用于长 burst。

**主档组织。** 将逻辑请求端与 SRAM 服务端分离。矩阵侧每实例一条 256 bit 读返回，四台共用一条 256 bit 写入。MFE、标量和 RVV 在相同读组与写路上仲裁，不增设专用口。非矩阵返回由原客户端或 MFE 记录预留，发射占对应读组的一次服务。分四组，每组四个 bank，`group = bank mod 4`。组内每沿最多选择一个读，写请求全局至多一个，允许与同组另一 bank 的读并行。每个物理 bank 每沿最多一次读或写，不要求双口 SRAM。读返回经 4×4 路由到已预留的端点，组播分发另计扇出和寄存开销。这里的 4R+1W 是四个读服务和一个写服务的总和，八个 Context 不各带一套宽总线。

1. 在授权、依赖和 bank 选择之前构造完整事务。对齐的矩阵单行由新入口受理。跨行、跨条带和旧复合访问保留完整预检及原子占用语义，不能部分写入后才发现另一段越界。
2. 每笔单行事务预留返回位置，携带 owner、代次、读写方向、地址、有效字节与事务号。矩阵快路径每沿可对无冲突 bank 发起下一次访问。同步读数据和有效位锁存到保留级，写在真实字节使能生效后结束物理占用。下一沿可用端口，旧事务的顺序、源锁及未确认引用继续保留至对应交付或隔离。若 SRAM 宏不能满足此启动间隔，主档时序未通过。更换宏或布局后重测，降档只记对照。
3. 主档无冲突快路按 t 发射、t+1 同步读出、t+2 路由锁存、t+3 端点写入并允许归还信用建模。L=3，每流 4 项共 16×32 B，含第 3.2 节的暂存。预取最多占 3 项，需求可用全部 4 项。入队和出队允许同沿。写请求共 4 个 ACK 位，t 接受、t+1 实际写、无阻塞时 t+2 确认可见并还位。发生跨界、背压和错误时按实际交接或隔离归还。若可用位置不足以维持启动间隔，须停发并记录，不能推定准时回包。
4. W4 统一裁决标量、RVV、MFE、矩阵、缓存维护与失效。不同端口也要检查同物理范围的顺序。保留已启动 compound 的排空和旧 cache 的防饥饿条件，新增流量不得无限阻塞旧端口。争用时以年龄轮转和有界让行为准，优先完成已承诺的释放动作。等待多个 bank 的老请求进入保护后，停止向其目标集合发放新的冲突事务，等已有访问排清再一次授予。profile 切换等待所有在途项和旧返回清零。

**A17 的可达样例。** 只验证端口安排。四台独立预取一个 K=32 块，上一批四份 BF16 输出已就绪。A、B、Y 在彼此不重叠的合法 Frame 区间，起点按 1,024 B 整轮对齐，条带 64 B。每个输入有 32 行，每行 32 B。用不同起始条带错开预取，RAM 仍按原 K 行号放置，PE 顺序不变。下面是可独立运行的 Python 3 检查。一次循环代表一个 bank 发射沿，读取下标为实例、输入侧和行，写下标为实例和行。

```python
reads, writes = set(), set()
for t in range(64):
    j, p = divmod(t, 4)
    banks = []
    for e in range(4):
        b = (j + 1 + e) % 16
        side, half = divmod(p, 2)
        reads.add((e, side, 2 * b + half))
        banks.append(b)
    writes.add((p, j))
    assert len({b % 4 for b in banks}) == 4
    assert j // 2 not in banks
assert (len(reads), len(writes)) == (256, 64)
```

每沿四个独立读组、五个不同 bank。64 沿合计读 8,192 B、写 2,048 B。将四个 b 都改成 j 即产生热点。把偏移从 0 增至 1,024 B 也仍在同一 bank。这两种同 bank 冲突必须出现真实等待。另取读 bank 集合 `{0,4,8,12}`，四者物理独立却共享一个读组，因此该组每沿最多服务一笔。此例假设每条流已预备好，尚需检查首个返回延迟、最后 ACK、填充覆盖、输出槽复用和跨批稳态。

**真实程序门。** 编译器在决定分块、A/B 存法、条带偏移和各流起点后产生正常程序。用实际绑定及预取轨迹重建地址，与上述模型的理想布局、同组热点、无错峰三个对照核对。单独报告有多少读机会受版本、G、预取距离或实际物理条带所限。A17 的脚本只检验一个构造，A28 需经 ELF、真实授权和 W4 握手。

**流量边界。** C8 主档每个 Context 一链，四位不同 owner 的私有输入按无共享列计。K=32 无额外流量时，独立读写通路的下界为 `max(ceil(8192/R), ceil(2048/W))`，R、W 的单位均为 B/沿。读写共用 B 时改为 `ceil(10240/B)`。与计算、AM 和 Operand 各级服务下界取最大值，只用于理想稳态。

| N4 无共享，K=32                      | 计算 | 每实例 Operand 写 | 每实例 AM 读 | 全 Tile Frame 服务 | 稳态批间隔下界 |
| ------------------------------------ | ---: | ----------------: | -----------: | -----------------: | -------------: |
| 紧凑档，AM 64 bit、4 路 32 B 混用    |   64 |                64 |          128 |                 80 |         128 沿 |
| 单独加宽 AM 至 128 bit，仍用混合端口 |   64 |                64 |           64 |                 80 |          80 沿 |
| 主档，AM 128 bit、4R+1W              |   64 |                64 |           64 |                 64 |          64 沿 |
| 宽档，AM 256 bit、4R+2W              |   64 |                64 |           32 |                 64 |          64 沿 |

上表固定每实例 32 B/沿私有写，无冲突、全速端点、无额外搬运。主档不留停顿裕量。宽档两条写路需各自选中不同的非读 bank，配套增加写应答、行缓冲读口与冲突检查。只有写回通路一同扩展，同时读出的两个相邻子块才可能持续转成两倍写流量。若共享读写端口且上游复用已使输入降至 6 KiB，混合 128 B/沿也能在 64 沿服务完。若无复用且每批在同一个 W4 阵列上还写入下批 8 KiB、读走上批 2 KiB，则总需求为 **160 B/沿读及 160 B/沿写**。在所有客户端共用 4R+1W 的主档里，仅写就需 320 沿。若 MFE 另有入口，只在共享 bank 上合账并分别约束各入口，不能套用 320 沿。[既有 MFE 本地口](../../hardware/coral_nexus/rtl/memory/mfe_l1_port.sv#L12-L38) 自身也限制在途量。冷流、片上驻留和融合复用必须分开测量。

### 6.5 预估 PPA 与选择规则

**先按主档建立结构模型。** 在 K=32 且各级匹配时，单独从主档升至宽档不改善 64 沿下界。K=16 时计算只需 32 沿，主档排空及写回仍各需 64 沿。若 TK2 和布局均合法，宽档可将这两个下界都缩到 32 沿。K=128 时 32 bit 单字读的 256 拍已等于理想计算窗口，宜对闲置窄化 Lane 和空闲分区做时钟使能。选择档位必须基于实际 K 分布和输出阻塞。

| 结构量         | 粗估与限定                                                                                                                                                                                                                                                                                                                                                              | 设计含义                                                                                                                                       |
| -------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------- |
| 上下文状态     | 现有 [ROB 分区](../../hardware/coral_nexus/rtl/scalar/RetirementPartitionBank.scala#L116-L126) 每个 Context [16 项](../../hardware/coral_nexus/configs/cs1_c2.yaml#L11-L14)，[标量 LSU 配额](../../hardware/coral_nexus/rtl/scalar/NexusScalarLsuParams.scala#L32-L38) 每个 Context 16 项。完整复制时两类分别由 32 增至 128 项，取指上限按每个 Context 2 笔从 4 增至 16 | 主档各固定私有 16 项，再分别测每个 Context 8 项与共享溢出池。缩减要重验真实发射束、异常、提交、最小进展和所有标签                              |
| 寄存器         | 按每个 Context 32×32 bit 整数、32×[128 bit 向量](../../hardware/coral_nexus/configs/params.d/upstream_coralnpu.json#L18-L26) 的逻辑镜像估算，新增六个 Context 约 3.75 KiB。若另有 32×32 bit 浮点状态再加 0.75 KiB                                                                                                                                                       | 按上游默认 VLEN 估算，须用生成参数复核。不含旁路、端口复制、CSR 和计分板。按 owner 分区后注册选择，避免将八份 RF 同时接到所有运算单元          |
| AM 与暂存      | 双 AM 总有效载荷仍为 8 KiB。每台相对 [旧配置](../../hardware/coral_nexus/configs/cu_c2_n4.yaml#L20-L40) 多一份 512 B 输出保证，四台共增加 2 KiB。主档 16 个返回槽另计 512 B。每个读组 1 个共享行副本共 128 B                                                                                                                                                            | 从 26 KiB 基数加 2 KiB、512 B、128 B 共 28.625 KiB，不含额外队列、元数据、寄存器和端口复制。旧排空存储需能按模式复用，否则按实际增量重算       |
| 数据路径       | 单字、主档、宽档的四台排空数据分别为 128、512、1,024 bit/沿。主档相对单字每一级数据寄存器多 384 bit。主档 16 路 RNE，宽档 32 路。W4 主档和宽档有效载荷连线分别 1,280 和 1,536 bit/沿                                                                                                                                                                                    | 比较 PVT 下 MT 负载、MUX、写掩码、跨区布线及扇出。后处理的宽度增长不等价于全 Tile 面积比例                                                     |
| W4 返回选择    | 按 1 bit 的 2:1 mux 等价数，四路任取 16 bank 约 `4×15×256=15360`，四组局部 4:1 加四路 4:1 约 `(4×3+4×3)×256=6144`                                                                                                                                                                                                                                                       | 仅为读数据选择项，后者减少 60% 但会引入同组冲突。两者均不含 tag、控制、写分发、非矩阵客户端选择、布线及组播。不能解释为面积节省 60%            |
| 新控制状态     | 每条活链 1 个额外命令位，每个 Context 一读一写两个逻辑 MOVE 位。若以 32 B/项估算，8 个后继与 16 个逻辑 MOVE 共 768 B                                                                                                                                                                                                                                                    | 仅估引用及游标载荷，实际字段须逐项综合。尚未计入标签、对象、读计划、物理 MOVE、应答和端口。上行的 128 B 副本不重复计费                         |
| 输入保活       | 单链 K=256 全备为 16 KiB，8 链私有共 128 KiB。按双片 K=32 滚动共 32 KiB。四块共享两轴时每个 K 窗口为 4 KiB，两片 8 KiB，三片 12 KiB                                                                                                                                                                                                                                     | 均为 L1 配额，不含 G、输出和栈。多一片以 4 KiB 换取允许更大进度差的机会，不能保证不再互等                                                      |
| 物理共享与发布 | 全展开 32 对象×8 owner×16 bit 需 512 B 计数。主档按 32 个实际读计划各 16 bit 共 64 B，另需对象到计划的映射。每 Group 的父窗状态 512 B                                                                                                                                                                                                                                   | 前者按每对一份计数示意，同一 owner 多个计划仍须区分。另计权限、片段和响应、合法块范围、已完成前缀和代次。查表、仲裁及取消广播不能接到 MAC 反馈 |

**分组代价。** 取无写竞争、四个读地址独立均匀、每个请求者只给一个候选的单沿模型。若 G 个组各只取一个读，期望可服务数为 `G × (1 − (1 − 1/G)⁴)`。四组约为 2.73 读/沿，全互连只限 bank 冲突时约为 3.64 读/沿。四组的 4 读峰值依赖错峰或独立行调度。主档每流一项候选，编译器安排合法起始条带顺序。每流两项单独评估。只可重排无依赖的预取，不能越过源版本、屏障及同址写。实际步长可能高度相关，须连同同组压力用例报告。

**功耗和时序。** 以相同任务统计各级真实 SRAM 读写次数、RF 使能、全宽总线翻转、时钟活动和泄漏时长。动态功耗随 `α·C_load·V²·f` 变化，缩短执行窗口可能降低每任务能量，也可能被新增切换和漏电抵消。不同物理档用相同工艺库、SRAM 宏、PVT、布局约束、相同直接输出和短尾输入取得面积、布线后 Fmax 与活动功耗。无这些输入时不推算绝对 mm²、mW 或频率。

**量化决策。** 每档按同一有效工作量计算整批 `time = cycles/f`、平均 `E_task = P_avg × time / tasks` 和 `throughput_per_area = tasks/(time × area)`。升级后吞吐比为 s，功耗比为 p，面积比为 a。只有 `s > p` 才降低任务能量，`s > a` 才提高面积效率。例如仅把混合端口改为主档，若其他级同频且恰达到 80 和 64 沿，s=1.25。若新频率仅为旧频率的 90%，此例 s=1.125，面积和功耗各自能容忍的增幅就只有 12.5% 的盈亏平衡点。该例只做灵敏度分析。

**升级门槛。** 这些是为后续工程选型设定的相对预算，不是性能预测或 V4 的 E3 判据。第 6.0 节固定初始实现。对 E 项或替换主档的提案，先通过相应功能、数值和进展测试，再与除被测因素外相同的原配置比较。新增第二写路对 4R+1W，比 Cache 时固定分发策略。涉及四 Tile 时按同一 Group 边界纳入全部存储、控制及互连，不能只算 VME。

| 同一工作量、同一边界 | 必须同时满足                                                                                                    |
| -------------------- | --------------------------------------------------------------------------------------------------------------- |
| 时序                 | 目标 1 GHz，周期 1 ns，同一工艺、PVT 与布线约束，全部约定角 WNS ≥ 0、TNS = 0，建立和保持均通过                  |
| 吞吐与面积           | `s ≥ 1.00` 且 `s/a ≥ 1.05`，吞吐不降且单位面积吞吐至少提升 5%                                                   |
| 每任务能量           | `p/s ≤ 0.95`，即至少降低 5%。同时给出活动窗口与漏电，不能用瞬时功耗峰值替代                                     |
| 尾延迟               | 每项工作负载的 P99 比值 ≤ 1.05。每档每负载每种冷热条件每轮至少 1,000 个完整交付样本，升序取第 `ceil(0.99×n)` 项 |

将 5% 作为改变设计所需的工程余量。工作集在跑数前固定，至少含 K=32、256、4096、短长混跑及无共享对照，按相同任务数与顺序对比。冷热分开，各至少 3 次配对重复。每轮按整批完成数、总时间及总能量求比，取各轮比值中位数，同时报告逐负载结果与最差轮。针对单项特化的配置只能在声明范围内比较。时序不达标、任一硬门失败、误差范围跨越阈值或缺少物理依据均不得升级，列明未通过或证据不足。示例 `s=1.12, a=1.05, p=1.04` 时面积效率比约 1.067、能量比约 0.929，仍需单独检查尾延迟及时序。

比较时固定 C8/N4 单独扫描 W4 和 AM，再固定端口与 N4 比较物理 C2、C4、C8。每个 Context 一链时 C2 只能同时驱动两台，另测旧 C2 的 2+2 双链调度。C4 与 C8 都能驱动四台，它们之间的比较更适合隔离额外驻留对访存等待的掩盖。相同 C8 限制活跃数只用于量化隐藏等待和门控，不能据此算面积节省。主档优先保留八路能力。低并发负载可门控闲置状态。若读供给或 MFE 已限速，先修正布局、复用或服务间隔。只有短 K 和实测写回反压成为主要损失、解除后能覆盖新增功耗与面积且满足时序时，才优先升级 256 bit 排空和第二写路。

**单条 K 上限的代价。** 主档单条上限固定为 256。对相同 256 项工作量，编译器分别按每条 32、64、128、256 生成程序，对应 8、4、2、1 次矩阵提交以及每条 64、128、256、512 沿理想连续计算。首版实测必须同时覆盖两端。使用长指令需保证输入保活及数值轨迹一致，混跑默认 32。对比 UCE 空转与同机另一链的等待，禁止在指令中途擅自切换。

### 6.6 四 Tile 的流量与端口选择

针对第 2.4 节的 2×2 放置，每步 K=32，输入均按所需布局就绪，A、B 各有四个 1 KiB 子块。四个 Tile 各需两个 A 与两个 B。每个子块送到两个 Tile，每个 Tile 又有两台 VME 使用。以下均为每步有效输入量，假设无填充、重放、跨步命中及取消。

| Group 总量                         |  L2 源读 | 各 L1 填充合计 | W4 输入源读 | 各 VME 接收合计 |
| ---------------------------------- | -------: | -------------: | ----------: | --------------: |
| B0 私有副本、全单播                |   32 KiB |         32 KiB |      32 KiB |          32 KiB |
| B1 每个 Tile 一份共享对象          |   16 KiB |         16 KiB |      32 KiB |          32 KiB |
| B2 再加 Tile 内同窗读合并，全命中  |   16 KiB |         16 KiB |      16 KiB |          32 KiB |
| B3 再加 Group 跨 Tile 分发，全命中 |    8 KiB |         16 KiB |      16 KiB |          32 KiB |
| B3 每 64 沿一步所需平均服务        | 128 B/沿 |       256 B/沿 |    256 B/沿 |        512 B/沿 |

B3 的 8 KiB 只发生在每个 L2 子块的两个 Tile 都赶上同一分发时。只错过 Group 合并且不重复填充 L1 时，L2 可回升到 16 KiB。NoC 注入和逐链路流量取决于复制位置，须按拓扑另测。DDR 输入、L2 读、L1 写和 VME 接收是不同观察点。

**单 Tile 的 512 bit 对照。** 设 r 是原先可省的 4 KiB 重复 L1 读中实际消去的比例。输入源读为 `8192 − 4096r` B，64 沿一步时 r=0、0.5、1 分别需 1024、768、512 bit/沿。以下仅考虑连续流的输入，假定共享入站每步向每台 Tile 填 4096 B，不含 Y、其他客户端和冲突。独立读写取两种服务时间的最大值。

| 每 Tile 的端口                  | r=1 输入服务下界 | r=0 输入服务下界 |
| ------------------------------- | ---------------: | ---------------: |
| 读写共用 64 B/沿                |           128 沿 |           192 沿 |
| 读 64、写 64 B/沿               |            64 沿 |           128 沿 |
| 读 128、写 64 B/沿              |            64 沿 |            64 沿 |
| 读 128、写 32 B/沿且与 MFE 共用 |           128 沿 |           128 沿 |

**加入交付。** 令 S 为一条链的 K=32 步数，J 为提交指令数，一条指令可包含多步。四份 AM 最终共读出 4096 B FP32。架构稿第 6.2 节的 FP32 落 L1 仅作对照。按 Q18 与 R13 的最终 BF16 合同，四份输出共 2048 B，私有写和出站读各摊销 `2048/S` B/步。每批按四台并行，L2 侧独立计出站写。

```text
W4_read_B  = 8192 - 4096*r + 2048/S
W4_write_B = 4096 + 2048/S
T_step >= max(64, W4_read_B / read_rate, W4_write_B / write_rate)
```

公式是稳态平均下界，单位沿/步，实测整批整数拍需在整批求和后取整。各客户端共享同一组端口、输入每步新填且无额外重读时，128 读/32 写的下界为 `128 + 64/S`，S=1、8 分别为 192、136 沿。128 读/64 写时为 `64 + 32/S`，对应 96、68 沿。若 S=1 仍要 64 沿交付一批，写入至少需 96 B/沿，读取需 96 至 160 B/沿。相比之下，第 6.4 节的 64 沿只考核热数据矩阵通路。独立 MFE 入口需按实际共享 bank、返回队列和 L2 服务重算。

**主档选择。** MFE 共用 W4 的 4R+1W，不承诺 64 沿冷态交付。上式已假定共享入站。若四块完全私有，S=1 时入站写 8 KiB 加结果写 2 KiB，仅写口下界即 `10,240/32=320` 沿。物理 MOVE 记录与应答往返还会进一步限速。四个记录每个最多一段在途，若每段有效 b 字节、平均占用 D 沿，仅由记录约束的吞吐上界为 `4b/D` B/沿，保留在反方向的空位不能计入本方向。

先固定 AM 读宽，分别对照独立 MFE 入口、4R+2W。前者仍须扣除共享 bank 冲突，后者若仍单写口受限则不能按 64 B/沿建模。256 bit AM 读口单独测。每次只改变一个因素，按第 6.5 节判定。

### 6.7 异步 K 的错峰回放

复算《架构论证》v0.1 第 7 节。四条链各 128 步，每步请求一份 1 KiB A 与一份 1 KiB B，逻辑输入 1024 KiB，完全去重 512 KiB。抽象轮次每个活跃 Context 前进一步，同轮合并相同请求。下表单位是 L1 源阵列读取 KiB，串行排序默认为 0、1、2、3，每人先 A 后 B。批量方案按轮初标签先锁住全部命中，再插入缺失项。

| 启动偏移（步） | 仅合并 | 8 项串行 LRU | 8 项批量查找 | 12 项串行 LRU |
| -------------- | -----: | -----------: | -----------: | ------------: |
| 0,0,0,0        |    512 |          512 |          512 |           512 |
| 0,1,1,2        |   1024 |         1016 |          512 |           512 |
| 0,8,16,24      |   1024 |         1024 |         1024 |          1024 |

中间一行的 8 项串行 LRU 枚举 24 种固定顺序，读量 512、638、764、889、1016 KiB 分别出现 4、8、6、4、2 次。逆序可达 512 KiB。另测 4 项，串行 1022 KiB、批量 512 KiB。新插入项可能赶在旧命中被读取前将它逐出。应同时评估服务顺序、命中锁定、比较器和返回端口。

以下 Python 3 复算只需标准库。每项整块 1 KiB，8 项共 8 KiB，不能与第 6.5 节 4 行共 128 B 的行缓冲混用。完全相联、立即填充、输入版本稳定、上层总能提供数据是模型假设。偏移单位是步，不能解释为时钟周期。两片滚动 L1 遇到大错峰会等待、多留空间或重搬，实际序列随反压改变。主档在 L1 换代时使对应行副本失效。允许副本跨 L1 回收须另证不可变上层身份、权限和重取路径。

```python
from collections import Counter, OrderedDict
from itertools import permutations


def trace(delay, slots, batch=False, order=(0, 1, 2, 3)):
    live = OrderedDict()
    reads = requests = 0
    for t in range(128 + max(delay)):
        rows = []
        for c in order:
            k = t - delay[c]
            if 0 <= k < 128:
                rows.extend([("A", c // 2, k), ("B", c % 2, k)])
        requests += len(rows)
        merged = list(dict.fromkeys(rows))
        if batch:
            merged.sort(key=lambda key: key not in live)
        for key in merged:
            if key not in live:
                reads += 1
                live[key] = None
            live.move_to_end(key)
            if len(live) > slots:
                live.popitem(last=False)
    assert requests == 1024 and 512 <= reads <= requests
    return reads


d = (0, 1, 1, 2)
cases = [(0, 0, 0, 0), d, (0, 8, 16, 24)]
modes = [(0, False), (8, False), (8, True), (12, False)]
rows = [[trace(x, n, b) for n, b in modes] for x in cases]
hist = Counter(trace(d, 8, order=p) for p in permutations(range(4)))
assert rows == [[512] * 4, [1024, 1016, 512, 512], [1024] * 4]
assert hist == {512: 4, 638: 8, 764: 6, 889: 4, 1016: 2}
assert trace(d, 8, order=(3, 2, 1, 0)) == 512
assert (trace(d, 4), trace(d, 4, True)) == (1022, 512)
print(rows, sorted(hist.items()))
```

## 7. 实现接入与兼容策略

不改写受保护的旧入口。先在同等端口约束下用周期模型拆分因果，再由独立、显式选择的候选 provider 接入真实路径。以下是改动归属，文件链接标明基线可复用的职责。新模块实现与二进制编码另走版本评审。新增目标需满足第 6.0 节，禁用功能的版本只能作独立对照。

| 范围                | 接入位置                                                                                                                                                                                                                                               | 需要保持的约束                                                                                        |
| ------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ----------------------------------------------------------------------------------------------------- |
| W1 / W2             | [准入与运行](../../pipeline_validator/cosim/cu_launch.py)、[Context](../../hardware/coral_nexus/rtl/scalar/Context.scala)、[Scheduler](../../hardware/coral_nexus/rtl/scalar/Scheduler.scala)                                                          | Ticket 与 owner 精确绑定，已接受指令只推进一次 PC。控制器内部微步不占虚构的 UCE 发射槽                |
| W3 共享调度         | [phase 池](../../hardware/coral_nexus/rtl/vme/vme_phase_group.sv)、[供给提示](../../hardware/coral_nexus/rtl/vme/cu_v4_supply_arb.sv)、[链入口](../../hardware/coral_nexus/rtl/top/cu_tile_issue.sv)                                                   | 物理绑定唯一。不得直接修改旧 FIFO 头规则而继续声称旧授权                                              |
| W3 每实例           | [操作数存储](../../hardware/coral_nexus/rtl/vme/cu_operand_store.sv)、[读出](../../hardware/coral_nexus/rtl/vme/cu_am_readout.sv)、[AM 接线](../../hardware/coral_nexus/patches/w3/0701-cu-am-datapath.patch)                                          | 局部控制按真实握手更新。保留原 VRF 与 PRELOAD 路径，补齐独立候选和排空追踪                            |
| W4                  | [源锁](../../hardware/coral_nexus/rtl/memory/cu_v4_source_lock_gate.sv)、[顺序门](../../hardware/coral_nexus/rtl/memory/cu_v4_cross_order_gate.sv)、[共享访问](../../hardware/coral_nexus/rtl/memory/lsu_mslot.sv)                                     | 增加本地矩阵客户端时扩展冲突矩阵、队列、旧代检查和仲裁。与标量、向量和 MFE 逐对验证                   |
| W4 / MFE 与父级服务 | [本地口](../../hardware/coral_nexus/rtl/memory/mfe_l1_port.sv#L12-L25)、[物理事务](../../hardware/coral_nexus/rtl/memory/mfe_top.sv#L3-L17)、[外部服务](../../pipeline_validator/cosim/native_services.py#L401-L435)                                   | 双向行游标、共享租约与逻辑等待者独立、按分片结算，父级持有矩形授权及唯一发布位。旧版仍按单 owner 处理 |
| W5                  | [编译与封包](../../hardware/coral_nexus/scripts/lib/cu_kernel_build.py)、[选择检查](../../pipeline_validator/package/cu_selection.py)、[程序加载投影](../../pipeline_validator/cosim/cu_exec_projection.py)                                            | 独立版本、真实 ELF 窗口、双槽原子安装、显式拒绝向量，保留旧冻结字节                                   |
| W6                  | [终态存储](../../hardware/coral_nexus/rtl/w6/terminal_store.sv)、[最后使用](../../hardware/coral_nexus/rtl/top/cu_v4_last_use_gate.sv)                                                                                                                 | 返回信用、幂等、WAIT、取消与旧代迟到分开计账                                                          |
| W7                  | [运行编排](../../hardware/coral_nexus/verification/unit/cu/run_v4_profile.py)、[峰值检查](../../hardware/coral_nexus/verification/checkers/cu_v4_peak_diag.py)、[离线复判](../../hardware/coral_nexus/verification/checkers/cu_v4_profile_verifier.py) | 另建带版本的观察和复判入口，不得将新事件冒充旧协议的握手或混入固定矩阵                                |

**C8 接入顺序。** 以下阶段各用独立的候选身份。功能组合只在最终整合配置重新运行后才可认定。

1. **控制面。** W0/编译器先登记版本化 C8 能力和拒绝向量。W1/W2 扩充准备、准入、Context 状态和精确唤醒。W5 解耦八份执行实例与 A/B 安装槽，W6 提供 40 份基础及链终态。先以窄通路验证八路驻留、旧代隔离和第九项补位。
2. **矩阵面。** W3 以 AM 为粒度做可达授予，重构所有单 bit Context 索引和双位 mask。核对 PRELOAD、输入组、MT 及 RVV 写回各级身份。在 C8 下分别见证一台有两位 owner、四台共八条链以及长链续段。
3. **数据面。** W4 从单行矩阵事务开始，先验证输入宽写、独立 2×2 排空和错峰 bank 路由，再叠加旧客户端、跨界冲突、组播及取消。保留传统 compound 与 MFE 的可达性，不能因新入口抢占跳过旧授权。
4. **共享与交付。** 先在单个父级下验证跨 Task 子视图的静态覆盖、运行期版本与独立租约，再接 MFE 行游标、W4 三条读路径、组播和发布。必须同时有一位取消后其他人完成及整张结果失败的同一运行证据。
5. **整体验证。** W7 同一运行关联 Task、取指、真实 PE、SRAM、窄化、可见写、WAIT、退休和父级发布。补齐全链路八路证据后再进行物理方案选择。启用 C8 时检查 SV、Chisel、原生 C/C++、Python、trace 解码及形式模型中残留的 `[1:0]`、`ctx & 1`、固定两次循环与新旧 mask 混用。
6. **四 Tile 集成。** 先复用模型中的有界动作表、已发布 L2 引用与 pin，补齐固定映射和跨 GC 小块授权。再以相同放置跑独立单播与按信用分发。首轮只验证一组四个 Tile，分别保留单 Tile 证据。

**冻结边界。** [CS1 清单](../../hardware/coral_nexus/protocol/PROTOCOL_FREEZE.json) 和 [CU R6 清单](../../hardware/coral_nexus/protocol/CU_PROTOCOL_FREEZE.v6.json) 继续作为旧入口依据。新指令、descriptor、表、owner、预算、能力查询、数值或终态规则变更需要对应的独立评审、版本、向量和再封印。普通 G1 与 CU 作用域的 G1 独立执行。上游变更通过编号补丁和 [归属清单](../../hardware/coral_nexus/patches/file_owners.yaml) 管理，不改上游原树及既有证据。

## 8. 验证与性能归因

### 8.1 观察和守恒

以 [V4 探针](../../hardware/coral_nexus/protocol/cu_v4_control_and_probe.yaml#L93-L143) 为基线保留原始流。增加独立观察流，至少能还原以下关联，不允许探针控制任何功能信号。

| 观察点           | 新记录必须能回答的问题                                                                                    |
| ---------------- | --------------------------------------------------------------------------------------------------------- |
| UCE、段与 TK     | 哪一条指令被实际接受，生成哪些有编号的内部动作，哪些 TK 仍未提交？                                        |
| 源请求与复用     | 哪个请求真的读了 bank，哪些消费者同窗合并、迟到命中或回退，是否有未交付的成员？                           |
| 输入组与 PE      | 哪一行何时写完，何时被消费，提交的有效 MAC 覆盖哪些坐标和 K 区间？                                        |
| AM 与输出        | 哪次 AM 读产生哪个逻辑元素，执行了哪种舍入，最终写入地址、byte-enable、flags 和可见沿分别是什么？         |
| 终态与资源       | 哪笔配额由谁预留和释放，哪个终态被哪个 WAIT 消费，旧响应最终如何隔离？                                    |
| C8 驻留与调度    | 八个 owner 何时同时驻留、对应哪个 A/B 映像、何时合格及被接受？第九项等待哪个资源、何时取得新代？          |
| W4 数据通路      | 每沿哪些物理 bank 真的读写，读返回是否都进入私有 RAM，旧事务的 holder、逻辑引用和可见 ACK 分别何时归还？  |
| 共享对象与 MFE   | 哪些授权指向同一实际 handle、行集合与版本，谁加入、谁命中，物理填充和每个逻辑 MOVE 分别怎样结算？         |
| 读完与回收       | 哪个使用令牌还在等待，何时接稳、隔离或注销，哪一条后续读取导致了重搬？                                    |
| 父输出           | 每个子矩形的末行 ACK、覆盖凭证、取消和退休分别在哪一沿，何时允许或拒绝下游读取？                          |
| Group 调度与网络 | 哪些候选从未进入窗口，哪些只因固定槽阻塞，L2 读、NoC 注入、链路复制、各 Tile 接收与最后一项释放怎样对应？ |

按真实上升沿记录 `owner / generation / chain / segment / instance / bank / group / txn / parent / edge` 中适用的字段。多阶段同一拍的不同事件保留阶段标识和数量。区分原始记录条数、每实例有效沿、所有实例共同沿和窗口并集。Group cycle 与 DUT edge 分列。统一计量定义如下。

- 每条链核对 `effective_MAC = valid_M × valid_N × valid_K`，掩码不规则时按真实有效坐标求和。重复项、遗漏项与无效 Lane 分列。峰值分母按模式、全部配置实例（包括空闲和未获授者）及窗口长度确定，不能用单实例峰值代替整 Tile 持续吞吐。
- 每个读取物理事务应有唯一来源和最终处理，所有订阅者满足 `enrolled = pending + delivered + isolated`。统计物理服务字节、有效字节、驻留读写、网络复制、端点交付和取消浪费。跨层计数不能相加充当总外存流量。
- 每个已接受命令满足 `accepted = successful + failed_or_canceled + outstanding`，终态类别互斥。旧响应可增加诊断计数，不能改变新代资源。正常测量结束或取消静默后检查 outstanding 与各引用归零。
- 分开记录 `no_parent`、缺行、AM 忙、返回反压、bank、MFE、终态信用、组播等待和布局写回。多个原因可同拍出现，报告按位计数与等待并集，需要单一归因时预先声明互斥优先级。
- 对齐[路线图计量定义](../proposal/Coral_Nexus_Architecture_Roadmap_v0.md#simulation-metrics)。Tile 主窗从首个所需 Task 接纳到最后一块远端 L2 写 ACK，含首末拍。另报父发布、全部退休、入口排队和最慢 Tile。整机窗覆盖首个请求到外部结果完成。保留冷热、退化、P50/P99 及样本量，不用三次重复推断 P99。
- 每个读请求记录完整身份、范围、view、申请/授予/返回时刻、来源及 fanout。按唯一逻辑需求分别记同窗合并、行命中、重读、替换与旁路。层内复用率用 `(R_bytes − U_bytes)/R_bytes`，U_bytes 按分配及版本去重，R_bytes 为该层向消费者实际交付的有效需求字节，排除重放。分母为零记不适用。搬运节省另对照物理字节，不能与第 6.6 节的 r 混称。
- `fixed_slot_blocked_cycles` 按 Tile 计拍。目标固定槽忙、另有兼容空槽、其余发射条件与该 GC 的 R 租约均允许才计，每沿至多一次。GC 等慢 Tile 结清、R 已满、程序槽不足、FIFO 队首、动作表满及未进入扫描窗口分别记录。

### 8.2 试验和反例

按 [需求验收矩阵](VME_Autonomous_Execution_Requirements_v0.md#5-验收矩阵) 保存候选与原始对照。先取 N=1 测服务间隔，再取 N=2、3、4 测共享资源与不对称竞争。每组都报告理想服务模型和受约束端口模型的差距，RTL 结果单独标明。

| 实验            | 固定项                                                | 扫描项及判据                                                                                                                         |
| --------------- | ----------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------ |
| 前端与排空分离  | K、结果、AM 宽度、Frame 端口                          | 逐行与自主块写回，核对 UCE 动态指令。再固定控制，扫描 AM 读宽，核对实际读与写回尾部                                                  |
| 供数与 K 段分离 | 输入顺序、源读量、完整 K                              | 窄/宽写 × 逐步/段提交。看哪种组合减少缺行和无父指令窗口                                                                              |
| 复用分层        | 同一矩形、内容和工作量                                | 先比私有与共享入站，再在共享对象上对组播开关 × 行驻留开关做 2×2 对照。首请求者取消，延后申请通过独立 WAIT 消费。对照关闭时功能仍正确 |
| 调度            | 同一合法 DAG 和数值合同                               | 独占、同 owner 交叠、跨 owner 分时。短链混合长链、反序到达、禁止绕行的反例。报告两侧最老请求等待                                     |
| 数值与布局      | Ex4、Ex5、矩形尾块                                    | 核对 C、T、TK 与软件实际读写。独立测 VME 写回的普通、转置与下一阶段 A/B 消费，不以 Ex5 代替直接输出验收                              |
| A13…A15、A19    | C8/N4、私有 Frame、交错长短链                         | 屏蔽 0/1、轮流取消 0…7、复用同 PC、注入信用差一项及 stale 代次。保持七位同伴可推进，八路全满后再核对安全补位                         |
| A16…A18         | 同一组合法矩阵输入和逐坐标 oracle                     | 扫描 AM 32/64/128/256 bit、同 bank 和错峰、静态就绪及真实 MOVE 混跑。分别报告每沿接受/返回/写入的直方图和尾部欠账                    |
| PPA 归因（A20） | 固定全部逻辑工作与 N4，分别跑短 K、长 K、混合与依赖链 | C8 上限制活跃数，再独立比较各物理配置，报告能量、吞吐和面积归因。以单条严格依赖链检查额外驻留的固定成本                              |
| A21、A22        | 两 AM、两 G、两片共享输入，长短指令分别构造           | 在同一运行观察八个不同 owner 已取得非零进度且均未完成，再逐条接续。另用短 K 同拍见证一份排空和另一份 MAC。记录首次让行与等待环       |
| A23、A24        | 同组、异组、同号异物、跨代，标量/RVV/VME 混用         | 分开核对计划、握手和接稳时刻。加入与末行同拍、取消与回包同拍、跨界读取均注入反例                                                     |
| A25、A26        | 两端跨步、非方阵、四块及九块以上拼接                  | 逐字节重建矩形，注入重叠、空洞、末行丢 ACK、旧代写入及一块取消，核对唯一发布和重新提交                                               |
| A27、A28        | 形状精确匹配、真实编译布局、温度及外部服务            | 未登记形状拒绝，已登记尾部逐元素对照。用独立 RVV 和标量用例分开报告共享收益和检查开销                                                |
| A29–A32         | 同一 16 块、同版输入和固定 pin                        | 先核对 16 个结果的映射和独占写，再核对不同目标集、延迟回包、单人取消、无后备循环和单播回退                                           |
| A33–A36         | 相同逻辑任务与排序约束                                | 分开测副本容量、控制策略、映射及后端。核对各层字节、停顿、回收与精度                                                                 |
| A37、A38        | 从编译、生成、装载、模型四侧导出工程表并比较          | 校验字段与派生上限，针对每个表做刚好满、再来一项、同拍归还与取消。按两个端点的服务边界重建 768 段                                    |
| A39、A40        | 父表、跨窗回执、吞吐与 PPA 决策                       | 注入末窗取消及旧窗回执。用刚好等于阈值与越过阈值的成对样本核对结论，无物理数据必须保留未验证状态                                     |

先复用 [基线数值 oracle](../../hardware/coral_nexus/verification/oracle/cu_v4_oracle.py) 的数学语义。新增 oracle 通过逻辑坐标独立重建，不能共享被测 AGU、布局索引或订阅表代码。变异测试至少移除一次返回、复制一个订阅、错接一条链、提前解除一个源锁、把 TK2 改成两个 TK1、漏掉第一次窄化、交换转置步长、在旧代写入新槽。每一变异必须因目标语义失败被拒收。

**形式验证。** 先冻结独立规格、环境条件和观察关系。对分配互斥、组覆盖、分支交付、仲裁公平和释放谓词做叶级检查。对有状态的 K 游标、取消、所有权和信用做时序精炼。Chisel 先展开，导入真实生产 RTL，固定来源和参数，检查复位、步进与观察等价、独立冷重放和公理。参考 [既有取消模型](../../hardware/coral_nexus/verification/formal/cu/V4CancelReuse.lean) 与 [容量模型](../../hardware/coral_nexus/verification/formal/cu/V4Capacity.lean)。协议级结果、叶级生产证明、有限模型和整 Tile 结果分列。未覆盖或不支持的时序明确标记，不能由单元仿真代签。

**已有 C8 回归的边界。** 以下入口能核对 Python 配置、覆盖一次性发射与既有准入规则。它们不覆盖新增的 C8 RTL、宽 AM 物理口与 W4 事务流水。第 6.4 节脚本只校验理想发射地址。

```bash
conda run -n elenor-validator python -m pytest -q -n0 \
  pipeline_validator/tests/test_runtime.py::TestFidelityModes::test_held_engine_launch_issues_once_and_parks \
  pipeline_validator/tests/test_runtime.py::TestFidelityModes::test_context_count_bounds \
  pipeline_validator/tests/test_runtime.py::TestFidelityModes::test_dispatch_pinned_same_context_serializes \
  pipeline_validator/tests/test_runtime.py::TestFidelityModes::test_dispatch_pinned_context_binds_requested_index \
  pipeline_validator/tests/test_runtime.py::TestFidelityModes::test_dispatch_pinned_context_out_of_range_fails_at_load \
  pipeline_validator/tests/test_cu_admission.py
```

**基线可重放范围。** [追溯矩阵](../../hardware/coral_nexus/verification/matrix/cu_v4_traceability.yaml#L15-L40)引用的 T002、N4 计划与 T013 评审已在本次取证树内补齐，静态检查可重跑。旧归档另按[保留与恢复边界](../../review/Coral_Nexus_Tile_Redesign_Baseline.md#L124-L132)核查实物，不将静态通过当成 RTL 重放。

**复跑入口。** 以下从仓库根执行的命令用于检查现有基线规则与测试入口。实际 RTL 需要 [维护手册](../../hardware/coral_nexus/MAINTENANCE.md) 规定的依赖、构建物和场景。主档的 A01…A40 按新版本注册后再执行。以下旧入口不能验收新增能力。

```bash
conda run -n elenor-validator python hardware/coral_nexus/verification/matrix/cu_v4_traceability.py --check
conda run -n elenor-validator python -m pytest -q -n0 \
  pipeline_validator/tests/test_cu_v4_ex3_kloop_package.py \
  pipeline_validator/tests/test_cu_v4_ex4_relu_package.py \
  pipeline_validator/tests/test_cu_v4_ex5_matmul_add_matmul_package.py \
  pipeline_validator/tests/test_cu_v4_profile_verifier.py
```

### 8.3 对照顺序及非矩阵工作负载

实验编号沿用架构稿，前缀 `Reuse/` 区分旧版 C2 硬件和其他实验。先跑 B0、B1、B2，再分别加 C1、C2。单 Tile 模型保留完整回压，Group 加入后用 B3 对照 B2。每次只变一项，分别报告新增结构所需资源以及相同面积预算下的机会成本。

**主档与归因分开。** P0 采用 B2 加四个显式行副本，G 采用 B3 加相同行副本。自动替换块的容量固定为零。单独重放 B0…B3 时都关闭这四个行副本，随后在 B2 或 B3 上只打开行副本测净收益。Reuse/C1、C2 的 1 KiB 块与该 128 B 行存储分开计费，对照两侧必须使用相同的行副本设置。

| 实验        | 固定项与变化                                                             | 采用或否决依据                                                               |
| ----------- | ------------------------------------------------------------------------ | ---------------------------------------------------------------------------- |
| Reuse/B0–B3 | 按第 6.6 节逐层增加，B2 与 B3 均固定四 Tile 放置作跨 Tile 对照           | 源读下降要能对上目标交付和回执，记录最慢者及尾延迟                           |
| Reuse/C1    | B2 加只读自动替换副本，逐项试 0、4、8、12、16 个 1 KiB 块及真实行粒度    | 比较串行、批量、轮转和有等待上限的命中优先。计标签、回填、端口、锁定及能耗   |
| Reuse/C2    | B2 加相同有效容量的显式保留槽，编译器声明使用与最后释放                  | 预算独立，慢读者不得占住另一条链的必需输入。与 C1 同样检查全 miss 和关闭     |
| Reuse/D1    | B3 对照动态选槽。双方相同的逻辑流、R 上限和物理预算，单独扫描 R=1 和 R>1 | R=1 只比重映射。R>1 才能评估一对多。计动态分配、父子追踪、取消扇出和完成聚合 |
| Reuse/D2    | 热点所在层单独试只读或通用 Cache。保持同等容量及外存约束                 | 若没有可归因的端到端收益，保留两级 SPM。额外验证替换、重取与写回拥塞         |

| 负载                               | 可共享与须私有的部分                                          | 失败边界                                                                                                                  |
| ---------------------------------- | ------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------- |
| GEMM、Decode                       | 比较二维放置与小 M 沿 N 分块。A 可共享，B 可流式旁路，AM 独占 | M=10、N=1024、K=2048 时不拆 K 仅 64 个输出任务。有效 A 为 40 KiB，B 为 4 MiB。缓存不能消除冷权重首次读取，尾 M 需合法后端 |
| 卷积、逐元素                       | 复用同一权重或广播参数，输出按块独占                          | 重叠窗口拆分、对齐及重排的字节另计。无重复流用旁路对照                                                                    |
| GQA 与分页注意力                   | 只共享已发布 KV 子块，在线最大值、归一化和及输出私有          | 页追加、换代及有效范围变化要重新授权                                                                                      |
| Softmax、LayerNorm                 | 同行输入或参数可共享，行统计量私有                            | 跨 Context 合并统计量需要明确的归约顺序及依赖                                                                             |
| Gather、Embedding、Scatter、Reduce | 对照重复索引与随机索引，记录热点层和有效字节比                | 输出次序不能变。无原子操作时证明写互斥，或显式分桶后由单写者合并                                                          |

此表是编译与访存对照，未登记算子只做访问轨迹或受控拒绝，不新增硬件能力。先验证数值、隔离、取消与有限背压下的进展。固定模型组合、质量、外存、预热和延迟预算。闭环吞吐、J/次和单位面积吞吐的改善超过测量误差且满足约束后，才考虑开启对应选项。1、4、16 Tile 的固定总问题和固定每 Tile 工作量分别报告。比较 Thor 还需相同质量、批量、输入长度、并发和整机功耗边界，并校准 NoC 与外存。

## 9. 风险、取舍与评审决策

| 风险                         | 早期信号                                                        | 应对及停用条件                                                                            |
| ---------------------------- | --------------------------------------------------------------- | ----------------------------------------------------------------------------------------- |
| UCE 减负后 W4 饱和           | 指令显著减少，输出间隔不变，bank 和写回等待上升                 | 用第 6 节重算真实端口，优先减少写读往返。没有持续收益时不扩大实例池                       |
| 自动共享引入长路径           | 权限查找、目的 ready 与选择器成为关键路径，或慢受众放大尾延迟   | 限定同键窗口，逐支路缓冲。无同窗受众时单播。若无法提供必需的跨 owner 共享，只报告私有对照 |
| 额外状态带来死锁             | 已接受链无法取得最后一个返回位置、同一资源被两套映射占用        | 原子准入、专用完成通路、联合等待图与故障注入。存在未解释闭环就禁用该配置                  |
| 舍入或布局改变语义           | 中间值、异常、NaN、零符号或 WAIT 顺序变化                       | 分步核对窄化、原 RVV 与实际下游取数。任何放宽均需重新审批数值合同                         |
| 宽读和转置损害 MAC 时序      | MT 读 mux、PE 写冲突或大扇出拉长反馈路径                        | 优先隔离于输出流水，比较小块重排。无法达到目标频率时回退                                  |
| 八路驻留放大状态和旁路       | RF、ROB、取指、取消广播占用明显上升，频率下降抵消等待缩短       | 优先分区与门控，保留 C8 功能依据，再比较低驻留目标。缩减队列前重新验证无死锁              |
| W4 峰值达不到                | 同组或同 bank 碰撞、旧 holder 占用、返回槽不足，或出站 MFE 饥饿 | 将错峰样例与真实布局比较，定位端口空转和 bank 占用，证据不足时按实际降档报告              |
| 接口与验证代价过高           | 依赖隐藏推断、旧证据不能重放、开发需要改动大量无关后端          | 维持最小的逻辑链/段/块控制接口，将后端形状和数值能力留给各引擎描述                        |
| 首个申请人退出或版本提前回收 | 合法等待者丢返回，或同地址不同代相互污染                        | 独立对象身份、父级租约、逐个读者结清与重搬证据。无可用版本时拒绝错误复用                  |
| 固定槽造成空转               | 一台 Tile 的其他槽空闲，关键工作在等指定槽或同一 GC 的慢 Tile   | 分开测槽位映射与 GC 换代等待。只有对应瓶颈在关键路径且覆盖新增代价才引入动态映射          |
| 错峰回放过于乐观             | 批量标签匹配、数据端口或命中锁占满，回压改变后续请求顺序        | 对照真实 bank 及不可丢失的返回，按实际重读、额外填充和等待重新评估容量                    |
| 共享节省被写回吞没           | 源读减少，MFE 和父级完成时间不变                                | 检查 W4 写服务及实际端口拓扑，先量化等待和预打包成本，再决定是否需要独立通路              |
| 拼接产生假成功               | 三块已完成而第四块被取消，或旧写进入新结果                      | 父级保存独立完成记录，逐行覆盖、失败封锁、旧代静默缺一不可                                |

**建议的评审顺序。** 先复核指令级供数与双 owner 归属、共享生命周期、矩形权限和唯一发布。用第 5 节的反例筛除可能死锁的方案。再在 C8/N4 下比较 AM、W4 与混跑 PPA。首版功能范围见[需求](VME_Autonomous_Execution_Requirements_v0.md)，工程参数统一使用第 6.0 节。新二进制协议与工艺实现另验。上述工作不改变既有合同或签收状态。
