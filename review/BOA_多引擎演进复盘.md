# Nexus 从单 BOA 到多 BOA：决策、实证与未关闭风险

**真正引入多 BOA 的是 `8c98c85`，不是把 OPA 数量从 4 改成 8 的 `ef0ab11`。** 前者让同一 Compute Tile 上不同输出链的矩阵步骤真正重叠执行；后者仍只有一个接收 descriptor 的时序引擎，只是改变了一条指令的峰值算力估算。

这次扩展的关键，是把**计算阵列、累加状态、完成事件**分开：阵列按步骤借用，累加存储（Accumulator Memory，**AM**）按输出链租用，事件在槽复用后仍须可读。一条链指「同一块输出 C 的全部 K 步骤」。增加阵列只增加第一种资源，不自动增加 AM 槽、输入带宽、结果写口或发令能力。

**交付边界**：`nexus-boa-fpga@eb374db` 有 Python 多引擎功能/周期模型，历史 trace 见到 4 个引擎同时工作；有独立数值参照、硬件原语验证和三语言协议编解码。没有本项目多阵列 BOA 顶层 RTL、板上加速比或芯片 PPA（功耗、性能、面积）结果。下面把**提交与源码**、**历史运行记录**、**设计要求/条件推导**分开；本文没有重跑历史仿真。[任务状态表][plan] · [实际注册的运行入口][targets]

## 1. 哪些提交真正改变了设计

覆盖本地所有分支和远端跟踪引用：共 **225** 个可达提交，其中 **96** 个是当前 `HEAD` 的祖先。先筛全部提交与路径，再对照引擎、AM、工作负载、协议和配置的父子差异；这里列影响结论的提交，不把无关提交列为设计决定。`origin/coral-nexus` 与本分支的共同祖先是 `57885c5`，不包含 `8c98c85`；另一条线上的 Coral VME/RVV RTL 不能替这条 Gemmini/BOA 线验收。

| 时间（2026）   | 提交                                                                        | 实际变化，以及不能从中推出的结论                                                                                                                                                                                                                                                                          |
| -------------- | --------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 06-22 至 06-24 | `7b79447`、`8856622`、`aeb207a`                                             | 初版规格是 UCE 启动 BOA，BOA 内部调 OPA；评审已指出 split-K 缺 partial 身份、预期份数、归约顺序和 epoch。第一版 Python 每 Tile 只建一个 `self.boa`，用 `num_opa × rows × cols` 算峰值。不是多个 BOA 独立完成。[OPA 原定义][opa] · [早期评审 P0-6][early-review]                                           |
| 08-19 至 09-30 | `e5b072c`、`0811f0e`、`2e51d54`、`681bc67`、`1e6e94a`、`4c831a6`、`45fef62` | 先后探索 UCE 多 Context/固定放置、引擎队列满后的等待、split-K leaf 与 combine、双缓冲、存储通道及并行 prefill。解决的是**如何给引擎备好工作、隐藏搬运**，不是在一个 Tile 内新增阵列。[split-K 实例][split-workload]                                                                                       |
| 10-01          | `ef0ab11`                                                                   | 同一提交既下沉 `await`，又把 `engines.boa.opa.count: 4 → 8`。题注里的「96 to 97」不是独立引擎的数量，也不是只改阵列数的对照实验。                                                                                                                                                                         |
| 10-26 至 10-28 | `57885c5`、`8660dae`、`9c2c544`、`bb08704`                                  | 先提交共享 AM/Gemmini 提案，再引入 typed Matmul、逻辑 AM、step 结果服务和 v4 工件；`try_acquire` 路径随后改为一次请求、挂起/唤醒与 bundle 预留。**此时仍是整个 Tile Group 共用一个 manager、`bound_engine=slot.group`、每 Tile 只有一个 BOA**。`bb08704` 归档的是讨论过程，不是 RTL。[S0 实施边界][s0]    |
| 10-29          | `f48c775`、`acd8e93`、`8502f56`                                             | 把软件对齐、单阵列、联仿、多阵列和板测拆成独立任务；锁定工具链与 Gemmini 来源。工具链 gate 检过上游对象图和原语，不等于新的 BF16 多阵列能运行。[历史工具链回执][p02]                                                                                                                                      |
| 10-30          | **`8c98c85`**                                                               | **P03/P04/P05 合在一个 Git 提交**：独立数值 oracle；AM 从 Group 下放到每 Tile；一个 `tile.boa` 换成 `tile.boa_engines`，按授予时的 live handle 绑定实例，迁移队列、tick、reset、trace、PMU 和报告。P04/P05 可用分阶段运行记录区分，不应编造两个独立提交。[Tile 装配][assembly] · [P05 迁移清单][p05-plan] |
| 10-30 至 10-31 | `908024a`、`defa80f`、`1b38a1b`、`5eab973`                                  | P06 把整步 binary64 累加换成逐 MAC 数值合同（v5）；P07 修复提前发终态和不安全回收；P08 加 FINAL 后处理、四种转置和软件 Conv（v6），并补 queued-step 取消路径；P09 用统一入口、真实工件与字节对照建立新软件基线。不是四次硬件加速。[P07 反例][p07] · [P08 复核][p08] · [P09 基线][baseline]                |
| 10-31 至 11-01 | `221b7cb`、`fadfb96`、`bfd23c6`、`eb374db`                                  | P10 建立 wire v0 的 Python/Scala/C codec；后续修复字段存在性及编解码一致性，最后补防止规则退化的负例。**最后一个通过的任务是协议，不是阵列。** [wire 版本域][wire] · [P10 原始汇总][p10-summary]                                                                                                          |

