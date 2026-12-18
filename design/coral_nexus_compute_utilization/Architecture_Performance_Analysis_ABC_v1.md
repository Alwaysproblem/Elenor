# Coral Nexus 单 Tile 架构性能分析报告（路线 A：A/B/C 无 D，`facts_only`）

## 1. 执行摘要与权威边界

本报告基于 **路线 A（A/B/C 无硬件 D 变体）** 在统一物化 RTL 树上的完整独立离线复算收据（v2.0.0 外部见证复核收据）生成，为下一阶段架构优化（调度、存储供数、后处理、多 VME 执行与后续 RVV 重启决策）提供可复核的实测基线与瓶颈优先级排序。

| 权威属性                                               | 实测值 / 合同状态                                                                                                                                                                                                                                                                                                                       |
| ------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 裁决口径 (`perf_verdict`)                              | **`facts_only`**（仅事实测量，不设性能阈值）                                                                                                                                                                                                                                                                                            |
| 正式性能门 (`e3`)                                      | **`NOT_EVALUATED`**（保留原 W7 v1/v2 正式合同与 E3 验收标准，未降级、未豁免）                                                                                                                                                                                                                                                           |
| 阈值登记 (`threshold_evaluated` / `thresholds`)        | **`false` / `null`**                                                                                                                                                                                                                                                                                                                    |
| 硬件 D 变体 (`d_variant`)                              | **`suspended`**（RVV 算力扩展及 D 相关工作已完整归档至 `archive/rvv-opt-t043` / `archive-rvv-opt-t043-20261217` / commit `6633920eabb228ef2b879f2a1ab1ffe244898660`）                                                                                                                                                                   |
| 路线 B 开关 (`route_b_enabled`)                        | **`false`**                                                                                                                                                                                                                                                                                                                             |
| 禁止理论峰值冒充实测峰值                               | **`true`**（`peak_p` 与 `peak_q` 均保留 `21/24 REACHED`、`3/24 NOT_REACHED`，`utilization_evaluated = false`）                                                                                                                                                                                                                          |
| 溯源口径 (`provenance`)                                | **`archived_recomputable_only`**（`independent_sampling_proven = false`、`recomputable_from_raw = true`；历史批次 `abc-facts-a9d5ye` 缺少启动前独立见证文件，仅证明可由原始流完整独立复算，不追认为启动前独立抽样证明）                                                                                                                 |
| 统一物化树 (`unified_tree_sha256`)                     | `b796527e48583167bb6f77f8b30a6a894aa4419720070708426543277a86f5ac`                                                                                                                                                                                                                                                                      |
| 路线 A 预登记 (`cu_prereg_abc_facts_v1.yaml`)          | `ab5a564b7899267e905b16eeafe596da63fa2e56e5d02d11ba3209cb11297de6`                                                                                                                                                                                                                                                                      |
| v2.0.0 外部见证复核收据 (`cn_cu_abc_facts_receipt/v2`) | [abc-recheck-v2/receipt.json](../../out/coral_nexus/T013/abc-recheck-v2/receipt.json) · SHA-256 `e0352e8bfd35820b120a462b1bad46a55db8a14818d24a614d8efcc1aaf9bc66`（外部快照见证 `witness.json` SHA-256 `437e168db5d7a0ca0bea86096a44f852f0750c0c938fae69199ee1c9207d1f31`）                                                            |
| 历史 v1 原始归档快照 (`T013-A`)                        | [abc-facts-a9d5ye/receipt.json](../../out/coral_nexus/T013/abc-facts-a9d5ye/receipt.json)（SHA-256 `d5c14a167df2d52d2964f367544e9b8fdb5686d1f909ac8757b26437aef0dc87`）· `~/.local/share/coral-nexus/archives/T013/abc-facts-a9d5ye.tar.gz`（SHA-256 `3d1e631c3977522022580aa0940be344017ff814ce00d187cdb152c6795970f8`，原样保留未改） |
| 完整功能矩阵（E0–E2）                                  | **`PASS`**：**24/24** 行、**11/11** AT 全过、**10/10** 项 W6 `release.yaml` 摘要匹配；严格核验独立 `G1`（8 项，无 `scope`）与 `G1 --scope cu`（9 项，`cu.seal` 匹配当前冻结）                                                                                                                                                           |
| A/B/C 测量分母                                         | **`PASS`**：**37/37** 活跃行（6 个 D 行挂起）、**222/222** 对 normal/passive（冷×3 + 热×3；含 174 对含矩阵可观测 CU 性能对、12 对纯 RVV 无矩阵对与 36 对旧 A `N/A`）、**82** 项受控对照（17 项 D 对照挂起）、**45** 项退化样本全量保留（主窗 45 项、仅排队窗 0 项）                                                                     |
| 全局样本隔离                                           | **9,543** 个唯一原始文件 inode、**669** 个唯一会话/运行 nonce（`444` 测量会话 + `129` 功能运行 + `96` 峰值会话）与 **4** 个批次/启动 ID，合计 **673** 个唯一标识符零混用                                                                                                                                                                |
| 形式验证与 ABI 补跑                                    | LeanHardware 5 项叶级固定目标 **5/5 `PROVED`**；锁定容器内 `test_cu_setup_abi.py` **60/60 通过，0 跳过，0 失败**                                                                                                                                                                                                                        |

> **方法论与认识论纪律（严格执行）：**
>
> 1. 所有时间指标均为 **DUT 时钟上升沿数（DUT posedge）**，不代表芯片主频（Fmax）、面积、功耗或 PPA；`group_cycles` 从不换算为 DUT 拍。
> 2. 派生 Perfetto Trace 中的指令点仅代表 **退休拍（retirement）**，不可直接等同于发射拍（issue）；`peak_p/q` 中的 `issue_edges` 另由硬件 C041 发射探针独立捕获，并在 v2.0.0 复评器中逐父指令（覆盖全部 peer 与 probe，N=1 与 N≥2）交叉验证 `issue_edge <= e2_edge <= pe_launch_edge <= retire_edge`。
> 3. **禁止将重叠的资源计数或等待原因直接相加**（例如操作数停顿 `half`/`operand`/`order`/`vector` 之间、以及与 MFE/RVV/VME 活跃拍之间存在并行重叠）。
> 4. 第 5 节每条瓶颈分析均严格区分 **【实测事实】**、**【架构推断】** 与 **【待验证假设】**，不混写、不外推；所有比值小数均由精确有理数单次舍入生成（无二次舍入误差）。

---

## 2. 37 行 A/B/C 冷/热完整实测总表

37 行在统一 8 执行库上各采冷×3、热×3（共 222 对 normal/passive）。实测三次重复在全部 37×2=74 格中均为完全确定性重复（`rep1 == rep2 == rep3`）；每行同时保留 `task_window_edges`（首个接纳沿至末次必需 Y 写 L2 ACK 沿，含两端）与 `enqueue_through_ack`（含排队/预热栅栏）。

