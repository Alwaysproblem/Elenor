# CU 实现任务与交接顺序

**当前签收：12/14。** T001–T010、T012、T014 已按各卡范围通过。T011 的 Phase A 已归档，D 变体等 W7 的新 perf 合同。T013 原 18 行通过，另有 AT-02 的 N=3 `2+1` E2 及 AT-02a、AT-02b 的定向验收。完整功能和性能仍未签收。

## Phase 1：建立对照（1 卡）

- [x] T001 旧 N=1 原生 `matmul_kblock` 的 ctx0、ctx1、dual 均通过并在新 attempt 重放；两次输出、退休流与分账 flags 一致。已登记实验和范围边界，未运行候选。[开发指南](guides/T001.md) · [验收收据](../../out/coral_nexus/T001/attempt-oef9tY/receipt.json) · [T002 接口评审输入](guides/T002_freeze_review.md)

## Phase 2：冻结接口（1 卡）

- [x] T002 oneTile CU 目标与版本化 PROGRAM 元数据接口。修订 4 增加原版 RVV 的双 Context 四实例配置，不改修订 2、3 的执行身份和旧 CS1 G1 v13。[复跑指南](guides/T002.md) · [使用约束](guides/program.md)

  **PASS（仅接口，修订 4）。** [生效 seal](../../hardware/coral_nexus/protocol/CU_PROTOCOL_FREEZE.v4.json) · [双域独立复批](../../hardware/coral_nexus/verification/contracts/cu_t002_signoff.v4.json) · [签前证据](../../hardware/coral_nexus/verification/contracts/cu_t002_evidence.v4.json) · [G1 --scope cu](../../out/coral_nexus/T002/quad-Muq3vh/scoped-g1/g1_gate_report.json)。`cn_cu_setup_policy/v2` 暂存不授予执行权；四实例需另验真实数据面。

## Phase 3：US1 可编程搬运与融合（3 卡）

独立出口：在一台 VME 上，从真实 package、Loader 和 UCE 执行到 L2 最终 Y；两种不同程序无需为算式增设例外，并证明错绑定、错范围和过早发布被拒。

- [x] T003 [US1] `cu_frame` 包级验收通过（修订 2；第一版误收重复写同一 L2 半区的 ELF，已撤回）。两程序、双槽独立 Loader 重放和逐字节重建；`OUTPUT_READY` 同时证明 Frame 搬出与每个可写 L2 binding 的目的字节覆盖。`LOADED` 不授权执行。[开发指南](guides/T003.md) · [验收收据](../../hardware/coral_nexus/verification/contracts/cu_t003_package_receipt.json)
- [x] T004 [P] [US1] 单 Tile 的 N=1 启动、受检搬运、区间依赖及取消通过验收。[开发指南](guides/T004.md) · [验收收据](../../hardware/coral_nexus/verification/contracts/cu_t004_acceptance.json)

  完整注册 W2：19 个文件、244 项通过，零失败、错误或跳过。最终源码重建的执行库通过仿射、融合及在途取消；注册 CU 套件 11 项通过，含错代 `CHAIN_END` 不结算。两项叶级固定目标为 `PROVED`；生产账本按[独立时序收据](../../out/coral_nexus/T004/integrated-DRvLdg/ledger-timing/receipt.json)验收，不宣称无界证明。

- [x] T005 [US1] N=1 正式执行通过。仿射、分离与原地融合、双缓冲均经真实 package、Loader、UCE 和外部 MEMORY；双缓冲基线的输入/输出 bank 服务与有效 PE 工作分别有 14/4 个共同拍。非法提交、旧读/写背压、提前发布与旧包对照见[开发指南](guides/T005.md)和[验收收据](../../out/coral_nexus/T005/one-JRj4TZ/receipt.json)。

## Phase 4：US2 真实实例池和三段流水（6 卡）

独立出口要求：N=2 的 `1+1`、N=3 的同 Task 双链与 `2+1` 竞争、N=4 的双 Context `2+2` 均须通过真实计算验证；每实例及每已准入双槽 Context 的容量兑现；取消换代不污染，能指出一个同实例的三方共同 DUT edge。N=3 的同 Task 双链见 T007，双 Context `2+1` 见 [T013 独立补验](guides/T013.md)。

