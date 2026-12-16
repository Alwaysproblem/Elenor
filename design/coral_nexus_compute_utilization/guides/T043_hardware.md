# T043 硬件实验：优化后程序的等待与最末写回

**问题：在程序和算力不变时，解除哪一种等待能让最后一字节 Y 更早写回 L2？** [原版补证 A–E](T043.md)已结束。用户授权按配置与有序约束、LSU 与向量桥的顺序做硬件实验，不要求逐项再审。这里只比较诊断实现，不申请 [D 的执行身份或性能门槛](T011.md#d-路线与重新评审条件)。

## 1. 定位、目标和本轮边界

先把现有的向量整数扩宽当作编译器已经完成的优化。V0 是主样例；V1 检查提前处理前块时能否得到同样的收益。4K 向量加法单跑和双 Context 用来区分单流依赖、共享供数及对端受损。不把手写样例描述成编译器实测，也不拿旧标量慢例的加速比抵扣硬件回退。

| 阶段     | 独立问题                                  | 交付物                                       |
| -------- | ----------------------------------------- | -------------------------------------------- |
| T043-F0  | 软件和测量边界是否固定？                  | 原件指纹、中文设计、拒绝条件                 |
| T043-F   | 调度器为何没有放行，数据停在哪一级？      | 只读原因流、逐拍对账、未改功能的参考组 R     |
| T043-H   | 能否少等已经确定提交的有序状态？          | 只改有序门的 H 对照及精确异常反例            |
| T043-G   | 少一拍桥或 LSU 的交接是否改变交付？       | 只改访存路径的 G 对照、单槽守恒及错误反例    |
| T043-I   | 两项是叠加、互相掩盖还是互相拖慢？        | HG 联合实验，按样例与冷热分层复算            |
| 观测补证 | 实际使用哪些 PE？标称峰值在整机能否达到？ | N=1 新物理观测与逐实例全宽饱和实验，分别提交 |

每阶段验证、单独提交再开始下一阶段。以上是 [T043](../tasks.md#本轮执行顺序) 的诊断记录，不改变原 46 卡、T042 已验的读端或旧归档。

## 2. 不变量和责任

- 一个 RTL Tile，`cu_c2_n3` 的两 Context、三 VME、两 FALU。保持 ISA、VLEN、数值模式、寄存器及返回口、调度宽度、队列容量、单槽桥、bank、内存时延模型和时钟定义。不改编译器、Loader、已封印程序、生成目标或 R5 排除表。扩展 FALU 数量和算力组织另行研究。
- R、H、G、HG 是实验标签，不是正式配置名。生产默认路径不启用实验行为。用独立物化源和构建摘要隔离，或用显式的验证专用选择并从实际 DUT 回读；禁止通过目录名推测模式、在运行中切换、沿用旧库摘要、绕过执行收据或改写历史评分规则。保存源、差异、库、双槽制品、输入、数值 oracle 和运行身份。
- 使用 [V0](../../../hardware/coral_nexus/kernels/library/cu/cu_fused3_widen_n3.S)、[V1](../../../hardware/coral_nexus/kernels/library/cu/cu_fused3_combined_n3.S) 和 T038 的 `rvv_fadd_4096`。同一项程序在不同硬件上保持两个槽的 ELF、控制、输入、次序、Frame、flags 和工作量不变。V0/V1 为三个不同的 16×16×32 块，24,576 个有效 MAC，768 个 BF16 输出，共 1,536 B。4K 每 Context 验完 4,096 个元素，不以吞吐总和掩盖某个 Context 退化。

## 3. 调度和配置边界

[Scheduler](../../../hardware/coral_nexus/rtl/scalar/Scheduler.scala) 先逐 Context 判队首资格，选中后 Dispatch 才接受程序序前缀。F 在仲裁前记录真实队首、分代、下一条序号和各门；保留队首等待原因和原始并存条件。按同一 DUT 采样沿连接 C041、RVV 服务和 W4。`WAIT_ENGINE_QUEUE` 是合并原因，须区分配置在途、暂存 flags、有序阻塞、LSU、RVV 容量、其他执行单元、fence 和 helper。每个主窗按互斥组合求和必须等于实测总数。不能从指令名、距离上次 vset 的拍数或选中一路的工作态推算两个 Context 的门。

H 首先检查退休边界。有序例外只考虑当前代、无异常、本拍确定退休且已满足依赖的项，其他项和其他 Context 继续按原规则。若选配置，须区分 vset/mset、C 类 CSR 和真正的工作态有效性；若选 flags，须保留未消费项、CSR 读取及 FRM 依赖。Scheduler 和 Dispatch 使用一致的资格，不越过前缀、配置类、trap、取消、复用、模式与访存检查。前端已经有值不代表提交成功，不为测得收益而开放无回滚保证的推测执行。

## 4. LSU、向量桥和异常协议

[单槽桥](../../../hardware/coral_nexus/rtl/memory/vec_dbus_bridge.sv)按完整 owner、地址和方向处理 held DBus；[W4](../../../hardware/coral_nexus/rtl/memory/lsu_mslot.sv)负责逐字节映射、bank 保留、完成和释放。[T037 异 bank 的双向阻塞](T011.md#t037-生产向量桥与供数诊断)已经验收，不重做它来证明单槽限制。G 只追问 V0 的实际等待是否推迟 Y ACK。

优先消去已成功读的多余交接拍：W4 真正交付、数据和身份齐全时才能提早给 Core ready，Core 在下一拍取数。若选择在 W4 内部消去空转，则必须等最后一组真实释放并保留取消优先级。保持一次发起一次终态、未发不得新发、已发多段必须排空。错 owner、hold、故障、隔离、取消和写操作不得误报读成功。若改变原 `B_RESP` 或固定发布间隔，必须有独立可识别的新时序证据；旧 [T037 账本](../../../hardware/coral_nexus/verification/checkers/rvv_supply_check.py) 不得因此接受提前一拍的旧记录。

## 5. 窗口、配对与比较

1. 每个硬件格跑 V0、V1、4K 单、4K 双。冷热分列，热窗在同会话完成预热，以实际驻留、代次和 epoch 为准；每格每温度各一对新 normal/passive、各自独立会话。无统计显著性或正式候选中位数主张。
2. 从首个成功接纳的 `TASK_COMMIT` 到全部必需 Y 字节最后一个成功 L2 写 `MEM_RSP`，两端计入；另报起始排队和收尾。拒绝回滚提交、错误代、错请求、漏字节和非成功回包。不得用 `TASK_COMMIT_FINAL`、`task_ret`、`TERMINAL_ACK` 或最后 MAC 代替。对齐的是 DUT 上升沿，不是 Group cycle。
3. 每个会话验完整输出、每个 owner 的 flags、退休、终态和未闭合事务。对内 normal/passive 逐项相同；跨硬件按 Context 比程序序、结果和有效工作，不要求退休时刻相同。热窗不借用冷窗供数；仅支持单代的旧账本不得重标热窗。保存原始记录、反汇编及按首个实测沿绘制的 Perfetto。
4. 报出 `H−R`、`G−R`、`HG−R`、`HG−H−G+R`，负数表示缩短或负交互项。另列每个 Context 的最末 ACK。门、桥和 bank 的累计拍可能重合，不能相加当作节省；就算某条局部路径确实提前，末 ACK 没变也记零收益。

## 6. 成本和性能边界

报告新比较器、控制扇出、寄存器和潜在长组合路径。关心同一时钟假设下的 DUT 拍差；不把 RTL 仿真当成频率、功耗、面积或硅上吞吐结论。任何回退须保留，不按事后最快片段重选样本。队列积压并不证明第三个 FALU 有可做的工作。

## 7. 物理掩码与峰值补证

原 N=1 记录只有数量，继续按缺件处理。用新库按真实 PE 接受握手取得 `maskIn`、block、strip、模式、父指令和完整身份，核对旧计数与新掩码，等 popcount 错位必须能检出。独立于旧 v1 和正式 v2，不能替旧会话追补数据。

按[峰值读端](../../../hardware/coral_nexus/verification/checkers/cu_gate_peak_v2.py)和[有效工作合同](../../../hardware/coral_nexus/verification/contracts/cu_perf_work_v2.py)验证真实全 TN 微核。每个目标模式逐台跑，非零实例须由真实对端先占住所有低编号实例；检查完整退休、至少两个相邻父 MAC、四组 strip、掩码、偏斜、flags、结果和持有期。未达到规定的整个稳态区间速率就记录未达；实例不可达、缺同库身份或缺 mask 就保留缺口。不能拿合成 P1、局部台架、密集负载中的最快段或理论值代签。校准专用程序与硬件比较样例分开。

## 8. 验证与停止条件

- 做新的功能 RTL 前冻结局部命题。按 LeanHardware 流程从实际源或生成 RTL 提取相关逻辑，记录假设、来源、冷重建、内核复查、依赖和反例。局部组合、协议模型及实跑互补，不声称证明整 Tile 时序。
- 覆盖配置同拍/后拍、多个未清配置、flags、CSR、trap、同拍取消与跨代、错误回包、背压、连续不同读、分段读写和双 Context。每一条放宽的门要有可杀死错误放宽实现的负例。原件、观测协议和身份也要验证缺件与替换。
- 结果错误为 `FAIL`，证据缺失或超时为 `INCOMPLETE`，输入非法单列。任何不闭合的格子禁止计收益。保留失败尝试、原始证据和断网只读复算入口。

## 9. 交接

维持 [T043 的 D 阻塞](T011.md#t043-d-专项评审与阻塞条件)。诊断优化不等于可交付的加强版 RVV，不能独立产生服务预算或批准新目标；无独立登记不进入 T044–T046，不评 E3，不改变 T011/T013 签收状态。

### T043-F：谁挡住了队首

**通过：原版参考组 R，未改变发射行为。** 在两个 Context 仲裁前保留真实的六类单元门、RVV 有序门和 helper hold。`CN_RVV_WAIT_RUN` 与 `CN_RVV_SUPPLY_RUN` 取同一个本次运行标识，只在原版多实例 N=3 的被动会话中采集。每拍记录两路未筛选队首，并把配置、暂存 flags 与仲裁后的真实发射、退休和计数器对齐。这里的 `ordered.cfg` 是队首只被配置门挡住，不是因果上可回收的拍数。

| 程序       | 冷主窗 | 热主窗 | 冷窗仅配置 | 配置与 flags | 仅 flags | helper |
| ---------- | -----: | -----: | ---------: | -----------: | -------: | -----: |
| V0         | 14,144 | 11,900 |      6,117 |           43 |      112 |    195 |
| V1         | 15,665 | 12,355 |      7,085 |           43 |      112 |    214 |
| 4K 单      | 40,664 | 40,279 |     29,163 |          510 |        0 |      0 |
| 4K 双 ctx0 | 48,582 | 48,141 |     35,503 |          509 |        1 |     27 |
| 4K 双 ctx1 |   同上 |   同上 |     35,539 |          511 |        0 |     32 |

主窗为整次工作，后四列为各 owner 从接纳至末 ACK 的 `WAIT_ENGINE_QUEUE` 互斥分解，不能把两行相加。双跑只预热 A 槽一次，热窗是 ctx0 第 1 代与 ctx1 第 0 代。四项程序的冷热样本都没有 RVV 队列满或 bank 冲突导致的计数。`WAIT_DEST` 等其他原因未计入该分解。

- V0 仅配置的 6,117 拍中，2,028 拍同 Context 的桥也有在途事务。`vfmax.vv` 等了 2,962 拍，其中与该 Context 配置退休同拍的只有 96 拍。4K 单的 `vsll.vi` 仅配置等待 21,449 拍，其中与配置退休同拍 511 拍。H 先检验这一小段退休边界，绝不能把其余等待当成已经提交。
- V0 有 289 笔读、144 笔写。从 DBus 提供到 Core ready 的半开区间分别累计 3,066 和 1,296 拍，读侧 176 拍 bank 未选中，不能当作 bank 冲突。冷窗最后一条 Y store 在 14,182 拍写入，14,188 拍桥 ready；对应出站 MOVE 在 14,640 拍从 Frame 读到末段末字，14,650 拍 L2 确认可见，14,652 拍才传回本地。G 以实际交付为准，不直接累加 289 个读返回交接拍。
- 原库和新观测库的八组 `window`、退休、C041 issue、RVV 服务和逐 uop 流逐字节相同。W1/远端报文去掉会话摘要后相同。4K 的旧 T040 `services.json` 尚无空 `reservations` 字段，仅在对照时单列这一处差异。16 个会话均成功；每个新样本的 normal/passive 也分别配对。

#### 参考组复算

从[原始根](../../../out/coral_nexus/T043F/waits-lP6yp9/)读取 [V0 冷窗归因](../../../out/coral_nexus/T043F/waits-lP6yp9/runs/V0-cold-1/report.json)、[独立写回切点](../../../out/coral_nexus/T043F/waits-lP6yp9/audits/time-V0-cold-2.json)、[Perfetto](../../../out/coral_nexus/T043F/waits-lP6yp9/derived/V0-cold/measured.perfetto.json) 和 [ELF 反汇编](../../../out/coral_nexus/T043F/waits-lP6yp9/derived/cu_fused3_widen_n3/A.disasm.txt)。[入口](../../../hardware/coral_nexus/verification/checkers/test_rvv_diagnostics.py)用 `--case V0|V1|single|dual --temperature cold|warm --builds <libs> --packages <packages>`；先 `--describe`，再给 `--inputs-sha256` 和全新 `--out`。同参数加 `--replay` 只读复评。运行库须配套当时的源树。

[LeanHardware 冷复查](../../../out/coral_nexus/T043F/waits-lP6yp9/formal/ok/cold/result.json)覆盖 C2 两个分区共用的有序门和计数条件组合投影；丢配置、丢 helper 的变异均被拒。不是完整 ROB 或整机时序证明。W2、W3、W7 定向分别 11、9、239 项通过；W3 六个 RTL 变异及串行访存反例命中。另用 `cs1_c2` 真库跑 [add_tail](../../../out/coral_nexus/T043F/waits-lP6yp9/compat/run/add_tail/report.json) 通过。八份主 trace 共 241,643 个点，SQL 核对原始沿无偏移、无导入损失。

[收据](../../../out/coral_nexus/T043F/waits-lP6yp9/receipt.json) SHA-256 `45ae85d5089348841c5bea8422205339f2bd1539049ddb64903041dc76688bf8`；归档 `~/.local/share/coral-nexus/archives/T043F/waits-lP6yp9-1.tar.gz`，SHA-256 `27a5e3399afd512790a0249e15b4fffc4586aac27f82c969f92a1e035e1a8b01`。空目录解包后运行 `bash out/coral_nexus/T043F/waits-lP6yp9/archive.sh replay`。断网只读复算及恢复后复算一致，17 项缺件、11 项原始流改写和 7 项真库非法开流均被拒。

### T043-H：退休边界与实际交付

**诊断通过，不建议默认开启。** 相同 `cu_c2_n3` 库、双槽 ELF、输入和程序，R 不选实验，H 在首个 drive 前显式选择。各跑 8 对 normal/passive，共 32 个会话。R 的窗口、退休、C041 发射、RVV 服务和 FALU uop 原件与 F 的八组摘要相同。H 和同库 R 按 Context、代次比齐程序序全部 16 个退休字、分账 flags、有效工作和完整输出，比较以下含首末沿的交付窗。

| 程序  | H 冷窗 | 冷 H−R | H 热窗 | 热 H−R | 每窗实际提前放行的队首 |
| ----- | -----: | -----: | -----: | -----: | ---------------------: |
| V0    | 14,144 |      0 | 11,900 |      0 |                     96 |
| V1    | 15,657 |     −8 | 12,347 |     −8 |                     96 |
| 4K 单 | 40,152 |   −512 | 39,767 |   −512 |                    512 |
| 4K 双 | 48,574 |     −8 | 48,142 |     +1 |                 各 512 |

- **V0 提前发射没有提前交付。** 冷窗仅配置等待从 6,117 降至 6,021 拍。[首条 `vfmax.vv`](../../../out/coral_nexus/T043H/retire-xVQtf2/audits/critical-1.json)（ctx0，序号 1462）从 9599 提至 `vsetivli` 退休沿 9598；两个 uop 在 9602 遇到 ROB 源 RAW。两组都在 9603 被后端接收、9604 进入 FALU。冷、热两组 FALU 流分别逐字节相同；Y 末 ACK 分别为 14650、27021。V0、V1 仍没有 ReLU 与后块 MAC 的共同拍。
- **4K 双热窗反而多一拍。** 预热使测量组首接纳从 42269 提至 41757，末 ACK 从 90409 提至 89898。后者提前了 511 拍，却少于起点提前的 512 拍。ctx0/1 各自的交付窗也都多一拍。每侧桥上读写累计仍为 10,240 和 4,608 拍；发射至首次 DBus 提供的逐笔时差总和上升，不能把并存的等待相加当作收益。下一步 G 单独检验读返回交接。

#### H 的边界与复核

[ROB](../../../hardware/coral_nexus/patches/w2/1401-cu-config-retire.patch)只对本代唯一、已暂存且有效的普通 vset 预测本拍退休。前面有未完成项、同拍才到配置、零 VL、trap、取消或复用时不开放。[Scheduler 和 Dispatch](../../../hardware/coral_nexus/patches/w2/1402-cu-ordered-issue.patch)共用算术分类，不解除暂存 flags、FRM、CSR、访存、矩阵或容量限制。每条后续 lane 都重判资格；选中的 Dispatch 才检查该 Context 工作态有效，不能拿一路工作态决定仲裁。新增 16 项扫描、8 路前缀和身份比较、重复译码与高扇出准许线；没有新增架构状态或算力，未测频率和面积。

- [LeanHardware 冷重放](../../../out/coral_nexus/T043H/retire-xVQtf2/formal/ok/cold/result.json)仅证明公共准许和队首有序门的 128 组组合输入，忽略否决和丢算术限定的变异均失败。[两分区 SAT](../../../out/coral_nexus/T043H/retire-xVQtf2/producer.py)另以任意拍前寄存器及 FIFO 输出验证预测蕴含实际退休、代次和载荷相符；[全指令字 SAT](../../../out/coral_nexus/T043H/retire-xVQtf2/decoder.py)核两队首、四个 lane 的分类一致、限定条件及工作态门。两项均有反例对照，不是完整 ISA 或整机时序证明。
- [真实 Chisel 台架](../../../out/coral_nexus/T043H/retire-xVQtf2/w2/a/) 4 个正例；忽略更老项、后续 lane 借用队首资格、漏工作态有效分别命中断言。早期裸露全部调试端口的测试在编译时超时；缩小测试顶层端口，保留两份完整 ROB 和验证断言，未放宽超时。`sources verify` 235 项，注册 W2/W3/W7 定向 11/9/271 项通过。`cs1_c2` 的 [add_tail](../../../out/coral_nexus/T043H/retire-xVQtf2/compat/run/add_tail/report.json) 输出、flags 及 200 点时间线与 F 一致。
- [入口](../../../hardware/coral_nexus/verification/checkers/test_rvv_diagnostics.py)沿用 F 参数，增加 `--trial H`，默认 R。会话只允许在首个驱动前设置一次，读取 DUT 实际选择。R 用 `cn_probe_rvv_wait/v1`，H 用 v2，分列释放资格、队首放宽、真实接受，缺字段不补零。[V0 时间线](../../../out/coral_nexus/T043H/retire-xVQtf2/derived/V0-cold/measured.perfetto.json) · [反汇编](../../../out/coral_nexus/T043H/retire-xVQtf2/derived/cu_fused3_widen_n3/A.disasm.txt) · [完整交付窗](../../../out/coral_nexus/T043H/retire-xVQtf2/runs/)。8 份 H 时间线共 245,638 个点，SQL 核对实测沿和导入损失。

[收据](../../../out/coral_nexus/T043H/retire-xVQtf2/receipt.json) SHA-256 `504247c1790d76532efd2d25d86c4debd6b76ff7cdf114628e8a988aaeecdd4a`。归档 `~/.local/share/coral-nexus/archives/T043H/retire-xVQtf2-1.tar.gz`，SHA-256 `2ec3856d82c1d2bb77eafec6132d3dc890bf817104586ea4c7f4ab7a5e3c5114`。空目录解包后从解包根执行 `bash out/coral_nexus/T043H/retire-xVQtf2/archive.sh replay`。断网只读复算和恢复后复算一致，71 项缺件被拒，20 项重算摘要的原始流变异分别为 18 个 `FAIL`、2 个 `INCOMPLETE`。复算不重编 RTL、不替代 Lean 冷复核，不授权 D 或候选测量。

### T043-G：最后一次读释放与交付

**诊断通过。优先保留 G 作为组合实验的单因素对照。** [W4 LSU](../../../hardware/coral_nexus/rtl/memory/lsu_mslot.sv)在最后一个 bank compound 收到真实释放确认、所需字节齐全、窗口身份有效且没有已记录或同拍取消时，把读结果写入原响应寄存器。省的是回到 `V_ACQ` 检查空 cursor 的一拍，不是把 Core `ready` 组合接到 SRAM。写入、缺字节、隔离和故障沿用原路径；不扩槽，不改变 `B_RESP`、FALU 或程序。

| 程序  | G 冷窗 | 冷 G−R | G 热窗 | 热 G−R | 每窗早发布读数 |
| ----- | -----: | -----: | -----: | -----: | -------------: |
| V0    | 13,897 |   −247 | 11,653 |   −247 |            289 |
| V1    | 15,418 |   −247 | 12,108 |   −247 |            289 |
| 4K 单 | 39,640 | −1,024 | 39,255 | −1,024 |          1,024 |
| 4K 双 | 46,537 | −2,045 | 46,095 | −2,046 |       各 1,024 |

- [V0 冷窗](../../../out/coral_nexus/T043G/handoff-xJJJwO/audits/critical-1.json)首读释放沿为 3543，G 在 3544 提供并交付 W4 响应，3545 Core ready，3546 采到完整 32 B，3551 退休。R 的 W4 响应在 3545 才交付。289 笔各省一拍，但从发往 W4 到 bank 首次接纳的时差合计增加 39 拍。最后一次 Y 写入 Frame 从 14182 提至 13935，再到 L2 可见都用 468 拍，实际末 ACK 从 14650 提至 14403。不能把阶段差值直接加成主窗收益。
- 4K 双跑两个 Context 的自身窗口冷态分别缩短 2,042 和 2,045 拍，热态均缩短 2,046 拍。热态预热也变快，已扣除起点偏移。V0、V1 仍无 ReLU 与后块 MAC 的交集，不作为 D 证据。

#### G 的边界与复核

[诊断入口](../../../hardware/coral_nexus/verification/checkers/test_rvv_diagnostics.py)选 `--trial G`，首拍前读回原版 N3 实际 W4 输入，H 关闭。`cn_probe_rvv_supply/v2` 增加发布位图和实际 DBus 下一拍数据，R/H 仍用 v1。读写首次响应严格区分释放后 1 或 2 拍，不从轨迹猜模式。两种模式各 8 对 normal/passive 共 32 个会话；只按真实接纳到最后必需字节 L2 写确认计时。每个 owner、每一代核完全部退休字、flags 和输出。

- [原生短窗反例](../../../out/coral_nexus/T043G/handoff-xJJJwO/audits/prefix-1.json)：在 3545 停采，两份 sidecar 均无成功 trailer；3546 采完数据才闭合。另起会话在同一笔读回压 5 拍，首次提供不变，交付后在 3551 采到相同数据。三个短窗都不参与收益计算。
- [W4 真实台架](../../../out/coral_nexus/T043G/handoff-xJJJwO/gates/w4-1/pytest/c048vec0/evidence/green-c2-tb_vec_dbus_bridge.log) 2,981 项检查，12 个 RTL 变异均编译成功并触发预期错误。包含释放同拍与先前一次性取消、连续不同读、分段读写、旧代、缺字节及真实占用与回压。`sources verify` 235 项，注册 W2/W3/W4/W7 定向 11/9/17/303 项通过；`cs1_c2` 的 `add_tail` 对照通过。
- [末读资格](../../../out/coral_nexus/T043G/handoff-xJJJwO/formal/ok/cold/result.json)与[原桥 ready 比较器](../../../out/coral_nexus/T043G/handoff-xJJJwO/formal/bridge/cold/result.json)分别经 LeanHardware 固定目标冷复核，漏同拍取消或漏掩码均被推翻。另做[一步 SAT](../../../out/coral_nexus/T043G/handoff-xJJJwO/formal/guard.log)比较真实末段分支、载荷、复位和受阻保持，翻转读数据一位得到反例。单槽守恒是独立协议定理，不是整机时序证明。新增路径为释放、游标、掩码、代次和取消到原寄存器写使能，未测频率或面积。
- [V0 Perfetto](../../../out/coral_nexus/T043G/handoff-xJJJwO/derived/V0-cold/measured.perfetto.json) · [双跑热窗](../../../out/coral_nexus/T043G/handoff-xJJJwO/derived/dual-warm/measured.perfetto.json) · [反汇编](../../../out/coral_nexus/T043G/handoff-xJJJwO/derived/cu_fused3_widen_n3/A.disasm.txt) · [证据根](../../../out/coral_nexus/T043G/handoff-xJJJwO/)。8 份 G 时间线共 268,205 个点。

[收据](../../../out/coral_nexus/T043G/handoff-xJJJwO/receipt.json) SHA-256 `2baa1a3f6f1cccab3e423598c768c8cfc0411b8d6c5d3c9e83481e4cfa7cfda8`。归档 `~/.local/share/coral-nexus/archives/T043G/handoff-xJJJwO-1.tar.gz`，SHA-256 `84e7927c63edd613983fcfa054b73c814f22ae3599e1e4c407fad4fc345b809c`。空目录解包后从解包根执行 `bash out/coral_nexus/T043G/handoff-xJJJwO/archive.sh replay`。断网只读复算和恢复后复算均逐字节一致；91 项缺件、28 项重算摘要的原始流变异均被拒。另有 6 项跨模式冒用被拒。不回填正式阈值，下一步只做 I 的联合诊断。

### T043-I：同库联合实验与路线复审

**诊断通过。优先保留 G；不默认开启 H，不据此扩 FALU。** G 在 8 个主窗都提前交付。加上 H，V0 不再缩短，4K 单跑继续省 512 拍，双跑热窗反而多 1 拍。这里只比较同一时钟假设的 DUT 拍数，每格每温度一对 normal/passive，不是获批的性能批次。

[四组比较](../../../out/coral_nexus/T043I/coupled-DfqM3S/audits/interaction-1.json)按最早接纳的 `TASK_COMMIT` 至所有 Y 的最后一个成功 L2 `MEM_RSP`，含两端。负数表示缩短，交互项为 `HG−H−G+R`，正数表示少省。每个 Context 分列绝对 ACK、相对首接纳的 ACK 和自身跨度。HG 冷态均排队 6 拍，热态按表中程序顺序排 21、22、22、21 拍；末 ACK 后到最后一个 W1 `RETIRE`，融合 19 拍，4K 18 拍。排队与收尾都不计入主窗。

| 程序  | 窗口 |      R |  H−R |    G−R |     HG |   HG−R | 交互项 |
| ----- | ---- | -----: | ---: | -----: | -----: | -----: | -----: |
| V0    | 冷   | 14,144 |    0 |   −247 | 13,897 |   −247 |      0 |
| V0    | 热   | 11,900 |    0 |   −247 | 11,653 |   −247 |      0 |
| V1    | 冷   | 15,665 |   −8 |   −247 | 15,410 |   −255 |      0 |
| V1    | 热   | 12,355 |   −8 |   −247 | 12,100 |   −255 |      0 |
| 4K 单 | 冷   | 40,664 | −512 | −1,024 | 39,128 | −1,536 |      0 |
| 4K 单 | 热   | 40,279 | −512 | −1,024 | 38,743 | −1,536 |      0 |
| 4K 双 | 冷   | 48,582 |   −8 | −2,045 | 46,533 | −2,049 |     +4 |
| 4K 双 | 热   | 48,141 |   +1 | −2,046 | 46,096 | −2,045 |      0 |

- [V0 首条 ReLU](../../../out/coral_nexus/T043I/coupled-DfqM3S/audits/critical-1.json)（冷，序号 1462）：G → HG 的 Core 接受从 9447 提至 9446；HG 在 9450 的两个 uop 都等 ROB 数据，两组均在 9451 派发、9452 被 FALU 接受。HG 的队首仅配置等待少 96 拍，派发端 FALU 的写后读（RAW）依赖等待多 96 拍。两组冷热各自的 FALU 原始流相同，冷态末 ACK 都在 14403。V1 比 G 另省 8 拍，但两个融合程序都没有 ReLU 与后块 MAC 的共同拍。
- [双跑末写逐包比较](../../../out/coral_nexus/T043I/coupled-DfqM3S/audits/tail-1.json)：HG 冷态 ctx0/1 的末 ACK 为 46941 / 47159，热态为 86797 / 86828。相对 G，冷态两边自身跨度都少 4 拍；ctx1 的末次 Y 本地写早 8 拍，等到首个外发请求却多 4 拍。热态两边自身跨度各多 1 拍；ctx1 的本地写相对接纳沿不变，首个请求晚 1 拍，128 个分段的成功回包也各晚 1 拍。热态的绝对 ACK 反而更早，因为 HG 的预热让测量起点早了 512 拍。不能把这 128 个差值相加。
- **D 仍阻塞。** [逐拍服务复核](../../../out/coral_nexus/T043I/coupled-DfqM3S/pressure.py)按实际分代连接 DP 推入、RS 出队、执行、结果 FIFO、授权和退休。32 个主窗共 58,368 个 uop，27,648 个双发拍均是同一父指令。每窗 RS 峰值 2，三路推入为 0；两个可见队首在保持前缀条件下可重排多发的拍数为 0。入队→发射→返回→授权间隔为 1 / 4 / 1 拍，结果 FIFO 各峰值 1。融合每窗 192 个比较和 384 个转换。没有证据证明第三项已就绪，也不能推断单元内部余量或 VRF 写带宽。HG 同时开启两开关，但主窗没有配置释放与末读早发布同拍的样本，不声称已覆盖该并发情形。

#### I 的复核边界

[实验入口](../../../hardware/coral_nexus/verification/checkers/test_rvv_diagnostics.py)新增 `--trial HG`。首个 drive 或 tick 前一次选择，从 Core 和 W4 实际消费者读回；两条 v2 流都须带 `HG`。R/H/G 保留旧流规则，24 个主窗都复现。两个方向的 [transport-only 互斥](../../../out/coral_nexus/T043I/coupled-DfqM3S/audits/mutex-1.json)均生效，包括先选实验再尝试开启传输保护。旧 G 库拒绝请求 3，新库读回 3；二次选择均被拒。未改功能 RTL、编译器、程序或 FALU 组织。H 的退休前缀扇出和 G 的字节覆盖比较路径仍需时序评估，不推导频率或 PPA。

从解包根复算，索引内路径相对索引目录。复评重新打开两槽、重建工作负载、核验原始成对记录、逐 Context 每代全部 16 个退休字、flags、数值和工作量。拒绝混用会话、共用原始文件、漏格或只报最快一次。

```bash
E=out/coral_nexus/T043I/coupled-DfqM3S
PYTHONPATH="$PWD:$PWD/hardware/coral_nexus/verification/oracle" \
  conda run -n elenor-validator python -m hardware.coral_nexus.verification.checkers.test_rvv_diagnostics \
    --compare "$E/controls.json" \
    --inputs-sha256 02f7157c88142421d644d7677a8ef719724c265e9fe0f37eda3baf9db2c81839
```

- [有序门](../../../out/coral_nexus/T043I/coupled-DfqM3S/formal/ordered/cold/result.json)、[末读发布](../../../out/coral_nexus/T043I/coupled-DfqM3S/formal/ok/cold/result.json)、[桥 ready](../../../out/coral_nexus/T043I/coupled-DfqM3S/formal/bridge/cold/result.json)复用独立冻结的 LeanHardware 目标，实际源及展开物复核后冷重放通过，4 项错误放宽均被拒。两 ROB 分区、全指令字和 W4 响应保持另做 SAT 及反例，不作为整 Tile 时序证明。构建命中缓存未留下中间 RTL，已在同一物化树同时请求库和 [Core 展开物](../../../out/coral_nexus/T043I/coupled-DfqM3S/emission.sha256)，库字节不变。
- `sources verify` 235 项，W2/W3/W4/W7 定向 11/9/17/352 项，传输 ABI 60 项。首轮 W7 的 5 个失败暴露比较器对固定代次的依赖；沿用非零代次和末 ACK 改由另一侧决定的用例，改成按实际 owner 对账后通过。W4 2,981 项检查和 12 个变异；[旧 add_tail](../../../out/coral_nexus/T043I/coupled-DfqM3S/audits/smoke-1.json)输出、flags、时间线不变。
- [双跑热窗](../../../out/coral_nexus/T043I/coupled-DfqM3S/derived/HG/dual-warm/measured.perfetto.json) · [V0 冷窗](../../../out/coral_nexus/T043I/coupled-DfqM3S/derived/HG/V0-cold/measured.perfetto.json) · [融合反汇编](../../../out/coral_nexus/T043I/coupled-DfqM3S/derived/cu_fused3_widen_n3/A.disasm.txt) · [4K 反汇编](../../../out/coral_nexus/T043I/coupled-DfqM3S/derived/rvv_fadd_4096/A.disasm.txt)。32 份 Perfetto 共 1,051,612 个点，SQL 逐点核对 DUT 沿、总数与导入损失。

[收据](../../../out/coral_nexus/T043I/coupled-DfqM3S/receipt.json) SHA-256 `0539b2a5450eceee50ca2be87147f0951d95a84420136a37208f180e5d75188a`。归档 `~/.local/share/coral-nexus/archives/T043I/coupled-DfqM3S-1.tar.gz`，SHA-256 `e8fb95926cc9c830ff4cb22dea138cfa9795a54759f33ae9c7314c5f585c9ffe`。空目录解包后从解包根执行 `bash out/coral_nexus/T043I/coupled-DfqM3S/archive.sh replay`。断网只读复算和恢复后复算均逐字节一致；143 项缺件、38 项重算摘要的原始流变异均被拒。另有 24 项跨试验冒用被拒。复算不重建 RTL，不以此重签历史样本。下一步单独补 N=1 真实掩码。

### T043-N：单实例物理掩码

**一台 VME 的四个 PE 象限不是四个实例。** 旧 `cn_cu_edges/v1` 仍只给 N=1 的每条 strip 计数。新[观测口](../../../hardware/coral_nexus/rtl/top/cu_probe_inc.svh)在相同 P1 采样点读 `maskIn`，仅接受 `valid && ready`、未 flush、对应 Context 未取消的 BF16 工作。[原生写端](../../../hardware/coral_nexus/sim/cabi/cn_cu_probe.inc)只在 N=1 的两种执行库导出 `bp_cu_n1_pe_open_v1`。请求必须紧随本会话的 v1 打开、早于首个 drive/tick；两流共用运行身份和上限，分别计费，任一截断、溢出或写失败都不能用于验收。

[复评器](../../../hardware/coral_nexus/verification/checkers/cu_n1_pe_check.py)按拍合并两流。每个矩阵父指令从装载文本和退休重建；E2 接受后下一拍必须在**同 lane、同完整 tag**上完成模式检查。每个 strip 还要对上真实租约、Frame 代次、程序 epoch、W6 事件代次、AM bank 和 v1 计数。[第二种核法](../../../out/coral_nexus/T043N/mask-TNjQYe/timeline.py)逐字节枚举矩阵的行、列和 K，复算四个象限的使能和偏斜，并从 W1 的成功接纳重建至最后一个 Y 字节的 L2 写 ACK。

[短尾双次热窗](../../../out/coral_nexus/T043N/mask-TNjQYe/runs/short_tail-B_batch-warm/report.json)最能区分误计。`12×11×5` 每次 660 个 MAC；四个象限分别是 320、120、160、60。第 0 代只预热，后两代在 2421–5067 拍合计 1,320 个有效 MAC。两种实测掩码 `3333333333333333` 和 `0000033300000333` 各出现 60 次，每次分别对应 16 和 6 个 MAC。把低半字移到高半字，置位数不变，旧计数看不出，坐标检查会拒绝。

对 [T040 和 T041 原 B 的 22 个冷热行](../../../out/coral_nexus/T043N/mask-TNjQYe/contract.json)各跑一对新 normal/passive。两路输出、退休、flags 和窗口一致。3,314,005 个观测拍中，排除预热后有 20,734 条 MAC 父指令、331,624 个有效 strip、10,604,408 个有效 MAC。每个长 K 行完整工作量为 1,048,576，预先指定的块 4–11 为 524,288。消融串行与预取各自的共同拍仍为 0 和 512。只核对各行，不把跨运行合计当吞吐。

[历史对账](../../../out/coral_nexus/T043N/mask-TNjQYe/timeline.py#L72-L100)只在比较时还原运行身份和请求摘要，新采的 v1 拍流与原记录逐字节相符。T040 旧 `services.json` 尚无持有者快照，先独立核验新快照，再与旧字段比字节；不从旧流补造掩码，不把新观测带进原 T042 的候选读端。**峰值未测，利用率不判，D 仍阻塞。**

#### N 的复核与边界

- [观测接受式](../../../out/coral_nexus/T043N/mask-TNjQYe/formal/ok/cold/result.json)从实际探针提取，单个使能位的固定目标经 LeanHardware 冷重放及公理审计通过。另用 [SAT](../../../out/coral_nexus/T043N/mask-TNjQYe/formal/wide.log) 核对 64 位掩码、按 tag 选取消位和 lane 计数；两类各 3 个错误变体均被否。命题不覆盖整 Tile 时序，也不保证上游始终有工作。
- [原生入口](../../../out/coral_nexus/T043N/mask-TNjQYe/audits/intake.json)验证首驱动后启用、跨运行、重复打开、预算边界、单侧溢出和写失败。两种 N=3 执行库和旧 `cs1_c2` 均不导出新入口。N=3 的 V0、R5 短尾和 [add_tail](../../../out/coral_nexus/T043N/mask-TNjQYe/audits/smoke-1.json) 实跑对照通过。`sources verify` 235 项，W7、W2、W3、W5、contracts、CU 定向分别 866、11、2、34、142、23 项，无跳过；W3 两个 RTL 台架分别 3,355 和 89 项检查，共 5 个变异命中指定断言。
- [原始证据反例](../../../out/coral_nexus/T043N/mask-TNjQYe/audits/negatives.json)为 38 项 `FAIL`、9 项 `INCOMPLETE`、2 项 `input_error`。例如删去 seed 的 E2 却留下模式是矛盾，删去该 seed 的模式则使已退休父指令缺证。[另 12 项边界对照](../../../out/coral_nexus/T043N/mask-TNjQYe/audits/exclusions.json)拒绝旧身份、冒充正式 v2、错温度、错输入和未校准计量。
- [短尾热窗 Perfetto](../../../out/coral_nexus/T043N/mask-TNjQYe/derived/short_tail-B_batch-warm/measured.perfetto.json) · [长 K 双 Context](../../../out/coral_nexus/T043N/mask-TNjQYe/derived/dense_steady-B_dual_grouped-warm/measured.perfetto.json) · [短尾反汇编](../../../out/coral_nexus/T043N/mask-TNjQYe/derived/cu_short_tail_n1_v3/A.disasm.txt) · [预取反汇编](../../../out/coral_nexus/T043N/mask-TNjQYe/derived/cu_dense_buffered_n1/A.disasm.txt)。22 份 N=1 时间线共 430,764 个点，SQL 核对 DUT 拍、strip 数、含预热的 MAC 总数与导入损失。

从根目录复评一对；输入摘要取自[独立锁定记录](../../../out/coral_nexus/T043N/mask-TNjQYe/gates/plan-short_tail-B_batch-warm.json)，不是新的测量批准。

```bash
E=out/coral_nexus/T043N/mask-TNjQYe
PYTHONPATH="$PWD:$PWD/hardware/coral_nexus/verification/oracle" \
  conda run -n elenor-validator python -m hardware.coral_nexus.verification.checkers.test_cu_n1_pe \
    --suite short_tail --row B_batch --temperature warm --replay \
    --builds "$E/libs" --packages "$E/packages" --out "$E/runs/short_tail-B_batch-warm" \
    --inputs-sha256 81800c109aeeac64c632821bcf80914a5f5cc6f8255719cab9a6bede529fc031
```

[收据](../../../out/coral_nexus/T043N/mask-TNjQYe/receipt.json) SHA-256 `99a0ea6a858dfc71ca8396faa00aaa0da53eaabc3fe8e0378a7221edf95ccd8d`。归档 `~/.local/share/coral-nexus/archives/T043N/mask-TNjQYe-1.tar.gz`，SHA-256 `5e835d5473d35db54e31119e6a06ef7c8c68fc358e5b25521444d0437fbf9f70`。空目录解包后从解包根执行 `bash out/coral_nexus/T043N/mask-TNjQYe/archive.sh replay`。断网只读复算和恢复后复算均逐字节一致；166 项缺件均指名拒绝，49 项原始证据反例复现。复算不重建 RTL，不重跑仿真或 Lean。

### T043-P：逐实例连续发起

**24 对都能复评，不等于 24 对都达到峰值。** [完整试验表](../../../out/coral_nexus/T043P/peak-P34iis/gates/replay.json)中，N=1 的 4 对、N=2 的 8 对和 N=3 的 9 对达到规定间隔。按同库、同模式要求每个编号均达到时，12 组有 9 组满足。另 3 组的缺口都在 N=3 实例 2。所有结果仅用于原版诊断；未批准峰值分母，未算候选利用率。

[采集前的约束](../../../out/coral_nexus/T043P/peak-P34iis/scope.txt)锁定每条链 4 个不同 K 步、满 TN=16。先验两槽 ELF 和 Loader 证明，再按 [PE 读端](../../../hardware/coral_nexus/verification/checkers/cu_peak_check.py)核对完整指令、E2 后同 lane 同 tag 的模式检查、实际授权、掩码、每象限偏斜和结清。N=1 另读同一次运行的物理掩码流。只计被测链，以首象限首条 strip 接受拍为发起点。若首次发起在 `t`，须三个间隔均为 4 拍，且 `[t+4,t+16)` 内实际 MAC 总数等于 12 倍标称值 `M×16×TK/4`。TM12 下方两象限各少两条 strip，单拍最大值不能作分母。

| 库和模式                                                                                      | 标称 MAC/拍 | N=3 实例 2 的四次实际发起  | 间隔（拍）   | 固定窗 MAC / 应有 |
| --------------------------------------------------------------------------------------------- | ----------: | -------------------------- | ------------ | ----------------: |
| [原库 TK2](../../../out/coral_nexus/T043P/peak-P34iis/audits/time-cu_peak_legacy_n3_i2.json)  |         128 | 12357, 12372, 12399, 12426 | 15 / 27 / 27 |        160 / 1536 |
| [R5 TK2](../../../out/coral_nexus/T043P/peak-P34iis/audits/time-cu_peak_tk2_n3_i2.json)       |         128 | 5103, 5118, 5145, 5172     | 15 / 27 / 27 |        160 / 1536 |
| [R5 TK1](../../../out/coral_nexus/T043P/peak-P34iis/audits/time-cu_peak_tk1_n3_i2.json)       |          64 | 4538, 4552, 4566, 4570     | 14 / 14 / 4  |         128 / 768 |
| [R5 TM12/TK1](../../../out/coral_nexus/T043P/peak-P34iis/audits/time-cu_peak_tm12_n3_i2.json) |          48 | 4013, 4017, 4021, 4025     | 4 / 4 / 4    |         576 / 576 |

**长间隔在发射端已经存在。** [R5 TK2 的被测代码](../../../out/coral_nexus/T043P/peak-P34iis/derived/cu_peak_tk2_n3/B.disasm.txt#L63-L70)连续执行四组 selector / MAC，没有中插加载。四次 MAC 的 Core 发射与 E2 同拍，间隔 16、26、28 拍；发射至首条 strip 分别 7、6、7、6 拍。第一个 selector 等待段在 [5098–5109 拍](../../../out/coral_nexus/T043P/peak-P34iis/runs/cu_peak_tk2_n3_i2/pair/passive/probe/issue_raw.jsonl#L5153-L5164)，ctx1 队首有效但未接受。[逐拍分解](../../../out/coral_nexus/T043P/peak-P34iis/audits/gaps.json)也见 ctx0 向量请求和响应；仅凭同窗不能把缺口归因于 LSU、仲裁器或 PE 本身。TK1 末一个间隔为 4，不能裁掉前两个 14。

**持有不是同时计算。** 等本次所需的 `PROGRAM_READY` 全部到达后，按调度顺序放行 `TASK_COMMIT_FINAL`，不强置物理编号。实例 0 单跑；测 1 或 2 时，ctx0 必须先持有全部低编号实例，直到 ctx1 的最后一个有效 strip。以 [R5 TK2](../../../out/coral_nexus/T043P/peak-P34iis/runs/cu_peak_tk2_n3_i2/report.json) 为例，ctx0 持有 0、1 的区间是 4623–6770，ctx1 在 4633 获得 2，实际 MAC 占用 5103–5177 范围内的部分拍；ctx0 首次 MAC 在 5289。两侧最后一个 Y 写 ACK 分别在 7074、6177；从首个成功事务的 COMMIT 447 拍算，整批 6,628 拍，不能用 MAC 窗替代。24 对均未观测到多实例同拍 MAC；本实验不替代 T036 的功能并发见证。

#### P 的复核与边界

- [六库与字节身份](../../../out/coral_nexus/T043P/peak-P34iis/audits/inputs.json)：两种 N=2 库新建，N=1、3 的四库与 T043-N 同物化树、同构建收据。16 个程序的 [32 份反汇编](../../../out/coral_nexus/T043P/peak-P34iis/gates/recipe.json)按字比对，最长 3,992 B。旧版 N=1 只有 END、WAIT 之后的恒等后处理使用有界循环，不能拿来冒充正式 v2 直线校准。
- [独立复算](../../../out/coral_nexus/T043P/peak-P34iis/wires.py)按实际 L2 输入逐格重算，核对 36 个 owner 的 Y、flags 和所有远端写 ACK。被测链共 96 个父 MAC、1,440 条 strip、35,328 个有效 MAC；含对端共 58,880 个，不能跨会话相加当吞吐。多实例按链和行列核对 8,640 个 FP32 读出字，允许不同行预取交错；N=1 未导出此级数据。全部 24 对 normal/passive 的输出、flags、退休与窗口一致。
- [首轮试跑](../../../out/coral_nexus/T043P/peak-P34iis/rejected/pilot01/gates/)的 6 对均不计入。保留 TK1 非法寄存器组、超时、按抵达顺序误比读出，以及两个冷镜像装载错开导致低号实例已释放的记录。修正后另锁全批重采。[278 项程序约束反例](../../../out/coral_nexus/T043P/peak-P34iis/audits/bursts.json)针对已链接指令和证明字段，不是重跑 278 个程序。[68 项原始流、输入或报告反例](../../../out/coral_nexus/T043P/peak-P34iis/audits/challenge.json)分别为 42 项 `FAIL`、9 项 `INCOMPLETE`、17 项 `input_error`。同步改坏 D 读出、传输与写回的同一位，仍被独立累加器拒绝。[跨样本替换](../../../out/coral_nexus/T043P/peak-P34iis/audits/cross.json)和[历史隔离](../../../out/coral_nexus/T043P/peak-P34iis/audits/compat.json)另验。
- [最低空闲实例选择器](../../../out/coral_nexus/T043P/peak-P34iis/formal/phase/cold/result.json)用实际生产 RTL 经 LeanHardware 固定目标冷重放及公理审计，`PROVED` 仅限组合选择。另核[窗口算术](../../../out/coral_nexus/T043P/peak-P34iis/Peak.lean)，2 个选择器和 3 个算术变异均被拒；不是整机时序证明。`sources verify` 235 项，W2 / W3 / W5 / W7 / contracts / CU 定向分别 11 / 3 / 221 / 893 / 142 / 23 项通过，无跳过。W3 覆盖 N=1–4 的授予、路由和短尾父指令，15 个变异均命中指定断言；N=4 不测性能。
- [R5 TK2 未达时间线](../../../out/coral_nexus/T043P/peak-P34iis/derived/cu_peak_tk2_n3_i2/measured.perfetto.json) · [TM12 对照](../../../out/coral_nexus/T043P/peak-P34iis/derived/cu_peak_tm12_n3_i2/measured.perfetto.json) · [对端反汇编](../../../out/coral_nexus/T043P/peak-P34iis/derived/cu_peak_tk2_n3_pair/A.disasm.txt)。24 份 Perfetto 共 36,058 个点，SQL 复核时间戳、strip 数、有效 MAC 和导入损失；每微秒刻度表示一个 DUT 上升沿。

从仓库或解包根复评完整批次，不重新运行 DUT：

```bash
E=out/coral_nexus/T043P/peak-P34iis
PYTHONPATH="$PWD:$PWD/hardware/coral_nexus/verification/oracle" \
  conda run -n elenor-validator python -m hardware.coral_nexus.verification.checkers.cu_peak_run \
    --replay all --builds "$E/libs" --packages "$E/packages" --out "$E/runs" \
    --inputs "$E/gates/plan.json" --inputs-sha256 a560ceaebe4cfd3a109c9c9770be27f40cc208a3f6c8b1540d804de94f6f5f72
```

[收据](../../../out/coral_nexus/T043P/peak-P34iis/receipt.json) SHA-256 `c9c8a32a9b62a7947954991772e67ed7220935e8221e4978aba2787f82877edc`。归档 `~/.local/share/coral-nexus/archives/T043P/peak-P34iis-2.tar.gz`，SHA-256 `f3037b32461cced9796be2164f37a32f9cba03cfd720397027408e48beec0013`。空目录解包后从解包根执行 `bash out/coral_nexus/T043P/peak-P34iis/archive.sh replay`。断网只读复算和恢复后复算均逐字节一致；236 项缺件均指名拒绝，68 项反例复现。复算不重建 RTL，不重跑仿真或 Lean。

#### 补证问题：把双链对端的读入与被测发起错开

实例 2 同时改变了编号、对端需求和装载时序。为区分“第三台本身较慢”和“发起端没有连续供给”，另用相同六库、双槽 ELF 和输入做调度对照。保留 P 全套结果，不换慢行。新批次只改变**双链对端**与被测 Task 的 FINAL 间依赖，保持双方已通过真实 PROGRAM_READY，先让对端运行到 Group 收到该 Task 的 `INPUT_RELEASED`，再放行被测 Task。单链同镜像和单跑作为不受这一条件影响的对照。不得用固定拍数、读取被动探针来控制发射或迫使已完成的对端不释放。

新批次独立锁定并重新采满 24 对。逐次验证实际 W1 顺序、正常最低空闲授予和对端持有到最后一个被测 strip。若持有期不够或实例不可达，明确判为缺少该编号的见证；功能错误另判。保留整个 Task 窗口、启动推迟及代价，即使达到发起间隔也不能当作端到端改进。不能跨批挑最快记录，也不把这项对照当作 D 的依据。

### T043-Q：对端输入释放与实际发起

**错开读入解决了三组的 Core 发射长间隔，没让 PE 达到标称速率，也没缩短这三组的交付窗。** [新批次](../../../out/coral_nexus/T043Q/release-YaGNSa/gates/replay.json)重新测完 24 对，仍是 21 对达到、3 对未达。与 P 共用六库、16 个程序的双槽制品、输入、oracle 和容量。另 20 对不触发双链条件，去掉批次、运行身份以及策略标签后，可比原始件逐项一致。P 按原命令复评，结果文件相同。两批不交叉选样。

[启动规则](../../../hardware/coral_nexus/verification/checkers/cu_peak_cohort.py)仅作用于双链对端：等待两个冷镜像都 READY，先放行对端，再等 Group 收到与其完整 TaskKey 匹配的 `INPUT_RELEASED`。下表只列改变启动顺序的 N=3 实例 2；时间为 DUT 上升沿。等待是被测 FINAL 相对 P 的推迟；主窗始终从首个成功接纳的 COMMIT 起算至两侧最晚 Y ACK（含两端）。

| 模式                                                                                             | 对端释放到达 → 被测 FINAL | 等待 | PE 发起间隔 | 固定窗 MAC / 应有 | P 主窗 | Q 主窗 | Q−P | 被测侧末 ACK 变化 |
| ------------------------------------------------------------------------------------------------ | ------------------------: | ---: | ----------: | ----------------: | -----: | -----: | --: | ----------------: |
| [原库 TK2](../../../out/coral_nexus/T043Q/release-YaGNSa/audits/time-cu_peak_legacy_n3_i2.json)  |             12736 → 12737 |  923 |   4 / 5 / 4 |       1408 / 1536 |  17253 |  17292 | +39 |              +527 |
| [R5 TK2](../../../out/coral_nexus/T043Q/release-YaGNSa/audits/time-cu_peak_tk2_n3_i2.json)       |               5482 → 5483 |  923 |   4 / 5 / 4 |       1408 / 1536 |   6628 |   6693 | +65 |              +615 |
| [R5 TK1](../../../out/coral_nexus/T043Q/release-YaGNSa/audits/time-cu_peak_tk1_n3_i2.json)       |               4749 → 4750 |  547 |   4 / 5 / 4 |         704 / 768 |   5839 |   5890 | +51 |              +456 |
| [R5 TM12/TK1](../../../out/coral_nexus/T043Q/release-YaGNSa/audits/time-cu_peak_tm12_n3_i2.json) |               4209 → 4210 |  583 |   4 / 4 / 4 |         576 / 576 |   5017 |   4943 | −74 |              +514 |

四组都由 ctx0 的 ACK 决定整批末拍。TM12 整批变快，ctx1 反而晚了 514 拍。两侧都不能改用 FINAL 作为窗口起点。三组未达者的 issue → 首条 strip 时差都是 6、6、7、7 拍。以原库为例，Core 和 E2 同在 13261、13265、13269、13273 接受，最后一个 RS 推入在 13266、13270、13275、13279，随后一拍开始计算。多出的间隔在最后一次推入时已可见，不能归为 PE 算术变慢。

[额外四对等待观测](../../../out/coral_nexus/T043Q/release-YaGNSa/audits/pressure.json)限原库 N=3，各自新建会话，62 个可比原始件复现。P 的实例 2 从首条到末条 MAC 发射期间有 57 拍被选中却未接受（33 拍 selector、24 拍 MAC），当拍 LSU 可用项为 0，调度器队首门和等待原因为 0。Q 的实例 2 没有这类拍，但仍有 3 拍 selector 未接受；P 的实例 0、1 各有同样的 3 拍。无调度等待不等于 Dispatch 已接受；同时发生也不证明每拍都能收回。

#### Q 的复核与边界

- [独立复算](../../../out/coral_nexus/T043Q/release-YaGNSa/compare.py)比对两批的完整分代、持有、逐 owner 输出和 flags、退休及远端 ACK。48 个新会话组成 24 对，共 36 个 owner，被测 96 个父 MAC、35,328 个有效 MAC；计入对端为 58,880 个。8,640 个可见 FP32 字按坐标核对。全部仍为诊断，未登记利用率分母。
- [原库时间线](../../../out/coral_nexus/T043Q/release-YaGNSa/derived/cu_peak_legacy_n3_i2/measured.perfetto.json) · [原库被测 ELF 反汇编](../../../out/coral_nexus/T043P/peak-P34iis/derived/cu_peak_legacy_n3/B.disasm.txt) · [R5 TK2 时间线](../../../out/coral_nexus/T043Q/release-YaGNSa/derived/cu_peak_tk2_n3_i2/measured.perfetto.json)。24 份 Perfetto 共 36,202 点，SQL 按实测沿核对。每微秒刻度表示一个 DUT 上升沿。
- `sources verify` 235 项，W7 定向 230 项通过，含 35 项校准用例。[策略拒绝](../../../out/coral_nexus/T043Q/release-YaGNSa/audits/policy-tests.json) 24 项；[原始流和签封反例](../../../out/coral_nexus/T043Q/release-YaGNSa/audits/challenge.json)分别为 26 项 `FAIL`、3 项 `INCOMPLETE`、2 项 `input_error`。重算外层摘要后，P/Q 互冒、提前释放、错误代次及改写报告仍被拒绝。
- [生产选择器](../../../out/coral_nexus/T043Q/release-YaGNSa/formal/phase/cold/result.json)经 LeanHardware 固定目标冷重放，`PROVED` 仅限最低空闲组合选择。另以 [Lean 事件关系](../../../out/coral_nexus/T043Q/release-YaGNSa/Cohort.lean)核对两策略互斥、因果次序和等待计入窗口；2 项选择器变异、3 项事件关系变异被拒。不改 RTL，不声称整机时序证明。

```bash
E=out/coral_nexus/T043Q/release-YaGNSa
B=out/coral_nexus/T043P/peak-P34iis
PYTHONPATH="$PWD:$PWD/hardware/coral_nexus/verification/oracle" \
  conda run -n elenor-validator python -m hardware.coral_nexus.verification.checkers.cu_peak_run \
    --replay all --builds "$B/libs" --packages "$B/packages" --out "$E/runs" \
    --inputs "$E/gates/plan.json" --inputs-sha256 fbe0f8c46934555c08fd9a557d62eed9ed39719b67ae91223946e1e3291d2ab9
```

[收据](../../../out/coral_nexus/T043Q/release-YaGNSa/receipt.json) SHA-256 `1e782dcdb0b8afb3c4e55e6ea7c0633b7988a4553f5681a836a64f971b95559c`。归档 `~/.local/share/coral-nexus/archives/T043Q/release-YaGNSa-1.tar.gz`，SHA-256 `ad938c3538a4df189d4324bb30dac014af08377f16cf1feab4631eca170a4b55`。空目录解包后从解包根执行 `bash out/coral_nexus/T043Q/release-YaGNSa/archive.sh replay`。断网只读复算和恢复后复算均逐字节一致；289 项缺件均指名拒绝，31 项反例复现。复算不重建 RTL，不重跑仿真或 Lean。

#### 下一项对照：满 LSU 队列和非访存发射

[Scheduler](../../../hardware/coral_nexus/rtl/scalar/Scheduler.scala#L255-L275)只向 LSU 用户收取队首容量；[实际物化的 Dispatch](../../../out/coral_nexus/T043P/peak-P34iis/gates/tree/coralnpu/hdl/chisel/src/coralnpu/scalar/Decode.scala#L755-L761)却在每个 lane 都要求更低 lane 的 LSU 数小于剩余项。队列满时连第一个非访存 lane 都不满足。J 只改变这条容量条件，保留原有 RVV、配置、异常、依赖、前缀、顺序和真实接收检查。凡会发出 LSU 命令（含 `fence.i`）的 lane 不得绕过；较低 lane 未发不能越过，不能多占一个槽。不能按 PC、程序或实测拍号开门。

先冻结局部规格和负例，再按 §5、§8 用原版 N=3 独立会话对比 R 与 J，另对照 G 与 G 加 J。用 P、Q 的原库编号 0、1、2 对照区分发射与 PE 路径。复核完整程序、各自 ACK、交易、异常、前缀、对端影响和资源压力，不把解除的等待拍当作收益。实验默认关闭，不启用 D，不变更正式门槛或旧登记。

### T043-J：满队列与真实交付

**结论：保留默认关闭。** LSU 没有空槽时，非访存指令确实会被挡住。解除这一项限制后，8 个主窗没有一个缩短。与 G 叠加也没有增益，双 Context 冷窗还慢了 2 拍。不能把发射提前量算成交付收益。

[编号补丁](../../../hardware/coral_nexus/patches/w2/1501-cu-lsu-credit.patch)在 `DispatchV2` 的四个 lane 上复用同一个无状态信用门。每路仍比较更低 lane 中的 LSU 命令数与当前余量。仅在 J 打开且本指令不发 LSU 命令时允许该比较失败；`fence.i` 与访存仍须有余量，非访存还要通过程序序前缀、依赖、异常、配置和实际接收检查。信用门没有新增寄存器、队列或执行单元。选择位扇出到四路，指令分类与容量比较的结果合入前缀路径；本次不推断时钟频率或 PPA。

[会话选择](../../../hardware/coral_nexus/sim/cabi/cn_abi.cc#L782-L836)只在原版 `cu_c2_n3` 的验证构建中可用。默认 R 不调用；v1 保留 H、G、HG，v2 只接受 J、JG（J 加 G 的末读早发布）。两个入口共享一次选择，首次请求即锁定，首个 drive/tick 后不能补选。逐拍核对三个实际消费位。J/JG 的 wait、supply 均为 v3，只有 JG 有 G 的早读字段。按[锁定的四格清单](../../../out/coral_nexus/T043J/dispatch-HmgRyn/controls.json)选模式，不从波形反推。

#### 主窗：按成功接纳到末字节可见算

[同库对照](../../../out/coral_nexus/T043J/dispatch-HmgRyn/audits/interaction-1.json)与[独立逐指令复算](../../../out/coral_nexus/T043J/dispatch-HmgRyn/audits/critical-1.json)逐格相同。每格一对新 normal/passive，双槽 ELF、输入、调度、资源、工作量和数值口径不变；含预热在内，按 owner 和代次比对每条退休记录的全部 16 个字。主窗含首个成功接纳的 `TASK_COMMIT` 和最晚的 Y 写 `MEM_RSP`，单位为 DUT 正沿。末列计 J 下原容量比较为假且确实被接受的指令数，非节省拍数。

| 程序    |      R |      J |      G |     JG | J−R | JG−G | J 放行指令 |
| ------- | -----: | -----: | -----: | -----: | --: | ---: | ---------: |
| V0 冷   | 14,144 | 14,144 | 13,897 | 13,897 |   0 |    0 |        208 |
| V0 热   | 11,900 | 11,900 | 11,653 | 11,653 |   0 |    0 |        208 |
| V1 冷   | 15,665 | 15,665 | 15,418 | 15,418 |   0 |    0 |        197 |
| V1 热   | 12,355 | 12,355 | 12,108 | 12,108 |   0 |    0 |        197 |
| 4K 单冷 | 40,664 | 40,664 | 39,640 | 39,640 |   0 |    0 |          0 |
| 4K 单热 | 40,279 | 40,279 | 39,255 | 39,255 |   0 |    0 |          0 |
| 4K 双冷 | 48,582 | 48,582 | 46,537 | 46,539 |   0 |    2 |      6,090 |
| 4K 双热 | 48,141 | 48,141 | 46,095 | 46,095 |   0 |    0 |      6,108 |

- [融合路径](../../../out/coral_nexus/T043J/dispatch-HmgRyn/audits/service-1.json)：V0 冷窗`op_seq=49` 的 MAC 在 R → J 的 Core/E2 接受沿从 3603 提到 3586，但最后一个子项均在 3678 推入保留站（RS），PE 首拍均为 3681。每窗 48 个 MAC 有 40 个提前发射，没有一个提前计算。V1 有 41 个提前发射，其中 14 个的 PE 首拍早了 4 拍。V0、V1 的退休次序和拍号相对各自主窗起点不变，576 个 FALU uop 的执行拍也没变；ReLU 与下一块 MAC 的共同拍仍为零。
- 4K 单跑从未触发 J。双跑冷窗 G → JG，两侧末 ACK 分别从 46945、47163 变为 46947、47165。ctx1 本地末写早了 1 拍，末写到首个外发请求却从 31 拍变为 34 拍。两侧各 128 个分段按偏移配对后，请求、数据、ACK 和终态都晚 2 拍，不是每段多耗 2 拍。两组冷窗排队均 6 拍，尾部均 18 拍；热窗排队均 21 拍，尾部均 18 拍。各自排队、尾部和含排队窗口见四格清单复评结果。

#### 压力对照：连续发起不等于整批变快

另用原版 N=3、TK2 和 P/Q 的相同程序、输入和启动规则跑 8 对。P0、P1、P2 的数字是被测物理实例；Q 仅在双链对端时改变规则，所以只增测 Q2。表内间隔按 R → J 列出；放行只计被测侧从首条至末条 MAC 发射之间（含两端）；固定窗是 J 的首发起后 `[+4,+16)`，标称 1,536 个 MAC。P0 只有 ctx0，末两列为 J−R，正数表示更晚。

| 样例 | Core 发射间隔    | PE 发起间隔      | 放行指令 | 固定窗 MAC | ctx0 / ctx1 末 ACK 差 | 整批差 |
| ---- | ---------------- | ---------------- | -------: | ---------: | --------------------: | -----: |
| P0   | 4/4/4 → 4/4/4    | 4/4/4 → 4/4/4    |        0 |       1536 |                     0 |      0 |
| P1   | 4/4/4 → 4/4/4    | 4/4/4 → 4/4/4    |        0 |       1536 |               -5 / -5 |     -5 |
| P2   | 16/26/28 → 4/4/3 | 15/27/27 → 4/4/4 |        7 |       1536 |              21 / -73 |     21 |
| Q2   | 4/4/4 → 6/4/4    | 4/5/4 → 7/4/4    |        0 |       1152 |            -107 / -14 |   -107 |

- [P2 基线](../../../out/coral_nexus/T043J/dispatch-HmgRyn/audits/peer-R-P2.json)有 57 拍被选中、未发射且 LSU 满。[打开 J](../../../out/coral_nexus/T043J/dispatch-HmgRyn/audits/peer-J-P2.json)后降至 2 拍，4 条 MAC 和其间 3 条 selector 都在满队列时发出。被测侧确实达到标称间隔，却由更晚完成的双链对端决定整批退化。剩余两拍与满队列同现，不能再归因为容量门。
- [Q2 打开 J](../../../out/coral_nexus/T043J/dispatch-HmgRyn/audits/peer-J-Q2.json)则相反。被测侧在这段没有一次走 J 的放行路径；Core 间隔是 6/4/4，发射到 PE 的时差是 6、7、7、7 拍。PE 未达标称间隔，整批反而缩短。不能拿 P2 的速率配 Q2 的交付窗，也不能用新库替换 P/Q 的未达样本。

#### J 的复核与停止条件

- [LeanHardware 冷重放](../../../out/coral_nexus/T043J/dispatch-HmgRyn/formal/ok/cold/result.json)仅对本次 Chisel 展开物中 `CuLsuCredit` 的 128 种输入记 `PROVED`。独立内核复核无额外公理，忽略访存、关门仍通和改信用边界的变异均被拒。[四路 SAT](../../../out/coral_nexus/T043J/dispatch-HmgRyn/audits/miter.json)与 I 的真实 Dispatch 同输入：关闭时全部 256 个输出端口共 1,765 位一致；开启时真实 LSU 请求不变、接受前缀不缩短、不透支，观测位恰好标出新增接受。另做[任意 ready 下的调度器单步检查](../../../out/coral_nexus/T043J/dispatch-HmgRyn/audits/lifecycle.json)，覆盖取消、换代与归属。两组 SAT 各有三个反例；不是整机时序或最终排空证明。
- [独立账本](../../../out/coral_nexus/T043J/dispatch-HmgRyn/ingress.py)从每个实际请求、指令类别和前缀重建放行，核对 40 对中的 6,055,916 个 LSU ready 位。首次审计把所有高 lane 都按向量队列算，和 [NexusScalarLsu](../../../hardware/coral_nexus/rtl/scalar/NexusScalarLsu.scala#L208-L214) 的双路径选择不符。按实际选路修正后用原件重判；仅向量项进入 `LsuV3`。从相邻余量推得的弹出量只作队列守恒检查，不当作实际运算拍。另验完整发射到退休，ACK 后的 `phase.signal` 和 `task.ret` 不截掉，也不计入交付时间。
- `sources verify` 236 项；定向 W2/W3/W4/W7 分别 55、10、17、516 项，传输 ABI 60 项，均无跳过。实际 [Dispatch 测试](../../../hardware/coral_nexus/verification/unit/w2/W2_06_cu_exec_carrier_spec.scala#L421-L491)与四个配对变异、W4 的 2,981 项检查和 12 个变异均符合预期。JG 另验[读回包背压与缺末拍](../../../out/coral_nexus/T043J/dispatch-HmgRyn/audits/prefix-1.json)。[42 个原始流反例](../../../out/coral_nexus/T043J/dispatch-HmgRyn/audits/negative.json)分别为 32 个 `FAIL`、9 个 `INCOMPLETE`、1 个 `input_error`；另有 [7 个独立账本反例](../../../out/coral_nexus/T043J/dispatch-HmgRyn/audits/ingress-1.json)与 40 个试验身份互冒。当前读端复评 I 归档的 v1 对照，与旧报告逐字节一致。旧 `cs1_c2` 的 `add_tail` 输出、flags 和时间线不变。
- Perfetto：[V0 冷](../../../out/coral_nexus/T043J/dispatch-HmgRyn/derived/J/V0-cold/measured.perfetto.json) · [4K 双冷](../../../out/coral_nexus/T043J/dispatch-HmgRyn/derived/JG/dual-cold/measured.perfetto.json) · [P2](../../../out/coral_nexus/T043J/dispatch-HmgRyn/derived/J-P2/measured.perfetto.json) · [Q2](../../../out/coral_nexus/T043J/dispatch-HmgRyn/derived/J-Q2/measured.perfetto.json)。[融合](../../../out/coral_nexus/T043J/dispatch-HmgRyn/derived/cu_fused3_widen_n3/A.disasm.txt)、[向量](../../../out/coral_nexus/T043J/dispatch-HmgRyn/derived/rvv_fadd_4096/A.disasm.txt)、[压力样例](../../../out/coral_nexus/T043J/dispatch-HmgRyn/derived/cu_peak_legacy_n3/B.disasm.txt)反汇编。主窗和压力组分别有 1,069,313 和 25,930 个点，SQL 逐点核对时间、计数与导入损失；刻度 1 μs 表示一个 DUT 正沿。

```bash
E=out/coral_nexus/T043J/dispatch-HmgRyn
PYTHONPATH="$PWD:$PWD/hardware/coral_nexus/verification/oracle" \
  conda run -n elenor-validator python -m hardware.coral_nexus.verification.checkers.test_rvv_diagnostics \
    --compare "$E/controls.json" \
    --inputs-sha256 a90020414c210c38a92123c886e10fe6c7c35af25b5137b878f380721aeacc23
```

[收据](../../../out/coral_nexus/T043J/dispatch-HmgRyn/receipt.json) SHA-256 `fae85f9df49f95970192e23023b21362fc5eefbefe4504cfd952aa1d4998415e`。归档 `~/.local/share/coral-nexus/archives/T043J/dispatch-HmgRyn-1.tar.gz`，SHA-256 `8a52bd47452863a27d4f97dfcf5e86be6989e7d1380a3d30899fdae1adadcdee`。空目录解包后从解包根执行 `bash out/coral_nexus/T043J/dispatch-HmgRyn/archive.sh replay`。断网只读复算和恢复后复算均逐字节一致；278 项缺件均指名拒绝，42 项反例复现。复算不重建 RTL，不重跑仿真或 Lean。

### T043-K：配置屏障与同拍可达性

**V1 交错了两块的指令，但没有给 `vfmax` 和 MAC 留下共同执行拍。** 对这两份已封印的优化程序，在下述发射与退休规则不变时，单改浮点执行单元（FALU）的数量、指派或延迟都不能产生这种重叠。结论不涉及其他程序、跨 Task 重叠或整机提速上限。

#### 先看程序序，再看执行拍

把同一 Task、同一代内的一条矩阵乘加 `vtfmm.alt.tvv` 与一条 ReLU 比较 `vfmax.vv` 配成一对。不论哪条在先，记较早的程序序号为 `i`，较晚的为 `j`。如两者之间有 `i < a < b < j`，其中 `a` 是 `vsetivli`、`b` 是向量 load/store，就有：

```text
retire(i) <= retire(a) < issue(b) <= issue(j)
```

理由是顺序发射、顺序退休，且[配置互锁](../../../out/coral_nexus/T043J/dispatch-HmgRyn/gates/applied/Decode.scala#L643-L660)不允许访存跟前面的配置同束发射。配置已入重排序缓冲（ROB）后，发射门在退休当拍仍读取沿前的在途位。H 只可能放行合格算术，不能放行访存。两端只要在各自的 Core 发射至退休区间内执行，两个闭区间就没有共同拍。这里没有假设固定发射延迟。**找不到这样的 `a,b` 只表示这条判据不能排除重叠，不代表能同拍。**

[双槽 ELF 和循环重放](../../../out/coral_nexus/T043K/barrier-2ruHqV/audits/intake-5.json)不读退休流生成指令序。每个程序独立核验 48 个 MAC 父和 96 个比较父的笛卡尔积。MAC 按 `SELECT` 关联链序号，不能按复用的逻辑槽编号归块；比较沿缩窄结果、实际存储指针和 Y 区间归块。A、B 两槽相对程序序相同，实际执行的是 A。这里是一个 Tile、两个 Context、三台 VME 的原版配置，单个 ctx0 Task 只租一台。下表是每份程序一次完整展开，不按两槽或冷热重复相加。

| 程序             | MAC 在先且有屏障 | 比较在先且有屏障 | 无此屏障 | 每个实测窗的物理共同拍 |
| ---------------- | ---------------: | ---------------: | -------: | ---------------------: |
| V0：最后处理     |            4,608 |                0 |        0 |                      0 |
| V1：交错整数扩宽 |            3,792 |              816 |        0 |                      0 |
| S1：交错标量扩宽 |            3,680 |              816 |      112 |                     14 |

- [V1 冷窗 R](../../../out/coral_nexus/T043J/dispatch-HmgRyn/derived/R/V1-cold/measured.perfetto.json)：[Core 发射](../../../out/coral_nexus/T043J/dispatch-HmgRyn/runs/R-V1-cold-1/pair/passive/probe/issue_raw.jsonl#L7754-L7848)中 `op_seq=600` 的 MAC 和第 601 号配置在 7445、7446 发射，[两者同在 7514 退休](../../../out/coral_nexus/T043J/dispatch-HmgRyn/runs/R-V1-cold-1/pair/passive/retirements.jsonl#L601-L602)。第 602 号 `vle16.v` 到 7516 才发射，第 606 号 `vfmax` 在 7534 发射。实际 [PE 接受](../../../out/coral_nexus/T043J/dispatch-HmgRyn/runs/R-V1-cold-1/pair/passive/edges.jsonl#L22496-L22511)在 7499–7504，[两个比较 uop](../../../out/coral_nexus/T043J/dispatch-HmgRyn/runs/R-V1-cold-1/pair/passive/probe/rvv_falu_uop.jsonl#L130-L133)在 7539 发射、7543 返回。Core 发射、有效执行、退休是三种不同的事件。
- [S1 冷窗](../../../out/coral_nexus/T043C/ordered-REKpZf/derived/S1-cold-1/measured.perfetto.json)先把四条带读进寄存器，再发下一块的两个 MAC，随后切配置直接比较。冷、热各自的 112 对中，84 对父区间相交，只有 14 对出现真实共同拍，两个相邻块对各 7 拍。冷窗 9923 的 [PE](../../../out/coral_nexus/T043C/ordered-REKpZf/runs/S1-cold-1/pair/passive/edges.jsonl#L29768) 属于第 709 号 MAC，[两路 FALU](../../../out/coral_nexus/T043C/ordered-REKpZf/runs/S1-cold-1/pair/passive/probe/rvv_falu_uop.jsonl#L134-L135) 属于第 713 号比较，同拍只计一次。不能把该见证借给 V1。

#### 证据、反例与停止条件

- [原始流复算](../../../out/coral_nexus/T043K/barrier-2ruHqV/audits/campaign-1.json)固定 J 的 R/J/G/JG 和 I 的 H/HG，各取 V0/V1 冷热两种窗口；S1 的两个旧样本只作灵敏度对照，不跨库拼接。共 26 对历史 normal/passive，52 个会话；这次没有重新采数。13 个预热代另核不计分，热窗从主窗排除已补偿的 `STALE` 事务，保留排队记录，按成功 `TASK_COMMIT` 至 Y 最末 L2 写 ACK 计。保留 ACK 后的发布和返回。24 个优化窗共核对 110,592 对父指令、18,432 次 PE 接受和 4,608 次比较 uop 发射；284,992 个发射至退休范围内的 DUT 采样沿核对配置状态。S1 没有相同的等待探针，不补造该观测。
- [固定目标](../../../out/coral_nexus/T043K/barrier-2ruHqV/formal/ok/cold/result.json)：从 I、J 两份实际展开的 `DispatchV2` 各提取三个非首 lane 的配置传递与访存条件。仅这个 7 位组合投影的 128 组输入记 LeanHardware `PROVED`，三个变异在原规格下均被判假。另用 [Lean 顺序定理](../../../out/coral_nexus/T043K/barrier-2ruHqV/formal/Order.lean#L18-L69)证明满足前述条件时不能同拍，独立内核复查通过，放松同束或退休当拍限制的两个反例均检出。假设同代、无异常、已接受前缀不被冲刷，执行不逃出父区间。不是整 Tile 的无界时序证明。
- [独立 SAT 检查](../../../out/coral_nexus/T043K/barrier-2ruHqV/audits/proof-1.json)覆盖两版四路 Dispatch、两份 ROB 在途与进出队逻辑、队列复位、清空和合法环绕单步。5 组性质未找到反例，30 项可达性检查有见证，12 个变异产生反例。初次只移除一处互锁时，另一条 `vill` 检查仍阻断访存；这次未检出的变异不计成功，改为破坏两者共享的配置来源后，两版均检出。
- [来源检查](../../../out/coral_nexus/T043K/barrier-2ruHqV/gates/sources/sources_report.json) 236 项和 CU 冻结复验通过；当前物化树与 J 原件一致。[W7 定向](../../../out/coral_nexus/T043K/barrier-2ruHqV/gates/w7-1/summary.json) 376 项通过，无跳过。[18 个反例](../../../out/coral_nexus/T043K/barrier-2ruHqV/audits/negative-1.json)含 7 个实际文件变异；13 个 `FAIL`、2 个 `INCOMPLETE`、3 个 `input_error`。早期复核脚本未区分清单的规范摘要与文件摘要、链序号与租用槽、移位生成的地址及热窗补偿，失败日志保留，不列入通过数。
- [V1](../../../hardware/coral_nexus/kernels/library/cu/cu_fused3_combined_n3.S#L16-L22)在每对 MAC 后才开始完整整数条带；[S1](../../../hardware/coral_nexus/kernels/library/cu/cu_fused3_early_n3.S#L28-L42)的预读次序不能直接移植。用实际双槽指令切片单测[连续性规则](../../../pipeline_validator/package/cu_progress.py#L283-L315)，在 `vsll.vi` 与 `vfmax.vv` 之间插入原 `SELECT` 和 MAC，V0 一个、V1 十一个静态比较点在两批双槽均报 [CU_DATA_PROVENANCE](../../../out/coral_nexus/T043K/barrier-2ruHqV/audits/stripe-1.json)。这是局部规则反例，不是新程序的运行结果。改规则须另审；不生成 D，不进入 T044。

[收据](../../../out/coral_nexus/T043K/barrier-2ruHqV/receipt.json) SHA-256 `62d08f8887127621329043add76c4863d5625f301f1213cea54e4e8e188c1c84`。归档 `~/.local/share/coral-nexus/archives/T043K/barrier-2ruHqV-1.tar.gz`，SHA-256 `07f6ce5f765ad05690dee8fb0e188e4939ffc380adf9ab9116c9def6b3d6e538`。空目录解包后从解包根执行 `bash out/coral_nexus/T043K/barrier-2ruHqV/archive.sh replay`。断网只读复算和恢复后复算均逐字节一致；120 项缺件均指名拒绝，18 项反例复现。复算不重建 RTL，不重跑仿真或 Lean。 反例可另用 `bash out/coral_nexus/T043K/barrier-2ruHqV/archive.sh challenge` 复核。
