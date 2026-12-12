# CU 数据模型 v0：身份、预算与状态转移

下列是实现者共同使用的**逻辑模型**，不要求在每个接口传一整份结构。压缩为表索引或端口号时，必须证明索引仍指向同一在途身份。旧 MAT 和 C048 类型继续服务旧目标；不得直接给旧 wire struct 追加位。字段宽度、最大在途数及回绕上界由 T002 从并发预算生成。

| 实体与权威                   | 关键字段与关系                                                                                                                                                            | 验证规则                                                                                                                                      |
| ---------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------- |
| `TargetCaps`，独立目标生成器 | `TargetCaps.instance_count`、`TargetCaps.profile`、每实例完整 AM 数与字节、操作数组数与字节、RVV 执行变体、入口/观测版本                                                  | N≥1，生产 CU 变体每实例至少两份完整 AM、两组完整 A/B；控制消融不是合格变体。几何、数值、运算单元、可寻址范围和功能 ABI 进入目标身份           |
| `ProgramPolicy`，W5/Loader   | `ProgramPolicy.identity` = program ID/version/package hash/epoch/slot；`ProgramPolicy.entry_class`、Frame/L2 能力、链与事件预算、各 phase 最大实例数与静态事件产生/消费图 | 独立目标匹配、ELF/元数据一致、合法控制流和栈上界；不能从另一个 ready 的 slot 借策略                                                           |
| `TaskBudget`，W1/W3 准入     | `TaskBudget.owner` = TaskKey + Tile/Context 槽及 generation；`TaskBudget.pairs` = 该 Task 的最大并发双槽实例需求；Frame identity、只读 L2 binding 表、终态信用            | 容量承诺按 Task，不因换 Context、链或重放重复扣账。无矩阵工作为 0；请求 k 台均需流水时计 k 对。Frame 保留到真正退休。AM 信用不是执行租约      |
| `PhaseGrant`，W3             | `PhaseGrant.demand`、`PhaseGrant.instances`、owner、phase generation、请求序号、逻辑执行槽到物理实例的映射                                                                | N=1 兼容一台，N≥2 时 `1 ≤ k ≤ min(2,N-1)`，且不超过预算；fresh 按公平顺序全成或全败。已授予不重复申请；逻辑槽由软件选择，物理号只供设备与观测 |
| `OutputChain`，W3            | `OutputChain.key` = owner + phase generation + logical chain + incarnation；实例、AM bank、K 游标、seed、有效 mask、输出 view、未结清操作集合                             | 每输出一条链，不能由两实例同时累加同 C；seed 完成才接受对相同状态的 MAC；按既有数值顺序；同一物理 bank 的旧 chain 不可覆盖                    |
| `OperandGroup`，W3/W4        | `OperandGroup.binding` = owner/phase + logical execution slot + input block + group generation；A/B 分项/拍有效掩码、已接受读者                                           | 两半区 A/B **俱全**且匹配当前 K/块/配置才 ready；最后消费者/旧在途返回还在时禁止重填，即使 L1 源半区已经释放                                  |
| `Move`，W4                   | `Move.key` = owner + 动作序号 + Frame/binding generation；`Move.range` = 两个受检半开区间、方向、权限；事件槽、已接受/已可见字节或 beat 账本                              | 包络外/溢出不接受。未知别名保守冲突；完成前先确认数据面的真实本地写可见或本地读结清与所需远端 ACK。重放不能重复接单                           |
| `Terminal`，W6               | `Terminal.key` = owner + token kind + logical slot + incarnation/序号；success/fault、发布边界、持久事件槽                                                                | 每个受理动作只有一个终态；被取消的等待者不再 wake。记录满须背压或提前预留，不覆盖未消费身份。诊断日志不能成为功能 ACK                         |
| `EdgeRecord`，只读观察器     | `EdgeRecord.edge` = 本次 run 的 DUT 上升沿；`EdgeRecord.kind`、实例、逻辑链/块、group/bank、owner/generation、有效 lane/beat                                              | L/M/D 三种记录能在同一 edge 并存，不得用单选原因码丢掉另外两种。禁止汇总不同 run 或不同实例求交集                                             |