## 2. 为什么选「独立计算，共享容量」，而不是另外几条路

以下先后次序来自仓库内的[设计讨论档案][alternatives]和[共享 AM 原始要求][original]。讨论中的 8×8、初版规格里的 OPA×4、后来软件默认的 16×16，不是同一版机器的三个参数。

| 方案                                                         | 当时要解决的问题                                             | 取舍与去向                                                                                                                                                                                                                                                                                             |
| ------------------------------------------------------------ | ------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| 单个规则阵列；或 TCP/DPE 式 K 向归约                         | 一块大 GEMM 复用好，控制集中；K 向并行也可能适合窄输出、GEMV | 单 Gemmini 保留作 bring-up 基线，并非天然低效。DPE 要连同供数、可配置归约、布局与写回一起成立，单加一棵树不能复制收益。小阵列解决的是小输出块和多个独立任务的分配粒度。                                                                                                                                |
| 四个独立 8×8，各自 AM；协同广播簇                            | 把矩阵资源分给不同任务                                       | 10-17 明确的是**彼此不连接、不广播**的独立阵列，编译器做 tiling；「共享广播、命令选 1/2/4 组」是另一个建议。后来改为共享 AM，**没有因此采纳输入广播**。代价是可能重复读 A/B、更多命令、启动和排空。                                                                                                    |
| AM-to-AM/ring reduce；专用 Reduce Memory + tree              | 同一 C 的不同 K 分片能否分头算、先释放源 AM？                | 环需要匹配任务、输出块、互斥 K 分片和代际，处理重放、缺片及迟到写；专用归约存储再加 SRAM、流量和仲裁。10-20 收敛为首步覆盖、后续顺序累加，不把环、树或同 C 多写者放进 V1。                                                                                                                             |
| PE 长期保留 C、每 Context 复制累加寄存器；或每步把 C 搬回 L1 | 在长 K 链中切换任务                                          | PE 可在**一个步骤内**保留局部状态，跨步骤的 C 属于 AM 链。这样可以执行 `X0 → Y0 → X1 → Y1`，不依赖 PE 残值、不复制每 Context 的完整 PE 状态，也不让每个 K 边界都走一次 L1。                                                                                                                            |
| 每 engine 私有 AM；或链可随时迁到空闲 engine                 | 前者控制简单；后者可能少等忙引擎                             | 私有分区可能一边被长 FINAL 占满、另一边有空槽。10-26 保留**链级固定 affinity + 每 Context 两槽**，10-28 明确共享边界为 **Compute Tile 内**。共享的是容量和服务，不是允许同址并写。这样避免迁移时的 PE/权重状态转交、旧写排空与归约重排；代价是路由、热点和忙引擎等待。私有分区只保留作等资源实验对照。 |

边界也由此确定：UCE（Tile 控制引擎）仍执行程序、切换 Context，不建通用 DAG 调度器；MFE（搬运引擎）给 L1 供数；BOA 处理 dense Matmul 和受限 FINAL 后处理，EVU（向量引擎）不长期持有 AM。不做跨 Tile 借槽、AM spill/抢占、任意地址 atomic add，也不要求每个阵列再复制大输入 scratchpad 或对软件暴露内部 RF/load-complete。**已接收 descriptor 不等于已读完 A/B**，最后一个读者结束前仍不能复用输入。[集成方案：选择和非目标][cutline] · [输入生命周期][input-life]

## 3. 同一 Tile 怎么让四个 BOA 真正同时工作

**四个数不能混用**：`arrays_per_tile` 是引擎数；`array_rows/cols` 是单阵列形状；`AM group` 是累加存储分组；驻留 Context 数是可交错的程序数。Python 默认 `E=1`，每阵列 `16×16`，逻辑块默认 `16×16×8`；软件允许 `E=1..8`，发布了 1/2/4 三份软件配置，4 是多阵列设计目标，8 不是硬件签核上限。`SimConfig.context_count` 自身默认 1；设计验证配置的 4 Context 也不是 4 个 hart 或 4 个 Tile。[默认硬件参数][defaults] · [Context 默认值][context-default] · [配置边界][config]

