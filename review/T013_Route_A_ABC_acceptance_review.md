# Coral Nexus 路线 A：A/B/C 独立验收评审

**结论：接受本批实测事实与离线归档，暂不建议正式关闭路线 A（`CHANGES_REQUESTED`）。** 原始数据与复算结果一致，但复评器会接受重新标记的功能批次，也会把普通 G1 报告当成 G1 CU 报告。两项 P1 均须修复并通过反例复验。发现的是验收工具缺陷，不是本批数据造假或硬件计算错误的证据。

- 评审日期：2026-12-18。基线：`coral-nexus-multi-vme`，`b9f49bc7d49b8a5c88e5119c44cc11496f10425d`。
- 范围：[路线 A 四项交付](../design/coral_nexus_compute_utilization/tasks.md#L171-L178)，单个 RTL Tile，含 N=2 对照。RVV 硬件优化已停止，不把 D 变体及依赖它的任务列为本次缺陷。保留原版 RVV 功能验证与性能观测。`perf_verdict=facts_only`，`E3=NOT_EVALUATED`，不登记阈值，不批准候选批次。
- 依据：[原始收据](../out/coral_nexus/T013/abc-facts-a9d5ye/receipt.json)、[独立验收收据](../out/coral_nexus/T013/abc-review-hrhed4/acceptance.json)、[架构性能报告](../design/coral_nexus_compute_utilization/Architecture_Performance_Analysis_ABC_v1.md)。`out/` 链接指向本地证据；本文件不改变任务勾选、代码、合同或历史收据。

| 任务                    | 裁决                 | 适用边界                                   |
| ----------------------- | -------------------- | ------------------------------------------ |
| T044-A 预登记与独立复评 | 需修改               | R1–R4：来源、门禁、计划与错误分类          |
| T046-A 功能与测量       | 原始结果通过         | R5：峰值复评还需拒绝跨流时序矛盾           |
| T013-A 离线交付         | 断网复算通过         | R7：提交钩子会改变已封印输入               |
| T047-A 架构性能报告     | 核心数值通过，需修订 | R6、R8、R9：会话计数、归因、小数与退化口径 |

## 验收证据与结论边界

本次从既有原始流重新核算，未重新采集整批 RTL。归档 SHA-256 为 `3d1e631c3977522022580aa0940be344017ff814ce00d187cdb152c6795970f8`。在空目录解包，仅挂载解包根，断网只读复算的收据与交付件逐字节一致。归档包含 33,664 个清单成员，抽取比对的 1,710 个仓库源文件无差异。复算入口见[验证手册](../design/coral_nexus_compute_utilization/quickstart.md#L365-L389)。

| 核验项             | 结果                                                                                                                                  | 证据                                                                                                                                                                                                                       |
| ------------------ | ------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 来源、冻结与门禁   | `sources verify` 233 项；CU 冻结、G1 和 G1 CU 通过；9 个库同源，56 个包、4 项 W6 发布摘要匹配                                         | [来源](../out/coral_nexus/T013/abc-review-hrhed4/sources/sources_report.json) · [冻结](../out/coral_nexus/T013/abc-review-hrhed4/freeze.json) · [构建核对](../out/coral_nexus/T013/abc-review-hrhed4/contract-probes.json) |
| 测试与形式证明     | 定向测试 88/88；锁定容器 ABI 60/60，覆盖主机跳过的 28 项；LeanHardware 五个组合逻辑叶目标冷重放 `PROVED`，不外推到整 Tile 无界时序    | [定向测试](../out/coral_nexus/T013/abc-review-hrhed4/review.xml) · [ABI](../out/coral_nexus/T013/abc-review-hrhed4/recheck-abi.xml) · [五项证明](../out/coral_nexus/T013/abc-review-hrhed4/formal-check.log)               |
| 功能与交付窗口     | 24/24 功能行、11/11 AT 功能前置项通过；37 行 × 冷热各 3 对，共 222 对 normal/passive。74 个中位数、82 项对照、45 项退化与原始事务一致 | [断网复算](../out/coral_nexus/T013/abc-review-hrhed4/offline.log) · [窗口复核](../out/coral_nexus/T013/abc-review-hrhed4/windows.json)                                                                                     |
| 物理工作与派生产物 | 174 对有物理 MAC 观测的样本，复核 2,014,128 条 strip；104 份唯一 ELF 反汇编、52 份 Perfetto、641,747 条退休点一致。退休拍不是发射拍   | [掩码与共同拍](../out/coral_nexus/T013/abc-review-hrhed4/physical.json) · [ELF 与 SQL 核对](../out/coral_nexus/T013/abc-review-hrhed4/derived.json)                                                                        |
| 拒绝能力           | 10 项缺件逐一拒绝，恢复后成员摘要一致；另验证缺重复、复用 nonce、注入 E3、额外服务字段、两路输出或 flags 同时篡改均被拒               | [缺件](../out/coral_nexus/T013/abc-review-hrhed4/omission-check.log) · [语义反例](../out/coral_nexus/T013/abc-review-hrhed4/semantic-control.log)                                                                          |

以上定向复验不等于重新跑完整注册套件。原批 [W7 日志](../out/coral_nexus/T013/abc-facts-a9d5ye/gates/w7/pytest.log)为 1,105 项通过，[contracts 日志](../out/coral_nexus/T013/abc-facts-a9d5ye/gates/contracts/pytest.log)为主机 1,849 项通过、28 项跳过。ABI 补跑按测试 ID 核对，不能把 60 项全部相加。

## 评审意见与复验条件

评级：P1 阻塞正式关闭；P2 影响证据可靠性、可维护性或结论边界；P3 影响展示或未被当前样本触发的统计口径。共 2 项 P1、5 项 P2、2 项 P3。

### R1 · P1：批次与原始采样来源没有独立绑定（T044-A）

[索引生成器](../out/coral_nexus/T013/abc-facts-a9d5ye/build_index.py#L59-L84)从已有 manifest 读取 nonce，同时构造登记与提交记录。[功能段复评](../hardware/coral_nexus/verification/checkers/cu_abc_facts_grade.py#L484-L493)检查两份记录的一致性，但二者可以一起被改写。

- [功能段反例](../out/coral_nexus/T013/abc-review-hrhed4/challenge-functional.log)：同步修改登记与提交身份中的 `batch`、`subject_sha256`、`launch_nonce`，未改原始流，24 行和 11 个 AT 仍全过，事实摘要不变。
- [测量单对反例](../out/coral_nexus/T013/abc-review-hrhed4/challenge-duplicate.log)：把 `short_tail/A_single` 冷态第 1 对复制为第 3 对，仅改两路 manifest、boundary 身份并更新摘要，[逐对检查](../hardware/coral_nexus/verification/checkers/cu_abc_facts_grade.py#L334-L362)通过。这不是对篡改后的 222 对索引做了全量重放。确定性执行的输出相同并不等于重复采样，不能用禁止相同输出代替身份检查。

**复验条件：** 从提交索引外固定采集前清单、每次启动身份与关闭摘要；从可信输入重算 `subject_sha256`。两项反例均须按来源错误拒绝，合法的确定性重复仍须通过。历史批次缺少独立启动记录时，只能称可复算，不能事后补签为已证明独立采样。

### R2 · P1：普通 G1 报告可代替 G1 CU（T044-A）

[门禁复评](../hardware/coral_nexus/verification/checkers/cu_abc_facts_grade.py#L699-L710)核对索引所给摘要，并接受任一成功字段。[双向替换试验](../out/coral_nexus/T013/abc-review-hrhed4/contract-probes.json#L26-L48)中，两个引用都指向普通 G1 或都指向 G1 CU，结果仍为两个 `passed=true`。本批[普通 G1](../out/coral_nexus/T013/abc-review-hrhed4/G1/g1_gate_report.json)和 [G1 CU](../out/coral_nexus/T013/abc-review-hrhed4/G1_cu/g1_gate_report.json)实际分别重跑通过。

**复验条件：** 按[生产门禁](../hardware/coral_nexus/verification/gates.py#L515-L528)校验两份独立 `cn_gate/v1` 报告的 `stage`、`scope`、`exit_code`、`pass` 和全部必需检查。CU 必须有 `scope=cu` 且 `cu.seal` 摘要匹配当前冻结结果。共用报告、互换范围、漏项、子项失败但顶层成功、重签错误 seal 均须拒绝。

### R3 · P2：预登记中的部分声明未校验（T044-A）

[计划加载器](../hardware/coral_nexus/verification/checkers/cu_abc_facts_plan.py#L302-L410)接受了五类[变更](../out/coral_nexus/T013/abc-review-hrhed4/challenge-registration.log)：聚合方式改成取最快值、用布尔值代替整数重复号、错配 provider 配置、清空 W6 发布摘要、清空观测矩阵。这里验证的是加载器接受了不合法声明，不是说当前报告按最快值计算。原登记和四项 W6 摘要实核正确。

**复验条件：** 由外部固定预登记摘要，严格检查字段类型、聚合方式、目标与 provider 映射、W6 摘要和逐类观测要求。上述五项分别重签仍须返回 `input_error`，合法计划保持 37 行、222 对和 41 组冷热对照。

### R4 · P2：功能证据缺失被改判为计算失败（T044-A）

[空证据根试验](../out/coral_nexus/T013/abc-review-hrhed4/challenge-missing.log)中，底层返回 `INCOMPLETE`，[上层](../hardware/coral_nexus/verification/checkers/cu_abc_facts_grade.py#L494-L500)改成了 `FAIL`。归档外层先发现缺件，不能证明独立复评入口的分类正确。

**复验条件：** 按[判定优先级](../hardware/coral_nexus/verification/contracts/cu_perf_observation_contract_v2.yaml#L401-L430)保留底层类别与具体行名。直接走 CLI 验证身份错误、缺件、数值错误分别为 `input_error`（3）、`INCOMPLETE`（2）、`FAIL`（1），完整正例为 0。

### R5 · P2：发射晚于 E2 接受仍能通过峰值复评（T046-A）

[发射记录检查](../hardware/coral_nexus/verification/checkers/cu_peak_run.py#L200-L238)与[物理接受检查](../hardware/coral_nexus/verification/checkers/cu_peak_run.py#L359-L379)之间缺少对同一父指令 E2 接受沿的核对。[单例反证](../out/coral_nexus/T013/abc-review-hrhed4/challenge-timing-2.log)在 `peak_q/cu_peak_tk2_n3_i2` 副本交换相邻两拍的 C041 lane 数组并重签，`ctx1/op_seq=61` 发射由 6015 移到 6016，E2 仍在 6015，单例重放仍通过。原始 48 对校准的 [192 条 MAC 父指令](../out/coral_nexus/T013/abc-review-hrhed4/peak-times.json)均实测 C041 与 E2 同沿。

**复验条件：** 按运行、Context 及代次、`op_seq`、PC 将 C041 关联至 E2，再按完整 tag 和实例关联 PE。至少拒绝发射晚于 E2、跨代、错父和错实例，不能只检查 `issue ≤ PE launch ≤ retire`。不得把本批同沿观察硬编码成所有配置的固定延迟。

### R6 · P2：会话计数和 VME2 瓶颈归因过强（T047-A）

- [报告中的 673](../design/coral_nexus_compute_utilization/Architecture_Performance_Analysis_ABC_v1.md#L21) 是混合标识数。[独立计数](../out/coral_nexus/T013/abc-review-hrhed4/report-check.json#L23-L25)为 444 个测量会话、129 个功能运行标识和 96 个校准会话，共 669 个；另有主批次、启动及 P/Q 两个批次标识。它们可共用去重集合，不应共用会话计数。
- [报告的发射结论](../design/coral_nexus_compute_utilization/Architecture_Performance_Analysis_ABC_v1.md#L279-L280)和[资源归因](../design/coral_nexus_compute_utilization/Architecture_Performance_Analysis_ABC_v1.md#L364)超出了观测范围。Q 的三个 `m=16` 缺口中，MAC 发射间隔为 `4/4/4`，PE 首条带间隔仍是 `4/5/4`。以 TK2 为例，[6016 沿](../out/coral_nexus/T013/abc-facts-a9d5ye/peak_q/cu_peak_tk2_n3_i2/pair/passive/probe/issue_raw.jsonl#L6154) 的 lane 0 仍为 `valid && !ready`。恢复 MAC 发射节奏不等于消除了所有发射阻塞。

**复验条件：** 分列会话数与其他标识数。把输入搬运抢占、路由或仲裁冲突列为待验证假设。只确认额外一拍落在发射至 PE 接受之间；P/Q 各保留 `21/24 REACHED`，不能用理论峰值补齐缺口或计算正式利用率。

### R7 · P2：提交钩子会改写已封印的预登记（T013-A）

隔离检出执行[实际 Prettier 钩子](../out/coral_nexus/T013/abc-review-hrhed4/prettier-hook.log)返回 1。[预登记 YAML](../hardware/coral_nexus/verification/matrix/cu_prereg_abc_facts_v1.yaml)语义不变，但 SHA-256 从 `ab5a564b…` 变为 `7229b087…`，与 [444 份 manifest](../out/coral_nexus/T013/abc-review-hrhed4/format-impact.json) 全部失配。原件未改动。

**复验条件：** 按[已有字节封印惯例](../.prettierignore#L5-L20)只排除这份文件，不扩大忽略范围。隔离重跑钩子，原摘要和 444 份绑定均须保持不变，不追改历史收据。

### R8 · P3：两处小数重复舍入（T047-A）

[冷态双 Context 的两行](../design/coral_nexus_compute_utilization/Architecture_Performance_Analysis_ABC_v1.md#L126-L127)把 `-2167/3646` 显示为 `-0.5944`；从精确分数直接保留四位应为 `-0.5943`。[逐行核对](../out/coral_nexus/T013/abc-review-hrhed4/report-check.json#L13-L22)确认有理数及退化方向未受影响。

**复验条件：** 展示时从分子、分母一次舍入，逐行按基线、候选和温度核对，不以数字在文档任意位置出现作为通过条件。

### R9 · P3：只在入队窗口发生的退化未进入退化清单（T047-A）

[比较器](../hardware/coral_nexus/verification/checkers/cu_abc_facts_grade.py#L418-L438)已计算 `enqueue_latency_regression`，但筛选只看主窗吞吐与延迟。[本批独立复算](../out/coral_nexus/T013/abc-review-hrhed4/windows.json)未发现仅入队窗退化的对照，现有 45 项计数不变。

**复验条件：** 分列主窗与含排队窗口的退化，清单保留二者并集。增加主窗 `100 → 99`、入队至末 ACK `106 → 108` 的反例，应标记仅入队窗退化，不得被主窗收益抵消。

## 可保留的架构结论与关闭条件

定向试验能检出多实例同拍 MAC：N=3 同 Task 双链 75 拍，N=4 双 Context 59 拍（其中跨 Context 52 拍），N=3 `2+1` 共 11 拍（其中跨 Context 6 拍）。本批具有物理掩码观测的 174 对性能样本则为 0 拍。**硬件具备并发能力，但这批负载没有把它转化为多实例同拍计算。** 不能把旧 A 路径的不可观测项记成零。

长 K 双 Context 的 N=2 与 N=3 热整窗均为 180,117 拍，内部稳态窗均为 88,946 拍。B 半区预取对照的 6 个串行窗口均为 0 个 Frame 写与计算共同拍，6 个缓冲窗口各为 512 拍。现有数据支持优先评估多 VME 调度与供数，不证明某个新调度器必然有收益，也不要求重启 RVV 硬件优化。

**关闭前先复验 R1、R2。** 保留旧归档和失败样本，使用独立输入复跑正例与重签反例，附修订后的复评器版本、判定类别、命令、返回码和新收据。R3–R9 逐项记录修复或剩余限制；没有独立来源证据的部分不得升级结论。