- [x] T006 [P] [US2] W1 按封印的 Task 持有量预留，阶段选择器和链映射接入 N=1 执行；N=1/2/3/4 独立仲裁验证通过。组合选择器 `PROVED`，组状态机时序为有限差分，不是无界证明。[开发指南](guides/T006.md) · [验收收据](../../out/coral_nexus/T006/grant-MgXrcJ/receipt.json)
- [x] T007 [US2] 一台 C2 Tile 上 N=2 双 Task、N=3 同 Task 双链均以独立 Zvt 交付数值、分账 flags 和真实共同 MAC 拍。实例归属、结算与 W6 交接通过；不代签单实例双 bank。[开发指南](guides/T007.md) · [验收收据](../../out/coral_nexus/T007/pool-kMqO6N/receipt.json)
- [x] T008 [US2] 双 Zvt 各自在旧 AM 读出时向另一 bank 累加，单 AM 对照数值相同且无交集；W6 匹配存储和 WAIT 后轮回。定向试验与整机程序回归分开签收。[开发指南](guides/T008.md) · [验收收据](../../out/coral_nexus/T008/banks-9Lz99H/receipt.json)
- [x] T009 [US2] 两级输入分别归还；三块基线在同一实例的 5765–5772 拍同时装 C2、算 C1、排 C0。迟到输入、末读延迟、末次消费延迟均与基线数值和指令身份一致。断网解包复算通过，七项缺件均拒绝。[开发指南](guides/T009.md) · [验收收据](../../out/coral_nexus/T009/operands-wUdLeh/receipt.json)
- [x] T010 [P] [US2] 四个原生取消/故障窗口中 25 次动作受理与 W6 持久存储逐键一致，7 条失败链、5 个 Task 终态均已结清。连续换代 bench 检出三次隔离后的迟到回波；十个 RTL 变异和 257 个中断记录变异全部检出。仅 owner 组合门为 `PROVED`，时序另验。[开发指南](guides/T010.md) · [验收收据](../../out/coral_nexus/T010/settle-97IWTD/receipt.json)
- [x] T014 [US2] 原版 RVV 的正式 N=4 目标 `cu_c2_n4`：一台 C2 Tile 上两个 Task 各持两台 VME。双跑一拍授出四台，四条链独立算完并与 C047 逐字一致；两个 Task 有 52 个共同 MAC 拍，四路同拍为 0。分别取消两侧均保留 fail-stop、唯一 W6 终态和信用结清；连续 bench 另证单侧取消时对端算完并只发布自己的 flags。43 个记录变异、五个 RTL 变异和六种跨目标混用均被拒；三个叶级固定目标 `PROVED`，其余时序另验。[开发指南](guides/T014.md) · [验收收据](../../out/coral_nexus/T014/paired-wjfr1k/receipt.json)

## Phase 5：US3 向量吞吐与可信测量（2 卡）

独立出口：纯向量和融合场景都产生真实数据与有效元素计数；错实例、错拍、只出 retire、缺 overflow 边界或错 oracle 的证据不能获签。

- [ ] T011 [P] [US3] 通过 `hardware/coral_nexus/patches/w3/` 提升 RVV 算术实际服务率，联动 dispatch/VRF/ROB，在不同 owner 下保护 mask、配置和 flags。[开发指南](guides/T011.md)

  **Phase A 已记录，D 变体未实施。** 原版 RVV 上新增只读 FALU 服务流 `cn_probe_rvv_service/v1` 和微基准 `rvv_fadd_stream`。两台 unit 的 ready 向量全程为 `15/15`，队头等待、RS 背压和返回阻塞均为 0：负载受限，是负面结果，D1 没有可修的结构损失，D2、D3 无法判定。隔离计算上限需要登记更长的独立算术流和新的 oracle 方程串；连同 `cu_c2_n3_rvv` 身份、阈值与候选测量，都以 W7 的新 perf 合同为前置。[Phase A 收据](../../out/coral_nexus/T011/phase-a-FiV8Ol/phase-a-receipt.json)

  **计数复核**：[13 条实测流](../../out/coral_nexus/T011/ledger-oIPEVc/receipt.json)逐台检查结果握手和写回守恒，包含结果窗口后的 FIFO 授权。`add_stream` 的两台 unit 分别结清 120、72 次。仅限无取消的原版 RVV 诊断。

