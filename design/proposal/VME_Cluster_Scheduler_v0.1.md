# UCE + 多 VME + RVV 的 Tile 级调度器设计

**提案 v0.1 · 2026-12-17 · 单 Tile，两个驻留 Context，四台 VME，沿用原版 RVV**

本文按 [Elenor / coral-nexus 5121588](https://github.com/Alwaysproblem/Elenor/tree/5121588bc59fcb998b1c8b9623263685647c429f) 的 CU 路径设计。模块名、队列深度和策略是建议值。文中基线数字取自仓库记录，本次未改动或运行 RTL。

## 1. 决策

保留 UCE 的 Context 内有序提交。扩展 W3 的 VME 实例池控制器，为每个实例增加独立的小型顺序控制器，另在共享端口上仲裁已经授权的请求。调度粒度分三层。

| 层级 | 资源 | 决策 |
|---|---|---|
| UCE | PC、Context 状态、ROB、寄存器依赖 | 哪个 Context 的合法连续指令前缀可以提交 |
| Tile 共享控制器 | Task 预算、实例组、L1/LSU 端口、返回服务 | 哪个 phase 拿到哪组实例，哪条读写请求先获得端口 |
| 每 VME 本地控制器 | 两组 operand、两份 AM、Zvt RS、读出队列 | 下一条合法 TK2 何时能执行，下一组数据是否会迟到，旧输出能否排空 |

**目标**是最大化固定工作量下的有效 MAC/s，并缩短输入提交至最终 Y 在 L2 可用的时间。分别观察各实例的计算空洞和整体完成时间。只提高持有率或三段重叠次数不足以判定收益。

## 2. 控制与数据边界

```mermaid
flowchart TB
    A["UCE · 有序提交"] --> B["W3 · 阶段授予和路由"]
    A --> V["RVV / LSU"]
    B --> X["VME 0…3 · 各自独立的控制器"]
    X -->|"缺数和排空需求"| Q["共享端口仲裁"]
    Q --> F["W4 · Frame / L1"]
    V <--> F
    F -->|"授权的读响应"| L["每实例输入组 0 / 1"]
    L --> M["Zvt RS / PE"]
    X -->|"本地选择"| M
    M <--> H["AM 0 / 1"]
    H --> D["已提交旧结果的读出"]
    D --> V
    D -->|"返回与写入结算"| T["W6 · 可靠终态"]
    T -->|"唤醒 / 回收"| A
```

图中 L1 至输入组是数据流简写。兼容模式保留经向量 LSU 的 VLE、VRF 副作用和已授权的 W4 返回分送，不增加第二次读取。RVV 后处理或存储到 Frame 后，按程序由 MFE 写回 L2。读出本身不能触发成功发布。

- W1 按 Task 预留可兑现容量。N=4 时两份 Task 可各取两对，每对映射一台实例的两份 AM 和两组操作数。每 Task 的最大实例数仍为 2。两份 Task 共享 16 个可靠终态记录的物理上限。每 Context 同时最多一个读 MOVE、一个写 MOVE。MOVE 数与 L1 内部可流水的行响应数分别核算。
- W3 在 phase 获授时一次分配所需实例，先锁定 owner 和逻辑槽映射。旧组持有期间禁止增配。一个输出链在同一实例、同一 AM 上按 K 递增累加。两个 Context 均可使用任意合法实例组合，活链不迁移。
- W6 对已受理义务可靠结算。旧 bank 的轮回遵守相应的 END、终态实存、匹配 WAIT 和旧访问清零。实例组交给其他 owner 还要满足整个 phase 的结清条件。W1 的 Task 预算按 Task 生命周期归还。三者分开记账。

## 3. 建议增量模块

| 拟议模块 | 每 Tile 数量 | 主要寄存器及动作 |
|---|---:|---|
| `vme_cluster_ctrl` | 1 | 复用现有 phase 授予和路由。记录每个实例的 owner、phase、逻辑槽、可用掩码和需求摘要。禁止另造一份所有权真值 |
| `vme_local_seq` | 4 | 每实例两条链状态，复用 RS 与返回跟踪。每条链保存下一合法 MAC 的引用、K 游标、掩码和模式。新增的引用可以是索引，无需复制矩阵 |
| `vme_fill_ctrl` | 4 | 复用两组 A/B 行有效位、group generation、消费者引用、末次返回。建议用两个 32 B 暂存槽替代单槽并串入有背压的写入流水 |
| `vme_drain_ctrl` | 4 | 保留现有读出队列与 16 行暂存，跟踪待排 bank、有效行、返回空间、END 与旧写结算 |
| `vme_mem_arb` | 每个实际共享端口 1 个 | 只接收该端口合法请求的摘要。按紧迫性和等待年龄选 winner，处理相同 L1 bank 冲突。无权绕开访存定序 |
| `vme_perf` | 4 份本地计数器和 1 份汇总 | 记录有效工作、可发未发、供数和回收阻塞，区分 VRF 与 PRELOAD |

**状态分配原则。** 实例本地状态含 `owner_ref, phase_gen, slot, chain_incarnation, bank, group_gen, slice, tk, mode, mask, parent_tag`。可以索引既有表项，表项在旧响应消失前不得换代复用。完整 owner 包含 Task 身份和 Context 槽及其 generation。返回按提交时的身份结算。

### 本地三路并行握手

```text
L_fire = staged_valid ∧ owner_live ∧ target_word_writable ∧ ram_accept
M_offer = authorized_parent ∧ owner_live ∧ next_k ∧ seed_committed
          ∧ source_ready ∧ am_hazard_clear ∧ result_credit ∧ order_ok
M_fire = M_offer ∧ pe_accept
D_fire = final_committed ∧ old_bank_readable ∧ drain_reserved ∧ sink_accept
```

这是功能条件。RTL 需保留 parent、RS、PE 子操作各自的握手和标签。只在对应的真实 fire 上推进该级计数器，不能让一个 PE 子块的握手重复推进整条 TK2。被背压时锁住 payload 和身份。三个通路允许同拍动作。若源为 VRF，执行原 VRF 依赖检查。若源为 PRELOAD，只要求当前 TK2 对应的两行 A 与两行 B 已完整落入正确组。

每台 VME 独立选择已获授权、符合既有 RS 顺序和端口条件的操作。只有在两条链的下一步均可合法选择时才仲裁。默认延续当前链以减少切换，若另一条已就绪链持续等待，给予有界服务。仲裁后若 PE 尚未 ready，保持选择。若底层只支持单队首，首版维持该接口，避免误把两个 bank 当成两个独立发射口。实现跨链跳过需要独立候选位和顺序验证。

### 共享供数仲裁

在本地统计从当前 TK2 起连续可算的步数 `r`，不把中间缺行以后的就绪位计入。对每台实例形成一项即将阻断计算的需求。若已知下一次消费距今 `d` 拍，纯计算 TK2 间隔为 `I2`，则首个缺失步的需求时刻估计为 `d + r*I2`。

```text
slack = cycles_to_first_missing_step - estimated_remaining_service
```

估计包含尚缺的行、已受理返回、实际 RAM 写入以及队列等待。只把已受理但尚未落地的请求计入预测，不能提前设置 ready。控制路径可按余量量化为“已断供、将断供、预取”三档。上一拍寄存摘要驱动仲裁，本拍再核对 owner 与端口合法性。避免 L1 ready 经全局比较器组合反馈至 UCE。

1. 先兑现已接受的不可暂停返回，独立保留完成、取消与写回服务能力。
2. 对共享端口，持续等待的 drain、普通 RVV、读请求使用轮转的保底服务机会。让长期饥饿者能越过紧急类，禁止永久读优先。
3. 其余机会优先给能补齐最早缺失 TK2 的行。旧 AM 即将阻塞下一输出时，使其 drain 或所需 RVV 存储进入紧急类。同档按年龄和轮转。
4. 如果缺少尚未由 UCE 提交的父指令，记 `no_parent`。可向 UCE 提供供数提示，在既有合法 Context 队首之间做选择，或者让编译器调整交错。不得越过当前 PC、WAIT、未知别名或未授权指令。

### 建议的时序切分

- **本地快速路径。** 计算当前 TK2 的同时，按下一 K 游标读就绪位，产生下一候选。发射沿用本地 RS 和 PE ready/valid，不走共享端口仲裁。若空槽由返回释放，只在标签和 RAM 读写冲突许可时做同拍旁路，否则按下一拍可用处理。
- **共享慢路径。** S0 从每个实例收一项缺行请求和一项需要排空的请求，携带端口、bank、年龄和紧迫性。S1 每个独立物理端口用两级 2 选 1 对四台实例做比较，再与同端口 RVV 请求协调。S2 复查代次和 credit、锁存获胜者并在握手时扣账。一个请求若可用多个端口，要做唯一分配。端口不接受时保留已对外宣告的有效请求，不能重扣信用。流水深度是起点，综合后按关键路径调整。
- **生产者在 UCE 时的限制。** 若 W4 只能按已发 VLE 返回，仲裁器只能对实际存在、允许改序的访问仲裁。供数提示应在请求进入不可绕行的队列之前生效，不允许强行改变已接收响应次序。若无候选，优先用编译器把下一组 A/B 的读取提前到独立 MAC 之间。

建议用三个局部断言约束实现。第一，合法操作已在本地且所有执行条件满足时，下一可接受边沿必须发出，除非取消或显式顺序栅栏生效。第二，旧 bank 的 drain 停顿不能单独否决另一 bank 上资源独立的 MAC。第三，任一响应的实例、代次和 parent tag 必须等于分配时的快照。三项都要在单侧 64 拍反压和同拍多返回下检查。

## 4. 两种必须分开的流水

**长 K，输出 Y0 跨片累加。** Y0 在 AM0 上只 seed 一次。输入组 0 算第 j 片时，输入组 1 预装 j+1 片。跨片继续写 AM0，直到最终 K 完成。输入组的最后一次 RS 消费和所有匹配旧返回均结清后再覆盖。增加 AM 数量不能消除同一 Y 的累加依赖。

**连续独立输出。** 下表按逻辑阶段说明，并非等长周期或实测时序。假设前一输出已经安全提交，下一输入组可被使用。

| 阶段 | L · 输入 | M · 有效计算 | D · 旧结果 |
|---|---|---|---|
| 预热 | Y0 → G0 | — | — |
| 1 | Y1 → G1 | Y0 → AM0 | — |
| 2 | Y2 → G0 | Y1 → AM1 | Y0 从 AM0 读出 |
| 3 | Y3 → G1 | Y2 → AM0 | Y1 从 AM1 读出 |

Y2 的预装无需第三份 AM。若 AM0 尚未满足安全轮回条件，阶段 3 必须推迟。当前 seed 使用 MT 写口，必须核对与 PE 写回的冲突。需要优化时，可以另设预清零或首次写入初始化方案，先证明掩码、带 seed 运算、舍入及 flags 等价。

## 5. 带宽与容量的第一轮核算

单实例完整 BF16 片为 16×16×32，共 8192 MAC，16 个 TK2，每 TK2 输入 128 B。每个输出累加 S 片，最终读出 1024 B FP32。定义 I2 为独立测得的计算侧满速 TK2 启动间隔，单位为 cycles/TK2。满速每片目标为 16 I2 拍。

- 每实例输入需要 128/I2 B/cycle。四台无复用时共享供数需要 512/I2 B/cycle，加上其他读写竞争。共享一次 L2→L1 搬入不能自动抵扣 L1→各实例的读取。
- 每实例 AM 排空的平均需要为 64/(S I2) B/cycle。单独一条 32 位读口即使无反压也需要 256 次有效字传输。读出、RVV 接收和最终存储还要分别核算。
- 四台合计需要每拍 4/I2 条有效 TK2 父操作。还需核算加载、选链、控制和存储的指令槽及退休能力。
- 当前 R5 PRELOAD 满行路径中，32 B 行接收占一拍，内部每拍写一个 32 位字，共八拍。单行暂存在最后一字写完的同拍不能接新行。连续满行最小接收间隔 9 拍，四行/TK2，完整片稳态至少 576 拍。对这一条无额外复用的路径，计算吞吐相对纯计算峰值最多为 min(1, I2/36)。这是供数上界，不能直接套到 VRF 路径。
- 例设 I2=8，四台需 64 B/cycle 的有效输入。单实例需 16 B/cycle。双行暂存只消除交接气泡，32 位写口仍跟不上。128 位连续写恰好达到理论输入速率，256 位可留出余量。若 S=1，原 32 位读出口也不足以每 128 拍排空一份 1024 B 输出。这里的 8 是算例，未宣称现有 VME 达到该速率。

## 6. 无死锁的边界

- W1 先兑现配额和终态信用，阶段按组原子授予。禁止持一等二、跨 owner 等待未准入阶段、先 WAIT 后提交自身 producer 或 END。编译器和 Loader 同时检查事件关系、PC 提交顺序与资源复用顺序。
- 占有阶段的命令始终有完成路径。不让新请求占满必须用来排空旧命令的返回空间。每一不可撤回动作的返回满足 `occupied + reserved ≤ capacity`。取消先停止新动作，已接受的响应继续结清或确认隔离。超时只告警。
- 不能把所有 PE 永远优先于 RVV。RVV 若负责旧结果回收，它被饿死会让双 AM 均无法复用。对每个竞争端口保留可证明的服务机会。下游永久拒绝时只保证安全停顿。
- 上一轮的抽象无死锁定理假设已发任务能独立完成。本设计还需要逐项证明 Frame、指令队列、W6 和 bank 持有者满足该假设。不能据此直接宣布 RTL 无死锁。

## 7. 落地顺序与验证

1. **先诊断。** 沿用原程序和原版 RVV，对每个实例记录 `phase_owned`、合法 parent、当前 TK2 缺行、seed/AM 阻塞、PE ready、有效 mask、旧 drain、W6/WAIT 和执行端口。保留并发的 L/M/D 位，再给空洞分配互斥主因。按 VRF 和 PRELOAD 分组。
2. **先改已授权的供数。** 比较原单槽、两行暂存、两行加宽写入、再加紧迫性仲裁。分别测 I2、行接收间隔、逐实例有效 MAC、L1 读写冲突和 Y@L2。跨行交接时保留完整 owner、group generation 和 replay 检查。
3. **按证据扩展。** 若 `no_parent` 主导，先优化内核发射顺序。若仍受 UCE/RVV 指令投喂限制，再评估有界 K 循环描述符。该扩展需新建授权路径，验证每步 PC 或等价身份、K 顺序、异常、取消、flags、退休与 W6。不能让本地控制器暗中合成未来指令。
4. **回归。** 复用 N=2 的 1+1、N=3 的 2+1、N=4 的 2+2。加入长 K、短 K、非整尾、延迟单侧返回、强制 W6 背压、同拍多返回、取消换代及 RVV 融合。固定输入、资源说明和窗口。核对逐位结果、flags、信用、重用和最终发布。若只增加重叠而整窗变慢，保留为诊断结果。

## 8. 仓库锚点

以下链接固定在本次核查的提交。

- [UCE Scheduler.scala](https://github.com/Alwaysproblem/Elenor/blob/5121588bc59fcb998b1c8b9623263685647c429f/hardware/coral_nexus/rtl/scalar/Scheduler.scala#L24-L57) 与 [阶段和 WAIT 控制](https://github.com/Alwaysproblem/Elenor/blob/5121588bc59fcb998b1c8b9623263685647c429f/hardware/coral_nexus/rtl/top/cu_tile_issue.sv#L411-L461)。
- [CU 几何、配额和信用](https://github.com/Alwaysproblem/Elenor/blob/5121588bc59fcb998b1c8b9623263685647c429f/hardware/coral_nexus/protocol/cu_target_v1.yaml#L21-L52) 与 [执行协议](https://github.com/Alwaysproblem/Elenor/blob/5121588bc59fcb998b1c8b9623263685647c429f/design/coral_nexus_compute_utilization/contracts/execution.md)。
- [R5 单行暂存和接收门](https://github.com/Alwaysproblem/Elenor/blob/5121588bc59fcb998b1c8b9623263685647c429f/hardware/coral_nexus/rtl/vme/cu_operand_store.sv#L303-L383) 与 [行内字推进](https://github.com/Alwaysproblem/Elenor/blob/5121588bc59fcb998b1c8b9623263685647c429f/hardware/coral_nexus/rtl/vme/cu_operand_store.sv#L726-L754)。
- [双 AM 端口](https://github.com/Alwaysproblem/Elenor/blob/5121588bc59fcb998b1c8b9623263685647c429f/design/coral_nexus_compute_utilization/guides/T008.md#L7-L16)、[T036 多实例证据](https://github.com/Alwaysproblem/Elenor/blob/5121588bc59fcb998b1c8b9623263685647c429f/design/coral_nexus_compute_utilization/guides/T009.md#L47-L73) 与 [T031 长 K 对照](https://github.com/Alwaysproblem/Elenor/blob/5121588bc59fcb998b1c8b9623263685647c429f/design/coral_nexus_compute_utilization/guides/program.md#L232-L256)。