| 行 ID (`suite/row`)                          |                冷窗中位拍 `[rep1,2,3]` | 冷排队拍 |                热窗中位拍 `[rep1,2,3]` | 热排队拍 | 有效工作量 | L2 读 / 写 / 中间 / 程序 (B) | 物理工作来源                |
| -------------------------------------------- | -------------------------------------: | -------: | -------------------------------------: | -------: | ---------: | ---------------------------- | --------------------------- |
| `ablation/B_buffered`                        | **279,561** `[279561, 279561, 279561]` |  279,567 | **278,125** `[278125, 278125, 278125]` |  278,146 |  1,048,576 | 196,608 / 8,192 / 0 / 744    | `n1_pe_physical_masks`      |
| `ablation/B_serial`                          | **293,915** `[293915, 293915, 293915]` |  293,921 | **292,477** `[292477, 292477, 292477]` |  292,498 |  1,048,576 | 196,608 / 8,192 / 0 / 744    | `n1_pe_physical_masks`      |
| `ablation/am_double_only`                    |     **29,532** `[29532, 29532, 29532]` |   29,538 |     **27,054** `[27054, 27054, 27054]` |   27,076 |     24,192 | 6,144 / 1,536 / 0 / 1,288    | `multi_vme_ablation_masked` |
| `ablation/both_double`                       |     **28,360** `[28360, 28360, 28360]` |   28,366 |     **25,648** `[25648, 25648, 25648]` |   25,669 |     24,192 | 6,144 / 1,536 / 0 / 1,412    | `multi_vme_ablation_masked` |
| `ablation/operand_double_only`               |     **28,569** `[28569, 28569, 28569]` |   28,575 |     **25,308** `[25308, 25308, 25308]` |   25,330 |     24,192 | 6,144 / 1,536 / 0 / 1,728    | `multi_vme_ablation_masked` |
| `ablation/serial`                            |     **28,339** `[28339, 28339, 28339]` |   28,345 |     **26,211** `[26211, 26211, 26211]` |   26,233 |     24,192 | 6,144 / 1,536 / 0 / 1,104    | `multi_vme_ablation_masked` |
| `dense_steady/B_dual_grouped`                | **293,737** `[293737, 293737, 293737]` |  293,743 | **292,416** `[292416, 292416, 292416]` |  292,442 |  1,048,576 | 196,608 / 8,192 / 0 / 688    | `n1_pe_physical_masks`      |
| `dense_steady/B_dual_interleaved`            | **293,737** `[293737, 293737, 293737]` |  293,743 | **292,416** `[292416, 292416, 292416]` |  292,442 |  1,048,576 | 196,608 / 8,192 / 0 / 688    | `n1_pe_physical_masks`      |
| `dense_steady/B_serial`                      | **293,750** `[293750, 293750, 293750]` |  293,756 | **292,430** `[292430, 292430, 292430]` |  292,451 |  1,048,576 | 196,608 / 8,192 / 0 / 688    | `n1_pe_physical_masks`      |
| `dense_steady/C_dual_grouped`                | **180,911** `[180911, 180911, 180911]` |  180,917 | **180,117** `[180117, 180117, 180117]` |  180,138 |  1,048,576 | 196,608 / 8,192 / 0 / 1,256  | `multi_vme_physical_masks`  |
| `dense_steady/C_dual_interleaved`            | **180,792** `[180792, 180792, 180792]` |  180,798 | **180,117** `[180117, 180117, 180117]` |  180,138 |  1,048,576 | 196,608 / 8,192 / 0 / 1,256  | `multi_vme_physical_masks`  |
| `dense_steady/C_same_task_pair`              | **269,651** `[269651, 269651, 269651]` |  269,657 | **268,445** `[268445, 268445, 268445]` |  268,466 |  1,048,576 | 196,608 / 8,192 / 0 / 628    | `multi_vme_physical_masks`  |
| `dense_steady/pool_control_dual_grouped`     | **180,896** `[180896, 180896, 180896]` |  180,902 | **180,117** `[180117, 180117, 180117]` |  180,138 |  1,048,576 | 196,608 / 8,192 / 0 / 628    | `multi_vme_physical_masks`  |
| `dense_steady/pool_control_dual_interleaved` | **181,274** `[181274, 181274, 181274]` |  181,280 | **180,117** `[180117, 180117, 180117]` |  180,138 |  1,048,576 | 196,608 / 8,192 / 0 / 628    | `multi_vme_physical_masks`  |
| `dual_contention/A_ctx0`                     |         **2,720** `[2720, 2720, 2720]` |    2,726 |         **2,111** `[2111, 2111, 2111]` |    2,132 |      8,192 | 2,048 / 512 / 0 / 288        | `legacy_unobservable_N/A`   |
| `dual_contention/A_ctx1`                     |         **2,720** `[2720, 2720, 2720]` |    2,726 |         **2,111** `[2111, 2111, 2111]` |    2,132 |      8,192 | 2,048 / 512 / 0 / 288        | `legacy_unobservable_N/A`   |
| `dual_contention/A_dual`                     |         **4,437** `[4437, 4437, 4437]` |    4,443 |         **3,878** `[3878, 3878, 3878]` |    3,899 |     16,384 | 4,096 / 1,024 / 0 / 288      | `legacy_unobservable_N/A`   |
| `dual_contention/B_ctx0`                     |         **9,623** `[9623, 9623, 9623]` |    9,629 |         **8,663** `[8663, 8663, 8663]` |    8,684 |      8,192 | 2,048 / 512 / 0 / 476        | `n1_pe_physical_masks`      |
| `dual_contention/B_ctx1`                     |         **9,623** `[9623, 9623, 9623]` |    9,629 |         **8,663** `[8663, 8663, 8663]` |    8,684 |      8,192 | 2,048 / 512 / 0 / 476        | `n1_pe_physical_masks`      |
| `dual_contention/B_dual`                     |     **18,556** `[18556, 18556, 18556]` |   18,562 |     **17,596** `[17596, 17596, 17596]` |   17,622 |     16,384 | 4,096 / 1,024 / 0 / 476      | `n1_pe_physical_masks`      |
| `dual_contention/C_ctx0`                     |         **9,945** `[9945, 9945, 9945]` |    9,951 |         **8,975** `[8975, 8975, 8975]` |    8,997 |      8,192 | 2,048 / 512 / 0 / 492        | `multi_vme_physical_masks`  |
| `dual_contention/C_ctx1`                     |         **9,833** `[9833, 9833, 9833]` |    9,839 |         **8,863** `[8863, 8863, 8863]` |    8,885 |      8,192 | 2,048 / 512 / 0 / 492        | `multi_vme_physical_masks`  |
| `dual_contention/C_dual`                     |     **10,938** `[10938, 10938, 10938]` |   10,944 |     **10,016** `[10016, 10016, 10016]` |   10,037 |     16,384 | 4,096 / 1,024 / 0 / 492      | `multi_vme_physical_masks`  |
| `dual_contention/pool_control_ctx0`          |         **9,945** `[9945, 9945, 9945]` |    9,951 |         **8,975** `[8975, 8975, 8975]` |    8,997 |      8,192 | 2,048 / 512 / 0 / 492        | `multi_vme_physical_masks`  |
| `dual_contention/pool_control_ctx1`          |         **9,833** `[9833, 9833, 9833]` |    9,839 |         **8,863** `[8863, 8863, 8863]` |    8,885 |      8,192 | 2,048 / 512 / 0 / 492        | `multi_vme_physical_masks`  |
| `dual_contention/pool_control_dual`          |     **10,938** `[10938, 10938, 10938]` |   10,944 |     **10,016** `[10016, 10016, 10016]` |   10,037 |     16,384 | 4,096 / 1,024 / 0 / 492      | `multi_vme_physical_masks`  |
| `fused/A_nonfused`                           |     **30,027** `[30027, 30027, 30027]` |   30,033 |     **28,966** `[28966, 28966, 28966]` |   28,987 |        768 | 7,680 / 3,072 / 3,072 / 472  | `legacy_unobservable_N/A`   |
| `fused/B_fused`                              |     **27,262** `[27262, 27262, 27262]` |   27,268 |     **25,485** `[25485, 25485, 25485]` |   25,506 |        768 | 6,144 / 1,536 / 0 / 912      | `n1_pe_physical_masks`      |
| `fused/C_fused`                              |     **28,074** `[28074, 28074, 28074]` |   28,080 |     **25,632** `[25632, 25632, 25632]` |   25,653 |        768 | 6,144 / 1,536 / 0 / 1,276    | `multi_vme_physical_masks`  |
| `rvv_steady/C_dual`                          |     **48,582** `[48582, 48582, 48582]` |   48,588 |     **48,141** `[48141, 48141, 48141]` |   48,162 |      8,192 | 32,768 / 16,384 / 0 / 172    | `pure_rvv_no_matrix_work`   |
| `rvv_steady/C_single`                        |     **40,664** `[40664, 40664, 40664]` |   40,670 |     **40,279** `[40279, 40279, 40279]` |   40,301 |      4,096 | 16,384 / 8,192 / 0 / 172     | `pure_rvv_no_matrix_work`   |
| `short_tail/A_batch`                         |         **3,214** `[3214, 3214, 3214]` |    3,220 |         **2,527** `[2527, 2527, 2527]` |    2,548 |      1,320 | 460 / 528 / 0 / 320          | `legacy_unobservable_N/A`   |
| `short_tail/A_single`                        |         **1,861** `[1861, 1861, 1861]` |    1,867 |         **1,174** `[1174, 1174, 1174]` |    1,195 |        660 | 230 / 264 / 0 / 320          | `legacy_unobservable_N/A`   |
| `short_tail/B_batch`                         |         **3,216** `[3216, 3216, 3216]` |    3,222 |         **2,647** `[2647, 2647, 2647]` |    2,668 |      1,320 | 460 / 528 / 0 / 248          | `n1_pe_physical_masks`      |
| `short_tail/B_single`                        |         **1,803** `[1803, 1803, 1803]` |    1,809 |         **1,234** `[1234, 1234, 1234]` |    1,255 |        660 | 230 / 264 / 0 / 248          | `n1_pe_physical_masks`      |
| `short_tail/C_batch`                         |         **3,755** `[3755, 3755, 3755]` |    3,761 |         **3,150** `[3150, 3150, 3150]` |    3,171 |      1,320 | 460 / 528 / 0 / 260          | `multi_vme_physical_masks`  |
| `short_tail/C_single`                        |         **2,091** `[2091, 2091, 2091]` |    2,097 |         **1,485** `[1485, 1485, 1485]` |    1,506 |        660 | 230 / 264 / 0 / 260          | `multi_vme_physical_masks`  |

> **注（`有效工作量` 单位）**：`dense_steady`、`short_tail`、`dual_contention` 与 `ablation` 行以 **有效 MAC 数** 计；`fused`（`768`）与 `rvv_steady`（`4,096` / `8,192`）行按 W7 v2 观测合同以 **有效输出元素数** 计（`fused` 内部同步经物理掩码核验 `24,576` MACs）。

**挂起的 6 个 D 变体行（未测量、未删分母，原 W7 v2 43 行分母保持不变）：**
`fused/D_fused`、`dual_contention/D_ctx0`、`dual_contention/D_ctx1`、`dual_contention/D_dual`、`rvv_steady/D_single`、`rvv_steady/D_dual`。

---

## 3. 82 项（41 冷 + 41 热）受控对照与全部 45 项退化样本保留

所有比值均由冷/热各自三次重复的中位数以精确有理数求得（`throughput_gain = (base / cand) - 1`，`latency_regression = (cand / base) - 1`），小数展示均直接对精确有理数做单次舍入（例如 `-2167/3646` 精确舍入为 `-0.5943`）。**退化保留规则取主窗与排队窗并集**（`task_window_regression || enqueue_window_regression`）：本批次共保留 **45** 项退化（其中主窗退化 **45** 项、仅排队窗退化 **0** 项），不筛选、不隐藏。

