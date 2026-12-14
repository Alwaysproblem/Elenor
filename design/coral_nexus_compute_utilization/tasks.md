# Coral Nexus 单 Tile 有效算力：SpecKit 任务与交接顺序

**下一卡 [T017](#本轮执行顺序)，逐卡验收、提交。** 共 46 卡，已签收 14 卡，待办 32 卡。原 14 卡保留编号、收据和验收范围；新增 T015–T046，T011、T013 保持未勾选并移至各自的最终验收点。按本文顺序执行，不按编号排序。依据 [spec.md](spec.md)、[plan.md](plan.md) 与 [W7 / R5 提案](W7_Perf_v2_and_T002_R5_Proposal.md)：§0–4 区分实测与可采结论，§5–7 保留决策依据，§8 取代四项打包解封。**排入任务不等于批准接口、执行或性能阈值。**

## 已验收基线：建立对照（1 卡）

- [x] T001 旧 N=1 原生 `matmul_kblock` 的 ctx0、ctx1、dual 均通过并在新 attempt 重放；两次输出、退休流与分账 flags 一致。已登记实验和范围边界，未运行候选。[开发指南](guides/T001.md) · [验收收据](../../out/coral_nexus/T001/attempt-oef9tY/receipt.json) · [T002 接口评审输入](guides/T002_freeze_review.md)

## 已验收基线：冻结接口（1 卡）

- [x] T002 oneTile CU 目标与版本化 PROGRAM 元数据接口。修订 4 增加原版 RVV 的双 Context 四实例配置，不改修订 2、3 的执行身份和旧 CS1 G1 v13。[复跑指南](guides/T002.md) · [使用约束](guides/program.md)

  **PASS（仅接口，修订 4）。** [生效 seal](../../hardware/coral_nexus/protocol/CU_PROTOCOL_FREEZE.v4.json) · [双域独立复批](../../hardware/coral_nexus/verification/contracts/cu_t002_signoff.v4.json) · [签前证据](../../hardware/coral_nexus/verification/contracts/cu_t002_evidence.v4.json) · [G1 --scope cu](../../out/coral_nexus/T002/quad-Muq3vh/scoped-g1/g1_gate_report.json)。`cn_cu_setup_policy/v2` 暂存不授予执行权；四实例需另验真实数据面。

## 已验收基线：US1 可编程搬运与融合（3 卡）

独立出口：在一台 VME 上，从真实 package、Loader 和 UCE 执行到 L2 最终 Y；两种不同程序无需为算式增设例外，并证明错绑定、错范围和过早发布被拒。

- [x] T003 [US1] `cu_frame` 包级验收通过（修订 2；第一版误收重复写同一 L2 半区的 ELF，已撤回）。两程序、双槽独立 Loader 重放和逐字节重建；`OUTPUT_READY` 同时证明 Frame 搬出与每个可写 L2 binding 的目的字节覆盖。`LOADED` 不授权执行。[开发指南](guides/T003.md) · [验收收据](../../hardware/coral_nexus/verification/contracts/cu_t003_package_receipt.json)
- [x] T004 [US1] 单 Tile 的 N=1 启动、受检搬运、区间依赖及取消通过验收。[开发指南](guides/T004.md) · [验收收据](../../hardware/coral_nexus/verification/contracts/cu_t004_acceptance.json)

  完整注册 W2：19 个文件、244 项通过，零失败、错误或跳过。最终源码重建的执行库通过仿射、融合及在途取消；注册 CU 套件 11 项通过，含错代 `CHAIN_END` 不结算。两项叶级固定目标为 `PROVED`；生产账本按[独立时序收据](../../out/coral_nexus/T004/integrated-DRvLdg/ledger-timing/receipt.json)验收，不宣称无界证明。

- [x] T005 [US1] N=1 正式执行通过。仿射、分离与原地融合、双缓冲均经真实 package、Loader、UCE 和外部 MEMORY；双缓冲基线的输入/输出 bank 服务与有效 PE 工作分别有 14/4 个共同拍。非法提交、旧读/写背压、提前发布与旧包对照见[开发指南](guides/T005.md)和[验收收据](../../out/coral_nexus/T005/one-JRj4TZ/receipt.json)。

## 已验收基线：US2 真实实例池和三段流水（6 卡）

独立出口要求：N=2 的 `1+1`、N=3 的同 Task 双链与 `2+1` 竞争、N=4 的双 Context `2+2` 均须通过真实计算验证；每实例及每已准入双槽 Context 的容量兑现；取消换代不污染，能指出一个同实例的三方共同 DUT edge。N=3 的同 Task 双链见 T007，双 Context `2+1` 见 [T013 独立补验](guides/T013.md)。

- [x] T006 [US2] W1 按封印的 Task 持有量预留，阶段选择器和链映射接入 N=1 执行；N=1/2/3/4 独立仲裁验证通过。组合选择器 `PROVED`，组状态机时序为有限差分，不是无界证明。[开发指南](guides/T006.md) · [验收收据](../../out/coral_nexus/T006/grant-MgXrcJ/receipt.json)
- [x] T007 [US2] 一台 C2 Tile 上 N=2 双 Task、N=3 同 Task 双链均以独立 Zvt 交付数值、分账 flags 和真实共同 MAC 拍。实例归属、结算与 W6 交接通过；不代签单实例双 bank。[开发指南](guides/T007.md) · [验收收据](../../out/coral_nexus/T007/pool-kMqO6N/receipt.json)
- [x] T008 [US2] 双 Zvt 各自在旧 AM 读出时向另一 bank 累加，单 AM 对照数值相同且无交集；W6 匹配存储和 WAIT 后轮回。定向试验与整机程序回归分开签收。[开发指南](guides/T008.md) · [验收收据](../../out/coral_nexus/T008/banks-9Lz99H/receipt.json)
- [x] T009 [US2] 两级输入分别归还；三块基线在同一实例的 5765–5772 拍同时装 C2、算 C1、排 C0。迟到输入、末读延迟、末次消费延迟均与基线数值和指令身份一致。断网解包复算通过，七项缺件均拒绝。[开发指南](guides/T009.md) · [验收收据](../../out/coral_nexus/T009/operands-wUdLeh/receipt.json)
- [x] T010 [US2] 四个原生取消/故障窗口中 25 次动作受理与 W6 持久存储逐键一致，7 条失败链、5 个 Task 终态均已结清。连续换代 bench 检出三次隔离后的迟到回波；十个 RTL 变异和 257 个中断记录变异全部检出。仅 owner 组合门为 `PROVED`，时序另验。[开发指南](guides/T010.md) · [验收收据](../../out/coral_nexus/T010/settle-97IWTD/receipt.json)
- [x] T014 [US2] 原版 RVV 的正式 N=4 目标 `cu_c2_n4`：一台 C2 Tile 上两个 Task 各持两台 VME。双跑一拍授出四台，四条链独立算完并与 C047 逐字一致；两个 Task 有 52 个共同 MAC 拍，四路同拍为 0。分别取消两侧均保留 fail-stop、唯一 W6 终态和信用结清；连续 bench 另证单侧取消时对端算完并只发布自己的 flags。43 个记录变异、五个 RTL 变异和六种跨目标混用均被拒；三个叶级固定目标 `PROVED`，其余时序另验。[开发指南](guides/T014.md) · [验收收据](../../out/coral_nexus/T014/paired-wjfr1k/receipt.json)

## US3 现状：T012 已验收，T011 仅完成原版 RVV 观测

独立出口：纯向量和融合场景都产生真实数据与有效元素计数；错实例、错拍、只出 retire、缺 overflow 边界或错 oracle 的证据不能获签。

- **T011 的历史证据。** [开发指南](guides/T011.md)中的 D1/D2/D3 为选项，不是已批准路线。下文 T037–T046 负责补齐判断依据和实测。

  **Phase A 已记录，D 变体未实施。** 原版 RVV 只读流 `cn_probe_rvv_service/v1` 和微基准 `rvv_fadd_stream` 在所测窗口未发现队头或返回阻塞。这是负载受限的观测，不证明通用仲裁没有改进空间。高算存比方程串须独立登记且仅作诊断。[Phase A 收据](../../out/coral_nexus/T011/phase-a-FiV8Ol/phase-a-receipt.json)

  **计数复核**：[13 条实测流](../../out/coral_nexus/T011/ledger-oIPEVc/receipt.json)逐台检查结果握手和写回守恒，包含结果窗口后的 FIFO 授权。`add_stream` 的两台 unit 分别结清 120、72 次。仅限无取消的原版 RVV 诊断。

  **4K 长流归因待修正。** [探索收据](../../out/coral_nexus/T013/workloads-ablation-9ka18K/receipt.json)中 `97.50% / 93.35%` 是向量突发窗的补集，不能全算作标量扩宽。不存在的字段被默认填零，原阻塞统计不作决策依据。`1.82×` 是原版 RVV 双倍工作的聚合吞吐比，不是 D 的收益。见[§3 评审](W7_Perf_v2_and_T002_R5_Proposal.md#L146)与 T018。

- [x] T012 [US3] 在 `hardware/coral_nexus/verification/checkers/cu_regrade.py` 和 `hardware/coral_nexus/sim/cabi/cn_cu_probe.inc` 实现新证据流及离线 grader，落实 [data-model.md](data-model.md) 的 `EdgeRecord.edge`、`EdgeRecord.kind` 与跨实例/错拍拒绝。[开发指南](guides/T012.md) · [门审计收据](../../out/coral_nexus/T012/gates-8Hz60P/receipt.json)

  **A、B 两段均已签收。** [N1 采样回执](../../out/coral_nexus/T012/passive-1HI7gX/receipt.json)：正常与观测模式的仿射、融合、在途取消三组窗口一致，W7 439 项通过，六项变异检出。B 段的 `cu_regrade` 从原始件离线复评已封印的 CU 运行，`cu_gates --index` 给 A 行 `N/A`、其余配置 E2，E3 恒不评估：15 个新运行全部通过，17 个破坏副本按类拒绝，W7 575 项通过。不产生任何性能判定。

  **A 行复核**：旧 B 段收据只覆盖旧 A 的封印和禁报项，不能证明 `output*.bin` 和退休流完整。当前验收另查 [C047 逐角色复评与破坏对照](../../out/coral_nexus/T013/audit-4o1tmh/owners/verdicts.json)：`control` 行须通过，交换结果、改 flags 或同时篡改实际与期望摘要须失败，缺件须为 `INCOMPLETE`。这些行仍不分配 CU 性能等级。

## T013 现状：历史功能与诊断证据

- **以下不是本轮签收清单。** [开发指南](guides/T013.md)中的原始尝试与后续定向补验分别留存，不向原矩阵回填，也不把不同运行拼成一个共同拍。

  **现有功能行 18/18，完整功能 `INCOMPLETE`，性能待审批。** [功能收据](../../out/coral_nexus/T013/functional-BlhhEg/receipt.json)覆盖 A 四行 `N/A` 和其余 14 行 E2；[批次复核](../../out/coral_nexus/T013/audit-4o1tmh/matrix-results.json)确认删行再封印、伪审批和混批均被拒绝，中断不缩减分母。原矩阵外的 `2+1`、AT-02a、AT-02b、AT-06 按下列范围单列；新版完整矩阵须重新登记。

  **T013 第 2 条 / AT-02：N=3 `2+1` 补验通过。** [单 Tile 收据](../../out/coral_nexus/T013/at02-m1IKVs/receipt.json)与[门报告](../../out/coral_nexus/T013/at02-m1IKVs/gate.json)独立于[原批次](../../out/coral_nexus/T013/audit-4o1tmh/at02.json)。基线同拍占满三台 3284 拍，四份 AM 同时存活 2392 拍；跨 Task 有效 MAC 共同拍 6，三台同拍 0。反向准入、尾掩码、长 drain、双向取消和单独的错代故障均已核对。

  **短链另验通过。** 原 E2 的四条链各有 16 个 MAC parent，末步 TN=12 只验证尾掩码。[独立短 K 收据](../../out/coral_nexus/T013/short-jFhnH0/receipt.json)中，ctx1 的同一台 VME 分别执行 8 和 16 个 MAC parent。短链算完后，另一 bank 仍有 54 个有效 MAC 拍；四条链的部分和、输出和终态均正确。

  **T013 第 3 条 / AT-02a：定向验证通过。** [验收收据](../../out/coral_nexus/T013/at02a-PcdplB/receipt.json)覆盖 N=2 超额、N=3 两个双实例 Task 顺序获授、持一增配、跨 owner 依赖、等待未来 producer/END，以及合法等待的唤醒与取消。非法程序在准入或阻塞之前拒绝，合法程序在服务恢复后结清，非无界证明。[交接与复判](guides/T013.md#at-02a-配额与死锁反例)。

  **T013 第 3 条 / AT-02b：定向验证通过。** [N=2 单 Tile 收据](../../out/coral_nexus/T013/at02b-hWBRFA/receipt.json)中两 Task 各持一台 VME，基线逐实例 M∩D 分别为 12、10 拍。两台均独立施加 64 拍 C0 返回背压，C2 只在 C0 的 W6 实存与 WAIT 成功后复用 AM0。[交接与复判](guides/T013.md#at-02b-同实例计算与读出)。

  **T013 第 3 条 / AT-06：定向验证通过（授权原版 RVV 事实观测，复验修订 2）。** [N=2 单 Tile 收据](../../out/coral_nexus/T013/at06-r2-iYUbGF/receipt.json)（原始尝试 [at06-WeYzGF](../../out/coral_nexus/T013/at06-WeYzGF/receipt.json) 原样保留，评审回复见 [评审记录](../../review/T013_AT06_RVV_throughput_review.md#评审回复与复验结论)）在 `cu_c2_n2`（`rvv_service_variant: original`，`NUM_FALU=2`, `VLEN=128`）通过被动逐 uop FALU 身份流 `cn_probe_rvv_falu_uop/v1` 完成 8 组纯 RVV 与 4 组融合 VME+RVV 独立冷启动对照：`rvv_service.jsonl`、`rvv_falu_uop.jsonl` 与 `retirements.jsonl` 覆盖 `[1..posedge_count]` 逐拍 1-to-1 绑定；纯双流实测 `1536` 有效运算元素 / `768` 有效输出元素，连续服务窗 `3569` 拍（含 3333 空拍、236 实际发射拍、148 双发拍；`0.430373` 运算元素/服务窗拍，`0.215186` 输出元素/服务窗拍）；融合用例按严格同属主 C0 `vfmax.vv` 归因后观察到同 DUT 上升沿 `vfmax(C0) ∩ MAC(C1)`（单 Context 24 拍；`fused_dual` 21/24 拍；`fused_drain_base` 21/27 拍；`fused_drain_hold` 22/27 拍），`fused_drain_hold` 在 ctx1 的 64 拍 `drain_hold`（12257–12320）内逐 uop 确认 `ctx0` 的 3 拍 5 个 `vfmax.vv` uop 发射（`op_seq` 1117–1119）、4 条 RVV 退休与 3 次向量完成；W3 `tb_rvv_at06` 实测双 Context 掩码存储同时在途（`lsu_both_inflight_cycles=21`, `rvv_both_inflight_cycles=50`），`+AT06_SERIAL_MEM` 严格串行负例与 6 个 RTL 变异全杀；22 项真实流证据变异、LeanHardware `cn_cu_drain_gate` 冷重放 `PROVED` 及离线归档（SHA-256 `ef73e57d6cbec23718ffd51b708420db8f9067d84ee7a6e399e4c613865ec055`，13 项缺件拒绝）全部通过。有效元素/拍仅作事实观测，未实现 D 变体、未设立性能阈值、未评 E3；`T011` 与 `T013` 保持未勾。[交接与复判](guides/T013.md#at-06-rvv-有效吞吐)。

  **探索记录，不是全项功能 PASS。** [四格与五负载原件](../../out/coral_nexus/T013/workloads-ablation-9ka18K/receipt.json)及[归档与复判](guides/T013.md#固定-n-四格消融与五项预登记负载-facts_only-实测)保留。按[§0–2 评审](W7_Perf_v2_and_T002_R5_Proposal.md#L22)，30 条分账异常按功能失败处理；冷 Task 四格中串行最快；稠密多实例同拍 MAC 为零；非融合 A 是两次独立运行；B/C 正式短尾仍阻塞。AT-06 的 LSU 21 拍和 RVV 50 拍来自 W3 单元台，不证明生产向量桥多笔在途。上述样本均不可追认 E3。

## 本轮执行顺序

沿用[原始需求](../coral_nexus_tile/Coral_Nexus_Tile_Compute_Utilization_Requirements.md)、[设计取舍](research.md)、[执行合同](contracts/execution.md)、[证据合同](contracts/evidence.md)和[验证手册](quickstart.md)。限定 oneTile、两个 Context、N=1/2/3/4；不做跨实例 split-K、链迁移、多 Tile 或 gather。下文 `H/` 相对 `hardware/coral_nexus/`，`V/` 相对 `pipeline_validator/`，`guides/` 相对本目录。标为“新增”的文件是规划交付物。

```text
T015 证据基线 -> T016–T018 原合同纠错 -> T019–T022 R5 接口复批
  -> T023–T028 US1：通用程序、发布、正式短尾
  -> T029–T036 US2：长 K、动态复用、多实例与故障
  -> T037–T038 US3：生产供数与等价扩宽 -> T039–T042 W7 合同、场景与判据
  -> T043 D 路线复批 -> T044 测量登记 -> T045 D 实现 -> T046 唯一候选批次
  -> T011 向量收益签收 -> T013 整体验收与独立归档
```

**调度规则。** 默认按卡号从 T015 递增，最后依次验 T011、T013。首个独立修复是 T016–T018，首个 R5 端到端切片是 T023–T028。T012 已交付读流与复评基础，不等 T011 完卡。若 R5 待批，仍可在 T018 后串行推进 T037 的旧路径 profile、T039–T042 中不依赖新库的合同与反证；缺真实路径的部分不勾选。T046 只采一批，T011 先读，T013 再独立复判。

**授权规则。** T015 可先做只读复核。T016 前确认纠错授权，T019 前确认接口候选及向量范围；T022 仅签接口，T023 前须另取得对应执行能力的开发与验证许可。生产执行权限不由接口或测试自动授予。未授权、缺件或依赖失败就在该卡记录阻塞；不得把 §6 的技术意见当作正式签字。

**实施与测试。** 不并行开卡。主 agent 负责独立测试、反证与验收，实施交给对应子 agent。卡内可分工：US1 的 ELF 反例与 Loader 实现、US2 的背压激励与数据面、US3 的原始流判据与采样器分别独立准备；共享顶层、注册表、生成器、封印由该卡唯一 owner 集成。通过后单独提交，再开始下一卡。

**签收边界。** 先锁独立规格、预期拒绝原因和对照，补齐实现及直接消费者，再用真实守卫变异证明测试能失败。结构见证、数值正确、形式化证明、性能达标分别记录。未登记不得测候选；诊断或授权功能验证不得补作候选。桥接扩槽、W1 提前退还、未批准的新模式均须另审，不随 R5 自动开启。

## 需求、反例与责任映射

- **AT-01 · CU-03**：T006/T007 → T025、T034、T036。N=3 同 Task 双实例须有有效 MAC 共同拍；N=2 超额无部分授予。
- **AT-02 · CU-03/04**：T014 → T034–T036。分列 `1+1`、`2+1`、`2+2`；不能按 Context 固定切池或只验持有位。
- **AT-02a · CU-03**：T003/T006 → T029、T034。持一等二、跨 owner 等待、后发 producer/END 和阻塞旧组释放均须被拒。
- **AT-02b · CU-04**：T008 → T031、T035–T036。逐实例算排同拍，旧读出受阻不能提前复用。
- **AT-03 · CU-01/02**：T003–T005 → T023–T028。非内置程序、纯矩阵、两种 ReLU 和正式短尾同入口；跳过指定变换不得发布。
- **AT-04 · CU-05**：T004/T005 → T024、T032。缺可信策略不启动；新类不等 mover，同一搬运不可重复提交。
- **AT-05 · CU-05/06**：T004/T005 → T026、T032–T033。别名等待、非冲突前进，延迟旧写或最后读响应不得破坏结果。
- **AT-05a · CU-04/06**：T008/T009/T012 → T029–T031、T036、T041。长 K 片间重叠与三独立块三交集分验；错实例或相邻拍拼接失败。
- **AT-06 · CU-07**：T012 → T018、T037–T038、T043–T046、T011。纯向量与融合均须逐 owner 见证；串行或仅增队列不得过门。
- **AT-07 · CU-01/03–07**：T010/T014 → T017、T033、T035–T036、T045。双侧取消、满载、同号换代、迟到写与终态信用均须闭合。
- **AT-08 · CU-08**：T001/T012 → T015、T039–T044、T046、T013。拒绝伪登记、缺行、挑样、错窗、混批和不等资源比较。

## Phase 1：建立本轮证据基线

- [x] T015 对照 [§0](W7_Perf_v2_and_T002_R5_Proposal.md#L6) 与 `H/protocol/cu_freeze.py` 完成[证据基线核查](guides/T013.md#t015-历史证据的复用边界)。[收据](../../out/coral_nexus/T015/review-D0A237/receipt.json)可独立重算；四库、19 包、冻结差异、24 个跳过节点及缺件均已登记。只签核查完整性，30 条分账异常仍判功能失败，E3 不评估。已获 T016–T018 原合同纠错许可，不含 R5 解封、D 或性能签批。

## Phase 2：原合同纠错，再冻结 R5 接口

**出口一：修复旧合同下的正确性，不等 R5。** 以 [§2、§3、§5 的评审](W7_Perf_v2_and_T002_R5_Proposal.md#L196)为准，不采纳原草案的“两行修复”或收益预测。

- [x] T016 在 `H/verification/checkers/cu_workloads_check.py` 与 `H/verification/checkers/test_cu_workloads.py` 取消零值豁免，按调度、准入及原始退休流独立核对每代 VME/RVV。历史 8 个错误窗口的 30 条异常逐一拒绝，15 个对照窗口通过。见[复判与反例](guides/T013.md#t016-逐代核对分账)。只签检查器，不代签 T017 硬件修复。
- [ ] T017 在 `H/verification/unit/w2/tb_native_flags.sv` 建立代次与迟到反例，经 `H/patches/file_owners.yaml` 登记 W2/W3 编号补丁，用已有 `NativeRobIdentity` 恢复完整父身份。核对 `H/rtl/top/vme_native_engine.sv`、`H/rtl/vme/vme_flags_window.sv` 的 RVV、单 VME、多实例独立返回；在 `H/verification/formal/cu/check_leaf.py` 工作流中验证代次保真与旧代隔离。用同源新库复验旧 A、N=1/2/3/4、双 Context 连续换代及取消；截断 tag 必须再现错误。
- [ ] T018 在 `H/verification/checkers/rvv_service_check.py`、`H/verification/checkers/cu_workloads_check.py` 和 `H/verification/checkers/test_rvv_service_check.py` 按真实逐 lane 字段重算 dispatch、RS、FALU、结果 FIFO 与 ROB 授权。以原 4K 流的有请求无授权拍反证默认零；未知来源标缺证，不用空档推算扩宽时间。更正 `guides/T011.md` 的诊断，保留原观测和解释差异。

**出口二：T002 修订 5 只签接口。** [§8.2–8.7](W7_Perf_v2_and_T002_R5_Proposal.md#L274) 的逻辑语义与 §8.8 的观测字段共同评审；[早期能力草案](contracts/target-capabilities-review.yaml)不代替 R4 正式目标。签前只准受限的生成、暂存、证明与拒绝试验。

- [ ] T019 在 `H/protocol/cu_program_policy_v3.yaml`、`H/protocol/cu_exec_v3.json`（均新增）定义显式 v3 策略、执行投影、视图使用期、最终值、模式族、分片、可回收身份及独立观测版本。引用 [data-model.md](data-model.md) 的 `TargetCaps.instance_count`、`TargetCaps.profile`、`ProgramPolicy.identity`、`ProgramPolicy.entry_class`。给出静态选择域、最坏在途数、非暂停返回、回绕、策略 7,888 B、双槽 text 和表的独立容量推导；未批准编码不分配。
- [ ] T020 在 `H/scripts/lib/cu_targets.py`、`H/scripts/lib/gen_cu_caps_table.py` 和 `H/verification/contracts/test_cu_targets.py` 实现候选生成与独立校验，用已分配载体和独立 known vectors 检查两次生成字节一致、Python/C/SV 一致、上限与上限加一。新增 `H/verification/formal/cu/R5Capacity.lean`，冻结并独立重放容量、身份无碰撞及预留加占用上界；不从物理索引位数推导满载计数。
- [ ] T021 在 `V/cosim/cu_abi.py`、`V/cosim/cu_exec_projection.py`、`H/sim/cabi/cu_exec_bind_check.c` 和 `V/tests/test_cu_setup_abi.py` 对照独立目标、库回读与收据，验证两槽整表原子暂存。错序、错库、错 epoch、截断、混版、仅坏 B 槽均不能改变原槽或退休指令。旧 CS1 G1 v13、R2/R3/R4 原字节与拒绝路径不变；不得向 PROGRAM text 塞元数据。
- [ ] T022 在 `H/protocol/cu_freeze.py`、`H/verification/contracts/test_cu_freeze.py` 显式识别 R5，未知修订、缺签、同人双签、换摘要均拒绝。交付增量清单和签前证据；由容量与操作语义、兼容性两名独立评审人核对相同候选与证据，获批后才新增 `H/protocol/CU_PROTOCOL_FREEZE.v5.json`。旧 G1、`G1 --scope cu` 分跑；缺批保持阻塞，不代签生产执行、D 或 W7。

## Phase 3：US1 可编程入口与发布（P1）

**目标与独立验收。** 依赖 T022 和对应开发许可。按[程序合同](guides/program.md)用同一正式路径运行新算式、直接输出、原地与非原地融合、真实短尾。只给输入也能执行；给独立 oracle 才能核对最终 Y 与分账 flags，不依赖 D 或性能阈值。

- [ ] T023 [US1] 在 `V/tests/test_cu_package_build.py` 构造双槽重链接和重封坏包；在 `H/scripts/lib/cu_kernel_build.py`、`V/package/cu_policy_contract.py`、`V/package/cu_frame.py` 实现 v3 封包和独立 Loader 重放。由实际 ELF 与控制面核对入口、栈、资源、模式、程序序和绑定；未知规则、跨槽借权或仅改摘要不得通过。
- [ ] T024 [US1] 在 `V/cosim/cu_exec_abi.py`、`H/sim/cabi/cu_exec_n1_provider.inc`、`H/rtl/top/cu_exec_tables.sv` 与 `H/rtl/top/cu_exec_integration.svh` 接入已批 v3 执行表。用 `V/tests/test_cu_exec_projection.py` 和实库核对同槽 READY、同代 Frame、完整策略和 W1 信用，缺一项零进入。验证旧 mover 与新 UCE 互斥、无输入预填、无隐式版本降级。
- [ ] T025 [US1] 在 `V/cosim/cu_launch.py`、`V/cosim/cu_execution.py`、`V/cosim/cu_tasks.py` 分离输入适配、共享执行与离线判定。用 `V/tests/test_cu_multi_run.py` 验未登记算式、零矩阵需求、N=3 仅申请一台及同 flags 不同结果；固定槽位、三链交替和辨识数据只约束相应试验。无 oracle 只导出真实字节与终态，错权限或长度仍拒绝。
- [ ] T026 [US1] 在 `V/package/cu_progress.py`、`V/tests/test_cu_progress.py` 按[§8.3](W7_Perf_v2_and_T002_R5_Proposal.md#L286)逆查每段输出的有序值变换和版本；按 [data-model.md](data-model.md) 的 `OutputChain.key` 关联逐行来源。让 `H/kernels/library/cu/cu_matmul_pure_v2.S` 对应的新封印程序去掉恒等后处理；保留中间 BF16 舍入、END/WAIT、最终 store 可见性、源读结清及 L2 交付双重覆盖。拒绝错常量、错行、空洞、跳过 ReLU、陈旧 ACK 和提前发布。
- [ ] T027 [US1] 从 `H/protocol/w5_c048_mode_tables_v1.json` 引用 `c048_tm12`，联动 `V/package/cu_progress.py`、`V/cosim/cu_exec_projection.py`、`H/rtl/top/vme_native_engine.sv` 的单实例和多实例父授权。B/C 以 VRF 来源跑 `12×11×5`，核对 120/110 B 输入、660 有效 MAC、12 行共 264 B 输出；非法模式、额外 K 步、掩码污染、少列与哨兵越界均拒绝。`16×16×6` 不可代替。
- [ ] T028 [US1] 按 `H/verification/formal/cu/check_leaf.py` 验证实际入口、选择与发布保护，按 `H/verification/checkers/cu_execution_check.py` 和 `V/tests/test_cu_onetile_run.py` 复核 AT-03/04。提交同源新库的纯矩阵、两种 ReLU、非内置程序与短尾正反例；变异绕过发布或错代保护必须失败。此处只签 US1 功能切片。

## Phase 4：US2 分片、子区与多实例流水（P1）

**目标与独立验收。** 在 T028 已验证的路径上，先证明一个输出能跨多片 K 正确累加，再证明三块同实例流水。复用和回收分别延迟最后一次读、消费、读出和远端应答；同时验证 N=2/3/4 不串 owner，不要求每拍满载。

- [ ] T029 [US2] 在 `V/package/cu_operand.py`、`V/package/cu_progress.py` 以显式来源替代按事件边猜预装，保留旧策略语义。按 [data-model.md](data-model.md) 的 `OperandGroup.binding` 与 `OutputChain.key` 区分片序号、链、组代次和 AM；在 `V/tests/test_cu_package_build.py` 验共享只读 A、短末片、缺 K、重复 K、错误侧、歧义目的和 WAIT 阻塞旧组释放。执行表不得按 K 重复铺行。
- [ ] T030 [US2] 在 `H/rtl/memory/cu_operand_ingress.sv`、`H/rtl/vme/cu_operand_store.sv`、`H/rtl/top/cu_exec_tables.sv` 及 `H/rtl/top/cu_exec_integration.svh` 用已授权读位置、实际区间、进度与授予锁存每个消费者。区分末读交接、组内有效写、对应末步 VMERT、AM 最后结清；移除新路径固定 1,024 B 和第 15 步释放假设。用 `H/rtl/vme/unit/tb_cu_operand.sv` 延迟或重放旧片，不得重复推进或提前覆盖。
- [ ] T031 [US2] 在 `H/rtl/top/cu_probe_inc.svh`、`H/sim/cabi/cn_cu_probe.inc`、`H/verification/checkers/cu_pipeline_check.py` 接入已签观测，按 [data-model.md](data-model.md) 的 `EdgeRecord.edge`、`EdgeRecord.kind` 保留同拍多事件。用 `H/kernels/bindings/cu_dense_k256_pair_n3.yaml` 对应的 v3 包实跑共享 A、每链 8 片、128 个 TK2 步、一次 seed/drain、65,536 有效 MAC，另跑合法短末片。须有实际预装与计算共同拍，`l_fires=0` 不通过；按 `H/verification/formal/cu/check_leaf.py` 独立验证末次消费前禁止复用。
- [ ] T032 [US2] 在 `V/package/cu_progress.py`、`V/package/cu_frame.py`、`H/rtl/top/cu_tile_issue.sv` 支持 [data-model.md](data-model.md) 的 `Move.key`、`Move.range` 对应的有界动态选择。Loader 证明所有可达选择，硬件复核实际双端偏移、长度、方向、权限、代次和 token；背压期间快照稳定。用 `V/tests/test_cu_progress.py` 和同一 ELF 两份输入选择不同子区，零长度、回绕、错代、越界和缺参均零部分搬运。
- [ ] T033 [US2] 在 `V/package/cu_frame.py`、`H/rtl/top/cu_move_ledger.sv`、`H/rtl/memory/cu_operand_ingress.sv` 按实际 backing 与最后使用者允许 input 安全转 scratch。验未知别名、同址延迟旧读、旧 store 未可见、跨名别名、相邻不重叠和取消后换代；不扩大 L2 权限或提前释放物理 Frame。以 `H/verification/formal/cu/ledger/replay.py` 的独立时序方法补充区间互锁固定目标，分别提交 AT-05 正反例。
- [ ] T034 [US2] 在 `V/cosim/admission.py`、`H/rtl/vme/vme_phase_group.sv`、`H/verification/checkers/test_cu_quota.py` 核对 [data-model.md](data-model.md) 的 `TaskBudget.owner`、`TaskBudget.pairs`、`PhaseGrant.demand`、`PhaseGrant.instances`。保留整组公平授予，区分 `WAIT_CAPACITY`、物理忙和空闲；N=3 两个双实例需求先后授予，验证 A 转 RVV 后 B 的真实等待。禁止持一等二、跨 owner 依赖及等待后发 producer/END；不提前退 W1 信用。
- [ ] T035 [US2] 在 `H/rtl/top/cu_tile_issue.sv`、`H/rtl/top/cu_move_ledger.sv` 和 `H/verification/checkers/cu_terminals_check.py` 按 [data-model.md](data-model.md) 的 `Terminal.key` 验 W6 持久终态、匹配 WAIT、取消与回收。对冻结规格独立证明 owner 隔离与信用守恒；连续换代覆盖迟到写、flags、同槽旧事件及回绕，`reserved + occupied` 不超过 `2N + 8`，保持 Group fail-stop，无超时回收。
- [ ] T036 [US2] 在 `H/verification/checkers/test_cu_am_rotation.py`、`H/verification/checkers/cu_multi_check.py` 与 `H/verification/checkers/cu_pipeline_check.py` 复验 AT-01/02/02a/02b/05a/07。实跑 N=2 `1+1`、N=3 同 Task 双链与 `2+1`、N=4 `2+2` 及双侧取消；逐实例验旧 AM 读出与新计算同拍、单侧受阻对端前进。分别见证 MFE 填充重叠和 C2 装入、C1 计算、C0 读出同一原始拍，拒绝相邻拍、错代、跨实例拼接。

## Phase 5：US3 先诊断供数，再验收有效吞吐（P2）

**目标与独立验收。** T037–T042 用原版 RVV 及授权功能数据完成诊断和判据，不能因 D 未获批停止 profile 工作。诊断不能代替候选测量。T043 汇合 T036 的功能结果和 T037–T042 的证据，获批后才推进 T044–T046；纯 RVV 和融合必须同时满足登记要求，不能仅靠扩队列或提升阶段指标关闭 T011。

- [ ] T037 [US3] 在 `H/rtl/top/rvv_service_probe_inc.svh`、`H/sim/cabi/cn_rvv_service_probe.inc` 和 `H/verification/checkers/rvv_service_check.py` 关联真实 PC、uop、owner、桥前请求、`H/rtl/memory/vec_dbus_bridge.sv` 受理、bank 接受与返回。对照单/双 Context、同/异 bank、单侧延迟，按有效元素和实际握手定位等待；单槽前排队不算桥上并发。桥瓶颈另交设计评审，不在本卡扩槽。
- [ ] T038 [US3] 按 §3/§6 的顺序，在 `H/kernels/library/elementwise/rvv_fadd_4096.S` 与 `H/kernels/library/cu/cu_multi.inc` 对应的独立候选程序评估合法 BF16 向量扩宽。用 `H/verification/oracle/rvv_kernel_scenarios.py` 验 NaN、符号零、舍入、尾掩码、配置与 flags。C/D 锁相同优化程序，不能把软件收益记给 D；若需新指令或 profile，先退回授权。高算存比流须另登记且仅作诊断。
- [ ] T039 [US3] 在 `H/verification/contracts/cu_perf_observation_contract_v2.yaml`（新增）与 `H/verification/contracts/test_cu_validation_cases.py` 定义新版登记、证据和拒绝规则。区分端到端、阶段、结构流量；锁定有效工作、全部实例峰值推导与饱和微核、排队、冷热、稳态边界、比值算法和退化项。保留 v1 的禁令和 `NOT_EVALUATED`；无独立依据不登记 §4 候选数值。
- [ ] T040 [US3] 在 `H/scripts/lib/cu_validation_cases.py`、`H/verification/checkers/test_cu_workloads.py` 和 `H/verification/checkers/cu_workloads_check.py` 接通五项正式负载。`dense_steady` 16 块分开同 Task 双链和双 Context，按身份与 epoch 排除冷装，交错预取做等条件独立对照；`short_tail` 分开单波与含间隙批窗；`fused` 的非融合 A 在同一运行读取实际落入 L2 的 C 并核对流量；`dual_contention` 报绝对时间与相对各自单跑之和；`rvv_steady` 单/双 Context 按有效输出元素计数。
- [ ] T041 [US3] 在 `H/verification/checkers/cu_ablation_check.py`、`H/verification/checkers/test_cu_ablation.py` 验固定 N=3、同端口与工作量的调度消融。串行无跨块重叠，仅输入只有 `L∩M`，仅 AM 只有 `M∩D`，双开须有三交集。按 `[接纳,L0)`、`[L0,D2]`、`(D2,ACK]` 闭合总窗，另报连续块间隔。不得称物理减半或用阶段变快掩盖整窗退化；另补 B 串行与双缓冲对照。
- [ ] T042 [US3] 从 `H/verification/cu_gates.py` 分派独立 v2 复评器，复用 `H/verification/checkers/cu_regrade.py` 和 `H/verification/checkers/test_cu_gates.py`。先核签批、必测分母和运行身份，再从原始事件重算功能与 E3，拒绝 runner 自报结果。检验阈值两侧与等号、伪审批、缺样、错窗、冷热混用、跨批拼接、功能失败却性能达标；旧 v1 仍拒绝性能请求。
- [ ] T043 [US3] 根据 T037–T038 在 `guides/T011.md` 交付供数、派发、执行、回写瓶颈的区分证据与 D 专项评审。仅持续可发且排除 LSU/VRF/ROB/返回瓶颈后才考虑四路 FALU；无依据保留负面结果并阻塞 D，不把诊断流换成验收负载。获独立批准后由 `H/scripts/lib/gen_targets.py` 生成新授权的 D 身份与服务预算，不修改旧目标来取得执行权。
- [ ] T044 [US3] 在 `H/verification/matrix/cu_prereg_v2.yaml`（新增）和 `H/scripts/lib/cu_validation_cases.py` 固化五负载、四格、A/B/C/D、N=2 及功能行适用性。测量负责人与集成评审人独立签封吞吐增益、最低利用率、短尾退化界及外部依据、工作集、能力摘要、调度和统计规则。仅对不可观测的旧 A 指标标 `N/A`；空值、自批、事后选阈值或缺 D 授权均禁止启动候选。
- [ ] T045 [US3] 按获批方案经 `H/patches/w3/series` 与 `H/scripts/handlers/build_config_stage.sh` 接入真实 D 执行服务、VRF、ROB、flags 和取消。用 `H/verification/unit/w3/test_w3_rvv_at06.py` 验有效并行与原版回归，独立证明授权、回写及 flush 隔离；仅扩队列、饥饿、丢结果、错 owner 和漏清变异必须检出。实际库能力必须匹配 T044，漂移退回复批。
- [ ] T046 [US3] 通过 `H/scripts/lib/cu_validation_cases.py` 的 `prepare/run/grade` 按签封清单启动全新完整批次，汇合旧功能基线与全部 11 个 AT 行，分列 N=3/N=4。冷、热每配置各三次，热须同驻留身份和 epoch，保留失败行与中位数。比较首接纳至最后必需 Y 的 L2 写 ACK、稳态与全部配置实例利用率；提交只读索引、原始流与独立报告。任一必测项未过均不得以旧样本补齐。
- [ ] T011 [US3] 按 [开发指南](guides/T011.md) 用 `H/verification/checkers/rvv_at06_check.py` 复核 T046 同批 C/D 的 4,096 元素加法和融合结果、逐 owner 有效执行与 VME/RVV 同拍、背压对端前进、取消和分账 flags。两负载均达到批准口径才签 RVV 增益；原版 AT-06 r2、单元并发和软件扩宽均不代签。

## Phase 6：最终集成与离线交付

- [ ] T013 按 [开发指南](guides/T013.md) 用 `H/scripts/lib/cu_validation_cases.py`、`H/verification/cu_gates.py` 独立复核 T046 完整分母和 T011 结论。旧 G1、CU 接口、功能 E0–E2、性能 E3 分列；在空目录断网只读重算顶层收据并比字节，删件、篡改、换 owner、混批、正常窗替换为扰动窗均须拒绝，恢复后复判一致。更新 `quickstart.md` 与交接索引，无缺件、无未解释跳过且所有必过门通过才关闭。

## 每卡交接纪律

- 依据[章程的形式验证条款](../../.specify/memory/constitution.md#L52)，每张硬件卡先冻结独立可执行规格、环境假设、状态对应和反例，再导入实际生产 RTL（Chisel 先展开）。固定目标只有经独立 checker、冷重放、来源与公理审计才可记 `PROVED`。不支持的时序目标记 `BLOCKED`，单列有限差分、背压仿真和变异，不能替代未完成的证明。不得修改 `LeanHardware/` 或 `upstream/`。
- 按 [quickstart.md](quickstart.md) 使用锁定环境、真实配置和新目录 `out/coral_nexus/Tnnn/<fresh-attempt>/`；编号补丁登记所属 series、总 series 与 owner。保存 `cn sources verify`、对应注册套件和调用方结果；按节点 ID 在锁定容器补跑 ABI 跳过项，不把未执行计为通过。
- 每卡记录变更、命令、退出码、预期与实际、原始件相对路径及摘要、缺口和下游可用范围。RTL 运行绑定物化树、库、双槽 ELF、输入和 oracle；normal/passive 逐项对齐输出、退休、flags 和可比窗口，保留原始 DUT 拍、反汇编和 Perfetto。输入非法、缺件、功能错误分别记 `input error`、`INCOMPLETE`、`FAIL`；超时不作受控拒绝。通过后更新本清单及对应指南，只提交本卡范围。
