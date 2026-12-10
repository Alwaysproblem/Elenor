# C054 验收：attempt-003 通过，允许交接 C064

**当前结论：通过。** 以 [attempt-003 正式门禁](../../../out/coral_nexus/C054/attempt-003/gate/cs1_g3.json)和[验收收据](../../../out/coral_nexus/C054/attempt-003/acceptance/receipt.json)交接。`attempt-002` 的 T-05 只验证退休顺序，不能排除切换前已排空，已由文末的在途复验取代。

## attempt-001 初审

**结论：不通过（退回修订）。** 2026-12-10，评审对象为 HEAD `4bf654f` 上尚未提交的 C054 工作树、`C054/attempt-001` 收据及其引用的 `C053/attempt-002`。正常输入确实通过；退回原因是门禁会在关键证据缺失或用错时仍签发 PASS，不是发现 oneTile 数值错误。范围仅为 [C054 卡片](G3_compute.md#c054)，不启动四 Tile、gather 或 C069 行为重放，不影响 profile 工作。

## 可独立复现的部分

- 把 `attempt-001/gate_final/inputs.json` 原样复制到独立目录，运行 `hardware/coral_nexus/scripts/cn.sh gate --stage G3 --out out/coral_nexus/C054/reviewer-YP9yw7/green`。退出 `0`，9/9 检查通过。**这是对已有 RTL 运行记录重跑 checker，不是新跑 40 次 RTL。** [门禁结果](../../../out/coral_nexus/C054/reviewer-YP9yw7/green/cs1_g3.json)：334/334 项、40/40 次运行、31/31 项计算族绑定；13 次 VME 与 22 次 RVV 类正例。`verify_report.json` 和 `g3_verdict_summary.json` 的 SHA-256 均与原收据一致。
- [收据复核](../../../out/coral_nexus/C054/reviewer-YP9yw7/receipt-pins.log)：17 个产物、6 个交付文件与收据摘要均匹配；原生库 SHA-256 为 `6387f965…`。用当前 lock、overlay 与 patch series 独立物化，`work_tree_digest` [两次一致](../../../out/coral_nexus/C054/reviewer-YP9yw7/work-trees.txt)。这验证了物化源树，不是 RTL 正确性证明。
- [本次定向 pytest](../../../out/coral_nexus/C054/reviewer-YP9yw7/focused.log)：`test_w7_g3_gate.py -k 'not real and not blocked_oracle'`，5 passed、7 deselected。原收据另记 W7 330 passed、dispatch 有一个 seed cache 摘要失败；本次未重跑这些整套测试，也未重新生成全部 10 个突变。

## 分级意见与关闭条件

**P1** 阻断验收或交接；**P2** 表示诊断、可复验性或状态表述有误。

| 编号 / 评级 | 发现及证据                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               | 复验通过条件                                                                                                                                                                                          |
| ----------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| R1 / P1     | **T-28/n1 漏了逐位 oracle 证据。** [矩阵](../../../hardware/coral_nexus/verification/matrix/t_matrix.yaml#L669) 对 N=1 同时要求 `CS1_LOG` 和 `BIT_ORACLE`；[门禁](../../../hardware/coral_nexus/verification/gates/g3_gate.py#L198) 却设置 `requires_bit_oracle=False`。独立核过全部 81 项逐行证据摘要，T-28/n1 只有 `CS1_LOG`，仍报 PASS。见[逐行对照](../../../out/coral_nexus/C054/reviewer-YP9yw7/row-audit.log)。这不否定其他场景的数值结果。                                                                                                                                       | 由矩阵取得每个子项的必需证据种类；把 N=1 竞争运行的分 Context 实测输出与独立逐位期望绑定到该行。仅拿掉该行的 oracle，其余行原样，T-28/n1 必须不能 PASS。                                              |
| R2 / P1     | **T-05 用没有第二个 Context 的场景证明切换。** [所选三场](../../../hardware/coral_nexus/verification/gates/g3_gate.py#L184)都只提交了 slot 0；标量正例 36 条退休全属 slot 0，两场 bad-digest 各 0 条退休。另有 dual 样本，两槽各退休 408 条，但不在 T-05 引用中。见[提交槽](../../../out/coral_nexus/C054/reviewer-YP9yw7/source-evidence.log)与[退休归属](../../../out/coral_nexus/C054/reviewer-YP9yw7/ctx-retirements.log)。                                                                                                                                                          | 引用能观测 A 在途时 B 取得进展、A 随后正确写回且没有全核排空的证据，或明确仅引用以前阶段已核验的对应行；只有单槽或故障前零退休时不得为该行签发 PASS。                                                 |
| R3 / P1     | **上游收据按文件 hash 验过，却没有作为收据消费。** 在最终输入副本中，仅将 `c053_receipt` 指向同次真实的 Loader 拒收报告并更新该项摘要，保留 `upstream_receipt` 类型。正式入口仍 [exit 0、9 项通过](../../../out/coral_nexus/C054/reviewer-YP9yw7/receipt-unbound/cs1_g3.json)。原收据本身含 `card/status`、CS1 manifest、库、矩阵和负例的摘要，不能用任意可读 JSON 代替。                                                                                                                                                                                                                | 校验 C053 收据 schema、card、状态，并交叉核对其声明的 manifest、库和负例摘要；加入错类型和跨 attempt 混用的单因素负例。                                                                               |
| R4 / P1     | **最终门禁没有强制或验证 G3 的成对突变证明。** 单独去掉 `g3_mutation_proof`，仍 [exit 0，`mutations.paired_proof.pass=true`](../../../out/coral_nexus/C054/reviewer-YP9yw7/no-mutation/cs1_g3.json)，明细为 `null`。提供文件时，[实现](../../../hardware/coral_nexus/verification/gates/g3_gate.py#L1300)只读汇总布尔量与计数；`G3M5_expected_tamper` [改的是](../../../hardware/coral_nexus/verification/gates/g3_gate.py#L1590) `observed_flags.vme`，原突变报告记录 `got=16, expected=20`，不是保持 DUT 不动、只改期望。                                                              | 区分生成突变的预检与可交接的最终 PASS；最终件绑定同一基线，逐项验唯一 ID、预期退出码和目标 checker 的原因。保留 flags 观测负例，另做真正的期望侧变异；缺证明、空明细或因无关错误退出均不得签发 PASS。 |
| R5 / P1     | **缺单个必需账本时，公开 CLI 违反退出码契约。** 仅从最终索引拿掉 `c052_collection`，但保留全部 40 个运行。前置检查记错后继续，[第 967 行](../../../hardware/coral_nexus/verification/gates/g3_gate.py#L967)直接索引缺失项：[实测](../../../out/coral_nexus/C054/reviewer-YP9yw7/ledger-missing.log)为 `KeyError`、exit `1`，没有 `cs1_g3.json`。不是约定的证据错误 `3`。                                                                                                                                                                                                                 | 对每个必需输入分别做缺项、文件缺失和摘要错误测试；正式入口应返回 `3` 并落盘点名该项的结构化报告，不进入依赖该输入的后续检查。                                                                         |
| R6 / P2     | **复验要求上游证据可写。** [C4](../../../hardware/coral_nexus/verification/checkers/c4_numeric.py#L133) 调用的 [oracle](../../../hardware/coral_nexus/verification/oracle/oracle_main.py#L1550) 将派生的 `oracle_reference.json` 写回输入 run 目录。用真实 T-29 的副本实测：可写时重新生成参考文件并 PASS；相同文件只读时 [PermissionError](../../../out/coral_nexus/C054/reviewer-YP9yw7/oracle-readonly.log)。[对照摘要](../../../out/coral_nexus/C054/reviewer-YP9yw7/oracle-io.log)证明副本被改写；正式重跑后两个上游参考文件的内容摘要仍与原 verdict 一致。这不是逐位 oracle 算错。 | 将派生参考写入本次 `--out`，保留输入来源与结果摘要；只读挂载上游证据也应 PASS，并能并发在两个独立输出目录复验。                                                                                       |
| R7 / P2     | **原交接声明提前关闭 W7-03 和 W7-06。** [总指南 §8](../execution_guide.md#L252)规定 W7-02 最早 C054，W7-03 最早 C067，W7-06 最早 C076。                                                                                                                                                                                                                                                                                                                                                                                                                                                  | 本次仅记录各任务的 G3 部分；C054 修复复验通过后再判 W7-02，其余两项保持开放。                                                                                                                         |

## LeanHardware 与交接边界

C054 交付件是主机门禁、配置与测试，没有新增 RTL；不能把 Python 门禁的 PASS 称为 Lean 证明。在 `elenor-validator` 中确认 Lean 4.29.0，读取导入与固定目标接口，并对本次交付目录执行官方 `refinement_checks.check(..., cold=True)`。[结果](../../../out/coral_nexus/C054/reviewer-YP9yw7/formal-intake/result.json)为 `ok=false / Missing proof inputs`：没有对应的 `FrozenSpec.lean`、实际 RTL 的 `Imported.lean`、`FrozenContract.lean` 与 `proof.term`。因此未进入冷编译或公理审计。**对继承 RTL 的 refinement 结论为 BLOCKED，不是 FAILED 反例，也不是 PROVED；本卡退回的依据是 R1–R5，不是要求把 Python 当 RTL 导入。**

后续独立形式验证已取得一个实际 RTL 子证明：[T-05 固定目标、证书与剩余阻塞](C054_T05_formal.md)。共享标量写回仲裁器 `PROVED`；C2 整条在途归属链仍为 `BLOCKED`。两者不改变 CN-G3 的主机门禁结果。

保留原 `attempt-001` 收据作对照；修复后另开 attempt，在同一正例基线上逐项复跑反例，回填每条的实际退出码、行级 verdict、证据摘要与 checker 命中原因，再决定是否向 C064 交接。

## attempt-002 分项复验

- **R1 / P1 — 通过。** T-28/n1 从矩阵读取证据种类；实际 dual run 的两个 512 B 私有输出逐字节匹配 C047 重算期望，且期望不同。[行级 verdict](../../../out/coral_nexus/C054/attempt-002/gate/t_row_verdicts.json) 同时引用 `CS1_LOG`、`BIT_ORACLE`。从该行移除后者的回归用例判缺证据。
- **R2 / P1 — 本次未充分证明。** [attempt-002 记录](../../../out/coral_nexus/C054/attempt-002/gate/dual_witness.json)显示 ctx1 在 1710 拍退休，ctx0 在 1711 拍继续退休；但此顺序也可能出现在切换时没有 A 指令在途的运行中。因此保留原记录作对照，不以它关闭 R2。
- **R3 / P1 — 通过。** 检查 C053 收据身份、状态、attempt 路径以及 manifest、矩阵、库和负例的摘要。用 Loader 报告替代收据，公开入口返回 `3 / INVALID_C053_RECEIPT`；不同 attempt 的同字节收据也被拒绝。
- **R4 / P1 — 通过。** 正基线只有 `PRECHECK_PASS`；最终门禁须有与该基线绑定的[逐项突变证明](../../../out/coral_nexus/C054/attempt-002/mutations/mutation_proof.json)，本次 11/11 命中指定原因与退出码。只改 ctx0 的声明期望，命中 `DUAL_EXPECTED_MISMATCH:ctx0`；只改实测 flags，命中 `malignant flags mismatch`。移除证明返回 `3`，保留计数却把检出原因改为无关错误返回 `1`。
- **R5 / P1 — 通过。** 11 种必需输入各测缺项、文件缺失、摘要错误，均返回 `3` 并落盘点名。另用正式 `cn gate` 单独复跑[四个交接反例](../../../out/coral_nexus/C054/attempt-002/cli-rejections/results.json)，不再出现缺账本的 `KeyError`。
- **R6 / P2 — 通过。** 上游目录只读，两个正式门禁并发向独立目录生成参考，[均 exit 0](../../../out/coral_nexus/C054/attempt-002/readonly-replay.log)。两组派生 oracle 字节相同；上游参考的 SHA-256、长度与修改时间不变。调度器自己的 `cn-runs` 日志目录单独可写。
- **R7 / P2 — 通过。** 仅验收 C054 的 G3 产物，不宣称 W7-03、W7-06 或 C069 完成。无生产 RTL 修改，没有新增 Lean 证明；初审所述继承 RTL 的形式证明边界不变。

[W7 注册套件](../../../out/coral_nexus/C054/attempt-002/unit/summary.json) 375 passed、0 failed；另外 4 个 C053 checker 用例通过。未重新跑 40 次 RTL，也没有启动 G4/G5 已暂停的工作。

## attempt-003：R2 / P1 在途性复验通过

`inputs.json` 新增 dual 运行的 `probe/issue_raw.jsonl` 路径、检查类型与 SHA-256。仅采用 `valid && ready` 发射，并在该次每槽只有一个 generation 的前提下，与同槽、同 op_seq、同 PC、同指令字的无 trap 退休配对。要求两次发射、两次退休都落在同一个 ctx0 lease 内，且满足 `issue(A) < issue(B) < retire(B) < retire(A)`。

- **实测见证：** ctx0 op19 在 1712 拍发射、1730 拍退休；ctx1 op4 在 1713 拍发射、1714 拍退休。B 发射并完成时，原 A 指令仍在途。[原始流独立核对](../../../out/coral_nexus/C054/attempt-003/switch-audit.json)覆盖 816 个唯一发射／退休身份。
- **负例：** 仅延后 12 个 ctx0 发射，保留全部指令身份、原退休顺序、lease、两份输出和 ctx1 发射时刻。跨切换见证由 20 对降为 0。[G3M12](../../../out/coral_nexus/C054/attempt-003/mutations/mutation_proof.json) 以 exit `1` 命中 `T-05: NO_DUAL_INFLIGHT_SWITCH`，未把其他行的失败算作检出。
- **交接：** 最新 [W7 套件](../../../out/coral_nexus/C054/attempt-003/unit/summary.json) 379 passed；正式 CN-G3 9/9、配对突变 12/12 通过。以上为既有真实 RTL 观测的主机复验，不是一次新的 RTL 运行或 Lean 证明。