1. **软件提交输出链，不挑物理阵列。** `tile.alloc memory_space="am" logical_slot=0/1 output(%out)` 声明 FP32 AM 和已准入的 L1 目的地；`tile.boa.async "matmul"` 明确给出 A/B、out、acc、seq、INIT/ADD、FINAL。AM 不进 L1 Arena，不接受 `tile.free`。同一 Tile Program 中同时存活的两条链须用不同逻辑槽、不同绑定输出，当前源 verifier 还要求两者输出形状相同。编译器证明容量和峰值；独立 executable verifier 在加载前复核，不把合法源码或重新封印的 hash 当作证明。[源校验][source-ir] · [资源证明][resources] · [独立校验][verifier] · [IR 合同][am-ir]
2. **授予是一个不可拆开的决定。** 每 Tile 一个 `SharedAmManager`，V1 的 4 个 AM groups 各 2 槽，共 8 槽；不随 E 翻倍。物理槽取 `(group,index)` 中首个空闲，engine 取 `argmin(当前 live handle 数, engine_id)`，在同一次 grant 写入 owner、generation、slot、lease 和 `bound_engine`。**不是**按 group、累计授予数、工作量、队长或此刻是否忙来选。真实单元测试的第七次授予落在物理 `3.0`，却绑 engine 0。[授予实现][grant] · [交叉映射测试][cross-map]
3. **固定的是链，不是 Context，也不是独占整个引擎。** 一条链等输入/下一个 K 步时仍占槽，但同 engine 可服务另一条 ready 链；原 engine 忙时本链必须等，空闲邻居也不接手。同 Context 两条独立链可绑不同 engine。要在一个 Tile 同时算四条 typed 链，至少两个 Context 各有足够 ready 工作，绑定覆盖四个 engine；若两槽都在排空，一个 Context 可以占满配额却没有任何阵列在算。反过来，`E=2`、四 Context 各两链，能合法得到每 engine **4 个 live handles**，同时执行仍至多一步。one-shot `INIT+FINAL` 也占一个槽。[多步重叠、忙不迁移和 4+4 测试][pool-tests]
4. **发令、公平和计算是三个不同的瓶颈。** UCE 每拍最多选择一个就绪程序头，保持本 Context 的 PC 顺序。每 engine 有自己的单项待发队列；同 engine 竞争由独立的 Context 轮询（RR）决定，服务各队列的起点也轮换。仅用全局 RR，别的 Context 的 ALLOC/WAIT 会移动指针，不能保证某 engine 的步骤交替。队列满时不消费该步的 PC/seq；忙 engine 的队头不能把邻 engine 堵住。**已入队不等于已发射**：发射时另等 engine 与共享结果 credit。`tile.boa.estimate.async` 是例外：无 lease、无 C 数值，优先空闲再确定性轮转；它仍能占住 engine，正好可用于验证「忙不迁移」。[UCE 单发令][uce-issue] · [逐 engine 仲裁][uce-rr] · [路由与发射][route] · [队列满反例][queue-full]

## 4. 为什么「最多两槽」本身防不了死锁

设 8 个槽里仍空着 6 个。Context A 已取得 C0、C1，两条链都还需要 A 再发 FINAL；如果 PC 停在「申请 C2，等到成功才往下走」，**切换去执行别的 Context 无法替 A 生成 FINAL**。另一种死锁是多名 owner 各拿一槽，再各等一槽。原稿提出 `TRY_OPEN/BUSY + retry_event_snapshot`，失败判定与登记稍有间隙又会丢唤醒。最后实现不是给源 IR 增加 TRY 分支或反复轮询，而是改申请协议。[原始自锁构造][deadlock] · [当前申请、授予条件和唤醒][request]

- **先证明需要多少，再允许第一笔授予。** `bundle` 是该 Tile Program 静态同时存活链数的峰值，V1 为 1 或 2。新 owner 只有在「空闲槽 − 其他 owner 尚未使用的预留 ≥ 整个 bundle」时才能拿第一槽。其余容量留给自己的后续链，不是已发出的 lease，也不是 Context 入驻时永久扣两槽。8 个单链 Context 在其他准入资源允许时仍可占满 8 槽。代价是严格 FIFO 的队首大 bundle 可能让后面的小请求等，换取大请求不会一直被插队。
- **暂时阻塞、永久非法、真正完成分开。** 新请求只发一次；不可授予则 park，不占物理槽、不加配额、不改 generation，每 owner 最多一条。已有 owner 的续链可用自己的预留；`slot_free` 重评后直接交付**已经授予的 lease**，不是提示 UCE 再试。取消的请求永不再唤醒。两条都未发 FINAL 又申请第三条是合同错误；旧 FINAL 已受理但还在写回时，复用同一逻辑槽是合法等待，即使另有预留空槽也不能提前授予。
- **进展只在明确前提下成立。** 每条链的 K 步有限，输入生产已经受理且最终可用，旧链续步和 drain 可以获服务，FINAL 的 L1 目的地事先准入，下游最终解除背压。新申请不能吃掉 continuation 的全部资源，不能让一个步骤依赖尚未提交、又排在阻塞申请之后的生产者。延长 timeout、造一个免费 AM 槽、提高配额、改写 `bound_engine` 都不能证明进展。[进展前提][progress] · [实际 Q09 同槽复用程序][q09]

**曾经出错的隔离边界**：P04 迁移前 Tile0 合法占满 8 槽，Tile1 的合法请求被同一个 manager 阻塞；迁移后同一构造中 Tile1 当拍获授，四 Tile 汇总是 32 槽、当时 live=9。Tile0 的 fault、reset 或同 ctx_id 的 rebind 不应取消 Tile1 的请求。Group 汇总各 Tile 峰值之和也**不是**系统同一拍的峰值。[迁移前原件][q08-before] · [迁移后原件][q08-after] · [隔离回归][isolation]

## 5. 不能把最后一次 MAC 当成完成

成功 FINAL 的合同是 **`compute_done ≤ step_committed ≤ output_visible ≤ slot_free ≤ chain_done ≤ UCE event`**。`≤` 允许同拍，必须核对同拍事件的先后。非 FINAL 只提交 AM，不写 L1。L1 输出可见也不是已搬回 L2/HBM。[结果服务][result] · [安全释放][free] · [P07 实测][p07]