| 温度   | 退化标记       | 基线行                                       | 候选行                                       | 基线 → 候选（中位拍） | 吞吐增益 `rational (dec)` |  时延变化 `rational (dec)` | 对照轴                                  |
| ------ | -------------- | -------------------------------------------- | -------------------------------------------- | --------------------: | ------------------------: | -------------------------: | --------------------------------------- |
| `cold` | NON_REGRESS    | `dense_steady/B_serial`                      | `dense_steady/C_same_task_pair`              |     293,750 → 269,651 |  `24099/269651` (+0.0894) |  `-24099/293750` (-0.0820) | `same_task_VME_pool_and_quota`          |
| `cold` | NON_REGRESS    | `ablation/B_serial`                          | `ablation/B_buffered`                        |     293,915 → 279,561 |  `14354/279561` (+0.0513) |  `-14354/293915` (-0.0488) | `matched_split_B_prefetch`              |
| `cold` | **REGRESSION** | `ablation/serial`                            | `ablation/operand_double_only`               |       28,339 → 28,569 |    `-230/28569` (-0.0081) |      `230/28339` (+0.0081) | `fixed_N3_schedule_operand_double_only` |
| `cold` | **REGRESSION** | `ablation/serial`                            | `ablation/am_double_only`                    |       28,339 → 29,532 |   `-1193/29532` (-0.0404) |     `1193/28339` (+0.0421) | `fixed_N3_schedule_am_double_only`      |
| `cold` | **REGRESSION** | `ablation/serial`                            | `ablation/both_double`                       |       28,339 → 28,360 |     `-21/28360` (-0.0007) |       `21/28339` (+0.0007) | `fixed_N3_schedule_both_double`         |
| `cold` | NON_REGRESS    | `dense_steady/B_dual_grouped`                | `dense_steady/B_dual_interleaved`            |     293,737 → 293,737 |           `0/1` (+0.0000) |            `0/1` (+0.0000) | `prefetch_order_only`                   |
| `cold` | **REGRESSION** | `dense_steady/pool_control_dual_grouped`     | `dense_steady/pool_control_dual_interleaved` |     180,896 → 181,274 |    `-189/90637` (-0.0021) |      `189/90448` (+0.0021) | `prefetch_order_only`                   |
| `cold` | NON_REGRESS    | `dense_steady/C_dual_grouped`                | `dense_steady/C_dual_interleaved`            |     180,911 → 180,792 |    `119/180792` (+0.0007) |    `-119/180911` (-0.0007) | `prefetch_order_only`                   |
| `cold` | NON_REGRESS    | `dense_steady/B_dual_grouped`                | `dense_steady/pool_control_dual_grouped`     |     293,737 → 180,896 | `112841/180896` (+0.6238) | `-112841/293737` (-0.3842) | `VME_pool_and_quota`                    |
| `cold` | NON_REGRESS    | `dense_steady/B_dual_grouped`                | `dense_steady/C_dual_grouped`                |     293,737 → 180,911 | `112826/180911` (+0.6237) | `-112826/293737` (-0.3841) | `VME_pool_and_quota`                    |
| `cold` | **REGRESSION** | `dense_steady/pool_control_dual_grouped`     | `dense_steady/C_dual_grouped`                |     180,896 → 180,911 |    `-15/180911` (-0.0001) |      `15/180896` (+0.0001) | `VME_pool_and_quota`                    |
| `cold` | NON_REGRESS    | `dense_steady/B_dual_interleaved`            | `dense_steady/pool_control_dual_interleaved` |     293,737 → 181,274 | `112463/181274` (+0.6204) | `-112463/293737` (-0.3829) | `VME_pool_and_quota`                    |
| `cold` | NON_REGRESS    | `dense_steady/B_dual_interleaved`            | `dense_steady/C_dual_interleaved`            |     293,737 → 180,792 | `112945/180792` (+0.6247) | `-112945/293737` (-0.3845) | `VME_pool_and_quota`                    |
| `cold` | NON_REGRESS    | `dense_steady/pool_control_dual_interleaved` | `dense_steady/C_dual_interleaved`            |     181,274 → 180,792 |     `241/90396` (+0.0027) |     `-241/90637` (-0.0027) | `VME_pool_and_quota`                    |
| `cold` | NON_REGRESS    | `short_tail/A_single`                        | `short_tail/B_single`                        |         1,861 → 1,803 |       `58/1803` (+0.0322) |       `-58/1861` (-0.0312) | `whole_solution_not_single_factor`      |
| `cold` | **REGRESSION** | `short_tail/A_single`                        | `short_tail/C_single`                        |         1,861 → 2,091 |     `-230/2091` (-0.1100) |       `230/1861` (+0.1236) | `whole_solution_not_single_factor`      |
| `cold` | **REGRESSION** | `short_tail/B_single`                        | `short_tail/C_single`                        |         1,803 → 2,091 |       `-96/697` (-0.1377) |         `96/601` (+0.1597) | `VME_pool_and_quota`                    |
| `cold` | **REGRESSION** | `short_tail/A_batch`                         | `short_tail/B_batch`                         |         3,214 → 3,216 |       `-1/1608` (-0.0006) |         `1/1607` (+0.0006) | `whole_solution_not_single_factor`      |
| `cold` | **REGRESSION** | `short_tail/A_batch`                         | `short_tail/C_batch`                         |         3,214 → 3,755 |     `-541/3755` (-0.1441) |       `541/3214` (+0.1683) | `whole_solution_not_single_factor`      |
| `cold` | **REGRESSION** | `short_tail/B_batch`                         | `short_tail/C_batch`                         |         3,216 → 3,755 |     `-539/3755` (-0.1435) |       `539/3216` (+0.1676) | `VME_pool_and_quota`                    |
| `cold` | NON_REGRESS    | `fused/A_nonfused`                           | `fused/B_fused`                              |       30,027 → 27,262 |    `2765/27262` (+0.1014) |    `-2765/30027` (-0.0921) | `whole_solution_not_single_factor`      |
| `cold` | NON_REGRESS    | `fused/A_nonfused`                           | `fused/C_fused`                              |       30,027 → 28,074 |      `651/9358` (+0.0696) |     `-651/10009` (-0.0650) | `whole_solution_not_single_factor`      |
| `cold` | **REGRESSION** | `fused/B_fused`                              | `fused/C_fused`                              |       27,262 → 28,074 |    `-406/14037` (-0.0289) |      `406/13631` (+0.0298) | `VME_pool_and_quota`                    |
| `cold` | **REGRESSION** | `dual_contention/A_ctx0`                     | `dual_contention/B_ctx0`                     |         2,720 → 9,623 |    `-6903/9623` (-0.7173) |      `6903/2720` (+2.5379) | `whole_solution_not_single_factor`      |
| `cold` | **REGRESSION** | `dual_contention/A_ctx0`                     | `dual_contention/pool_control_ctx0`          |         2,720 → 9,945 |       `-85/117` (-0.7265) |          `85/32` (+2.6562) | `whole_solution_not_single_factor`      |
| `cold` | **REGRESSION** | `dual_contention/A_ctx0`                     | `dual_contention/C_ctx0`                     |         2,720 → 9,945 |       `-85/117` (-0.7265) |          `85/32` (+2.6562) | `whole_solution_not_single_factor`      |
| `cold` | **REGRESSION** | `dual_contention/B_ctx0`                     | `dual_contention/pool_control_ctx0`          |         9,623 → 9,945 |     `-322/9945` (-0.0324) |       `322/9623` (+0.0335) | `VME_pool_and_quota`                    |
| `cold` | **REGRESSION** | `dual_contention/B_ctx0`                     | `dual_contention/C_ctx0`                     |         9,623 → 9,945 |     `-322/9945` (-0.0324) |       `322/9623` (+0.0335) | `VME_pool_and_quota`                    |
| `cold` | NON_REGRESS    | `dual_contention/pool_control_ctx0`          | `dual_contention/C_ctx0`                     |         9,945 → 9,945 |           `0/1` (+0.0000) |            `0/1` (+0.0000) | `VME_pool_and_quota`                    |
| `cold` | **REGRESSION** | `dual_contention/A_ctx1`                     | `dual_contention/B_ctx1`                     |         2,720 → 9,623 |    `-6903/9623` (-0.7173) |      `6903/2720` (+2.5379) | `whole_solution_not_single_factor`      |
| `cold` | **REGRESSION** | `dual_contention/A_ctx1`                     | `dual_contention/pool_control_ctx1`          |         2,720 → 9,833 |    `-7113/9833` (-0.7234) |      `7113/2720` (+2.6151) | `whole_solution_not_single_factor`      |
| `cold` | **REGRESSION** | `dual_contention/A_ctx1`                     | `dual_contention/C_ctx1`                     |         2,720 → 9,833 |    `-7113/9833` (-0.7234) |      `7113/2720` (+2.6151) | `whole_solution_not_single_factor`      |
| `cold` | **REGRESSION** | `dual_contention/B_ctx1`                     | `dual_contention/pool_control_ctx1`          |         9,623 → 9,833 |     `-210/9833` (-0.0214) |       `210/9623` (+0.0218) | `VME_pool_and_quota`                    |
| `cold` | **REGRESSION** | `dual_contention/B_ctx1`                     | `dual_contention/C_ctx1`                     |         9,623 → 9,833 |     `-210/9833` (-0.0214) |       `210/9623` (+0.0218) | `VME_pool_and_quota`                    |
| `cold` | NON_REGRESS    | `dual_contention/pool_control_ctx1`          | `dual_contention/C_ctx1`                     |         9,833 → 9,833 |           `0/1` (+0.0000) |            `0/1` (+0.0000) | `VME_pool_and_quota`                    |
| `cold` | **REGRESSION** | `dual_contention/A_dual`                     | `dual_contention/B_dual`                     |        4,437 → 18,556 |  `-14119/18556` (-0.7609) |     `14119/4437` (+3.1821) | `whole_solution_not_single_factor`      |
| `cold` | **REGRESSION** | `dual_contention/A_dual`                     | `dual_contention/pool_control_dual`          |        4,437 → 10,938 |    `-2167/3646` (-0.5943) |      `2167/1479` (+1.4652) | `whole_solution_not_single_factor`      |
| `cold` | **REGRESSION** | `dual_contention/A_dual`                     | `dual_contention/C_dual`                     |        4,437 → 10,938 |    `-2167/3646` (-0.5943) |      `2167/1479` (+1.4652) | `whole_solution_not_single_factor`      |
| `cold` | NON_REGRESS    | `dual_contention/B_dual`                     | `dual_contention/pool_control_dual`          |       18,556 → 10,938 |     `3809/5469` (+0.6965) |     `-3809/9278` (-0.4105) | `VME_pool_and_quota`                    |
| `cold` | NON_REGRESS    | `dual_contention/B_dual`                     | `dual_contention/C_dual`                     |       18,556 → 10,938 |     `3809/5469` (+0.6965) |     `-3809/9278` (-0.4105) | `VME_pool_and_quota`                    |
| `cold` | NON_REGRESS    | `dual_contention/pool_control_dual`          | `dual_contention/C_dual`                     |       10,938 → 10,938 |           `0/1` (+0.0000) |            `0/1` (+0.0000) | `VME_pool_and_quota`                    |
| `warm` | NON_REGRESS    | `dense_steady/B_serial`                      | `dense_steady/C_same_task_pair`              |     292,430 → 268,445 |    `4797/53689` (+0.0893) |    `-4797/58486` (-0.0820) | `same_task_VME_pool_and_quota`          |
| `warm` | NON_REGRESS    | `ablation/B_serial`                          | `ablation/B_buffered`                        |     292,477 → 278,125 |  `14352/278125` (+0.0516) |  `-14352/292477` (-0.0491) | `matched_split_B_prefetch`              |
| `warm` | NON_REGRESS    | `ablation/serial`                            | `ablation/operand_double_only`               |       26,211 → 25,308 |      `301/8436` (+0.0357) |      `-301/8737` (-0.0345) | `fixed_N3_schedule_operand_double_only` |
| `warm` | **REGRESSION** | `ablation/serial`                            | `ablation/am_double_only`                    |       26,211 → 27,054 |     `-281/9018` (-0.0312) |       `281/8737` (+0.0322) | `fixed_N3_schedule_am_double_only`      |
| `warm` | NON_REGRESS    | `ablation/serial`                            | `ablation/both_double`                       |       26,211 → 25,648 |     `563/25648` (+0.0220) |     `-563/26211` (-0.0215) | `fixed_N3_schedule_both_double`         |
| `warm` | NON_REGRESS    | `dense_steady/B_dual_grouped`                | `dense_steady/B_dual_interleaved`            |     292,416 → 292,416 |           `0/1` (+0.0000) |            `0/1` (+0.0000) | `prefetch_order_only`                   |
| `warm` | NON_REGRESS    | `dense_steady/pool_control_dual_grouped`     | `dense_steady/pool_control_dual_interleaved` |     180,117 → 180,117 |           `0/1` (+0.0000) |            `0/1` (+0.0000) | `prefetch_order_only`                   |
| `warm` | NON_REGRESS    | `dense_steady/C_dual_grouped`                | `dense_steady/C_dual_interleaved`            |     180,117 → 180,117 |           `0/1` (+0.0000) |            `0/1` (+0.0000) | `prefetch_order_only`                   |
| `warm` | NON_REGRESS    | `dense_steady/B_dual_grouped`                | `dense_steady/pool_control_dual_grouped`     |     292,416 → 180,117 |   `37433/60039` (+0.6235) |   `-37433/97472` (-0.3840) | `VME_pool_and_quota`                    |
| `warm` | NON_REGRESS    | `dense_steady/B_dual_grouped`                | `dense_steady/C_dual_grouped`                |     292,416 → 180,117 |   `37433/60039` (+0.6235) |   `-37433/97472` (-0.3840) | `VME_pool_and_quota`                    |
| `warm` | NON_REGRESS    | `dense_steady/pool_control_dual_grouped`     | `dense_steady/C_dual_grouped`                |     180,117 → 180,117 |           `0/1` (+0.0000) |            `0/1` (+0.0000) | `VME_pool_and_quota`                    |
| `warm` | NON_REGRESS    | `dense_steady/B_dual_interleaved`            | `dense_steady/pool_control_dual_interleaved` |     292,416 → 180,117 |   `37433/60039` (+0.6235) |   `-37433/97472` (-0.3840) | `VME_pool_and_quota`                    |
| `warm` | NON_REGRESS    | `dense_steady/B_dual_interleaved`            | `dense_steady/C_dual_interleaved`            |     292,416 → 180,117 |   `37433/60039` (+0.6235) |   `-37433/97472` (-0.3840) | `VME_pool_and_quota`                    |
| `warm` | NON_REGRESS    | `dense_steady/pool_control_dual_interleaved` | `dense_steady/C_dual_interleaved`            |     180,117 → 180,117 |           `0/1` (+0.0000) |            `0/1` (+0.0000) | `VME_pool_and_quota`                    |
| `warm` | **REGRESSION** | `short_tail/A_single`                        | `short_tail/B_single`                        |         1,174 → 1,234 |       `-30/617` (-0.0486) |         `30/587` (+0.0511) | `whole_solution_not_single_factor`      |
| `warm` | **REGRESSION** | `short_tail/A_single`                        | `short_tail/C_single`                        |         1,174 → 1,485 |     `-311/1485` (-0.2094) |       `311/1174` (+0.2649) | `whole_solution_not_single_factor`      |
| `warm` | **REGRESSION** | `short_tail/B_single`                        | `short_tail/C_single`                        |         1,234 → 1,485 |     `-251/1485` (-0.1690) |       `251/1234` (+0.2034) | `VME_pool_and_quota`                    |
| `warm` | **REGRESSION** | `short_tail/A_batch`                         | `short_tail/B_batch`                         |         2,527 → 2,647 |     `-120/2647` (-0.0453) |       `120/2527` (+0.0475) | `whole_solution_not_single_factor`      |
| `warm` | **REGRESSION** | `short_tail/A_batch`                         | `short_tail/C_batch`                         |         2,527 → 3,150 |       `-89/450` (-0.1978) |         `89/361` (+0.2465) | `whole_solution_not_single_factor`      |
| `warm` | **REGRESSION** | `short_tail/B_batch`                         | `short_tail/C_batch`                         |         2,647 → 3,150 |     `-503/3150` (-0.1597) |       `503/2647` (+0.1900) | `VME_pool_and_quota`                    |
| `warm` | NON_REGRESS    | `fused/A_nonfused`                           | `fused/B_fused`                              |       28,966 → 25,485 |    `3481/25485` (+0.1366) |    `-3481/28966` (-0.1202) | `whole_solution_not_single_factor`      |
| `warm` | NON_REGRESS    | `fused/A_nonfused`                           | `fused/C_fused`                              |       28,966 → 25,632 |    `1667/12816` (+0.1301) |    `-1667/14483` (-0.1151) | `whole_solution_not_single_factor`      |
| `warm` | **REGRESSION** | `fused/B_fused`                              | `fused/C_fused`                              |       25,485 → 25,632 |      `-49/8544` (-0.0057) |        `49/8495` (+0.0058) | `VME_pool_and_quota`                    |
| `warm` | **REGRESSION** | `dual_contention/A_ctx0`                     | `dual_contention/B_ctx0`                     |         2,111 → 8,663 |    `-6552/8663` (-0.7563) |      `6552/2111` (+3.1037) | `whole_solution_not_single_factor`      |
| `warm` | **REGRESSION** | `dual_contention/A_ctx0`                     | `dual_contention/pool_control_ctx0`          |         2,111 → 8,975 |    `-6864/8975` (-0.7648) |      `6864/2111` (+3.2515) | `whole_solution_not_single_factor`      |
| `warm` | **REGRESSION** | `dual_contention/A_ctx0`                     | `dual_contention/C_ctx0`                     |         2,111 → 8,975 |    `-6864/8975` (-0.7648) |      `6864/2111` (+3.2515) | `whole_solution_not_single_factor`      |
| `warm` | **REGRESSION** | `dual_contention/B_ctx0`                     | `dual_contention/pool_control_ctx0`          |         8,663 → 8,975 |     `-312/8975` (-0.0348) |       `312/8663` (+0.0360) | `VME_pool_and_quota`                    |
| `warm` | **REGRESSION** | `dual_contention/B_ctx0`                     | `dual_contention/C_ctx0`                     |         8,663 → 8,975 |     `-312/8975` (-0.0348) |       `312/8663` (+0.0360) | `VME_pool_and_quota`                    |
| `warm` | NON_REGRESS    | `dual_contention/pool_control_ctx0`          | `dual_contention/C_ctx0`                     |         8,975 → 8,975 |           `0/1` (+0.0000) |            `0/1` (+0.0000) | `VME_pool_and_quota`                    |
| `warm` | **REGRESSION** | `dual_contention/A_ctx1`                     | `dual_contention/B_ctx1`                     |         2,111 → 8,663 |    `-6552/8663` (-0.7563) |      `6552/2111` (+3.1037) | `whole_solution_not_single_factor`      |
| `warm` | **REGRESSION** | `dual_contention/A_ctx1`                     | `dual_contention/pool_control_ctx1`          |         2,111 → 8,863 |    `-6752/8863` (-0.7618) |      `6752/2111` (+3.1985) | `whole_solution_not_single_factor`      |
| `warm` | **REGRESSION** | `dual_contention/A_ctx1`                     | `dual_contention/C_ctx1`                     |         2,111 → 8,863 |    `-6752/8863` (-0.7618) |      `6752/2111` (+3.1985) | `whole_solution_not_single_factor`      |
| `warm` | **REGRESSION** | `dual_contention/B_ctx1`                     | `dual_contention/pool_control_ctx1`          |         8,663 → 8,863 |     `-200/8863` (-0.0226) |       `200/8663` (+0.0231) | `VME_pool_and_quota`                    |
| `warm` | **REGRESSION** | `dual_contention/B_ctx1`                     | `dual_contention/C_ctx1`                     |         8,663 → 8,863 |     `-200/8863` (-0.0226) |       `200/8663` (+0.0231) | `VME_pool_and_quota`                    |
| `warm` | NON_REGRESS    | `dual_contention/pool_control_ctx1`          | `dual_contention/C_ctx1`                     |         8,863 → 8,863 |           `0/1` (+0.0000) |            `0/1` (+0.0000) | `VME_pool_and_quota`                    |
| `warm` | **REGRESSION** | `dual_contention/A_dual`                     | `dual_contention/B_dual`                     |        3,878 → 17,596 |    `-6859/8798` (-0.7796) |      `6859/1939` (+3.5374) | `whole_solution_not_single_factor`      |
| `warm` | **REGRESSION** | `dual_contention/A_dual`                     | `dual_contention/pool_control_dual`          |        3,878 → 10,016 |    `-3069/5008` (-0.6128) |      `3069/1939` (+1.5828) | `whole_solution_not_single_factor`      |
| `warm` | **REGRESSION** | `dual_contention/A_dual`                     | `dual_contention/C_dual`                     |        3,878 → 10,016 |    `-3069/5008` (-0.6128) |      `3069/1939` (+1.5828) | `whole_solution_not_single_factor`      |
| `warm` | NON_REGRESS    | `dual_contention/B_dual`                     | `dual_contention/pool_control_dual`          |       17,596 → 10,016 |     `1895/2504` (+0.7568) |     `-1895/4399` (-0.4308) | `VME_pool_and_quota`                    |
| `warm` | NON_REGRESS    | `dual_contention/B_dual`                     | `dual_contention/C_dual`                     |       17,596 → 10,016 |     `1895/2504` (+0.7568) |     `-1895/4399` (-0.4308) | `VME_pool_and_quota`                    |
| `warm` | NON_REGRESS    | `dual_contention/pool_control_dual`          | `dual_contention/C_dual`                     |       10,016 → 10,016 |           `0/1` (+0.0000) |            `0/1` (+0.0000) | `VME_pool_and_quota`                    |

