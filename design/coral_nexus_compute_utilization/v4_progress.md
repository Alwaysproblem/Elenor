# Coral Nexus V4-01 至 V4-28 实施台账

本台账独立跟踪 [N4_Examples_and_Policy_v4_Plan.md](N4_Examples_and_Policy_v4_Plan.md#cards) 第 8 章的 28 张任务卡。**不修改 [tasks.md](tasks.md) 及其六张挂起卡。**

- 起始基线提交：`0715fa751e00e9b3fa1f10475a975257e76cc6a0`（分支 `coral-nexus-multi-vme`）
- 起始物化树摘要：`b796527e48583167bb6f77f8b30a6a894aa4419720070708426543277a86f5ac`
- 最高机器/复审状态：`READY_FOR_USER_TRACE_REVIEW`（V4-28 须待用户明确确认 Trace 后签收）

## 任务卡状态总表

| 卡号 | 状态 | 依赖 | 提交 | 收据路径 | 独立 Advisor（需求 + 代码） |
| --- | --- | --- | --- | --- | --- |
| V4-01 | VERIFIED | — | `60f6300b` | `out/coral_nexus/V4-01/attempt-002/receipt.json` | APPROVED (R2: 0 blocker, 0 warning; R1 4B+3W fixed) |
| V4-02 | VERIFIED | V4-01 | V4-02 commit | `out/coral_nexus/V4-02/attempt-002/receipt.json` | APPROVED x2 (R2: `V4CapacityOpsReview` + `V4CompatibilityReview`, 0 blockers; R1 5B+5W fixed) |
| V4-03 | NOT_STARTED | V4-02 | — | — | — |
| V4-04 | NOT_STARTED | V4-03 | — | — | — |
| V4-05 | NOT_STARTED | V4-03, V4-04 | — | — | — |
| V4-06 | NOT_STARTED | V4-02, V4-05 | — | — | — |
| V4-07 | NOT_STARTED | V4-06 | — | — | — |
| V4-08 | NOT_STARTED | V4-02, V4-07 | — | — | — |
| V4-09 | NOT_STARTED | V4-05..V4-08 | — | — | — |
| V4-10 | NOT_STARTED | V4-04, V4-09 | — | — | — |
| V4-11 | NOT_STARTED | V4-05, V4-10 | — | — | — |
| V4-12 | NOT_STARTED | V4-11 | — | — | — |
| V4-13 | NOT_STARTED | V4-05, V4-12 | — | — | — |
| V4-14 | NOT_STARTED | V4-10, V4-12, V4-13 | — | — | — |
| V4-15 | NOT_STARTED | V4-02, V4-14 | — | — | — |
| V4-16 | NOT_STARTED | V4-15 | — | — | — |
| V4-17 | NOT_STARTED | V4-03..V4-16 | — | — | — |
| V4-18 | NOT_STARTED | V4-09, V4-17 | — | — | — |
| V4-19 | NOT_STARTED | V4-12, V4-18 | — | — | — |
| V4-20 | NOT_STARTED | V4-14, V4-18, V4-19 | — | — | — |
| V4-21 | NOT_STARTED | V4-10, V4-11, V4-15, V4-20 | — | — | — |
| V4-22 | NOT_STARTED | V4-12..V4-14, V4-21 | — | — | — |
| V4-23 | NOT_STARTED | V4-08, V4-19, V4-22 | — | — | — |
| V4-24 | NOT_STARTED | V4-22, V4-23 | — | — | — |
| V4-25 | NOT_STARTED | V4-16, V4-21, V4-24 | — | — | — |
| V4-26 | NOT_STARTED | V4-25 | — | — | — |
| V4-27 | NOT_STARTED | V4-25, V4-26 | — | — | — |
| V4-28 | NOT_STARTED | V4-27 | — | — | — |

## 阶段收据与审计摘要

### V4-01（VERIFIED）
- 矩阵路径：`hardware/coral_nexus/verification/matrix/cu_v4_traceability.yaml`（SHA-256：`416d6bd6e9aea8410377624861282890e815479419436b295c57dd61390ba54e`）
- 覆盖规模：49 条需求（`CU-01..08`、11 `AT-*`、`MAT-01..24`、`P1-01..05`、`P2-01`）、67 行（含 15 对正式五例 + 5 槽互换对照、独立 `FOUR_MAC` 硬门、10 条 `N=1..4` 逐实例 L/M/D 见证、4 条同 DUT 连续取消/7 相 RESET/换代复用行、R5 修缮行、§5.4 泛化与对照行、11 条同版 v4 AT 行、9 条 facts-only profile 行、4 条隔离旧版回归行）、28 卡串行依赖图。
- 验证收据：`out/coral_nexus/V4-01/attempt-002/receipt.json`（`ruff` + `mypy` 零告警、`test_cu_v4_traceability.py` 14 passed、`--check` PASS、`cn sources verify` PASS、`cn unit --suite cu` 47 passed、`cn gate --stage G1` PASS、`cn gate --stage G1 --scope cu` PASS）。
- 独立 Advisor（需求 + 代码，会话 `3394de4a-0350-4784-925b-1e2ff41894e7`）：Round 1 提出 4 BLOCKER + 3 WARNING；全部修复并重跑 `attempt-002` 后，Round 2 裁定 **APPROVED（0 blocker, 0 warning）**。
- 下一步可执行任务：**V4-02**（v4 policy/exec/source-lock/first_group/last-use 契约、已知向量、容量上界核算、LeanHardware 形式目标、双作用域新 seal 独立复批）。

### V4-02（VERIFIED）
- 冻结契约与 R6 封签：`hardware/coral_nexus/protocol/CU_PROTOCOL_FREEZE.v6.json`（SHA-256：`5cd09b5368a2f4f86c89a763b3956f23156d1abf2608c7e4f8943b4d8f740c16`，扩展 R5 封签 `03650e02...`，`candidate_sha256 = 030b707feed7bce36833448d29dfc9e0136b6e86fe2bc0cfb047fa85c15b64d7`，`evidence_sha256 = 19e87097156799bdcf38dd661fa4e54a4303331505ef1beb53312d97f344714a`）；严格保持 `development_verification_only=true`、`execution_authorized=false`、`performance_authorized=false`，且 CS1 v13 + R2..R5 全部字节零漂移、R5 消费者（`require_r5_interface()` 与 `test_cu_helper_order.py`）与 R6 严格隔离。
- 三独立容量域与关键合同：`cn_cu_setup_policy/v4`（canonical JSON `<= 7,888 B`，显式禁止 `direct_fp32_passthrough`、联合 `values+chain_inputs+chain_acc` 无环/死链检查、非空 phase 与 chain→phase 传递事件依赖、`last_use.final_phase == count(phase)-1`）、`cn_cu_exec/v4`（保守独立段上界 `1,501 words / 12,008 B < 2^11`，紧同时有效表上界 `1,372 words / 10,976 B`，按 `(kind, ref, view, offset, span, value_id)` 去重 `source_locks[]` 使 `six_chain_full_pool_dyn10` 得 `S=12 / 564 words / 4,512 B` 而 Ex5 共享 `TK` 合并为 `1` 锁 `expected_reads=64`，禁止零消费者锁）、单槽 ITCM `<= 4,096 B`；`cu_v4_control_and_probe.yaml` 保留 `cn_cu_edges/v1` 与原版 RVV 流并增设含 `mfe_w6` 在内的只读 P1 侧流。
- 形式证明与对称编解码：`V4Spec.lean` / `V4Capacity.lean` 在 Lean 4.29.0 下冷重放通过（零警告、仅标准公理 `[propext, Classical.choice, Quot.sound]`、3/3 负变异体击杀，并绑定 `CapacityReview.Ledger` 16-row drain prefix 与 `W1 MATRIX_LAST_USE` 守恒/幂等性）；`cu_v4_codec.py` 与独立 C++17 `cu_exec_v4_table.h`（`-Wall -Wextra -Werror`）在 6 个正向量与 16 个负二进制向量上 100% 对称一致。
- 验证收据：`out/coral_nexus/V4-02/attempt-002/receipt.json`（封签前：`cn sources verify` PASS、legacy `G1` 8/8 PASS、未签 `G1 --scope cu` exit 17 仅 `cu.seal` 失败、全量 `cn unit --suite contracts` 1871 passed / 0 failed、全量 `cn unit --suite cu` 53 passed / 0 failed；封签后：`cu_freeze.run("verify")` PASS、`cn sources verify` PASS、legacy `G1` 8/8 PASS、`G1 --scope cu` 9/9 PASS、目标回归 316 passed、`ruff`/`mypy` 零错误）。
- 独立双作用域 Advisor（需求 + 代码）：`V4CapacityOpsReview`（`bd5d969b-4464-40ac-8aac-3371758cf286`）与 `V4CompatibilityReview`（`a3ae6c6e-3d71-46ae-9e9b-58e25fa40d55`）Round 1 合计 5 BLOCKER + 5 WARNING 全部在 `attempt-002` 关闭，Round 2 均裁定 **APPROVED（0 blockers）**，并固化于 `cu_t002_signoff.v6.json`。
- 下一步可执行任务：**V4-03**（v4 Loader / policy v4 / value DAG 静态证明器，含 `transpose`/`concat`/共享 DAG/独立 A/B 源/P1-01/02/03/04、P2-01 与 `cu_progress_audit/v7`）。
