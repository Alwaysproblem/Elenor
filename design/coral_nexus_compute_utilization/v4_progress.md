# Coral Nexus V4-01 至 V4-28 实施台账

本台账独立跟踪 [N4_Examples_and_Policy_v4_Plan.md](N4_Examples_and_Policy_v4_Plan.md#cards) 第 8 章的 28 张任务卡。**不修改 [tasks.md](tasks.md) 及其六张挂起卡。**

- 起始基线提交：`0715fa751e00e9b3fa1f10475a975257e76cc6a0`（分支 `coral-nexus-multi-vme`）
- 起始物化树摘要：`b796527e48583167bb6f77f8b30a6a894aa4419720070708426543277a86f5ac`
- 最高机器/复审状态：`READY_FOR_USER_TRACE_REVIEW`（V4-28 须待用户明确确认 Trace 后签收）

## 任务卡状态总表

| 卡号 | 状态 | 依赖 | 提交 | 收据路径 | 独立 Advisor（需求 + 代码） |
| --- | --- | --- | --- | --- | --- |
| V4-01 | VERIFIED | — | V4-01 commit | `out/coral_nexus/V4-01/attempt-002/receipt.json` | APPROVED (R2: 0 blocker, 0 warning; R1 4B+3W fixed) |
| V4-02 | NOT_STARTED | V4-01 | — | — | — |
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