**相同的完成顺序，不代表相同的发射间距。** Python 的 [`Engine.tick`][engine-tick] 在 `compute_done` 交出结果；单步 BOA 的内部队列已空，`_start_next()` 清掉 `_running`。同拍稍后，若另一条已绑定这个 engine 的链就绪，且共享结果 FIFO 和 AM credit 仍够用，UCE 可发射它，不必等上一条链的 `step_committed`。上一条若是 FINAL，要等提交延迟到期且拿到 L1 输出 credit，才会同拍先 `commit_final`、后 `write_output`；等待时仍占 lease 和结果容量，不再占阵列。[Gemmini 方案 §3.3][engine-hold] 则保守地把本步的阵列占用保留到 `step_committed` 且配置可安全切换，并不要求等到整条链 drain。这是硬件设计要求，不是已测得的 RTL 发射时刻。

[P07 的 split-K 历史 trace][issue-trace] 给出了可区分两者的实例：在 Tile 0 的 BOA0 上，`ctx0:g1`（lease 1）于第 **26944** 拍算完，`ctx1:g1`（lease 2）同拍开始；前者到第 **26946** 拍才提交并写出，第 **26947** 拍才释放槽。后链早于前链提交两拍启动；这能证明软件模型复用了阵列，不能用来推算硬件也能按这个间距发射。

| 风险                                     | 当前软件怎样区分                                                                                                                                                                                                                                           | 可复核反例或限制                                                                                                                                                                                           |
| ---------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 把 E 份阵列也变成 E 份结果带宽           | 每 Tile 只有一个 `BoaResultService`，所有 engine tick 后只调用一次 `advance`。每个 typed step 发射前原子预留 1 项 FIFO 和 2 个 credit；默认 FIFO=4、AM credit=8、L1 输出 credit=1。它是整步有限容量模型，不是每拍只许一个 commit，也不是逐 bank 仲裁模型。 | 对照每条 FINAL 的实际输出等待区间与累计阻塞计数；即使重复推进暂未造成重复完成，也能抓到多算阻塞。[Tile 推进顺序][tile-step] · [回归断言][advance-check]                                                    |
| FINAL 一提交就归还 handle                | 输出被挡时仍持有 slot、配额、engine live 计数和在途访问。成功写入并排空后才释放；先扣 live 数，再发布原链终态，再授予等待者，新授予才会看到正确负载。正常释放不依赖 UCE poll/ACK/reap。                                                                    | P07 前 `chain_done@2`，槽到第 9 拍才释放；修复后两者同在第 9 拍，先 release 后 terminal。Q09 中先发第二次同槽 ALLOC、后 await 首链旧事件，输出背压到第 3000 拍也不会互锁。[Q09][q09]                       |
| 用裸 slot、ctx_id 或诊断环当事件身份     | 软件 owner 含 `context_name/launch_generation/ctx_id/tile_id/epoch`，lease/物理槽有代际与步骤序号。程序事件和可复用 AM 槽分开；终态诊断环有界，覆盖最旧并计数，不能阻挡 grant。                                                                            | Q09 检查旧事件仍可 await、两份输出字节正确。报告按 `(tile, lease)` 关联保留下来的 FINAL 和终态，只能证明实际 `joined_finals`，不是全历史追踪。[报告关联范围][terminal-report]                              |
| Fault/reset 看见 engine 0 空闲就回收全池 | 停新发令；取消尚未由 engine 接受的队列项；已接受的工作继续排空。`FAULT_QUIESCING` 保留槽直到旧访问归零，失败终态不冒充正常结果。排空须遍历全部 engine、结果和相关传输。                                                                                    | 有「仅 engine 1 忙」的定向回归；曾在第 1716 拍注入 fault 却记为 `release@0`，补传真正周期后是第 1718 拍。并非所有权正确就等于 trace 顺序可信。[复位路径][reset] · [排空回归][reset-test] · [补修记录][p08] |

**数值顺序也是并行合同。** A/B 来自 L1、为 BF16；每个 `numeric_tile_k` 块从 +0 起，按原 K 索引做 FP32 融合乘加、单次最近偶数舍入（RNE）；INIT 的首个有效块覆盖旧槽，后续贡献块按序做 FP32 add。无效 lane 不参与，不压紧 mask、不以乘零代替。`K=0` 的 INIT 写 +0，ADD 保留旧位型（含 −0）；`M=0/N=0` 无输出字节，但仍要完成申请、提交、释放、事件。FINAL 才做一次 bias → scale → ReLU → clip → 输出转换；INT8 是**输出**，不是 INT8 输入 Matmul。四种 A/B 转置可按 step 变化，不能因切换 Context 串改已受理配置。Conv 是软件 im2col 加 Matmul，不是硬件卷积单元。[生产计算][numeric-code] · [独立数值合同][numeric] · [P08 真实重放][p08]

一个足以阻止错误优化的例子：`A` 全 1，`B=[2²⁴,0,0,0,1,−2²⁴,0,0]`。数值 K 块长 4 得到 FP32 **1**，块长 8 得到 **+0**；旧 binary64 整步路径在块长 8 时也给了 1。阵列行列、工作负载 K 分片、数值 K 的舍入边界是三件事。不能为了喂饱阵列把 8 偷改成 16，或并行重排同一 C 的归约，再以「误差很小」验收。[逐位反例][numeric-example] · [迁移前后记录][p06]

