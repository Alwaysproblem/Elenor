# W7 性能合同 v2 与 T002 修订 5 治理草案（基于实测 facts-only 证据）

> **治理状态：草案待独立签批（`threshold_evaluated: false`、`perf_verdict: "facts_only"`、`perf_reason: "CU_NO_REGISTERED_THRESHOLD"`）。**
> 本草案严格依据单次新鲜 attempt [workloads-ablation-9ka18K](../../out/coral_nexus/T013/workloads-ablation-9ka18K/receipt.json) 的真实 RTL 实测数据与 [AT-06 复验 r2](../../out/coral_nexus/T013/at06-r2-iYUbGF/receipt.json) 汇总，**未修改任何冻结协议/合同/RTL 文件**，**未自批任何性能阈值**，**未实现未获批的 D 变体（`cu_c2_n3_rvv`）**，**未评估 E3**；[tasks.md](tasks.md) 中 `T011` 与 `T013` 均保持未勾选。

## 0. 证据溯源与零冻结改动核验

| 字段                                | 实测值                                                                                                                                                                                                |
| ----------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Attempt 目录                        | [out/coral_nexus/T013/workloads-ablation-9ka18K](../../out/coral_nexus/T013/workloads-ablation-9ka18K)                                                                                                |
| 归档路径                            | `~/.local/share/coral-nexus/archives/T013/workloads-ablation-9ka18K.tar.gz`（110 MiB）                                                                                                                |
| 归档 SHA-256                        | `2cc589b0f0711b94b5984a9ea67f66fac20fa2b5eef2907f9c075a801d1ce949`                                                                                                                                    |
| 收据 SHA-256                        | `a38bf35285150af25160d781023bc64addfecff59c15a7c73f69296163790840`（221 项原始流与报告摘要）                                                                                                          |
| 共同 `work_tree_digest`（4 库全同） | `6937f9aabd2d5fe8c38645ab67fb38c13e9447118fc71ff29d51fe734ebb2fe1`                                                                                                                                    |
| 共同 `materialize_manifest_sha256`  | `7b6e8a4ed144ea82554b54f3a22a9c6a91e244615cf345c8714ae6559dd49050`                                                                                                                                    |
| 4 份新鲜 RTL 库 SHA-256             | `cs1_c2` VME-native `7f9b5766559d2700…` · `cu_c2_n1` `638f8acfa264733c…` · `cu_c2_n2` `73f7dd3144131653…` · `cu_c2_n3` `37272e278dac8229…`                                                            |
| 19 份新鲜 Package                   | 全部 `reload_identical: true`（`inputs.sha256` 126 条全部核验）                                                                                                                                       |
| 离线零 RTL 重放                     | [verify.py](../../out/coral_nexus/T013/workloads-ablation-9ka18K/verify.py) 宿主机及洁净 `/tmp` 解包重放均 `PASS`；6 项缺件全部拒绝                                                                   |
| 真实流负变异                        | [negative.py](../../out/coral_nexus/T013/workloads-ablation-9ka18K/negative.py) 9/9 项全拒（[negative_mutations.json](../../out/coral_nexus/T013/workloads-ablation-9ka18K/negative_mutations.json)） |
| 既有回归与零冻结核验                | `cn sources verify` PASS；`cn unit --suite contracts` 1805 passed (24 skipped)；`checkers+contracts` pytest 2040 passed；冻结文件修改数 **0**                                                         |

### 评审意见与决策（§0）

