# Coral Nexus 单 Tile 多 VME 自主执行设计

**v0 · 2026-12-31 · 架构评审稿**　[需求、优先级与 A01…A12 验收矩阵](VME_Autonomous_Execution_Requirements_v0.md) · [取证树 9976c8b0](https://github.com/Alwaysproblem/Elenor/tree/9976c8b0e35039845f1f4c0520e6dcadd8150e62)

**设计建议**　保留 VME 的外积计算和本地 FP32 累加。UCE 按程序顺序提交逻辑链，Cluster 分配物理资源并仲裁共享端口，每台 VME 独立推进装入、乘加、排空。读请求可按条件合并，迟到者可单独读取。输出在 AM 读出端执行保序窄化和有限后处理，随后按目标布局写入 Frame。实现先保证无需任何复用也能完成。

## 1. 定位与边界

### 1.1 为什么同时改控制和数据通路

现有 V4 有真实的多实例、双缓冲与同拍能力，主要待答问题是这些能力能持续多久、需要多少前端指令和多少 SRAM 服务。用同一 K=32 块把三种成本分开。

| 位置     | 观测或推导                                                                                                                                                                                                                                                                        | 可以下的结论                                                                                              |
| -------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------- |
| UCE 前端 | [公共宏](../../hardware/coral_nexus/kernels/library/cu/cu_n4_common.inc#L48-L55) 和 [循环](../../hardware/coral_nexus/kernels/library/cu/cu_n4_common.inc#L87-L104) 在 RV32、关闭压缩指令的展开下，模式设置约 7 条，SELECT、VTMV、向量配置、转换、Store 共 5 条，更新与分支 4 条  | 完整 16 行约 256 条动态指令，仅限该循环，不含序言、END、WAIT、MOVE。实际 ELF 和 issue trace 决定计数      |
| PRELOAD  | [V4 暂存](../../hardware/coral_nexus/rtl/vme/cu_operand_store.sv#L953-L977) 收 32 B，按字取出。[写 RAM](../../hardware/coral_nexus/rtl/vme/cu_operand_store.sv#L1292-L1302) 每次 4 B，[接收门](../../hardware/coral_nexus/rtl/vme/cu_v4_operand_group_gate.sv#L50-L56) 要求暂存空 | 满行 1 拍接收 + 8 拍写入。每实例 A+B 共 64 行，孤立连续服务需 576 拍。仅为这一级的服务量，不覆盖 VRF 路径 |
| AM       | [独立字端口](../../hardware/coral_nexus/patches/w3/0701-cu-am-datapath.patch#L444-L452) 从已完成的 MT 读取 32 bit。[读出器](../../hardware/coral_nexus/rtl/vme/cu_am_readout.sv#L64-L129) 按请求行、行内列计数，四个 FP32 拼成一个返回片段                                        | 16×16 FP32 至少 256 次读握手，64 个 128 bit 返回。16×32 B 滚动暂存不能容纳一整份 1 KiB FP32 输出          |
| PE       | [峰值预登记](../../hardware/coral_nexus/verification/matrix/cu_v4_profile_prereg.yaml#L954-L976) 为全宽 TK2 定义 128 MAC/实例/沿，TK1 另计                                                                                                                                        | 8,192 MAC 在满宽 TK2 的理想计算下界为 64 沿。不能将其代入所有尾块或声称整机达到峰值                       |

两个 256 分别计前端指令和物理握手，允许重叠。576 与 64 也不能直接相加或相除预测加速。单请求时关键路径受依赖约束，稳态吞吐受各级服务间隔和共享资源总需求约束。第 6 节给出可复核的带宽模型。

### 1.2 三种执行边界

- **基线**保留 [V4 policy](../../hardware/coral_nexus/protocol/cu_program_policy_v4.yaml)、[控制与观察合同](../../hardware/coral_nexus/protocol/cu_v4_control_and_probe.yaml)、[双槽执行表](../../hardware/coral_nexus/protocol/cu_exec_v4.json) 及所有现有消费关系。旧 SELECT 仅授权其紧邻的矩阵父指令。N=1 走独立 PC 窗口，N≥2 保留显式选择。
- **自主执行候选**引入版本化的段与块请求。第一种物理映射继续使用整组独占的实例池及现有 W1 限额。先把每个 Task 的最大并发需求一次性兑现，允许已授予实例内不同 bank 做流水。按需选择完整软件回退程序。
- **分时扩展候选**允许一个物理实例的两个 AM 分属不同 owner，按安全边界仲裁 PE。必须同时重做实例所有权、W1 预算、W3 路由、W4 授权与 W6 终态证明。不能仅将现有 one-hot 掩码改成多位。跨 Context 数据复用另有权限判断，与 PE 分时互不蕴含。

系统集成沿用 [主规格第 13 节](../ELENOR_Architecture_Design_v1.md#L1373-L1517) 的 Frame、生命周期和 descriptor patch 分工。本文只覆盖单 Tile。跨 Tile 共享与归约是 Group 侧后续议题。

## 2. 职责与所有权

### 2.1 控制关系

```text
Compiler / Loader  ->  sealed program, views, capability, dependency proof
W1 ticket + slot   ->  UCE Context Scheduler  ->  command slots per owner
                                                 |
                                     VME Cluster Scheduler
                                       |      |      |
                              grant / route   |   shared W4 arbitration
                                       |      |
                                Local Scheduler x N
                              /          |           \
                      Load + AGU    K sequencer    Drain + Store
                           |             |                |
                        G0 / G1    MAC + AM0 / AM1    BF16 / layout
```

L2 与 Frame 之间仍由 MFE 负责。Frame 到 Operand、AM 到 Frame 是本次增加的本地读写。UCE 决定程序推进点，硬件不能为争取复用而越过未满足的依赖。一个授权可生成多个受约束的内部微操作。内部操作不伪造新的 UCE 退休指令。

| 组件                      | 唯一维护的状态                                     | 输入与输出                            | 不允许的操作                           |
| ------------------------- | -------------------------------------------------- | ------------------------------------- | -------------------------------------- |
| 编译器与 Loader           | 逻辑依赖、读写集合、数值图、静态资源上界和验证结果 | 程序、目标、实际绑定 → 两槽授权       | 用运行时重编译修正不合法依赖           |
| W1 与 Task 入口           | 准入 ticket、基础及矩阵终态预算、槽代次            | 准入、取消、最后使用、退休 → 有效预算 | 仅据 AM 空闲归还 Task 配额             |
| UCE Context Scheduler     | 每 Context 的 PC、顺序、已接受前缀、WAIT           | ready 前缀 → 一次性命令               | 反压重试时重复提交                     |
| Cluster Scheduler         | 唯一物理映射、等待年龄、可用实例和返回预留         | 合法逻辑请求 → 授予、挂起、拒绝、路由 | 代替软件声明依赖，或部分持有再索取余量 |
| 每 VME 的 Local Scheduler | 已映射链的状态、K 游标、组有效位、AM 冒险          | 已授权工作 → L/M/D 三条独立握手       | 自改 owner、抢占活 AM、越过未提交段    |
| 共享读服务与 W4           | 物理事务、订阅者、版本、bank 顺序、可见性          | 本地请求 → 定向返回或有条件扇出       | 绕过源锁、按地址反推 owner             |
| W6 与完成路由             | 可靠终态、WAIT 引用、错误、代际与归还              | 已结清事件 → 精确唤醒及确认           | 从观察探针构造功能事件                 |

控制面保留一份映射真值。Local 持有可校验的引用和代次，不能维护与 Cluster 竞争更新的空闲表。实际 DUT 信号以 [cu_tile_issue](../../hardware/coral_nexus/rtl/top/cu_tile_issue.sv)、[执行集成](../../hardware/coral_nexus/rtl/top/cu_exec_integration.svh) 和 [phase 授予](../../hardware/coral_nexus/rtl/vme/vme_phase_group.sv) 为接入点。

### 2.2 身份和计账粒度

以下是逻辑关联键，实际硬件可引用受保护的表项。物理位宽由后续规格冻结。

```text
owner     = (task_key, tile_id, ctx_slot, ctx_generation)
execution = (owner, slot, program_epoch, frame_generation, phase_generation)
chain     = (execution, logical_chain, incarnation)
segment   = (chain, segment_seq, k_begin, k_count)
operand   = (chain, block, side, slice_index, group_generation, k_row, byte_mask)
drain     = (chain, am_generation, output_view, logical_row, fragment)
event     = (owner, event_slot, incarnation, producer_seq)
```

物理路由在受理时捕获。返回使用当时的映射和事务标签。所有索引仅在旧引用归零后才能重用，单调编号耗尽要拒绝或进入已证明静默的换代流程。相同低位、相同地址、同一个逻辑链号均不足以匹配迟到响应。

## 3. 微架构

### 3.1 Cluster 与 Local 的分工

对应 R03…R06、R17。保留 [V4 供给仲裁](../../hardware/coral_nexus/rtl/vme/cu_v4_supply_arb.sv) 作为基线。它从两路 PRELOAD 已授予实例的填充水平生成提示，当前并不承担跨 owner 的 AM 分时。

1. 每个 Context 为已授权的新工作提供独立候选位。继续、结束、返回、取消由独立的可推进通路处理，不能和等待资源的新链共用唯一阻塞队头。程序次序由依赖检查保护，不能绕过同 Context 尚未执行的前序指令。
2. 构造合法集合。查 owner、目标能力、输入生产者、Frame 可用范围、必要 AM、终态、目的写入预留及相容端口。暂时缺资源则停车并登记精确唤醒条件，非法请求在副作用前报错。
3. 续段直接匹配已绑定的 VME/AM。新链从物理可达且获准的候选选择，先服务已到公平上限的请求，其余再看已有输入、预计冲突和轮转距离。无复用时仍能选择。响应、排空及写回独立获得最低服务机会。
4. 授予、占用、绑定与预留在同一次提交更新。若任一预留失败，保持原状态。选择后如 `valid && !ready`，保持身份和载荷，直至握手或完成受控撤销。
5. 每台 Local 分别评估 L、M、D，使用已登记的 ready 状态。只有一个可发槽时用 FSM 即可，两个都可发时优先延续当前段，在安全切换点按年龄限额轮转。MAC 的本地发射不经过全 Tile 比较树。

```text
L_fire = fill_valid && destination_live && row_writable && operand_port_ready
M_fire = authorized && next_tk_ready && am_writable && result_credit && pe_ready
D_fire = final_committed && am_readable && drain_reserved && output_stage_ready
```

L、M、D 可在同一沿对不同无冲突对象成立。L 记真实写入，M 记真实 PE 有效工作，D 记 AM 字或向量被取走。与各自控制指令的接受、运算提交和写入可见分开。RS 或 ROB 只暴露单队首时，先保留顺序，不能凭两个 bank 推断有两个独立候选。

**公平边界。** 旧版仍遵守 [既有 V4 评审项 R09](../../hardware/coral_nexus/verification/matrix/cu_v4_review_amendments.yaml#L42-L52) 的特定双 PRELOAD 条件下最多 8 次服务机会。新仲裁器记录每个连续合格请求错失的实际授予机会，达到配置上限进入按年龄轮转的保护集合。若最多有 Q 个竞争者，已受保护者前方至多 Q−1 个更早或同龄请求，禁止后到者插队。前提为目标端口持续产生机会且每次完成一个有限服务单元。时钟周期上界需另加最长占用及外部背压，不沿用旧版数字。

### 3.2 本地 Load、AGU 和双输入组

对应 R05、R07、R08。复用 [W4 输入检查](../../hardware/coral_nexus/rtl/memory/cu_operand_ingress.sv#L916-L977) 的语义。现有 [向量桥](../../hardware/coral_nexus/rtl/memory/vec_dbus_bridge.sv#L4-L23) 对 Core 暴露 32 B 对齐、单 outstanding 的返回时序。自主 Load 使用带 owner 和 tag 的新 W4 客户端，不能假设向量桥已经支持并发多事务。

```text
Load AGU -> per-reader W4 authorization / order -> merge or resident lookup
miss     -> W4 bank arbiter -> Frame banks -> tagged response
response or valid hit -> per-destination staging -> private G0 / G1 -> PE
PE -> AM0 / AM1 -> drain -> narrow / epilogue -> pack / transpose
   -> masked store queue -> W4 order / arbiter -> Frame banks
```

每条逻辑链分别声明两个源。A 的一条 K 行存 M 个 BF16，B 的一条 K 行存 N 个 BF16。全宽时每侧 32 B，每个 TK2 取两侧各两行，共 128 B。Load AGU 从授权的基址、行号、字节步长与 mask 形成请求。跨 bank 服务行时按地址切分，在同一逻辑行的有效字节覆盖完整前不唤醒 PE。

- 输入组选择为 `g = (first_group + slice_index) mod 2`。`first_group` 独立声明，使用同一输出链内的绝对 slice 序号，不能每段回到 G0。组身份含 block、链代次、slice 和组代次。
- 接收槽和 RAM 写入分开。候选采用两个行暂存槽，允许写完一行时接下一行。按写宽对行内字节分片，尾行按掩码推进。只有实际 RAM 写和完整覆盖才能设置 row-ready。任意半行重复、错代或缺片都不能充当完整行。
- 允许在当前组的 TK 已就绪时开始计算，同时填充下一组。预取不能借用当前链完成所需的最后一个返回槽。覆盖旧组需要最后消费、对应最终步 VMERT 和旧引用全部结清。
- G0 可为下一块预装的时间可以早于 AM0 重开。如同一实例的块 0 正在排空、块 1 正在计算，块 2 仅可先占已合法释放的输入组，不能凭预取成功取得第三个 AM。模型必须能单独表示尚无 AM 的预取，或禁用该优化。

### 3.3 驻留复用和自动 Multicast

对应 R09…R11。驻留表解决晚到的请求，合并表解决同窗或在途请求。LRU 只在有多个可淘汰副本时选择受害者，不决定哪些消费者有权读。建议先比较零驻留项、少量行暂存和 1 个完整 A 或 B 子块可驻留三类配置，再决定是否值得引入组相联与近似 LRU。

合并和驻留查找位于物理 bank 发射之前，先为每个逻辑读取分别通过 W4 权限、别名及顺序检查，再合并。所有命中仍登记逻辑读义务。若合并后有较老的冲突写尚未结清，保持等待或重新判定版本，不可直接交付。

**同 owner 的键。** 以 [source lock](../../hardware/coral_nexus/protocol/cu_v4_control_and_probe.yaml#L10-L31) 为基础，比较 owner、program_epoch、Frame 代、view、生产者类型与版本、规范化物理范围、有效字节、dtype 及布局。每个消费者另存完整 operand 身份。初版仅合并完全相同的已授权行。部分重叠、语义不明或格式不符时分开发送。

**跨 owner 的键。** 扩展时由独立只读域给出共享对象 ID、不可变版本、物理范围、访问有效期及回收责任方。每个读取仍单独校验各自 owner、view 和授权范围。只有共同后备对象可通过域键命中。两次独立 MOVE 写入不同私有 Frame，即使 L2 来源相同也保留两份本地来源，不能把它们伪装成一笔 W4 读。

**关键改动。** 当前 [输入路由](../../hardware/coral_nexus/rtl/memory/cu_operand_ingress.sv#L1748-L1825) 以及本地 `fill.route` 都要求单目标。推荐在私有入口前复制返回，向每个目的地生成独立合法的 one-hot fill，附其本地标签。保持旧 one-hot 检查。公共返回与各支路之间加弹性缓冲，避免拼成所有目标 ready 的组合与门。

```text
on_request(r):
    validate_source_and_consumer(r)
    if live_resident_hit(r) and can_reserve_delivery(r):
        enqueue_private_delivery(r)
    else if joinable_read(r) and can_reserve_delivery(r):
        append_unique_subscriber(r)
    else:
        issue_or_park_private_read(r)

on_response(t):
    freeze_subscriber_set(t)
    for each subscriber s:
        if canceled(s): settle_cancel_after_isolation(s)
        else: enqueue_reserved_copy(s, t.payload)
    retire_transport_after_all_copies_owned_or_isolated(t)
```

发第一笔物理读时即预留返回空间。加入者只能在返回成员集合封闭前加入。成员冻结后，迟到者选择已提交的驻留副本或再次读取。合并位置没有可用表项时走保底单播队列。保底队列必须有可获得的 W4 服务，不能依赖等待本次复用的表项释放。

每条记录按逻辑消费项维护待交付、已交付和已隔离集合。用本拍新增成功交付的集合计算 `popcount`，同一笔不能同时记交付和取消。传输层可在各副本均已转交有保障的队列后释放公共载荷。源锁只在对应消费者完成真实交接或确认撤销后减少。已交付后取消由本地引用结算，不能再扣公共计数。所有已选择路径的读者都结清才释放该版本，未走分支的消费者必须从计划中剔除。

**反压算例。** 两个目的 E0、E1 已预留槽。第一个沿 E0 接收，E1 背压，待交付集合仅剩 E1。第二个沿 E0 又 ready 也不得再次写入。第三个沿 E1 被取消，先确认该支路没有可迟到的有效写再撤销其义务。若 E1 从开始就无可预留空间，E0 独立启动。若 E0 与 E1 都是同一被取消 Task 的成员，按完整 owner 一并停止。

**驻留失效。** 只保留可追溯的只读副本。匹配写入、源版本终止、换代、复位、取消及权限撤回先阻止新命中，在途旧引用独立结清。允许替换无在途依赖的副本。旧版锁的范围保护不可因新增缓存命中而提前解除。不能将已经回收的源数据作为下个 Task 的隐式输入。

### 3.4 K Sequencer、AM 与结果路径

对应 R04、R05、R12…R15。每条活链保留已提交 K、下一可发 TK、已接受未提交的父操作、最后提交标记、结果掩码及数值配置。允许多个微操作在途时，发射游标与有序提交游标分别维护，返回按标签核销。只有当前段的有效区间已完整提交且没有悬挂的部分和写，才能声明段完成。合法切换点优先取 slice 边界。没有兼容的另一条就绪链时继续当前链。

**AM 单向读出。** 最终 K 提交、所有相关累加写可见、读写子块无冲突、目标队列已有预留时才可读。完整块的候选读宽为 4 个 FP32/沿。每个片段进入流水时携带链、AM 代次、源坐标、有效掩码、目的布局和 flags 归属。在背压期间保持片段，直到后级接受。写侧按地址合成 32 B 服务行和 byte-enable，跨行分开，尾行可以部分写。禁止将无关 owner 的写合为一次无法精确结算的事务。

**输出算术合同。** 以 [W3 数值规格](../../hardware/coral_nexus/protocol/w3_numeric_profile_v1.yaml#L195-L206) 和 [独立 oracle](../../hardware/coral_nexus/verification/oracle/cu_v4_oracle.py#L479-L543) 为对照。记 `M` 为按已授权 TK 分组执行的 BF16 矩阵乘与 FP32 累加，`N` 为 RNE 窄化，`W` 为保位扩宽。乘积与累加遵循既定 ROD 规则。两次 TK1 不能替代一个 TK2。内部硬件可以用同一条流水传递数值，但必须分别产生各步规定的舍入和 flags。

| 路径          | 逻辑次序                                                                            | 允许省去的动作                                                                   |
| ------------- | ----------------------------------------------------------------------------------- | -------------------------------------------------------------------------------- |
| 直接输出      | `Y = N(M(A,B))`                                                                     | 逐行经 VRF 返回和软件窄化                                                        |
| Ex4 ReLU      | `C = N(M(A,B))`，`Y = N(fmax(W(C),+0.0))`                                           | 在所有可见性与结算条件成立且无其他 C 读者时，省 C 写入和重读                     |
| Bias 或 Scale | 先 `C = N(M)`，再执行原图规定的扩宽、逐列加法或乘法、窄化                           | 只删除无读者的临时搬运，保持参数类型、轴、算术顺序及 flags                       |
| Ex5 两阶段    | `C = N(M(A,B))`，`T = N(fadd_RNE(W(C),W(D)))`，`TK = transpose(T)`，下一阶段使用 TK | 可先只取代 Add 后的标量转置。若进一步融合 Add，必须给 D 配置真实读服务和合法依赖 |

[现行 v4](../../hardware/coral_nexus/protocol/cu_program_policy_v4.yaml#L255-L268) 限制了 chain_acc 的直接消费者。融合走新版本授权，不能令旧包跳过链结算。候选的第一步先窄化，保留 logical C 的可审计值与原有完成顺序。若下游操作依赖外部 WAIT 或其他可观察事件，先把窄化结果存入有容量担保的独立暂存，完成生产链再推进后处理。暂存不足或无法重建所需可见性时编译为两段并保留 Frame 中间值。任何需要等待 END 后才生产的操作数都不得反向阻塞该 END。

MAC 反馈路径不插入激活。两段部分和 −5、+8 的最终 ReLU 是 3，逐段截断得到 8。把 Bias 作为 AM 初值也会改变浮点加法顺序，初版不做该改写。FP32 直通后处理应另立数值合同与 oracle。

### 3.5 输出布局与转置

`dst_stride` 按字节定义。对单块逻辑坐标 `(m,n)`、元素大小 `e`：

```text
normal:     addr = base + m * dst_stride + n * e
transpose:  addr = base + n * dst_stride + m * e
```

二维目标必须独立检查行数、列数、步长和最终写入范围。输出分块在全局的起点为 `(m0,n0)` 时，转置基址使用 `n0 * dst_stride + m0 * e`。逐列 Bias/Scale 取源逻辑 n，不能在布局交换后改成按源 m 取值。

| 候选           | 优势                                                   | 代价与否决条件                                                                             |
| -------------- | ------------------------------------------------------ | ------------------------------------------------------------------------------------------ |
| 交换 AM 读坐标 | 现有字读 mux 能表达行列选择，易做单字原型              | 宽读需并行列访问、掩码与冲突判断。若侵入 MAC 访问关键路径则放弃                            |
| 窄化后分块重排 | 解耦 AM 物理布局，合并连续目标写，支持 RVV 生产的 BF16 | 完整 16×16 BF16 暂存为 512 B，乒乓为 1 KiB，另计端口与元数据。局部转置需证明所有边界和拼接 |
| 跨步写入       | 面积对照，简单地址生成                                 | 稀疏 byte-enable、多次访问同服务行和 bank 冲突可能吞掉收益                                 |

建议先保留 AM 物理组织，比较交换读坐标和窄化后重排。对新设计可试 `bank = (m+n) mod 16` 的斜向映射，使同一行或同一列的连续元素命中不同 bank。它不能证明与 PE 的多读多写并发无冲突，必须检查全套访问矩阵、旋转网络和时序。这里的 bank 是 AM 内部物理分片，区别于两份逻辑 AM 和 W4 的 L1 bank。

**Ex5 的关键限制。** [原汇编](../../hardware/coral_nexus/kernels/library/cu/cu_n4_matmul_add_matmul.S#L13-L26) 在矩阵结果之后还要读取 D、执行 Add 并舍入。仅有 AM 转置 Store 无法直接消除这段程序的标量转置。候选一通过新的布局写入端口接收 RVV 生成的 T，候选二给输出流水增加经过授权的 D 输入。两者均不可用时保持原路径。必须用下一阶段真实读取的 512 个 BF16 元素证明 TK 排列。

## 4. 接口与软件合同

### 4.1 提交接口与状态所有者

下面采用逻辑字段，未分配 opcode、CSR、位号、队列深度或 wire ID。所有可变长度、上界字段必须能在执行前独立检查。拟议请求接口的接受点均为 `valid && ready`，等待状态中请求方保持身份、范围和载荷不变。

| 接口              | 请求的必要信息                                                           | 接收承诺和完成条件                                                                |
| ----------------- | ------------------------------------------------------------------------ | --------------------------------------------------------------------------------- |
| `OPEN`            | owner 引用、逻辑链、有效形状、完整 K、seed、精度、依赖、终态需求         | 所需预算和最终释放通路可兑现才打开。新链返回逻辑引用，物理分配内部可查            |
| `SEGMENT`         | 链引用、序号、绝对 K 起点、长度、slice 划分、TK 计划、A/B 视图和版本     | 检查连续性后登记，按 slice 生成内部 load 和 MAC。发完微操作后仍要等实际提交       |
| `FINAL_STORE`     | 期望末端 K、输出视图、目的步长、布局、后处理签名、可选参数视图、事件引用 | 在最终 MAC 之后执行，输出范围、返回与终态已获预约。所有对应写入可见才允许成功结束 |
| `SINGLE`          | 完整短链的等价 OPEN、单段和最终写回描述                                  | 原子取得短链需要的资源，硬件自动选择 VME/AM，产生与展开路径相同的逻辑结果         |
| `READ / FILL`     | 源权限、物理服务行、有效字节、订阅者键、回包 tag                         | 请求、响应、每条支路交付和 RAM 写入独立结算                                       |
| `STORE / VISIBLE` | 链、目标范围、片段、有效字节、载荷、事务号                               | 每个已受理片段收到精确的可见或错误应答，禁止推测成功                              |
| `WAIT / CANCEL`   | 完整事件键或待取消 owner、代次、原因                                     | WAIT 仅消费一次有效终态。取消禁止新提交并单独追踪已发义务直至可回收               |

`FINAL_STORE` 是最终排空意图，内部需产生明确的链 END 与终态。可以把结束标志附在最后一段，也可单独发一条块级请求。两者只能兑现一次。若采用独立请求，OPEN 时即保证后续提交槽和结束路径，不能让 END 依赖已被本链占满的普通队列。旧协议仍按现有 `CHAIN_END` 与 `WAIT` 执行。

### 4.2 Descriptor ownership 与 patch_mask

沿用 [主规格 patch 责任边界](../ELENOR_Architecture_Design_v1.md#L1501-L1516)。以下 `patch_mask` 表示允许修改的**逻辑字段集合**，未列字段默认只读。字段级掩码与实际编码由后续规格冻结。

| 字段集合                                                          | 唯一写方                    | 可变时点与约束                                                                          |
| ----------------------------------------------------------------- | --------------------------- | --------------------------------------------------------------------------------------- |
| shape、dtype、布局、TK 计划、逻辑依赖、后处理顺序、可访问视图上界 | 编译器                      | 构建时固定，运行态 `patch_mask = ∅`                                                     |
| 目标 capability、版本、独立 commitment、槽位地址和程序身份        | Loader                      | 安装时绑定并校验，双槽一起发布。已安装快照不可改                                        |
| Task 身份、Context、binding 基址、Frame 代、驻留 epoch            | Runtime 与 W1 按字段分工    | Runtime 绑定实际存储，W1 授予 ticket 与驻留身份。不得写入矩阵数值控制位                 |
| 已获授权的 view 内偏移、K 段起点和实际长度、逻辑块坐标            | UCE                         | 仅可 patch 编译器声明为动态且受上界约束的字段，提交时快照，重新检查依赖、步进及两端范围 |
| VME/AM 映射、内部 group、回包标签、物理仲裁状态                   | Cluster 与 Local 按字段分工 | 映射只由 Cluster 生成，组进度只由 Local 推进。均不在软件掩码中                          |
| L2 传输游标、真实完成应答、故障与结算状态                         | MFE、W4、W6 各自负责        | 不允许软件 patch 完成状态或通过观察数据反向控制执行                                     |

对非空的 R×C 视图检查 `last_exclusive = base + (R-1)*stride + C*e`。首版要求正步长、`stride >= C*e`、BF16 对齐，扩展精度计算乘加并逐项检溢出。再核对实际有效区间、可访问字节、栈、生产者版本和目标写入唯一性。A 为 K×M、B 为 K×N，转置后输出为 N×M。稀疏 mask 的证明不得仅靠外包围区间。无法证明无害别名则拒绝该映射或在编译时显式物化临时缓冲。

### 4.3 编译器与 Loader

1. 分块阶段确定 M/N 输出块、完整 K 和 TK 序列。匹配数值 DAG，找出可共享的只读区间、最后使用点和每个融合步骤的舍入点。只有目标支持且数据依赖允许时才生成融合描述。
2. 在 [资源映射](../../pipeline_validator/compiler/resources.py) 和 [Frame 校验](../../pipeline_validator/package/cu_frame.py) 一侧分别计算目标预算、Frame 活区间、stack 和别名。为后处理参数、转置暂存、终态与应答队列计费。不要把预留空间当成已交付数据。
3. 由 [操作数投影](../../pipeline_validator/package/cu_operand.py)、[生命周期](../../pipeline_validator/package/cu_lifetime.py)、[数值图](../../pipeline_validator/package/cu_values.py) 和 [进展审计](../../pipeline_validator/package/cu_progress.py) 的新版本校验器联查程序 CFG、值/事件图、未来生产者、持有资源与释放路径。循环可用仿射区间及计数证明，拒绝不受限循环和区间溢出。
4. 维持 `compile_program → CompiledProgram → load_program → LoadedProgram → Simulator.run` 边界。W5 安装时独立重建两槽的访问窗口、目标能力、绑定、程序代次与表。遵守 [入口门控](../../hardware/coral_nexus/rtl/top/cu_v4_entry_gate.sv#L20-L26) 的同槽、同身份约束。若 B 槽有误，A 槽也不得部分生效。
5. v4 的 policy 7,888 B、执行表 12,008 B/槽和文本 4,096 B/槽是 [三个独立上限](../../hardware/coral_nexus/protocol/cu_program_policy_v4.yaml#L55-L68)。新增字段须给出新的最坏尺寸、构建验证、ABI 能力发现与版本化拒绝向量。不能借用空余字节绕过冻结。回退在编译选型时完成，对已装载的未知语义硬拒绝。

### 4.4 软件实例

以下为行为伪代码，`submit` 表示请求被接受，`await` 表示消费可靠完成。示例目标假设每段最多 4 个 slice，单 slice 最多 32 个 K。该段数仅用于演示。A 为 256×16、B 为 256×16，两个源行步长 32 B，目标为 16×16 BF16。

```text
await inbound_A
await inbound_B
h = submit OPEN(chain=7, m=16, n=16, k_total=256, seed=zero)
submit SEGMENT(h, seq=0, k_begin=0,   k_count=128, slices=4, tk=2, A, B)
submit SEGMENT(h, seq=1, k_begin=128, k_count=128, slices=4, tk=2, A, B)
y = submit FINAL_STORE(h, dst=Y, stride=32, layout=normal, op=narrow_rne)
await y
z = submit MOVE_OUT(Y, bytes=512)
await z
publish OUTPUT_READY
```

两段共享一个逻辑链和 AM，后段从两个源的 4,096 B 偏移开始，均按原始视图基址计算，不能把指针和绝对 K 偏移重复相加。单链共 65,536 MAC、128 个 TK2，最终只窄化一次。例中未展开安装、资源准入、输入释放、失败分支与 Task 退休。实现需在每个真实源最后交接后通知释放，在任一失败后转入取消结算。若目标每段只能容纳 1 个 slice，则拆成 8 段，输出与 flags 不变。

## 5. 数据流、时序和进展

### 5.1 一条链的状态机

主状态按下列条件推进。输入预取、结果返回、未完成写和取消是独立账目，不能压缩成单个 busy 位。

| 状态     | 进入和退出条件                                                                          | 仍持有的关键资源                             |
| -------- | --------------------------------------------------------------------------------------- | -------------------------------------------- |
| 待授予   | 授权通过后等待可满足的整组请求，取消可直接撤销未受理项                                  | 候选槽、已经由 W1 承诺的预算，无部分物理授予 |
| 已绑定   | 原子获得绑定和返回预留，执行一次 seed                                                   | AM、链引用、输出和终态保证                   |
| 累加中   | 按合法 TK 计划发射。段末可以切换，下一段必须连续。最终 commit 后转排空                  | 原 AM、在途标签、未完成输入引用              |
| 排空中   | AM 读与可选后处理各自握手，最后片段离开仍需核对存储可见性                               | AM、片段队列、目标覆盖账                     |
| 等待结算 | 本链计算、输入、输出、冲突访问与必要 MFE 依赖结清，执行 END，持久化 W6，并消费对应 WAIT | 绑定和本链尚未释放的义务                     |
| 已关闭   | 旧访问、终态与 WAIT 满足释放谓词，AM 才能重开。phase 和 Task 另行结清                   | 后续仅保留确有必要的上层引用                 |
| 取消排空 | 任意未完成状态都可转入。禁止新工作，已受理部分逐项结清或确认隔离，完成错误与取消协议    | 按原身份保持在途账目，不能提前重用           |

一台 VME 的理想交叠示意如下。窗口没有规定固定拍数。若第 2 窗口末旧 AM 尚未释放，块 2 停在预取态。该表验证不同控制器可独立推进，不能当作实测时间线。

| 窗口 | Load               | MAC               | Drain/Store      | 资源条件                         |
| ---- | ------------------ | ----------------- | ---------------- | -------------------------------- |
| 0    | 块 0 → G0          | 空                | 空               | 源版本已就绪                     |
| 1    | 块 1 → G1          | 块 0 → AM0        | 空               | 有独立读写服务                   |
| 2    | 块 2 → 已释放的 G0 | 块 1 → AM1        | 块 0 从 AM0 输出 | 允许合法超前预取，三者无子块冲突 |
| 3    | 块 3 → 已释放的 G1 | 块 2 → 重开的 AM0 | 块 1 从 AM1 输出 | 块 0 已满足重开条件，写回无欠账  |

### 5.2 五个容易混淆的释放点

1. **输入源释放**。外部源先完成入站 MOVE、W4 写可见、W6 成功与匹配 WAIT。本地源先证明真实写覆盖及所需前驱结算。每一生产版本在全部已授权读者交接或确认撤销后才可复用地址。提前 phase 不能因后续 phase 尚未读取而一直不能结束。长期源锁留给独立的版本表持有。
2. **链 END**。只等待本链精确计算区间、读出和写回、目标冲突与因果 MFE 依赖。无关预取、兄弟链、对端 Task、等待本次 END 才能提交的出站 MOVE 都不属于必等集合。参照 [END 判定](../../hardware/coral_nexus/rtl/top/cu_v4_end_gate.sv#L1-L21)。
3. **AM 重开与 phase 释放**。同 bank 新开需要先前引用结清、旧 END、持久 W6 和匹配 WAIT。phase 释放另查同 phase 相关操作和旧访问。任何局部空闲位均不能单独触发归还。
4. **最后一次矩阵使用**。只在声明的最后 phase、全部相关 WAIT 成功、无悬挂选择/操作数/AM/返回且后续矩阵入口已经关闭时，向 W1 发送带 ticket 的功能回执。重复回执幂等，错误代次零归还。Ex5 第一阶段不能归还全 Task 配额。[既有回执规则](../../hardware/coral_nexus/protocol/cu_v4_control_and_probe.yaml#L58-L91) 仅适用于其声明的 C2 范围。
5. **对外完成与退休**。Frame 可见只授权合规的本地读或出站 MOVE。L2 输出需收到全部写确认，完成对应 W6 和 WAIT 后才能发布。退休及取消要检查该 Task 的全部义务，不能套用窄化的链 END 谓词。

### 5.3 资源守恒与死锁反例

**基线预算。** 对 C2 的每个活跃 Task，p 为尚未归还的实例对配额。现有 `sum(p) <= N`、`sum(4 + 2*p) <= 2*N + 8`、`active_tasks <= 2`。最后使用只归还 p 个实例对和 2p 个矩阵终态信用，4 个基础信用保留至退休。禁止将这套公式直接套到每 AM 独立持有或 8 Context 的扩展。

**新映射候选。** 在分时模型中分开记录驻留 AM、输入组、可执行 PE、返回槽、写队列及终态。每项资源按物理可达域校验 `free + reserved + occupied = capacity`，保留和占用互斥。对新链，同时找到兼容映射与完成所需资源，任一失败均不落部分 grant。每条已接受且活跃的链至少保留一个可提交后继或结束请求的位置。短任务不能挤占已承诺的释放路径。对需要额外短任务才能结束的长链，准入时兑现该短任务的可达资源，或由编译器拆段并排除这种持有依赖。

| 反例             | 如何形成闭环                                                        | 应采取的措施                                                                             |
| ---------------- | ------------------------------------------------------------------- | ---------------------------------------------------------------------------------------- |
| 长链占满         | 每条长链持 AM，等待另一个无 AM 可用的短任务，短任务完成后长链才结束 | 禁止未兑现的嵌套请求，或在持有前同时预留。只留一个全局空 AM 不足以证明可达               |
| 队首挡住释放     | 新链排队等待 AM，唯一能释放该 AM 的续段或 END 被堵在其后            | 独立提交槽和返回通路，允许不同 Context 间绕行，编译期拒绝同程序不可达的释放序列          |
| 读合并等待未来   | 当前读等另一 Context 加入，后者正等当前任务发布                     | 不为凑组等待，独立单播有保底服务                                                         |
| 预取占满返回     | 预取占满终态或写入槽，AM 排空没有空间，预取又等 AM                  | 对已接受链保留归还路径，预取只借用非保留容量。对源、响应和写端独立仲裁                   |
| 后处理反向依赖   | 本链 END 等 Bias 或 D，而其生产者必须等本链 END                     | 参数先就绪，或在独立中间缓冲交付后分阶段处理，必要时退回 Frame                           |
| 一次授予两处等锁 | 已预留源锁等待目的写，另一链持目的写等待同一源的旧读者              | 将源版本、目标重叠区、WAIT、可达 PC 和资源预留纳入同一等待图，拒绝环或按一致顺序整体取得 |

**可证明边界。** 在无外部服务假设下检查不丢失、不重放、不越权、载荷稳定与有限容量。另在输入最终可用、已受理事务最终得到有效应答、终态消费者最终接收、公平授予及有限程序的假设下验证活性。不要把“所有内部等待最终解除”写成前提。按每个可达非终止状态建立等待边，排除无可服务出口的闭合集合与公平调度下的无限循环。先在缩小配置中穷举，使用错误变体确认能发现上述环，再分别证明局部不变量和跨模块组合假设。给出覆盖上限及未证明部分。

### 5.4 取消、错误与复位

保持 [既有搬运账本的时序语义](guides/T004_ledger_refinement.md#L7-L23)。取消先与完整 owner 比较，冻结新提交并清理尚未发射的候选。已启动的复合访问继续完成必要片段或收到下游明确隔离确认。每项仅结算一次。与 MFE terminal 同拍或更早的取消得到失败，晚于已经确定的终态时保持背压中的旧载荷不变，由 W6 阻止取消后的成功唤醒。

已写入的部分 Frame 字节不做无依据的回滚承诺。失败时封锁相关结果发布，等待写入静默、失效或重新初始化后才允许复用。局部取消不得篡改未取消订阅者的载荷。若触发已有 Group fail-stop，按 Group 协议扩展取消范围。复位必须有跨 epoch 的链路静默或隔离证据，仅清零 tag 计数器不能隔离旧回包。

## 6. 配置与性能模型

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

**四实例二维样例。** 令 E00、E01、E10、E11 分算 `A_i×B_j`。A0、A1 各服务一行，B0、B1 各服务一列。C2 下两 Task 各持同一输出行的两块。仅同 owner 共享时读取 6 KiB，只有两个 B 也具备共同授权的后备对象时才能降至 4 KiB。四份输出共 2 KiB。切分关系、授权和输入到达时间均要记录。

| 每 64 沿一批 K=32 输出             |   无共享 | 同 owner 共享 A | 两轴均共享 |
| ---------------------------------- | -------: | --------------: | ---------: |
| L1 输入源读                        |    8 KiB |           6 KiB |      4 KiB |
| 源读平均需求                       | 128 B/沿 |         96 B/沿 |    64 B/沿 |
| 端点逻辑消费                       |    8 KiB |           8 KiB |      8 KiB |
| 含 BF16 写回的共用端口需求         | 160 B/沿 |        128 B/沿 |    96 B/沿 |
| 假定共用总吞吐 64 B/沿时的搬运下界 |   160 沿 |          128 沿 |      96 沿 |

**后果。** 即使输入完全共享，若目标只有单一 512 bit/沿读写总预算，K=32 时最好的这组模型仍受限于 96 沿，计算利用率上界为 64/96，约 66.7%。还没计入 MFE 落地、RVV、参数读取、冲突及仲裁损失。若为独立读写端口，分别按服务率取最大值。512 bit 只是候选预算，当前 [W4 参数](../../hardware/coral_nexus/rtl/memory/c029_params_pkg.sv#L5-L17) 的 `DATA_BYTES=32` 不能直接换算为整个 Tile 的持续带宽。

**融合样例。** Ex4 双块中间 C 为 1,024 B。若无额外读者，可删除一写一读合计 2,048 B 的 Frame 有效流量。最终 Y 的 1,024 B 写入与后续出站搬运仍须计入。不能将本地节省直接折算为 DDR 节省。

### 6.3 探索配置与物理设计

| 参数            | 对照点                                        | 决策依据                                                           |
| --------------- | --------------------------------------------- | ------------------------------------------------------------------ |
| 私有 Operand 写 | 每实例 4、8、16、32 B/沿，单槽与双槽          | 端口字节、行接收间隔、布线、写使能、频率。多槽只能掩盖交接气泡     |
| AM 读           | 每实例 4、8、16 B/沿                          | 读 mux、同子块冲突、结果队列、MAC 反馈路径的 slack                 |
| 驻留和分发      | 关闭、只合并、只驻留、同时启用                | 相同调度与错峰到达下的真实读节省、命中、重读、复制字节、扇出和等待 |
| 后处理          | RVV、共享 4/8 Lane、每实例 4 Lane             | 完整 K 分布、突发输出、排队、参数带宽、可门控比例                  |
| 形态            | C2、N=1…4 为对照，更大 Context 数只做模型探索 | 先验证同等 N 下的利用率和 PPA，再评估扩大实例池                    |

每实例两组 A/B 最多 4 KiB，两个 FP32 AM 合计 2 KiB，既有滚动暂存 512 B。四实例共 26 KiB 的逻辑载荷，不含元数据、纠错、端口复制、额外排队与布局缓冲。保留寄存器 MT 或换为 SRAM 的物理成本可能相差很大。不要按逻辑字节直接预测面积。

时序检查分别覆盖源 Tag 比较到请求选择、组播复制与 ready 扇入、AM 读 mux、舍入与异常合并、W4 写合并以及高扇出取消。优先寄存请求摘要，分段比较，使用每目的弹性缓冲和本地时钟使能。增加流水级时同时增加在途计账和取消覆盖。以相同工艺、PVT、频率约束、SRAM 模型和活动窗口比较面积、WNS/TNS、动态功耗、漏电、每有效 MAC 能量和 J/任务。SRAM 端口由 SRAM profile 冻结，Lane、队列深度和物理布局由 PPA exploration 冻结。

## 7. 实现接入与兼容策略

不改写受保护的旧入口。先在同等端口约束下用周期模型拆分因果，再由独立、显式选择的候选 provider 接入真实路径。以下是改动归属，文件链接标明基线可复用的职责。新模块名、编码和具体实施计划由后续规格冻结。

| 范围        | 接入位置                                                                                                                                                                                                                                               | 需要保持的约束                                                                         |
| ----------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | -------------------------------------------------------------------------------------- |
| W1 / W2     | [准入与运行](../../pipeline_validator/cosim/cu_launch.py)、[Context](../../hardware/coral_nexus/rtl/scalar/Context.scala)、[Scheduler](../../hardware/coral_nexus/rtl/scalar/Scheduler.scala)                                                          | Ticket 与 owner 精确绑定，已接受指令只推进一次 PC。控制器内部微步不占虚构的 UCE 发射槽 |
| W3 共享调度 | [phase 池](../../hardware/coral_nexus/rtl/vme/vme_phase_group.sv)、[供给提示](../../hardware/coral_nexus/rtl/vme/cu_v4_supply_arb.sv)、[链入口](../../hardware/coral_nexus/rtl/top/cu_tile_issue.sv)                                                   | 物理绑定唯一。不得直接修改旧 FIFO 头规则而继续声称旧授权                               |
| W3 每实例   | [操作数存储](../../hardware/coral_nexus/rtl/vme/cu_operand_store.sv)、[读出](../../hardware/coral_nexus/rtl/vme/cu_am_readout.sv)、[AM 接线](../../hardware/coral_nexus/patches/w3/0701-cu-am-datapath.patch)                                          | 局部控制按真实握手更新。保留原 VRF 与 PRELOAD 路径，补齐独立候选和排空追踪             |
| W4          | [源锁](../../hardware/coral_nexus/rtl/memory/cu_v4_source_lock_gate.sv)、[顺序门](../../hardware/coral_nexus/rtl/memory/cu_v4_cross_order_gate.sv)、[共享访问](../../hardware/coral_nexus/rtl/memory/lsu_mslot.sv)                                     | 增加本地矩阵客户端时扩展冲突矩阵、队列、旧代检查和仲裁。与标量、向量和 MFE 逐对验证    |
| W5          | [编译与封包](../../hardware/coral_nexus/scripts/lib/cu_kernel_build.py)、[选择检查](../../pipeline_validator/package/cu_selection.py)、[程序加载投影](../../pipeline_validator/cosim/cu_exec_projection.py)                                            | 独立版本、真实 ELF 窗口、双槽原子安装、显式拒绝向量，保留旧冻结字节                    |
| W6          | [终态存储](../../hardware/coral_nexus/rtl/w6/terminal_store.sv)、[最后使用](../../hardware/coral_nexus/rtl/top/cu_v4_last_use_gate.sv)                                                                                                                 | 返回信用、幂等、WAIT、取消与旧代迟到分开计账                                           |
| W7          | [运行编排](../../hardware/coral_nexus/verification/unit/cu/run_v4_profile.py)、[峰值检查](../../hardware/coral_nexus/verification/checkers/cu_v4_peak_diag.py)、[离线复判](../../hardware/coral_nexus/verification/checkers/cu_v4_profile_verifier.py) | 另建带版本的观察和复判入口，不得将新事件冒充旧协议的握手或混入固定矩阵                 |

**冻结边界。** [CS1 清单](../../hardware/coral_nexus/protocol/PROTOCOL_FREEZE.json) 和 [CU R6 清单](../../hardware/coral_nexus/protocol/CU_PROTOCOL_FREEZE.v6.json) 继续作为旧入口依据。新指令、descriptor、表、owner、预算、能力查询、数值或终态规则变更需要对应的独立评审、版本、向量和再封印。普通 G1 与 CU 作用域的 G1 独立执行。上游变更通过编号补丁和 [归属清单](../../hardware/coral_nexus/patches/file_owners.yaml) 管理，不改上游原树及既有证据。

## 8. 验证与性能归因

### 8.1 观察和守恒

以 [V4 探针](../../hardware/coral_nexus/protocol/cu_v4_control_and_probe.yaml#L93-L143) 为基线保留原始流。增加独立观察流，至少能还原以下关联，不允许探针控制任何功能信号。

| 观察点       | 新记录必须能回答的问题                                                                            |
| ------------ | ------------------------------------------------------------------------------------------------- |
| UCE、段与 TK | 哪一条指令被实际接受，生成哪些有编号的内部动作，哪些 TK 仍未提交？                                |
| 源请求与复用 | 哪个请求真的读了 bank，哪些消费者同窗合并、迟到命中或回退，是否有未交付的成员？                   |
| 输入组与 PE  | 哪一行何时写完，何时被消费，提交的有效 MAC 覆盖哪些坐标和 K 区间？                                |
| AM 与输出    | 哪次 AM 读产生哪个逻辑元素，执行了哪种舍入，最终写入地址、byte-enable、flags 和可见沿分别是什么？ |
| 终态与资源   | 哪笔配额由谁预留和释放，哪个终态被哪个 WAIT 消费，旧响应最终如何隔离？                            |

按真实上升沿记录 `owner / generation / chain / segment / instance / bank / group / txn / parent / edge` 中适用的字段。多阶段同一拍的不同事件保留阶段标识和数量。区分原始记录条数、每实例有效沿、所有实例共同沿和窗口并集。Group cycle 与 DUT edge 分列。统一计量定义如下。

- 每条链核对 `effective_MAC = valid_M × valid_N × valid_K`，掩码不规则时按真实有效坐标求和。重复项、遗漏项与无效 Lane 分列。峰值分母按模式、在线实例及窗口长度确定，不能用单实例峰值代替整 Tile 持续吞吐。
- 每个读取物理事务应有唯一来源和最终处理，所有订阅者满足 `enrolled = pending + delivered + isolated`。统计物理服务字节、有效字节、驻留读写、网络复制、端点交付和取消浪费。跨层计数不能相加充当总外存流量。
- 每个已接受命令满足 `accepted = successful + failed_or_canceled + outstanding`，终态类别互斥。旧响应可增加诊断计数，不能改变新代资源。正常测量结束或取消静默后检查 outstanding 与各引用归零。
- 分开记录 `no_parent`、缺行、AM 忙、返回反压、bank、MFE、终态信用、组播等待和布局写回。多个原因可同拍出现，报告按位计数与等待并集，需要单一归因时预先声明互斥优先级。
- 工作负载计时从相同的准入或提交边界到最终输出可用。另报首块延迟、连续输出间隔、计算热窗、排空尾部以及全 Task 退休。预热单独标识，比较中保留失败和退化。

### 8.2 试验和反例

按 [需求验收矩阵](VME_Autonomous_Execution_Requirements_v0.md#5-验收矩阵) 保存候选与原始对照。先取 N=1 测服务间隔，再取 N=2、3、4 测共享资源与不对称竞争。每组都报告理想服务模型和受约束端口模型的差距，RTL 结果单独标明。

| 实验            | 固定项                           | 扫描项及判据                                                                                     |
| --------------- | -------------------------------- | ------------------------------------------------------------------------------------------------ |
| 前端与排空分离  | K、结果、AM 宽度、Frame 端口     | 逐行与自主块写回，核对 UCE 动态指令；再固定控制，扫描 AM 读宽，核对实际读与写回尾部              |
| 供数与 K 段分离 | 输入顺序、源读量、完整 K         | 窄/宽写 × 逐步/段提交。看哪种组合减少缺行和无父指令窗口                                          |
| 复用 2×2 消融   | 相同分块、版本、接收吞吐         | 组播开关 × 驻留开关，分别覆盖同窗、错峰、延迟受众、冲突覆写与容量满。关闭全部仍正确              |
| 调度            | 同一合法 DAG 和数值合同          | 独占、同 owner 交叠、跨 owner 分时；短链混合长链、反序到达、禁止绕行的反例。报告两侧最老请求等待 |
| 融合与布局      | Ex4、Ex5、矩形尾块，保持数值边界 | 临时 Frame、保序融合、重排、通用回退。检查真实中间值、输出字节、参数流量及 W4 可见顺序           |

先复用 [基线数值 oracle](../../hardware/coral_nexus/verification/oracle/cu_v4_oracle.py) 的数学语义。新增 oracle 通过逻辑坐标独立重建，不能共享被测 AGU、布局索引或订阅表代码。变异测试至少移除一次返回、复制一个订阅、错接一条链、提前解除一个源锁、把 TK2 改成两个 TK1、漏掉第一次窄化、交换转置步长、在旧代写入新槽。每一变异必须因目标语义失败被拒收。

**形式验证。** 先冻结独立规格、环境条件和观察关系。对分配互斥、组覆盖、分支交付、仲裁公平和释放谓词做叶级检查。对有状态的 K 游标、取消、所有权和信用做时序精炼。Chisel 先展开，导入真实生产 RTL，固定来源和参数，检查复位、步进与观察等价、独立冷重放和公理。参考 [既有取消模型](../../hardware/coral_nexus/verification/formal/cu/V4CancelReuse.lean) 与 [容量模型](../../hardware/coral_nexus/verification/formal/cu/V4Capacity.lean)。协议级结果、叶级生产证明、有限模型和整 Tile 结果分列。未覆盖或不支持的时序明确标记，不能由单元仿真代签。

**基线复跑前提。** 本次取证树缺少 [追溯矩阵固定的文档](../../hardware/coral_nexus/verification/matrix/cu_v4_traceability.yaml#L15-L40) 中的 `review/T002_R5_CU_requirements_review.md`、`design/coral_nexus_compute_utilization/N4_Examples_and_Policy_v4_Plan.md` 和 `review/T013_Route_A_ABC_acceptance_review.md`。仅凭此分支快照执行下方第一条检查会因缺件失败。复判时需取得与清单摘要一致的原件，不能用空文件、新提案或放宽校验替代。已有台账的历史结果与当前可重放范围分别记录。

**复跑入口。** 以下从仓库根执行的命令用于检查现有基线规则与测试入口。实际 RTL 需要 [维护手册](../../hardware/coral_nexus/MAINTENANCE.md) 规定的依赖、构建物和场景。新版本的命令及测试集由后续规格冻结。

```bash
conda run -n elenor-validator python hardware/coral_nexus/verification/matrix/cu_v4_traceability.py --check
conda run -n elenor-validator python -m pytest -q -n0 \
  pipeline_validator/tests/test_cu_v4_ex3_kloop_package.py \
  pipeline_validator/tests/test_cu_v4_ex4_relu_package.py \
  pipeline_validator/tests/test_cu_v4_ex5_matmul_add_matmul_package.py \
  pipeline_validator/tests/test_cu_v4_profile_verifier.py
```

## 9. 风险、取舍与评审决策

| 风险                    | 早期信号                                                      | 应对及停用条件                                                            |
| ----------------------- | ------------------------------------------------------------- | ------------------------------------------------------------------------- |
| UCE 减负后 W4 饱和      | 指令显著减少，输出间隔不变，bank 和写回等待上升               | 用第 6 节重算真实端口，优先减少写读往返。没有持续收益时不扩大实例池       |
| 自动共享引入长路径      | 合并比较、目的 ready 与选择器成为关键路径，或慢受众放大尾延迟 | 限制窗口、逐支路缓冲、普通单播旁路。复用收益不足时只保留同 owner 软件复用 |
| 额外状态带来死锁        | 已接受链无法取得最后一个返回位置、同一资源被两套映射占用      | 原子准入、专用完成通路、联合等待图与故障注入。存在未解释闭环就禁用该配置  |
| 融合改变可观察数值      | 最终 Y 一致但中间值、异常、NaN、零符号或 WAIT 顺序变化        | 回到显式窄化和通用路径。任何放宽均需重新审批数值合同                      |
| 宽读和转置损害 MAC 时序 | MT 读 mux、PE 写冲突或大扇出拉长反馈路径                      | 优先隔离于输出流水，比较小块重排；无法达到目标频率时回退                  |
| 接口与验证代价过高      | 依赖隐藏推断、旧证据不能重放、开发需要改动大量无关后端        | 维持最小的逻辑链/段/块控制接口，将后端形状和数值能力留给各引擎描述        |

**建议的评审结论顺序**　先判断独占模式下自主输入、K 段和输出各自解决了什么瓶颈，再判断是否引入驻留、组播和分时。对跨 Context 数据共享、FP32 直通、新终态预算、SRAM 端口和新增编码分别决策。任何尚未取得复核证据的假设保持候选状态。最终选择以可重放的端到端结果、进展性和 PPA 为依据。