## 6. 扩阵列究竟快了多少：只比较同一代模型

以下为 **P05 当时的 Python 模型周期**，不是秒数、硬件频率或本次新跑分。表中 E 是**每 Tile** 的引擎数；大场景的倍率是同一负载 `E=1 cycles / E=4 cycles`。未采集的 E=2 不插值。

| 负载与口径                                         | E=1 cycles | E=2 cycles | E=4 cycles | 读法                                                                                                                |
| -------------------------------------------------- | ---------: | ---------: | ---------: | ------------------------------------------------------------------------------------------------------------------- |
| 两 Context、各两链，共 8 个 typed step，带输出背压 |       2852 |       2822 |       2832 | 原始 BOA 时间区间的并发峰值依次 **1、2、4**；四路确实同时算，但比两路晚 10 拍结束。此例验证进展，不是稳态吞吐基准。 |
| `matmul-splitk-pipeline`                           |      53675 |          — |      36791 | **1.46×**；两者 BOA 活动量都为 131200 engine-cycles，容量利用率却从 61.1% 降至 22.3%。                              |
| `matmul-splitk-multicontext-pipeline`              |     151640 |          — |      64985 | **2.33×**；活动量都为 524800 engine-cycles，每 Tile 的 32 次 launch 从一个 engine 分摊成 `[8,8,8,8]`。              |

[小场景 1][smoke1] / [2][smoke2] / [4][smoke4] · [峰值并发原件][peak] · [split-K 单][split1] / [四][split4] · [多 Context 单][multi1] / [四][multi4]

- **吞吐、利用率和收益不是一个数。** `boa_utilization = BOA active engine-cycles / (整次运行 cycles × 全部 Tile 实际引擎数)`，不是 PE 有效 MAC 比例，也不是旧报告的 Tile `Utilization`。相同工作更早完成，同时新增阵列空闲更多，两个现象并不矛盾。不能把两两重叠区间相加当作节约的 makespan。[报告分母][util]
- **输入和结果端没随 E 等比扩宽。** 时序模型按逻辑 M/N 分块和物理行列算空间 waves；单 engine 的计算项约为 `ceil(waves_m × waves_n × k / clock_multiplier)`，与字节带宽项取大再加 launch。每 engine 静态分到 `Tile L1 带宽 / E`，空闲份额不借用。当前 typed 字节项为 `2mk + 2kn + 4mn` 的模型估算，不是每个 AM bank 或 L1 事务的实测流量。E=3 时曾把 171 B 的 estimate 算成 1 而非 2 拍、342 B 的 typed 算成 2 而非 3 拍；改为有理份额的整数上取整。[周期实现][timing] · [原始问题及修复][p05]
- **旧基线不可横比。** P05 之前是一个时序引擎内合并 **8 个 16×16 OPA**；P05 默认是一个独立 **16×16 array**。P04 又改变过 AM 争用范围。旧例 4164 与后来 11332 cycles 不是同硬件升降速。初次 P05 全量 gate 中 4 个旧超时断言失败，修的是对单阵列工作量不足的 guard，保留 completion、流量、生命周期与重叠断言；没有把新周期重新钉死。[P05 基线与失败记录][p05]
- **数值证据有边界。** P05 的 BOA-only 编译产物在 fresh ByteStore 重放，65536 B 与独立整数参照相等。[原始比较][byte-replay]。P09 的 v6 基线记录 49 个工作负载，49/49 成功运行满足资源守恒，42 个 full-memory sweep 报告完成；基础 10 项和扩展 28 个 binding 的比较均匹配。split-K 只对 BOA leaf partial 作数值声明：EVU combine、EVU/USE 和 estimate-only 路径不能冒充整图 GEMM/Attention 数值通过。混合失败运行还应把未授予取消、已授予后故障、永久拒绝分开统计，不能套用成功运行的 `final = slot_free`。[原始汇总与比较范围][baseline] · [案例分母][p09]

## 7. 从 Python 到物理多阵列：尚未关闭的风险

