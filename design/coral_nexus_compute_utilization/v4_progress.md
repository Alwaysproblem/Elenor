# Coral Nexus V4-01 至 V4-28 实施台账

本台账独立跟踪 [N4_Examples_and_Policy_v4_Plan.md](N4_Examples_and_Policy_v4_Plan.md#cards) 第 8 章的 28 张任务卡。**不修改 [tasks.md](tasks.md) 及其六张挂起卡。**

- 起始基线提交：`0715fa751e00e9b3fa1f10475a975257e76cc6a0`（分支 `coral-nexus-multi-vme`）
- 起始物化树摘要：`b796527e48583167bb6f77f8b30a6a894aa4419720070708426543277a86f5ac`
- 最高机器/复审状态：`READY_FOR_USER_TRACE_REVIEW`（V4-28 须待用户明确确认 Trace 后签收）

## 任务卡状态总表

| 卡号 | 状态 | 依赖 | 提交 | 收据路径 | 独立 Advisor（需求 + 代码） |
| --- | --- | --- | --- | --- | --- |
| V4-01 | VERIFIED | — | `60f6300b` | `out/coral_nexus/V4-01/attempt-002/receipt.json` | APPROVED (R2: 0 blocker, 0 warning; R1 4B+3W fixed) |
| V4-02 | VERIFIED | V4-01 | `f509ad20` | `out/coral_nexus/V4-02/attempt-002/receipt.json` | APPROVED x2 (R2: `V4CapacityOpsReview` + `V4CompatibilityReview`, 0 blockers; R1 5B+5W fixed) |
| V4-03 | VERIFIED | V4-02 | `21f3a5d3` | `out/coral_nexus/V4-03/attempt-002/receipt.json` | APPROVED (R2: 0 blockers, 2 non-blocking warnings; pre-impl 4B+3W & R1 3B+2W fixed) |
| V4-04 | VERIFIED | V4-03 | `6867b69c` | `out/coral_nexus/V4-04/attempt-002/receipt.json` | APPROVED (R2: 0 blockers, 2 residual notes; pre-impl 7B+7W & R1 2B+4W fixed) |
| V4-05 | VERIFIED | V4-03, V4-04 | `799e0883` | `out/coral_nexus/V4-05/attempt-001/receipt.json` | APPROVED (R1: 0 blockers, 4 non-blocking notes; pre-impl 5B+4C closed/handed off) |
| V4-06 | VERIFIED | V4-02, V4-05 | `2d1ce14c` | `out/coral_nexus/V4-06/attempt-001/receipt.json` | APPROVED (R1: 0 blockers, 3 non-blocking notes; pre-impl 7B+6P resolved) |
| V4-07 | VERIFIED | V4-06 | V4-07 commit | `out/coral_nexus/V4-07/attempt-001/receipt.json` | APPROVED (R2: 0 blockers; pre-impl R2 approved; CP5 R1 3 test/evidence blockers closed, 0 RTL/C++/formal/build defects) |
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
- 下一步可执行任务：**V4-03**（v4 惰性坐标 DAG 与 `validate_v4_policy` 静态/符号验证器）。

### V4-03（VERIFIED）
- 惰性坐标 DAG 与输出证明器：`pipeline_validator/package/cu_values.py`（保留 v3 `Term`/`OutputProof` 零变更，新增 `CoordTerm`、`V4ValueGraph` 与 `V4OutputProof`），支持显式 `widen_bf16_fp32`/`narrow_rne`（禁止 `direct_fp32_passthrough`）、严格标量广播、2D `transpose`、双轴 `concat`、`binding_select`、联合 `values+chain_inputs+chain_acc` 无环/可达性检查、每段 `<= 32` 节点与深度 `<= 16` 限制、按 `(value_id, coord, selection_index)` 建键且上限 `<= 4096` 的有界 LRU 缓存（在缓存前先校验 `selection_index` 类型，非 int/负数抛 `CU_SELECTION_DOMAIN`），以及防重复 `(action, incarnation)`（`CU_OUTPUT_ORDER`）、非出站/零长 MOVE 拦截与完整覆盖率校验的多链/汇合/扇出输出证明。
- Policy v4 契约与追溯矩阵：`pipeline_validator/package/cu_policy_contract.py`（保留 v1/v2/v3 与 `require_r5_interface()` 零变更，新增 `require_v4_interface()` 锁定 R6 封签 `5cd09b53...`、`validate_v4_policy()`、`project_v4_source_locks()` 与 `1501 words` 表容量检查，显式拒绝 `cu_c2_n3_rvv` 报 `CU_TARGET`）；`cu_v4_traceability.{yaml,py}` 在不改动 `legacy_rejection_sets` 的前提下以严格不相交的 `version_families.new_cu_v4.additive_package_rejection_codes` 登记新增 v4 拒收码（矩阵 SHA-256：`57c3e5e4ba1b216c56446b52accb5e8a046f74bcfb9d26c3670cf7daa2f37ed6`），并在 `commands.yaml` 将 `test_cu_v4_values_and_policy.py` 同时注册到 `cu` 与 `contracts` 套件。
- 验证收据：`out/coral_nexus/V4-03/attempt-002/receipt.json`（`ruff` 0 错、`mypy` 0 错、`test_cu_v4_values_and_policy.py` 12 passed、`test_cu_progress.py + test_cu_package_build.py` 187 passed、`cu_v4_traceability.py --check` PASS、`cn sources verify` PASS、legacy `G1` 8/8 PASS、`G1 --scope cu` 9/9 PASS、全量 `cn unit --suite contracts` 1883 passed / 0 failed、全量 `cn unit --suite cu` 65 passed / 0 failed，含 512 MiB `RLIMIT_AS` 内存边界与深度 16 三叉菱形 DAG 压力测试）。
- 独立 Advisor（需求 + 代码，会话 `8a2b42a7-b6df-44c1-a265-077051d27aed`）：实现前设计审查 4B+3W 全部纳入，Round 1 提出 3 BLOCKER（段内前向/自引用误报 `CU_RANGE`、`submit()` 重复 incarnation/非出站/零长防护、`resolve()` 热缓存 `bool`/`float` 别名）与 2 WARNING 全部在 `attempt-002` 修复并回归验证，Round 2 裁定 **APPROVED（0 blockers，2 项非阻塞提醒）**。
- 下一步可执行任务：**V4-04**（`cu_progress.py` / `cu_selection.py` / `cu_lifetime.py` / `cu_instruction_coverage.py` 扩展，支持 v4 `cu_progress_audit/v7`、P1-01/03/04、P2-01、事件 DAG、`source_locks` 释放与多链顺序验证）。

### V4-04（VERIFIED）
- 路径敏感进度与生命周期审计（`cn_cu_progress_audit/v7`）：在保持 v1/v2/v3 旧路径与 `legacy_rejection_sets` 零变更的前提下，分别扩展 `pipeline_validator/package/instruction_coverage.py`（`audit_v4_cfg()` 支持可约前向 `bne`、异计数器良括号嵌套倒数循环与循环内精确一次递减 DP，禁止 `SELECT` 与矩阵父指令间跳转及 N=1 选择器；`require_v4_widen_capability()` 门控通用拓宽）、`cu_lifetime.py`（`V4Cell`/`V4Memory` 元素级 2B/4B 追踪含半单元清零与跨 4B 分裂 `CU_DATA_PROVENANCE` 拦截；`V4FrameLifetime` 输入复用纪元覆盖 `pc_begin >= 0` 且防前向 `bne` 绕过；`overlapping_regions()` 拒绝区段空隙）、`cu_selection.py`（`V4PathBudget` 限 `64` 路径 / `16384` 总步，`V4Selection` 含域外 `first_bad` 硬件拒收检查）以及 `cu_progress.py`（`V4_VERSION = "cn_cu_progress_audit/v7"`、有符号步长与 `lui 0xFFFFF`、通用 `vzext.vf2 + vsll.vi 16` 拓宽、统一外部/本地 PRELOAD `source_locks` 含跨相 PRELOAD PC 窗拦截 `CU_OPERAND_WAIT` 与线性 MOVE 偏移对齐 `(l_start - frame_off) == (leaf_l2 - l2_off)` 防幽灵锁激活、独立 `first_group` 与预 OPEN C2 预装、`N=1` 无 `SELECT` 消歧、`last_use` 单开与切点后锁死、出站 MOVE 完成时失效重叠 `path_assumptions`）。
- 测试与注册：`pipeline_validator/tests/test_cu_v4_progress.py` 新增 16 个机器码级参数化测试函数覆盖 Ex1/Ex4/Ex5、P1-01..04、P2-01、3 块 L/M/D、12×11×5 双家族尾块、跨相 PRELOAD PC 窗、合并预取+Frame 复用防幽灵锁与双层正例嵌套循环，并同步注册到 `commands.yaml` 的 `cu` 与 `contracts` 套件；新增 v4 拒收码仅登记于 `cu_v4_traceability.yaml` 的 `additive_package_rejection_codes`（矩阵 SHA-256：`8e3958182c000b2108f94e6b930a11dde0ebb2dfc06c7e7ae7d5dd4f0da83dde`）。
- 验证收据：`out/coral_nexus/V4-04/attempt-002/receipt.json`（`ruff` 0 错、`mypy` 0 错、42 项 v4 目标测试全过、187 项 v3 回归全过、`cu_v4_traceability.py --check` PASS、`cn sources verify` PASS、legacy `G1` 8/8 PASS、`G1 --scope cu` 9/9 PASS、全量 `cn unit --suite contracts` 1899 passed / 0 failed、全量 `cn unit --suite cu` 81 passed / 0 failed）。
- 独立 Advisor（需求 + 代码，会话 `02b8bc0e-9ba4-4466-a9f3-565e0baa28a7`）：实现前设计审查 7B+7W 全部纳入；Checkpoint 5 Round 1 提出 2 BLOCKER（跨相 PRELOAD PC 窗逃逸、`on_inbound_wait` 缺失线性偏移对齐导致未来块幽灵锁）与 6 WARNING，在 `attempt-002` 全部修复 2B+4W 并补齐回归测试后，Round 2 裁定 **APPROVED（0 blockers，2 项保守 fail-closed 备注）**。
- 下一步可执行任务：**V4-05**（`cu_kernel_build.py` 与 `binding_ir`/`cu_frame`/`cu_operation`/`cu_operand`/`seal` 扩展，支持 `cn_cu_setup_policy/v4` 打包、ELF 证明串联、`cn_cu_exec/v4` 表编码与 release 封签）。

### V4-05（VERIFIED）
- 双槽 v4 打包、ELF 符号窗与加载器认证：在保持 v1/v2/v3 旧路径与 `legacy_rejection_sets` 零变更的前提下，分别扩展 `pipeline_validator/package/seal.py`（`elf_exec_symbols()` 基于 text-only `_elf_layout()` 严格校验 ELF/symtab，跳过 `$` RISC-V 映射符号并拒绝重复或非可执行段 `__cn_*` 标记报 `IMAGE_NOT_ELF`）、`cu_operand.py`（`v4_operand_group()` 拒收 `bool`，`v4_operand_plan()` 以 O(1) 空间输出 `slice_count`/`first_group`/`last_group`/`group_period` 与 `project_v4_source_locks()`）、`cu_operation.py`（新增 `last_use_plan()`，`OperationSelector` 非缓存调用 `require_v4_interface()`，排除 `cu_c2_n3_rvv`，支持 N=1 成对不相交 `(phase, step)`、`resolve_n1_row()` 与 `present()` 自动消歧、`1 <= m <= tm` 适配 `12×11×5` 双家族、`_normal_completed` 与取消安全 `last_use_ready` 及 `final_matrix_wait` 阶段重开锁死）、`binding_ir.py`（`V4_SCHEMA` 分支先跑 `validate_v4_policy()` 再校验 `cu_progress.version == cn_cu_progress_audit/v7`）、`cu_frame.py`（`check_v4_frame_views()` 拒绝 Frame 未分配空隙同时允许连续跨类视图适配 R6 `n1_dual_am_no_selector`，绑定 v7 + R6 封签并在 `certify()` 中逐路径复核 `source_locks`、`last_use_proof` 与 `operand_slices`）以及 `hardware/coral_nexus/scripts/lib/cu_kernel_build.py`（双槽独立链接、`TemporaryDirectory` 原子落盘零半成品、严检 `__cn_op_*`/`__cn_view_*`/`__cn_load_*` 与双权威冲突、`N >= 2` `SELECT`+次条父指令步长校核与 `N == 1` 禁用 `SELECT`/窗消歧）。
- 测试与注册：`pipeline_validator/tests/test_cu_v4_package_build.py` 覆盖真 RV32 双槽编译/封签/重载（vector-only pow、Ex5 双相 VRF/本地 PRELOAD + `last_use`、N=4 交错 PRELOAD + `first_group`、N=1 双 bank 无 `SELECT` + 跨类视图 + 空隙拒收 + `12×11×5` 多模式消歧、多路径 `binding_select` + 已证明栈与重叠拒收、12 项 Slot-B 重算哈希篡改拒收、伪 v4/标记健全性/单槽 B 失败零半成品及 `OperationSelector`/O(1) `v4_operand_plan` 契约），已同步注册至 `commands.yaml` 的 `cu` 与 `contracts` 套件；新增 v4 拒收码仅登记于 `cu_v4_traceability.yaml` 的 `additive_package_rejection_codes`（矩阵 SHA-256：`a79864d3b841bf6ace667557f061888e98543939c9fedeb5b92785478ecd987c`）。
- 验证收据：`out/coral_nexus/V4-05/attempt-001/receipt.json`（`ruff` 0 错、`mypy` 0 错、85 项 v4 目标测试全过、187 项 v3 回归全过、`cu_v4_traceability.py --check` PASS、`cn sources verify` PASS、legacy `G1` 8/8 PASS、`G1 --scope cu` 9/9 PASS、全量 `cn unit --suite contracts` 1919 passed / 0 failed、全量 `cn unit --suite cu` 101 passed / 0 failed）。
- 独立 Advisor（需求 + 代码，会话 `d46ebbd1-1834-4010-b398-73dc7ecd9f28`）：实现前设计审查 5B+4C 全部闭环或交接；Checkpoint 5 Round 1 直接裁定 **APPROVED（0 blockers，4 项非阻塞提醒）**。
- V4-06 交接备忘（Concern A）：`pipeline_validator/cosim/program_prepare.py:139-142` 当前断言双槽 `ka["setup_policy"] == kb["setup_policy"]`，V4-06 需在 Slot B 链接 PC 偏移场景下对齐双槽策略投影（参见 `cu_exec_v4_known_vectors.json:2502-2505`）。
- 下一步可执行任务：**V4-06**（`pipeline_validator/cosim/{cu_abi,cu_exec_abi,cu_exec_projection,program_prepare}.py`、`hardware/coral_nexus/sim/cabi/` 与 LeanHardware 形式证明扩展，支持 `cn_cu_exec/v4` 运行时投影与 C-ABI）。

### V4-06（VERIFIED）
- 独立 v4 投影、受信任提交、C11/Python 字节一致校验与双槽原子暂存：
  - C11 与构建链路：`hardware/coral_nexus/scripts/lib/gen_cu_caps_table.py` 新增 `--v4-stage-header` 动态校验 R6 契约摘要（`d71baecb...`）、R5 前序封签与双家族模式表并派生 `kV4Staging`/`kV4Modes`；新增 `hardware/coral_nexus/sim/cabi/cu_exec_v4_check.{h,c}` 实现 20 项 `CnV4RejectClass`、零填充 LP64 结构 `CnV4Pin`（200 B）与 `CnV4Upload`（80 B）、纯 C11 `cn_exec_check_v4_table`（`-std=c11 -Wall -Wextra -Werror` 与 `cu_v4_codec.py` 及 6 正/16 负 R6 向量 100% 字节/拒收一致）、`cn_cu_rej_to_v4_reject` 与支持 64 位多代原子回滚的 `CnV4ShadowStore`；在 `cn_abi.cc`、`sim/cabi/BUILD.bazel`（仅 `cn_abi_cu_c2` 启用 `CN_CU_V4_STAGE`，零未编译 `CN_CU_V4_EXEC` 死代码）、`env/overlay.yaml`（8 项 `mode: add`）、`build_config_stage.sh`（写入全部 `v4_staging` 与 `v4_session_pins`）及 `test_w2_c040e_build.py` 中完成离线 Verilated `libcn_cosim_cu_c2.so` 接线与 legacy/R5/V4 三向互斥。
  - Python 运行时与 Concern A 闭环：`pipeline_validator/cosim/cu_abi.py` 新增直承 `CuTrustedCommit` 的 `V4Commit`（非 `R5Commit` 子类，含归一化栈边界与全部 14 项 `commit_metadata()` 字段）、`V4Upload`、`_V4Pin`/`_V4Upload`、`v4_target_pins()`（显式非缓存 `require_v4_interface()`）、`verify_v4_receipt()`（核验全部 10 项 `session_pins` 与 R6 封签）与 `V4Staging`；`cu_exec_projection.py` 新增 `project_v4_table()`（复用 `v4_operand_plan` 与 `last_use_plan`）与 `CuExecProjection.v4_commit`（禁止同时携带 `r5_commit` 与 `v4_commit`）；`program_prepare.py` 闭环 Concern A（`_cu_release_kernels_equivalent` 支持 `MappingProxyType`，允许双槽 v4 链接 PC 偏移并拒收一切非 PC 语义漂移与混版）及 `cu_staging_commit` 完整 u64 `program_epoch` 投影；`cu_exec_abi.py` 扩展 `verify_exec_receipt(table_version=4)` 与 `CuExecSession(table_version=4)`。
- LeanHardware 形式证明（`V4-06_v4_dual_slot_atomic`）：新增 `hardware/coral_nexus/verification/formal/cu/{V4DualSlotSpec,V4DualSlotProof}.lean`（只读导入已封签 `V4Spec`，零修改 `V4Spec.lean`/`V4Capacity.lean`/`LeanHardware/`），在 Lean 4.29.0 冷重放中证明零执行授权/零退休、A(0)->B(1) 槽序与严格 v4 类型、Slot B 失败原子保留原态、精确读回及 Concern A 偏移 PC 见证（零警告、仅标准公理 `[propext, Classical.choice, Quot.sound]`、3/3 可编译变异体全部击杀）。
- 测试与全量门禁收据：`out/coral_nexus/V4-06/attempt-001/receipt.json`（`pipeline_validator/tests/test_cu_v4_exec_abi.py` 已注册至 `commands.yaml` 的 `cu` 与 `contracts` 套件；`ruff` 0 错、`mypy` 0 错；离线编译实库 `libcn_cosim_cu_c2.so` `sha256=e402c9ef...` 在 `coral-nexus-builder:c002` 容器内实测 `test_cu_v4_exec_abi.py + test_cu_setup_abi.py` **72 passed / 0 skipped / 0 failed**；宿主机 `test_cu_exec_projection.py + test_cu_exec_multi_abi.py` **83 passed / 0 failed**；`cn sources verify` PASS；`cu_v4_traceability.py --check` PASS；legacy `G1` 8/8 PASS；`G1 --scope cu` 9/9 PASS；`cn unit --suite w2` **244 passed / 0 failed**；`cn unit --suite cu` **109 passed / 0 failed**；`cn unit --suite contracts` **1927 passed / 0 failed**）。
- 独立 Advisor（需求 + 代码，会话 `20e41682-6d3a-49ba-8ed6-4c9e289b9362`）：实现前设计审查 7B+6P 全部解决并在 Round 2 批准；Checkpoint 5 Round 1 独立复核全部 16 项代码/形式文件与 12 项收据证据，裁定 **PASS / APPROVED（0 blockers，3 项非阻塞随手记）**。
- 下一步可执行任务：**V4-07**（`cu_exec_v4_n1..4` 专用执行提供者、`CN_BUILD_CU_V4=1` 离线构建与读回、RTL 入口门控与 `V4-07_v4_entry_gate` 形式证明）。

### V4-07（VERIFIED）
- 专用 v4 执行提供者（`cu_exec_v4_n1..4`）、RTL 7 段流式表与 `cu_v4_entry_gate` 入口门控：
  - 生产 RTL：新增 [cu_v4_entry_gate.sv](../../hardware/coral_nexus/rtl/top/cu_v4_entry_gate.sv)（12 输入 / 3 输出组合门控叶子，统一门控 `slot_supported_o`、`cu_entry_o` 与 `legacy_entry_o`，零静默旧路径降级）；扩展 [cu_exec_tables.sv](../../hardware/coral_nexus/rtl/top/cu_exec_tables.sv)（`CN_CU_V4_EXEC` 7 段流式接收 `HEADER=13`、`MIN_WORDS=36`、`MAX_WORDS=1501`、`frame_o<=31744`、24 字 `chains`、8 字 `source_locks`、`O(ROWS^2)` 事件 DAG 无环检查、`has_unwired_geom` 与 C11 精确对齐结构/未接线分类、无环 `g_v4_active_cam` 门控 `active_o[cam]=supported_o[s]`，且 legacy/R5 `#else` 原样保留）、[cu_exec_integration.svh](../../hardware/coral_nexus/rtl/top/cu_exec_integration.svh)、[cu_tile_issue.sv](../../hardware/coral_nexus/rtl/top/cu_tile_issue.sv) 与 [cu_probe_inc.svh](../../hardware/coral_nexus/rtl/top/cu_probe_inc.svh)（接入 `w1_ticket_ready_i && frame_gen_match_i && bindings_sp_ok_i` 并导出 `cncu_v4_{struct_ok,unwired,supported}`）。
  - Overlay、Bazel、Host C/C++ ABI 与 Python 接线：在 `overlay.yaml`、`nexus/BUILD.bazel`（隔离 `nexus_cu_v4_exec_rtl` 与 `coral_tile_scalar_top_cu_exec_v4_n{1..4}`）、`sim/cabi/BUILD.bazel`（`libcn_cosim_cu_exec_v4_n{1..4}.so` 零 `CN_CU_R5_*` 宏/依赖）完成构建隔离；`cu_exec_v4_check.{h,c}` 新增执行态专用 `CN_V4_REJ_UNWIRED_CAPABILITY=21` 与 `cn_exec_check_v4_exec_table`（保持 1..20 冻结暂存拒收码零漂移）；`cn_abi.cc`、`cu_exec_n1_provider.inc`、`cn_cu_probe.inc` 与 `cn041_probe.inc` 实现 v4 执行会话、`hold_table`/定时 `stale_generation`、双向 V4/R5 拒收及 `v4_entry.jsonl`（`cn_probe_v4_entry/v1`）；`build_config_stage.sh` 实现 `CN_BUILD_CU_V4=0|1` 严互斥与容器内真模型实库读回绑定；Python 侧完成 `cu_abi.py`、`cu_exec_abi.py`、`cu_execution.py`、`cu_edges_check.py`（`read_v4_entry`）与 `run_n1_execution.py` 对接。
- LeanHardware 形式证明（Lean 4.29.0 + 固定 Yosys + `check_leaf.py`）：
  - `hardware/coral_nexus/verification/formal/cu/v4_entry/{iface.json,FrozenSpec.lean,Rewrite.lean,proof.term}`：针对生产 RTL `cu_v4_entry_gate.sv` 冷重放 **PROVED**（0 警告、仅标准公理 `[propext, Quot.sound]`），4/4 可编译 RTL 变异体（`allow-unwired`、`drop-frame-gen`、`ignore-cancel`、`legacy-downgrade`）均经 `v2lean` `import_pass` 并被 Lean 4 内核反例击杀（零仅摘要击杀）。
  - `hardware/coral_nexus/verification/formal/cu/V4Entry.lean`：冷重放 **PROVED**（0 警告、`[propext, Quot.sound]`，3/3 规范变异体 `seq_m1_drop_unwired`、`seq_m2_active_leak`、`seq_m3_allow_partial` 全部击杀）。
  - 边界声明：有状态 `cu_exec_tables.sv` 的时序 `v2lean` 导入分类为 `BLOCKED`，由 `V4Entry.lean` 状态机模型 + Verilator 单元测试台 `tb_cu_v4_tables.sv`（N=1/N=4）+ 4 个 RTL 变异体全击杀补齐。
- 同步实库构建、Live RTL 与全量门禁收据：`out/coral_nexus/V4-07/attempt-001/receipt.json`（全部 6 个离线实库 `v4_n1..4`、`r5_n1`、`cs1_c2` 共享同一最终源码物化摘要 `materialize_manifest_sha256=1c4ba152c09319fb...` 与 `cu_source_sha256=87d848281cff25a2...`；`ruff` 0 错、`mypy` 0 错；容器内实测 `test_cu_v4_exec_rtl.py` **19 passed / 0 skipped / 0 failed** 含 CLI 严互斥、`cu_c2_n3_rvv` 拒收、C11 已知向量奇偶校验、N=1..4 实库读回与 `v4_entry.jsonl` UCE 先于首次 MOVE/零旧 mover 校验、Slot B 偏移 PC + VRF 矩阵、N=4 双 Context 并发 `MAT-02`/`MAT-11` 双份 `task_flags` 隔离、完整 `AT-04` 零传输/未改写哨兵与全窗 hold 控制、实库未接线拒收码 21 及双向 V4/R5 隔离；隔离旧版回归 `legacy_reg_cs1_matmul_dual` `ctx0/ctx1/dual` 全 PASS 与 `legacy_reg_cs1_rvv_smoke` 12/12 全 PASS；`cn sources verify` PASS、`G1` 8/8 PASS、`G1 --scope cu` 9/9 PASS、`cn unit --suite contracts` **1927 passed / 0 failed**、`cn unit --suite w3` **180 passed / 0 failed**、`cn unit --suite cu` **118 passed / 0 failed** 含 `tb_cu_v4_entry_gate` + 4 变异体与 `tb_cu_v4_tables` + 4 变异体、目标回归 **90 passed / 0 failed**）。
- 范围说明：`MAT-10` 在 V4-07 为部分验证（未接线能力拒收；端到端在 V4-11..V4-21 闭环）；`v4_entry.jsonl`（`cn_probe_v4_entry/v1`）为 C041 风格入口诊断流，§6 `cn_cu_v4_probe/v1` 在 V4-08 实现。
- 独立 Advisor（需求 + 代码，会话 `71f67207-158f-490a-a1a3-08a23ce7c634`）：Checkpoint 1/2 Round 2 批准；Checkpoint 5 Round 1 确认零 RTL/C++/Bazel/形式/构建缺陷并提出 3 项测试/证据阻塞项（`AT-04` 零传输与全窗断言、`MAT-11` 双 Context `task_flags` 检查、`legacy_reg_cs1_rvv_smoke` 实跑），全部修复重验后 Round 2 裁定 **APPROVED / PASS（0 blockers）**。
- 下一步可执行任务：**V4-08**（`cn_cu_v4_probe/v1` 只读 §6 探针、P1-02 原版 RVV / 独立矩阵双侧并发观测与 `v4_probe` 校验器/形式不变量）。