**挂起的 17 项 D 变体对照（原 W7 v2 58 项对照分母保持不变）：** 涉及 `D_fused`（3 项）、`D_single`/`D_dual`（2 项）及 `D_ctx0`/`D_ctx1`/`D_dual`（12 项）。

---

## 4. 分维度关键实测事实

### 4.1 稠密长 K 稳态（10 行 × 冷热，524,288 MACs）与多实例并发度

固定取 16 块长 K（总 `1,048,576` MACs）的预声明内部 8 块（`block_ids = [4..11]`，`524,288` 有效 MACs，每行均经物理掩码核验 `steady_useful_macs == 524,288`）：

| 稳态行（块 4–11，524,288 MACs）              | 冷稳态中位拍 |  冷稳态吞吐 (`MAC/edge`) | 热稳态中位拍 |  热稳态吞吐 (`MAC/edge`) | 整窗物理实例分配 `by_instance`（冷 / 热）                     | 活跃 MAC 拍 / 多实例同拍 |
| -------------------------------------------- | -----------: | -----------------------: | -----------: | -----------------------: | ------------------------------------------------------------- | ------------------------ |
| `ablation/B_buffered`                        |      138,427 | `524288/138427` (3.7875) |      138,427 | `524288/138427` (3.7875) | `[1048576]`                                                   | `12288` / `0`            |
| `ablation/B_serial`                          |      145,604 |  `131072/36401` (3.6008) |      145,604 |  `131072/36401` (3.6008) | `[1048576]`                                                   | `12288` / `0`            |
| `dense_steady/B_dual_grouped`                |      145,577 | `524288/145577` (3.6014) |      145,577 | `524288/145577` (3.6014) | `[1048576]`                                                   | `12288` / `0`            |
| `dense_steady/B_dual_interleaved`            |      145,577 | `524288/145577` (3.6014) |      145,577 | `524288/145577` (3.6014) | `[1048576]`                                                   | `12288` / `0`            |
| `dense_steady/B_serial`                      |      145,580 |  `131072/36395` (3.6014) |      145,580 |  `131072/36395` (3.6014) | `[1048576]`                                                   | `12288` / `0`            |
| `dense_steady/C_dual_grouped`                |       88,946 |  `262144/44473` (5.8945) |       88,946 |  `262144/44473` (5.8945) | 冷 `[458752, 262144, 327680]` / 热 `[327680, 262144, 458752]` | `12288` / `0`            |
| `dense_steady/C_dual_interleaved`            |       88,946 |  `262144/44473` (5.8945) |       88,946 |  `262144/44473` (5.8945) | 冷 `[262144, 262144, 524288]` / 热 `[327680, 262144, 458752]` | `12288` / `0`            |
| `dense_steady/C_same_task_pair`              |      133,589 | `524288/133589` (3.9246) |      133,589 | `524288/133589` (3.9246) | `[524288, 524288, 0]`                                         | `12288` / `0`            |
| `dense_steady/pool_control_dual_grouped`     |       88,946 |  `262144/44473` (5.8945) |       88,946 |  `262144/44473` (5.8945) | `[524288, 524288]`                                            | `12288` / `0`            |
| `dense_steady/pool_control_dual_interleaved` |       88,946 |  `262144/44473` (5.8945) |       88,946 |  `262144/44473` (5.8945) | `[524288, 524288]`                                            | `12288` / `0`            |