| 风险面                                 | 为什么多阵列会放大它                                                                                                                                                                                                     | 关闭风险要看什么（不是现有 PASS）                                                                                                                                                                                                                                                                                                                                           |
| -------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Gemmini 可复用的是阵列，不是完整控制器 | 上游 `DualGemminiConfig` 是两套 RoCC Gemmini（含异构配置和外部存储连接），没有 Nexus 的链级 quota/affinity。默认 BF16 配置 `accType=Float(8,24)`，但 `spatialArrayOutputType=Float(8,8)`，partial 可能在进 AM 前已截断。 | 独立 BOA allocator/ChainTable 管所有权。P11/P12 让真实 PE → mesh → AM 全程保留 FP32，比对专门区分 BF16 截断的向量；P02 的默认 INT8 配置链接检查和 P03 的 HardFloat 原语不能代替。[上游双实例][dual-gemmini] · [BF16 配置][gemmini-fp] · [链接检查][linkcheck]                                                                                                               |
| WS/OS、矩形与双发                      | WS（权重驻留）和 OS（输出驻留）都能交 partial 给 AM，均未选定为最终硬件。上游要求总行数等于总列数，内部还需 `c1/c2`、propagate、tag 和多笔在途状态。逻辑上每 engine 单步执行，不等于能把 Gemmini 内部并发参数硬改成 1。  | P25 对 8×16 和 16×8 分别核对供数、行列错位时序、四转置、mask、气泡、tag/last、排空和字节。删方阵断言、只看 elaboration 成功，或把 FIFO 接纳下一步说成同 engine 双发，均不合格。[Mesh 实现][mesh] · [矩形门][rect]                                                                                                                                                           |
| 不可暂停的输出会溢出                   | 早期 OPA 规格有 `result_ready`；实际 Gemmini mesh 输出是 **Valid、没有 ready**。不能等 FIFO 快满才回压，也不能将原 execute 的 last-row completion 当成累加提交。                                                         | 每个实际 FIFO 分别保持 `O+R≤Q`（已到达占用 + 已预留未到达 ≤ 容量），发射前覆盖最小不可暂停微块的最坏输出；到达只是 R→O。例如 Q=8、O=6、R=2 时绝不能再发。`step_committed` 要同时见到末尾、收齐预期结果、路由/队列/RMW/写回在途清零。软件的「每 step 两 credit」不能照搬成 beat 数。[旧 OPA 握手][opa-handshake] · [P16 验收][credit-gate]                                   |
| AM 容量充足，端口却可能喂不饱          | 不同 engine 可以命中同一 group 的不同槽。bank 数不是 adder 数；上游多个 bank 用 `AccPipeShared`。同一物理行的读旧 C → 加 → 写回有 hazard；持续 ADD 还会挤占 FINAL drain 的读口，间接耗光 context quota。                 | E→4 group 路由、按物理地址互锁或 forwarding、每组独立量测读写口和加法器吞吐、旧链和 drain 公平服务。若每阵列输出阶段每拍出 q 个 b 字节元素，新 partial、ADD 读旧值和写回**各**需 `E×q×b`，FINAL 另算；这不是平均 L1/HBM 流量。[上游共享 adder][adder] · [P26 争用与对照要求][multi-gate]                                                                                    |
| 软件/RTL 两套状态都在“完成”同一任务    | 当前 Python 在完成回调中读 A/B，结果服务写 L1；若 RTL 同时更新 AM、Python 仍按预测 finish 发事件，数值相同也可能是假通过。另一类竞态是旧 generation 的读写回来污染新 owner，或事件在登记等待前已经发生。                 | P19/P20 一次只推进一个 RTL edge，RTL 独占 AM/结果，真实 mem_req 驱动 bank/transfer，读在实际服务点取样、写入 ByteStore 后才 ACK；迟到响应不写新 owner 但结清旧引用。P21/P22 由真实 Rocket/RoCC 短响应驱动 Context，验证持久事件、原子检查/登记、无重复提交；不能并行运行第二个 Python UCE 代答。[联仿合同][cosim] · [任务与门顺序][plan]                                    |
| PPA、时钟与搬运成为瓶颈                | **条件推导，未综合**：16×16 阵列在 100 MHz 每拍读 A/B 共 64 B，四阵列需 25.6 GB/s。按提案的一行/拍 AM 端口及 K 块长 8，OS 的排空或 WS 的非活跃行都会使该示例的利用率上界约 50%。把 K 改大又会改变数值。                  | 单 Tile 八槽按软件默认 256 KiB/槽是 2 MiB **有效累加数据**，不含 FIFO、元数据、ECC，不是物理宏承诺。提案举例每 Tile 64 个 URAM、宽结果路由同 SLR；若按 2 DSP/MAC，4 Tile×4 阵列需 8192 DSP，超过 XCVU9P 的 6840，**不是单 Tile 四阵列已超限**。增流水要重验 skew、credit 和 RMW 窗口；只有 post-route WNS≥0、真实 bitstream 和板上计数才算器件证据。[FPGA 推导与约束][fpga] |

**协议也有自己的边界。** P10 的 wire v0 与编译产物 6/v6 不是同一版本域。AM request 的 `(owner, request_seq)`、handle/generation、step seq、事件和内存事务身份分开；WAKE 引用 completion token，但事件是否已 reap 不能成为授予的前置条件。复审实际抓到了输入 token 指向自身完成事件、L1 句柄缺 allocation/generation、空列 `bias` 的「存在但为空」被误当未启用等问题。PC01–PC07 原始回执为 **7/7、158 个断言、全是 F 层**。编码可往返不证明 RTL 实现了去重、计数器有限回绕保护、无丢唤醒或板上执行。[协议复审][p10-review] · [机器回执][p10-summary]

**硬件验证不能跳级。** 任务表到 P10 为止；`single-array`、`validator-cosim`、`rectangular`、`multi-array`、`fpga-synth`、`fpga-board` 均登记为 `implemented:false`。路线是先让单阵列顶层、真实内存联仿与 UCE 工作，再单阵列上板；P26 还依赖 P22/P24/P25。P27/P28 要的是**单物理 Tile**的四组构建：16×16 的 2/4 engines，加上 4 engines 的 8×16、16×8；双 Tile 隔离另用 RTL 双实例，不是要求在 FPGA 实现整组四 Tile。2-engine 用例用于自然产生每 engine 超过两条 live 链，4-engine 才证明四路计算重叠。缺 Vivado/许可、板卡或完整 trace，就保留未验证状态。[目标注册][targets] · [板级配置][board-configs] · [板测要求][board]