- [x] T012 [P] [US3] 在 `hardware/coral_nexus/verification/checkers/`、`hardware/coral_nexus/sim/cabi/` 实现新证据流及离线 grader，落实 [data-model.md](data-model.md) 的 `EdgeRecord.edge`、`EdgeRecord.kind` 与跨实例/错拍拒绝。[开发指南](guides/T012.md) · [门审计收据](../../out/coral_nexus/T012/gates-8Hz60P/receipt.json)

  **A、B 两段均已签收。** [N1 采样回执](../../out/coral_nexus/T012/passive-1HI7gX/receipt.json)：正常与观测模式的仿射、融合、在途取消三组窗口一致，W7 439 项通过，六项变异检出。B 段的 `cu_regrade` 从原始件离线复评已封印的 CU 运行，`cu_gates --index` 给 A 行 `N/A`、其余配置 E2，E3 恒不评估：15 个新运行全部通过，17 个破坏副本按类拒绝，W7 575 项通过。不产生任何性能判定。

  **A 行复核**：旧 B 段收据只覆盖旧 A 的封印和禁报项，不能证明 `output*.bin` 和退休流完整。当前验收另查 [C047 逐角色复评与破坏对照](../../out/coral_nexus/T013/audit-4o1tmh/owners/verdicts.json)：`control` 行须通过，交换结果、改 flags 或同时篡改实际与期望摘要须失败，缺件须为 `INCOMPLETE`。这些行仍不分配 CU 性能等级。

## 最终集成（1 卡）