**关键实测事实：**

- **全部 174 对含矩阵可观测 CU 性能样本（另 12 对纯 RVV 无矩阵负载、36 对旧 A 样本物理 VME 并发口径为 `N/A`）的多实例同拍 MAC 均为 0（`multi_vme_concurrent_edges = 0`）**：在稠密行中，总计 `12,288` 个活跃 VME MAC 拍均只有单台实例活跃（按配置实例数分别导出 `concurrent_vme_mac_histogram`：N=1 B 为 `{'1': 12288}`、N=2 `pool_control` 为 `{'1': 12288, '2': 0}`、N=3 C 为 `{'1': 12288, '2': 0, '3': 0}`）；活跃 VME 计算拍仅占整窗的 **4.18%**（`B_serial` 冷：`12,288 / 293,750`）至 **6.82%**（`C_dual` 热：`12,288 / 180,117`）。作为阳性对照，同源功能矩阵中的 `functional/dual_chain`（`75` 拍多实例同拍 MAC）、`functional/quad`（`59` 拍多实例同拍，含 `52` 拍跨 Context）与 `functional/asymmetric`（`11` 拍多实例同拍，含 `6` 拍跨 Context）均实测非零同拍并发。
- **双 Context 持有 2 台 VME 带来 `+63.67%` 稳态吞吐增益（`3.6014 → 5.8945 MAC/edge`），但 N=3（`C_dual`）相对 N=2（`pool_control_dual`）热窗增益为 `0.0000%`**：`C_dual_grouped`（冷 `[458752, 262144, 327680]` / 热 `[327680, 262144, 458752]`）与 `C_dual_interleaved`（冷 `[262144, 262144, 524288]` / 热 `[327680, 262144, 458752]`）确实将任务分布到了全部 3 台物理 VME（且热窗两种预取顺序收敛为完全相同的物理分布 `[327680, 262144, 458752]`），但其热整窗（`180,117` 拍）与稳态内窗（`88,946` 拍）均与 2 台 VME 的 `pool_control_dual` 完全相等。
- **同 Task 双链（`C_same_task_pair`）稳态仅提升 `+8.98%`（`145,580 → 133,589` 拍）**：两台 VME 各算 `524,288` MACs、第 3 台闲置（`[524288, 524288, 0]`），但同拍并发仍为 0。
- **任务内半区预取有效，任务间预取顺序无显著收益**：`ablation/B_buffered` 相对同程序字节（`744 B`）的 `ablation/B_serial` 产生 **512 个真实 Frame 写 ∩ C0 PE 计算共同拍**，冷/热稳态均减少 `7,177` 拍（`-4.93%`，`3.6008 → 3.7875 MAC/edge`）；而 `dense_steady` 的 `grouped` vs `interleaved` 在热窗对 B/pool_control/C 均为 `0.0000%` 差异。

### 4.2 双 Context 竞争比与 CU 相对旧 A 的单任务差额

| 变体           | 温度   | `ctx0` 中位拍 | `ctx1` 中位拍 | `dual` 中位拍 | `dual / (ctx0 + ctx1)` | 活跃 MAC 拍 / 多实例同拍 |
| -------------- | ------ | ------------: | ------------: | ------------: | ---------------------: | ------------------------ |
| `A`            | `cold` |         2,720 |         2,720 |     **4,437** |     `261/320` (0.8156) | `N/A` / `N/A`            |
| `A`            | `warm` |         2,111 |         2,111 |     **3,878** |   `1939/2111` (0.9185) | `N/A` / `N/A`            |
| `B`            | `cold` |         9,623 |         9,623 |    **18,556** |   `9278/9623` (0.9641) | `192` / `0`              |
| `B`            | `warm` |         8,663 |         8,663 |    **17,596** |   `8798/8663` (1.0156) | `192` / `0`              |
| `pool_control` | `cold` |         9,945 |         9,833 |    **10,938** |   `5469/9889` (0.5530) | `192` / `0`              |
| `pool_control` | `warm` |         8,975 |         8,863 |    **10,016** |   `5008/8919` (0.5615) | `192` / `0`              |
| `C`            | `cold` |         9,945 |         9,833 |    **10,938** |   `5469/9889` (0.5530) | `192` / `0`              |
| `C`            | `warm` |         8,975 |         8,863 |    **10,016** |   `5008/8919` (0.5615) | `192` / `0`              |

**关键实测事实：**

- 在 CU 路径内部，由单 VME（B）升级至多 VME 池（`pool_control` / C）显著改善双 Context 竞争：竞争比 `dual / (ctx0 + ctx1)` 从 B 的 `0.9641`（冷）/ `1.0156`（热，略逊于完全串行）降至 C 的 **`0.5530`（冷）/ `0.5615`（热）**，相对 `B_dual` 获得 `+69.65%`（冷）/ **`+75.68%`（热）** 吞吐增益；同样地，C（N=3）与 `pool_control`（N=2）完全一致，且 `multi_vme_concurrent_edges = 0`（`192` 拍单台活跃、`0` 拍双台同拍；旧 A 路径无 CU 物理 VME 边流，记 `N/A`）。
- **整方案对比旧 A 暴露显著单任务开销退化**：对于完全相同的 `8,192` MACs 与 `2,048 B` 读 / `512 B` 写流量，单 Context 热窗 `B_ctx0`（`8,663` 拍）与 `C_ctx0`（`8,975` 拍）分别是旧 `A_ctx0`（`2,111` 拍）的 **4.10× 与 4.25×**；即使 C 双跑（`10,016` 拍）仍慢于旧 `A_dual`（`3,878` 拍）**2.58×**。

### 4.3 固定 N=3 四格消融：非重叠三段拆解与冷热反转

| 消融格（固定 N=3，24,192 MACs） | 温度   | 整窗拍 | 前段 `prefix` | VME 段 `stage` | 后段 `suffix` | 后段占比 | 跨块交集 (`L∩M` / `M∩D` / `L∩M∩D` / `L∩D`) | 操作数停顿（不相加！）`half / operand / order / vec` | 程序字节 |
| ------------------------------- | ------ | -----: | ------------: | -------------: | ------------: | -------: | ------------------------------------------ | ---------------------------------------------------- | -------: |
| `ablation/serial`               | `cold` | 28,339 |         2,921 |          6,487 |        18,931 |    66.8% | `0 / 0 / 0 / 0`                            | `0 / 92 / 0 / 0`                                     |    1,104 |
| `ablation/serial`               | `warm` | 26,211 |           793 |          6,487 |        18,931 |    72.2% | `0 / 0 / 0 / 0`                            | `0 / 92 / 0 / 0`                                     |        0 |
| `ablation/operand_double_only`  | `cold` | 28,569 |         4,058 |          5,580 |        18,931 |    66.3% | `16 / 0 / 0 / 0`                           | `0 / 68 / 8 / 0`                                     |    1,728 |
| `ablation/operand_double_only`  | `warm` | 25,308 |           797 |          5,580 |        18,931 |    74.8% | `16 / 0 / 0 / 0`                           | `0 / 68 / 8 / 0`                                     |        0 |
| `ablation/am_double_only`       | `cold` | 29,532 |         3,271 |          7,330 |        18,931 |    64.1% | `0 / 12 / 0 / 64`                          | `18 / 32 / 7 / 0`                                    |    1,288 |
| `ablation/am_double_only`       | `warm` | 27,054 |           793 |          7,330 |        18,931 |    70.0% | `0 / 12 / 0 / 64`                          | `18 / 32 / 7 / 0`                                    |        0 |
| `ablation/both_double`          | `cold` | 28,360 |         3,507 |          5,922 |        18,931 |    66.8% | `8 / 10 / 8 / 32`                          | `12 / 86 / 3 / 0`                                    |    1,412 |
| `ablation/both_double`          | `warm` | 25,648 |           795 |          5,922 |        18,931 |    73.8% | `8 / 10 / 8 / 32`                          | `12 / 86 / 3 / 0`                                    |        0 |

**关键实测事实：**

- 三段 `[admission, L0)`、`[L0, D2]`、`(D2, ack]` 严格互斥无重叠，之和精确等于 `total_edges`。
- **后段 `suffix_edges`（`CU_RELU_STRIPES` + 末段输出/ACK）恒为 `18,931` 拍，占整窗 64.1%–66.8%（冷）和 70.0%–74.8%（热）**，远超整个 VME 阶段 `[L0, D2]`（`5,580–7,330` 拍）。
- **冷热反转**：冷窗下 `serial`（`28,339` 拍）反而最快，因为 `operand_double_only`（`1,728 B`）与 `both_double`（`1,412 B`）更大的冷装程序使前段分别增加 `+1,137` 与 `+586` 拍，完全抵消中段 `-907` / `-565` 拍的流水收益；进入热窗后前段收敛至 `793–797` 拍，`operand_double_only`（`25,308` 拍，`-903` 拍 / `+3.57%`）与 `both_double`（`25,648` 拍，`-563` 拍 / `+2.20%`）稳定反超 `serial`（`26,211` 拍）。`am_double_only` 在冷热两态下中段均劣化至 `7,330` 拍（`+843` 拍）。

### 4.4 三块融合与纯 RVV 4K 观测

- **三块融合（`fused`，24,576 MACs / 768 输出元素）**：`B_fused`（冷 `27,262` / 热 `25,485`）与 `C_fused`（冷 `28,074` / 热 `25,632`）均优于单会话非融合 `A_nonfused`（冷 `30,027` / 热 `28,966`，热窗吞吐增益 `+13.66%` / `+13.01%`），消除 5 次额外 Task 启动与 `3,072 B` 中间 L2 往返（总流量 `10,752 B → 7,680 B`，`-28.6%`）。但硬件 `rvv_service` 实测 `B_fused`/`C_fused` 的 FALU 发射为 `issue_edges = 576`、**`dual_issue_edges = 0`**（零双发）。
- **纯 RVV 4K（`rvv_steady`，采用 T038 整数扩宽软件基线，原版 2-FALU）**：`C_single` 冷 `40,664` / 热 `40,279` 拍（`4,096` 输出元素、`8,192` 运算元素、`issue_edges = 1,024`、`dual_issue_edges = 1,024`，100% 双发）；`C_dual` 冷 `48,582` / 热 `48,141` 拍（`8,192` 输出元素、`16,384` 运算元素、`issue_edges = 2,048`、`dual_issue_edges = 2,048`），双 Context 仅增耗时 `19.5%` 即可完成 2× 工作量（聚合吞吐比 `1.674×`）。但**活跃 FALU 发射拍仅占任务总窗的 2.52%–2.54%（单 Context）与 4.22%–4.25%（双 Context）**。

### 4.5 11 行 B CU 物理 BF16 掩码直方图（`n1_pe.jsonl`）

全部 11 行 B CU 行均开启 T043-N `n1_pe_physical_masks` 硬件旁路并经 `grade_n1_pe` 逐拍逐掩码核验：

