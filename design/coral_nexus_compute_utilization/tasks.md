# CU 实现任务与交接顺序

**截至设计交付：0/13 实现卡验收。** 不要按文件是否存在更新勾选。分派时给开发者本页、对应 `guides/Tnnn.md`、[数据模型](data-model.md)、相关合同和前置卡的真实收据。路径默认相对仓库根；`hardware/coral_nexus/` 下的简称见各指南。下述脚本、目标或 schema 若标为拟新增，必须由该卡交付，不是今天就能运行的生产能力。

## Phase 1：建立对照（1 卡）

- [ ] T001 以 `hardware/coral_nexus/verification/scenarios/matmul_dual_onetile.yaml` 建立可重放 A，准备独立测量登记、范围变更与恢复清单。[开发指南](guides/T001.md)

## Phase 2：冻结接口（1 卡）

- [ ] T002 以 `hardware/coral_nexus/scripts/lib/gen_targets.py`、`hardware/coral_nexus/protocol/` 建新版目标族、独立能力证明与兼容门；落实 [data-model.md](data-model.md) 的 `TargetCaps.instance_count`、`TargetCaps.profile` 和版本/容量来源。[开发指南](guides/T002.md)

## Phase 3：US1 可编程搬运与融合（3 卡）

独立出口：在一台 VME 上，从真实 package、Loader 和 UCE 执行到 L2 最终 Y；两种不同程序无需为算式增设例外，并证明错绑定、错范围和过早发布被拒。

- [ ] T003 [P] [US1] 在 `pipeline_validator/package/{binding_ir,seal,loader}.py`、ELF build 审计落地 `cu_frame`。实现 [data-model.md](data-model.md) 的 `ProgramPolicy.identity`、`ProgramPolicy.entry_class` 和资源/WAIT 证明。[开发指南](guides/T003.md)
- [ ] T004 [P] [US1] 连接 `hardware/coral_nexus/rtl/{scalar/scalar_helper_issue,top/launch_ctl,memory/mfe_top}.sv` 的新启动和受检搬运路径，实现 [data-model.md](data-model.md) 的 `Move.key`、`Move.range` 及子区读写依赖。[开发指南](guides/T004.md)
- [ ] T005 [US1] 在 `pipeline_validator/cosim/run.py` 与 `hardware/coral_nexus/kernels/library/` 集成 N=1 正式融合和非内置程序，交付新场景、运行产物、独立输出与旧包对照。[开发指南](guides/T005.md)

## Phase 4：US2 真实实例池和三段流水（5 卡）

独立出口：N=2 两 Task、N=3 同 Task 双链均通过真实计算验证；每实例及每已准入双槽 Context 的容量兑现；取消换代不污染，能指出一个同实例的三方共同 DUT edge。

- [ ] T006 [P] [US2] 在 `hardware/coral_nexus/rtl/vme/vme_region_lease.sv` 及 W1 准入路径实现 [data-model.md](data-model.md) 的 `TaskBudget.owner`、`TaskBudget.pairs`、`PhaseGrant.demand`、`PhaseGrant.instances`，覆盖无法成组、坏 WAIT 等反例。[开发指南](guides/T006.md)
- [ ] T007 [US2] 在 `hardware/coral_nexus/rtl/top/vme_native_engine.sv` 与 W3 编号 patch 物化真正的 N 路 Zvt、队列及可追溯回包，集成新 target 完整构建。[开发指南](guides/T007.md)
- [ ] T008 [US2] 将 `hardware/coral_nexus/rtl/vme/` 与 Zvt patch 的 AM、MAC、读出互锁拆分，实例内实现 [data-model.md](data-model.md) 的 `OutputChain.key` 与双 bank 回收。[开发指南](guides/T008.md)
- [ ] T009 [US2] 在 `hardware/coral_nexus/rtl/memory/` 和 W3 frontend/backend 连两级输入脱耦，落实 [data-model.md](data-model.md) 的 `OperandGroup.binding`，交付三块的 L/M/D 原始流水见证。[开发指南](guides/T009.md)
- [ ] T010 [P] [US2] 在 `hardware/coral_nexus/rtl/w6/` 连通 W1/W2/W3/W4 的旧代结算与唯一 W6 终态，落实 [data-model.md](data-model.md) 的 `Terminal.key` 和 Task 安全退休。[开发指南](guides/T010.md)

## Phase 5：US3 向量吞吐与可信测量（2 卡）

独立出口：纯向量和融合场景都产生真实数据与有效元素计数；错实例、错拍、只出 retire、缺 overflow 边界或错 oracle 的证据不能获签。

- [ ] T011 [P] [US3] 通过 `hardware/coral_nexus/patches/w3/` 提升 RVV 算术实际服务率，联动 dispatch/VRF/ROB，在不同 owner 下保护 mask、配置和 flags。[开发指南](guides/T011.md)
- [ ] T012 [P] [US3] 在 `hardware/coral_nexus/verification/checkers/`、`hardware/coral_nexus/sim/cabi/` 实现新证据流及离线 grader，落实 [data-model.md](data-model.md) 的 `EdgeRecord.edge`、`EdgeRecord.kind` 与跨实例/错拍拒绝。[开发指南](guides/T012.md)