要回答「共享 AM 本身值不值」，P26 还规定四组未完成的公平对照：**等容量私有/共享布局下的输出驻留不均、低冲突/热点 group、单 Context 两链/双 Context 四链、FINAL 长时间排空对短任务的影响**。固定总 MAC 数、AM 容量、输入输出端口带宽、时钟和数值 profile，用实际请求 trace 分解申请→授予、授予→首步、绑核等待、bank/adder 冲突、结果 credit、FINAL→free。§6 的 1 对 4 增加了 MAC 数，回答的是**扩计算资源的效果**，并没有完成这个等资源实验。[公平对照定义][multi-gate]

## 8. 怎样独立复核，避免被旧文档误导

- **先查来源。** 此检出中的 `plan/evidence/` 是实际存在的本地历史运行目录，但该目录下 Git 跟踪文件数为 0；全新 clone 不保证带回这些日志。本文同时链接已提交测试、配置、计划和本地 JSON。P10 的[测量 manifest][p10-manifest]记作 `bfd23c6`、`dirty:true`，不是在 `eb374db` 干净树上的本次复跑。工作区另有未跟踪的 `design/ELENOR_Hardware_Redesign_Considerations.md`，其内容与旁支 `9178cbd` 的文件一致；它是派生清单，不是本分支实现记录。
- **再查版本。** S0 报告正文的「Group 共享、INT8 拒绝」、总体设计现状表里的「v5、FINAL commit 即写终态」，以及计划首页引言的「下一项 P09」，都保留了较早时间截面。当前源码是每 Tile 独立 AM、v6、先安全释放后记终态；状态以逐项表、源码与对应运行原件交叉核对。P04/P05 改语义但未改 v4 布局，旧 target 因 fingerprint 不符被拒；P06、P08 改工件合同，现版直接拒绝 v4/v5，不自动升级。[当前 codec][codec] · [指纹组成][fingerprint] · [版本负例][version-tests]
- **最后查实验身份。** 保留 target、实际配置与输入，而不只记标题或周期。指纹包含 `per_tile_v1`、`least_live_v1`、E、几何、AM 参数、数值 profile/K；它不是所有时序参数的哈希。通用 `HardwareConfig` 对 quota 检查的是正值且不超过物理槽总数，**不等于** wire V1 允许把两槽上限调大；源 IR 仍只有逻辑槽 0/1。`hardware/configs/boa-{1,2,4}engine.yaml` 是 `hardware/scripts/check` 消费的 schema-1 外层配置，不是直接交给 validator `--hw-config` 的 schema-2 YAML。[配置校验][config] · [wire 配额][wire-cap] · [4-engine 配置实例][wrapper]

从仓库根目录复查关键差异和可执行的软件入口（命令供复核，不是本文新增的运行记录）：

```bash
# 第一问：真的增加了可发射实例，还是只改了单条指令的峰值？
git show ef0ab11 -- pipeline_validator/hardware_config.yaml
git diff 8502f56 8c98c85 -- pipeline_validator/{engines,tile}.py \
  pipeline_validator/runtime/shared_am.py pipeline_validator/hardware_config.yaml
# 第二问：是本分支的交付，还是旁支或本地证据？
git log --all --oneline -G 'boa_arrays_per_tile|least_live_v1' -- pipeline_validator
git branch -a --contains 8c98c85
git ls-files -- plan/evidence
# 第三问：哪一层有可运行的验证？这里是软件 engine pool，不是 RTL。
hardware/scripts/check two-slot-progress --config hardware/configs/boa-4engine.yaml \
  --case engine-pool-progress --out /tmp/nexus-boa-progress-4 --seed 20261028
```