| B CU 行（`cu_c2_n1` / `cu_exec_r5_n1`） | 冷有效 MACs | 物理 Strip 数 | 物理 64-bit 字节掩码直方图 (`mask_hex: count`) | 稳态 MAC 复核 |
| --------------------------------------- | ----------: | ------------: | ---------------------------------------------- | ------------- |
| `ablation/B_buffered`                   |   1,048,576 |        32,768 | `ffffffffffffffff`: 32,768                     | 524,288       |
| `ablation/B_serial`                     |   1,048,576 |        32,768 | `ffffffffffffffff`: 32,768                     | 524,288       |
| `dense_steady/B_dual_grouped`           |   1,048,576 |        32,768 | `ffffffffffffffff`: 32,768                     | 524,288       |
| `dense_steady/B_dual_interleaved`       |   1,048,576 |        32,768 | `ffffffffffffffff`: 32,768                     | 524,288       |
| `dense_steady/B_serial`                 |   1,048,576 |        32,768 | `ffffffffffffffff`: 32,768                     | 524,288       |
| `dual_contention/B_ctx0`                |       8,192 |           256 | `ffffffffffffffff`: 256                        | —             |
| `dual_contention/B_ctx1`                |       8,192 |           256 | `ffffffffffffffff`: 256                        | —             |
| `dual_contention/B_dual`                |      16,384 |           512 | `ffffffffffffffff`: 512                        | —             |
| `fused/B_fused`                         |      24,576 |           768 | `ffffffffffffffff`: 768                        | —             |
| `short_tail/B_batch`                    |       1,320 |           120 | `0000033300000333`: 60, `3333333333333333`: 60 | —             |
| `short_tail/B_single`                   |         660 |            60 | `0000033300000333`: 30, `3333333333333333`: 30 | —             |

全宽稠密/融合/竞争行 100% 为 `ffffffffffffffff`（32 有效 BF16 lane/strip）；正式短尾 `12×11×5` 清晰呈现出两种尾掩码 `3333333333333333`（16 lane）与 `0000033300000333`（6 lane），精确闭合 `660` / `1,320` 有效 MACs。

### 4.6 T043-P/Q 双峰值校准活动（2×24=48 对，三项 VME2 缺口完整保留）

在统一物化树上完整重跑了 `peak_p`（`all_programs_ready_then_dispatch_order`）与 `peak_q`（`dual_chain_peer_input_released`）两套 24 用例校准活动（共 96 次独立会话，均通过 v2.0.0 全 peer+probe C041↔E2↔PE 父指令时序绑定复核），**两者均实测 `21/24 REACHED`、`3/24 NOT_REACHED`，`peak_authorized = false`、`utilization_evaluated = false`**。N=1、N=2 及 N=3 的 `i0`/`i1` 全部 21 项达到理论满节奏；仅 N=3 `vme2`（`i2`）的 3 个 `m=16` 模式存在缺口：

| 校准用例（N=3 `vme2`） | 理论名义节奏 (`MAC/edge`) | `peak_p` (`dispatch_order`) 状态与实测节奏 | `peak_p` 发射间隔 `issue` / `launch` | `peak_q` (`after_peer_input`) 状态与实测节奏 | `peak_q` `issue_edges` 间隔 / `launch_intervals` |
| ---------------------- | ------------------------: | ------------------------------------------ | ------------------------------------ | -------------------------------------------- | ------------------------------------------------ |
| `cu_peak_legacy_n3_i2` |                       128 | **NOT_REACHED** `512/23` (22.26)           | `[16, 26, 28]` / `[15, 27, 27]`      | **NOT_REACHED** `1536/13` (118.15)           | `[4, 4, 4]` / `[4, 5, 4]`                        |
| `cu_peak_tk2_n3_i2`    |                       128 | **NOT_REACHED** `512/23` (22.26)           | `[16, 26, 28]` / `[15, 27, 27]`      | **NOT_REACHED** `1536/13` (118.15)           | `[4, 4, 4]` / `[4, 5, 4]`                        |
| `cu_peak_tk1_n3_i2`    |                        64 | **NOT_REACHED** `24/1` (24.00)             | `[14, 14, 3]` / `[14, 14, 4]`        | **NOT_REACHED** `768/13` (59.08)             | `[4, 4, 4]` / `[4, 5, 4]`                        |
| `cu_peak_tm12_n3_i2`   |                        48 | **REACHED** `48/1` (48.00)                 | `[4, 4, 4]` / `[4, 4, 4]`            | **REACHED** `48/1` (48.00)                   | `[4, 4, 4]` / `[4, 4, 4]`                        |

**关键对比发现：**

- `peak_p` 中 `i2` 的 4 条探针 MAC 的 C041 `issue_edges` 间隔被拖长至 `[16, 26, 28]`（`launch_intervals = [15, 27, 27]`），实测节奏跌至理论值的 `17.4%`（`512/23` vs `128`）和 `37.5%`（`24/1` vs `64`）。
- `peak_q` 将探针 FINAL 延迟至双链对端 `INPUT_RELEASED` 之后，使这 3 项 `m=16` 模式的 **4 条探针 MAC `issue_edges` 间隔均恢复为 `[4, 4, 4]`**，实测节奏分别提升至 **`118.15 MAC/edge`（`1536/13`，理论值的 92.3%）** 与 **`59.08 MAC/edge`（`768/13`，92.3%）**。需要严格区分的是：**这并不表示原始 C041 发射流已无任何停顿**——原始 `issue_raw.jsonl` 在窗口内仍记录到 lane 0 `valid && !ready` 反压（例如 `peak_q/cu_peak_tk2_n3_i2` 在 edge `6016`、`issue_raw.jsonl:6154` 处存在 lane 0 `valid=1, ready=0`）。
- 同时在 `peak_q` 下，3 项 `m=16` 模式在第 3 条父指令（parent #2）处出现 **E2 接受到 PE 首 strip 接受之间多出 1 拍**（`pe_launch_edge - issue_edge` 由 `[6, 6]` 变为 `[7, 7]`，导致 `launch_intervals = [4, 5, 4]`），而同样 `II=4` 的 `cu_peak_tm12_n3_i2`（`m=12`）全程保持 `pe_launch_edge - issue_edge = [6, 6, 6, 6]`、`launch_intervals = [4, 4, 4]` 达到 `REACHED`。**因此，本报告严禁以理论峰值替代实测峰值计算全 Tile 利用率。**

---

## 5. 架构瓶颈优先级排序（P0–P3）与三元证据分层

| 优先级 | 瓶颈编号与名称                                                                 | 影响负载面                                | 核心实测锚点                                                                                                                                                 | 建议工程方向                                                                              |
| ------ | ------------------------------------------------------------------------------ | ----------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------ | ----------------------------------------------------------------------------------------- |
| **P0** | **P0-1：多 VME 零并发 MAC 拍与 N=3 零边际增益**                                | `dense_steady`、`dual_contention`         | 174 个可观测性能对 `multi_vme_concurrent_edges = 0`（旧 A 为 `N/A`）；活跃 MAC 拍仅占窗 4.2%–6.8%；N=3 热窗 ≡ N=2（`180,117` / `10,016`）                    | 解耦前端发射与多 VME 供数/执行调度（评估硬件队列/多发射或供数并发）                       |
| **P0** | **P0-2：标量/RVV 后处理与 CU 控制面开销主导端到端时延**                        | `ablation`、`fused`、`dual_contention`    | 消融 `suffix = 18,931` 占 64%–75%；CU 单跑较旧 A 慢 `3.54×–4.25×`；融合 FALU `dual_issue_edges = 0`                                                          | 向量化/双发化 `CU_RELU_STRIPES` 与 drain/pack 路径，精简每块控制/事件指令开销             |
| **P1** | **P1-3：RVV 供数/单槽向量桥与非 FALU 开销**                                    | `rvv_steady`、`fused`                     | 4K 活跃 FALU 发射仅占窗 2.5%–4.3%；双 Context 仅增 19.5% 耗时完成 2× 工作                                                                                    | 优先解决 L1/桥接供数与标量/向量内存并行度，再重启 D（4-FALU）评估                         |
| **P1** | **P1-4：N=3 VME2 峰值节奏缺口（`peak_p` 发射拉长与 `peak_q` 下游 +1 拍滑移）** | `peak_p`、`peak_q`（峰值授权阻塞项）      | `peak_p` `launch_intervals` `[15,27,27]`；`peak_q` 探针 MAC 发射间隔 `[4,4,4]`，但 parent #2 处 `pe_launch - issue` 由 `6→7`（`launch_intervals = [4,5,4]`） | 逐拍波形/RTL 定位 `vme2` 在 `m=16` 下 parent #2 的 E2→PE 多出 1 拍的根因，闭合 24/24 校准 |
| **P2** | **P2-5：冷安装字节税与短尾控制面退化**                                         | `short_tail`、冷启动 `ablation` / `fused` | `short_tail` C 热退化 `+26.49%` vs A / `+20.34%` vs B（MAC 占空比 1.68%）；冷消融串行反超双开                                                                | 缩减 CU 程序体积与短任务协议开销；优化程序驻留热命中与轻量入口                            |
| **P2** | **P2-6：任务内 Frame 预取重叠 vs 任务间预取顺序**                              | `ablation/B_*`、`dense_steady`            | `B_buffered` 512 拍共同拍稳省 `-4.9%`；`grouped`/`interleaved` 热窗 `0.00%` 差异                                                                             | 将任务内半区双缓冲推广为编译默认策略；暂无需在 Group DMA 层做复杂交错排序                 |
| **P3** | **P3-7：硬件 D（RVV 算力扩展）与更高并发架构演进门禁**                         | 未来演进                                  | 当前 FALU 占空比 <4.3%、可观测性能对 VME 并发 0 拍                                                                                                           | 仅在 P0–P1 供数与前端瓶颈显著缓解后，从 `archive/rvv-opt-t043` 重启 D 路线评审            |

---

### P0-1：多 VME 零并发 MAC 拍与 N=3 零边际增益

#### 实测事实

- 全部 174 对含矩阵可观测 CU 性能样本（含 8 个 `dense_steady` 行与 6 个 `dual_contention` 多实例行；另 12 对纯 RVV 无矩阵、36 对旧 A 样本记 `N/A`）均测得 `multi_vme_concurrent_edges = 0`（`concurrent_vme_mac_histogram` 中 `'2': 0, '3': 0`）。
- `dense_steady` 稳态内窗（`524,288` MACs）：`B_dual` `145,577` 拍（`3.6014 MAC/edge`）→ `pool_control_dual`（N=2）`88,946` 拍（`5.8945 MAC/edge`，`+63.67%`）→ `C_dual`（N=3）`88,946` 拍（`+0.0000%` vs N=2）。
- `dual_contention` 热窗：`B_dual` `17,596` 拍 → `pool_control_dual` `10,016` 拍（`+75.68%`）→ `C_dual` `10,016` 拍（`+0.0000%` vs N=2）。
- 功能定向阳性对照（`functional/dual_chain` 实测 **75** 拍、`functional/quad` 实测 **59** 拍含 **52** 拍跨 Context、`functional/asymmetric` 实测 **11** 拍含 **6** 拍跨 Context）在专门对齐的短窗口下均已通过同拍多实例 MAC 见证（AT-01/AT-02 `PASS`），说明多实例硬件数据面具备物理并发能力，但在本轮 174 对可观测性能负载中并发拍数为 0。