**接受为探索性记录，不接受为性能签收或全项功能通过的证明。** 四库的物化树摘要一致，[归档摘要](../../out/coral_nexus/T013/workloads-ablation-9ka18K/archive.sha256)与[成员清单中的收据摘要](../../out/coral_nexus/T013/workloads-ablation-9ka18K/members.sha256#L1940)均与表中登记值相符。AT-06 r2 是另一份 N=2 运行，只能佐证观测方法，不能补入本次 N=3 的计时或事件交集。

- [现行预登记](../../hardware/coral_nexus/verification/matrix/cu_prereg.yaml#L5)只授权 A 功能对照。已有 B/C 拍数不得追认为候选样本；`facts_only` 限制结论，不豁免先登记后测量的要求。以下均为技术评审意见，不授予解封或执行权。
- [verify.py](../../out/coral_nexus/T013/workloads-ablation-9ka18K/verify.py#L85)复评四格及五项负载，逐项比较负载 `summary.json`，但未重建并比对顶层 `receipt.json`，也未核对冻结成员相对前版的差异。正式交付须另附收据重算结果、冻结清单基准与差异、回归日志和 24 项跳过的处置；不把摘要匹配写成独立重放。

---

## 1. 固定实例数（N=3，单 VME `task_pairs=1`）四格双缓冲消融实测

四格均在完全相同的 `cu_c2_n3` R3 操作数流硬件数据面上运行，输入、独立 C047 原始 FP32 D 字、24,192 有效乘数对、`(VME=20, RVV=1)` flags 及最终 1,536 B Y（`y_sha256` 完全一致）逐位相同，且每格均通过 `normal`/`passive` 无扰动对拍与 `check_success`（`task_clear`）闭包。

> **R3 单阶段槽保活声明**：冻结的 `cu_progress.py:237-241,716-717` 与 `cu_operand.py:42-44` 规定 R3 下单次 `phase` 关闭最后一条开放链会释放 slot 0，静态拒绝 `banks=[0,0,0]`。因此 `serial` 与 `operand_double_only` 保留 `banks=[0,1,0]` 仅作 R3 槽保活载体，并严格在旧链全部 16 行 drain 完成、`CHAIN_END` 与 `CN_WAIT` 成功之后才 seed 下一链（离线 grader 硬验 `|M(j)∩D(i)| == 0` 且 `wait(i) < seed(i+1)`）。

| 消融格                          | 操作数组 / L1 输入半区 | 跨块 `L∩M` | 跨块 `M∩D` | 三交集 `L∩M∩D` | VME 阶段 `[L0..D2]`（拍 / 相对 serial） | 后处理 `[D2..ACK]`（拍 / 占比） | 端到端 Task 窗（拍） | 完整观测窗（拍） | 原始行首见证（`passive/edges.jsonl`）                              |
| ------------------------------- | ---------------------- | ---------: | ---------: | -------------: | --------------------------------------- | ------------------------------- | -------------------: | ---------------: | ------------------------------------------------------------------ |
| `serial`                        | `(0,0,0)` / 单半区     |          0 |          0 |              0 | `6,487`（1.000×，22.9%）                | `18,931`（66.8%）               |             `28,339` |         `29,297` | —（严格串行：`max(D0)<min(L1)`、`wait0<seed1`）                    |
| `operand_double_only`           | `(0,1,0)` / 双半区     |     **16** |          0 |              0 | **`5,580`（1.163×，19.5%）**            | `18,931`（66.3%）               |             `28,569` |         `29,527` | `L1∩M0` edge `5440` line `16319`；`L2∩M1` edge `7445` line `22334` |
| `am_double_only`                | `(0,0,0)` / 单半区     |          0 |     **12** |              0 | `7,330`（0.885×，24.8%）                | `18,931`（64.1%）               |             `29,532` |         `30,491` | `M1∩D0` edge `5380` line `16139`；`M2∩D1` edge `8226` line `24677` |
| `both_double`（`cu_pipeline3`） | `(0,1,0)` / 双半区     |      **8** |     **10** |          **8** | **`5,922`（1.095×，20.9%）**            | `18,931`（66.8%）               |             `28,360` |         `29,318` | `L2∩M1∩D0` edge `5765` line `17294`                                |

### 关键工程发现

1. **硬件流水重叠真实成立，且 VME 阶段本身实现 1.10×–1.16× 加速**：`operand_double_only` 将 `[L0..D2]` 从 `6,487` 拍缩至 `5,580` 拍（节省 `907` 拍，**1.163×**），`both_double` 缩至 `5,922` 拍（节省 `565` 拍，**1.095×**）并同时展示 8 拍硬件三交集 `L2∩M1∩D0`。
2. **`am_double_only` 单靠 AM 交替在 K=32 下反而偏慢（`7,330` vs `6,487` 拍）**：因为单半区无法掩盖 L2→L1 DMA 等待，而每行交错 `VTMV_V_T` 与 `VTFMM` 引入额外的 `CU_ACC_MODE`/`CU_TK2_MODE` 模式切换开销。
3. **端到端冷单 Task 受 `CU_RELU_STRIPES` 标量扩宽与冷安装支配（~77%–80%）**：四格在 `D2` 之后的 ReLU 后处理完全相同（精确 `18,931` 拍，占总 Task 窗 **64.1%–66.8%**），冷启动安装占 10%–14%；因此仅比较单次冷启动 K=32 融合 ReLU 的端到端总拍会完全掩盖 VME 流水加速——**W7 Perf Contract v2 必须区分「冷/热驻留」与「VME 阶段 vs 端到端」口径**。

### 评审意见与决策（§1）

**接受四格作为固定硬件的调度消融；不接受端到端加速或物理单双 AM 容量对比的结论。** `banks=[0,1,0]` 未减少物理 bank。串行对照靠等待和禁止跨块重叠实现，不能据此推算少一份 AM 的收益。[第 5765 拍](../../out/coral_nexus/T013/workloads-ablation-9ka18K/ablation/both_double/passive/edges.jsonl#L17294)在同一实例、owner 和 phase 下确有块 2 装入、有效 MAC 和块 0 读出，保留三交集见证。

按[四格原始端点](../../out/coral_nexus/T013/workloads-ablation-9ka18K/ablation/ablation_suite.json)将 Task 拆为 `[接纳,L0)`、`[L0,D2]`、`(D2,ACK]`。末段是 `ACK − D2 = 18,931` 拍，不能重复计入 D2。相对串行，输入双缓冲的前段多 1,137 拍、中段省 907 拍，整窗慢 230 拍；两者皆开的前段多 586 拍、中段省 565 拍，整窗慢 21 拍。**本次冷 Task 最快的是串行。** 前段不全是安装，末段也包含写回；模式切换、DMA 等待和扩宽各占多少，须以分段事件或单因素对照验证。补报同驻留条件下的连续块间隔再判断稳态收益。

---

## 2. 五项预登记负载（`cu_prereg.yaml`）跨变体 `facts_only` 实测总表

### 2.1 `dense_steady`（M=16, N=16, K=256, 16 输出块 = 1,048,576 MACs，冷+热稳态）

> Variant A（`cs1_c2`）在冻结 `cs1_reference.yaml` 中无 K=256 `vme_frame` 模板（仅 K=32 `matmul_kblock`）；以下 4 组 CU 变体全部产出逐位一致的 16 块输出摘要。

| 变体                   | 目标 / VME 分配                                 | 驻留（cold / warm / shared） | 端到端 Task 窗（拍） | 端到端有效 MAC/拍 |  相对 B 加速 | 内部稳态窗（12 块 = 786,432 MACs，拍） | 稳态有效 MAC/拍 |   稳态相对 B | 各物理实例 PE 拍           |
| ---------------------- | ----------------------------------------------- | ---------------------------- | -------------------: | ----------------: | -----------: | -------------------------------------: | --------------: | -----------: | -------------------------- |
| `B_n1_1vme`            | `cu_c2_n1`（1 VME，ctx0 8 波）                  | `1 / 7 / 0`                  |            `293,750` |           `3.570` |     `1.000×` |             `219,076`（每热波 35,696） |         `3.590` |     `1.000×` | `{0: 12288}`               |
| `C_n3_pair_2vme`       | `cu_c2_n3`（`task_pairs=2`，ctx0 8 波）         | `1 / 7 / 0`                  |            `269,651` |           `3.889` |     `1.089×` |             `201,089`（每热波 32,699） |         `3.911` |     `1.089×` | `{0: 6144, 1: 6144, 2: 0}` |
| `pool_control_n2_2vme` | `cu_c2_n2`（2 VME，ctx0 4 波 + ctx1 4 波）      | `1 / 7 / 0`                  |        **`226,915`** |       **`4.621`** | **`1.295×`** |                          **`158,353`** |     **`4.966`** | **`1.383×`** | `{0: 12288, 1: 0}`         |
| `C_n3_3vme`            | `cu_c2_n3`（非对称 2+1，ctx0 5 波 + ctx1 3 波） | `2 / 6 / 0`                  |        **`228,961`** |       **`4.580`** | **`1.283×`** |                          **`160,399`** |     **`4.903`** | **`1.366×`** | `{0: 8448, 1: 3840, 2: 0}` |

**瓶颈归因（诚实披露）**：

1. 16 块 K=256 的物理 PE 接受总拍为 `16 × 128 × 6 = 12,288` 拍（仅占 `pool_control` 端到端的 **5.4%**）。其余 ~94.6% 由两部分主宰：① 冻结 `cu_progress.py:610`（`CU_OUTPUT_ORDER`）强制每波做一次 `CU_IDENTITY_STRIPES` 标量扩宽（每 2-block 波 ~15k 拍 × 8 波 ≈ 120k 拍）；② 单 Tile 共享标量发射与单口 W4 向量 LSU（`vle16.v` 供数）+ 顺序 Group HBM→L2 prefetch（`pool_control` 与 `C_n3_3vme` 中 ctx1 分别在第 87,502 与 121,180 拍才完成首波预取准入）。
2. 在双 Context 真正重叠的并发段内（如 `pool_control` `[87502..147277]`、`C_n3_3vme` `[121180..178775]`），每波仅慢 ~16%（38k vs 32.7k），实现约 **1.72× 并发吞吐**；但在全窗尺度上，单条 VTFMM 仅占 6 拍、供数+标量后处理占比 >94%，故 `multi_vme_concurrent_edges = 0`。

### 2.2 `short_tail`（M=12, N=11, K=5, 660 MACs，`matmul_kblock_tail`）与诊断对照

| 变体                              | 负载 / 形状                                                     | 状态                                  | 端到端 Task 窗（拍） | 冷波 / 热波（拍） | 驻留（cold / warm） | 备注                                                                                                                        |
| --------------------------------- | --------------------------------------------------------------- | ------------------------------------- | -------------------: | ----------------: | ------------------- | --------------------------------------------------------------------------------------------------------------------------- |
| `A`（`cs1_c2`）                   | **正式 `short_tail`** `matmul_kblock_tail`（12×11×5, 660 MACs） | `PASS`（`facts_only`）                |              `3,214` |   `1,861 / 1,174` | `1 / 1`             | 正式 C048 尾块；触发 1 条 `CN_RTL_BUG_GEN_GT0_FLAG_TAG_TRUNCATION`（见 §5.1）                                               |
| `B` / `C` 正式 `short_tail`       | `12×11×5` (`c048_tm12`, TK1, 264 B)                             | **`BLOCKED_BY_FROZEN_CU_MODE_TABLE`** |                    — |                 — | —                   | 冻结 `vme_native_engine.sv:282` 与 `cu_progress.py:56-63,353,963` 仅准入 TK2 (`tm=16, tk=2, tn∈{8,12,16}`)，需 T002 R5 解锁 |
| `B` 诊断对照（`diagnostic_only`） | `cu_short_k_ctrl`（16×16×6, 1,536 MACs）                        | `PASS`（非 `short_tail` 替代品）      |             `16,120` |   `8,402 / 7,442` | `1 / 1`             | 暴露 CU 固定启动 + 强制 `CU_IDENTITY_STRIPES` 开销（~7k 拍）                                                                |
| `C` 诊断对照（`diagnostic_only`） | `cu_short_k_ctrl`（16×16×6, 1,536 MACs）                        | `PASS`（非 `short_tail` 替代品）      |             `16,754` |   `8,724 / 7,754` | `1 / 1`             | 与 B 逐位一致                                                                                                               |

### 2.3 `fused`（M=16, N=16, K=32, 3 全掩码块 = 24,576 MACs + ReLU，同最终 Y 对照）

| 变体                                             |  任务数 | L2 总流量（B） | 额外任务 / 额外 L2 流量             |                         端到端 Task 窗（拍） | 相对非融合 A 加速 | 最终 Y 摘要 |
| ------------------------------------------------ | ------: | -------------: | ----------------------------------- | -------------------------------------------: | ----------------: | ----------- |
| `A` 非融合（`3×matmul_kblock + 3×rvv_relu_256`） |     `6` |       `10,752` | `+5 tasks`, **`+3,072 B (+40.0%)`** | `29,846`（Stage1 `7,299` + Stage2 `22,547`） |          `1.000×` | 逐位一致    |
| `B` 融合（`cu_c2_n1`, `cu_fused3_full_n1`）      | **`1`** |    **`7,680`** | 基线（省 28.6% L2）                 |                                 **`27,262`** |      **`1.095×`** | 逐位一致    |
| `C` 融合（`cu_c2_n3`, `cu_fused3_full_n3`）      | **`1`** |    **`7,680`** | 基线（省 28.6% L2）                 |                                 **`28,074`** |      **`1.063×`** | 逐位一致    |

> **观察**：A 的 Stage 2（`3×rvv_relu_256`）单独就耗掉 `22,547` 拍（75.5%），与 B/C 内联 `CU_RELU_STRIPES`（~18.9k 拍）受制于完全相同的标量 BF16→FP32 扩宽；融合实实在在省去 5 次任务调度与 3,072 B 中间 C 往返 L2，并在真实 RTL 上跑出 **1.063×–1.095×** 净加速。

### 2.4 `dual_contention`（`w5_matmul_dual.yaml`：`lcg_ctx0` + `dyadic_ctx1`，16,384 MACs）

| 变体           | 目标                                        | `ctx0` 单跑（拍） | `ctx1` 单跑（拍） | `dual` 双跑（拍） |        `dual / (ctx0+ctx1)` | `dual` 有效 MAC/拍 | 备注                            |
| -------------- | ------------------------------------------- | ----------------: | ----------------: | ----------------: | --------------------------: | -----------------: | ------------------------------- |
| `A`            | `cs1_c2`（1 VME，无标量后处理）             |           `2,720` |           `2,720` |           `4,437` |                     `0.816` |            `3.693` | 无 `CU_IDENTITY_STRIPES` 强制税 |
| `B`            | `cu_c2_n1`（1 VME + `CU_IDENTITY_STRIPES`） |           `9,623` |           `9,623` |          `18,556` |       `0.964`（近完全串行） |            `0.883` | 单 VME + 强制 ~7k 标量后处理    |
| `pool_control` | `cu_c2_n2`（2 VME + `CU_IDENTITY_STRIPES`） |           `9,945` |           `9,833` |      **`10,938`** | **`0.553`（相对 B 1.70×）** |            `1.498` | 双 Context 接近线性 2× 扩展     |
| `C`            | `cu_c2_n3`（3 VME + `CU_IDENTITY_STRIPES`） |           `9,945` |           `9,833` |      **`10,938`** | **`0.553`（相对 B 1.70×）** |            `1.498` | 与 `pool_control` 同速          |

> **关键发现**：`pool_control` 与 `C` 在双 Context 竞争下相比 `B` 取得 **1.70× 实测加速**（`10,938` vs `18,556`，并发比 `0.553` 逼近理想 `0.50`）。B/C 单 Context 比 A 多出的 ~7,000 拍几乎全部来自冻结 `cu_progress.py:610` 强制的 `CU_IDENTITY_STRIPES` 标量扩宽（见 §5.3）。

### 评审意见与决策（§2）

**保留实测值，退回跨变体达标结论。** [逐波报告](../../out/coral_nexus/T013/workloads-ablation-9ka18K/workloads/workloads_summary.json)的 `frozen_rtl_bug_witness` 不只出现在短尾：稠密四组共 26 波、非融合 A 的 `mm1` 和正式短尾 A 的热波均有分账不符，另有两条诊断波。[当前检查器](../../hardware/coral_nexus/verification/checkers/cu_workloads_check.py#L444)容许部分非零代次的快照为零。退休 flags 的按位或正确不能代替 Task 分账正确；受影响行保留作缺陷证据，功能判失败，不参与收益判定。

1. **稠密：** 接受批窗口，不接受“纯热稳态”或多 VME 同拍加速。四组多实例有效 MAC 共同拍均为 0；`pool_control` 只有实例 0 做 MAC，`C_n3_3vme` 的实例 2 为 0。[去首尾波](../../hardware/coral_nexus/verification/checkers/cu_workloads_check.py#L586)仍把 [C 的 ctx1 首波](../../out/coral_nexus/T013/workloads-ablation-9ka18K/workloads/dense_steady/summary.json)（121,180 拍接纳、第二份程序冷装）算入。按程序身份和 epoch 分开预热；用相同调度比较 B 与 C 双链，另列双 Context 效果。交错预取可作独立对照，不能只给候选优化预取。
2. **短尾：** B/C 继续阻塞，诊断形状不得替代。660 MAC 是每波工作量；3,214 拍是两波共 1,320 MAC 的批窗口，含波间 179 拍，不能与单波混算。
3. **融合：** [A 的两段分别启动，ReLU 输入取自 oracle 的 C](../../hardware/coral_nexus/verification/checkers/test_cu_workloads.py#L1329)，[29,846 拍是两段之和](../../hardware/coral_nexus/verification/checkers/test_cu_workloads.py#L1380)。保留同 Y、少 5 个 Task 和少 3,072 B 逻辑流量；不认作连续端到端净加速。重测须在同一次运行中让 ReLU 读取实际落入 L2 的 C，从首个接纳计到最后 Y 可见，并用事务核对字节数。
4. **双 Context：** 接受相对 B 的 1.70×，但 [C 与池对照](../../out/coral_nexus/T013/workloads-ablation-9ka18K/workloads/dual_contention/summary.json)均为 10,938 拍，慢于 A 的 4,437 拍，且多 VME 同拍 MAC 为 0。`0.553` 衡量相对各自单跑之和的用时，不证明物理算力翻倍。第五项纯 RVV 见 §3。

---

## 3. T011 Phase A 长流（`rvv_steady` 4,096 元素）瓶颈归因与 D 路线建议

在 `cu_c2_n3`（`rvv_service_variant: original`，`NUM_FALU=2`, `VLEN=128`）上完成 4,096 元素 BF16 独立加法（`rvv_fadd_4096`）单/双 Context 完整被动采样（`rvv_service.jsonl` + `rvv_falu_uop.jsonl` + `issue_raw.jsonl` + `retirements.jsonl` 逐拍 1-to-1 绑定，C049 输出与 `fflags` `ctx0:0x01 / ctx1:0x05` 逐位一致）：

| 指标                                                        |                     `rvv_steady` 单 Context（4,096 元素） |                     `rvv_steady` 双 Context（8,192 元素） |
| ----------------------------------------------------------- | --------------------------------------------------------: | --------------------------------------------------------: |
| 端到端 Task 窗（拍）                                        |                                                 `199,516` |        `219,262`（双倍输出仅 +9.9% → **1.82× SMT 吞吐**） |
| 连续 FALU 服务窗 `[first_o..last_u]`（拍）                  |                                                 `165,647` |                                                 `184,621` |
| 实测有效输出元素 / 有效 FALU 运算元素                       |                                         `4,096` / `8,192` |                                        `8,192` / `16,384` |
| 端到端有效输出元素 / Task 拍                                |                                                `0.020530` |                                                `0.037362` |
| **纯向量计算段总拍数（占 Task 窗比例）**                    |                                      **`4,992`（2.50%）** |                                     **`14,588`（6.65%）** |
| **非向量开销（标量 BF16→FP32 扩宽等）占比**                 | **`97.50%`**（`24,584` 标量扩宽指令 vs `2,688` 向量指令） | **`93.35%`**（`49,168` 标量扩宽指令 vs `5,376` 向量指令） |
| 全服务窗 **`rs_empty_ratio`**                               |                       **`99.23%`**（`164,367 / 165,647`） |                       **`98.62%`**（`182,082 / 184,621`） |
| `rs_wait_cycles` / `head_wait_cycles` / `tail_ready_cycles` |                                       **`0` / `0` / `0`** |                                       **`0` / `0` / `0`** |
| `return.blocked_cycles`（两台 FALU 返回阻塞）               |                                              **`[0, 0]`** |                                              **`[0, 0]`** |
| `issue_when_work_ratio`（有工作即发射率）                   |                                               **`1.000`** |                                               **`1.000`** |
| 纯向量段内 FALU 发射直方图（`0 / 1 / 2` 发射拍）            |         `3,712 / 512 / 768`（忙率 `25.6%`，双发 `15.4%`） |      `12,049 / 982 / 1,557`（忙率 `17.4%`，双发 `10.7%`） |
| 纯向量段内有效运算元素 / 拍（有效输出元素 / 拍）            |                                        `1.641`（`0.821`） |                                        `1.123`（`0.562`） |

### 决定性归因结论与 D1 / D2 / D3 路线建议

1. **D1（FALU 指派仲裁泛化）在当前 4K BF16 负载上收益严格为 `0`**：`head_wait = 0`、`tail_ready = 0`、`issue_when_work = 1.000`，双路优先硬接未造成任何一拍可回收损失。
2. **盲目实施 D2（扩 `NUM_FALU=4`）或 D3（unit 内部扩并）在当前 BF16 负载上端到端加速 `< 1%`**：
   - 全窗 **97.5%（单 Context）/ 93.4%（双 Context）** 耗费在 `lhu/slli/sw` 标量 BF16→FP32 扩宽循环（同时这也是 `ablation` 66.8%、`fused` 75.5%、`dual_contention` ~7k 拍与 `dense_steady` ~120k 拍的共同头号瓶颈！）。
   - 即便剥离标量扩宽、只看 2.5% 的纯向量突发段（`4,992` 拍），FALU 也仅忙 `25.6%`、`dispatch_stall = 0`、`return_blocked = [0, 0]`——受限于每 64 元素需 `16×vle32.v + 8×vse16.v`（24 条访存）才供出 `8×vfadd + 8×vfncvt`（16 条运算），属于**标量扩宽 + 访存供给双受限**，FALU 远未饱和。
3. **推荐的 T011 变体 D 演进路径（供签批二选一或组合）**：
   - **选项 D-Recommended（先消标量扩宽瓶颈，再评计算扩展）**：在 T002 R5 中登记面向 BF16 向量化的原生扩宽支持（如 RVV 内部 BF16→FP32 向量移位/扩宽路径 `vle16.v + vzext.vf2 + vsll.vi 16` 或 `vfwcvtbf16`，不扩 VLEN、不破坏现有冻结编码），可一次性把 `rvv_steady` 端到端压缩 **>10×**、把 `fused`/`ablation` 端到端压缩 **~2–3×**；之后若纯向量段进入 FALU 饱和区，再以真实饱和证据实施 D2（`NUM_FALU=4`）。
   - **选项 D-ComputeBound-Only（登记纯计算受限的新 C049 Oracle 方程串）**：若希望在不改 BF16 扩宽的前提下单独隔离并验收 D2/D3 计算上限，须在 W7 Perf Contract v2 中登记一条**高算存比新 oracle 方程串**（例如 `Y[i] = narrow_rne(f_k(X[i], B[i]))`，其中 `f_k` 为连续 `k=8` 步独立 `vfmacc.vv`/`vfadd.vv` 链，每组 `vle32` 供出 64+ 个 FALU uop，使 `rs_empty_ratio` 降至 <20% 并实测饱和 `NUM_FALU=2`），随后再对照实施 D2（`cu_c2_n3_rvv`）。

### 评审意见与决策（§3）

**选择先改善供数、再决定是否扩算力。暂缓 D1/D2/D3，不直接上四路 FALU。** 现有记录支持“本负载未见 RS 队头等待或返回阻塞”，不支持把 D1 收益严格定为零，或把 D2/D3 的 `<1%`、扩宽的 `>10×` 和 `2–3×` 当成预测承诺。1.82× 是双倍工作量下的原版 RVV 聚合吞吐比，不是 D 相对 C 的收益。

- **先修正计数。** [突发段统计](../../hardware/coral_nexus/verification/checkers/cu_workloads_check.py#L824)按超过 100 拍的 FALU 空档切段，补集包含加载、存储、控制及等待；97.50% / 93.35% 不能全归给标量扩宽。段内阻塞读取了[流中不存在的 `d`、`c` 字段](../../hardware/coral_nexus/verification/checkers/rvv_service_check.py#L13)，默认零使两项恒为零。单 Context 首段内[第 31974 拍](../../out/coral_nexus/T013/workloads-ablation-9ka18K/workloads/rvv_steady/C_n3_single/passive/probe/rvv_service.jsonl#L31975)的 `o=7, g=151` 已显示 lane 1、2 有请求但 ROB 未就绪；[全服务窗](../../out/coral_nexus/T013/workloads-ablation-9ka18K/workloads/rvv_steady/summary.json)单/双 Context 的 `rob_wait_cycles` 分别为 384/149。按[逐 lane 握手](../../hardware/coral_nexus/verification/checkers/rvv_service_check.py#L303)重算派发和返回，另用循环 PC 与 LSU 事件区分扩宽、供数和等待。
- **再做同工作量对照。** 在合法指令和封印范围内，先比较原内核与等价向量扩宽，逐位核对 NaN、符号零、舍入及 flags。优化后的同一内核也要给 C，不能把软件收益计给 D。高算存比方程串须独立登记、提供 oracle，仅作饱和诊断，不替代 4,096 元素加法和融合验收。只有持续可发工作受执行通路限制、排除 ROB/VRF/LSU 瓶颈后，再按实测限制选 D 路线。

---

## 4. 拟议 W7 Performance Contract v2 与阈值登记草案（待签批）

基于上述全量 `facts_only` 实测，建议 W7 Perf Contract v2 采用**分层指标与非对称门槛**（不再用单一标量阈值混淆冷/热、纯算/融合或短尾场景）：

1. **三层必报指标（不互相替代）**：
   - **Layer 1（端到端 L2 可见 Task 窗）**：`[first TASK_COMMIT .. final L2 write MEM_RSP ACK]`，区分冷波（`cold_misses=1`）与热稳态内部波（`warm_hits >= 1`）。
   - **Layer 2（VME/RVV 硬件阶段窗）**：VME `[first L .. last D]` 与 RVV 纯向量突发窗，用于隔离流水/并行引擎真实收益与前端标量后处理税。
   - **Layer 3（结构与交通守恒）**：L2 字节数、Task 次数、物理并发直方图、L/M/D 交集拍、`rs_empty_ratio` 与返回阻塞拍。
2. **拟登记的 E3 候选阈值草案（仅供评审签批，当前**未生效**）**：
   - **固定 N 四格消融（`cu_c2_n3`, `task_pairs=1`）**：`operand_double_only` 与 `both_double` 满足硬结构见证（`L∩M > 0`、`L∩M∩D > 0`、`am_double_only` `M∩D > 0`），且 VME 阶段 `[L0..D2]` 相对 `serial` 加速 `>= 1.05×`（实测 `1.163×` / `1.095×`）。
   - **`dense_steady`（16 块 K=256，稳态内部窗）**：`pool_control` 与 `C_n3_3vme` 相对 `B` 稳态有效 MAC/拍 `>= 1.25×`（实测 `1.383×` / `1.366×`）；若 R5 落地直写消除 `CU_IDENTITY_STRIPES` 税并交错多 Context 预取，重测后再上调至 `>= 1.75×`。
   - **`fused`（3 块 16×16×32 + ReLU）**：B/C 相对非融合 A 必须同时满足 L2 流量减少 `>= 25%`（实测 `-28.6%` / `-3,072 B`）、任务数减少 `>= 5` 且端到端 Task 窗 `>= 1.05×`（实测 `1.095×` / `1.063×`）。
   - **`dual_contention`（`w5_matmul_dual.yaml`）**：`pool_control` 与 `C` 的 `dual / (ctx0+ctx1)` 并发比 `<= 0.65`（实测 `0.553`，相对 B 加速 `1.70×`）。
   - **`short_tail`（12×11×5）**：在 R5 解锁 `c048_tm12` TK1 前，B/C 保持显式 `BLOCKED_BY_FROZEN_CU_MODE_TABLE`（不得回退或隐藏）；R5 解锁后登记端到端回退上限（例如热波不超过 A 热波的 `1.25×`）。
   - **`rvv_steady`（4,096 元素）**：待选定 §3 的 D-Recommended 或 D-ComputeBound-Only 路线后，在同负载下登记 D 相对 C 的有效元素/拍门槛（建议 `>= 1.50×` 且双 Context 保持隔离与 `<= 1.15×` 单 Context 膨胀）。

### 评审意见与决策（§4）

**采纳三层分报和冷热分离，退回全部候选数值，不登记为 E3 门槛。** [现行合同](../../hardware/coral_nexus/verification/contracts/cu_perf_observation_contract_v1.yaml#L165)禁止看完数据再选阈值。另起一次运行也不能把按本批结果挑出的数值变成独立依据。由 W7 测量负责人和集成评审人先给出外部需求或独立预算、基线、容许退化及统计规则，再封印阈值、工作集与目标能力摘要。

- **主判据按 [CU-08](../coral_nexus_tile/Coral_Nexus_Tile_Compute_Utilization_Requirements.md#L66)。** 整 Task / 批从首个接纳到最后一个所需 Y 的 L2 写 ACK，另报接纳前排队；阶段窗、流量和并发比不能抵消端到端回退。补齐最低有效 MAC 利用率及理论峰值来源，分母计入配置中全部 VME，用饱和微核交叉核对；旧 A 不可观测项标 `N/A`。
- **结构门逐格判。** 串行无跨块重叠；仅输入要求 `L∩M` 非空且 `M∩D` 为空；仅 AM 反之；两者皆开才要求同实例、同 owner、同代三交集非空。四格都须数值、flags 和安全复用正确，不能要求仅输入格也有三交集。
- **按[预登记](../../hardware/coral_nexus/verification/matrix/cu_prereg.yaml#L97)执行。** 同身份同 epoch 才算热驻留，不能凭整批 `warm_hits >= 1` 判热；每配置冷、热各 3 次，保留全部样本及失败行，报中位数。预先固定资源、调度、内部块边界和比值算法。补齐 B 串行/双缓冲、C 同 Task 双实例、D 对 C 及双 Context 竞争中的 D；短尾未解锁或必测行缺失时不得签收 E3。
- **E3 还缺可执行的独立判据。** [现行 `cu_gates` v1](../../hardware/coral_nexus/verification/cu_gates.py#L30)将 E3 固定为 `NOT_EVALUATED`，[拒绝阈值字段](../../hardware/coral_nexus/verification/cu_gates.py#L200)，[汇总时也不计算 E3](../../hardware/coral_nexus/verification/cu_gates.py#L1117)。即使 R5、D 和阈值签封完成，重跑也不能让 v1 判定收益。保留 v1 行为，另交付版本化独立复评器：核验签批及登记摘要，按预登记矩阵检查必测行与样本数，从原始事件重算指标和判定。用伪造登记、删行、混批、阈值边界和功能失败却性能达标的反例验证判据后，才可签收 E3。

---

## 5. 拟议 T002 修订 5（R5）冻结解封清单

若批准开启 T002 R5，建议打包以下 4 项最小、边界清晰的冻结变更（全部在签批后按单 owner 流程合入并重新封印 `CU_PROTOCOL_FREEZE.v5.json`）：

1. **[P0 必修] 真实冻结 RTL 缺陷 `CN_RTL_BUG_GEN_GT0_FLAG_TAG_TRUNCATION`**：
   - **根因**：`patches/w3/0404-native-parent-identity.patch:416-420` 将 64 位 `NativeRobIdentity` 解包为 12 位 `rob_tag`（不含 `ctx_generation`）+ `owner`（含 16 位 `ctx_generation`）；随后 `patches/w2/0408-c048-scalar-interface.patch:47,64` 与 `0511-rvv-flag-export-without-vme.patch:12` 仅把 12 位 `f.bits.rob_tag.asUInt` 零扩展输出给 `cnFlagsTag`/`cnZvtFlagsTag`；导致 `vme_native_engine.sv:247-249,635,659` 提取 `tag[60:45]` 恒为 `0`，从而 `vme_flags_window.sv:187,195` 在**所有 `ctx_generation >= 1` 的热波**丢弃 RVV flags（全部 4 个目标）及非 `CN_CU_MULTI` VME flags（`cs1_c2`/`cu_c2_n1`），而架构退休流 `retirements.jsonl` 仍准确记录 `vme|rvv`。
   - **修复**：在 `0408`/`0511` 将 `cnFlagsTag` 与 `cnZvtFlagsTag` 改为 `NativeRobIdentity.pack(p)(f.bits.owner, f.bits.rob_tag)`（2 行修改），并新增多波 `ctx_generation >= 1` 回归测试。
2. **[P0 负载解封] `cu_frame` 准入 `c048_tm12`（TK1 / 非 16×16 尾块）**：
   - 解封 `vme_native_engine.sv:282`（允许 `c048_tm12` mtype）、`cu_progress.py:56-63,353,963` 与 `cu_operation_v2.yaml`（扩展模式表并允许 264 B 逻辑输出），以在 B/C 上正式执行 `short_tail`（12×11×5）。
3. **[P1 强烈建议] `cu_progress.py:610`（`CU_OUTPUT_ORDER`）允许纯 Matmul 无后处理直接写出**：
   - 当前所有纯矩阵 `cu_frame` 程序（`dense_steady`、`dual_contention`、`cu_short_k_ctrl`）被迫运行 `CU_IDENTITY_STRIPES` 标量扩宽（白白增加 ~7k 拍/块）。放行 `VTMV_V_T -> vfncvtbf16 -> vse16` 直接写入 `Y` 区域可立即消除每块 ~7,000 拍纯浪费税，使 B/C 单 Context 性能与 A 公平可比。
4. **[P1 依赖 §3 决策] `cu_c2_n3_rvv`（Variant D）目标可执行化与（可选）新 C049 方程串登记**：
   - 按 §3 签批选定的 D 方案更新 `cu_c2_n3_rvv.yaml`（`support.executable: true`）、`gen_targets.py` 与 `patches/w3/` 新编号 patch。

### 评审意见与决策（§5）

**不接受四项打包解封。依次处理身份正确性、尾块能力、纯矩阵直写；D 独立评审。** 区分既有合同的实现纠错与新增执行权限。前者不应等待性能方案，后者须保留旧版封印和拒绝路径，按[既有容量及兼容性双域复批方式](../../hardware/coral_nexus/verification/contracts/cu_t002_signoff.v4.json)审查新候选，不直接改写历史签批件。

1. **P0，支持先修 flags。** [W3 拆分身份](../../hardware/coral_nexus/patches/w3/0404-native-parent-identity.patch#L415)后，[W2 导出局部 tag](../../hardware/coral_nexus/patches/w2/0511-rvv-flag-export-without-vme.patch#L12)，[消费端却从完整 tag 取代次](../../hardware/coral_nexus/rtl/top/vme_native_engine.sv#L635)。支持恢复完整身份，不以“两行”作为验收范围。覆盖 A/B/池/C、两 Context、代次 0 与非零、取消后迟到返回；分别验证 RVV 和 VME 非零 flags，区分多实例 VME 独立路径。正式判据取消零值豁免，错代必须拒绝，并用 LeanHardware 对实际导出与累积路径验证代次保真及旧代隔离。
2. **P0，同意将正式短尾列入 R5 设计。** [v2 已列参考 TK1](../../hardware/coral_nexus/protocol/cu_operation_v2.yaml#L26)，但它不等于 [C048 独立表的 `FP32-TAIL` / `BF16-TAIL`](../../hardware/coral_nexus/protocol/w5_c048_mode_tables_v1.json#L11)。[多实例分支还检查 `cu_reject_i`](../../hardware/coral_nexus/rtl/top/vme_native_engine.sv#L287)。须同步验证 B/C 的模式转换、合法行数、N=11 掩码、K=5、264 B 输出覆盖和越界拒绝，不能只放宽一处 `mtype`。
3. **P1，有条件接受纯 Matmul 直写。** 为无后处理的包显式声明输出语义，区分 Frame 暂存和最终发布。[逐行来源、END、WAIT 与完整覆盖](../../pipeline_validator/package/cu_progress.py#L305)仍须成立。拒绝缺行、重行、跨链、提前发布和融合绕过 ReLU；同输入同驻留对照后才量化节省拍数，不全局放松 `CU_OUTPUT_ORDER`。
4. **D 暂缓。** [生成配置](../../hardware/coral_nexus/configs/cu_c2_n3_rvv.yaml#L61)继续保持 `executable: false`。待 §3 证据与 §4 独立登记齐备，再审算术服务、端口预算、构建目标、封包和执行准入；配置位不代替实现或授权。

---

## 6. 需用户明确签批的决策项

请在审阅上述实测数据后回复以下 5 项决策，批准后即可开启 T002 R5、实施 T011 Variant D 并完成 T013 E3 正式签收：

1. **W7 Perf Contract v2 草案（§4）**：是否批准「三层口径 + 冷/热分离 + 上述 E3 候选阈值」，或需调整某项阈值数值？用户: 评论在理
2. **T011 Variant D 路线（§3）**：选择 **D-Recommended**（先以原生 RVV BF16→FP32 向量扩宽消除 97.5% 标量扩宽瓶颈，再按饱和度决定是否加 D2 `NUM_FALU=4`）、**D-ComputeBound-Only**（登记高算存比新 C049 方程串并直接实施 D2 `NUM_FALU=4`），还是**两者组合**？用户: 之前的评论在理, 如果之前的评论修复之后, 再考虑增加 D recommended, 最后 在扩展 D2 `NUM_FALU=4`。
3. **T002 R5 解封范围（§5.1–§5.3）**：是否一并批准合入 ① `CN_RTL_BUG_GEN_GT0_FLAG_TAG_TRUNCATION` 2 行修复、② `c048_tm12` TK1 尾块准入、③ `CU_OUTPUT_ORDER` 纯 Matmul 直写支持？
4. **`dense_steady` 预取调度**：在 R5 正式跑 E3 时，是否允许将多 Context 并发波的 HBM→L2 prefetch 按 Context 交错排列（使 `ctx0`/`ctx1` 首波同时准入，发挥全部 2–3 台 VME 的并发度）？
5. **E3 签收口径**：同意在 R5 + D 完成后以全新单次 attempt 重跑全部 5 负载 + 4 格消融并由独立 `cu_gates` 判定 E3，随后再勾选 `T011` 与 `T013`？

### 评审意见与决策（§6）

**针对第 3 项③，建议把 R5 的设计目标从“给纯 Matmul 开直写特例”改为“按数据依赖证明最终输出可发布”。** [CU-02](../coral_nexus_tile/Coral_Nexus_Tile_Compute_Utilization_Requirements.md#L22)要求可编程组合。Matmul → ReLU 是首个融合用例，不是所有 Kernel 必须遵循的硬件流水线。以下为设计建议，待独立签批。

**现状。** [当前融合程序](../../hardware/coral_nexus/kernels/library/cu/cu_multi.inc#L51)把 VME 的 FP32 累加结果逐行读到向量寄存器，收窄为 BF16 后写入 L1 Frame 的 C 区。该链 END、WAIT 成功后，标量指令重新扩宽 C，RVV 执行 ReLU，最后只把 Y 搬回 L2。这是同一 Task 内的 L1 融合，不是寄存器直连的固定后处理单元。[矩阵链的输出检查](../../pipeline_validator/package/cu_progress.py#L759)要求搬出的值带有 `post` 标记，导致[纯 Matmul](../../hardware/coral_nexus/kernels/library/cu/cu_matmul_pure_v2.S#L21)也要执行[加负零再收窄的恒等运算](../../hardware/coral_nexus/kernels/library/cu/cu_pure_id.inc#L1)。应修正这条静态证明规则，而不是把恒等运算固化进 RTL。

**建议的职责边界：**

- **Kernel / UCE** 用受支持的指令编排标量、RVV、VME 和搬运，声明每个输出的生产者、所需变换、精度和目标范围。纯 Matmul 可声明 `Y = C`；融合程序若声明 `Y = ReLU(C)`，就不能用中间 C 冒充 Y。
- **封包器与 Loader** 从实际链接的 ELF 和封印策略独立核对数据来源、每行及有效字节覆盖、读写顺序和终态。允许已完成的矩阵结果直接成为最终值，也允许经受支持的运算生成最终值；既不能只信声明，也不能把“执行过任意一次算术”当成完成指定变换的证明。数值与 flags 仍由独立 oracle 对拍。
- **硬件** 负责资源授予、owner 与代次隔离、访问互锁、drain、事件和取消。写入 Frame 不等于发布；相关链必须结清，最终写入对应的 L2 搬运完成后才允许 `OUTPUT_READY`。不为每种融合算式增加专用 RTL。

**R5 验收边界。** 先验证同一套规则能让纯 Matmul 去掉 `CU_IDENTITY_STRIPES`，同时保留原地和非原地 ReLU；用跳过 ReLU、跨链取错行、缺行、提前发布作负例。RVV 预处理后送入 VME、Matmul → RVV → Matmul 以及 FP32 寄存器直连另行验证，不视为本次已支持。特别是绕过 BF16 中间舍入可能改变结果和 flags，须单独明确数值合同。

---

## 7. CU-01 至 CU-08：现有实现与需求的差距

**评审结论：保留已验证的物理能力，重新划清通用执行合同与定向测试的边界。** [原始需求](../coral_nexus_tile/Coral_Nexus_Tile_Compute_Utilization_Requirements.md#L5)要求每台 VME 具备流水能力，UCE 能在已授权的 Frame 内编排工作。某个程序能跑通，不等于换一组合法输入、块数或依赖顺序后仍能使用同一能力。以下区分已观测的错误、当前实现限制和待补的整机证据，不变更既有收据或签批状态。

### 评审意见与决策（§7）

#### P0：先处理正确性和通用程序被样例限制的问题

1. **CU-03 / CU-07 / CU-08：功能错误不能按性能样本放行。** [逐波报告](../../out/coral_nexus/T013/workloads-ablation-9ka18K/workloads/workloads_summary.json)共记录 30 条 flags 分账异常：稠密负载 26 条、非融合 A 和正式短尾 A 各 1 条、短 K 诊断 2 条。[检查器](../../hardware/coral_nexus/verification/checkers/cu_workloads_check.py#L459)允许部分非零代次的错误快照为零。先修复完整身份传递，取消零值豁免；保留异常数据，但将功能结论和性能参评资格分开。复验必须覆盖换代、取消后迟到返回及 VME/RVV 各自非零的 flags。
2. **CU-02：按输出来源证明发布资格。** 采用 §6 的设计建议，不把 `Matmul → Postprocess` 固定为合法程序的必经路径。纯 Matmul 应能直接交付符合数值合同的结果；声明了后处理的程序则必须证明最终 Y 来自相应变换。两者共用行覆盖、归属、结算和发布检查。
3. **CU-06：解耦操作数缓冲容量与整条链的 K 长度。** [Loader](../../pipeline_validator/package/cu_operand.py#L39)要求预装路径只有一个 phase，每条链有两个私有、静态、各 1,024 B 的输入搬运，且[恰好消费 16 次 TK2](../../pipeline_validator/package/cu_operand.py#L142)。[RTL 输入匹配](../../hardware/coral_nexus/rtl/top/cu_exec_tables.sv#L139)和[操作数组回收](../../hardware/coral_nexus/rtl/vme/cu_operand_store.sv#L160)也依赖该几何。当前由[链是否直接依赖输入 MOVE](../../hardware/coral_nexus/rtl/top/cu_exec_tables.sv#L177)选择预装或原 VRF 路径；[K=256 四组实测](../../out/coral_nexus/T013/workloads-ablation-9ka18K/workloads/dense_steady/summary.json)的 `l_fires` 均为 0，不能用它们评价第二级预装收益。建议显式声明分片来源与最后一次消费，允许同一 AM 累加链按 K 顺序轮换多个输入组。先用 K=256 连续消费 8 个 K=32 分片验证，不扩大缓冲、不拆成多个独立输出；核对真实装入与计算重叠、末次消费前不可覆盖、数值和 flags 不变。
4. **CU-02 / CU-03：分离执行入口和验收场景。** [打包器](../../hardware/coral_nexus/scripts/lib/cu_kernel_build.py#L73)按入口类处理，但[标准 oneTile 驱动](../../pipeline_validator/cosim/cu_launch.py#L173)在启动前查找预登记 oracle，[场景检查](../../pipeline_validator/cosim/cu_tasks.py#L20)还要求非流式多实例样例用满单 Task 配额，或将预装样例限定为 N=3、ctx0、三链交替。这些约束适合定向反例，不是硬件通用准入规则。建议合法包可携用户输入独立执行并导出原始记录；无 oracle 时不得授予数值 PASS。验收用未登记算式、N=3 只申请一台、两条链 flags 恰好相同的合法程序，另保留原有可区分串扰的测试。

#### P1：补足运行时表达能力，先测整机供数再扩算力

1. **CU-01 / CU-05：区分寄存器传参与运行时数据选择。** [仿射样例](../../hardware/coral_nexus/kernels/library/cu/cu_affine_frame.S#L16)在运行时递增偏移，但[参数审计](../../pipeline_validator/package/cu_progress.py#L696)要求每次写入的值都是[静态已知常量](../../pipeline_validator/package/cu_progress.py#L487)，[控制流](../../pipeline_validator/package/cu_progress.py#L416)也只接受受限的倒计数循环。建议允许已证明上界的运行时选择，由硬件在提交前复核两端范围、权限、代次和长度。用同一个 ELF、两组输入选择不同合法子区，并确认越界、溢出、错代请求无搬运副作用；不得放松 WAIT 的进展证明。
2. **CU-01 / CU-06：区分 Frame 权限和数据生命周期。** [当前访问](../../pipeline_validator/package/cu_progress.py#L108)必须落在单个命名区间内，[普通 store](../../pipeline_validator/package/cu_progress.py#L596)不能写入 input 区。建议在已授权区间内证明旧读者全部结束后，允许显式复用其字节作为 scratch；不扩大 L2 binding 权限，不允许覆盖在途数据，不提前归还物理 Frame。用同址复用与延迟最后一个旧读响应配对验证。
3. **CU-07 / AT-06：单元级同时在途不等于 oneTile 访存并行。** [AT-06 r2 收据](../../out/coral_nexus/T013/at06-r2-iYUbGF/receipt.json)中的 50 拍是 `RvvCore` 两侧同时在途，21 拍是 [W3 bench 直接驱动 C031 LSU](../../review/T013_AT06_RVV_throughput_review.md#L109)的结果。[生产顶层](../../hardware/coral_nexus/rtl/top/coral_tile_scalar_top.sv#L2019)两个 Context 共用一份 [vec_dbus_bridge](../../hardware/coral_nexus/rtl/memory/vec_dbus_bridge.sv#L5)，桥上全局仅允许一个不可撤销的向量 beat 在途。保留 r2 的 VME/RVV 同拍计算及访存隔离结论，不把单元级拍数算作整机双请求并发。先在生产路径按 owner 分别记录请求、获准、完成及等待原因，区分桥串行、L1 bank 冲突和上游供数不足；只有证据指向桥瓶颈时，才评审多在途和返回身份设计。
4. **CU-04 / CU-06：补齐多实例同时兑现的证据。** [N=2 整机基线](../../out/coral_nexus/T013/at02b-hWBRFA/receipt.json)两台 VME 各有 12、10 个 `M∩D` 拍，但两台同时出现 `M∩D` 的拍数为 0；[N=4 双跑](../../out/coral_nexus/T014/paired-wjfr1k/receipt.json)四台都参与计算，四路同拍 MAC 为 0。保留已证明的逐实例重叠、独立结果和安全轮回，不据此断言存在或不存在全局串行。补做多实例同时就绪、单侧读出背压的对照，逐实例核对另一侧是否继续装入、计算和排空；不把四路每拍满载新增为功能门槛。

#### P2：保留安全准入，按实测决定是否调整资源策略

**CU-03：分开统计预算占用与物理占用。** [W1](../../pipeline_validator/cosim/admission.py#L845)按 Task 声明的最大需求预留，直到[票据回收](../../pipeline_validator/cosim/admission.py#L1071)才归还；[W3](../../hardware/coral_nexus/rtl/vme/vme_phase_group.sv#L55)按阶段释放物理实例。因此 N=3 时，声明两台的 A 即使已转入纯 RVV 后处理，另一个声明两台的 B 仍可能等待容量。这是准入规则推导的风险，不是本次实测。先分别记录 `WAIT_CAPACITY`、实际授权、有效计算和空闲拍，再决定是否调整预留粒度；不破坏整组授予、双 AM 保证和无环等待约束。

**建议执行顺序：** 修复 flags 与验收判据 → 评审通用发布、分片预装及执行接口 → 补齐动态子区和整机供数对照 → 按 §4 独立登记后比较同一优化内核下的 C/D。D2 扩至四路 FALU 仍以真实算术服务受限为前提，不以增加实例数或队列深度代替吞吐验收。

---

## 8. T002 R5 重设计：按程序声明资源，按实际数据流验收

**提案，待签批。** 本章替代 §5 的四项打包解封建议，保留 §0–7 的实测、评审及用户意见。R5 要让同一套封包、加载和执行机制回答三个问题：**哪段数据可以读，哪份状态可以复用，哪个结果可以发布**。改变算式、K 长度或合法调度时，优先改变程序和受检参数，不增加算子专用 RTL 或 runner 分支。

### 8.1 范围与交付顺序

范围仍是一个物理 Tile、两个 Context、原版 RVV，覆盖 N=1/2/3/4。N 是 VME 数，既不是 Tile 数，也不是每个 Task 必须用满的配额。保留上层给出的输出块与 K 顺序，不做跨实例 split-K、链中迁移、运行时重新切 tile 或多 Tile 扩展。

1. **先纠错，不等解封。** 修复完整身份传递、flags 分账和已有观测的错误计数。按原合同重建旧目标，单独签收；不因此扩大旧包权限。
2. **T002 R5 只冻结接口。** 签批对象是 §8.2–8.7 的程序语义、能力上界、执行投影与 §8.8 的观测字段，不包括性能门槛。先证明能表示、能拒绝、能兼容，再批准新接口。暂存成功不是执行授权。
3. **执行按能力逐项验收。** 先通用入口与输出发布，再短尾、长 K 分片、动态子区，最后做多实例并发和异常回收。每项用同一正式路径跑正反例，未通过的能力不对外声明。若需改变已签字段，退回接口复批，不在消费者中私自扩义。
4. **W7 性能与 D 独立签批。** 修正计数后先排查供数。R5 不激活增强 RVV、不改变 W1 预留粒度、不批准 §4 的候选阈值，也不据此关闭 T011/T013。

### 8.2 版本、信任边界与通用执行入口

**增量封印，不覆盖旧身份。** 按[现行冻结清单](../../hardware/coral_nexus/protocol/cu_freeze.py#L19)逐项校验 CS1 G1 v13 和 R2/R3/R4 的原件、签批与摘要。旧 N=1 的 v1 表、N=2/3 的 v2 表、N=4 的 R4 绑定及其拒绝行为不变。新包显式选择拟议的 `cn_cu_setup_policy/v3` 和相应的执行表 v3；修订号、策略、执行表、观测及 W7 判据各自版本化。沿用 PROGRAM text 和会话 ABI，不用旧包字段缺省值、配置名或表长猜新语义。

**一份授权，两次复算。** W5 从实际链接的两个槽分别生成策略与进展证明；Loader 从编译控制面、ELF、可信目标及绑定独立重建。以下是逻辑字段，不是新指令编码：

- **工作声明**：沿用 `bindings/actions/events/operations`，记录每阶段申请数、链、逻辑槽、bank、模式表引用、有效形状与掩码。无矩阵任务允许 `task_pairs=0`。矩阵任务满足 `1 ≤ phase.instances ≤ task_pairs ≤ task_limit`；不把链的总数当并发数。
- **来源与用途**：每条链显式选择 VRF 或操作数预装；预装用输入视图、分片规则和读指令位置描述。每个可写 binding 按逻辑区间声明最终值、精度和布局。Frame 访问按区间与使用期授权。`events.after` 只表示依赖，不再用它猜数据路径。
- **执行投影**：沿用 [project_exec](../../pipeline_validator/cosim/cu_exec_projection.py#L68) 的独立目标核对。只把硬件判定必需的范围、模式、操作权限、分片与消费边界投给 RTL；表达式和逐指令证明留在 Loader。目标能力、策略、证明、执行表、两槽各自的 text/位置与 epoch 共同绑定。库能力回读、构建收据和 Loader 选择必须一致；任一槽截断、错序、错版或摘要不符，整次安装拒绝，原槽不变。

**不按 workload 分派。** 将[标准场景驱动](../../pipeline_validator/cosim/cu_launch.py#L173)分成提供输入的场景适配器、共享执行器和离线判定器。执行器只接收已加载的 release、目标/库、合法调度和只读输入字节，按封印的可写视图收集结果，绝不预置期望输出。预登记场景也走该入口。[满配额、固定三链、不同 flags](../../pipeline_validator/cosim/cu_tasks.py#L20)只作为相应反例的辨识条件。无 oracle 可交付原始输出和执行终态，数值栏标为未评估，不签功能 PASS 或性能资格。用未登记算式、N=3 单实例申请、同 flags 不同输出的双链验证；换错 binding、交换两链回包仍须被发现。

### 8.3 用最终值证明替代强制后处理

**从输出逆查真实生产者。** 扩展[现有区间与寄存器审计](../../pipeline_validator/package/cu_progress.py#L305)，不给纯 Matmul 增加跳过 `CU_OUTPUT_ORDER` 的开关。对每段有效元素记录来源版本、链 incarnation、逻辑行列、精度、掩码和有序变换。复制与可证明的位级扩宽保留来源；算术、舍入和窄化产生新值。相同子表达式共用记录，不为每个字节复制运算历史。构建与加载分别核对实际指令和声明，未知来源、错误常量、运算次序不符或无法证明的别名一律拒绝。

同一块数据可有以下两种合法程序。`C16` 是按[既有数值 profile](../../hardware/coral_nexus/protocol/w3_numeric_profile_v1.yaml#L15)从 FP32 累加结果收窄得到的 BF16 值；`max` 表示规定的 RVV 浮点最大值语义，不是任意比较替换。

```text
pure:   C16 = narrow_rne(acc32)                  Y = C16
fused:  C16 = narrow_rne(acc32)                  Y = narrow_rne(max(widen(C16), +0.0))
```

纯矩阵允许 drain 的逐行 store 直接落在 Y 的 Frame 区，无需 `CU_IDENTITY_STRIPES`。此时 Y **已写入但尚不可搬出**。融合程序必须等本链 END 和匹配 WAIT 成功后才读 C16；原地覆盖时须先读完被覆盖的旧值。不能把加零、任意 `post` 标记或省略中间 BF16 舍入当成 ReLU。新算式只组合已支持的值变换；未证明的跨链混合或 FP32 寄存器直连不自动获权。

**发布检查分三步。** 每次搬出前，核对源区间最后写入的值、相关链已结清且 store 对 MFE 可见；搬出时固定源版本与目标字节映射，源区等 MFE 读完才能复用；远端成功 ACK 与对应 WAIT 后，才记入 L2 已交付区间。`OUTPUT_READY` 要求全部必需输出在最后一次写后已交付、每个可写 binding 精确覆盖、没有未闭合生产者。Frame 被合法复用后仍保留已交付版本的证明，不能只检查最后一份 Frame 快照。漏行、重行补洞、跨链错行、跳过 ReLU、迟到旧 ACK 和提前发布均须拒绝。

### 8.4 模式与逻辑形状：让短尾走同一套规则

把**物理容量、指令模式、逻辑有效范围**分开。能力表以已封印模式表及其摘要为依据；每条链指定模式族，操作授权同时核对步骤、合法转换、实际 `mtype/vtype`、有效 M/N/K 和寄存器范围。沿用[多实例父指令选择](../../hardware/coral_nexus/protocol/cu_operation_v2.yaml#L32)的单次消费原则；旧 N=1 不补造 selector。新 N=1 执行表将唯一槽的授权绑定到实际父指令，不能以“仅一台”跳过模式检查。[单实例判定和多实例 `cu_reject_i`](../../hardware/coral_nexus/rtl/top/vme_native_engine.sv#L281)必须与 Loader 使用同一份合法模式集合。

首个短尾见证使用 [C048 独立模式表](../../hardware/coral_nexus/protocol/w5_c048_mode_tables_v1.json#L11)，不把参考 TK1 当成 `c048_tm12`。按[真实布局](../../hardware/coral_nexus/kernels/bindings/matmul_kblock_tail.yaml#L43)，A 为 `5×12`、B 为 `5×11`，各占 120 B、110 B；一次 seed、五个 TK1 步、12 行各 11 个 BF16 输出，共 660 个有效 MAC、264 B。物理行保留空间不计作有效字节。B/C 先以显式 VRF 来源验证此模式，不假称短尾走过预装。测试错误模式转换、额外 K 步、最后一行少一列、无效 lane 注入异常值及相邻哨兵；要求结果、分账 flags 与写掩码均正确。

### 8.5 两级双缓冲：一条累加链可消费多段 K

**分片只轮换输入，不重开输出。** 保留[每实例两组各 2,048 B 操作数、两个各 1,024 B 的 AM](../../hardware/coral_nexus/protocol/cu_target_v1.yaml#L24)。预装模板按链声明 A/B 各自的来源视图、起点、K 行跨度、合法 load 位置、分片长度和组轮换规则。每片实际 A/B 载荷须能装入一组，每步须符合所选模式；不足一个合法步骤时必须改用已授权的尾模式或拒绝，不补算。Loader 展开有界循环核对全 K 无洞、无重、顺序不变；RTL 保存当前片和下一片的有限状态，不按 K 长度复制动作表。

以[两条链共享 A 的稠密程序](../../hardware/coral_nexus/kernels/bindings/cu_dense_k256_pair_n3.yaml#L13)为例，A 只搬入一次，每个消费者有自己的读进度。每条链分别执行下列逻辑，`s` 是片序号，`g` 是该实例的操作数组，不是 AM bank 或物理 VME 编号：

```text
seed(C) once
for s in 0..7:
    k = [32*s, 32*(s+1))        g = s mod 2
    consume A[k,:], B[k,:] from g in 16 ordered TK2 steps
    allow loads for s+1 into the other free group
drain(C) once; END; WAIT
```

这是依赖关系，不要求按片串行发射。每片两侧各 `32×16×2 B`，全链 128 个 TK2 步、65,536 个有效 MAC，始终累加到同一 bank。另验较短的合法末片，防止把“第 16 步”换成“第 8 片”硬编码。长 K 片间重叠不代替三个独立输出块的 AT-05a。

**接入点与回收条件：**

1. **L2 → Frame。** 保留每 Context 一读一写 MOVE 信用。一笔已完成的 MOVE 可覆盖多个片，也可供多条链只读共享。把[按一个 MOVE 锁定一个固定半区](../../hardware/coral_nexus/rtl/memory/cu_operand_ingress.sv#L66)改为按实际 backing、代次和半开区间追踪。末次读取以最后一个消费者的真实读响应交接为准，不以 WAIT 或发出 load 为准。共享 A 的一条链先结束不解除另一条链的保护。
2. **Frame → 操作数组。** 在读请求受理时，用已授权的读位置、源区间、当前片进度与逻辑槽唯一匹配模板，锁存 owner、phase、路由、片号、组代次、A/B 侧和行号，随事务返回。共享地址不决定目的实例；有歧义就拒绝。复用[现有向量读回路径](../../hardware/coral_nexus/rtl/top/cu_exec_integration.svh#L117)，每个消费者发自己的读，不增加广播假设。只有真正写入组内的有效字才算装入；同一步所需的两侧行齐全才可消费，不必等整片填完。
3. **操作数组 → PE。** 每次真实消费推进片内步号；[末步对应的 VMERT](../../hardware/coral_nexus/rtl/vme/cu_operand_store.sv#L160)匹配且旧引用结清才允许复用该组。用实际片长推导末步。片号与输出链号分离，不能沿用“一个 block 在本次 grant 只出现一次”的去重键。旧片迟到、同名事件复用、同拍背压重放均不得推进新片。
4. **AM → drain。** 末段累加提交后才可读出。C0 从 AM0 排空时允许 C1 在 AM1 计算、C2 预装，但 C2 取得 AM0 必须等旧链结清、W6 可靠存储且对应 WAIT 已消费。延迟最后一个旧读、末步 VMERT 和 drain 接收，分别证明只阻塞相关复用，其他已就绪工作可继续。

### 8.6 动态范围和 Frame 使用期

**先支持能给出边界的选择，不接受任意指针。** 将[只认常量的参数审计](../../pipeline_validator/package/cu_progress.py#L696)扩展为常量、带来源的有限选择或可证明上下界与对齐的相对偏移。首个见证由同一 ELF 从已完成的输入读出选择值，经有界映射选择两个等长子区之一；两次运行使用不同输入，核对实际请求地址与最终 Y。Loader 对所有可能路径证明权限、初始化、别名、输出覆盖和 WAIT 进展；不能证明的控制流拒绝，不把全部责任推给运行时。

**硬件复核实际值。** 复用[每 Context 参数快照及区间互锁](../../hardware/coral_nexus/rtl/top/cu_tile_issue.sv#L146)。对 Frame 和 L2 各自的授权区间 `[base,end)`，先检查 `base ≤ offset < end`，再检查 `0 < length ≤ end - offset`；同时核对对齐、方向、binding、token 和代次。无信用时保持快照，真实接受一次才产生事务。越界、加法回绕、缺参数或错代必须在首个搬运副作用前拒绝；合法冲突等待，不相交对照前进。

**复用字节，不转让权限。** W5 仍封印物理 Frame 上界和专用栈；在该范围内声明按程序位置生效的用途和最后使用者。旧 input 可在最后读者结清后转为 scratch，新用途从未初始化开始；原地变换则显式依赖之前的值。两读可共享，涉及写的重叠必须有顺序，范围未知按冲突处理。不得扩大外部 binding、提前归还 Frame 或把局部完成当 `INPUT_RELEASED`。同址延迟旧读、跨名别名、相邻不重叠区间和取消后同址换代必须成对验证。

### 8.7 身份、配额与进展是全路径不变量

- **身份与 flags。** W2/W3 按已有 `NativeRobIdentity` 定义恢复完整父标识，逐路核对 RVV、单 VME 和[多实例独立返回](../../hardware/coral_nexus/rtl/top/vme_native_engine.sv#L634)。只允许当前 owner 的已接受操作更新其窗口。[分账判定](../../hardware/coral_nexus/verification/checkers/cu_workloads_check.py#L443)对代次 0 和非零一视同仁：两项分别等于独立 oracle，架构退休合并值另核对。重放 §7 的 30 条异常作为拒绝样本，修复后从新库重采，不能改写历史 PASS。覆盖两 Context 热复用、单侧非零、双方非零、取消后迟到和截断 tag 变异。
- **准入与释放。** 保留 W1 按 Task 上界预留、W3 公平整组授予。N=1/2/3/4 的单 Task 上限分别为 1/1/2/2。N=3 验 `2+1`，N=4 验 `2+2`；不以四路同拍 MAC 作为功能门槛。分别记录申请、预算等待、实际占用、有效工作和物理释放。用 A 转入 RVV 后处理、B 请求两台的 N=3 场景区分预算等待与实例繁忙，未取得证据前不提前退还信用。
- **防止自锁。** 将指令顺序、等待、输入组和可回收信用一起纳入[进展证明](../../hardware/coral_nexus/protocol/w5_cu_package.contract.yaml#L33)。任何阻塞点的解锁者必须已受理且不依赖该 Context 后续发令；例如先阻塞预装、后发释放旧组所需的 MAC 必须拒绝。按目标检查 `reserved + occupied ≤ 2N + 8`，静态事件数不等于终态容量。旧事件重用须有匹配 incarnation；取消封住新发射，已接受访问逐项结清，保留 Group fail-stop，超时不释放身份。

### 8.8 oneTile 证据、D 路线和 E3

**先使观测可判。** 在[原始采样合同](contracts/evidence.md#L5)上增补分片、消费、桥接和等待归属，新增字段单独版本化。按 DUT 上升沿关联同一 run、Tile、owner、phase 和实例。分别验证 MFE 填下一半区与当前消费重叠、长 K 片间预装，以及三个独立块的 `L(C2) ∩ M(C1) ∩ D(C0)`。三交集必须给出能回查原始行的共同拍。多实例同时就绪时，逐台核对计算与读出，再对单侧施加背压验证对端继续服务；报告跨实例共同拍，不能拼接不同窗口或只看 lease。

**RVV 的诊断顺序。** 按[逐 lane 服务事件](../../hardware/coral_nexus/verification/checkers/rvv_service_check.py#L303)重算派发、返回、ROB 与 RS 等待；用指令 PC 和 LSU 请求区分标量扩宽、访存及控制，缺字段不填零。对[生产向量桥](../../hardware/coral_nexus/rtl/memory/vec_dbus_bridge.sv#L141)分开采上游请求、桥受理、bank 接受和精确响应；单槽前排队不算两笔已受理。W3 的 50/21 拍不计入整机并发。先做同 bank 与异 bank、单与双 Context、单侧延迟的对照；若瓶颈在桥，另审带返回身份的多在途协议，不在 R5 顺手扩槽。

**D 的前置条件。** 修正上述问题后，再评估等价 BF16 向量扩宽，覆盖 NaN、符号零、舍入和 flags；同一优化程序同时用于 C/D。只有持续有可发工作且证据排除供数、VRF、ROB 和返回端瓶颈，才评审 D2 四路 FALU。若没有这种证据，保留负面结果，不能把软件优化算成 D 的硬件增益。

**E3 单独判。** 保留 v1 的 `NOT_EVALUATED`。W7 v2 在任何候选计时前独立签封目标、工作集、峰值依据、最低利用率、吞吐增益、容许回退和统计规则。功能调试和瓶颈诊断不能事后转成候选样本。按[预登记矩阵](../../hardware/coral_nexus/verification/matrix/cu_prereg.yaml#L52)在全新 attempt 中覆盖五项负载、固定 N 四格消融和规定的 A/B/C/D、N=2 对照；每配置冷、热各三次，保留失败行，报告中位数。交错预取只作预登记的独立调度对照，不只给 C 提前取数。非融合 A 须连续计入两阶段间隙，不能相加两次独立运行。

**独立复评器从原始事件重算。** 先核验签批摘要和必测行，再按 §4 的四格结构判据和数值前置条件判定。主窗取首个接纳至最后必需 Y 的 L2 写 ACK，另报排队；有效 MAC 利用率为 `有效 MAC 数 / (窗口 DUT 拍数 × 全部配置实例的合计峰值 MAC/拍)`。峰值须有模式推导和饱和微核佐证。不能采信 runner 自报的加速比或结论；缺行、功能错误、登记不符或任一必过门槛未达标均不得签收 E3。

### 8.9 签批、验收与退回条件

1. **接口签批。** 生成 R5 增量清单、前版差异、已知向量和容量推导。复核 32 项选择域、[8,192 B 信封扣除 304 B 头部](../../hardware/coral_nexus/protocol/cu_setup_v1.json#L53)后的 7,888 B 策略预算、实际双槽 text 和执行表各自的独立上限。不得把每次 K 迭代展开成新 selector；新字段位宽和编码由后续规格冻结。超预算先退回设计，不截断或默认降级。生成两次逐字节相同，Python/C/SV 消费者正反向一致，缺签、错库、混版和单槽损坏均须拒绝。
2. **独立复批。** 将[当前仅对 R3/R4 检查独立投票的分支](../../hardware/coral_nexus/protocol/cu_freeze.py#L155)扩为显式识别 R5，未知修订拒绝。容量与操作语义、兼容性分别由不同评审人核对同一候选和证据摘要。两域无阻塞后才生成新 seal；旧 G1 与 `G1 --scope cu` 分别复验。接口收据不能替代执行收据。
3. **执行验收。** 按[AT-01 至 AT-08 及子项](tasks.md#L94)逐项交付实际库、两槽 ELF、输入、输出、分账 flags、退休流和逐拍原件。每项至少一个移除真实守卫后转红的变异。按 LeanHardware 流程先冻结独立规格，导入实际生产 RTL，验证身份保持、区间互锁、分片回收和终态守恒；固定目标经独立检查、冷重放与公理审计才记 `PROVED`。不支持的时序项列为 `BLOCKED`，另交有限时序差分与定向背压反例，不修改框架或替换证明对象。
4. **交付与回退。** normal/passive 的输出、退休、flags 及可比窗口必须一致。断网、只读、脱离原工作树从原始件重算顶层收据，删件、错代、串链、混批和伪造阈值分别验证拒绝。输入非法、证据缺失、功能错误分别记 `input error`、`INCOMPLETE`、`FAIL`。新能力未过门只保留旧版的显式入口，不能把新包静默送回旧路径。

**本次请求签批的范围：** 允许先独立修正身份与计数；同意按上述边界准备 R5 接口候选及验证向量。生产执行授权、桥接扩容、D 变体和 W7 性能门槛均须另行决策。