## 状态机与记账点

1. **准入预算**：`UNBOUND → BUDGETED → ACTIVE → QUIESCING → RELEASED`。在 `BUDGETED` 预留的是可兑现容量、输出空间和必要可靠记录；达到 `ACTIVE` 并非实例已经分配。N 对私有物理 bank 也可以提供 Tile 级可替换的配对信用：`Σ owner.pairs ≤ N`，`owned_instances(task) ≤ owner.pairs`。未映射信用不指定某一物理实例，所有实例同构，已映射且仍有活状态的实例不能转给他人。N=1 的能力边界不保证同时准入两个均需两份 AM 的任务；不降低任一已准入任务的承诺。
2. **阶段**：`REQUEST → PARKED 或 GRANTED → EXEC → ENDING → TERMINAL_STORED → RELEASE`；失败由 `CANCEL_DRAIN` 汇入唯一失败终态。收齐所有必要输入生产承诺后才能申请；有满额请求时不能拿一台等另一台。每个逻辑执行槽独立收链事件；对组外转交需所有槽都安全。同拍 free、wake、reset 的线性化顺序：先取消失效身份，再处理旧义务/可靠存储，再以更新后的空闲集合授予有效请求；一个实例不能同拍双授。
3. **AM bank**：`FREE → SEEDED → ACCUM → FINAL_COMMITTED → DRAINING → OUTPUT_VISIBLE → FREE`，旧物理访问必须已结清，可靠终态空间已保证。`END` 关闭链的已提交集合，不等于 free；交付 drain beat 不等于 BF16 store 已可见。`bank0` 处于 DRAINING 时 `bank1` 可处于 ACCUM；切换不能改写 bank0 的配置快照。配置/flags 相关依赖按 op 序结算。
4. **L1 输入半区**：`EMPTY → MFE_FILL → LOCAL_VISIBLE → LSU_READING → REUSABLE`；输出半区：`PRODUCING → STORES_VISIBLE → MFE_READING → LOCAL_READ_CLOSED`。L2 terminal 另行结算。**操作数组**：`FREE → FILL_A/B → READY → CONSUMING → FREE`；tag 与有效位按真实数据写入/消费更新，不按 submit/retire 脉冲更新。对未知 range 的较早写或被背压的读，后续动作不能越过可能重叠的范围。
5. **故障**：owner 被禁止发新动作但仍能退休旧操作和返回 credit；不靠 timeout 清 ID。`accepted = completed + confirmed_cancelled + outstanding`（按 owner、资源种类）；已产生外部写不算可回滚。将迟到、重复和不同代响应分别计账。Task/global fail-stop、冻结新发射、可靠错误回执、重新准入顺序沿用 W6；恢复后重新 seed。ID 将回绕且旧身份仍可能返回时停止复用，直到有 quiescence 证据。

举例：N=3，A 预算两对，B 一对，分别阶段申请 2/1，三台可同时工作；A 只剩一条 ready 链不意味着 B 可夺取其仍有未结清读出的实例。若 A 的 WAIT 依赖其 WAIT 后才发出的 END，拒绝该程序顺序；FIFO 公平和多一份 AM 都不能解这种环。

N=4 的双 Context 满载例：A、B 各预留两对，合计四对。两个阶段各申请二，要求同拍持有的两个实例集合各有两个成员、交集为空、并集覆盖整个池。每边的逻辑槽号都可以是 0、1；它们不能替代 owner 或物理实例号。只归还 A 的一个 AM bank 不会释放 B 的任何信用，也不允许 A 再申请第三台。具体证据见 [T014](guides/T014.md)。