#### 架构推断

- `pool_control`（N=2）相对 B（N=1）在 `multi_vme_concurrent_edges = 0` 的情况下仍取得 `+63.67%`（稠密）和 `+75.68%`（双竞争）吞吐提升，说明当前多实例池的真实收益主要来自 **双 Context 之间的“非 MAC 相位重叠”**（当一个 Context 进行 MFE 搬运、W6 等待、标量/RVV 后处理或收尾时，另一个 Context 无需等待实例归还即可使用另一台 VME），而非两台 VME 在同一拍同时做外积计算。
- N=3 相对 N=2 零热窗收益，源于当前硬件仅支持 2 个硬件 Context（`C=2`）、单一共享标量/RVV/VME 发射前端与单槽 `vec_dbus_bridge`，且单 Task 同拍双链（`C_same_task_pair`）受限于单 Context 串行发指令与单槽搬运，未能喂饱第 2/3 台实例。

#### 待验证假设

- **H1**：引入与 UCE 解耦的硬件级 VME 命令队列/独立实例微序列器（或扩展多槽 MFE/L1 供数带宽）后，能否在 `dense_steady` 与 `dual_contention` 中产生持续的 `2-VME`/`3-VME` 同拍 MAC，从而打破 `5.89 MAC/edge` 平台并显现 N=3 相对 N=2 的边际收益。

---

### P0-2：标量/RVV 后处理与 CU 控制面开销主导端到端时延

#### 实测事实

- 固定 N=3 四格消融中，后段 `(D2, ack]` 恒为 **`18,931` 拍**，占整窗 **64.1%–66.8%（冷）** 与 **70.0%–74.8%（热）**；整个 VME `[L0, D2]` 仅占 `19.5%–27.1%`。
- `fused/B_fused` 与 `fused/C_fused` 的硬件 `rvv_service` 实测 `issue_edges = 576`、`dual_issue_edges = 0`（双 FALU 完全未双发）。
- `dual_contention` 单 Context 热窗：`A_ctx0` `2,111` 拍 vs `B_ctx0` `8,663` 拍（`4.10×`）vs `C_ctx0` `8,975` 拍（`4.25×`），三者有效 MACs（`8,192`）和 L2 流量（`2,048 B` 读 / `512 B` 写）完全一致。

#### 架构推断

- 在融合与消融负载中，Amdahl 定律将任何纯 VME 流水优化的整窗收益上限压制在 `<30%`（实测热窗 `operand_double_only` 仅省 `3.57%`），因为 `CU_RELU_STRIPES` 及标量/向量搬运与 drain 转换循环未能利用双 FALU 并行发射。
- CU 路径相对旧 A 在纯矩阵单任务上的 `3.5×–4.2×` 慢速，反映软件编程化的 `cu_frame` 控制序列（显式 MFE `SUBMIT`/`WAIT`、软件循环驱动 AM 读出与 BF16 打包/写回、W6 终态同步）引入了显著高于旧硬连线 A 路径的固定与逐块控制面成本。

#### 待验证假设

- **H2**：重构 `CU_RELU_STRIPES` 与纯矩阵 drain 写回指令调度（展开独立向量寄存器消除写后读相关、释放双 FALU 同拍发射，或增加硬件辅助 BF16 打包/ReLU 读出微操作）后，能否将 `ablation` 后段 `18,931` 拍压缩 50% 以上，并显著收窄 CU 单任务相对旧 A 的 4× 差额。

---

### P1-3：RVV 供数/单槽向量桥与非 FALU 开销

#### 实测事实

- 在已采用 T038 整数扩宽软件基线的 `rvv_steady` 上：`C_single`（`40,664` 冷 / `40,279` 热）仅消耗 `1,024` 个活跃 FALU 发射拍（占整窗 **2.52%–2.54%**），`C_dual`（`48,582` 冷 / `48,141` 热）消耗 `2,048` 个活跃 FALU 发射拍（占整窗 **4.22%–4.25%**），且所有活跃发射拍均达到 100% 双发（`dual_issue_edges == issue_edges`）。
- **外部已归档历史参考（本轮未重跑，仅作背景索引）**：T037（`out/coral_nexus/T037/supply-Jbhf5t/receipt.json`）实测生产 `vec_dbus_bridge` 为单槽跨 Context 阻塞（单侧延迟 192 拍导致对端桥前等待增 192 拍）；T038（`out/coral_nexus/T038/expand-ayCh0d/receipt.json`）实测仅靠整数扩宽软件改动即将 4K 双跑从 `219,262` 拍降至 `48,582` 拍；T043 早期 RVV 探索已归档于 `archive/rvv-opt-t043`（commit `6633920`）。

#### 架构推断

- 即使在软件扩宽把 4K 端到端时延缩减 4.5× 之后，FALU 计算本身仍仅占任务窗口的 `<4.3%`；其余 `>95%` 耗时分布于 L2↔L1 MFE 传输、单槽向量数据桥供数/写回等待、标量循环与同步。因此，在不先拓宽供数路径前单纯翻倍 FALU 算力（如 4-FALU D 变体）面临极低边际收益风险。

#### 待验证假设

- **H3**：多槽/分离式向量访存桥（消除双 Context 桥前互阻）叠加 L2→Frame 与 RVV 计算的分块双缓冲流水，预期比直接扩充 FALU 数量带来更高的 4K 与融合端到端收益；此假设需待专门供数/调度实验验证。

---

### P1-4：N=3 VME2 峰值节奏缺口（`peak_p` 发射拉长与 `peak_q` 下游 +1 拍滑移）

#### 实测事实

- `peak_p` 与 `peak_q` 均测得 `21/24 REACHED`、`3/24 NOT_REACHED`（均为 `cu_peak_{legacy,tk2,tk1}_n3_i2`）。
- `peak_p` 中 `i2` 的 4 条探针 MAC 的 `issue_edges` 间隔为 `[16, 26, 28]`（`legacy`/`tk2`）和 `[14, 14, 3]`（`tk1`），对应 `launch_intervals = [15, 27, 27]` 与 `[14, 14, 4]`。
- `peak_q` 中 `i2` 的 4 条探针 MAC 的 `issue_edges` 间隔收敛为 **`[4, 4, 4]`**（但原始 `issue_raw.jsonl` 仍记录到非零 C041 lane 0 `valid && !ready` 反压，例如 `cu_peak_tk2_n3_i2` 在 edge `6016`、`issue_raw.jsonl:6154` 处），且在 parent #2 处 **E2 接受到 PE 首 strip 接受多出 1 拍**（`pe_launch_edge - issue_edge` 由 `6` 跳变为 `7`，即 `[6, 6, 7, 7]`），产生 `launch_intervals = [4, 5, 4]`，实测节奏为理论值的 `92.3%`（`1536/13` vs `128`，`768/13` vs `64`）；而 `cu_peak_tm12_n3_i2`（`m=12`、`II=4`）全程 `pe_launch_edge - issue_edge = [6, 6, 6, 6]`、`launch_intervals = [4, 4, 4]` 达到 `REACHED`。

#### 架构推断

- `peak_p` 与 `peak_q` 仅改变了探针提交时机（`dispatch_order` vs `after_peer_input`），即将探针 MAC 的 `issue_edges` 间隔从 `[16, 26, 28]` 收敛到 `[4, 4, 4]`，表明两活动之间的主要差额与双 Context 并发执行窗口调度强相关；而在探针 MAC 已按 `[4, 4, 4]` 发射后，3 个 `m=16` 模式（`legacy`/`tk2`/`tk1`）仍在 parent #2 处一致出现 E2→PE 多出 1 拍滑移，而同 `II=4` 的 `m=12` 模式（`tm12`）未出现，提示残余 1 拍滑移与下游 `i2` 在 `m=16` 配置下的执行/供数时序边界相关。

#### 待验证假设

- **H4a（双 Context 对端输入抢占假设）**：`peak_p` 中 `[16, 26, 28]` 的发射拉长是否主要由对端输入搬运与前端发射资源竞争所致，需在 RTL 波形中逐拍归因。
- **H4b（`i2` 路由/仲裁冲突假设）**：`peak_q` 下 parent #2 处 E2→PE 多出的 1 拍滑移是否源于 `vme2` 的路由/仲裁或操作数/PE 入口冲突，需结合 `derived/traces/peak_q/cu_peak_tk2_n3_i2/trace.perfetto.json`、`peak_q/cu_peak_tk2_n3_i2/pair/passive/edges.jsonl` 与 RTL 波形逐拍追踪；修复后有望在统一树上实现 `24/24 REACHED`，从而合法解锁 W7 v2 的全 Tile 有效算力利用率分母。

---

### P2-5：冷安装字节税与短尾控制面退化

#### 实测事实

- `short_tail`（`12×11×5`，`660` 有效 MACs，仅 `25` 个活跃 MAC 拍）：热单任务 `A_single` `1,174` 拍、`B_single` `1,234` 拍（`+5.11%` 退化）、`C_single` `1,485` 拍（`+26.49%` vs A、`+20.34%` vs B）；热批处理 `A_batch` `2,527`、`B_batch` `2,647`（`+4.75%`）、`C_batch` `3,150`（`+24.65%` vs A、`+19.00%` vs B）。`C_single` 热窗内活跃 MAC 拍占空比仅 **1.68%**（`25 / 1,485`）。
- 全部 37 行的冷→热差额（`task_window_edges`）实测为 **385–3,261 拍**（低端为 `rvv_steady/C_single`，`program_bytes = 172 B`，差额 `385` 拍；高端为 `ablation/operand_double_only`，`program_bytes = 1,728 B`，差额 `3,261` 拍），且随程序字节数显著增长（例如 `ablation/operand_double_only` `1,728 B` 冷前段 `4,058` 拍 vs `ablation/serial` `1,104 B` 冷前段 `2,921` 拍，导致冷窗反转）。

#### 架构推断

- C 配置（N=3）在短尾任务上比 B 多出的 `251` 热拍（`1,485 - 1,234`）来源于多实例阶段组管理、路由绑定与 W6 结算的固定开销，在小计算量任务上无法摊薄；而冷装延迟随 ELF 体积线性增长，使展开循环的复杂调度程序在冷启动场景反受其害。

#### 待验证假设

- **H5**：通过压缩 CU 内核代码体积（循环化/公共子程序）与热驻留预取策略，可消除冷启动反转；对于极短尾任务，运行时/编译器路由策略（如优先调度至低开销单实例路径）可能优于固定走多实例组协议。

---

### P2-6：任务内 Frame 预取重叠 vs 任务间预取顺序

#### 实测事实

