# Coral Nexus 单 Tile 有效算力：SpecKit 任务与交接顺序

**当前状态：路线 A（A/B/C 无 D，`facts_only`，`E3 = NOT_EVALUATED`）已收口；原 D/E3 路径挂起。** 原 46 卡中已签收 40 卡、6 卡（T043/T044/T045/T046/T011/T013）因依赖硬件 D 变体或正式 E3 性能签收而保持 `[ ]` 未勾选（原合同与 E3 验收标准不变，未降级、未豁免）；新增路线 A 收口 4 项（[T044-A / T046-A / T013-A / T047-A](#路线-a-收口abc-无-dfacts_onlye3--not_evaluated)）均已独立复判并归档。RVV 算力扩展及硬件 D 探索已完整归档至分支 `archive/rvv-opt-t043` / 标签 `archive-rvv-opt-t043-20261217`（commit `6633920`）。依据 [spec.md](spec.md)、[plan.md](plan.md) 与 [W7 / R5 提案](W7_Perf_v2_and_T002_R5_Proposal.md)：§0–4 区分实测与可采结论，§5–7 保留决策依据，§8 取代四项打包解封。**排入任务不等于批准接口、执行或性能阈值。**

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
- [x] T017 通过 `H/patches/w2/1101-native-flags-packed-tag.patch` 修复完整父身份。旧 A、N=1/2/3/4 同源新库的两 Context 换代及 N=4 双侧取消通过，旧 A 和 N=1 同输入复现截断。仅生产导出组合逻辑 `PROVED`，完整窗口时序导入 `BLOCKED`、另验 1,280 组。见[验收与复跑](guides/T013.md#t017-生产路径的父身份与换代)。
- [x] T018 按真实逐 lane 握手重算。历史单/双 Context 4K 旧切段的派发受阻由 0/0 纠正为 384/149 拍；结果 FIFO 入口阻塞为 0/0，扩宽耗时缺证。见[诊断、反例与归档](guides/T011.md#t018-按握手复判-4k-诊断)。`9e8a5f6f` 的[补验收据](../../out/coral_nexus/T018/gates-9e8a5f6f-fiuUh7/registered-Ox7sfx/receipt.json)：sources 221 项、注册 W7 667 项通过；与定向测试去重后 671 项通过、无跳过。不代签 T011、D 或性能结论。

**出口二：T002 修订 5 只签接口。** [§8.2–8.7](W7_Perf_v2_and_T002_R5_Proposal.md#L274) 的逻辑语义与 §8.8 的观测字段共同评审；[早期能力草案](contracts/target-capabilities-review.yaml)不代替 R4 正式目标。签前只准受限的生成、暂存、证明与拒绝试验。

- [x] T019 已获接口候选和验证向量准备授权。[策略 v3](../../hardware/coral_nexus/protocol/cu_program_policy_v3.yaml)和[执行投影 v3](../../hardware/coral_nexus/protocol/cu_exec_v3.json)定义使用期、最终值、模式、分片、可回收身份、独立观测版本及三种容量。见[推导、反证与归档](guides/T002.md#t019-修订-5-的接口候选)。仅候选，不授予执行。
- [x] T020 四个候选目标的生成、独立核对和 Python/C/SV 上界测试通过，固定容量和身份规格已冷重放。见[检查、反例与归档](guides/T002.md#t020-候选生成与抽象容量证明)。不代签实现等价或执行授权。
- [x] T021 [实库双槽原子暂存](guides/T002.md#t021-实库双槽原子暂存)通过四个目标的独立身份、表回读、两槽错误反证及七个驻留边界。零退休，不授予执行。旧版协商与拒绝路径单列回归。
- [x] T022 [修订 5 仅签接口](guides/T002.md#t022-接口复批与兼容性纠错)。首轮拒绝后修复旧 helper 门与混版 bind，重建实库，两域重新审核同一新证据。旧 G1、`G1 --scope cu` 分别通过，保留原封印和预审失败记录。不代签生产执行、D 或 W7。

## Phase 3：US1 可编程入口与发布（P1）

**目标与独立验收。** 依赖 T022 和对应开发许可。按[程序合同](guides/program.md)用同一正式路径运行新算式、直接输出、原地与非原地融合、真实短尾。只给输入也能执行；给独立 oracle 才能核对最终 Y 与分账 flags，不依赖 D 或性能阈值。

- [x] T023 [US1] 已获 T023–T036 的单 Tile 开发与验证许可。v3 包在四个目标上经[双槽重链接和独立复算](guides/program.md#t023v3-封包与独立装载)。5 对程序逐字节重建一致，10 次跨槽借证均拒绝；17 类坏包与 3 个生产守卫变异通过反证。只签包和 Loader，不签执行权、最终值等价或性能。
- [x] T024 [US1] [v3 执行库与入口授权](guides/program.md#t024执行库与入口授权)通过四个目标、九组 normal/passive 逐拍复核。分别暂扣同槽 READY、W1 FINAL、表末字及 Frame 代次匹配，缺条件零进入、释放后正确交付。保留选链阻塞失败样本与修复反证；独立侧流不扩充 v1。仅入口组合门获 RTL 固定目标证明，完整时序导入仍 `BLOCKED`。全仓钩子既有失败单列。
- [x] T025 [US1] [只给输入的执行与离线判定](guides/program.md#t025只给输入的执行与离线判定)：5 组 v3 实库窗口覆盖未登记算式、零需求、N=3 单实例、同 flags 双链与反序双 Task。保留超额申请首轮失败并按真实 W1 回滚复判；拒绝错权限、长度、同目标旧包和交换回包。无 oracle 只交付原始字节和终态，不发 PASS。旧定向约束保留在相应试验。
- [x] T026 [US1] [最终值与交付](guides/program.md#t026最终值与交付)：W5 和 Loader 由双槽 ELF 复算有序值图、逐行来源及 Frame/L2 覆盖。v3 纯矩阵直接 drain 到 Y，融合保留中间 BF16 和 END/WAIT。10 组实库窗口经独立逐位判定，48 个动态反例均被拒绝。v4 进展收据须重新封包，旧 v1/v2 路径不变；不代签短尾和性能。
- [x] T027 [US1] [短尾模式与有效范围](guides/program.md#t027短尾模式与有效范围)：B、C 以 VRF 来源执行 `c048_tm12` 的 `12×11×5`，120/110 B 输入、660 有效 MAC、12 行共 264 B 输出。逐位复判三组输入及分账 flags，实测无效 lane 的 sNaN 不置 NV。4 个授权变异及 63 个记录反例均拒绝。模式组合门 `PROVED`，完整时序导入 `BLOCKED`。不代签预装和性能。
- [x] T028 [US1] [AT-03/04 功能复核](guides/program.md#t028us1-功能复核)：同源新库 11 个正常窗口、6 个读写停顿窗口通过独立复判。重算摘要的错误程序、首拍前缺策略、提前发布、错代及复用旧 WAIT 均拒绝。五个固定组合目标 `PROVED`，另有三份 Lean 反例与四个 RTL 变异。只签 US1 单 Tile 功能，不签整机时序或性能。

## Phase 4：US2 分片、子区与多实例流水（P1）

**目标与独立验收。** 在 T028 已验证的路径上，先证明一个输出能跨多片 K 正确累加，再证明三块同实例流水。复用和回收分别延迟最后一次读、消费、读出和远端应答；同时验证 N=2/3/4 不串 owner，不要求每拍满载。

- [x] T029 [US2] [显式来源与 K 分片](guides/program.md#t029显式来源与-k-分片)：v3 按链区分 VRF 与预装，保持旧版语义。两链共享一次 A 搬入，各 8 片，短尾另验 `2+2+1`；改变片数不扩大执行表。缺 K、重复 K、错侧、目的歧义及阻塞自身进展均拒绝。仅签 W5、Loader 和暂存，不授予物理执行。
- [x] T030 [US2] [预装交接与回收](guides/program.md#t030预装交接与回收)：按授权读、实际区间、进度与授予锁存消费者，分开末读交接、有效写、带标签消费和组回收。短尾与 K=32 实跑，延迟读或消费不提前覆盖，旧返回不重复推进。释放、就绪、模式三个固定目标通过；完整时序导入仍阻塞，不代签长 K 或 AM 回收。
- [x] T031 [US2] [长 K 片间共同拍](guides/program.md#t031长-k-双链的片间共同拍)：同一 Task 两链共享一次 A 搬入，各 8 片、128 个 TK2、65,536 个有效 MAC、4,096 个 L 字和 10 个相邻片共同拍；各一次 seed/drain。串行对照共同拍为 0，合法短末片另验。释放门及其未完成前缀定理通过；实测冷窗较串行多 587 拍，不签吞吐或三块三交集。
- [x] T032 [US2] [有界动态选择](guides/program.md#t032有界动态选择)：同一 ELF 由已完成输入的原始 u16 选择等长子区；Loader 复算每个合法路径并证明域外后缀不可通过。实库核对双端与 Y，错误选择和 12 种定向扰动均无目标搬运。双向提交器穷举、换头背压、缺参、错代与重定向通过。区间门及两个推论已证明，完整提交时序仍受导入限制。
- [x] T033 [US2] 按真实物理区间和最后使用者复用 input 为 scratch，覆盖未知与跨名别名、相邻区间、延迟读写、取消与换代。N=1/3 共 5 组独立复判、6 组反压；不增加 L2 权限或提前释放 Frame。区间叶冷证明 `PROVED`，整机时序仍 `BLOCKED`，不计性能。[交接与重放](guides/program.md#t033frame-输入转-scratch) · [AT-05 正例](../../out/coral_nexus/T033/lifetime-LiZVuQ/at05/positive.json) · [反例](../../out/coral_nexus/T033/lifetime-LiZVuQ/at05/negative.json) · [收据](../../out/coral_nexus/T033/lifetime-LiZVuQ/receipt.json)。
- [x] T034 [US2] [Task 预留与整组授予](quickstart.md#t034区分准入等待实例占用和真实工作)：N=3 两份双实例需求先后获授。A 交还实例后 64 条 RVV `vfmax.vv` 退休时三台均空闲，B 仍在 `WAIT_CAPACITY`，不提前归还 W1。v2 与 R5 分别复判；持一等二、跨 owner 等待和后发 producer/END 反例均拒绝。选择器冷证明通过，完整仲裁器时序仍 `BLOCKED`；不计性能。[收据](../../out/coral_nexus/T034/quota-izi2oN/receipt.json)。
- [x] T035 [US2] [按键归还终态信用](guides/T010.md#8-t035按键归还终态信用)：W6 实存、匹配 WAIT、取消与连续换代，覆盖错源回包、迟到写与 flags、同槽旧事件和标签耗尽。8 个中断窗口 55 个受理动作全部落盘，保持 Group fail-stop。真实账本与 Task 终态台架验满 16 项；身份、信用与排空门冷证明通过，逻辑信用守恒经归纳证明，整机时序仍 `BLOCKED`。[收据](../../out/coral_nexus/T035/terminal-jopQii/receipt.json)。
- [x] T036 [US2] [逐实例复验共同拍和背压](guides/T009.md#t036逐实例复验共同拍和背压)：AT-01/02/02a/02b/05a/07 共 36 对冷启动；先区分 N=2 对端接收与交付，再验证 N=3 和 N=4 的跨 Task 有效工作、双向取消和信用回收。三块流水严格同一原始行，错拍、错代与跨实例拼接均拒绝。整机时序仍 `BLOCKED`，E3 未评。[收据](../../out/coral_nexus/T036/overlap-yrNJjw/receipt.json)。

## Phase 5：US3 先诊断供数，再验收有效吞吐（P2）

**目标与独立验收。** T037–T042 用原版 RVV 及授权功能数据完成诊断和判据，不能因 D 未获批停止 profile 工作。诊断不能代替候选测量。T043 汇合 T036 的功能结果和 T037–T042 的证据，获批后才推进 T044–T046；纯 RVV 和融合必须同时满足登记要求，不能仅靠扩队列或提升阶段指标关闭 T011。

- [x] T037 [US3] [原版 RVV 供数诊断](guides/T011.md#t037-生产向量桥与供数诊断)通过。4K 单跑 131,516 个操作数等待拍中，122,748 拍位于 `lhu` 发射与依赖移位发射之间。真实单槽桥的异 bank 双向对照中，单侧延迟 192 拍，对端桥前等待均增加 192 拍；峰值仍一笔。未扩槽，不推导 D 收益。[九对冷启动及断网复算](../../out/coral_nexus/T037/supply-Jbhf5t/receipt.json)
- [x] T038 [US3] [BF16 整数扩宽对照](guides/T011.md#t038-bf16-整数扩宽对照)通过。仅授权 `vzext.vf2`、`vsll.vi 16` 的闭合数据流。原版 C2 上 4K 双 Context 接纳至末 ACK 由 219,262 降为 48,582 拍，融合完整窗由 22,251 降为 13,294 拍；均为软件对照。保留旧 62 个包的冻结映射，后续 C/D 绑定同一[软件清单](../../out/coral_nexus/T038/expand-ayCh0d/audits/lock.json)。不授予 D，不评 E3。[收据](../../out/coral_nexus/T038/expand-ayCh0d/receipt.json)
- [x] T039 [US3] [W7 观测合同 v2](../../hardware/coral_nexus/verification/contracts/cu_perf_observation_contract_v2.yaml)通过规则验收。按 owner、驻留身份、epoch 和 L2 写 ACK 逐段闭窗，分开报告排队、阶段及流量；有效 MAC 分母含全部配置实例并须另验饱和微核。每格冷、热各三次，分别取中位数再求比值。无阈值、无候选授权，v1 保持 `NOT_EVALUATED`。[复核范围](guides/T013.md#t039-w7-观测合同-v2) · [收据](../../out/coral_nexus/T039/contract-U3h8mD/receipt.json)
- [x] T040 [US3] [五负载单 Tile 对照](guides/T013.md#t040-五负载单-tile-对照)通过。冷、热各 31 行，真实单会话 A 写回并重读 3 份 C；B/C 实跑 660 MAC 短尾。稠密预取只改请求顺序，保留零共同拍、延迟退化和全部单跑分母。每行各一对，非候选批次、E3 未判。[收据](../../out/coral_nexus/T040/workloads-ffK8bs/receipt.json)
- [x] T041 [US3] [固定容量调度消融](guides/T013.md#t041-固定容量调度消融)通过。原 N=3 四格按真实交付拍验收，双开有 8 个三交集拍，冷窗比串行慢 21 拍、热窗省 563 拍。原 N=1 的 B 对照中，预取与计算每批同拍 512 次。12 对均为诊断，不代替候选测量。[原始件、反例与断网复算](../../out/coral_nexus/T041/ablation-BA9HRW/receipt.json)
- [x] T042 [US3] [独立复评器](guides/T013.md#t042-独立复评器与证据边界)通过读端验收。原版 24 行覆盖 11 个 AT；v2 固定 43 行、冷热各三对，重算每次有效工作和所有在账 W1 持有者。两路同改旧 owner 仍被拒绝。无生产核签、D 或实测校准，旧 N=1 缺掩码不得估算，E3 未判。[断网复算收据](../../out/coral_nexus/T042/regrade-Zd26MJ/receipt.json)
- [ ] T043 [US3] `[路线 A 挂起：D 变体与 RVV 算力扩展已暂停并归档至 archive/rvv-opt-t043（tag archive-rvv-opt-t043-20261217，commit 6633920），原合同与验收标准不变]` 根据 T037–T038 在 `guides/T011.md` 交付供数、派发、执行、回写瓶颈的区分证据与 D 专项评审。仅持续可发且排除 LSU/VRF/ROB/返回瓶颈后才考虑四路 FALU；无依据保留负面结果并阻塞 D，不把诊断流换成验收负载。获独立批准后由 `H/scripts/lib/gen_targets.py` 生成新授权的 D 身份与服务预算，不修改旧目标来取得执行权。
- [ ] T044 [US3] `[路线 A 挂起：无正式性能阈值与 D 授权；A/B/C 无 D 的 facts_only 预登记见 T044-A]` 在 `H/verification/matrix/cu_prereg_v2.yaml`（新增）和 `H/scripts/lib/cu_validation_cases.py` 固化五负载、四格、A/B/C/D、N=2 及功能行适用性。测量负责人与集成评审人独立签封吞吐增益、最低利用率、短尾退化界及外部依据、工作集、能力摘要、调度和统计规则。仅对不可观测的旧 A 指标标 `N/A`；空值、自批、事后选阈值或缺 D 授权均禁止启动候选。
- [ ] T045 [US3] `[路线 A 挂起：硬件 D 变体暂停，未修改 RTL/补丁，原验收标准不变]` 按获批方案经 `H/patches/w3/series` 与 `H/scripts/handlers/build_config_stage.sh` 接入真实 D 执行服务、VRF、ROB、flags 和取消。用 `H/verification/unit/w3/test_w3_rvv_at06.py` 验有效并行与原版回归，独立证明授权、回写及 flush 隔离；仅扩队列、饥饿、丢结果、错 owner 和漏清变异必须检出。实际库能力必须匹配 T044，漂移退回复批。
- [ ] T046 [US3] `[路线 A 挂起：正式含 D 候选批次未启动，E3 = NOT_EVALUATED；A/B/C 无 D 完整测量与 24 行 E0–E2 见 T046-A]` 通过 `H/scripts/lib/cu_validation_cases.py` 的 `prepare/run/grade` 按签封清单启动全新完整批次，汇合旧功能基线与全部 11 个 AT 行，分列 N=3/N=4。冷、热每配置各三次，热须同驻留身份和 epoch，保留失败行与中位数。比较首接纳至最后必需 Y 的 L2 写 ACK、稳态与全部配置实例利用率；提交只读索引、原始流与独立报告。任一必测项未过均不得以旧样本补齐。
- [ ] T011 [US3] `[路线 A 挂起：依赖 T045/T046 的 D 变体对比未执行，RVV 探索已归档至 archive/rvv-opt-t043，原验收标准不变]` 按 [开发指南](guides/T011.md) 用 `H/verification/checkers/rvv_at06_check.py` 复核 T046 同批 C/D 的 4,096 元素加法和融合结果、逐 owner 有效执行与 VME/RVV 同拍、背压对端前进、取消和分账 flags。两负载均达到批准口径才签 RVV 增益；原版 AT-06 r2、单元并发和软件扩宽均不代签。

## Phase 6：最终集成与离线交付

- [ ] T013 `[路线 A 挂起：完整含 D/E3 集成未执行，E3 = NOT_EVALUATED；A/B/C 无 D 断网离线交付见 T013-A]` 按 [开发指南](guides/T013.md) 用 `H/scripts/lib/cu_validation_cases.py`、`H/verification/cu_gates.py` 独立复核 T046 完整分母和 T011 结论。旧 G1、CU 接口、功能 E0–E2、性能 E3 分列；在空目录断网只读重算顶层收据并比字节，删件、篡改、换 owner、混批、正常窗替换为扰动窗均须拒绝，恢复后复判一致。更新 `quickstart.md` 与交接索引，无缺件、无未解释跳过且所有必过门通过才关闭。

## 路线 A 收口（A/B/C 无 D，`facts_only`，`E3 = NOT_EVALUATED`）

在保留全部既有 W7 v1/v2 正式合同、冻结接口、E3 验收标准与硬件边界零改动的前提下，于干净非 RVV 分支 `coral-nexus-multi-vme` 完成 A/B/C 无 D 的完整功能矩阵（E0–E2）、`facts_only` 测量收口、断网离线交付及架构性能分析（已归档 RVV 优化分支 `archive/rvv-opt-t043` / 标签 `archive-rvv-opt-t043-20261217` / commit `6633920`）：

- [x] T044-A 固化路线 A 预登记 [cu_prereg_abc_facts_v1.yaml](../../hardware/coral_nexus/verification/matrix/cu_prereg_abc_facts_v1.yaml)（SHA-256 `ab5a564b7899267e905b16eeafe596da63fa2e56e5d02d11ba3209cb11297de6`，已纳入 `.prettierignore` 字节保护）、研究准备模块 [cu_abc_facts_plan.py](../../hardware/coral_nexus/verification/checkers/cu_abc_facts_plan.py)、独立只读复评器 [cu_abc_facts_grade.py](../../hardware/coral_nexus/verification/checkers/cu_abc_facts_grade.py)（v2.0.0 外部见证与 R1–R4/R6/R9 加固：强制归档外 `--witness`/`--witness-sha256`、独立重算 `subject_sha256`、严格区分 `G1`/`G1_cu` 与 `cu.seal`、完整预登记语义校验、W7 v2 裁决优先级与退出码 `3/2/1/0`、主窗与排队窗并集退化保留、`669` 会话 + `4` 批次/启动 ID 分列）与单元测试 [test_cu_abc_facts_v1.py](../../hardware/coral_nexus/verification/checkers/test_cu_abc_facts_v1.py)。锁死 `perf_verdict: facts_only`、`threshold_evaluated: false`、`e3: NOT_EVALUATED`、`thresholds: null`、`d_variant: suspended`、`route_b_enabled: false` 与禁止理论峰值冒充实测峰值；零修改冻结/v1/v2 合同。
- [x] T046-A 在统一物化树 `b796527e48583167bb6f77f8b30a6a894aa4419720070708426543277a86f5ac` 上重建 8 执行库 + 1 `transport` ABI 库与 56 个包（全部 W6 `release.yaml` 摘要逐字节匹配），于锁定断网只读容器内完成并独立复算：24/24 功能行、11/11 AT 与 10/10 项 W6 发布摘要（E0–E2 全 PASS，含 `affine` 真实未附着 ABI 拒绝）、37/37 A/B/C 活跃行 × 6（222/222 normal/passive 对，含 11 行 B CU `n1_pe_physical_masks` 与 10 行稳态 `524,288` MAC 复核，82 项对照与全部 45 项退化样本保留）、T043-P/Q 双峰值校准（2×24=48 对，经 v2.0.0 全 peer+probe C041↔E2↔PE 父指令时序绑定复核，均实测 `21/24 REACHED` 并保留 3 项 VME2 `i2` 缺口，`utilization_evaluated: false`）、独立 `G1` 与 `G1 --scope cu`（`pass: true`）、锁定容器 `test_cu_setup_abi.py`（60/60 通过、0 跳过）、完整 `checkers/` + `contracts/`（2,529 通过、0 失败）及 LeanHardware 5 项固定目标冷重放（5/5 `PROVED`）。历史 v1 [原始收据](../../out/coral_nexus/T013/abc-facts-a9d5ye/receipt.json)（SHA-256 `d5c14a167df2d52d2964f367544e9b8fdb5686d1f909ac8757b26437aef0dc87`，原样保留）已由 v2.0.0 外部见证复核输出 [abc-recheck-v2/receipt.json](../../out/coral_nexus/T013/abc-recheck-v2/receipt.json)（SHA-256 `e0352e8bfd35820b120a462b1bad46a55db8a14818d24a614d8efcc1aaf9bc66`，`provenance.mode = archived_recomputable_only`、`independent_sampling_proven = false`）。
- [x] T013-A 生成 104 份唯一 ELF 反汇编（零 `<unknown>`）与 52 份经 `trace_processor_shell` SQL 校验的 Perfetto Trace（641,747 条退休点，`1 us == 1 DUT posedge`，退休不作发射），并保留自包含离线归档 `~/.local/share/coral-nexus/archives/T013/abc-facts-a9d5ye.tar.gz`（33,664 成员，888 MB，SHA-256 `3d1e631c3977522022580aa0940be344017ff814ce00d187cdb152c6795970f8`，空目录解包经 `archive.sh replay` 断网只读复算通过）及 10+9 历史负例审计（[offline_controls.json](../../out/coral_nexus/T013/abc-facts-a9d5ye/audits/offline_controls.json)）；新增 v2.0.0 锁定容器逐字节一致复核与 20 组脱离副本 R1–R9 实时反例审计（[challenges_v2.json](../../out/coral_nexus/T013/abc-recheck-v2/challenges_v2.json)）。[交接与复跑](guides/T013.md#路线-aabc-无-d完整功能与-facts_only-测量收口) · [命令入口](quickstart.md#路线-a-断网离线复算与独立复评abc-无-dfacts_only)。
- [x] T047-A 输出独立架构性能分析报告 [Architecture_Performance_Analysis_ABC_v1.md](Architecture_Performance_Analysis_ABC_v1.md)（全部比值由精确有理数单次舍入生成，经逐行键值核验脚本 [abc-recheck-v2/verify_report_numbers.py](../../out/coral_nexus/T013/abc-recheck-v2/verify_report_numbers.py) 与 3 项负例自测全量核验一致），诚实披露 `archived_recomputable_only` 溯源边界与 `669` 会话 + `4` 批次/启动 ID 分列，按 P0–P3 排序瓶颈并严格分离实测事实、架构推断与待验证假设，禁止叠加重叠停顿计数。

## 每卡交接纪律

- 依据[章程的形式验证条款](../../.specify/memory/constitution.md#L52)，每张硬件卡先冻结独立可执行规格、环境假设、状态对应和反例，再导入实际生产 RTL（Chisel 先展开）。固定目标只有经独立 checker、冷重放、来源与公理审计才可记 `PROVED`。不支持的时序目标记 `BLOCKED`，单列有限差分、背压仿真和变异，不能替代未完成的证明。不得修改 `LeanHardware/` 或 `upstream/`。
- 按 [quickstart.md](quickstart.md) 使用锁定环境、真实配置和新目录 `out/coral_nexus/Tnnn/<fresh-attempt>/`；编号补丁登记所属 series、总 series 与 owner。保存 `cn sources verify`、对应注册套件和调用方结果；按节点 ID 在锁定容器补跑 ABI 跳过项，不把未执行计为通过。
- 每卡记录变更、命令、退出码、预期与实际、原始件相对路径及摘要、缺口和下游可用范围。RTL 运行绑定物化树、库、双槽 ELF、输入和 oracle；normal/passive 逐项对齐输出、退休、flags 和可比窗口，保留原始 DUT 拍、反汇编和 Perfetto。输入非法、缺件、功能错误分别记 `input error`、`INCOMPLETE`、`FAIL`；超时不作受控拒绝。通过后更新本清单及对应指南，只提交本卡范围。