## 最终集成（1 卡）

- [ ] T013 在 `hardware/coral_nexus/scripts/lib/cu_validation_cases.py`（拟新增）汇合 N=1/2/3、融合、双缓冲消融、取消和 A/B/C/D 性能门，重跑旧回归并交付独立可判的归档。[开发指南](guides/T013.md)

## 依赖与并行实施

| 卡   | 硬前置（其输出可用，不是已创建文件）                | 主要下游                                    |
| ---- | --------------------------------------------------- | ------------------------------------------- |
| T001 | 无                                                  | T002、最终基线                              |
| T002 | T001                                                | T003、T004、T006、T012 的共同字段/生成/预算 |
| T003 | T002                                                | T005、程序顺序反例                          |
| T004 | T002                                                | T005、T009                                  |
| T005 | T003、T004、T012 的 A 段；不等完整流水探针          | T007 的整机签收、T010、T013                 |
| T006 | T002                                                | T007                                        |
| T007 | T006；整机签收需 T005 正式程序/runner               | T008                                        |
| T008 | T007                                                | T009                                        |
| T009 | T004、T008                                          | T010、T011                                  |
| T010 | T005、T009                                          | T013                                        |
| T011 | T009、T012 的 A 段观测契约；不等待 T012 的集成判定  | T012 的 B 段、T013                          |
| T012 | A 段：T002；B 段：T005、T009、T010、T011 的真实事件 | A 段供各卡接线；B 段供 T013 终验            |
| T013 | T010、T011、T012 及各自全部上游                     | 功能/性能独立签收                           |

**并行是按文件所有权，不是各自改一套顶层。** T002 后可同时分派 T003 的软件、T004 的搬运叶、T006 的池叶、T012 的观测 reader/负例。`coral_tile_scalar_top.sv` 等共享集成点按 T004（入口）→T007（路由）→T009（流水）→T010（退休）的次序由该步 owner 合入；同文件已有编号 patch 由其原 owner 修改。T010 与 T011 的叶模块可并行，共用的 wrapper/返回 bus 由集成 owner 按序接入。`scripts/commands.yaml`、target 生成器和冻结记录只接受卡 owner 串行注册；重开字段定义先回 T002。T012 不得靠合成事件宣称已经证明真 DUT，T009 不需等待最终比较报告才导出真实原件。

## 需求、反例与责任映射

| 验收行 | CU 条款             | 实施卡与必查反例                                                                         |
| ------ | ------------------- | ---------------------------------------------------------------------------------------- |
| AT-01  | CU-03               | T006/T007；N=2 同 Task 双授拒绝，N=3 同 Task 双链真实 MAC 重叠                           |
| AT-02  | CU-03、CU-04        | T006/T008；配对容量不足不得过准入、用两 Task 填满不等于单 Task 占满                      |
| AT-02a | CU-03               | T003/T006；持一等二、WAIT 等其后才发的 producer/END 不能挂死；合法已受理 producer 可完成 |
| AT-02b | CU-04               | T008/T012；旧 AM 读出受阻时不可覆盖；不同实例算/排不能算同实例并行                       |
| AT-03  | CU-01、CU-02        | T003/T004/T005；原地/不同偏移和非内置 kernel，同一正式加载链；拒绝篡改输出绑定           |
| AT-04  | CU-05               | T003/T004/T005；UCE 在缺可信策略时不执行，合法时不等 mover，决不能双提交                 |
| AT-05  | CU-05、CU-06        | T004/T005/T009；先有未可见的旧 store 再读同范围；不相交对照可前进                        |
| AT-05a | CU-04、CU-06        | T008/T009/T012；L/M 与 M/D 分在相邻拍或 D 属另一实例，均不通过                           |
| AT-06  | CU-07               | T011/T012；同输入串行冒充多路、mask tail 或 Context flags 串扰必须可检出                 |
| AT-07  | CU-01、CU-03～CU-07 | T004/T010/T012；取消后旧写/flags/事件晚到，不能污染新 owner，保留 fail-stop              |
| AT-08  | CU-08               | T001/T011/T012/T013；拒绝挑样本、混 run、事后设阈值和不等价资源配置                      |

## 每卡交接纪律

先确认读到的文件、命令、构建元数据仍对应当前树。测试使用不可变的实际输入或独立 oracle；至少一项可观测到拒绝的负例，加一个移除真实守卫后会失败的针对性对照。只读调研、设计评审、单元 RTL、单 Tile 原生 cosim、性能门分别报告。交付清单包括变更路径/patch owner、实际配置/版本、exit code、预期与实际、原始数据位置、缺口及后继可消费接口。不要为提前解锁下一卡写 no-op、伪表或软模拟回退。先完成 US1 纵切可早期发现入口和封印错误，但不能用它替代 US2/US3 的最终交付。