- [ ] T013 在 `hardware/coral_nexus/scripts/lib/cu_validation_cases.py` 汇合 N=1/2/3/4、融合、双缓冲消融、取消和 A/B/C/D 性能门，重跑旧回归并交付独立可判的归档。[开发指南](guides/T013.md)

  **现有功能行 18/18，完整功能 `INCOMPLETE`，性能待审批。** [功能收据](../../out/coral_nexus/T013/functional-BlhhEg/receipt.json)覆盖 A 四行 `N/A` 和其余 14 行 E2；[批次复核](../../out/coral_nexus/T013/audit-4o1tmh/matrix-results.json)确认删行再封印、伪审批和混批均被拒绝，中断不缩减分母。原矩阵无 AT-02a、02b、06 行，前两项已单独复核。第 4 条仍缺 W7 审批、B/C/D 正式负载映射、三格消融与可执行 D。

  **T013 第 2 条 / AT-02：N=3 `2+1` 补验通过。** [单 Tile 收据](../../out/coral_nexus/T013/at02-m1IKVs/receipt.json)与[门报告](../../out/coral_nexus/T013/at02-m1IKVs/gate.json)独立于[原批次](../../out/coral_nexus/T013/audit-4o1tmh/at02.json)。基线同拍占满三台 3284 拍，四份 AM 同时存活 2392 拍；跨 Task 有效 MAC 共同拍 6，三台同拍 0。反向准入、尾掩码、长 drain、双向取消和单独的错代故障均已核对。

  **短链另验通过。** 原 E2 的四条链各有 16 个 MAC parent，末步 TN=12 只验证尾掩码。[独立短 K 收据](../../out/coral_nexus/T013/short-jFhnH0/receipt.json)中，ctx1 的同一台 VME 分别执行 8 和 16 个 MAC parent。短链算完后，另一 bank 仍有 54 个有效 MAC 拍；四条链的部分和、输出和终态均正确。

  **T013 第 3 条 / AT-02a：定向验证通过。** [验收收据](../../out/coral_nexus/T013/at02a-PcdplB/receipt.json)覆盖 N=2 超额、N=3 两个双实例 Task 顺序获授、持一增配、跨 owner 依赖、等待未来 producer/END，以及合法等待的唤醒与取消。非法程序在准入或阻塞之前拒绝，合法程序在服务恢复后结清，非无界证明。[交接与复判](guides/T013.md#at-02a-配额与死锁反例)。

  **T013 第 3 条 / AT-02b：定向验证通过。** [N=2 单 Tile 收据](../../out/coral_nexus/T013/at02b-hWBRFA/receipt.json)中两 Task 各持一台 VME，基线逐实例 M∩D 分别为 12、10 拍。两台均独立施加 64 拍 C0 返回背压，C2 只在 C0 的 W6 实存与 WAIT 成功后复用 AM0。[交接与复判](guides/T013.md#at-02b-同实例计算与读出)。下一步核对 AT-06 RVV 有效吞吐的证据与授权范围；不改旧矩阵分母，不启动未批准的性能测量。

## 依赖与并行实施

| 卡   | 硬前置（其输出可用，不是已创建文件）                      | 主要下游                                    |
| ---- | --------------------------------------------------------- | ------------------------------------------- |
| T001 | 无                                                        | T002、最终基线                              |
| T002 | T001                                                      | T003、T004、T006、T012 的共同字段/生成/预算 |
| T003 | T002                                                      | T005、程序顺序反例                          |
| T004 | T002                                                      | T005、T009                                  |
| T005 | T003、T004、T012 的 A 段；不等完整流水探针                | T007 的整机签收、T010、T013                 |
| T006 | T002                                                      | T007                                        |
| T007 | T002 修订 3、T006；整机签收需 T005 正式程序/runner        | T008                                        |
| T008 | T007                                                      | T009                                        |
| T009 | T004、T008                                                | T010、T011                                  |
| T010 | T005、T009                                                | T014、T012 的 B 段、T013                    |
| T014 | T010、T002 对 N=4 正式目标的新版批准                      | T012 的 B 段、T013                          |
| T011 | T009、T012 的 A 段观测契约；不等待 T012 的集成判定        | T012 的 B 段、T013                          |
| T012 | A 段：T002；B 段：T005、T009、T010、T011、T014 的真实事件 | A 段供各卡接线；B 段供 T013 终验            |
| T013 | T010、T011、T012、T014 及各自全部上游                     | 功能/性能独立签收                           |

**并行是按文件所有权，不是各自改一套顶层。** T002 后可同时分派 T003 的软件、T004 的搬运叶、T006 的池叶、T012 的观测 reader/负例。`coral_tile_scalar_top.sv` 等共享集成点按 T004（入口）→T007（路由）→T009（流水）→T010（退休）的次序由该步 owner 合入；同文件已有编号 patch 由其原 owner 修改。T010 与 T011 的叶模块可并行，共用的 wrapper/返回 bus 由集成 owner 按序接入。`scripts/commands.yaml`、target 生成器和冻结记录只接受卡 owner 串行注册；重开字段定义先回 T002。T012 不得靠合成事件宣称已经证明真 DUT，T009 不需等待最终比较报告才导出真实原件。

## 需求、反例与责任映射

| 验收行 | CU 条款             | 实施卡与必查反例                                                                               |
| ------ | ------------------- | ---------------------------------------------------------------------------------------------- |
| AT-01  | CU-03               | T006/T007；N=2 同 Task 双授拒绝，N=3 同 Task 双链真实 MAC 重叠                                 |
| AT-02  | CU-03、CU-04        | T006/T008/T014/T013；N=3 `2+1` 与 N=4 `2+2` 分列，拒绝单 Task 超额或按 Context 固定划分        |
| AT-02a | CU-03               | T003/T006；持一等二、WAIT 等其后才发的 producer/END 不能挂死；合法已受理 producer 可完成       |
| AT-02b | CU-04               | T008/T012；旧 AM 读出受阻时不可覆盖；不同实例算/排不能算同实例并行                             |
| AT-03  | CU-01、CU-02        | T003/T004/T005；原地/不同偏移和非内置 kernel，同一正式加载链；拒绝篡改输出绑定                 |
| AT-04  | CU-05               | T003/T004/T005；UCE 在缺可信策略时不执行，合法时不等 mover，决不能双提交                       |
| AT-05  | CU-05、CU-06        | T004/T005/T009；先有未可见的旧 store 再读同范围；不相交对照可前进                              |
| AT-05a | CU-04、CU-06        | T008/T009/T012；L/M 与 M/D 分在相邻拍或 D 属另一实例，均不通过                                 |
| AT-06  | CU-07               | T011/T012；同输入串行冒充多路、mask tail 或 Context flags 串扰必须可检出                       |
| AT-07  | CU-01、CU-03～CU-07 | T004/T010/T012/T014；N=4 满载时分别取消两侧，旧写/flags/事件晚到不污染新 owner，保留 fail-stop |
| AT-08  | CU-08               | T001/T011/T012/T013；拒绝挑样本、混 run、事后设阈值和不等价资源配置                            |

## 每卡交接纪律

先确认读到的文件、命令、构建元数据仍对应当前树。测试使用不可变的实际输入或独立 oracle；至少一项可观测到拒绝的负例，加一个移除真实守卫后会失败的针对性对照。只读调研、设计评审、单元 RTL、单 Tile 原生 cosim、性能门分别报告。交付清单包括变更路径/patch owner、实际配置/版本、exit code、预期与实际、原始数据位置、缺口及后继可消费接口。不要为提前解锁下一卡写 no-op、伪表或软模拟回退。先完成 US1 纵切可早期发现入口和封印错误，但不能用它替代 US2/US3 的最终交付。