- `ablation/B_buffered` 相对 `ablation/B_serial`（相同 `744 B` 代码，仅提前 `SUBMIT 4`）：冷整窗 `293,915 → 279,561`（`+5.13%` 吞吐）、热整窗 `292,477 → 278,125`（`+5.16%`）、稳态 `145,604 → 138,427`（`+5.18%`），实测 **512 个真实 Frame 写 ∩ MAC 共同拍**，零退化。
- `dense_steady` 中 `grouped` vs `interleaved` 预取顺序在热窗对 B（`292,416`）、`pool_control`（`180,117`）、C（`180,117`）均呈 **0.0000%** 差异，冷窗仅 `-0.07%` 至 `+0.21%` 波动。

#### 架构推断

- 任务内半区双缓冲（将下一块 B 的 MFE 写入直接掩盖在当前块 MAC 执行期间）是当前微架构下“零硬件改动、确定正收益”的高性价比编译优化；而任务间 Group DMA 预取排序已被 Tile 端执行时长充分吸收，不再是当前瓶颈。

#### 待验证假设

- **H6**：将任务内双缓冲与 P0-2 的后处理加速结合后，MFE 访存延迟在总窗口中的占比将上升，届时才需重新评估任务间预取顺序与 L2 带宽瓶颈。

---

### P3-7：硬件 D 变体与队列化多 VME 调度演进前置门禁

#### 实测事实

- 本轮路线 A 严格保持 `d_variant = suspended`、`route_b_enabled = false`、`e3 = NOT_EVALUATED`，全部 6 个 D 行和 17 项 D 对照保持挂起；已有 RVV 实验证据与代码完整封存至 `archive/rvv-opt-t043`（tag `archive-rvv-opt-t043-20261217`）。

#### 架构推断

- 基于 P0-1（174 对可观测性能样本多 VME 零并发 MAC）、P0-2（后处理与控制面占 64%–75%）与 P1-3（4K FALU 活跃拍仅占 `<4.3%`）的综合实测图景，下一代架构优化应遵循 **“先供数与后处理、再前端解耦/队列化多 VME 调度、最后算力扩宽（D）”** 的投入顺序。

#### 待验证假设

- **H7**：当上述 P0–P1 瓶颈收敛并闭合 `24/24` 峰值校准后，再按 W7 v2 正式双域签封流程登记正式阈值并重启 E3 验收。

---

## 6. 复现环境、原始证据索引与派生分析产物

### 6.1 统一构建与源码环境

- **分支与基线**：`coral-nexus-multi-vme`（从 `12aefe2` 切出，仅含非 RVV 樱桃采摘 `T043-N/P/Q` 与路线 A 预登记/复评器；硬件 RTL/补丁/冻结协议/W7 v1/v2 正式合同零修改）
- **锁定镜像**：`coral-nexus-builder:c002`（离线 `--network none --read-only`）
- **统一物化树（`work_tree_digest`）**：`b796527e48583167bb6f77f8b30a6a894aa4419720070708426543277a86f5ac`
- **9 个同源构建库（8 执行库 + 1 ABI `transport` 库）**：`cs1_c2`（VME-native）、`cu_c2_n1..4`、`cu_exec_r5_n1..3`（`table_version=3`）与 `transport`（`CN_BUILD_CU_TRANSPORT=1`）。其中：
  - **独立只读复评器 `cu_abc_facts_grade.py` v2.0.0 复算范围**：强制要求归档目录之外的 `--witness` 与 `--witness-sha256`，从验证后的 8 执行库独立重算 `subject_sha256`（含目标名/标志位逐项核验），并从原始流独立复算 24 行功能矩阵（11 AT + 10/10 W6 `release.yaml` 摘要）、37×6=222 对 A/B/C 测量、48 对 P/Q 峰值校准（含全 peer+probe C041↔E2↔PE 时序绑定）、独立 `G1`/`G1_cu` `cn_gate/v1` 报告及 `cu_freeze`/v1/v2/schema-isolation 实时守卫（写入 `abc-recheck-v2/receipt.json`）。
  - **历史 v1 归档 `archive.sh` 封签与专项核验范围**：全部 9 个库（含 `transport`）与 W6 `release.yaml` 摘要由历史 `build_all.sh` 及 [auxiliary_pins_check.json](../../out/coral_nexus/T013/abc-facts-a9d5ye/audits/auxiliary_pins_check.json) 核验，连同 `gates/contracts_abi/abi.xml`（60/60、0 跳过）和 5/5 `formal/*/cold/result.json` 共同封入 `abc-facts-a9d5ye.tar.gz`（原样保留未改）。
- **门禁与回归**：
  - `cn sources verify`：`pass: true`；`freeze_check.py cu verify`：rc=0（`candidate_sha256 = 502a378ec5c25cf7f88364df9740473ce950906d62ebb6f81cb63878ea133777`）
  - 独立 `G1`（`checks_count = 8`, `scope = null`）与 `G1 --scope cu`（`checks_count = 9`, `scope = "cu"`, `cu.seal = 502a378ec5c25cf7f88364df9740473ce950906d62ebb6f81cb63878ea133777`）：均 `pass: true`
  - 单元测试：完整 `checkers/` + `contracts/` **2,529 通过 / 0 失败**（含路线 A 专项与峰值/N1-PE/RVV-supply 109 项）；锁定容器内 `test_cu_setup_abi.py` **60 通过 / 0 跳过 / 0 失败**

### 6.2 LeanHardware 5 项叶级固定目标冷重放（统一物化树）

| 固定目标模块       | RTL 源码 / 物化来源                                           | 结论       | `imported_sha256`                                                  |
| ------------------ | ------------------------------------------------------------- | ---------- | ------------------------------------------------------------------ |
| `vme_phase_select` | `hardware/coral_nexus/rtl/vme/vme_phase_select.sv`            | **PROVED** | `8318a95aeee2e0a7de27a5979983002080146ae3550c4b3b66325ab8a69eae94` |
| `cu_route_gate`    | `hardware/coral_nexus/rtl/vme/cu_route_gate.sv`               | **PROVED** | `bceaa58483544a1626a0ac22129fbe1c1a338c1e91d61f06eb450541f98f42ad` |
| `cu_am_gate`       | `hardware/coral_nexus/rtl/vme/cu_am_gate.sv`                  | **PROVED** | `fef7ecebb18bb2b84bcd3a1b454cf72db551dbd559833de6fe41ad72754b41e6` |
| `cu_owner_gate`    | `hardware/coral_nexus/rtl/vme/cu_owner_gate.sv`               | **PROVED** | `b08d57bee2263aa150ec9ec1c7c1c546f23ab84ab281fe1583a5ce8e765dc331` |
| `cn_cu_drain_gate` | `materialized coralnpu/hdl/verilog/rvv/design/rvv_backend.sv` | **PROVED** | `7bc180f90cb60ef4af3605299be3f1ee54c9698ac5ea3d9b03d1676127b2c76c` |

> 上述证明仅覆盖 5 个组合门叶级固定目标，不宣称整 Tile 无界时序证明；整 Tile 时序由本轮 24 功能行 + 222 A/B/C 对 + 48 峰值对真实 RTL 运行验证。

### 6.3 派生分析产物与断网复算入口

- **v2.0.0 外部见证复核收据**：[abc-recheck-v2/receipt.json](../../out/coral_nexus/T013/abc-recheck-v2/receipt.json)（SHA-256 `e0352e8bfd35820b120a462b1bad46a55db8a14818d24a614d8efcc1aaf9bc66`）· 外部快照见证 [witness.json](../../out/coral_nexus/T013/abc-recheck-v2/external/witness.json)（SHA-256 `437e168db5d7a0ca0bea86096a44f852f0750c0c938fae69199ee1c9207d1f31`）· R1–R9 实时反例审计 [challenges_v2.json](../../out/coral_nexus/T013/abc-recheck-v2/challenges_v2.json)
- **历史 v1 原始收据与索引（未修改）**：[abc-facts-a9d5ye/receipt.json](../../out/coral_nexus/T013/abc-facts-a9d5ye/receipt.json)（SHA-256 `d5c14a167df2d52d2964f367544e9b8fdb5686d1f909ac8757b26437aef0dc87`）· [index.json](../../out/coral_nexus/T013/abc-facts-a9d5ye/index.json)（SHA-256 `f9623312356966cbeffde30b9bd01987e24abe7ec3b7ff54ffe2af0cc67c7500`）
- **派生索引**：[derived/index.json](../../out/coral_nexus/T013/abc-facts-a9d5ye/derived/index.json) — 含 **104 份唯一 ELF 反汇编**（零 `<unknown>`，逐字核验一致）与 **52 份经 `trace_processor_shell` SQL 校验的 Perfetto Trace**（共 `641,747` 条退休点，`1 us == 1 DUT posedge`，零导入错误/丢数据，退休拍不作发射拍）。
- **代表性 Trace 路径示例**：
  - 稠密长 K：[C_dual_grouped cold](../../out/coral_nexus/T013/abc-facts-a9d5ye/derived/traces/measurements/dense_steady/C_dual_grouped/cold/1/trace.perfetto.json)
  - 固定 N=3 消融：[both_double warm](../../out/coral_nexus/T013/abc-facts-a9d5ye/derived/traces/measurements/ablation/both_double/warm/1/trace.perfetto.json)
  - B 半区预取：[B_buffered cold](../../out/coral_nexus/T013/abc-facts-a9d5ye/derived/traces/measurements/ablation/B_buffered/cold/1/trace.perfetto.json)
  - VME2 峰值缺口对照：[peak_p tk2 i2](../../out/coral_nexus/T013/abc-facts-a9d5ye/derived/traces/peak_p/cu_peak_tk2_n3_i2/trace.perfetto.json) · [peak_q tk2 i2](../../out/coral_nexus/T013/abc-facts-a9d5ye/derived/traces/peak_q/cu_peak_tk2_n3_i2/trace.perfetto.json)
- **断网离线归档与两套复算入口**：
  1. **历史 v1 归档一键复算（归档内自带 v1 复评器快照，未修改）**：归档 `~/.local/share/coral-nexus/archives/T013/abc-facts-a9d5ye.tar.gz`（SHA-256 `3d1e631c3977522022580aa0940be344017ff814ce00d187cdb152c6795970f8`），在任意空目录解包后执行 `bash out/coral_nexus/T013/abc-facts-a9d5ye/archive.sh replay`，在 `--network none --read-only` 的 `coral-nexus-builder:c002` 容器内逐成员验签并逐字节复算历史 v1 收据（exit 0）。
  2. **当前 v2.0.0 外部见证复核入口（强制外部 `--witness` / `--witness-sha256`）**：
     ```bash
     conda run -n elenor-validator python -B \
       -m hardware.coral_nexus.verification.checkers.cu_abc_facts_grade \
       --index out/coral_nexus/T013/abc-facts-a9d5ye/index.json \
       --witness out/coral_nexus/T013/abc-recheck-v2/external/witness.json \
       --witness-sha256 437e168db5d7a0ca0bea86096a44f852f0750c0c938fae69199ee1c9207d1f31 \
       --out /tmp/route_a_v2_receipt.json --root .
     cmp out/coral_nexus/T013/abc-recheck-v2/receipt.json /tmp/route_a_v2_receipt.json
     ```