[plan]: ../plan/README.md#L13-L54
[targets]: ../hardware/scripts/targets.json#L55-L205
[opa]: ../design/elenor_opa/ELENOR_OPA_Design.md#L3-L21
[early-review]: ../review/ELENOR_Document_Review.md#L179-L191
[split-workload]: ../examples/README.md#L195-L228
[s0]: ../design/proposal/BOA_Software_Managed_AM_IR_Implementation_Report.md#L3-L21
[p02]: ../plan/evidence/P02.md#L3-L18
[assembly]: ../pipeline_validator/tile.py#L1989-L2008
[p05-plan]: ../plan/P05_SWA2_多Engine与Affinity.md#L19-L51
[p07]: ../plan/evidence/P07.md#L11-L53
[p08]: ../plan/evidence/P08.md#L36-L75
[baseline]: ../plan/evidence/P09/baseline.json
[wire]: ../hardware/boa/protocol/boa_protocol_v0.json#L1-L23
[p10-summary]: ../plan/evidence/P10/full/summary.json
[alternatives]: ../history/AI芯片设计历史与版本总档案.md#L467-L497
[original]: ../history/nexus_shared_am_v1_requirements_and_design.md#L14-L73
[cutline]: ../design/proposal/BOA_Gemmini_Integration_Design.md#L11-L44
[input-life]: ../design/proposal/BOA_Gemmini_Integration_Design.md#L166-L172
[defaults]: ../pipeline_validator/hardware_config.yaml#L81-L120
[context-default]: ../pipeline_validator/config.py#L569-L578
[config]: ../pipeline_validator/config.py#L406-L441
[source-ir]: ../pipeline_validator/workload_ir.py#L1375-L1479
[resources]: ../pipeline_validator/compiler/resources.py#L299-L347
[verifier]: ../pipeline_validator/execution_verifier.py#L675-L777
[am-ir]: ../pipeline_validator/IR_SPEC.md#L539-L576
[grant]: ../pipeline_validator/runtime/shared_am.py#L432-L495
[cross-map]: ../pipeline_validator/tests/test_boa_affinity.py#L119-L138
[pool-tests]: ../pipeline_validator/tests/test_boa_multi_engine.py#L306-L378
[uce-issue]: ../pipeline_validator/tile.py#L332-L369
[uce-rr]: ../pipeline_validator/tile.py#L707-L752
[route]: ../pipeline_validator/tile.py#L1230-L1252
[queue-full]: ../pipeline_validator/tests/test_p09_boundaries.py#L243-L267
[deadlock]: ../history/nexus_shared_am_v1_requirements_and_design.md#L499-L539
[request]: ../pipeline_validator/runtime/shared_am.py#L248-L428
[progress]: ../history/nexus_shared_am_v1_requirements_and_design.md#L553-L564
[q09]: ../pipeline_validator/tests/test_am_slot_reuse.py#L36-L92
[q08-before]: ../plan/evidence/P04/q08-capacity-before.log
[q08-after]: ../plan/evidence/P04/q08-capacity-after.log
[isolation]: ../pipeline_validator/tests/test_am_tile_isolation.py#L696-L820
[result]: ../pipeline_validator/runtime/boa_result.py#L132-L275
[engine-tick]: ../pipeline_validator/engines.py#L205-L244
[engine-hold]: ../design/proposal/BOA_Gemmini_Integration_Design.md#L232-L239
[issue-trace]: ../plan/evidence/P07/after/splitk.trace.json
[free]: ../pipeline_validator/runtime/shared_am.py#L588-L625
[tile-step]: ../pipeline_validator/tile.py#L2205-L2241
[advance-check]: ../pipeline_validator/tests/test_boa_multi_engine.py#L270-L295
[terminal-report]: ../pipeline_validator/report.py#L509-L543
[reset]: ../pipeline_validator/runtime/reset_domain.py#L137-L217
[reset-test]: ../pipeline_validator/tests/test_boa_multi_engine.py#L588-L593
[numeric-code]: ../pipeline_validator/boa_numeric.py#L524-L609
[numeric]: ../hardware/boa/reference/numeric_freeze.md#L43-L80
[numeric-example]: ../hardware/boa/reference/numeric_freeze.md#L47-L64
[p06]: ../plan/evidence/P06.md#L13-L29
[smoke1]: ../plan/evidence/P05/smoke-final-1.json
[smoke2]: ../plan/evidence/P05/smoke-final-2.json
[smoke4]: ../plan/evidence/P05/smoke-final-4.json
[peak]: ../plan/evidence/P05/trace-concurrency.json
[split1]: ../plan/evidence/P05/after/replay-splitk-e1.report.json
[split4]: ../plan/evidence/P05/after/replay-splitk-e4.report.json
[multi1]: ../plan/evidence/P05/after/replay-multicontext-e1.report.json
[multi4]: ../plan/evidence/P05/after/replay-multicontext-e4.report.json
[util]: ../pipeline_validator/report.py#L286-L308
[timing]: ../pipeline_validator/engines.py#L261-L385
[p05]: ../plan/evidence/P05.md#L61-L96
[byte-replay]: ../plan/evidence/P05/compiled-byte-replay.json
[p09]: ../plan/evidence/P09.md#L36-L90
[dual-gemmini]: ../hardware/gemmini/upstream/src/main/scala/gemmini/Configs.scala#L302-L339
[gemmini-fp]: ../hardware/gemmini/upstream/src/main/scala/gemmini/ConfigsFP.scala#L98-L109
[linkcheck]: ../hardware/toolchain/overlay/local/p02/src/main/scala/p02/LinkCheck.scala#L86-L99
[mesh]: ../hardware/gemmini/upstream/src/main/scala/gemmini/MeshWithDelays.scala#L39-L65
[rect]: ../plan/P25_C9_矩形阵列.md#L9-L37
[opa-handshake]: ../design/elenor_opa/ELENOR_OPA_Design.md#L182-L187
[credit-gate]: ../plan/P16_C5H_Credit与AM服务.md#L29-L44
[adder]: ../hardware/gemmini/upstream/src/main/scala/gemmini/Scratchpad.scala#L622-L644
[multi-gate]: ../plan/P26_C10_多阵列共享AM.md#L11-L52
[cosim]: ../plan/P20_C7B_Validator联仿.md#L9-L47
[fpga]: ../design/proposal/BOA_Gemmini_Integration_Design.md#L747-L849
[p10-review]: ../plan/evidence/P10.md#L104-L178
[board-configs]: ../plan/P27_C11B_多阵列FPGA实现.md#L8-L40
[board]: ../plan/P28_C11B_多阵列板测.md#L22-L53
[p10-manifest]: ../plan/evidence/P10/full/manifest.json
[codec]: ../pipeline_validator/compiled_program.py#L314-L319
[fingerprint]: ../pipeline_validator/execution_verifier.py#L82-L161
[version-tests]: ../pipeline_validator/tests/test_p09_boundaries.py#L55-L140
[wire-cap]: ../hardware/boa/protocol/boa_protocol_v0.json#L985-L1025
[wrapper]: ../hardware/configs/boa-4engine.yaml
